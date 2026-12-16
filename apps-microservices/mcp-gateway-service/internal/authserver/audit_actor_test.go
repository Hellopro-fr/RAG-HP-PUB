package authserver

import (
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"gorm.io/driver/sqlite"
	"gorm.io/gorm"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/repository"
)

// The OAuth2 authorize API is public for the sign-in middleware and reads the
// session itself, so it must name the author of the audit entry itself.
func TestAuthorizeAPI_AuditRecordsWhoActed(t *testing.T) {
	const email = "user@example.com"
	s := newTestAuthServer(t)
	clientID, redirectURI := seedTestOAuth2Client(t, s)
	login := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Write([]byte(`{"success":true,"email":"` + email + `","display_name":"User"}`))
	}))
	defer login.Close()
	s.authURL = login.URL
	token, err := auth.SignJWT(s.jwtSecret, auth.Claims{Email: email, Exp: time.Now().Add(time.Hour).Unix()})
	if err != nil {
		t.Fatal(err)
	}
	cookie := httptest.NewRecorder()
	if err := auth.SetSession(cookie, s.jwtSecret, auth.SessionData{Email: email, Token: token}, false); err != nil {
		t.Fatal(err)
	}
	session := cookie.Header().Get("Set-Cookie")
	body := `{"username":"u","password":"p","client_id":"` + clientID + `","redirect_uri":"` + redirectURI + `"}`

	for name, tc := range map[string]struct {
		handler      http.HandlerFunc
		cookie, want string
	}{
		"consent, signed in": {s.handleAuthorizeConsent, session, email},
		"consent, anonymous": {s.handleAuthorizeConsent, "", ""},
		"login":              {s.handleAuthorizeLogin, "", email},
	} {
		t.Run(name, func(t *testing.T) {
			gdb, err := gorm.Open(sqlite.Open(filepath.Join(t.TempDir(), "audit.db")), &gorm.Config{})
			if err != nil {
				t.Fatal(err)
			}
			if err := gdb.AutoMigrate(&db.AuditLog{}); err != nil {
				t.Fatal(err)
			}
			r := httptest.NewRequest(http.MethodPost, "/api/v1/oauth2/authorize/x", strings.NewReader(body))
			r.Header.Set("Cookie", tc.cookie)
			auth.NewAuditMiddleware(repository.NewAuditRepo(gdb)).Wrap(tc.handler).ServeHTTP(httptest.NewRecorder(), r)

			var authors []string
			for end := time.Now().Add(5 * time.Second); len(authors) == 0 && time.Now().Before(end); time.Sleep(10 * time.Millisecond) {
				gdb.Model(&db.AuditLog{}).Pluck("user_email", &authors)
			}
			if len(authors) != 1 || authors[0] != tc.want {
				t.Errorf("stored authors %q, want one %q", authors, tc.want)
			}
		})
	}
}
