package authserver

import (
	"bytes"
	"encoding/json"
	"log"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"mcp-gateway/internal/db"
	oauth2pkg "mcp-gateway/internal/oauth2"
	"mcp-gateway/internal/repository"
)

// A token with no end-user email counts as its creator downstream, so the two
// grants that act for a user refuse an empty or blank email (F3 TODO 9).
func TestToken_EmptyEmail(t *testing.T) {
	const (
		rawCode    = "raw-code"
		rawRefresh = "raw-refresh"
		verifier   = "verifier-0123456789-0123456789-0123456789-0123"
	)

	for _, grant := range []string{"authorization_code", "refresh_token"} {
		for name, email := range map[string]string{"empty": "", "blank": " \t ", "normal": "alice@example.com"} {
			t.Run(grant+"/"+name, func(t *testing.T) {
				g := setupAuthorizeTestDB(t)
				for _, ddl := range []string{
					`CREATE TABLE oauth2_authorization_codes (
						code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, user_email TEXT NOT NULL,
						redirect_uri TEXT NOT NULL, code_challenge TEXT NOT NULL, scope TEXT,
						expires_at DATETIME NOT NULL, used_at DATETIME, created_at DATETIME
					)`,
					`CREATE TABLE oauth2_refresh_tokens (
						token_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, user_email TEXT NOT NULL,
						scope TEXT, expires_at DATETIME NOT NULL, revoked_at DATETIME, created_at DATETIME
					)`,
				} {
					if err := g.Exec(ddl).Error; err != nil {
						t.Fatal(err)
					}
				}
				s := &AuthServer{
					oauth2Repo:   repository.NewOAuth2Repo(g, nil),
					authCodeRepo: repository.NewAuthCodeRepo(g),
					refreshRepo:  repository.NewRefreshRepo(g),
					jwtSecret:    "test-secret",
				}
				clientID, redirectURI := seedTestOAuth2Client(t, s)
				expires := time.Now().Add(time.Hour)
				if err := s.authCodeRepo.Create(&db.OAuth2AuthorizationCode{
					CodeHash: HashAuthCode(rawCode), ClientID: clientID, UserEmail: email,
					RedirectURI: redirectURI, CodeChallenge: GenerateS256Challenge(verifier), ExpiresAt: expires,
				}); err != nil {
					t.Fatal(err)
				}
				if err := s.refreshRepo.Create(&db.OAuth2RefreshToken{
					TokenHash: hashRefreshToken(rawRefresh), ClientID: clientID, UserEmail: email, ExpiresAt: expires,
				}); err != nil {
					t.Fatal(err)
				}

				var logs bytes.Buffer
				defer log.SetOutput(log.Writer())
				log.SetOutput(&logs)
				post := func() *httptest.ResponseRecorder {
					form := url.Values{
						"grant_type": {grant}, "client_id": {clientID},
						"code": {rawCode}, "code_verifier": {verifier}, "redirect_uri": {redirectURI},
						"refresh_token": {rawRefresh},
					}
					req := httptest.NewRequest(http.MethodPost, "/token", strings.NewReader(form.Encode()))
					req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
					rec := httptest.NewRecorder()
					s.HandleToken(rec, req)
					return rec
				}

				rec := post()
				var body struct {
					TokenResponse
					Error string `json:"error"`
				}
				if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
					t.Fatalf("decode %q: %v", rec.Body.String(), err)
				}
				var refreshRows int64
				g.Model(&db.OAuth2RefreshToken{}).Count(&refreshRows)

				if name == "normal" {
					if rec.Code != http.StatusOK || body.RefreshToken == "" || refreshRows != 2 {
						t.Fatalf("status = %d, refresh rows = %d, body = %s", rec.Code, refreshRows, rec.Body)
					}
					if _, got, err := oauth2pkg.ValidateAccessToken(body.AccessToken, s.jwtSecret); err != nil || got != email {
						t.Fatalf("token email = %q (%v), want %q", got, err, email)
					}
					return
				}

				if rec.Code != http.StatusBadRequest || body.Error != "invalid_grant" {
					t.Errorf("status = %d, body = %s, want 400 invalid_grant", rec.Code, rec.Body)
				}
				if body.AccessToken != "" || body.RefreshToken != "" || refreshRows != 1 {
					t.Errorf("token issued: refresh rows = %d, body = %s", refreshRows, rec.Body)
				}
				if got := logs.String(); strings.Count(got, "\n") != 1 || !strings.Contains(got, clientID) {
					t.Errorf("log = %q, want one line with the client id", got)
				}

				// The refused credential is spent: the code is used, the refresh token revoked.
				var spent int64
				if grant == "authorization_code" {
					g.Model(&db.OAuth2AuthorizationCode{}).Where("used_at IS NOT NULL").Count(&spent)
				} else {
					g.Model(&db.OAuth2RefreshToken{}).Where("revoked_at IS NOT NULL").Count(&spent)
				}
				if spent != 1 {
					t.Errorf("refused %s is still usable", grant)
				}
			})
		}
	}
}
