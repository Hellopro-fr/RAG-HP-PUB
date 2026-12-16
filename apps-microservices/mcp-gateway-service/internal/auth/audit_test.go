package auth

import (
	"bytes"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"mcp-gateway/internal/db"
)

// TestAuditMiddleware_PreservesFullBody is the regression for the
// "audit truncated body to 10 KB" bug. Before the fix the middleware
// pre-read up to auditMaxBodyBytes and replaced r.Body with the truncated
// copy, so any handler reading r.Body for a request larger than 10 KB
// silently saw a truncated payload — and the JSON unmarshal exploded
// with "unexpected end of JSON input".
//
// Sends a 32 KB POST through Wrap and asserts the inner handler reads
// the FULL body. The audit channel is left nil — the Wrap path takes
// the `default` branch on send, no panic.
func TestAuditMiddleware_PreservesFullBody(t *testing.T) {
	const bodySize = 32 * 1024
	payload := bytes.Repeat([]byte("A"), bodySize)

	var seen int
	inner := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got, err := io.ReadAll(r.Body)
		if err != nil {
			t.Fatalf("inner handler read body: %v", err)
		}
		seen = len(got)
		w.WriteHeader(http.StatusOK)
	})

	stub := &AuditMiddleware{ch: nil}
	wrapped := stub.Wrap(inner)

	r := httptest.NewRequest(http.MethodPost, "/api/v1/probe", bytes.NewReader(payload))
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	wrapped.ServeHTTP(w, r)

	if seen != bodySize {
		t.Fatalf("inner handler saw %d bytes; want %d (audit middleware truncated)", seen, bodySize)
	}
}

// TestCappedWriter_TruncatesAtMax verifies the helper writer drops bytes
// past `max` while reporting nil error so the upstream TeeReader keeps
// passing data through to the inner handler.
func TestCappedWriter_TruncatesAtMax(t *testing.T) {
	var buf bytes.Buffer
	cw := &cappedWriter{w: &buf, max: 5}
	n, err := cw.Write([]byte("hello world"))
	if err != nil {
		t.Fatalf("Write: %v", err)
	}
	if n != len("hello world") {
		t.Errorf("n=%d want=%d (writer must report full input length so TeeReader stays happy)", n, len("hello world"))
	}
	if buf.String() != "hello" {
		t.Errorf("buf=%q want=%q", buf.String(), "hello")
	}

	// Subsequent writes also no-op once the cap is hit.
	cw.Write([]byte("more"))
	if buf.String() != "hello" {
		t.Errorf("buf after second write=%q want=%q", buf.String(), "hello")
	}
}

// TestSanitizeBody_RedactsSensitiveValues quickly exercises the existing
// sanitizer so the import-doc fix doesn't regress redaction of secrets
// in the audit log.
func TestSanitizeBody_RedactsSensitiveValues(t *testing.T) {
	in := `{"username":"admin","password":"hunter2","token":"abc123"}`
	out := sanitizeBody(in)
	if strings.Contains(out, "hunter2") {
		t.Errorf("password not redacted: %q", out)
	}
	if strings.Contains(out, "abc123") {
		t.Errorf("token not redacted: %q", out)
	}
	if !strings.Contains(out, `"admin"`) {
		t.Errorf("username unexpectedly redacted: %q", out)
	}
}

const wantBodyNotRecorded = "[body not recorded: not valid JSON or over 10 KB]"

// The request shapes below are the ones the API really receives: server
// create/update, .mcp.json import, template import, OAuth2 login.
// Wanted keys are in alphabetical order, as encoding/json writes maps.
func TestSanitizeBody_HidesSensitiveValues(t *testing.T) {
	tests := []struct {
		name string
		in   string
		want string
	}{
		{
			"header map",
			`{"auth_headers":{"X-Api-Key":"FAKE1","X-Custom":"FAKE2"},"name":"srv"}`,
			`{"auth_headers":"***","name":"srv"}`,
		},
		{
			"api_key",
			`{"api_key":"FAKE1","name":"srv"}`,
			`{"api_key":"***","name":"srv"}`,
		},
		{
			"same key in two objects",
			`{"a":{"token":"FAKE1"},"b":{"token":"FAKE2"}}`,
			`{"a":{"token":"***"},"b":{"token":"***"}}`,
		},
		{
			"same key twice in one object",
			`{"token":"FAKE1","token":"FAKE2"}`,
			`{"token":"***"}`,
		},
		{
			"nested array",
			`{"templates":[{"slug":"a"},[{"clientSecret":"FAKE1"}]]}`,
			`{"templates":[{"slug":"a"},[{"clientSecret":"***"}]]}`,
		},
		{
			"array at the top level",
			`[{"private-key":"FAKE1"}]`,
			`[{"private-key":"***"}]`,
		},
		{
			"values that are not strings",
			`{"cookies":["FAKE1"],"credentials":null,"password":12345,"secret":true}`,
			`{"cookies":"***","credentials":"***","password":"***","secret":"***"}`,
		},
		{
			"upper case",
			`{"AUTHORIZATION":{"v":"FAKE1"},"X-API-KEY":"FAKE2"}`,
			`{"AUTHORIZATION":"***","X-API-KEY":"***"}`,
		},
		{
			"escaped quote in the value",
			`{"password":"FAKE1\"FAKE2"}`,
			`{"password":"***"}`,
		},
		{
			"mcp.json import: args, env and headers",
			`{"mcpServers":{"s":{"args":["--key","FAKE1"],"command":"npx","env":{"K":"FAKE2"},"headers":{"H":"FAKE1"}}}}`,
			`{"mcpServers":{"s":{"args":"***","command":"npx","env":"***","headers":"***"}}}`,
		},
		{
			"prefixed args and headers",
			`{"mcp_args":["FAKE1"],"mcp_headers":{"H":"FAKE2"},"stdio_args":["FAKE1"]}`,
			`{"mcp_args":"***","mcp_headers":"***","stdio_args":"***"}`,
		},
		{
			"prefixed env",
			`{"default_env":{"K":"FAKE1"},"extra_env":{"K":"FAKE2"},"mcp_env":{"K":"FAKE1"}}`,
			`{"default_env":"***","extra_env":"***","mcp_env":"***"}`,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := sanitizeBody(tt.in); got != tt.want {
				t.Errorf("sanitizeBody(%s)\n got %s\nwant %s", tt.in, got, tt.want)
			}
		})
	}
}

func TestSanitizeBody_RefusesWhatIsNotOneJSONValue(t *testing.T) {
	tests := map[string]string{
		"form body":     `username=admin&password=FAKE1`,
		"cut JSON":      `{"name":"srv","auth_headers":{"X-Api-Key":"FAKE1`,
		"trailing data": `{"name":"srv"} {"password":"FAKE1"}`,
		"trailing text": `{"name":"srv"} FAKE1`,
	}
	for name, in := range tests {
		t.Run(name, func(t *testing.T) {
			if got := sanitizeBody(in); got != wantBodyNotRecorded {
				t.Errorf("got %s, want the placeholder", got)
			}
		})
	}
}

// A body over the audit limit is cut before sanitizeBody sees it. The stored
// entry must be the placeholder, and the handler must still get every byte.
func TestSanitizeBody_BodyOverLimitIsNotStored(t *testing.T) {
	body := `{"api_key":"FAKE1","description":"` + strings.Repeat("A", auditMaxBodyBytes) + `"}`
	var seen string
	inner := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got, err := io.ReadAll(r.Body)
		if err != nil {
			t.Errorf("inner handler read body: %v", err)
		}
		seen = string(got)
	})
	m := &AuditMiddleware{ch: make(chan *db.AuditLog, 1)}

	r := httptest.NewRequest(http.MethodPost, "/api/v1/servers", strings.NewReader(body))
	m.Wrap(inner).ServeHTTP(httptest.NewRecorder(), r)

	if seen != body {
		t.Errorf("handler saw %d bytes, want the %d bytes unchanged", len(seen), len(body))
	}
	if got := (<-m.ch).RequestBody; got != wantBodyNotRecorded {
		t.Errorf("stored body starts with %.60q, want the placeholder", got)
	}
}

func TestSanitizeBody_KeepsHarmlessBody(t *testing.T) {
	for _, in := range []string{
		``,
		`{"connect_timeout_ms":12345678901234567890,"is_active":true,"name":"<srv> & é","ratio":1.50,"tags":["a",null],"url":"https://example.test/?a=1&b=2"}`,
	} {
		if got := sanitizeBody(in); got != in {
			t.Errorf("harmless body changed:\n got %s\nwant %s", got, in)
		}
	}
}

// auditEntry returns the entry stored for a request answered with status and body.
func auditEntry(r *http.Request, status int, body string) *db.AuditLog {
	m := &AuditMiddleware{ch: make(chan *db.AuditLog, 1)}
	m.Wrap(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(status)
		io.WriteString(w, body)
	})).ServeHTTP(httptest.NewRecorder(), r)
	return <-m.ch
}

func TestAuditMiddleware_HidesSecretsInErrorResponse(t *testing.T) {
	for body, want := range map[string]string{
		`{"error":"unreachable","server":{"mcp_args":["FAKE1"],"mcp_env":{"K":"FAKE2"}}}`: `{"error":"unreachable","server":{"mcp_args":"***","mcp_env":"***"}}`,
		`{"error":"` + strings.Repeat("A", auditMaxBodyBytes) + `"}`:                      wantBodyNotRecorded,
		"token FAKE1 refused": wantBodyNotRecorded,
		"":                    "",
	} {
		r := httptest.NewRequest(http.MethodPost, "/api/v1/servers/s1/discover", nil)
		if got := auditEntry(r, http.StatusBadGateway, body).ResponseBody; got != want {
			t.Errorf("stored response of %.60q = %.100q, want %.100q", body, got, want)
		}
	}
}

// MySQL refuses the whole entry when one value is longer than its column.
func TestAuditMiddleware_CutsValuesToColumnSize(t *testing.T) {
	long := strings.Repeat("\u00e9", 600)
	r := httptest.NewRequest(http.MethodPut, "/api/v1/servers", nil)
	r.URL.Path = "/api/v1/" + long + "/" + long + "/" + long
	r.Header.Set("X-Forwarded-For", long)

	e := auditEntry(r, http.StatusOK, "")
	for name, f := range map[string]struct {
		got string
		max int
	}{
		"action":        {e.Action, 50},
		"resource_type": {e.ResourceType, 50},
		"resource_id":   {e.ResourceID, 255},
		"request_path":  {e.RequestPath, 500},
		"ip_address":    {e.IPAddress, 45},
	} {
		if n := utf8.RuneCountInString(f.got); n != f.max || !utf8.ValidString(f.got) {
			t.Errorf("%s has %d characters (valid UTF-8: %v), want %d", name, n, utf8.ValidString(f.got), f.max)
		}
	}

	r = httptest.NewRequest("LONGMETHOD-"+strings.Repeat("A", 60), "/mcp", nil)
	if e := auditEntry(r, http.StatusOK, ""); len(e.RequestMethod) != 10 || len(e.Action) != 50 {
		t.Errorf("method %q and action %q do not fit their columns", e.RequestMethod, e.Action)
	}

	r = httptest.NewRequest(http.MethodPut, "/api/v1/servers/s1/enable", nil)
	r.URL.Path = "/api/v1/servers/s\xff1/enable"
	if e := auditEntry(r, http.StatusOK, ""); e.Action != "update.enable" || !utf8.ValidString(e.ResourceID+e.RequestPath) {
		t.Errorf("action %q, resource %q, path %q: want valid UTF-8", e.Action, e.ResourceID, e.RequestPath)
	}
}

// The Content-Type comes from the caller: stored as it is, it could make MySQL
// refuse the entry.
func TestAuditMiddleware_MultipartHeaderIsNotStored(t *testing.T) {
	r := httptest.NewRequest(http.MethodPost, "/api/v1/servers", strings.NewReader("x"))
	r.Header.Set("Content-Type", "multipart/form-data; boundary=\xff"+strings.Repeat("A", 70000))
	if got := auditEntry(r, http.StatusOK, "").RequestBody; got != "[multipart upload]" {
		t.Errorf("stored body starts with %.60q, want [multipart upload]", got)
	}
}

// Audit wraps the sign-in middleware, which puts the email in a copy of the
// request that audit never sees.
func TestAuditMiddleware_RecordsWhoActed(t *testing.T) {
	const secret, email = "test-secret", "admin@example.com"
	token, err := SignJWT(secret, Claims{Email: email, Exp: time.Now().Add(time.Hour).Unix()})
	if err != nil {
		t.Fatal(err)
	}
	setCookie := func(token string) string {
		w := httptest.NewRecorder()
		if err := SetSession(w, secret, SessionData{Email: email, Token: token}, false); err != nil {
			t.Fatal(err)
		}
		return w.Header().Get("Set-Cookie")
	}
	var seen string
	m := &AuditMiddleware{ch: make(chan *db.AuditLog, 1)}
	h := m.Wrap(Middleware(Config{Enabled: true, JWTSecret: secret}, nil)(
		http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) { seen = UserEmailFromContext(r.Context()) })))

	// In this order: a refused request must not get the author of the previous one.
	for _, tc := range []struct{ name, header, value, want string }{
		{"bearer token", "Authorization", "Bearer " + token, email},
		{"session cookie", "Cookie", setCookie(token), email},
		{"session with a bad token", "Cookie", setCookie("bad"), ""},
		{"not signed in", "X-None", "", ""},
	} {
		seen = ""
		r := httptest.NewRequest(http.MethodPost, "/api/v1/servers", nil)
		r.Header.Set(tc.header, tc.value)
		h.ServeHTTP(httptest.NewRecorder(), r)

		if got := (<-m.ch).UserEmail; got != tc.want || seen != tc.want {
			t.Errorf("%s: stored %q, handler saw %q, want %q", tc.name, got, seen, tc.want)
		}
	}
}
