package app

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"account-service/internal/auth"
)

// Compile-only smoke: exercising registerRoutes with nil deps would panic;
// just check the function exists with the expected signature.
func TestRegisterRoutesType(t *testing.T) {
	var _ func(*http.ServeMux, routeDeps) = registerRoutes
}

func TestServiceRoutes_OnlyAdminsChangeAnApp(t *testing.T) {
	const secret = "secret"
	isAdmin := func(email string) (bool, bool) { return true, email == "admin@example.com" }
	ok := http.HandlerFunc(func(http.ResponseWriter, *http.Request) {})
	mux := http.NewServeMux()
	registerServiceRoutes(mux, auth.RequireAuth(secret), auth.RequireAdmin(secret, isAdmin), ok, ok)

	status := func(email, method, path string) int {
		r := httptest.NewRequest(method, path, nil)
		if email != "" {
			w := httptest.NewRecorder()
			if err := auth.SetSession(w, secret, auth.SessionData{Email: email}, false); err != nil {
				t.Fatal(err)
			}
			r.AddCookie(w.Result().Cookies()[0])
		}
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, r)
		return w.Code
	}

	const list, app = "/api/v1/admin/services", "/api/v1/admin/services/id-1"
	for _, tc := range []struct {
		method, path string
		user         int
	}{
		{http.MethodGet, list, http.StatusOK},
		{http.MethodPost, list, http.StatusOK},
		{http.MethodGet, app, http.StatusOK},
		{http.MethodPut, app, http.StatusForbidden},
		{http.MethodDelete, app, http.StatusForbidden},
		{http.MethodPost, app + "/rotate-secret", http.StatusForbidden},
		{http.MethodPost, app + "/test-webhook", http.StatusForbidden},
		{http.MethodPut, app + "/any", http.StatusForbidden},
	} {
		for email, want := range map[string]int{"": http.StatusUnauthorized, "user@example.com": tc.user, "admin@example.com": http.StatusOK} {
			if got := status(email, tc.method, tc.path); got != want {
				t.Errorf("%q %s %s = %d, want %d", email, tc.method, tc.path, got, want)
			}
		}
	}
}
