package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log"
	"net/http"
	"slices"
	"strings"

	"mcp-gateway/internal/db"
	"mcp-gateway/internal/repository"
)

const auditChannelBuffer = 256
const auditMaxBodyBytes = 10 * 1024 // 10 KB

// AuditMiddleware records API actions asynchronously.
type AuditMiddleware struct {
	repo *repository.AuditRepo
	ch   chan *db.AuditLog
}

// NewAuditMiddleware creates an AuditMiddleware and starts the background writer goroutine.
func NewAuditMiddleware(repo *repository.AuditRepo) *AuditMiddleware {
	m := &AuditMiddleware{
		repo: repo,
		ch:   make(chan *db.AuditLog, auditChannelBuffer),
	}
	go m.writer()
	return m
}

// writer reads from the channel and persists each entry.
func (m *AuditMiddleware) writer() {
	for entry := range m.ch {
		if err := m.repo.Insert(entry); err != nil {
			log.Printf("[audit] failed to insert audit log: %v", err)
		}
	}
}

// responseCapture wraps http.ResponseWriter to capture the status code and
// response body for error responses (status >= 400).
type responseCapture struct {
	http.ResponseWriter
	status int
	body   bytes.Buffer
}

func (rc *responseCapture) WriteHeader(status int) {
	rc.status = status
	rc.ResponseWriter.WriteHeader(status)
}

func (rc *responseCapture) Write(b []byte) (int, error) {
	if rc.status >= 400 {
		rc.body.Write(b)
	}
	return rc.ResponseWriter.Write(b)
}

// Wrap returns an http.Handler that audits qualifying requests.
//
// Logged requests:
//   - Write operations (POST/PUT/DELETE) on /api/
//   - Failed reads (GET returning 4xx/5xx) on /api/
//   - MCP transport paths (/mcp, /sse, /message)
func (m *AuditMiddleware) Wrap(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		method := r.Method

		isMCPTransport := strings.HasPrefix(path, "/mcp") || strings.HasPrefix(path, "/sse") || strings.HasPrefix(path, "/message")
		isAPIWrite := strings.HasPrefix(path, "/api/") && (method == http.MethodPost || method == http.MethodPut || method == http.MethodDelete)
		isAPIRead := strings.HasPrefix(path, "/api/") && method == http.MethodGet

		shouldAudit := isMCPTransport || isAPIWrite || isAPIRead

		if !shouldAudit {
			next.ServeHTTP(w, r)
			return
		}

		// Capture request body for write operations.
		//
		// Tee the body through a capped buffer so the downstream handler
		// still sees the full payload. Pre-reading the body and replacing
		// r.Body with a 10 KB-truncated copy (the previous approach)
		// silently dropped the rest of the payload before the handler
		// could consume it — caused "unexpected end of JSON input" on any
		// API write larger than 10 KB (e.g. the BDD doc-shape import).
		var auditBuf bytes.Buffer
		var requestBody string
		ct := r.Header.Get("Content-Type")
		isMultipart := strings.HasPrefix(ct, "multipart/form-data")
		if isAPIWrite && r.Body != nil && !isMultipart {
			tee := io.TeeReader(r.Body, &cappedWriter{w: &auditBuf, max: auditMaxBodyBytes})
			r.Body = teeReadCloser{Reader: tee, Closer: r.Body}
		} else if isAPIWrite && isMultipart {
			requestBody = "[multipart upload]"
		}

		// Capture response.
		rc := &responseCapture{ResponseWriter: w, status: http.StatusOK}
		var actor string // set by WithUserEmail when the user is signed in
		next.ServeHTTP(rc, r.WithContext(context.WithValue(r.Context(), contextKeyAuditActor, &actor)))

		if isAPIWrite && !isMultipart && auditBuf.Len() > 0 {
			requestBody = sanitizeBody(auditBuf.String())
		}

		// Only log failed reads; always log writes and MCP.
		if isAPIRead && rc.status < 400 {
			return
		}

		action, resourceType, resourceID := classifyRequest(method, path)

		entry := &db.AuditLog{
			UserEmail:      fitColumn(actor, 255),
			Action:         fitColumn(action, 50),
			ResourceType:   fitColumn(resourceType, 50),
			ResourceID:     fitColumn(resourceID, 255),
			RequestMethod:  fitColumn(method, 10),
			RequestPath:    fitColumn(path, 500),
			RequestBody:    requestBody,
			ResponseStatus: rc.status,
			IPAddress:      fitColumn(extractIP(r), 45),
		}
		if rc.status >= 400 {
			entry.ResponseBody = sanitizeBody(rc.body.String())
		}

		select {
		case m.ch <- entry:
		default:
			log.Printf("[audit] channel full — dropping audit entry for %s %s", method, path)
		}
	})
}

// fitColumn cuts s to the size of its varchar column in db.AuditLog, and
// replaces invalid UTF-8. MySQL would refuse the whole entry otherwise.
func fitColumn(s string, size int) string {
	r := []rune(s)
	return string(r[:min(len(r), size)])
}

// bodyNotRecorded replaces a body that cannot be checked for secrets.
const bodyNotRecorded = "[body not recorded: not valid JSON or over 10 KB]"

// A key is sensitive when its normalized form contains one of
// sensitiveKeyParts, or ends with one of sensitiveKeySuffixes (maps and lists
// that often carry secrets under free-form names, such as mcp_env).
var (
	keyNormalizer        = strings.NewReplacer("-", "", "_", "")
	sensitiveKeyParts    = []string{"password", "secret", "token", "authorization", "apikey", "credential", "cookie", "privatekey"}
	sensitiveKeySuffixes = []string{"headers", "env", "args"}
)

// sanitizeBody hides the value of every sensitive key of a JSON body.
// Known limit: a secret inside the value of another key, such as a token in
// a "url", is not detected.
func sanitizeBody(body string) string {
	if body == "" {
		return ""
	}
	// json.Valid also refuses data after the first value, which Decode ignores.
	if len(body) > auditMaxBodyBytes || !json.Valid([]byte(body)) {
		return bodyNotRecorded
	}
	dec := json.NewDecoder(strings.NewReader(body))
	dec.UseNumber() // float64 would change large numbers
	var v any
	if err := dec.Decode(&v); err != nil {
		return bodyNotRecorded
	}
	redact(v)

	var out bytes.Buffer
	enc := json.NewEncoder(&out)
	enc.SetEscapeHTML(false) // keep "&" readable in URLs
	if err := enc.Encode(v); err != nil {
		return bodyNotRecorded
	}
	return strings.TrimSuffix(out.String(), "\n")
}

// redact replaces, in place and at any depth, the values of sensitive keys.
func redact(v any) {
	switch v := v.(type) {
	case map[string]any:
		for key, value := range v {
			if isSensitiveKey(key) {
				v[key] = "***"
			} else {
				redact(value)
			}
		}
	case []any:
		for _, item := range v {
			redact(item)
		}
	}
}

func isSensitiveKey(key string) bool {
	key = keyNormalizer.Replace(strings.ToLower(key))
	return slices.ContainsFunc(sensitiveKeyParts, func(part string) bool { return strings.Contains(key, part) }) ||
		slices.ContainsFunc(sensitiveKeySuffixes, func(suffix string) bool { return strings.HasSuffix(key, suffix) })
}

// classifyRequest maps a method + path to (action, resourceType, resourceID).
func classifyRequest(method, path string) (action, resourceType, resourceID string) {
	// Normalize path: strip /api/v1/ prefix for classification
	trimmed := strings.TrimPrefix(path, "/api/v1/")

	parts := strings.SplitN(trimmed, "/", 3)
	if len(parts) == 0 {
		return method, "", ""
	}
	resourceType = parts[0]

	switch method {
	case http.MethodGet:
		action = "read"
	case http.MethodPost:
		action = "create"
	case http.MethodPut:
		action = "update"
	case http.MethodDelete:
		action = "delete"
	default:
		action = strings.ToLower(method)
	}

	if len(parts) >= 2 && parts[1] != "" {
		resourceID = parts[1]
		// For sub-actions like /servers/{id}/enable, include the action suffix
		if len(parts) == 3 && parts[2] != "" {
			action = action + "." + parts[2]
		}
	}

	// MCP transport paths
	if strings.HasPrefix(path, "/mcp") || strings.HasPrefix(path, "/sse") || strings.HasPrefix(path, "/message") {
		resourceType = "mcp"
		action = "mcp." + strings.ToLower(method)
	}

	return action, resourceType, resourceID
}

// cappedWriter forwards writes to `w` until `max` bytes have been written,
// then drops further bytes silently while still reporting the full input
// length so that an upstream io.TeeReader keeps passing the source data
// through to the real consumer.
type cappedWriter struct {
	w   *bytes.Buffer
	max int
}

func (c *cappedWriter) Write(p []byte) (int, error) {
	remaining := c.max - c.w.Len()
	if remaining > 0 {
		take := len(p)
		if take > remaining {
			take = remaining
		}
		c.w.Write(p[:take])
	}
	return len(p), nil
}

// teeReadCloser pairs an io.Reader (typically an io.TeeReader) with the
// original ReadCloser so net/http's request lifecycle still gets a Close
// it can call.
type teeReadCloser struct {
	io.Reader
	io.Closer
}

// extractIP extracts the client IP address from the request.
// Priority: X-Forwarded-For → X-Real-IP → RemoteAddr.
func extractIP(r *http.Request) string {
	if xff := r.Header.Get("X-Forwarded-For"); xff != "" {
		// X-Forwarded-For may contain a comma-separated list; take the first entry.
		parts := strings.SplitN(xff, ",", 2)
		return strings.TrimSpace(parts[0])
	}
	if xri := r.Header.Get("X-Real-IP"); xri != "" {
		return xri
	}
	// Strip port from RemoteAddr.
	addr := r.RemoteAddr
	if idx := strings.LastIndex(addr, ":"); idx != -1 {
		return addr[:idx]
	}
	return addr
}
