package auth

import (
	"encoding/base64"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestSetGetSessionRoundTrip(t *testing.T) {
	w := httptest.NewRecorder()
	data := SessionData{Email: "alice@example.com", DisplayName: "Alice", Token: "tok"}
	if err := SetSession(w, "secret", data, false); err != nil {
		t.Fatalf("SetSession: %v", err)
	}

	r := httptest.NewRequest(http.MethodGet, "/", nil)
	for _, c := range w.Result().Cookies() {
		r.AddCookie(c)
	}
	got, err := GetSession(r, "secret")
	if err != nil {
		t.Fatalf("GetSession: %v", err)
	}
	if got.Email != "alice@example.com" {
		t.Errorf("Email=%q", got.Email)
	}
}

func TestClearSessionExpires(t *testing.T) {
	w := httptest.NewRecorder()
	ClearSession(w)
	cookies := w.Result().Cookies()
	if len(cookies) == 0 {
		t.Fatal("no cookie set")
	}
	if cookies[0].MaxAge >= 0 {
		t.Fatalf("MaxAge=%d, want <0", cookies[0].MaxAge)
	}
}

func TestGetSession_IdentityComesFromSignedToken(t *testing.T) {
	const secret = "secret"
	w := httptest.NewRecorder()
	if err := SetSession(w, secret, SessionData{Email: "alice@example.com", DisplayName: "Alice"}, false); err != nil {
		t.Fatalf("SetSession: %v", err)
	}
	cookie := w.Result().Cookies()[0]
	signed := cookie.Value[:strings.LastIndex(cookie.Value, ".")+1]
	other := base64.RawURLEncoding.EncodeToString([]byte(`{"email":"admin@example.com","display_name":"Admin"}`))

	isAdmin := func(email string) (bool, bool) { return true, email == "admin@example.com" }
	adminRoute := RequireAdmin(secret, isAdmin)(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))

	for name, value := range map[string]string{"untouched": cookie.Value, "edited": signed + other} {
		r := httptest.NewRequest(http.MethodGet, "/", nil)
		r.AddCookie(&http.Cookie{Name: sessionCookieName, Value: value})

		got, err := GetSession(r, secret)
		if err != nil {
			t.Fatalf("%s: GetSession: %v", name, err)
		}
		if got.Email != "alice@example.com" || got.DisplayName != "Alice" {
			t.Errorf("%s: session = %q %q, want alice@example.com Alice", name, got.Email, got.DisplayName)
		}

		rec := httptest.NewRecorder()
		adminRoute.ServeHTTP(rec, r)
		if rec.Code != http.StatusForbidden {
			t.Errorf("%s: admin route status = %d, want 403", name, rec.Code)
		}
	}
}
