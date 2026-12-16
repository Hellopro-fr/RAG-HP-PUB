package app

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/config"
	"mcp-gateway/internal/gateway"
	"mcp-gateway/internal/leexiadmin"
	"mcp-gateway/internal/mcp"
	oauth2pkg "mcp-gateway/internal/oauth2"
	"mcp-gateway/internal/repository"
	"mcp-gateway/internal/scopetoken"
)

// TestGroupAccessWired runs the real wiring of app.go. A missing Set call turns
// the group rule off with no error, so each part of the wiring has a subtest
// that fails without it.
func TestGroupAccessWired(t *testing.T) {
	const (
		serverID = "srv-leexi"
		ceoUUID  = "11111111-aaaa-4aaa-8aaa-111111111111"
		leadUUID = "22222222-bbbb-4bbb-8bbb-222222222222"
		mateUUID = "33333333-cccc-4ccc-8ccc-333333333333" // same Leexi team as lead
		secret   = "test-jwt-secret"
	)

	gdb := newLoadServersTestDB(t)
	sqlDB, err := gdb.DB()
	if err != nil {
		t.Fatal(err)
	}
	sqlDB.SetMaxOpenConns(1) // one connection = one in-memory database
	t.Cleanup(func() { _ = sqlDB.Close() })
	const ddl = `
		CREATE TABLE server_access_levels (server_id TEXT, email TEXT, level TEXT, created_by TEXT, created_at datetime, updated_at datetime);
		CREATE TABLE server_group_levels (server_id TEXT, group_id TEXT, rank_no INTEGER, level TEXT, created_by TEXT, created_at datetime);
		CREATE TABLE server_authorizations (server_id TEXT, email TEXT, created_by TEXT, created_at datetime);
		CREATE TABLE gateway_users (id TEXT, email TEXT, role TEXT);
		CREATE TABLE oauth2_clients (id TEXT PRIMARY KEY, name TEXT, redirect_uris TEXT, is_active INTEGER NOT NULL DEFAULT 1, created_by TEXT);
		CREATE TABLE oauth2_client_servers (client_id TEXT, server_id TEXT);
		CREATE TABLE oauth2_client_tools (client_id TEXT, server_id TEXT, tool_name TEXT);
		CREATE TABLE oauth2_client_instructions (client_id TEXT, instruction_id TEXT);
		CREATE TABLE oauth2_client_bdd_tables (client_id TEXT, used_table_id TEXT);
		CREATE TABLE oauth2_consents (id TEXT, client_id TEXT, user_email TEXT, scope TEXT, created_at datetime, updated_at datetime);
		INSERT INTO mcp_servers (id, name, tool_prefix) VALUES ('srv-leexi', 'Leexi', 'leexi');
		INSERT INTO oauth2_clients (id, name, redirect_uris, created_by) VALUES ('client-1', 'c', '["https://client.example.com/cb"]', '');
		INSERT INTO server_group_levels (server_id, group_id, rank_no, level) VALUES
			('srv-leexi', 'g-ceo', 1, 'all'), ('srv-leexi', 'g-lead', 2, 'team'), ('srv-leexi', 'g-out', 3, 'deny');`
	if err := gdb.Exec(ddl).Error; err != nil {
		t.Fatalf("create tables: %v", err)
	}

	account := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/directory" || r.Header.Get("X-Admin-Token") != "account-token" {
			http.Error(w, "unexpected request", http.StatusUnauthorized)
			return
		}
		fmt.Fprint(w, `{"users":[],"groups":[
			{"id":"g-ceo","name":"CEO","members":["ceo@example.com"]},
			{"id":"g-lead","name":"Lead","members":["lead@example.com"]},
			{"id":"g-out","name":"Out","members":["out@example.com"]}]}`)
	}))
	t.Cleanup(account.Close)

	sent := make(chan http.Header, 1)
	leexi := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/admin/users" {
			fmt.Fprint(w, `{"users":[
				{"uuid":"`+ceoUUID+`","email":"ceo@example.com","team_uuid":"t-1"},
				{"uuid":"`+leadUUID+`","email":"lead@example.com","team_uuid":"t-2"},
				{"uuid":"`+mateUUID+`","email":"mate@example.com","team_uuid":"t-2"}]}`)
			return
		}
		sent <- r.Header.Clone()
		fmt.Fprint(w, `{"jsonrpc":"2.0","id":1,"result":{"content":[]}}`)
	}))
	t.Cleanup(leexi.Close)

	registry := gateway.NewRegistry()
	registry.Register(&gateway.BackendServer{
		ID: serverID, ToolPrefix: "leexi", MessageURL: leexi.URL + "/mcp",
		Tools: []mcp.Tool{{Name: "search_calls", IsActive: true}},
	})
	gw := gateway.New("test", "0", registry)
	leexiClient := leexiadmin.NewClient(leexi.URL, "leexi-token")
	gw.SetLeexiAdmin(leexiClient) // done by Build

	mux := http.NewServeMux()
	registerRESTAndOAuthServer(
		&config.Config{
			JWTSecret:            secret,
			UploadDir:            t.TempDir(),
			AccountInternalURL:   account.URL,
			AccountInternalToken: "account-token",
		},
		mux, gw, registry,
		dbStack{
			database:         gdb,
			repo:             repository.NewServerRepo(gdb, nil),
			userRepo:         repository.NewUserRepo(gdb, nil, nil),
			auditRepo:        repository.NewAuditRepo(gdb),
			installGuideRepo: repository.NewInstallGuideRepo(gdb),
		},
		repository.NewTokenRepo(gdb, nil), repository.NewOAuth2Repo(gdb, nil),
		scopetoken.NewCache(time.Minute), oauth2pkg.NewCache(time.Minute),
		repository.NewInstructionRepo(gdb), leexiClient, nil, nil,
	)

	// The level team can only come from the group: lead@ has no individual row.
	t.Run("gateway: level and hiding", func(t *testing.T) {
		ctx := context.WithValue(context.Background(), scopetoken.EndUserEmailContextKey, "lead@example.com")
		resp := gateway.NewScopedGateway(gw, map[string]bool{serverID: true}, nil, nil).Handle(ctx, &mcp.Request{
			JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: "tools/call",
			Params: json.RawMessage(`{"name":"leexi_search_calls","arguments":{}}`),
		})
		if resp.Error != nil {
			t.Fatalf("tools/call refused: %s", resp.Error.Message)
		}
		headers := <-sent
		for header, want := range map[string]string{
			gateway.LeexiProtectedParticipantsHeader: ceoUUID,
			gateway.LeexiRequesterUUIDHeader:         leadUUID,
			gateway.LeexiAllowedParticipantsHeader:   leadUUID + "," + mateUUID,
		} {
			if got := headers.Get(header); got != want {
				t.Errorf("%s = %q, want %q", header, got, want)
			}
		}
	})

	t.Run("gateway: token filter cap", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodPost, "/api/v1/tokens",
			strings.NewReader(`{"name":"t","server_ids":["srv-leexi"],"mcp_command":"npx"}`))
		ctx := context.WithValue(req.Context(), auth.ContextKeyUserEmail, "lead@example.com")
		ctx = context.WithValue(ctx, auth.ContextKeyUserRole, auth.RoleAdmin)
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req.WithContext(ctx))
		if want := "your Leexi access level (team)"; rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), want) {
			t.Errorf("unfiltered token: %d %s, want 400 %q", rec.Code, rec.Body.String(), want)
		}
	})

	// 503 here means SetServerGroupLevels was not called.
	t.Run("admin API", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodGet, "/api/v1/server-group-levels?server_id="+serverID, nil)
		ctx := context.WithValue(req.Context(), auth.ContextKeyUserEmail, "admin@example.com")
		ctx = context.WithValue(ctx, auth.ContextKeyUserRole, auth.RoleAdmin)
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req.WithContext(ctx))
		if rec.Code != http.StatusOK {
			t.Fatalf("GET status %d: %s", rec.Code, rec.Body.String())
		}
		for _, want := range []string{`"id":"g-lead","name":"Lead","member_count":1`, `"group_id":"g-out","rank":3,"level":"deny"`} {
			if !strings.Contains(rec.Body.String(), want) {
				t.Errorf("body %s lacks %s", rec.Body.String(), want)
			}
		}
	})

	t.Run("consent screen", func(t *testing.T) {
		for email, want := range map[string]bool{"lead@example.com": true, "out@example.com": false} {
			token, err := auth.SignJWT(secret, auth.Claims{Email: email, Exp: time.Now().Add(time.Hour).Unix()})
			if err != nil {
				t.Fatal(err)
			}
			query := url.Values{"client_id": {"client-1"}, "redirect_uri": {"https://client.example.com/cb"}}
			req := httptest.NewRequest(http.MethodGet, "/api/v1/oauth2/authorize/info?"+query.Encode(), nil)
			cookie := httptest.NewRecorder()
			if err := auth.SetSession(cookie, secret, auth.SessionData{Email: email, Token: token}, false); err != nil {
				t.Fatal(err)
			}
			req.Header.Set("Cookie", cookie.Header().Get("Set-Cookie"))
			rec := httptest.NewRecorder()
			mux.ServeHTTP(rec, req)
			if rec.Code != http.StatusOK {
				t.Fatalf("%s: status %d: %s", email, rec.Code, rec.Body.String())
			}
			if got := strings.Contains(rec.Body.String(), `"id":"srv-leexi"`); got != want {
				t.Errorf("%s: Leexi server listed = %t, want %t", email, got, want)
			}
		}
	})
}
