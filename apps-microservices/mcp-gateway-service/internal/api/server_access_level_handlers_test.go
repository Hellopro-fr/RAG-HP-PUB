package api

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"gorm.io/gorm"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/gateway"
	"mcp-gateway/internal/leexiadmin"
	"mcp-gateway/internal/repository"
)

const (
	testLeexiServerID = "srv-leexi"
	testOtherServerID = "srv-other"
	testCallerEmail   = "admin@example.com"
)

// newAccessLevelTestHandler wires a Handler on SQLite with two servers (one
// Leexi, one not), the server_access_levels table, the scope-token tables and
// a Gateway that reads the same level repo (so EffectiveLeexiLevel sees rows).
func newAccessLevelTestHandler(t *testing.T) (*Handler, *repository.ServerAccessLevelRepo) {
	t.Helper()
	h, levels, _ := newAccessLevelTestEnv(t)
	return h, levels
}

func newAccessLevelTestEnv(t *testing.T) (*Handler, *repository.ServerAccessLevelRepo, *gorm.DB) {
	t.Helper()
	gdb := newMinRoleTestDB(t)
	const ddl = `
		INSERT INTO mcp_servers (id, name, tool_prefix) VALUES ('srv-leexi', 'Leexi', 'leexi');
		INSERT INTO mcp_servers (id, name, tool_prefix) VALUES ('srv-other', 'Other', 'other');
		CREATE TABLE server_access_levels (
			server_id  TEXT NOT NULL,
			email      TEXT NOT NULL,
			level      TEXT NOT NULL,
			created_by TEXT NOT NULL DEFAULT '',
			created_at datetime,
			updated_at datetime,
			PRIMARY KEY (server_id, email)
		);
		CREATE TABLE scope_tokens (
			id TEXT PRIMARY KEY,
			name TEXT NOT NULL DEFAULT '',
			description TEXT NOT NULL DEFAULT '',
			token_hash TEXT NOT NULL,
			token_prefix TEXT NOT NULL DEFAULT '',
			created_by TEXT NOT NULL DEFAULT '',
			mcp_command TEXT NOT NULL DEFAULT 'npx',
			server_name TEXT NOT NULL DEFAULT '',
			allow_http INTEGER NOT NULL DEFAULT 0,
			encrypted_token BLOB,
			expires_at DATETIME,
			is_active INTEGER NOT NULL DEFAULT 1,
			created_at DATETIME,
			updated_at DATETIME,
			leexi_filter_mode TEXT NOT NULL DEFAULT 'none',
			leexi_allowed_user_uuids TEXT,
			leexi_allowed_team_uuids TEXT,
			ringover_filter_mode TEXT NOT NULL DEFAULT 'none',
			ringover_allowed_user_ids TEXT,
			ringover_allowed_team_ids TEXT,
			zoho_filter_mode TEXT NOT NULL DEFAULT 'none',
			zoho_allowed_emails TEXT
		);
		CREATE TABLE scope_token_servers (
			token_id TEXT NOT NULL,
			server_id TEXT NOT NULL,
			PRIMARY KEY (token_id, server_id)
		);
		CREATE TABLE scope_token_tools (
			token_id TEXT NOT NULL,
			server_id TEXT NOT NULL,
			tool_name TEXT NOT NULL,
			PRIMARY KEY (token_id, server_id, tool_name)
		);
		CREATE TABLE scope_token_instructions (
			token_id TEXT NOT NULL,
			instruction_id TEXT NOT NULL,
			PRIMARY KEY (token_id, instruction_id)
		);
		CREATE TABLE scope_token_bdd_tables (
			token_id TEXT NOT NULL,
			used_table_id TEXT NOT NULL,
			PRIMARY KEY (token_id, used_table_id)
		);`
	if err := gdb.Exec(ddl).Error; err != nil {
		t.Fatalf("create tables: %v", err)
	}
	levels := repository.NewServerAccessLevelRepo(gdb)
	registry := gateway.NewRegistry()
	gw := gateway.New("test-gateway", "0.0.1", registry)
	gw.SetAccessLevels(levels)
	h := NewHandler(repository.NewServerRepo(gdb, nil), gw, registry, true, nil, nil, nil, nil)
	h.SetServerAccessLevelRepo(levels)
	h.SetTokenRepo(repository.NewTokenRepo(gdb, nil), nil)
	return h, levels, gdb
}

// adminRequest builds a request carrying the caller email and the admin role,
// as the auth middleware would.
func adminRequest(method, target, body string) *http.Request {
	var req *http.Request
	if body == "" {
		req = httptest.NewRequest(method, target, nil)
	} else {
		req = httptest.NewRequest(method, target, strings.NewReader(body))
	}
	ctx := context.WithValue(req.Context(), auth.ContextKeyUserEmail, testCallerEmail)
	ctx = context.WithValue(ctx, auth.ContextKeyUserRole, auth.RoleAdmin)
	return req.WithContext(ctx)
}

func serveAPI(h *Handler, req *http.Request) *httptest.ResponseRecorder {
	mux := http.NewServeMux()
	h.Register(mux)
	rec := httptest.NewRecorder()
	mux.ServeHTTP(rec, req)
	return rec
}

func TestServerAccessLevelHandlers(t *testing.T) {
	t.Run("PUT GET DELETE happy path", func(t *testing.T) {
		h, levels := newAccessLevelTestHandler(t)

		rec := serveAPI(h, adminRequest(http.MethodPut, "/api/v1/server-access-levels",
			`{"server_id":"srv-leexi","email":"bob@example.com","level":"team"}`))
		if rec.Code != http.StatusOK {
			t.Fatalf("PUT status = %d, want 200 (body=%s)", rec.Code, rec.Body.String())
		}
		var row db.ServerAccessLevel
		if err := json.Unmarshal(rec.Body.Bytes(), &row); err != nil {
			t.Fatalf("decode PUT: %v", err)
		}
		if row.ServerID != testLeexiServerID || row.Email != "bob@example.com" || row.Level != "team" || row.CreatedBy != testCallerEmail {
			t.Fatalf("PUT row = %+v", row)
		}

		// Upsert: a second PUT changes the level of the same row.
		rec = serveAPI(h, adminRequest(http.MethodPut, "/api/v1/server-access-levels",
			`{"server_id":"srv-leexi","email":"bob@example.com","level":"self"}`))
		if rec.Code != http.StatusOK {
			t.Fatalf("second PUT status = %d (body=%s)", rec.Code, rec.Body.String())
		}

		rec = serveAPI(h, adminRequest(http.MethodGet, "/api/v1/server-access-levels?server_id=srv-leexi", ""))
		if rec.Code != http.StatusOK {
			t.Fatalf("GET status = %d (body=%s)", rec.Code, rec.Body.String())
		}
		var list struct {
			Levels []db.ServerAccessLevel `json:"levels"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &list); err != nil {
			t.Fatalf("decode GET: %v", err)
		}
		if len(list.Levels) != 1 || list.Levels[0].Email != "bob@example.com" || list.Levels[0].Level != "self" {
			t.Fatalf("GET levels = %+v", list.Levels)
		}

		rec = serveAPI(h, adminRequest(http.MethodDelete, "/api/v1/server-access-levels/srv-leexi/bob@example.com", ""))
		if rec.Code != http.StatusNoContent {
			t.Fatalf("DELETE status = %d (body=%s)", rec.Code, rec.Body.String())
		}
		if _, found, err := levels.Level(testLeexiServerID, "bob@example.com"); err != nil || found {
			t.Fatalf("row still present after DELETE: found=%v err=%v", found, err)
		}
	})

	t.Run("PUT own email is 403", func(t *testing.T) {
		h, levels := newAccessLevelTestHandler(t)
		rec := serveAPI(h, adminRequest(http.MethodPut, "/api/v1/server-access-levels",
			`{"server_id":"srv-leexi","email":"Admin@Example.com","level":"all"}`))
		if rec.Code != http.StatusForbidden {
			t.Fatalf("status = %d, want 403 (body=%s)", rec.Code, rec.Body.String())
		}
		if !strings.Contains(rec.Body.String(), "you cannot change your own access level") {
			t.Fatalf("body = %s", rec.Body.String())
		}
		if _, found, _ := levels.Level(testLeexiServerID, "Admin@Example.com"); found {
			t.Fatal("row written despite 403")
		}
	})

	t.Run("DELETE own email is 403", func(t *testing.T) {
		h, levels := newAccessLevelTestHandler(t)
		if err := levels.Upsert(&db.ServerAccessLevel{ServerID: testLeexiServerID, Email: testCallerEmail, Level: "self"}); err != nil {
			t.Fatalf("seed: %v", err)
		}
		rec := serveAPI(h, adminRequest(http.MethodDelete, "/api/v1/server-access-levels/srv-leexi/ADMIN@example.com", ""))
		if rec.Code != http.StatusForbidden {
			t.Fatalf("status = %d, want 403 (body=%s)", rec.Code, rec.Body.String())
		}
		if !strings.Contains(rec.Body.String(), "you cannot change your own access level") {
			t.Fatalf("body = %s", rec.Body.String())
		}
		if _, found, _ := levels.Level(testLeexiServerID, testCallerEmail); !found {
			t.Fatal("own row deleted despite 403")
		}
	})

	badPuts := map[string]string{
		"bad level":        `{"server_id":"srv-leexi","email":"bob@example.com","level":"root"}`,
		"empty email":      `{"server_id":"srv-leexi","email":"  ","level":"self"}`,
		"unknown server":   `{"server_id":"srv-nope","email":"bob@example.com","level":"self"}`,
		"non-Leexi server": `{"server_id":"srv-other","email":"bob@example.com","level":"self"}`,
		// MySQL's default collation is accent-insensitive: "ädmin" would
		// alias the caller's own row and bypass the own-email 403.
		"non-ASCII email": `{"server_id":"srv-leexi","email":"ädmin@example.com","level":"all"}`,
		// The same collation ignores control characters.
		"control char email": `{"server_id":"srv-leexi","email":"admin@example.com\u0001","level":"all"}`,
		"DEL char email":     `{"server_id":"srv-leexi","email":"admin@example.com\u007f","level":"all"}`,
	}
	for name, body := range badPuts {
		t.Run("PUT "+name+" is 400", func(t *testing.T) {
			h, levels := newAccessLevelTestHandler(t)
			rec := serveAPI(h, adminRequest(http.MethodPut, "/api/v1/server-access-levels", body))
			if rec.Code != http.StatusBadRequest {
				t.Fatalf("status = %d, want 400 (body=%s)", rec.Code, rec.Body.String())
			}
			if rows, _ := levels.ListByServer(testLeexiServerID); len(rows) != 0 {
				t.Fatalf("rows written despite 400: %+v", rows)
			}
		})
	}

	t.Run("DELETE own email with padding or accent is refused", func(t *testing.T) {
		h, levels := newAccessLevelTestHandler(t)
		seedCallerLevel(t, levels, db.AccessLevelSelf)
		for path, want := range map[string]int{
			"/api/v1/server-access-levels/srv-leexi/admin@example.com%20":   http.StatusForbidden,
			"/api/v1/server-access-levels/srv-leexi/%C3%A4dmin@example.com": http.StatusBadRequest,
			"/api/v1/server-access-levels/srv-leexi/admin@example.com%01":   http.StatusBadRequest,
			"/api/v1/server-access-levels/srv-leexi/admin@example.com%7F":   http.StatusBadRequest,
		} {
			if rec := serveAPI(h, adminRequest(http.MethodDelete, path, "")); rec.Code != want {
				t.Fatalf("%s status = %d, want %d (body=%s)", path, rec.Code, want, rec.Body.String())
			}
		}
	})

	// MySQL folds "ädmin" onto "admin", so a caller email that cannot be
	// compared safely may be the target row's own user.
	for name, caller := range map[string]string{"accented": "ädmin@example.com", "empty": ""} {
		t.Run(name+" caller is 403", func(t *testing.T) {
			h, levels := newAccessLevelTestHandler(t)
			seedCallerLevel(t, levels, db.AccessLevelSelf)
			for _, req := range []*http.Request{
				adminRequest(http.MethodPut, "/api/v1/server-access-levels", `{"server_id":"srv-leexi","email":"admin@example.com","level":"all"}`),
				adminRequest(http.MethodDelete, "/api/v1/server-access-levels/srv-leexi/admin@example.com", ""),
			} {
				req = req.WithContext(context.WithValue(req.Context(), auth.ContextKeyUserEmail, caller))
				if rec := serveAPI(h, req); rec.Code != http.StatusForbidden {
					t.Errorf("%s status = %d, want 403 (body=%s)", req.Method, rec.Code, rec.Body.String())
				}
				if level, _, err := levels.Level(testLeexiServerID, testCallerEmail); err != nil || level != db.AccessLevelSelf {
					t.Errorf("%s changed the row: level=%q err=%v", req.Method, level, err)
				}
			}
		})
	}

	t.Run("non-admin is 403", func(t *testing.T) {
		h, _ := newAccessLevelTestHandler(t)
		req := adminRequest(http.MethodGet, "/api/v1/server-access-levels?server_id=srv-leexi", "")
		req = req.WithContext(context.WithValue(req.Context(), auth.ContextKeyUserRole, auth.RoleReadOnly))
		if rec := serveAPI(h, req); rec.Code != http.StatusForbidden {
			t.Fatalf("status = %d, want 403", rec.Code)
		}
	})

	t.Run("repo not wired is 503", func(t *testing.T) {
		h := &Handler{}
		for _, req := range []*http.Request{
			adminRequest(http.MethodGet, "/api/v1/server-access-levels?server_id=srv-leexi", ""),
			adminRequest(http.MethodPut, "/api/v1/server-access-levels", `{"server_id":"srv-leexi","email":"bob@example.com","level":"self"}`),
			adminRequest(http.MethodDelete, "/api/v1/server-access-levels/srv-leexi/bob@example.com", ""),
		} {
			if rec := serveAPI(h, req); rec.Code != http.StatusServiceUnavailable {
				t.Fatalf("%s status = %d, want 503", req.Method, rec.Code)
			}
		}
	})
}

// seedCallerLevel gives the test caller a level row on the Leexi server.
func seedCallerLevel(t *testing.T, levels *repository.ServerAccessLevelRepo, level string) {
	t.Helper()
	if err := levels.Upsert(&db.ServerAccessLevel{ServerID: testLeexiServerID, Email: testCallerEmail, Level: level}); err != nil {
		t.Fatalf("seed level: %v", err)
	}
}

const capRefusalSelf = "leexi filter exceeds your Leexi access level (self)"

func TestCapLeexiScope_TokenCreateNoneBySelfCreatorIs400(t *testing.T) {
	h, levels := newAccessLevelTestHandler(t)
	seedCallerLevel(t, levels, db.AccessLevelSelf)

	rec := httptest.NewRecorder()
	h.createToken(rec, adminRequest(http.MethodPost, "/api/v1/tokens",
		`{"name":"t","server_ids":["srv-leexi"],"mcp_command":"npx"}`))
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status = %d, want 400 (body=%s)", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), capRefusalSelf) {
		t.Fatalf("body = %s", rec.Body.String())
	}
}

func TestCapLeexiScope_TokenWithoutLeexiServerNotCapped(t *testing.T) {
	h, levels := newAccessLevelTestHandler(t)
	seedCallerLevel(t, levels, db.AccessLevelSelf)

	rec := httptest.NewRecorder()
	h.createToken(rec, adminRequest(http.MethodPost, "/api/v1/tokens",
		`{"name":"t","server_ids":["srv-other"],"mcp_command":"npx"}`))
	if rec.Code != http.StatusCreated {
		t.Fatalf("status = %d, want 201 (body=%s)", rec.Code, rec.Body.String())
	}
}

// Adding the Leexi server to an existing unrestricted token must go through
// the cap too, else create-without-Leexi-then-add bypasses it.
func TestCapLeexiScope_TokenUpdateAddingLeexiServerIs400(t *testing.T) {
	h, levels := newAccessLevelTestHandler(t)
	seedCallerLevel(t, levels, db.AccessLevelSelf)

	rec := httptest.NewRecorder()
	h.createToken(rec, adminRequest(http.MethodPost, "/api/v1/tokens",
		`{"name":"t","server_ids":["srv-other"],"mcp_command":"npx"}`))
	if rec.Code != http.StatusCreated {
		t.Fatalf("create status = %d (body=%s)", rec.Code, rec.Body.String())
	}
	var created CreateTokenResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &created); err != nil {
		t.Fatalf("decode create: %v", err)
	}

	rec = httptest.NewRecorder()
	h.updateToken(rec, adminRequest(http.MethodPut, "/api/v1/tokens/"+created.ID,
		`{"server_ids":["srv-other","srv-leexi"]}`), created.ID)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("update status = %d, want 400 (body=%s)", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), capRefusalSelf) {
		t.Fatalf("body = %s", rec.Body.String())
	}
}

func TestCapLeexiScope_OAuth2CreateNoneBySelfCreatorIs400(t *testing.T) {
	h, levels := newAccessLevelTestHandler(t)
	seedCallerLevel(t, levels, db.AccessLevelSelf)

	rec := httptest.NewRecorder()
	h.createOAuth2Client(rec, adminRequest(http.MethodPost, "/api/v1/oauth2/clients",
		`{"name":"c","server_ids":["srv-leexi"]}`))
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status = %d, want 400 (body=%s)", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), capRefusalSelf) {
		t.Fatalf("body = %s", rec.Body.String())
	}
}

// newCapTestEnv is newAccessLevelTestEnv plus a fake mcp-leexi-service (admin
// and bob in team t-1), a minimal oauth2_clients schema, one token and one
// client owned by bob and by the caller on the Leexi server, and the caller at
// the given level on the Leexi server.
func newCapTestEnv(t *testing.T, level string) (*Handler, *gorm.DB) {
	t.Helper()
	h, levels, gdb := newAccessLevelTestEnv(t)
	seedCallerLevel(t, levels, level)
	leexi := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/admin/users") {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"users":[
			{"uuid":"u-admin","email":"admin@example.com","team_uuid":"t-1"},
			{"uuid":"u-bob","email":"bob@example.com","team_uuid":"t-1"}
		]}`))
	}))
	t.Cleanup(leexi.Close)
	h.SetLeexiAdmin(leexiadmin.NewClient(leexi.URL, "test-admin-token"))

	const ddl = `
		CREATE TABLE oauth2_clients (
			id TEXT PRIMARY KEY,
			name TEXT NOT NULL DEFAULT '',
			secret_hash TEXT NOT NULL DEFAULT '',
			created_by TEXT NOT NULL DEFAULT '',
			leexi_filter_mode TEXT NOT NULL DEFAULT 'none',
			leexi_allowed_user_uuids TEXT,
			leexi_allowed_team_uuids TEXT,
			updated_at DATETIME
		);
		CREATE TABLE oauth2_client_servers (client_id TEXT NOT NULL, server_id TEXT NOT NULL);
		CREATE TABLE oauth2_client_tools (client_id TEXT NOT NULL, server_id TEXT NOT NULL, tool_name TEXT NOT NULL);
		CREATE TABLE oauth2_client_instructions (client_id TEXT NOT NULL, instruction_id TEXT NOT NULL);
		CREATE TABLE oauth2_client_bdd_tables (client_id TEXT NOT NULL, used_table_id TEXT NOT NULL);
		INSERT INTO oauth2_clients (id, name, created_by) VALUES ('c-bob', 'bob client', 'bob@example.com');
		INSERT INTO oauth2_client_servers VALUES ('c-bob', 'srv-leexi');
		INSERT INTO oauth2_clients (id, name, created_by) VALUES ('c-admin', 'admin client', 'admin@example.com');
		INSERT INTO oauth2_client_servers VALUES ('c-admin', 'srv-leexi');
		INSERT INTO scope_tokens (id, name, token_hash, created_by) VALUES ('t-bob', 'bob token', 'h1', 'bob@example.com');
		INSERT INTO scope_token_servers VALUES ('t-bob', 'srv-leexi');
		INSERT INTO scope_tokens (id, name, token_hash, created_by) VALUES ('t-admin', 'admin token', 'h2', 'admin@example.com');
		INSERT INTO scope_token_servers VALUES ('t-admin', 'srv-leexi');`
	if err := gdb.Exec(ddl).Error; err != nil {
		t.Fatalf("create oauth2 tables: %v", err)
	}
	h.SetOAuth2Repo(repository.NewOAuth2Repo(gdb, nil), nil)
	return h, gdb
}

func expectCapRefusal(t *testing.T, rec *httptest.ResponseRecorder, level string) {
	t.Helper()
	want := "leexi filter exceeds your Leexi access level (" + level + ")"
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), want) {
		t.Fatalf("status = %d body = %s, want 400 %q", rec.Code, rec.Body.String(), want)
	}
}

// A capped caller must not point "creator" at another user's calls by editing
// that user's token or client (creator resolves to existing.CreatedBy).
func TestCapLeexiScope_UpdateCreatorModeOnOthersScope(t *testing.T) {
	const creatorBody = `{"leexi_filter":{"mode":"creator"}}`

	t.Run("token of another user is 400", func(t *testing.T) {
		h, _ := newCapTestEnv(t, db.AccessLevelSelf)
		rec := httptest.NewRecorder()
		h.updateToken(rec, adminRequest(http.MethodPut, "/api/v1/tokens/t-bob", creatorBody), "t-bob")
		expectCapRefusal(t, rec, db.AccessLevelSelf)
	})
	t.Run("own token is 200", func(t *testing.T) {
		h, _ := newCapTestEnv(t, db.AccessLevelSelf)
		rec := httptest.NewRecorder()
		h.updateToken(rec, adminRequest(http.MethodPut, "/api/v1/tokens/t-admin", creatorBody), "t-admin")
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200 (body=%s)", rec.Code, rec.Body.String())
		}
	})
	t.Run("OAuth2 client of another user is 400", func(t *testing.T) {
		h, _ := newCapTestEnv(t, db.AccessLevelTeam)
		rec := httptest.NewRecorder()
		h.updateOAuth2Client(rec, adminRequest(http.MethodPut, "/api/v1/oauth2/clients/c-bob", creatorBody), "c-bob")
		expectCapRefusal(t, rec, db.AccessLevelTeam)
	})
	t.Run("caller at level all may", func(t *testing.T) {
		h, _ := newCapTestEnv(t, db.AccessLevelAll)
		rec := httptest.NewRecorder()
		h.updateToken(rec, adminRequest(http.MethodPut, "/api/v1/tokens/t-bob", creatorBody), "t-bob")
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200 (body=%s)", rec.Code, rec.Body.String())
		}
	})
}

func TestCapLeexiScope_OAuth2UpdateNoneBySelfCallerIs400(t *testing.T) {
	h, _ := newCapTestEnv(t, db.AccessLevelSelf)
	rec := httptest.NewRecorder()
	h.updateOAuth2Client(rec, adminRequest(http.MethodPut, "/api/v1/oauth2/clients/c-admin",
		`{"leexi_filter":{"mode":"none"}}`), "c-admin")
	expectCapRefusal(t, rec, db.AccessLevelSelf)
}

// Team level: "teams" is accepted only with exactly the caller's own team,
// which capLeexiScope reads from Leexi.
func TestCapLeexiScope_TeamLevelTeamsFilter(t *testing.T) {
	h, _ := newCapTestEnv(t, db.AccessLevelTeam)
	rec := httptest.NewRecorder()
	h.createToken(rec, adminRequest(http.MethodPost, "/api/v1/tokens",
		`{"name":"t","server_ids":["srv-leexi"],"mcp_command":"npx","leexi_filter":{"mode":"teams","team_uuids":["t-1"]}}`))
	if rec.Code != http.StatusCreated {
		t.Fatalf("own team status = %d, want 201 (body=%s)", rec.Code, rec.Body.String())
	}
	rec = httptest.NewRecorder()
	h.createToken(rec, adminRequest(http.MethodPost, "/api/v1/tokens",
		`{"name":"t","server_ids":["srv-leexi"],"mcp_command":"npx","leexi_filter":{"mode":"teams","team_uuids":["t-2"]}}`))
	expectCapRefusal(t, rec, db.AccessLevelTeam)
}

// A server lookup error other than "not found" must refuse (fail closed), not
// skip the server and leave the Leexi scope uncapped.
func TestCapLeexiScope_ServerLookupErrorRefuses(t *testing.T) {
	h, gdb := newCapTestEnv(t, db.AccessLevelSelf)
	// GetByID preloads Tags: without the table every lookup fails.
	if err := gdb.Migrator().DropTable("server_tags"); err != nil {
		t.Fatalf("drop server_tags: %v", err)
	}
	rec := httptest.NewRecorder()
	h.createToken(rec, adminRequest(http.MethodPost, "/api/v1/tokens",
		`{"name":"lookup-fail","server_ids":["srv-leexi"],"mcp_command":"npx","leexi_filter":{"mode":"creator"}}`))
	if rec.Code != http.StatusBadRequest && rec.Code != http.StatusInternalServerError {
		t.Fatalf("status = %d, want a refusal (body=%s)", rec.Code, rec.Body.String())
	}
	var n int64
	if err := gdb.Table("scope_tokens").Where("name = ?", "lookup-fail").Count(&n).Error; err != nil || n != 0 {
		t.Fatalf("token saved despite failed server lookup: n=%d err=%v", n, err)
	}
}
