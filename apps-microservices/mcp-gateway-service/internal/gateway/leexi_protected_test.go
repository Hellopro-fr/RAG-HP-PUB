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

// fakeUserGroups implements ProtectedGroupLookup for one group "g-boss" set on
// protectedServerID.
type fakeUserGroups struct {
	members             []string
	noGroup             bool
	groupErr, listError error
}

func (f *fakeUserGroups) ProtectedGroup(serverID string) (string, bool, error) {
	if f.groupErr != nil || f.noGroup || serverID != protectedServerID {
		return "", false, f.groupErr
	}
	return "g-boss", true, nil
}

func (f *fakeUserGroups) Members(string) ([]string, error) { return f.members, f.listError }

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
	bosses := func() *fakeUserGroups {
		return &fakeUserGroups{members: []string{"boss1@example.com", "boss2@example.com"}}
	}
	with := func(edit func(*fakeUserGroups)) *fakeUserGroups {
		g := bosses()
		edit(g)
		return g
	}
	both := uuidBoss1 + "," + uuidBoss2
	dbDown := errors.New("db down")
	otherFilter := &scopetoken.LeexiFilterContext{Mode: "users", AllowedUserUUIDs: []string{uuidOther}}

	tests := []struct {
		name    string
		groups  ProtectedGroupLookup
		leexi   *leexiadmin.Client
		email   string // end user
		creator string // token or client creator
		level   string // F2 level row of email
		filter  *scopetoken.LeexiFilterContext

		allowed, protected, requester string // "" = header absent
	}{
		{name: "lookup not wired", leexi: users, email: "admin@example.com", level: db.AccessLevelAll},
		{name: "no protected group", groups: with(func(g *fakeUserGroups) { g.noGroup = true }), leexi: users, email: "admin@example.com", level: db.AccessLevelSelf, allowed: uuidAdmin},
		{name: "requester in group", groups: bosses(), leexi: users, email: "Boss1@Example.com", level: db.AccessLevelAll},
		{name: "requester in group keeps the F2 level", groups: bosses(), leexi: users, email: "boss2@example.com", level: db.AccessLevelSelf, allowed: uuidBoss2},

		{name: "level all", groups: bosses(), leexi: users, email: "Admin@example.com", level: db.AccessLevelAll, protected: both, requester: uuidAdmin},
		{name: "level self", groups: bosses(), leexi: users, email: "admin@example.com", level: db.AccessLevelSelf, allowed: uuidAdmin, protected: both, requester: uuidAdmin},
		{name: "requester without Leexi user", groups: bosses(), leexi: users, email: "nobody@example.com", level: db.AccessLevelAll, protected: both},
		{name: "requester with malformed uuid", groups: bosses(), leexi: users, email: "broken@example.com", level: db.AccessLevelAll, protected: both},
		// Since F3 TODO 10 F2 denies these emails first (allowed = sentinel); the
		// protection headers stay as a second layer.
		{name: "look-alike email is not a member", groups: bosses(), leexi: users, email: "bóss1@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel, protected: both},
		// strings.ToLower turns U+0130 into a plain "i".
		{name: "email that lower-cases to a member is not a member", groups: with(func(g *fakeUserGroups) { g.members = []string{"admin@example.com"} }), leexi: users, email: "adm\u0130n@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel, protected: uuidAdmin},
		{name: "email that lower-cases to a Leexi user is not that user", groups: bosses(), leexi: users, email: "adm\u0130n@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel, protected: both},

		{name: "token with filter none uses the creator", groups: bosses(), leexi: users, creator: "creator@example.com", protected: both, requester: uuidOther},
		{name: "token with a filter keeps it", groups: bosses(), leexi: users, creator: "admin@example.com", filter: otherFilter, allowed: uuidOther, protected: both, requester: uuidAdmin},
		{name: "token created by a member", groups: bosses(), leexi: users, creator: "boss1@example.com"},
		{name: "end user wins over a creator in the group", groups: bosses(), leexi: users, email: "admin@example.com", creator: "boss1@example.com", level: db.AccessLevelAll, protected: both, requester: uuidAdmin},

		{name: "member without Leexi user is skipped", groups: with(func(g *fakeUserGroups) {
			g.members = []string{"boss1@example.com", "typo@example.com", "blank@example.com"}
		}), leexi: users, email: "admin@example.com", level: db.AccessLevelAll, protected: uuidBoss1, requester: uuidAdmin},
		{name: "no member resolves", groups: with(func(g *fakeUserGroups) { g.members = []string{"typo@example.com"} }), leexi: users, email: "admin@example.com", level: db.AccessLevelSelf, allowed: uuidAdmin},

		{name: "group lookup error", groups: with(func(g *fakeUserGroups) { g.groupErr = dbDown }), leexi: users, email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "members error replaces the F2 value", groups: with(func(g *fakeUserGroups) { g.listError = dbDown }), leexi: users, email: "admin@example.com", level: db.AccessLevelSelf, allowed: leexiDenySentinel},
		{name: "members error replaces the token filter", groups: with(func(g *fakeUserGroups) { g.listError = dbDown }), leexi: users, creator: "admin@example.com", filter: otherFilter, allowed: leexiDenySentinel},
		{name: "Leexi user list fails", groups: bosses(), leexi: leexiadmin.NewClient(leexiUsersServer(t, ""), "tok"), email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "Leexi user list is empty", groups: bosses(), leexi: leexiadmin.NewClient(leexiUsersServer(t, `{"users":null}`), "tok"), email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "Leexi client nil", groups: bosses(), email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "Leexi client disabled", groups: bosses(), leexi: leexiadmin.NewClient("", ""), creator: "admin@example.com", allowed: leexiDenySentinel},
		{name: "member with malformed uuid", groups: with(func(g *fakeUserGroups) { g.members = []string{"boss1@example.com", "broken@example.com"} }), leexi: users, email: "admin@example.com", level: db.AccessLevelAll, allowed: leexiDenySentinel},
		{name: "no requester email", groups: bosses(), leexi: users, allowed: leexiDenySentinel},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			gw := New("test", "0", NewRegistry())
			gw.SetLeexiAdmin(tc.leexi)
			gw.SetAccessLevels(&fakeAccessLevels{rows: map[string]string{protectedServerID + "|" + tc.email: tc.level}})
			gw.SetUserGroups(tc.groups)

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
		"x-leexi-protected-participants": uuidOther,
		"x-leexi-allowed-participants":   uuidBoss1,
	}}
	groups := &fakeUserGroups{members: []string{"boss1@example.com"}}
	gw := New("test", "0", NewRegistry())
	gw.SetLeexiAdmin(leexiadmin.NewClient(leexiUsersServer(t, leexiUsersBody), "tok"))
	gw.SetAccessLevels(&fakeAccessLevels{rows: map[string]string{protectedServerID + "|nobody@example.com": db.AccessLevelAll}})
	gw.SetUserGroups(groups)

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
	if got[LeexiProtectedParticipantsHeader] != uuidBoss1 || len(got) != 2 {
		t.Errorf("protected request: got %v, want only the computed list and the static F2 header", got)
	}
	groups.groupErr = errors.New("db down")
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

	groups := &fakeUserGroups{members: []string{"boss1@example.com"}}
	reg := NewRegistry()
	reg.Register(&BackendServer{
		ID: protectedServerID, ToolPrefix: leexiToolPrefix, MessageURL: upstream.URL + "/mcp",
		Tools: []mcp.Tool{{Name: "search_calls", IsActive: true}},
	})
	gw := New("test", "0", reg)
	gw.SetLeexiAdmin(leexiadmin.NewClient(upstream.URL, "tok"))
	gw.SetAccessLevels(&fakeAccessLevels{rows: map[string]string{protectedServerID + "|nobody@example.com": db.AccessLevelAll}})
	gw.SetUserGroups(groups)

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

	for route, url := range map[string]string{"/mcp": front.URL + "/mcp", "/message": messageURL} {
		t.Run(route, func(t *testing.T) {
			groups.noGroup = false
			h := call(url)
			if got := h.Get(LeexiProtectedParticipantsHeader); got != uuidBoss1 {
				t.Errorf("protected = %q, want the gateway's list", got)
			}
			if h.Get(LeexiAllowedParticipantsHeader) != "" || h.Get(LeexiRequesterUUIDHeader) != "" {
				t.Errorf("client headers forwarded: %v", h)
			}

			groups.noGroup = true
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
	gw.SetUserGroups(&fakeUserGroups{members: []string{"boss1@example.com", "typo@example.com", "blank@example.com"}})
	headers := map[string]string{}
	NewScopedGateway(gw, nil, nil, nil).injectLeexiProtection(ctxWithEmail("admin@example.com"), headers, protectedServerID)

	if got := buf.String(); !strings.Contains(got, "2 protected-group member(s) without a Leexi user") {
		t.Errorf("log = %q, want the count of unresolved members", got)
	}
	if got := buf.String(); strings.Contains(got, "@") || strings.Contains(got, uuidBoss1) {
		t.Errorf("log leaks an email or a UUID: %q", got)
	}
}
