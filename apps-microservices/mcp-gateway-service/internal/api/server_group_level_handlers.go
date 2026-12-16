package api

import (
	"encoding/json"
	"errors"
	"log"
	"math"
	"net/http"
	"strconv"
	"strings"

	"gorm.io/gorm"

	"mcp-gateway/internal/accountdir"
	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/repository"
)

// SetServerGroupLevels wires the repo and the account-service directory used by
// the /api/v1/server-group-levels admin endpoints. Pass the same directory
// client as the group rule, so there is one cache.
func (h *Handler) SetServerGroupLevels(repo *repository.ServerGroupLevelRepo, dir *accountdir.Client) {
	h.groupLevelRepo = repo
	h.groupDir = dir
}

// groupLevelDTO is one (group, rank, level) entry, as read and written by the API.
type groupLevelDTO struct {
	GroupID string `json:"group_id"`
	Rank    int    `json:"rank"`
	Level   string `json:"level"`
}

type groupInfoDTO struct {
	ID          string `json:"id"`
	Name        string `json:"name"`
	MemberCount int    `json:"member_count"`
}

// SetServerGroupLevelsRequest is the body for PUT /api/v1/server-group-levels.
// Levels is a pointer so a missing key (nil) differs from [] (remove the list).
type SetServerGroupLevelsRequest struct {
	ServerID string           `json:"server_id"`
	Levels   *[]groupLevelDTO `json:"levels"`
}

func (h *Handler) groupLevelsWired() bool { return h.groupLevelRepo != nil && h.groupDir != nil }

// handleListServerGroupLevels handles GET /api/v1/server-group-levels?server_id=<id>.
// "groups" is the directory; "levels" is every stored row, including those of
// groups that no longer exist, so the UI can show and remove them.
func (h *Handler) handleListServerGroupLevels(w http.ResponseWriter, r *http.Request) {
	if !h.groupLevelsWired() {
		writeJSON(w, http.StatusServiceUnavailable, ErrorResponse{Error: "server-group-levels not configured"})
		return
	}
	serverID := strings.TrimSpace(r.URL.Query().Get("server_id"))
	if serverID == "" {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "server_id is required"})
		return
	}
	groups, err := h.groupDir.Groups()
	if err != nil {
		writeDirectoryErr(w, err)
		return
	}
	rows, err := h.groupLevelRepo.ListByServer(serverID)
	if err != nil {
		writeInternalErr(w, err)
		return
	}
	resp := struct {
		Groups []groupInfoDTO  `json:"groups"`
		Levels []groupLevelDTO `json:"levels"`
	}{Groups: make([]groupInfoDTO, 0, len(groups)), Levels: make([]groupLevelDTO, 0, len(rows))}
	for _, g := range groups {
		resp.Groups = append(resp.Groups, groupInfoDTO{ID: g.ID, Name: g.Name, MemberCount: len(g.Members)})
	}
	for _, row := range rows {
		resp.Levels = append(resp.Levels, groupLevelDTO{GroupID: row.GroupID, Rank: row.Rank, Level: row.Level})
	}
	writeJSON(w, http.StatusOK, resp)
}

// handleSetServerGroupLevels handles PUT /api/v1/server-group-levels: the body
// replaces the whole list of the server.
func (h *Handler) handleSetServerGroupLevels(w http.ResponseWriter, r *http.Request) {
	if !h.groupLevelsWired() {
		writeJSON(w, http.StatusServiceUnavailable, ErrorResponse{Error: "server-group-levels not configured"})
		return
	}
	var req SetServerGroupLevelsRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "invalid JSON: " + err.Error()})
		return
	}
	req.ServerID = strings.TrimSpace(req.ServerID)
	if req.ServerID == "" {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "server_id is required"})
		return
	}
	// A missing key must never clear the list: only an explicit [] does.
	if req.Levels == nil {
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "levels is required (use [] to remove the list)"})
		return
	}
	levels := *req.Levels
	seen := make(map[string]bool, len(levels))
	for _, l := range levels {
		switch {
		case l.GroupID == "":
			writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "group_id is required"})
			return
		case l.Rank < 1 || l.Rank > math.MaxInt32: // rank_no is an INT column
			writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "rank must be between 1 and 2147483647"})
			return
		case !db.ValidAccessLevel(l.Level):
			writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "level must be deny, self, team or all"})
			return
		case seen[l.GroupID]: // exact Go comparison: ids are compared the same way by GroupAccess
			writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "duplicate group_id " + strconv.Quote(l.GroupID)})
			return
		}
		seen[l.GroupID] = true
	}

	srv, err := h.repo.GetByID(req.ServerID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		writeJSON(w, http.StatusNotFound, ErrorResponse{Error: "unknown server_id"})
		return
	}
	if err != nil {
		writeInternalErr(w, err)
		return
	}
	if srv.ToolPrefix != "leexi" { // v1: groups have a meaning on the Leexi server only
		writeJSON(w, http.StatusBadRequest, ErrorResponse{Error: "group levels are supported on the Leexi server only"})
		return
	}

	// An id the directory does not know makes GroupAccess refuse every Leexi
	// call, so each id must match one of the directory exactly (the database
	// collation would fold case and accents). [] needs no directory.
	if len(levels) > 0 {
		groups, err := h.groupDir.Groups()
		if err != nil {
			writeDirectoryErr(w, err)
			return
		}
		known := make(map[string]bool, len(groups))
		for _, g := range groups {
			known[g.ID] = true
		}
		for _, l := range levels {
			if !known[l.GroupID] {
				writeJSON(w, http.StatusNotFound, ErrorResponse{Error: "unknown group_id " + strconv.Quote(l.GroupID)})
				return
			}
		}
	}

	caller := auth.UserEmailFromContext(r.Context())
	rows := make([]db.ServerGroupLevel, len(levels))
	var changes strings.Builder
	for i, l := range levels {
		rows[i] = db.ServerGroupLevel{GroupID: l.GroupID, Rank: l.Rank, Level: l.Level, CreatedBy: caller}
		changes.WriteString(" " + l.GroupID + "=" + strconv.Itoa(l.Rank) + "/" + l.Level)
	}
	if err := h.groupLevelRepo.Replace(srv.ID, rows); err != nil {
		writeInternalErr(w, err)
		return
	}
	log.Printf("[groups] %s set group levels of server %s:%s", caller, srv.ID, changes.String())
	w.WriteHeader(http.StatusNoContent)
}

// writeDirectoryErr answers 502 and logs the cause; the cause stays off the wire.
func writeDirectoryErr(w http.ResponseWriter, err error) {
	log.Printf("[groups] account-service directory unavailable: %v", err)
	writeJSON(w, http.StatusBadGateway, ErrorResponse{Error: "account-service directory unavailable"})
}
