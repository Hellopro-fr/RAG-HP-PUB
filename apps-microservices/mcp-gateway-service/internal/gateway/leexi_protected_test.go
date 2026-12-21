package gateway

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"log"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"mcp-gateway/internal/accountdir"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/leexiadmin"
	"mcp-gateway/internal/mcp"
	"mcp-gateway/internal/scopetoken"
	"mcp-gateway/internal/transport"
)

const (
	uuidBoss1 = "11111111-aaaa-4aaa-8aaa-111111111111"
	uuidBoss2 = "22222222-bbbb-4bbb-8bbb-222222222222"
	uuidAdmin = "33333333-cccc-4ccc-8ccc-333333333333"
	uuidOther = "44444444-dddd-4ddd-8ddd-444444444444"

	protectedServerID = "srv-leexi"
)

// bossGroups ranks one group on protectedServerID: everybody else is below it.
func bossGroups(members ...string) *fakeGroups {
	return &fakeGroups{
		rows:   []db.ServerGroupLevel{groupLevel("g-boss", 1, db.AccessLevelAll)},
		groups: []accountdir.Group{{ID: "g-boss", Members: members}},
	}
}

// wireGroups wires groups and the individual levels into gw like app.go.
func wireGroups(gw *Gateway, levels AccessLevelLookup, groups *fakeGroups) {
	access := NewGroupAccess(levels, groups, groups)
	gw.SetAccessLevels(access)
	gw.SetGroupAccess(access)
}

// leexiUsersServer serves body on /admin/users, or HTTP 500 when body is empty.
func leexiUsersServer(t *testing.T, body string) string {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if body == "" {
			http.Error(w, "boom", http.StatusInternalServerError)
			return
		}
		fmt.Fprint(w, body)
	}))
	t.Cleanup(srv.Close)
	return srv.URL
}

const leexiUsersBody = `{"users":[
	{"uuid":"` + uuidBoss1 + `","email":"Boss1@example.com"},
	{"uuid":"` + uuidBoss2 + `","email":"boss2@example.com"},
	{"uuid":"` + uuidAdmin + `","email":"admin@example.com"},
	{"uuid":"` + uuidOther + `","email":"creator@example.com"},
	{"uuid":"","email":"blank@example.com"},
	{"uuid":"not-a-uuid","email":"broken@example.com"}
]}`

func TestLeexiProtectedHeaders(t *testing.T) {
	users := leexiadmin.NewClient(leexiUsersServer(t, leexiUsersBody), "tok")
	bosses := func() *fakeGroups { return bossGroups("boss1@example.com", "boss2@example.com") }
	with := func(edit func(*fakeGroups)) *fakeGroups {
		g := bosses()
		edit(g)
		return g
	}
	// CEO boss1 (also a User), Admin admin, User creator. boss2 is in no group.
	org := func() *fakeGroups {
		return &fakeGroups{
			rows: []db.ServerGroupLevel{
				groupLevel("g-ceo", 1, db.AccessLevelAll),
				groupLevel("g-admin", 2, db.AccessLevelAll),
				groupLevel("g-user", 3, db.AccessLevelSelf),
			},
			groups: []accountdir.Group{
				{ID: "g-ceo", Members: []string{"boss1@example.com"}},
				{ID: "g-admin", Members: []string{"admin@example.com"}},
				{ID: "g-user", Members: []string{"creator@example.com", "boss1@example.com"}},
			},
		}
	}
	ceoAndAdmin := uuidBoss1 + "," + uuidAdmin
	everyRanked := ceoAndAdmin + "," + uuidOther
	both := uuidBoss1 + "," + uuidBoss2
	dbDown := errors.New("db down")
	otherFilter := &scopetoken.LeexiFilterContext{Mode: "users", AllowedUserUUIDs: []string{uuidOther}}

	tests := []struct {
		name    string
		groups  *fakeGroups // nil = not wired
		leexi   *leexiadmin.Client
		email   string // end user
		creator string // token or client creator
		level   string // individual level row of email, "" = no row
		grant   bool   // server authorization for everybody
		filter  *scopetoken.LeexiFilterContext

		allowed, protected, requester, reqEmail string // "" = header absent
	}{
		{name: "lookup not wired", leexi: users, email: "admin@example.com", level: db.AccessLevelAll},
		{name: "no group order", groups: with(func(g *fakeGroups) { g.rows, g.dirErr = nil, errors.New("never read") }), leexi: users, email: "admin@example.com", level: db.AccessLevelSelf, allowed: uuidAdmin},
		{name: "CEO, also a User, sees every call", groups: org(), leexi: users, email: "Boss1@example.com"},
		{name: "Admin does not see the calls of a CEO", groups: org(), leexi: users, email: "admin@example.com", protected: uuidBoss1, requester: uuidAdmin, reqEmail: "admin@example.com"},
		{name: "User sees their own calls", groups: org(), leexi: users, email: "creator@example.com", allowed: uuidOther, protected: ceoAndAdmin, requester: uuidOther, reqEmail: "creator@example.com"},
		{name: "User with a grant still sees their own calls", groups: org(), leexi: users, email: "creator@example.com", grant: true, allowed: uuidOther, protected: ceoAndAdmin, requester: uuidOther, reqEmail: "creator@example.com"},
		{name: "User with individual level all", groups: org(), leexi: users, email: "creator@example.com", level: db.AccessLevelAll, protected: ceoAndAdmin, requester: uuidOther, reqEmail: "creator@example.com"},
		{name: "no group with a grant", groups: org(), leexi: users, email: "boss2@example.com", grant: true, protected: everyRanked, requester: uuidBoss2, reqEmail: "boss2@example.com"},
		{name: "no group with a Leexi account", groups: org(), leexi: users, email: "boss2@example.com", allowed: uuidBoss2, protected: everyRanked, requester: uuidBoss2, reqEmail: "boss2@example.com"},
		{name: "token created by an Admin", groups: org(), leexi: users, creator: "admin@example.com", protected: uuidBoss1, requester: uuidAdmin, reqEmail: "admin@example.com"},
		{name: "token created by a User", groups: org(), leexi: users, creator: "creator@example.com", protected: ceoAndAdmin, requester: uuidOther, reqEmail: "creator@example.com"},
		{name: "configured group is gone", groups: with(func(g *fakeGroups) { g.groups = nil }), leexi: users, email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "invalid row in the order", groups: with(func(g *fakeGroups) { g.rows[0].Rank = 0 }), leexi: users, email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "directory error without an individual level", groups: with(func(g *fakeGroups) { g.dirErr = dbDown }), leexi: users, email: "admin@example.com", grant: true, allowed: leexiDenySentinel},

		{name: "requester in group", groups: bosses(), leexi: users, email: "Boss1@Example.com", level: db.AccessLevelAll},
		{name: "requester in group keeps the F2 level", groups: bosses(), leexi: users, email: "boss2@example.com", level: db.AccessLevelSelf, allowed: uuidBoss2},

		{name: "level all", groups: bosses(), leexi: users, email: "Admin@example.com", level: db.AccessLevelAll, protected: both, requester: uuidAdmin, reqEmail: "admin@example.com"},
		{name: "level self", groups: bosses(), leexi: users, email: "admin@example.com", level: db.AccessLevelSelf, allowed: uuidAdmin, protected: both, requester: uuidAdmin, reqEmail: "admin@example.com"},
		{name: "requester without Leexi user", groups: bosses(), leexi: users, email: "nobody@example.com", level: db.AccessLevelAll, protected: both, reqEmail: "nobody@example.com"},
		{name: "requester with malformed uuid", groups: bosses(), leexi: users, email: "broken@example.com", level: db.AccessLevelAll, protected: both, reqEmail: "broken@example.com"},
		// Since F3 TODO 10 F2 denies these emails first (allowed = sentinel); the
		// protection headers stay as a second layer.
		{name: "look-alike email is not a member", groups: bosses(), leexi: users, email: "bóss1@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel, protected: both},
		// strings.ToLower turns U+0130 into a plain "i".
		{name: "email that lower-cases to a member is not a member", groups: with(func(g *fakeGroups) { g.groups[0].Members = []string{"admin@example.com"} }), leexi: users, email: "adm\u0130n@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel, protected: uuidAdmin},
		{name: "email that lower-cases to a Leexi user is not that user", groups: bosses(), leexi: users, email: "adm\u0130n@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel, protected: both},

		{name: "token with filter none uses the creator", groups: bosses(), leexi: users, creator: "creator@example.com", protected: both, requester: uuidOther, reqEmail: "creator@example.com"},
		{name: "token with a filter keeps it", groups: bosses(), leexi: users, creator: "admin@example.com", filter: otherFilter, allowed: uuidOther, protected: both, requester: uuidAdmin, reqEmail: "admin@example.com"},
		{name: "token created by a member", groups: bosses(), leexi: users, creator: "boss1@example.com"},
		{name: "end user wins over a creator in the group", groups: bosses(), leexi: users, email: "admin@example.com", creator: "boss1@example.com", level: db.AccessLevelAll, protected: both, requester: uuidAdmin, reqEmail: "admin@example.com"},

		{name: "member without Leexi user is skipped", groups: with(func(g *fakeGroups) {
			g.groups[0].Members = []string{"boss1@example.com", "typo@example.com", "blank@example.com"}
		}), leexi: users, email: "admin@example.com", level: db.AccessLevelAll, protected: uuidBoss1, requester: uuidAdmin, reqEmail: "admin@example.com"},
		{name: "no member resolves", groups: with(func(g *fakeGroups) { g.groups[0].Members = []string{"typo@example.com"} }), leexi: users, email: "admin@example.com", level: db.AccessLevelSelf, allowed: uuidAdmin},

		{name: "order lookup error", groups: with(func(g *fakeGroups) { g.rowsErr = dbDown }), leexi: users, email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "directory error replaces the F2 value", groups: with(func(g *fakeGroups) { g.dirErr = dbDown }), leexi: users, email: "admin@example.com", level: db.AccessLevelSelf, allowed: leexiDenySentinel},
		{name: "directory error replaces the token filter", groups: with(func(g *fakeGroups) { g.dirErr = dbDown }), leexi: users, creator: "admin@example.com", filter: otherFilter, allowed: leexiDenySentinel},
		{name: "Leexi user list fails", groups: bosses(), leexi: leexiadmin.NewClient(leexiUsersServer(t, ""), "tok"), email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "Leexi user list is empty", groups: bosses(), leexi: leexiadmin.NewClient(leexiUsersServer(t, `{"users":null}`), "tok"), email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "Leexi client nil", groups: bosses(), email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "Leexi client disabled", groups: bosses(), leexi: leexiadmin.NewClient("", ""), creator: "admin@example.com", allowed: leexiDenySentinel},
		{name: "member with malformed uuid", groups: with(func(g *fakeGroups) { g.groups[0].Members = []string{"boss1@example.com", "broken@example.com"} }), leexi: users, email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "no requester email", groups: bosses(), leexi: users, allowed: leexiDenySentinel},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			gw := New("test", "0", NewRegistry())
			gw.SetLeexiAdmin(tc.leexi)
			levels := &fakeAccessLevels{rows: map[string]string{}}
			if tc.level != "" {
				levels.rows[protectedServerID+"|"+tc.email] = tc.level
			}
			if tc.groups == nil {
				gw.SetAccessLevels(levels)
			} else {
				wireGroups(gw, levels, tc.groups)
			}
			if tc.grant {
				gw.SetServerAuthorizer(anyGrant{})
			}

			ctx := context.Background()
			if tc.email != "" {
				ctx = ctxWithEmail(tc.email)
			}
			if tc.creator != "" {
				ctx = context.WithValue(ctx, scopetoken.CreatorEmailContextKey, tc.creator)
			}
			if tc.filter != nil {
				ctx = context.WithValue(ctx, scopetoken.LeexiFilterContextKey, tc.filter)
			}

			got := NewScopedGateway(gw, nil, nil, nil).requestHeadersFor(ctx, &BackendServer{ID: protectedServerID, ToolPrefix: leexiToolPrefix})
			for header, want := range map[string]string{
				LeexiAllowedParticipantsHeader:   tc.allowed,
				LeexiProtectedParticipantsHeader: tc.protected,
				LeexiRequesterUUIDHeader:         tc.requester,
				LeexiRequesterEmailHeader:        tc.reqEmail,
			} {
				if v, present := got[header]; v != want || present != (want != "") {
					t.Errorf("%s = %q (present=%t), want %q", header, v, present, want)
				}
			}
		})
	}
}

// A static auth header of the backend row must not fake the protection values
// nor, whatever its case, survive next to the deny sentinel: BackendClient
// canonicalises names, so two spellings would overwrite each other at random.
func TestLeexiProtectedHeaders_StaticHeaders(t *testing.T) {
	backend := &BackendServer{ID: protectedServerID, ToolPrefix: leexiToolPrefix, AuthHeaders: map[string]string{
		"X-Static-Auth":                  "secret",
		"x-leexi-requester-uuid":         uuidBoss1,
		"x-leexi-requester-email":        "boss1@example.com",
		"x-leexi-protected-participants": uuidOther,
		"x-leexi-allowed-participants":   uuidBoss1,
	}}
	groups := bossGroups("boss1@example.com")
	gw := New("test", "0", NewRegistry())
	gw.SetLeexiAdmin(leexiadmin.NewClient(leexiUsersServer(t, leexiUsersBody), "tok"))
	wireGroups(gw, &fakeAccessLevels{rows: map[string]string{protectedServerID + "|nobody@example.com": db.AccessLevelAll}}, groups)

	leexiHeaders := func() map[string]string {
		got := map[string]string{}
		headers := NewScopedGateway(gw, nil, nil, nil).requestHeadersFor(ctxWithEmail("nobody@example.com"), backend)
		for k, v := range headers {
			if strings.HasPrefix(strings.ToLower(k), "x-leexi-") {
				got[k] = v
			}
		}
		if headers["X-Static-Auth"] != "secret" {
			t.Errorf("static auth header lost: %v", headers)
		}
		return got
	}

	got := leexiHeaders()
	if got[LeexiProtectedParticipantsHeader] != uuidBoss1 || got[LeexiRequesterEmailHeader] != "nobody@example.com" || len(got) != 3 {
		t.Errorf("protected request: got %v, want only the computed list, the requester email and the static F2 header", got)
	}
	groups.rowsErr = errors.New("db down")
	if got := leexiHeaders(); len(got) != 1 || got[LeexiAllowedParticipantsHeader] != leexiDenySentinel {
		t.Errorf("denied request: got %v, want only the deny sentinel", got)
	}
}

// X-Leexi-* headers sent by the MCP client never reach the Leexi backend, on
// any MCP route.
func TestLeexiProtectedHeaders_ClientHeadersNotForwarded(t *testing.T) {
	seen := make(chan http.Header, 1)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/admin/users" {
			fmt.Fprint(w, leexiUsersBody)
			return
		}
		seen <- r.Header.Clone()
		fmt.Fprint(w, `{"jsonrpc":"2.0","id":1,"result":{"content":[]}}`)
	}))
	defer upstream.Close()

	groups := bossGroups("boss1@example.com")
	reg := NewRegistry()
	reg.Register(&BackendServer{
		ID: protectedServerID, ToolPrefix: leexiToolPrefix, MessageURL: upstream.URL + "/mcp",
		Tools: []mcp.Tool{{Name: "search_calls", IsActive: true}},
	})
	gw := New("test", "0", reg)
	gw.SetLeexiAdmin(leexiadmin.NewClient(upstream.URL, "tok"))
	wireGroups(gw, &fakeAccessLevels{rows: map[string]string{protectedServerID + "|nobody@example.com": db.AccessLevelAll}}, groups)

	// Same handlers and scope factory as app.mountMCPTransports.
	factory := func(ctx context.Context) transport.Handler {
		return NewScopedGateway(gw, map[string]bool{protectedServerID: true}, nil, nil)
	}
	mux := http.NewServeMux()
	sse := transport.NewSSEServer(gw)
	sse.SetScopeFactory(factory)
	sse.Register(mux)
	streamable := transport.NewStreamableHTTPServer(gw)
	streamable.SetScopeFactory(factory)
	streamable.Register(mux)
	front := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mux.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), scopetoken.EndUserEmailContextKey, "nobody@example.com")))
	}))
	defer front.Close()

	call := func(url string) http.Header {
		t.Helper()
		body := `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"leexi_search_calls","arguments":{}}}`
		req, _ := http.NewRequest(http.MethodPost, url, strings.NewReader(body))
		req.Header.Set(LeexiAllowedParticipantsHeader, uuidBoss1)
		req.Header.Set(LeexiProtectedParticipantsHeader, uuidOther)
		req.Header.Set(LeexiRequesterUUIDHeader, uuidBoss1)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		select {
		case h := <-seen:
			return h
		case <-time.After(5 * time.Second):
			t.Fatal("the call never reached the backend")
			return nil
		}
	}

	stream, err := http.Get(front.URL + "/sse")
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Body.Close()
	lines := bufio.NewScanner(stream.Body)
	lines.Scan() // event: endpoint
	lines.Scan()
	messageURL := strings.TrimPrefix(lines.Text(), "data: ")

	order := groups.rows
	for route, url := range map[string]string{"/mcp": front.URL + "/mcp", "/message": messageURL} {
		t.Run(route, func(t *testing.T) {
			groups.rows = order
			h := call(url)
			if got := h.Get(LeexiProtectedParticipantsHeader); got != uuidBoss1 {
				t.Errorf("protected = %q, want the gateway's list", got)
			}
			if h.Get(LeexiAllowedParticipantsHeader) != "" || h.Get(LeexiRequesterUUIDHeader) != "" {
				t.Errorf("client headers forwarded: %v", h)
			}

			groups.rows = nil
			h = call(url)
			for _, name := range []string{LeexiAllowedParticipantsHeader, LeexiProtectedParticipantsHeader, LeexiRequesterUUIDHeader} {
				if h.Get(name) != "" {
					t.Errorf("no group: client %s forwarded", name)
				}
			}
		})
	}
}

// The log names how many members have no Leexi user, never who.
func TestLeexiProtectedHeaders_LogsCountOnly(t *testing.T) {
	var buf bytes.Buffer
	defer log.SetOutput(log.Writer())
	log.SetOutput(&buf)

	gw := New("test", "0", NewRegistry())
	gw.SetLeexiAdmin(leexiadmin.NewClient(leexiUsersServer(t, leexiUsersBody), "tok"))
	wireGroups(gw, &fakeAccessLevels{}, bossGroups("boss1@example.com", "typo@example.com", "blank@example.com"))
	headers := map[string]string{}
	NewScopedGateway(gw, nil, nil, nil).injectLeexiProtection(ctxWithEmail("admin@example.com"), headers, protectedServerID)

	if got := buf.String(); !strings.Contains(got, "2 protected-group member(s) without a Leexi user") {
		t.Errorf("log = %q, want the count of unresolved members", got)
	}
	if got := buf.String(); strings.Contains(got, "@") || strings.Contains(got, uuidBoss1) {
		t.Errorf("log leaks an email or a UUID: %q", got)
	}
}
