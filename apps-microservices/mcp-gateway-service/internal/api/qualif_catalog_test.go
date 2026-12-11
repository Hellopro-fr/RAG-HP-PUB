package api

import (
	"context"
	"testing"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/gateway"
	"mcp-gateway/internal/mcp"
)

func TestIdentityRecheck(t *testing.T) {
	for prefix, want := range map[string]bool{"hellodata": true, "qualif": true, "leexi": false, "": false} {
		if got := identityRecheck(prefix); got != want {
			t.Errorf("identityRecheck(%q) = %v, want %v", prefix, got, want)
		}
	}
}

// A qualif backend is refreshed like hellodata: an admin's identity fetch is
// what gets persisted; a non-admin keeps the stored tools.
func TestSaveBackendCapabilities_QualifAdminPersistsLiveCatalog(t *testing.T) {
	var got map[string]string
	h := newHellodataCatalogHandler(t, "qualif", nil, func(_ context.Context, _ string, headers map[string]string) ([]mcp.Tool, error) {
		got = headers
		return hdSixTools(), nil
	})

	h.saveBackendCapabilities(asUser("admin@example.test", auth.RoleAdmin), "hd-1", anonymousBackend("qualif"))

	if n := len(storedToolNames(t, h)); n != 6 {
		t.Fatalf("stored tools = %d, want 6", n)
	}
	if got[gateway.EndUserEmailHeader] != "admin@example.test" || got[gateway.EndUserRoleHeader] != auth.RoleAdmin {
		t.Fatalf("identity headers not sent: %v", got)
	}
}

func TestSaveBackendCapabilities_QualifNonAdminKeepsStoredTools(t *testing.T) {
	called := false
	h := newHellodataCatalogHandler(t, "qualif", []string{"cible"}, func(context.Context, string, map[string]string) ([]mcp.Tool, error) {
		called = true
		return hdSixTools(), nil
	})
	h.saveBackendCapabilities(asUser("viewer@example.test", auth.RoleConfigOnly), "hd-1", anonymousBackend("qualif"))
	if n := len(storedToolNames(t, h)); n != 1 || called {
		t.Fatalf("stored tools = %d, called = %t, want the 1 stored and no identity fetch", n, called)
	}
}
