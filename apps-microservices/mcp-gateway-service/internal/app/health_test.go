package app

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/config"
	"mcp-gateway/internal/gateway"
	"mcp-gateway/internal/repository"
	"mcp-gateway/internal/sso"
)

// The Docker healthcheck calls /health without credentials.
func TestHealth_AnswersWithoutLogin(t *testing.T) {
	mux := http.NewServeMux()
	mountMCPTransports(&config.Config{}, mux, gateway.New("test", "0", gateway.NewRegistry()), nil, nil, nil, nil, nil, nil)

	for mode, ssoMW := range map[string]*sso.Middleware{"legacy": nil, "sso": sso.NewMiddleware(&sso.Client{}, &repository.SSOSessionRepo{}, nil, false)} {
		w := httptest.NewRecorder()
		wrapAuthMiddleware(mux, ssoMW, auth.Config{}, nil).ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/health", nil))
		if w.Code != http.StatusOK {
			t.Errorf("%s: GET /health = %d, want 200", mode, w.Code)
		}
	}
}
