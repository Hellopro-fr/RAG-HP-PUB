package api

import (
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"strings"
	"unicode/utf8"

	"gorm.io/gorm"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/repository"
)

const (
	errOwnGroupMembership = "you cannot change your own group membership"
	errCallerIdentity     = "caller identity cannot be verified"
	errGroupsNotWired     = "user-groups not configured"
	maxGroupNameChars     = 100 // user_groups.name is varchar(100)
	maxEmailChars         = 255 // user_group_members.email is varchar(255)
	userGroupsPrefix      = "/api/v1/user-groups/"
)

// SetUserGroupRepo wires the repo behind /api/v1/user-groups and
// /api/v1/server-protected-groups (F3).
func (h *Handler) SetUserGroupRepo(repo *repository.UserGroupRepo) {
	h.userGroupRepo = repo
}

// groupName trims and validates a group name; ok=false means answer 400.
func groupName(raw string) (string, bool) {
	name := strings.TrimSpace(raw)
	return name, name != "" && utf8.RuneCountInString(name) <= maxGroupNameChars
}

// handleUserGroups routes /api/v1/user-groups (GET list, POST create).
func (h *Handler) handleUserGroups(w http.ResponseWriter, r *http.Request) {
	if h.userGroupRepo == nil {
		writeJSON(w, http.StatusServiceUnavailable, ErrorResponse{Error: errGroupsNotWired})
		return
	}
	switch r.Method {
	case http.MethodGet:
		groups, err := h.userGroupRepo.List()
		if err != nil {
			writeInternalErr(w, err)
			return
		}
		if groups == nil {
			groups = []db.UserGroup{}
		}
		writeJSON(w, http.StatusOK, groups)
	case http.MethodPost:
		name, ok := h.readGroupName(w, r)
		if !ok {
			return
		}
		g, err := h.userGroupRepo.Create(name, auth.UserEmailFromContext(r.Context()))
		if err != nil {
			writeGroupErr(w, err)
			return
		}
		writeJSON(w, http.StatusCreated, g)
	default:
		w.Header().Set("Allow", "GET, POST")
		http.Error(w, `{"error":"method not allowed"}`, http.StatusMethodNotAllowed)
	}
}

// handleUserGroupByPath routes everything under /api/v1/user-groups/:
//
//	{id}                     PATCH, DELETE
//	{id}/members             PUT
//	{id}/members/{email}     DELETE
//
// r.URL.Path is already URL-decoded, so an encoded email arrives decoded.
// Any other shape is 404.
func (h *Handler) handleUserGroupByPath(w http.ResponseWriter, r *http.Request) {
	if h.userGroupRepo == nil {
		writeJSON(w, http.StatusServiceUnavailable, ErrorResponse{Error: errGroupsNotWired})
		return
	}
	parts := strings.SplitN(strings.TrimPrefix(r.URL.Path, userGroupsPrefix), "/", 3)
	id := parts[0]
	switch {
	case id == "":
	case len(parts) == 1:
		h.handleUserGroupItem(w, r, id)
		return
	case parts[1] == "members" && len(parts) == 2:
		if r.Method != http.MethodPut {
			w.Header().Set("Allow", "PUT")
			http.Error(w, `{"error":"method not allowed"}`, http.StatusMethodNotAllowed)
			return
		}
		h.handleAddGroupMember(w, r, id)
		return
	case parts[1] == "members" && parts[2] != "":
		if r.Method != http.MethodDelete {
			w.Header().Set("Allow", "DELETE")
			http.Error(w, `{"error":"method not allowed"}`, http.StatusMethodNotAllowed)
			return
		}
		h.handleRemoveGroupMember(w, r, id, parts[2])
		return
	}
	writeJSON(w, http.StatusNotFound, ErrorResponse{Error: "not found"})
}

func (h *Handler) handleUserGroupItem(w http.ResponseWriter, r *http.Request, id string) {
	switch r.Method {
	case http.MethodPatch:
		name, ok := h.readGroupName(w, r)
		if !ok {
			return
		}
		g, err := h.userGroupRepo.Rename(id, name)
		if err != nil {
			writeGroupErr(w, err)
			return
		}
		writeJSON(w, http.StatusOK, g)
	case http.MethodDelete:
		if err := h.userGroupRepo.Delete(id); err != nil {
			writeGroupErr(w, err)
			return
		}
		// Deleting a group removes its members: record it like a membership change.
		log.Printf("[groups] %q deleted group %q", auth.UserEmailFromContext(r.Context()), id)
		w.WriteHeader(http.StatusNoContent)
	default:
		w.Header().Set("Allow", "PATCH, DELETE")
		http.Error(w, `{"error":"method not allowed"}`, http.StatusMethodNotAllowed)
	}
}

// readGroupName decodes {"name"} and validates it; it writes the 400 itself.
func (h *Handler) readGroupName(w http.ResponseWriter, r *http.Request) (string, bool) {
	var req struct {
		Name string `json:"name"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "invalid JSON: " + err.Error()})
		return "", false
	}
	name, ok := groupName(req.Name)
	if !ok {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "name is required and must be at most 100 characters"})
		return "", false
	}
	return name, true
}

// checkMemberEmail validates the email and enforces the own-email guard in
// that order, so a case/accent/control-character variant of the caller's own
// email is a 400 and never reaches the caller's row. It writes the error
// itself and returns the trimmed email.
func checkMemberEmail(w http.ResponseWriter, r *http.Request, raw string) (string, bool) {
	email := strings.TrimSpace(raw)
	if email == "" || len(email) > maxEmailChars {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "email is required and must be at most 255 characters"})
		return "", false
	}
	if !isPrintableASCII(email) {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: errNonASCIIEmail})
		return "", false
	}
	// Fail closed: MySQL folds "josé@x.fr" onto "jose@x.fr", but EqualFold does
	// not, so a caller email outside printable ASCII cannot be compared safely.
	caller := auth.UserEmailFromContext(r.Context())
	if caller == "" || !isPrintableASCII(caller) {
		writeJSON(w, http.StatusForbidden, ErrorResponse{Error: errCallerIdentity})
		return "", false
	}
	if strings.EqualFold(email, caller) {
		writeJSON(w, http.StatusForbidden, ErrorResponse{Error: errOwnGroupMembership})
		return "", false
	}
	return email, true
}

func (h *Handler) handleAddGroupMember(w http.ResponseWriter, r *http.Request, id string) {
	var req struct {
		Email string `json:"email"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "invalid JSON: " + err.Error()})
		return
	}
	email, ok := checkMemberEmail(w, r, req.Email)
	if !ok {
		return
	}
	actor := auth.UserEmailFromContext(r.Context())
	if err := h.userGroupRepo.AddMember(id, email, actor); err != nil {
		writeGroupErr(w, err)
		return
	}
	// %q escapes newlines, so a hostile value cannot forge a log line.
	log.Printf("[groups] %q added %q in group %q", actor, email, id)
	w.WriteHeader(http.StatusNoContent)
}

func (h *Handler) handleRemoveGroupMember(w http.ResponseWriter, r *http.Request, id, rawEmail string) {
	email, ok := checkMemberEmail(w, r, rawEmail)
	if !ok {
		return
	}
	if err := h.userGroupRepo.RemoveMember(id, email); err != nil {
		writeGroupErr(w, err)
		return
	}
	log.Printf("[groups] %q removed %q in group %q", auth.UserEmailFromContext(r.Context()), email, id)
	w.WriteHeader(http.StatusNoContent)
}

// writeInternalErr keeps driver text off the wire: log it, answer generically.
func writeInternalErr(w http.ResponseWriter, err error) {
	log.Printf("[groups] internal error: %v", err)
	writeJSON(w, http.StatusInternalServerError, ErrorResponse{Error: "internal error"})
}

// writeGroupErr maps repo errors to the §6 status codes.
func writeGroupErr(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, gorm.ErrRecordNotFound):
		writeJSON(w, http.StatusNotFound, ErrorResponse{Error: "not found"})
	case errors.Is(err, repository.ErrGroupNameTaken):
		writeJSON(w, http.StatusConflict, ErrorResponse{Error: "group name already taken"})
	case errors.Is(err, repository.ErrGroupInUse):
		writeJSON(w, http.StatusConflict, ErrorResponse{Error: "group is used as protected group by a server"})
	default:
		writeInternalErr(w, err)
	}
}

// handleServerProtectedGroups handles GET and PUT /api/v1/server-protected-groups.
func (h *Handler) handleServerProtectedGroups(w http.ResponseWriter, r *http.Request) {
	if h.userGroupRepo == nil {
		writeJSON(w, http.StatusServiceUnavailable, ErrorResponse{Error: errGroupsNotWired})
		return
	}
	switch r.Method {
	case http.MethodGet:
		serverID := strings.TrimSpace(r.URL.Query().Get("server_id"))
		if serverID == "" {
			writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "server_id is required"})
			return
		}
		gid, found, err := h.userGroupRepo.ProtectedGroup(serverID)
		if err != nil {
			writeInternalErr(w, err)
			return
		}
		var group *string
		if found {
			group = &gid
		}
		writeJSON(w, http.StatusOK, map[string]any{"server_id": serverID, "group_id": group})
	case http.MethodPut:
		h.handleSetProtectedGroup(w, r)
	default:
		w.Header().Set("Allow", "GET, PUT")
		http.Error(w, `{"error":"method not allowed"}`, http.StatusMethodNotAllowed)
	}
}

func (h *Handler) handleSetProtectedGroup(w http.ResponseWriter, r *http.Request) {
	var req struct {
		ServerID string `json:"server_id"`
		// GroupID stays raw so a missing key (400) differs from an explicit
		// null (remove): a typo must not silently drop the protection.
		GroupID json.RawMessage `json:"group_id"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "invalid JSON: " + err.Error()})
		return
	}
	serverID := strings.TrimSpace(req.ServerID)
	if serverID == "" || len(req.GroupID) == 0 {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "server_id and group_id (string or null) are required"})
		return
	}
	var groupID *string
	if err := json.Unmarshal(req.GroupID, &groupID); err != nil || (groupID != nil && strings.TrimSpace(*groupID) == "") {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "group_id must be a non-empty string or null"})
		return
	}
	if _, err := h.repo.GetByID(serverID); err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			writeJSON(w, http.StatusNotFound, ErrorResponse{Error: "unknown server_id"})
		} else {
			writeInternalErr(w, err)
		}
		return
	}
	actor := auth.UserEmailFromContext(r.Context())
	target := "none"
	if groupID == nil {
		if err := h.userGroupRepo.ClearProtectedGroup(serverID); err != nil {
			writeInternalErr(w, err)
			return
		}
	} else {
		target = strings.TrimSpace(*groupID)
		if err := h.userGroupRepo.SetProtectedGroup(serverID, target, actor); err != nil {
			writeGroupErr(w, err)
			return
		}
	}
	log.Printf("[groups] %q set protected group of server %q to %q", actor, serverID, target)
	w.WriteHeader(http.StatusNoContent)
}
