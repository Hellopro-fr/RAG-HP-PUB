package api

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"mcp-gateway/internal/accountdir"
	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/repository"
)

const groupLevelPath = "/api/v1/server-group-levels"

type groupLevelEnv struct {
	h         *Handler
	repo      *repository.ServerGroupLevelRepo
	directory *int // HTTP status the fake account-service answers; 200 = healthy
}

// newGroupLevelEnv wires a Handler with a real repo on SQLite and a fake
// account-service that knows the groups g-ceo (2 members) and g-lead (1).
func newGroupLevelEnv(t *testing.T) *groupLevelEnv {
	t.Helper()
	h, _, gdb := newAccessLevelTestEnv(t)
	if err := gdb.Exec(`CREATE TABLE server_group_levels (
		server_id TEXT NOT NULL, group_id TEXT NOT NULL, rank_no INTEGER NOT NULL,
		level TEXT NOT NULL, created_by TEXT NOT NULL DEFAULT '', created_at datetime,
		PRIMARY KEY (server_id, group_id))`).Error; err != nil {
		t.Fatalf("create table: %v", err)
	}
	status := http.StatusOK
	account := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if status != http.StatusOK {
			http.Error(w, "down", status)
			return
		}
		fmt.Fprint(w, `{"groups":[
			{"id":"g-ceo","name":"CEO","members":["ceo@example.com","ceo2@example.com"]},
			{"id":"g-lead","name":"Lead","members":["lead@example.com"]}]}`)
	}))
	t.Cleanup(account.Close)
	repo := repository.NewServerGroupLevelRepo(gdb)
	h.SetServerGroupLevels(repo, accountdir.New(account.URL, "tok"))
	return &groupLevelEnv{h: h, repo: repo, directory: &status}
}

func (e *groupLevelEnv) rows(t *testing.T, serverID string) []db.ServerGroupLevel {
	t.Helper()
	rows, err := e.repo.ListByServer(serverID)
	if err != nil {
		t.Fatal(err)
	}
	return rows
}

func (e *groupLevelEnv) seed(t *testing.T) {
	t.Helper()
	if err := e.repo.Replace(testLeexiServerID, []db.ServerGroupLevel{
		{GroupID: "g-ceo", Rank: 1, Level: "all"},
		{GroupID: "g-gone", Rank: 2, Level: "self"}, // group deleted in account-service
	}); err != nil {
		t.Fatal(err)
	}
}

func errorBody(t *testing.T, rec *httptest.ResponseRecorder) string {
	t.Helper()
	var body map[string]string
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || body["error"] == "" {
		t.Fatalf("body %q is not {\"error\":\"...\"}", rec.Body.String())
	}
	return body["error"]
}

func TestServerGroupLevelNotWired(t *testing.T) {
	h, _ := newAccessLevelTestHandler(t) // no SetServerGroupLevels
	for _, req := range []*http.Request{
		adminRequest(http.MethodGet, groupLevelPath+"?server_id=srv-leexi", ""),
		adminRequest(http.MethodPut, groupLevelPath, `{"server_id":"srv-leexi","levels":[]}`),
	} {
		rec := serveAPI(h, req)
		if rec.Code != http.StatusServiceUnavailable {
			t.Errorf("%s: status = %d, want 503", req.Method, rec.Code)
		}
		errorBody(t, rec)
	}
}

func TestServerGroupLevelGet(t *testing.T) {
	t.Run("groups from the directory, every stored row in levels", func(t *testing.T) {
		e := newGroupLevelEnv(t)
		e.seed(t)
		rec := serveAPI(e.h, adminRequest(http.MethodGet, groupLevelPath+"?server_id=srv-leexi", ""))
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200 (body=%s)", rec.Code, rec.Body.String())
		}
		const want = `{"groups":[{"id":"g-ceo","name":"CEO","member_count":2},{"id":"g-lead","name":"Lead","member_count":1}],` +
			`"levels":[{"group_id":"g-ceo","rank":1,"level":"all"},{"group_id":"g-gone","rank":2,"level":"self"}]}`
		if got := strings.TrimSpace(rec.Body.String()); got != want {
			t.Errorf("body = %s\nwant   %s", got, want)
		}
	})
	t.Run("no row gives [] not null", func(t *testing.T) {
		e := newGroupLevelEnv(t)
		rec := serveAPI(e.h, adminRequest(http.MethodGet, groupLevelPath+"?server_id=srv-leexi", ""))
		if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"levels":[]`) {
			t.Fatalf("status %d body %s, want 200 with \"levels\":[]", rec.Code, rec.Body.String())
		}
	})
	t.Run("missing server_id is 400", func(t *testing.T) {
		e := newGroupLevelEnv(t)
		rec := serveAPI(e.h, adminRequest(http.MethodGet, groupLevelPath, ""))
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("status = %d, want 400", rec.Code)
		}
		errorBody(t, rec)
	})
	t.Run("directory error is 502, never an empty list", func(t *testing.T) {
		e := newGroupLevelEnv(t)
		*e.directory = http.StatusInternalServerError
		rec := serveAPI(e.h, adminRequest(http.MethodGet, groupLevelPath+"?server_id=srv-leexi", ""))
		if rec.Code != http.StatusBadGateway {
			t.Fatalf("status = %d, want 502 (body=%s)", rec.Code, rec.Body.String())
		}
		errorBody(t, rec)
	})
}

func TestServerGroupLevelPut(t *testing.T) {
	t.Run("204 replaces the whole list", func(t *testing.T) {
		e := newGroupLevelEnv(t)
		e.seed(t)
		rec := serveAPI(e.h, adminRequest(http.MethodPut, groupLevelPath,
			`{"server_id":"srv-leexi","levels":[{"group_id":"g-lead","rank":2,"level":"team"},{"group_id":"g-ceo","rank":1,"level":"all"}]}`))
		if rec.Code != http.StatusNoContent {
			t.Fatalf("status = %d, want 204 (body=%s)", rec.Code, rec.Body.String())
		}
		got := e.rows(t, testLeexiServerID)
		if len(got) != 2 || got[0].GroupID != "g-ceo" || got[0].Rank != 1 || got[0].Level != "all" ||
			got[1].GroupID != "g-lead" || got[1].Rank != 2 || got[1].Level != "team" {
			t.Fatalf("rows = %+v, want g-ceo 1/all then g-lead 2/team (g-gone replaced)", got)
		}
		if got[0].CreatedBy != testCallerEmail {
			t.Errorf("created_by = %q, want %q", got[0].CreatedBy, testCallerEmail)
		}
	})

	t.Run("[] removes the list", func(t *testing.T) {
		e := newGroupLevelEnv(t)
		e.seed(t)
		rec := serveAPI(e.h, adminRequest(http.MethodPut, groupLevelPath, `{"server_id":"srv-leexi","levels":[]}`))
		if rec.Code != http.StatusNoContent {
			t.Fatalf("status = %d, want 204 (body=%s)", rec.Code, rec.Body.String())
		}
		if got := e.rows(t, testLeexiServerID); len(got) != 0 {
			t.Fatalf("rows = %+v, want none", got)
		}
	})

	t.Run("[] works while the directory is down", func(t *testing.T) {
		e := newGroupLevelEnv(t)
		e.seed(t)
		*e.directory = http.StatusInternalServerError
		rec := serveAPI(e.h, adminRequest(http.MethodPut, groupLevelPath, `{"server_id":"srv-leexi","levels":[]}`))
		if rec.Code != http.StatusNoContent {
			t.Fatalf("status = %d, want 204: removing the list must not need account-service", rec.Code)
		}
	})

	// Every refusal must leave the stored list untouched.
	refusals := []struct {
		name string
		body string
		want int
		down bool // account-service answers 500
	}{
		{"missing levels key is 400", `{"server_id":"srv-leexi"}`, 400, false},
		{"levels null is 400", `{"server_id":"srv-leexi","levels":null}`, 400, false},
		{"invalid JSON is 400", `{"server_id":`, 400, false},
		{"missing server_id is 400", `{"levels":[]}`, 400, false},
		{"rank 0 is 400", `{"server_id":"srv-leexi","levels":[{"group_id":"g-ceo","rank":0,"level":"all"}]}`, 400, false},
		{"rank above the INT column is 400", `{"server_id":"srv-leexi","levels":[{"group_id":"g-ceo","rank":2147483648,"level":"all"}]}`, 400, false},
		{"missing rank is 400", `{"server_id":"srv-leexi","levels":[{"group_id":"g-ceo","level":"all"}]}`, 400, false},
		{"unknown level is 400", `{"server_id":"srv-leexi","levels":[{"group_id":"g-ceo","rank":1,"level":"root"}]}`, 400, false},
		{"empty group_id is 400", `{"server_id":"srv-leexi","levels":[{"group_id":"","rank":1,"level":"all"}]}`, 400, false},
		{"duplicate group is 400", `{"server_id":"srv-leexi","levels":[{"group_id":"g-ceo","rank":1,"level":"all"},{"group_id":"g-ceo","rank":2,"level":"self"}]}`, 400, false},
		{"server is not Leexi is 400", `{"server_id":"srv-other","levels":[{"group_id":"g-ceo","rank":1,"level":"all"}]}`, 400, false},
		{"unknown server is 404", `{"server_id":"srv-nope","levels":[{"group_id":"g-ceo","rank":1,"level":"all"}]}`, 404, false},
		{"unknown group is 404", `{"server_id":"srv-leexi","levels":[{"group_id":"g-nope","rank":1,"level":"all"}]}`, 404, false},
		{"group id in another case is 404", `{"server_id":"srv-leexi","levels":[{"group_id":"G-CEO","rank":1,"level":"all"}]}`, 404, false},
		{"group id with an accent is 404", `{"server_id":"srv-leexi","levels":[{"group_id":"g-cèo","rank":1,"level":"all"}]}`, 404, false},
		{"group id with a trailing space is 404", `{"server_id":"srv-leexi","levels":[{"group_id":"g-ceo ","rank":1,"level":"all"}]}`, 404, false},
		{"directory error is 502", `{"server_id":"srv-leexi","levels":[{"group_id":"g-ceo","rank":1,"level":"all"}]}`, 502, true},
	}
	for _, tc := range refusals {
		t.Run(tc.name, func(t *testing.T) {
			e := newGroupLevelEnv(t)
			e.seed(t)
			before := e.rows(t, testLeexiServerID)
			if tc.down {
				*e.directory = http.StatusInternalServerError
			}
			rec := serveAPI(e.h, adminRequest(http.MethodPut, groupLevelPath, tc.body))
			if rec.Code != tc.want {
				t.Fatalf("status = %d, want %d (body=%s)", rec.Code, tc.want, rec.Body.String())
			}
			errorBody(t, rec)
			if after := e.rows(t, testLeexiServerID); !reflect.DeepEqual(before, after) {
				t.Errorf("list changed by a refused PUT: %+v -> %+v", before, after)
			}
		})
	}

	t.Run("writes one log line", func(t *testing.T) {
		e := newGroupLevelEnv(t)
		prev := log.Writer()
		var buf bytes.Buffer
		log.SetOutput(&buf)
		t.Cleanup(func() { log.SetOutput(prev) })

		serveAPI(e.h, adminRequest(http.MethodPut, groupLevelPath,
			`{"server_id":"srv-leexi","levels":[{"group_id":"g-ceo","rank":1,"level":"all"},{"group_id":"g-lead","rank":2,"level":"team"}]}`))
		const want = "[groups] admin@example.com set group levels of server srv-leexi: g-ceo=1/all g-lead=2/team"
		var lines []string
		for _, l := range strings.Split(buf.String(), "\n") {
			if strings.Contains(l, "[groups]") {
				lines = append(lines, l)
			}
		}
		if len(lines) != 1 || !strings.HasSuffix(lines[0], want) {
			t.Fatalf("log lines = %q, want one ending with %q", lines, want)
		}
		if strings.Contains(buf.String(), "ceo@example.com") {
			t.Error("a member email was logged")
		}
	})

	t.Run("no log line when refused", func(t *testing.T) {
		e := newGroupLevelEnv(t)
		prev := log.Writer()
		var buf bytes.Buffer
		log.SetOutput(&buf)
		t.Cleanup(func() { log.SetOutput(prev) })
		serveAPI(e.h, adminRequest(http.MethodPut, groupLevelPath, `{"server_id":"srv-leexi"}`))
		if strings.Contains(buf.String(), "set group levels") {
			t.Errorf("refused PUT logged %q", buf.String())
		}
	})
}

func TestServerGroupLevelAdminOnly(t *testing.T) {
	for _, role := range []string{auth.RoleReadOnly, auth.RoleConfigOnly} {
		for _, tc := range []struct{ method, target, body string }{
			{http.MethodGet, groupLevelPath + "?server_id=srv-leexi", ""},
			{http.MethodPut, groupLevelPath, `{"server_id":"srv-leexi","levels":[]}`},
		} {
			t.Run(role+" "+tc.method, func(t *testing.T) {
				e := newGroupLevelEnv(t)
				e.seed(t)
				req := adminRequest(tc.method, tc.target, tc.body)
				ctx := context.WithValue(req.Context(), auth.ContextKeyUserRole, role)
				rec := serveAPI(e.h, req.WithContext(ctx))
				if rec.Code != http.StatusForbidden {
					t.Fatalf("status = %d, want 403 (body=%s)", rec.Code, rec.Body.String())
				}
				if len(e.rows(t, testLeexiServerID)) != 2 {
					t.Error("list changed by a non-admin")
				}
			})
		}
	}
}
