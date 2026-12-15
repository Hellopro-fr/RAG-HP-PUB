package gateway

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/leexiadmin"
	"mcp-gateway/internal/scopetoken"
)

const leexiDenySentinel = "00000000-0000-0000-0000-000000000000"

// fakeAccessLevels implements AccessLevelLookup in memory. err, when set, is
// returned for every lookup.
type fakeAccessLevels struct {
	rows map[string]string // "server_id|email" -> level
	err  error
}

func (f *fakeAccessLevels) Level(serverID, email string) (string, bool, error) {
	if f.err != nil {
		return "", false, f.err
	}
	level, ok := f.rows[serverID+"|"+email]
	return level, ok, nil
}

func leexiServerWithTeams(t *testing.T) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/admin/users") {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Write([]byte(`{"users":[
			{"uuid":"u-alice","email":"alice@example.com","team_uuid":"t-1"},
			{"uuid":"u-carol","email":"carol@example.com","team_uuid":"t-1"},
			{"uuid":"u-dave","email":"dave@example.com"},
			{"uuid":"u-erin","email":"erin@example.com","team_uuid":"t-2"},
			{"uuid":"","email":"blank-teammate@example.com","team_uuid":"t-2"},
			{"uuid":"","email":"nouuid@example.com","team_uuid":"t-3"}
		]}`))
	}))
}

func TestLeexiLevelHeader(t *testing.T) {
	srv := leexiServerWithTeams(t)
	defer srv.Close()
	failing := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "boom", http.StatusInternalServerError)
	}))
	defer failing.Close()

	const serverID = "srv-leexi"
	row := func(email, level string) *fakeAccessLevels {
		return &fakeAccessLevels{rows: map[string]string{serverID + "|" + email: level}}
	}
	grant := func(email string) *fakeServerAuth {
		return &fakeServerAuth{grants: map[string]map[string]bool{serverID: {email: true}}}
	}
	// A token filter on u-bob: if the email path read it, the header would be "u-bob".
	bobFilter := &scopetoken.LeexiFilterContext{Mode: "users", AllowedUserUUIDs: []string{"u-bob"}}

	tests := []struct {
		name      string
		email     string // "" = no end-user email (scope token, client_credentials)
		levels    AccessLevelLookup
		grants    *fakeServerAuth
		leexiURL  string // "" = srv
		filter    *scopetoken.LeexiFilterContext
		wantLevel string // checked through EffectiveLeexiLevel when email != ""
		want      string // "" = header absent
	}{
		{name: "row deny", email: "alice@example.com", levels: row("alice@example.com", db.AccessLevelDeny), filter: bobFilter, wantLevel: db.AccessLevelDeny, want: leexiDenySentinel},
		{name: "row self", email: "alice@example.com", levels: row("alice@example.com", db.AccessLevelSelf), filter: bobFilter, wantLevel: db.AccessLevelSelf, want: "u-alice"},
		{name: "row team", email: "alice@example.com", levels: row("alice@example.com", db.AccessLevelTeam), filter: bobFilter, wantLevel: db.AccessLevelTeam, want: "u-alice,u-carol"},
		{name: "row all", email: "alice@example.com", levels: row("alice@example.com", db.AccessLevelAll), filter: bobFilter, wantLevel: db.AccessLevelAll, want: ""},
		{name: "row team, user has no team_uuid", email: "dave@example.com", levels: row("dave@example.com", db.AccessLevelTeam), filter: bobFilter, wantLevel: db.AccessLevelTeam, want: "u-dave"},
		{name: "row self, no Leexi match", email: "sysadmin@example.com", levels: row("sysadmin@example.com", db.AccessLevelSelf), filter: bobFilter, wantLevel: db.AccessLevelSelf, want: leexiDenySentinel},
		{name: "row with unknown level", email: "alice@example.com", levels: row("alice@example.com", "bogus"), filter: bobFilter, wantLevel: db.AccessLevelDeny, want: leexiDenySentinel},
		{name: "grant without row", email: "alice@example.com", levels: &fakeAccessLevels{}, grants: grant("alice@example.com"), filter: bobFilter, wantLevel: db.AccessLevelAll, want: ""},
		{name: "grant + row self", email: "alice@example.com", levels: row("alice@example.com", db.AccessLevelSelf), grants: grant("alice@example.com"), filter: bobFilter, wantLevel: db.AccessLevelSelf, want: "u-alice"},
		{name: "no row, Leexi match", email: "alice@example.com", levels: &fakeAccessLevels{}, filter: bobFilter, wantLevel: db.AccessLevelSelf, want: "u-alice"},
		{name: "nil lookup, Leexi match", email: "alice@example.com", filter: bobFilter, wantLevel: db.AccessLevelSelf, want: "u-alice"},
		{name: "admin with no Leexi match and no row", email: "sysadmin@example.com", levels: &fakeAccessLevels{}, filter: bobFilter, wantLevel: db.AccessLevelDeny, want: leexiDenySentinel},
		{name: "level lookup error", email: "alice@example.com", levels: &fakeAccessLevels{err: errors.New("db down")}, grants: grant("alice@example.com"), filter: bobFilter, wantLevel: db.AccessLevelDeny, want: leexiDenySentinel},
		{name: "user with empty uuid, row self", email: "nouuid@example.com", levels: row("nouuid@example.com", db.AccessLevelSelf), filter: bobFilter, wantLevel: db.AccessLevelSelf, want: leexiDenySentinel},
		{name: "user with empty uuid, row team", email: "nouuid@example.com", levels: row("nouuid@example.com", db.AccessLevelTeam), filter: bobFilter, wantLevel: db.AccessLevelTeam, want: leexiDenySentinel},
		{name: "user with empty uuid, no row", email: "nouuid@example.com", levels: &fakeAccessLevels{}, filter: bobFilter, wantLevel: db.AccessLevelDeny, want: leexiDenySentinel},
		{name: "row team, empty-uuid teammate dropped", email: "erin@example.com", levels: row("erin@example.com", db.AccessLevelTeam), filter: bobFilter, wantLevel: db.AccessLevelTeam, want: "u-erin"},
		{name: "row team, Leexi user-list API 500", email: "alice@example.com", levels: row("alice@example.com", db.AccessLevelTeam), leexiURL: failing.URL, filter: bobFilter, wantLevel: db.AccessLevelTeam, want: leexiDenySentinel},
		{name: "no row, Leexi user-list API 500", email: "alice@example.com", levels: &fakeAccessLevels{}, leexiURL: failing.URL, filter: bobFilter, wantLevel: db.AccessLevelDeny, want: leexiDenySentinel},
		{name: "no email: token filter users", levels: &fakeAccessLevels{err: errors.New("never read")}, grants: grant("alice@example.com"), filter: bobFilter, want: "u-bob"},
		// The middleware puts no filter on ctx for mode "none".
		{name: "no email: no token filter", levels: &fakeAccessLevels{err: errors.New("never read")}, want: ""},
		{name: "no email: token filter teams", filter: &scopetoken.LeexiFilterContext{Mode: "teams", AllowedTeamUUIDs: []string{"t-1"}}, want: "u-alice,u-carol"},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			leexiURL := srv.URL
			if tc.leexiURL != "" {
				leexiURL = tc.leexiURL
			}
			sg := &ScopedGateway{
				leexiAdmin: leexiadmin.NewClient(leexiURL, "tok"),
				gatewayUsers: &fakeUserRepo{rows: map[string]*db.GatewayUser{
					"sysadmin@example.com": {Email: "sysadmin@example.com", Role: auth.RoleAdmin},
				}},
			}
			if tc.grants != nil {
				sg.serverAuth = tc.grants
			}
			if tc.levels != nil {
				sg.SetAccessLevels(tc.levels)
			}
			ctx := context.Background()
			if tc.email != "" {
				ctx = ctxWithEmail(tc.email)
			}
			if tc.filter != nil {
				ctx = context.WithValue(ctx, scopetoken.LeexiFilterContextKey, tc.filter)
			}

			if tc.email != "" {
				if got := sg.EffectiveLeexiLevel(ctx, tc.email, serverID); got != tc.wantLevel {
					t.Errorf("EffectiveLeexiLevel = %q, want %q", got, tc.wantLevel)
				}
			}

			backend := &BackendServer{ID: serverID, ToolPrefix: leexiToolPrefix, AuthHeaders: map[string]string{"X-Static-Auth": "secret"}}
			headers := sg.requestHeadersFor(ctx, backend)
			got, present := headers[LeexiAllowedParticipantsHeader]
			if tc.want == "" && present {
				t.Errorf("header = %q, want absent", got)
			}
			if tc.want != "" && got != tc.want {
				t.Errorf("header = %q, want %q", got, tc.want)
			}
			if headers["X-Static-Auth"] != "secret" {
				t.Errorf("static auth header lost: %v", headers)
			}
		})
	}
}

// Token path (no end-user email): an empty participant UUID must never reach
// the header, because an empty value reads as "unrestricted" downstream.
func TestLeexiTokenPathDropsEmpty(t *testing.T) {
	srv := leexiServerWithTeams(t)
	defer srv.Close()
	sg := &ScopedGateway{leexiAdmin: leexiadmin.NewClient(srv.URL, "tok")}

	tests := []struct {
		name   string
		filter *scopetoken.LeexiFilterContext
		want   string
	}{
		{"users with only an empty uuid", &scopetoken.LeexiFilterContext{Mode: "users", AllowedUserUUIDs: []string{""}}, leexiDenySentinel},
		{"creator with only an empty uuid", &scopetoken.LeexiFilterContext{Mode: "creator", AllowedUserUUIDs: []string{""}}, leexiDenySentinel},
		{"users with an empty and a real uuid", &scopetoken.LeexiFilterContext{Mode: "users", AllowedUserUUIDs: []string{"", "u-1"}}, "u-1"},
		{"teams whose members all have an empty uuid", &scopetoken.LeexiFilterContext{Mode: "teams", AllowedTeamUUIDs: []string{"t-3"}}, leexiDenySentinel},
		{"teams with one empty and one real member", &scopetoken.LeexiFilterContext{Mode: "teams", AllowedTeamUUIDs: []string{"t-2"}}, "u-erin"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ctx := context.WithValue(context.Background(), scopetoken.LeexiFilterContextKey, tt.filter)
			headers := map[string]string{}
			sg.injectLeexiHeader(ctx, headers, "srv-leexi")
			if got := headers[LeexiAllowedParticipantsHeader]; got != tt.want {
				t.Fatalf("header = %q, want %q", got, tt.want)
			}
		})
	}
}

// A static auth header of the backend row, whatever its case, never competes
// with the computed value: BackendClient canonicalises names, so two spellings
// would overwrite each other at random. At level all nothing is computed and
// the static header stays.
func TestLeexiLevelHeader_StaticHeader(t *testing.T) {
	srv := leexiServerWithTeams(t)
	defer srv.Close()
	const static = "u-static"
	backend := &BackendServer{ID: "srv-leexi", ToolPrefix: leexiToolPrefix, AuthHeaders: map[string]string{
		"x-leexi-allowed-participants": static,
		"X-LEEXI-Allowed-Participants": static,
	}}
	tokenFilter := func(uuids ...string) context.Context {
		return context.WithValue(context.Background(), scopetoken.LeexiFilterContextKey,
			&scopetoken.LeexiFilterContext{Mode: "users", AllowedUserUUIDs: uuids})
	}

	tests := []struct {
		name  string
		ctx   context.Context
		level string // row of alice
		want  string
		count int
	}{
		{"level self", ctxWithEmail("alice@example.com"), db.AccessLevelSelf, "u-alice", 1},
		{"level deny", ctxWithEmail("alice@example.com"), db.AccessLevelDeny, leexiDenySentinel, 1},
		{"level all", ctxWithEmail("alice@example.com"), db.AccessLevelAll, static, 2},
		{"token filter", tokenFilter("u-bob"), "", "u-bob", 1},
		{"empty token filter", tokenFilter(""), "", leexiDenySentinel, 1},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			sg := &ScopedGateway{leexiAdmin: leexiadmin.NewClient(srv.URL, "tok")}
			sg.SetAccessLevels(&fakeAccessLevels{rows: map[string]string{"srv-leexi|alice@example.com": tc.level}})
			for range 20 { // map order is random
				n := 0
				for k, v := range sg.requestHeadersFor(tc.ctx, backend) {
					if !strings.EqualFold(k, LeexiAllowedParticipantsHeader) {
						continue
					}
					n++
					if v != tc.want {
						t.Fatalf("%s = %q, want %q", k, v, tc.want)
					}
				}
				if n != tc.count {
					t.Fatalf("%d spellings of the header sent, want %d", n, tc.count)
				}
			}
		})
	}
}

// anyLevels mimics MySQL's accent-folding collation: one level for every email.
type anyLevels string

func (a anyLevels) Level(string, string) (string, bool, error) { return string(a), a != "", nil }

// anyGrant mimics the same folding on server_authorizations.
type anyGrant struct{}

func (anyGrant) IsAuthorized(string, string) bool { return true }

// TestEffectiveLeexiLevel_LookAlike: an email outside printable ASCII is deny
// before any lookup, whatever a folding lookup would answer; normal emails,
// upper case included, keep their level.
func TestEffectiveLeexiLevel_LookAlike(t *testing.T) {
	srv := leexiServerWithTeams(t)
	defer srv.Close()
	const serverID = "srv-leexi"
	newSG := func(levels AccessLevelLookup, grant bool) *ScopedGateway {
		sg := &ScopedGateway{leexiAdmin: leexiadmin.NewClient(srv.URL, "tok")}
		if levels != nil {
			sg.SetAccessLevels(levels)
		}
		if grant {
			sg.serverAuth = anyGrant{}
		}
		return sg
	}
	// U+0130 lower-cases to "i": "alİce" would match the Leexi user alice.
	lookAlikes := []string{"alİce@example.com", "älice@example.com", "alice@example.com\u0001", "alice@example.com "}
	for _, email := range lookAlikes {
		for _, level := range []string{db.AccessLevelDeny, db.AccessLevelSelf, db.AccessLevelTeam, db.AccessLevelAll, ""} {
			for _, grant := range []bool{false, true} {
				sg := newSG(anyLevels(level), grant)
				if got := sg.EffectiveLeexiLevel(context.Background(), email, serverID); got != db.AccessLevelDeny {
					t.Errorf("email %q row %q grant %v: level = %q, want deny", email, level, grant, got)
				}
			}
		}
	}
	if got := newSG(nil, false).EffectiveLeexiLevel(context.Background(), "", serverID); got != db.AccessLevelDeny {
		t.Errorf("empty email: level = %q, want deny", got)
	}
	for _, email := range []string{"alice@example.com", "Alice@Example.COM"} {
		if got := newSG(anyLevels(db.AccessLevelAll), false).EffectiveLeexiLevel(context.Background(), email, serverID); got != db.AccessLevelAll {
			t.Errorf("%q with row all: level = %q, want all", email, got)
		}
		if got := newSG(anyLevels(""), true).EffectiveLeexiLevel(context.Background(), email, serverID); got != db.AccessLevelAll {
			t.Errorf("%q with grant: level = %q, want all", email, got)
		}
		if got := newSG(anyLevels(""), false).EffectiveLeexiLevel(context.Background(), email, serverID); got != db.AccessLevelSelf {
			t.Errorf("%q with Leexi user only: level = %q, want self", email, got)
		}
	}
}
