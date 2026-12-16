package authserver

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/oauth2"
)

const tokenTestEmail = "user@example.com"

// addSession adds the session cookie of tokenTestEmail, with token inside.
func addSession(t *testing.T, r *http.Request, token string) {
	t.Helper()
	w := httptest.NewRecorder()
	if err := auth.SetSession(w, gateJWTSecret, auth.SessionData{Email: tokenTestEmail, Token: token}, false); err != nil {
		t.Fatal(err)
	}
	r.Header.Set("Cookie", w.Header().Get("Set-Cookie"))
}

// codeOwner gives a consent with token as the Bearer token and, when session is
// true, in the session cookie too. It returns the email that the new
// authorization code belongs to.
func codeOwner(t *testing.T, token string, session bool) string {
	t.Helper()
	s, clientID, redirectURI, g := newGateConsentServer(t)
	body := `{"client_id":"` + clientID + `","redirect_uri":"` + redirectURI + `","server_ids":["srv-plain"]}`
	r := httptest.NewRequest(http.MethodPost, "/api/v1/oauth2/authorize/consent", strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer "+token)
	if session {
		addSession(t, r, token)
	}
	w := httptest.NewRecorder()
	s.handleAuthorizeConsent(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("consent: got status %d: %s", w.Code, w.Body.String())
	}
	var code db.OAuth2AuthorizationCode
	if err := g.First(&code).Error; err != nil {
		t.Fatal(err)
	}
	return code.UserEmail
}

func TestConsent_RefusesExpiredBearer(t *testing.T) {
	for _, tc := range []struct {
		name string
		exp  time.Time
		want string
	}{
		{"valid", time.Now().Add(time.Hour), tokenTestEmail},
		{"expired", time.Now().Add(-time.Minute), "anonymous@client-gate"},
	} {
		token, err := auth.SignJWT(gateJWTSecret, auth.Claims{Email: tokenTestEmail, Exp: tc.exp.Unix()})
		if err != nil {
			t.Fatal(err)
		}
		if got := codeOwner(t, token, true); got != tc.want {
			t.Errorf("%s token: the code belongs to %q, want %q", tc.name, got, tc.want)
		}
	}
}

// The access token of an MCP client is for /mcp, not for the consent API.
func TestConsent_RefusesMCPClientToken(t *testing.T) {
	token, _, err := oauth2.IssueAccessToken(gateJWTSecret, "some-client", tokenTestEmail, 3600)
	if err != nil {
		t.Fatal(err)
	}
	if _, got, err := oauth2.ValidateAccessToken(token, gateJWTSecret); err != nil || got != tokenTestEmail {
		t.Fatalf("the token must stay valid for MCP requests: email %q, error %v", got, err)
	}
	if got, want := codeOwner(t, token, true), "anonymous@client-gate"; got != want {
		t.Errorf("the code belongs to %q, want %q", got, want)
	}
}

// Only the session cookie identifies the user on the consent API.
func TestConsent_IgnoresBearer(t *testing.T) {
	token, err := auth.SignJWT(gateJWTSecret, auth.Claims{Email: tokenTestEmail, Exp: time.Now().Add(time.Hour).Unix()})
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name    string
		session bool
		owner   string
	}{
		{"bearer only", false, "anonymous@client-gate"},
		{"bearer and session cookie", true, tokenTestEmail},
	} {
		if got := codeOwner(t, token, tc.session); got != tc.owner {
			t.Errorf("%s: the code belongs to %q, want %q", tc.name, got, tc.owner)
		}

		s, clientID, redirectURI, _ := newGateConsentServer(t)
		r := httptest.NewRequest(http.MethodGet, "/api/v1/oauth2/authorize/info?"+authorizeQuery(clientID, redirectURI).Encode(), nil)
		r.Header.Set("Authorization", "Bearer "+token)
		if tc.session {
			addSession(t, r, token)
		}
		w := httptest.NewRecorder()
		s.handleAuthorizeInfo(w, r)
		var info authorizeInfoResponse
		if err := json.Unmarshal(w.Body.Bytes(), &info); err != nil {
			t.Fatal(err)
		}
		if info.HasSession != tc.session {
			t.Errorf("%s: has_session = %t, want %t", tc.name, info.HasSession, tc.session)
		}
	}
}
