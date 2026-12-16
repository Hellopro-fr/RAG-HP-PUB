package auth

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

func TestValidateJWT_Expiry(t *testing.T) {
	const secret = "test-secret"
	signed := func(exp time.Time) string {
		token, err := SignJWT(secret, Claims{Email: "user@example.com", Exp: exp.Unix()})
		if err != nil {
			t.Fatal(err)
		}
		return token
	}
	noExp, err := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.MapClaims{"sub": "service", "type": "refresh"}).SignedString([]byte(secret))
	if err != nil {
		t.Fatal(err)
	}

	mcpClient, err := SignJWT(secret, Claims{Email: "user@example.com", Exp: time.Now().Add(time.Hour).Unix(), TokenType: "oauth2_access"})
	if err != nil {
		t.Fatal(err)
	}

	for _, tc := range []struct {
		name, token string
		want        error
	}{
		{"valid", signed(time.Now().Add(time.Hour)), nil},
		{"expired", signed(time.Now().Add(-time.Minute)), ErrTokenExpired},
		{"no expiry", noExp, ErrTokenInvalid},
		{"MCP client access token", mcpClient, ErrTokenInvalid},
	} {
		if _, err := ValidateJWT(tc.token, secret, ""); !errors.Is(err, tc.want) {
			t.Errorf("%s: got error %v, want %v", tc.name, err, tc.want)
		}
	}
}

func TestMiddleware_ExpiredBearerIs401(t *testing.T) {
	const secret = "test-secret"
	h := Middleware(Config{Enabled: true, JWTSecret: secret}, nil)(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))

	for _, tc := range []struct {
		name string
		exp  time.Time
		want int
	}{
		{"valid", time.Now().Add(time.Hour), http.StatusOK},
		{"expired", time.Now().Add(-time.Minute), http.StatusUnauthorized},
	} {
		token, err := SignJWT(secret, Claims{Email: "user@example.com", Exp: tc.exp.Unix()})
		if err != nil {
			t.Fatal(err)
		}
		r := httptest.NewRequest(http.MethodGet, "/api/v1/servers", nil)
		r.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != tc.want {
			t.Errorf("%s: got status %d, want %d", tc.name, w.Code, tc.want)
		}
	}
}
