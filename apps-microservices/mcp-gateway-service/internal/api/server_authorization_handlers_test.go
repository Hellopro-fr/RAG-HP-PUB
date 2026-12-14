package api

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"mcp-gateway/internal/repository"
)

// TestHandleListServerAuthorizations_NoRepo verifies the 503 fallback when the
// repo is not wired, so the route stays mountable in deployments that do not
// enable the feature yet.
func TestHandleListServerAuthorizations_NoRepo(t *testing.T) {
	h := &Handler{}
	req := httptest.NewRequest(http.MethodGet, "/api/v1/server-authorizations", nil)
	rec := httptest.NewRecorder()
	h.handleListServerAuthorizations(rec, req)
	if rec.Code != http.StatusServiceUnavailable {
		t.Errorf("expected 503, got %d", rec.Code)
	}
}

// TestHandleCreateServerAuthorization_NoRepo verifies the 503 fallback on POST.
func TestHandleCreateServerAuthorization_NoRepo(t *testing.T) {
	h := &Handler{}
	req := httptest.NewRequest(http.MethodPost, "/api/v1/server-authorizations",
		strings.NewReader(`{"server_id":"s","email":"e@x"}`))
	rec := httptest.NewRecorder()
	h.handleCreateServerAuthorization(rec, req)
	if rec.Code != http.StatusServiceUnavailable {
		t.Errorf("expected 503, got %d", rec.Code)
	}
}

// TestHandleDeleteServerAuthorization_NoRepo verifies the 503 fallback on DELETE.
func TestHandleDeleteServerAuthorization_NoRepo(t *testing.T) {
	h := &Handler{}
	req := httptest.NewRequest(http.MethodDelete,
		"/api/v1/server-authorizations/srv-1/alice@example.com", nil)
	rec := httptest.NewRecorder()
	h.handleDeleteServerAuthorization(rec, req)
	if rec.Code != http.StatusServiceUnavailable {
		t.Errorf("expected 503, got %d", rec.Code)
	}
}

// TestServerAuthorizationNoSelfGrant: a grant resolves to Leexi level "all"
// when the user has no level row, so the caller must not grant themselves.
func TestServerAuthorizationNoSelfGrant(t *testing.T) {
	h, _, gdb := newAccessLevelTestEnv(t)
	if err := gdb.Exec(`CREATE TABLE server_authorizations (
		server_id TEXT NOT NULL, email TEXT NOT NULL,
		created_by TEXT NOT NULL DEFAULT '', created_at datetime,
		PRIMARY KEY (server_id, email))`).Error; err != nil {
		t.Fatalf("create table: %v", err)
	}
	authRepo := repository.NewServerAuthorizationRepo(gdb)
	h.SetServerAuthorizationRepo(authRepo)

	cases := []struct {
		name, server, email string
		wantCode            int
		wantErr             string
		wantRow             bool
	}{
		{"own email on leexi", "srv-leexi", testCallerEmail, 403, "you cannot grant yourself access", false},
		{"own email on another server", "srv-other", testCallerEmail, 403, "you cannot grant yourself access", false},
		{"own email other case", "srv-leexi", "Admin@Example.COM", 403, "you cannot grant yourself access", false},
		{"control char alias", "srv-leexi", testCallerEmail + "\u0001", 400, errNonASCIIEmail, false},
		{"another email", "srv-leexi", "bob@example.com", 201, "", true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			b, _ := json.Marshal(map[string]string{"server_id": tc.server, "email": tc.email})
			body := string(b)
			rec := httptest.NewRecorder()
			h.handleCreateServerAuthorization(rec, adminRequest(http.MethodPost, "/api/v1/server-authorizations", body))
			if rec.Code != tc.wantCode {
				t.Fatalf("code = %d, want %d (%s)", rec.Code, tc.wantCode, rec.Body.String())
			}
			if tc.wantErr != "" && !strings.Contains(rec.Body.String(), tc.wantErr) {
				t.Errorf("body = %s, want error %q", rec.Body.String(), tc.wantErr)
			}
			if got := authRepo.IsAuthorized(tc.server, tc.email); got != tc.wantRow {
				t.Errorf("row present = %v, want %v", got, tc.wantRow)
			}
		})
	}
}
