package sso

import (
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"
	"time"

	"gorm.io/driver/sqlite"
	"gorm.io/gorm"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/repository"
)

// Compile-only smoke test for the middleware constructor wiring.
// Full integration coverage lives in cmd/server end-to-end tests.
func TestNewMiddleware(t *testing.T) {
	mw := NewMiddleware(nil, nil, nil, false)
	if mw == nil {
		t.Fatal("expected non-nil middleware")
	}
}

func TestHandler_AuditRecordsWhoActed(t *testing.T) {
	gdb, err := gorm.Open(sqlite.Open(filepath.Join(t.TempDir(), "test.db")), &gorm.Config{})
	if err != nil {
		t.Fatal(err)
	}
	// SQLite cannot read the datetime(3) columns that AutoMigrate would create.
	if err := gdb.Exec(`CREATE TABLE sso_sessions (id text, user_id integer, sub text, email text, access_token blob,
		refresh_token blob, access_exp datetime, refresh_exp datetime, created_at datetime, last_seen_at datetime,
		user_agent text, client_ip text)`).Error; err != nil {
		t.Fatal(err)
	}
	if err := gdb.AutoMigrate(&db.AuditLog{}); err != nil {
		t.Fatal(err)
	}
	in := time.Now().Add(time.Hour)
	sessions := repository.NewSSOSessionRepo(gdb)
	if err := sessions.Create(&db.SSOSession{ID: "s1", Email: "admin@example.com", AccessToken: []byte("x"),
		RefreshToken: []byte("x"), AccessExp: in, RefreshExp: in, LastSeenAt: time.Now()}); err != nil {
		t.Fatal(err)
	}
	signIn := NewMiddleware(&Client{}, sessions, nil, false)
	h := auth.NewAuditMiddleware(repository.NewAuditRepo(gdb)).Wrap(signIn.Handler(http.NotFoundHandler()))

	r := httptest.NewRequest(http.MethodPost, "/api/v1/servers", nil)
	cookie := httptest.NewRecorder()
	SetSessionCookie(cookie, "s1", false)
	r.Header.Set("Cookie", cookie.Header().Get("Set-Cookie"))
	h.ServeHTTP(httptest.NewRecorder(), r)

	var rows []db.AuditLog
	for end := time.Now().Add(5 * time.Second); len(rows) == 0 && time.Now().Before(end); time.Sleep(10 * time.Millisecond) {
		gdb.Select("user_email", "response_status").Find(&rows)
	}
	if len(rows) != 1 || rows[0].ResponseStatus != http.StatusNotFound || rows[0].UserEmail != "admin@example.com" {
		t.Errorf("stored entries %+v, want one 404 by admin@example.com", rows)
	}
}
