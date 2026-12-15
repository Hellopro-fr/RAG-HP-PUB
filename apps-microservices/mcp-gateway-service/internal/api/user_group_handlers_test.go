package api

import (
	"bytes"
	"context"
	"encoding/json"
	"log"
	"net/http"
	"strings"
	"testing"

	"gorm.io/gorm"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/repository"
)

// newUserGroupTestHandler reuses the F2 test env (SQLite, srv-leexi/srv-other)
// and adds the three F3 tables with raw DDL (datetime(3) does not scan in SQLite).
func newUserGroupTestHandler(t *testing.T) (*Handler, *repository.UserGroupRepo) {
	t.Helper()
	h, repo, _ := newUserGroupTestEnv(t)
	return h, repo
}

func newUserGroupTestEnv(t *testing.T) (*Handler, *repository.UserGroupRepo, *gorm.DB) {
	t.Helper()
	h, _, gdb := newAccessLevelTestEnv(t)
	const ddl = `
		CREATE TABLE user_groups (
			id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
			created_by TEXT NOT NULL DEFAULT '', created_at datetime, updated_at datetime
		);
		CREATE TABLE user_group_members (
			group_id TEXT NOT NULL, email TEXT NOT NULL,
			created_by TEXT NOT NULL DEFAULT '', created_at datetime,
			PRIMARY KEY (group_id, email)
		);
		CREATE TABLE server_protected_groups (
			server_id TEXT PRIMARY KEY, group_id TEXT NOT NULL,
			created_by TEXT NOT NULL DEFAULT '', created_at datetime, updated_at datetime
		);`
	if err := gdb.Exec(ddl).Error; err != nil {
		t.Fatalf("create tables: %v", err)
	}
	repo := repository.NewUserGroupRepo(gdb)
	h.SetUserGroupRepo(repo)
	return h, repo, gdb
}

func mustCreateGroup(t *testing.T, repo *repository.UserGroupRepo, name string) *db.UserGroup {
	t.Helper()
	g, err := repo.Create(name, testCallerEmail)
	if err != nil {
		t.Fatalf("seed group: %v", err)
	}
	return g
}

func expectStatus(t *testing.T, h *Handler, method, path, body string, want int) string {
	t.Helper()
	rec := serveAPI(h, adminRequest(method, path, body))
	if rec.Code != want {
		t.Fatalf("%s %s = %d, want %d (body=%s)", method, path, rec.Code, want, rec.Body.String())
	}
	return rec.Body.String()
}

func TestUserGroupHandlers(t *testing.T) {
	t.Run("POST GET PATCH DELETE happy path", func(t *testing.T) {
		h, _ := newUserGroupTestHandler(t)

		if got := expectStatus(t, h, http.MethodGet, "/api/v1/user-groups", "", 200); strings.TrimSpace(got) != "[]" {
			t.Fatalf("empty list = %s, want []", got)
		}
		var g db.UserGroup
		body := expectStatus(t, h, http.MethodPost, "/api/v1/user-groups", `{"name":"  Boss  "}`, 201)
		if err := json.Unmarshal([]byte(body), &g); err != nil || g.Name != "Boss" || g.ID == "" || g.CreatedBy != testCallerEmail {
			t.Fatalf("POST = %s err=%v", body, err)
		}
		expectStatus(t, h, http.MethodPut, "/api/v1/user-groups/"+g.ID+"/members", `{"email":"Bob@Example.com"}`, 204)

		var list []db.UserGroup
		if err := json.Unmarshal([]byte(expectStatus(t, h, http.MethodGet, "/api/v1/user-groups", "", 200)), &list); err != nil {
			t.Fatal(err)
		}
		if len(list) != 1 || len(list[0].Members) != 1 || list[0].Members[0] != "bob@example.com" {
			t.Fatalf("list = %+v", list)
		}

		body = expectStatus(t, h, http.MethodPatch, "/api/v1/user-groups/"+g.ID, `{"name":"Bosses"}`, 200)
		var renamed db.UserGroup
		if err := json.Unmarshal([]byte(body), &renamed); err != nil || renamed.Name != "Bosses" || len(renamed.Members) != 1 {
			t.Fatalf("PATCH = %s err=%v", body, err)
		}

		expectStatus(t, h, http.MethodDelete, "/api/v1/user-groups/"+g.ID+"/members/BOB@example.com", "", 204)
		expectStatus(t, h, http.MethodDelete, "/api/v1/user-groups/"+g.ID+"/members/bob@example.com", "", 404)
		expectStatus(t, h, http.MethodDelete, "/api/v1/user-groups/"+g.ID, "", 204)
		expectStatus(t, h, http.MethodDelete, "/api/v1/user-groups/"+g.ID, "", 404)
	})

	t.Run("name validation", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		g := mustCreateGroup(t, repo, "Boss")
		long := strings.Repeat("a", 101)
		for _, body := range []string{`{"name":""}`, `{"name":"   "}`, `{}`, `{"name":"` + long + `"}`, `not json`} {
			expectStatus(t, h, http.MethodPost, "/api/v1/user-groups", body, 400)
			expectStatus(t, h, http.MethodPatch, "/api/v1/user-groups/"+g.ID, body, 400)
		}
		expectStatus(t, h, http.MethodPost, "/api/v1/user-groups", `{"name":"`+strings.Repeat("é", 100)+`"}`, 201)
	})

	t.Run("duplicate name is 409, unknown group is 404", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		mustCreateGroup(t, repo, "Boss")
		other := mustCreateGroup(t, repo, "Sales")
		expectStatus(t, h, http.MethodPost, "/api/v1/user-groups", `{"name":"Boss"}`, 409)
		expectStatus(t, h, http.MethodPatch, "/api/v1/user-groups/"+other.ID, `{"name":"Boss"}`, 409)
		expectStatus(t, h, http.MethodPatch, "/api/v1/user-groups/nope", `{"name":"X"}`, 404)
		expectStatus(t, h, http.MethodPut, "/api/v1/user-groups/nope/members", `{"email":"bob@example.com"}`, 404)
	})

	t.Run("member email guards", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		g := mustCreateGroup(t, repo, "Boss")
		members := "/api/v1/user-groups/" + g.ID + "/members"

		// 403 on own email, any case, on add and on remove.
		expectStatus(t, h, http.MethodPut, members, `{"email":"Admin@Example.com"}`, 403)
		expectStatus(t, h, http.MethodDelete, members+"/ADMIN@example.com", "", 403)
		// Encoded own email still reaches the guard after URL decoding.
		expectStatus(t, h, http.MethodDelete, members+"/admin%40example.com", "", 403)
		if m, _ := repo.Members(g.ID); len(m) != 0 {
			t.Fatalf("member written despite 403: %v", m)
		}

		// Non-ASCII / control variants of the caller email are 400, never 403/204/404:
		// MySQL's collation would fold them onto the caller's own row.
		for _, e := range []string{`admin@example.com\u0001`, `ädmin@example.com`, `admin@example.com\u007f`, `admin@examplé.com`, `a b@x.com`} {
			expectStatus(t, h, http.MethodPut, members, `{"email":"`+e+`"}`, 400)
		}
		for _, p := range []string{"admin@example.com%01", "%C3%A4dmin@example.com", "admin@example.com%7F", "admin@example.com%00", "a%20b@x.com"} {
			expectStatus(t, h, http.MethodDelete, members+"/"+p, "", 400)
		}
		expectStatus(t, h, http.MethodPut, members, `{"email":""}`, 400)
		expectStatus(t, h, http.MethodPut, members, `{"email":"`+strings.Repeat("a", 250)+`@x.com"}`, 400)
		expectStatus(t, h, http.MethodPut, members, `bad`, 400)
	})

	t.Run("caller email not printable ASCII fails closed on member routes", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		g := mustCreateGroup(t, repo, "Boss")
		members := "/api/v1/user-groups/" + g.ID + "/members"
		// "josé@x.fr" folds onto "jose@x.fr" in MySQL but fails EqualFold.
		for _, caller := range []string{"josé@x.fr", "", "jose@x.fr\x01", "jose @x.fr"} {
			for _, r := range []struct{ m, p, b string }{
				{http.MethodPut, members, `{"email":"jose@x.fr"}`},
				{http.MethodDelete, members + "/jose@x.fr", ""},
			} {
				req := adminRequest(r.m, r.p, r.b)
				req = req.WithContext(context.WithValue(req.Context(), auth.ContextKeyUserEmail, caller))
				rec := serveAPI(h, req)
				if rec.Code != http.StatusForbidden || strings.Contains(rec.Body.String(), errOwnGroupMembership) {
					t.Fatalf("%s caller %q = %d %s, want 403 with the identity message", r.m, caller, rec.Code, rec.Body.String())
				}
			}
		}
		if m, _ := repo.Members(g.ID); len(m) != 0 {
			t.Fatalf("member written despite 403: %v", m)
		}
	})

	t.Run("delete group logs once, not on 404 or 409", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		g := mustCreateGroup(t, repo, "Boss")
		used := mustCreateGroup(t, repo, "Used")
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi","group_id":"`+used.ID+`"}`, 204)
		var buf bytes.Buffer
		orig := log.Writer()
		log.SetOutput(&buf)
		defer log.SetOutput(orig)
		expectStatus(t, h, http.MethodDelete, "/api/v1/user-groups/nope", "", 404)
		expectStatus(t, h, http.MethodDelete, "/api/v1/user-groups/"+used.ID, "", 409)
		if strings.Contains(buf.String(), "deleted group") {
			t.Fatalf("logged on failure: %s", buf.String())
		}
		expectStatus(t, h, http.MethodDelete, "/api/v1/user-groups/"+g.ID, "", 204)
		if n := strings.Count(buf.String(), "deleted group"); n != 1 || !strings.Contains(buf.String(), `"`+testCallerEmail+`" deleted group "`+g.ID+`"`) {
			t.Fatalf("delete log count = %d: %s", n, buf.String())
		}
	})

	t.Run("unexpected repo error is a generic 500 and is logged server-side", func(t *testing.T) {
		h, repo, gdb := newUserGroupTestEnv(t)
		g := mustCreateGroup(t, repo, "Boss")
		sqlDB, err := gdb.DB()
		if err != nil || sqlDB.Close() != nil {
			t.Fatalf("close db: %v", err)
		}
		var buf bytes.Buffer
		orig := log.Writer()
		log.SetOutput(&buf)
		defer log.SetOutput(orig)
		for _, r := range []struct{ m, p, b string }{
			{http.MethodGet, "/api/v1/user-groups", ""},
			{http.MethodPost, "/api/v1/user-groups", `{"name":"X"}`},
			{http.MethodPut, "/api/v1/user-groups/" + g.ID + "/members", `{"email":"bob@example.com"}`},
			{http.MethodGet, "/api/v1/server-protected-groups?server_id=srv-leexi", ""},
		} {
			body := expectStatus(t, h, r.m, r.p, r.b, 500)
			if strings.TrimSpace(body) != `{"error":"internal error"}` {
				t.Fatalf("%s %s body = %s", r.m, r.p, body)
			}
		}
		if !strings.Contains(buf.String(), "closed") {
			t.Fatalf("driver error not logged server-side: %q", buf.String())
		}
		if strings.Contains(buf.String(), "bob@example.com") {
			t.Fatalf("email in error log: %q", buf.String())
		}
	})

	t.Run("delete group in use is 409", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		g := mustCreateGroup(t, repo, "Boss")
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi","group_id":"`+g.ID+`"}`, 204)
		expectStatus(t, h, http.MethodDelete, "/api/v1/user-groups/"+g.ID, "", 409)
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi","group_id":null}`, 204)
		expectStatus(t, h, http.MethodDelete, "/api/v1/user-groups/"+g.ID, "", 204)
	})

	t.Run("paths and methods", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		g := mustCreateGroup(t, repo, "Boss")
		expectStatus(t, h, http.MethodGet, "/api/v1/user-groups/"+g.ID, "", 405)
		expectStatus(t, h, http.MethodPut, "/api/v1/user-groups", "", 405)
		expectStatus(t, h, http.MethodGet, "/api/v1/user-groups/"+g.ID+"/members", "", 405)
		expectStatus(t, h, http.MethodPut, "/api/v1/user-groups/"+g.ID+"/members/bob@example.com", `{}`, 405)
		for _, p := range []string{"/api/v1/user-groups/", "/api/v1/user-groups/" + g.ID + "/", "/api/v1/user-groups/" + g.ID + "/other", "/api/v1/user-groups/" + g.ID + "/members/"} {
			expectStatus(t, h, http.MethodDelete, p, "", 404)
		}
	})

	t.Run("repo not wired is 503", func(t *testing.T) {
		h := &Handler{}
		for _, r := range []struct{ m, p, b string }{
			{http.MethodGet, "/api/v1/user-groups", ""},
			{http.MethodPost, "/api/v1/user-groups", `{"name":"x"}`},
			{http.MethodPatch, "/api/v1/user-groups/x", `{"name":"x"}`},
			{http.MethodDelete, "/api/v1/user-groups/x", ""},
			{http.MethodPut, "/api/v1/user-groups/x/members", `{"email":"b@x.com"}`},
			{http.MethodDelete, "/api/v1/user-groups/x/members/b@x.com", ""},
			{http.MethodGet, "/api/v1/server-protected-groups?server_id=s", ""},
			{http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"s","group_id":null}`},
		} {
			expectStatus(t, h, r.m, r.p, r.b, 503)
		}
	})

	t.Run("non-admin is 403 on every route and path variant", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		g := mustCreateGroup(t, repo, "Boss")
		for _, r := range []struct{ m, p string }{
			{http.MethodGet, "/api/v1/user-groups"},
			{http.MethodGet, "/api/v1/user-groups/"},
			{http.MethodPatch, "/api/v1/user-groups/" + g.ID},
			{http.MethodDelete, "/api/v1/user-groups/" + g.ID + "/"},
			{http.MethodPut, "/api/v1/user-groups/" + g.ID + "/members"},
			{http.MethodDelete, "/api/v1/user-groups/" + g.ID + "/members/bob@example.com"},
			{http.MethodDelete, "/api/v1/user-groups/" + g.ID + "/members/bob%2Fx@example.com"},
			{http.MethodGet, "/api/v1/server-protected-groups?server_id=srv-leexi"},
			{http.MethodGet, "/api/v1/server-protected-groups/"},
			{http.MethodPut, "/api/v1/server-protected-groups"},
		} {
			for _, role := range []string{auth.RoleReadOnly, auth.RoleConfigOnly} {
				req := adminRequest(r.m, r.p, "")
				req = req.WithContext(context.WithValue(req.Context(), auth.ContextKeyUserRole, role))
				if rec := serveAPI(h, req); rec.Code != http.StatusForbidden {
					t.Fatalf("%s %s as %s = %d, want 403", r.m, r.p, role, rec.Code)
				}
			}
		}
	})

	t.Run("changes log one line each, newline in actor cannot forge one", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		g := mustCreateGroup(t, repo, "Boss")
		var buf bytes.Buffer
		orig := log.Writer()
		log.SetOutput(&buf)
		defer log.SetOutput(orig)

		expectStatus(t, h, http.MethodPut, "/api/v1/user-groups/"+g.ID+"/members", `{"email":"bob@example.com"}`, 204)
		expectStatus(t, h, http.MethodDelete, "/api/v1/user-groups/"+g.ID+"/members/bob@example.com", "", 204)
		// Hostile actor: member routes now refuse it (403), the other routes must log it escaped.
		evil := func(method, path, body string) {
			req := adminRequest(method, path, body)
			req = req.WithContext(context.WithValue(req.Context(), auth.ContextKeyUserEmail, "evil\n[groups] forged"))
			if rec := serveAPI(h, req); rec.Code != 204 {
				t.Fatalf("%s %s = %d", method, path, rec.Code)
			}
		}
		evil(http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi","group_id":"`+g.ID+`"}`)
		evil(http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi","group_id":null}`)
		evil(http.MethodDelete, "/api/v1/user-groups/"+g.ID, "")

		var lines []string
		for _, l := range strings.Split(strings.TrimSpace(buf.String()), "\n") {
			if strings.Contains(l, "[groups]") {
				lines = append(lines, l)
			}
		}
		if len(lines) != 5 {
			t.Fatalf("log lines = %d, want 5:\n%s", len(lines), buf.String())
		}
		if !strings.Contains(lines[0], "added") || !strings.Contains(lines[0], "bob@example.com") || !strings.Contains(lines[0], g.ID) {
			t.Fatalf("add line = %q", lines[0])
		}
		if !strings.Contains(lines[1], "removed") {
			t.Fatalf("remove line = %q", lines[1])
		}
		if !strings.Contains(lines[2], "set protected group of server") || !strings.Contains(lines[2], g.ID) || !strings.Contains(lines[3], "none") {
			t.Fatalf("protected lines = %q / %q", lines[2], lines[3])
		}
		if !strings.Contains(lines[4], "deleted group") || !strings.Contains(lines[4], g.ID) {
			t.Fatalf("delete line = %q", lines[4])
		}
	})
}

func TestServerProtectedGroupHandlers(t *testing.T) {
	t.Run("GET none, PUT set, GET set, PUT null clears", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		g := mustCreateGroup(t, repo, "Boss")

		if got := expectStatus(t, h, http.MethodGet, "/api/v1/server-protected-groups?server_id=srv-leexi", "", 200); !strings.Contains(got, `"group_id":null`) || !strings.Contains(got, `"server_id":"srv-leexi"`) {
			t.Fatalf("none = %s", got)
		}
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi","group_id":"`+g.ID+`"}`, 204)
		got := expectStatus(t, h, http.MethodGet, "/api/v1/server-protected-groups?server_id=srv-leexi", "", 200)
		if !strings.Contains(got, `"group_id":"`+g.ID+`"`) {
			t.Fatalf("set = %s", got)
		}
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi","group_id":null}`, 204)
		if _, ok, _ := repo.ProtectedGroup("srv-leexi"); ok {
			t.Fatal("protected group still set")
		}
	})

	t.Run("errors", func(t *testing.T) {
		h, repo := newUserGroupTestHandler(t)
		g := mustCreateGroup(t, repo, "Boss")
		expectStatus(t, h, http.MethodGet, "/api/v1/server-protected-groups", "", 400)
		expectStatus(t, h, http.MethodGet, "/api/v1/server-protected-groups?server_id=%20", "", 400)
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `bad`, 400)
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"group_id":"`+g.ID+`"}`, 400)
		// Missing group_id is 400, not "remove": only an explicit null removes.
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi"}`, 400)
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi","group_id":""}`, 400)
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi","group_id":5}`, 400)
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"nope","group_id":"`+g.ID+`"}`, 404)
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"nope","group_id":null}`, 404)
		expectStatus(t, h, http.MethodPut, "/api/v1/server-protected-groups", `{"server_id":"srv-leexi","group_id":"nope"}`, 404)
		expectStatus(t, h, http.MethodPost, "/api/v1/server-protected-groups", `{}`, 405)
	})
}
