package oauth2

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"mcp-gateway/internal/scopetoken"
)

func TestCombinedMiddleware_CreatorEmail(t *testing.T) {
	const secret = "test-jwt-secret"
	tests := []struct {
		name      string
		endUser   string // "" = client_credentials, else authorization_code
		createdBy string
		leexiMode string
		want      string
		wantOK    bool
	}{
		{"client_credentials", "", "alice@example.com", "", "alice@example.com", true},
		{"client_credentials leexi none", "", "alice@example.com", "none", "alice@example.com", true},
		{"authorization_code", "bob@example.com", "alice@example.com", "", "alice@example.com", true},
		{"empty created_by", "", "", "", "", false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			jwt, _, err := IssueAccessToken(secret, "client-test", tt.endUser, 3600)
			if err != nil {
				t.Fatal(err)
			}
			c := NewCache(time.Minute)
			c.Set("client-test", &CachedClient{
				ID: "client-test", ServerIDs: map[string]bool{"s": true}, IsActive: true,
				CreatedBy: tt.createdBy, LeexiFilterMode: tt.leexiMode,
			})
			mw := CombinedMiddleware(c, nil, scopetoken.NewCache(time.Minute), nil, nil, secret, "https://gw.example", nil)
			req := httptest.NewRequest(http.MethodGet, "/mcp", nil)
			req.Header.Set("Authorization", "Bearer "+jwt)
			rec := httptest.NewRecorder()
			called := false
			mw(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				called = true
				got, ok := scopetoken.CreatorEmailFromContext(r.Context())
				if got != tt.want || ok != tt.wantOK {
					t.Errorf("got (%q,%v), want (%q,%v)", got, ok, tt.want, tt.wantOK)
				}
			})).ServeHTTP(rec, req)
			if !called {
				t.Fatalf("downstream not reached, status=%d", rec.Code)
			}
		})
	}
}
