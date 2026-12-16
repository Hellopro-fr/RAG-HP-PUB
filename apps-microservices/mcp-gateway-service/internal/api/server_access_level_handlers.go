package api

import (
	"encoding/json"
	"log"
	"net/http"
	"strings"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/repository"
)

const (
	errOwnAccessLevel = "you cannot change your own access level"
	errNonASCIIEmail  = "email must be printable ASCII"
	// errCallerIdentity fails closed: MySQL folds "josé@x.fr" onto "jose@x.fr", but
	// EqualFold does not, so a caller email outside printable ASCII cannot be
	// compared safely.
	errCallerIdentity = "caller identity cannot be verified"
)

// isPrintableASCII guards the own-email check: MySQL's default utf8mb4
// collation ignores accents and control characters, so an alias such as
// "ädmin@x" or "admin@x\x01" would match the caller's own row although
// strings.EqualFold says it differs. Every byte must be in 0x21..0x7E.
func isPrintableASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < 0x21 || s[i] > 0x7e {
			return false
		}
	}
	return true
}

// writeInternalErr keeps driver text off the wire: log it, answer generically.
func writeInternalErr(w http.ResponseWriter, err error) {
	log.Printf("[groups] internal error: %v", err)
	writeJSON(w, http.StatusInternalServerError, ErrorResponse{Error: "internal error"})
}

// SetServerAccessLevelRepo wires the per-user access level repo used by the
// /api/v1/server-access-levels admin endpoints.
func (h *Handler) SetServerAccessLevelRepo(repo *repository.ServerAccessLevelRepo) {
	h.accessLevelRepo = repo
}

// SetServerAccessLevelRequest is the body for PUT /api/v1/server-access-levels.
type SetServerAccessLevelRequest struct {
	ServerID string `json:"server_id"`
	Email    string `json:"email"`
	Level    string `json:"level"`
}

// handleListServerAccessLevels handles GET /api/v1/server-access-levels?server_id=<id>.
func (h *Handler) handleListServerAccessLevels(w http.ResponseWriter, r *http.Request) {
	if h.accessLevelRepo == nil {
		writeJSON(w, http.StatusServiceUnavailable, ErrorResponse{Error: "server-access-levels not configured"})
		return
	}
	serverID := strings.TrimSpace(r.URL.Query().Get("server_id"))
	if serverID == "" {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "server_id is required"})
		return
	}
	rows, err := h.accessLevelRepo.ListByServer(serverID)
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, ErrorResponse{Error: "list failed: " + err.Error()})
		return
	}
	if rows == nil {
		rows = []db.ServerAccessLevel{}
	}
	writeJSON(w, http.StatusOK, map[string][]db.ServerAccessLevel{"levels": rows})
}

// handleSetServerAccessLevel handles PUT /api/v1/server-access-levels (upsert).
func (h *Handler) handleSetServerAccessLevel(w http.ResponseWriter, r *http.Request) {
	if h.accessLevelRepo == nil {
		writeJSON(w, http.StatusServiceUnavailable, ErrorResponse{Error: "server-access-levels not configured"})
		return
	}
	var req SetServerAccessLevelRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "invalid JSON: " + err.Error()})
		return
	}
	req.ServerID = strings.TrimSpace(req.ServerID)
	req.Email = strings.TrimSpace(req.Email)
	if req.ServerID == "" || req.Email == "" {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "server_id and email are required"})
		return
	}
	if !isPrintableASCII(req.Email) {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: errNonASCIIEmail})
		return
	}
	if !db.ValidAccessLevel(req.Level) {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "level must be deny, self, team or all"})
		return
	}
	caller := auth.UserEmailFromContext(r.Context())
	if caller == "" || !isPrintableASCII(caller) { // see errCallerIdentity
		writeJSON(w, http.StatusForbidden, ErrorResponse{Error: errCallerIdentity})
		return
	}
	if strings.EqualFold(req.Email, caller) {
		writeJSON(w, http.StatusForbidden, ErrorResponse{Error: errOwnAccessLevel})
		return
	}
	srv, err := h.repo.GetByID(req.ServerID)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "unknown server_id"})
		return
	}
	// v1: levels have a meaning on the Leexi server only.
	if srv.ToolPrefix != "leexi" {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "access levels are supported on the Leexi server only"})
		return
	}

	row := &db.ServerAccessLevel{
		ServerID:  req.ServerID,
		Email:     req.Email,
		Level:     req.Level,
		CreatedBy: caller,
	}
	if err := h.accessLevelRepo.Upsert(row); err != nil {
		writeJSON(w, http.StatusInternalServerError, ErrorResponse{Error: "save failed: " + err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, row)
}

// handleDeleteServerAccessLevel handles
// DELETE /api/v1/server-access-levels/{server_id}/{email}.
func (h *Handler) handleDeleteServerAccessLevel(w http.ResponseWriter, r *http.Request) {
	if h.accessLevelRepo == nil {
		writeJSON(w, http.StatusServiceUnavailable, ErrorResponse{Error: "server-access-levels not configured"})
		return
	}
	rest := strings.TrimPrefix(r.URL.Path, "/api/v1/server-access-levels/")
	parts := strings.SplitN(rest, "/", 2)
	if len(parts) != 2 || parts[0] == "" || parts[1] == "" {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "expected /server-access-levels/{server_id}/{email}"})
		return
	}
	email := strings.TrimSpace(parts[1])
	if !isPrintableASCII(email) {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: errNonASCIIEmail})
		return
	}
	caller := auth.UserEmailFromContext(r.Context())
	if caller == "" || !isPrintableASCII(caller) { // see errCallerIdentity
		writeJSON(w, http.StatusForbidden, ErrorResponse{Error: errCallerIdentity})
		return
	}
	if strings.EqualFold(email, caller) {
		writeJSON(w, http.StatusForbidden, ErrorResponse{Error: errOwnAccessLevel})
		return
	}
	if err := h.accessLevelRepo.Delete(parts[0], email); err != nil {
		writeJSON(w, http.StatusInternalServerError, ErrorResponse{Error: "delete failed: " + err.Error()})
		return
	}
	w.WriteHeader(http.StatusNoContent)
}
