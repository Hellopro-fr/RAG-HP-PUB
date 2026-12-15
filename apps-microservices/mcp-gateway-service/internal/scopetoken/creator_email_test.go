package scopetoken

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestCreatorEmailFromContext(t *testing.T) {
	tests := []struct {
		name      string
		createdBy string
		leexiMode string
		want      string
		wantOK    bool
	}{
		{"set", "alice@example.com", "", "alice@example.com", true},
		{"set with leexi mode none", "alice@example.com", "none", "alice@example.com", true},
		{"absent when created_by empty", "", "", "", false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			const raw = "mcp_creator_email_test_token_000000000000000000000"
			cache := preloadedCache(t, raw, &CachedToken{
				ID: "tok", ServerIDs: map[string]bool{"s": true}, IsActive: true,
				CreatedBy: tt.createdBy, LeexiFilterMode: tt.leexiMode,
			})
			rec := httptest.NewRecorder()
			ctx, ok := ValidateAndBuildContext(rec, httptest.NewRequest(http.MethodGet, "/mcp", nil), raw, "bearer", cache, nil, nil, nil)
			if !ok {
				t.Fatalf("expected ok, status=%d", rec.Code)
			}
			got, gotOK := CreatorEmailFromContext(ctx)
			if got != tt.want || gotOK != tt.wantOK {
				t.Fatalf("got (%q,%v), want (%q,%v)", got, gotOK, tt.want, tt.wantOK)
			}
		})
	}
}
