package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/mcp"
	"mcp-gateway/internal/scopetoken"
)

// endUserEmailContextKeyWritePattern matches a context.WithValue(...) call
// whose second argument is EndUserEmailContextKey, regardless of what the
// first argument (the parent context) is named or shaped — ctx, parent,
// reqCtx, c, r.Context(), req.Context(), etc. A plain substring match on
// "context.WithValue(ctx, EndUserEmailContextKey" would miss every one of
// those spellings.
//
// Known gap: the first-argument class is [^,]+, which stops at the first
// top-level comma. That's fine for r.Context()/req.Context() (no comma
// inside), but a first argument that itself contains a comma — e.g.
// context.WithValue(foo(a, b), EndUserEmailContextKey, e) — is NOT matched.
// No call site in this codebase does that today; if one ever does, this
// pattern silently misses it, so treat this comment as the limit of what
// TestScopeTokenPathLeavesEndUserEmailUnset actually proves, not a general
// "handles any expression" guarantee.
var endUserEmailContextKeyWritePattern = regexp.MustCompile(`context\.WithValue\(\s*[^,]+\s*,\s*EndUserEmailContextKey\b`)

// fakeUsers is an in-memory gatewayUserFinder: email -> role.
type fakeUsers map[string]string

func (f fakeUsers) GetByEmail(email string) (*db.GatewayUser, error) {
	role, ok := f[email]
	if !ok {
		return nil, nil
	}
	return &db.GatewayUser{Email: email, Role: role}, nil
}

// errUsers always fails, standing in for a DB outage.
type errUsers struct{}

func (errUsers) GetByEmail(string) (*db.GatewayUser, error) {
	return nil, errors.New("db down")
}

func TestGateAllowsEmail(t *testing.T) {
	users := fakeUsers{
		"admin@hellopro.fr": auth.RoleAdmin,
		"ro@hellopro.fr":    auth.RoleReadOnly,
		"cfg@hellopro.fr":   auth.RoleConfigOnly,
	}

	cases := []struct {
		name    string
		minRole string
		email   string
		users   gatewayUserFinder
		want    bool
	}{
		{"public server, no email at all", "", "", users, true},
		{"public server, unknown email", "", "ghost@hellopro.fr", users, true},
		{"public server, nil repo", "", "", nil, true},
		{"gated admin, admin user", auth.RoleAdmin, "admin@hellopro.fr", users, true},
		{"gated admin, read-only user", auth.RoleAdmin, "ro@hellopro.fr", users, false},
		{"gated admin, config-only user", auth.RoleAdmin, "cfg@hellopro.fr", users, false},
		{"gated admin, unknown email", auth.RoleAdmin, "ghost@hellopro.fr", users, false},
		{"gated admin, empty email", auth.RoleAdmin, "", users, false},
		{"gated admin, nil repo", auth.RoleAdmin, "admin@hellopro.fr", nil, false},
		{"gated admin, repo error", auth.RoleAdmin, "admin@hellopro.fr", errUsers{}, false},
		{"gated read-only, admin user passes ladder", auth.RoleReadOnly, "admin@hellopro.fr", users, true},
		{"gated read-only, read-only user", auth.RoleReadOnly, "ro@hellopro.fr", users, true},
		{"gated read-only, config-only user", auth.RoleReadOnly, "cfg@hellopro.fr", users, false},
		{"gated config-only, config-only user", auth.RoleConfigOnly, "cfg@hellopro.fr", users, true},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := GateAllowsEmail(tc.minRole, tc.email, tc.users); got != tc.want {
				t.Fatalf("GateAllowsEmail(%q, %q) = %v, want %v", tc.minRole, tc.email, got, tc.want)
			}
		})
	}
}

// TestGateAllowsEmail_UnrecognisedMinRoleDenies guards Finding 3: before the
// fix, GateAllowsEmail's final comparison was
// `auth.RoleLevelFor(role) >= auth.RoleLevelFor(minRole)`, and RoleLevelFor
// returns 0 for any unrecognised string. So an unrecognised min_role (e.g.
// from a direct SQL edit, a backup restore, or a future import path) resolved
// to a required level of 0, which EVERY user with a gateway_users row
// satisfies — including one whose own role is also unrecognised (0 >= 0).
// A genuine admin must still be denied: an unrecognised gate value must fail
// closed, not silently disable the gate.
func TestGateAllowsEmail_UnrecognisedMinRoleDenies(t *testing.T) {
	users := fakeUsers{
		"admin@hellopro.fr": auth.RoleAdmin,
		"weird@hellopro.fr": "Admin", // unrecognised role too — must not make 0 >= 0 pass
	}

	unrecognisedRoles := []string{"Admin", "wizard", "ADMIN"}
	for _, minRole := range unrecognisedRoles {
		t.Run("genuine admin, min_role="+minRole, func(t *testing.T) {
			if GateAllowsEmail(minRole, "admin@hellopro.fr", users) {
				t.Fatalf("GateAllowsEmail(%q, admin@hellopro.fr) = true, want false — unrecognised min_role must fail closed", minRole)
			}
		})
		t.Run("user with unrecognised role, min_role="+minRole, func(t *testing.T) {
			if GateAllowsEmail(minRole, "weird@hellopro.fr", users) {
				t.Fatalf("GateAllowsEmail(%q, weird@hellopro.fr) = true, want false — 0 >= 0 must not pass", minRole)
			}
		})
	}
}

func TestGateAllows_ContextForm(t *testing.T) {
	users := fakeUsers{"admin@hellopro.fr": auth.RoleAdmin}

	// No email on the context — this is what a scope token and a
	// client_credentials grant both look like. Gated servers must deny.
	bare := context.Background()
	if GateAllows(auth.RoleAdmin, bare, users) {
		t.Fatal("gated server allowed with no end-user email on context")
	}
	if !GateAllows("", bare, users) {
		t.Fatal("public server denied with no end-user email on context")
	}

	withAdmin := context.WithValue(bare, scopetoken.EndUserEmailContextKey, "admin@hellopro.fr")
	if !GateAllows(auth.RoleAdmin, withAdmin, users) {
		t.Fatal("gated server denied for an admin end user")
	}

	// An empty-string email on the context must not pass as an identity.
	withEmpty := context.WithValue(bare, scopetoken.EndUserEmailContextKey, "")
	if GateAllows(auth.RoleAdmin, withEmpty, users) {
		t.Fatal("gated server allowed with an empty email on context")
	}
}

func TestFilterServersByGate(t *testing.T) {
	users := fakeUsers{
		"admin@hellopro.fr": auth.RoleAdmin,
		"ro@hellopro.fr":    auth.RoleReadOnly,
	}
	servers := []db.MCPServer{
		{ID: "pub-1", MinRole: ""},
		{ID: "gated-1", MinRole: auth.RoleAdmin},
		{ID: "pub-2", MinRole: ""},
	}

	ids := func(in []db.MCPServer) []string {
		out := make([]string, 0, len(in))
		for _, s := range in {
			out = append(out, s.ID)
		}
		return out
	}

	got := ids(FilterServersByGate(servers, "admin@hellopro.fr", users, nil, nil))
	if len(got) != 3 {
		t.Fatalf("admin sees %v, want all three", got)
	}

	got = ids(FilterServersByGate(servers, "ro@hellopro.fr", users, nil, nil))
	if len(got) != 2 || got[0] != "pub-1" || got[1] != "pub-2" {
		t.Fatalf("read-only sees %v, want [pub-1 pub-2]", got)
	}

	got = ids(FilterServersByGate(servers, "", users, nil, nil))
	if len(got) != 2 {
		t.Fatalf("anonymous sees %v, want the two public servers", got)
	}

	if out := FilterServersByGate(nil, "admin@hellopro.fr", users, nil, nil); len(out) != 0 {
		t.Fatalf("nil input produced %v", out)
	}

	allGated := []db.MCPServer{{ID: "g1", MinRole: auth.RoleAdmin}}
	if out := FilterServersByGate(allGated, "ro@hellopro.fr", users, nil, nil); len(out) != 0 {
		t.Fatalf("all-gated input produced %v for a read-only viewer", out)
	}
}

// TestEndUserEmailContextKeyPattern proves endUserEmailContextKeyWritePattern
// can actually fail: each case here encodes a spelling that previously
// slipped through an earlier, weaker version of this check. Without this
// control, TestScopeTokenPathLeavesEndUserEmailUnset would be re-shipping
// the same unfalsifiable guarantee in fancier form.
//
// History: round 1 hardcoded the substring "context.WithValue(ctx,
// EndUserEmailContextKey", missing any other parent-context name. Round 2's
// replacement, `[^,)]+`, still excluded ')' from the first argument, so it
// missed the r.Context() / req.Context() idiom — arguably the MORE common
// spelling in HTTP-handler code, and the exact kind of code this test exists
// to police. The current pattern uses `[^,]+` instead, which tolerates the
// closing paren of a no-arg method call.
func TestEndUserEmailContextKeyPattern(t *testing.T) {
	positives := []string{
		`return context.WithValue(ctx, EndUserEmailContextKey, email)`,
		`return context.WithValue(parent, EndUserEmailContextKey, email)`,
		`return context.WithValue(r.Context(), EndUserEmailContextKey, e)`,
		`return context.WithValue(req.Context(), EndUserEmailContextKey, e)`,
	}
	for _, src := range positives {
		if !endUserEmailContextKeyWritePattern.MatchString(src) {
			t.Fatalf("pattern did not match known-positive write: %s", src)
		}
	}

	negative := `return context.WithValue(ctx, ScopeNameContextKey, name)`
	if endUserEmailContextKeyWritePattern.MatchString(negative) {
		t.Fatal("pattern matched an unrelated context.WithValue call")
	}

	// Known, documented gap (see the pattern's doc comment): a first
	// argument containing a top-level comma is not matched. Pinned here so
	// a future tightening of the pattern is a deliberate choice, not an
	// unnoticed behavior change.
	knownGap := `return context.WithValue(foo(a, b), EndUserEmailContextKey, e)`
	if endUserEmailContextKeyWritePattern.MatchString(knownGap) {
		t.Fatal("pattern unexpectedly matched a first argument with a top-level comma — update the doc comment, this is no longer a known gap")
	}
}

// TestScopeTokenPathLeavesEndUserEmailUnset pins the invariant GateAllows
// depends on: no file in package scopetoken (other than its own tests) writes
// EndUserEmailContextKey via context.WithValue, under any parent-context
// variable name.
//
// Scope: this only guards package scopetoken against growing such a write.
// It does NOT and cannot observe the one legitimate write, in
// internal/oauth2/middleware.go:245 — that file is outside this package by
// design, since only the OAuth2 bearer path is supposed to carry an end-user
// identity. If a future feature starts attaching an owner email to
// scope-token requests from inside package scopetoken, this test fails, and
// it must: gateway.GateAllows would otherwise silently stop excluding
// scope tokens and client_credentials grants from gated servers.
func TestScopeTokenPathLeavesEndUserEmailUnset(t *testing.T) {
	root := "../../internal/scopetoken"
	entries, err := os.ReadDir(root)
	if err != nil {
		t.Fatalf("read %s: %v", root, err)
	}
	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(e.Name(), ".go") || strings.HasSuffix(e.Name(), "_test.go") {
			continue
		}
		src, err := os.ReadFile(filepath.Join(root, e.Name()))
		if err != nil {
			t.Fatalf("read %s: %v", e.Name(), err)
		}
		if endUserEmailContextKeyWritePattern.Match(src) {
			t.Fatalf("%s writes EndUserEmailContextKey: the scope-token path must never carry an end-user identity, or gateway.GateAllows silently stops excluding scope tokens", e.Name())
		}
	}
}

// TestGateLevelRow pins spec 4.3: a server_access_levels row wins over role,
// grant and min_role, on the consent screens (GateOrGrantAllowsEmail,
// FilterServersByGate) and on the MCP runtime (tools/list, tools/call).
func TestGateLevelRow(t *testing.T) {
	users := fakeUsers{"admin@hellopro.fr": auth.RoleAdmin, "ro@hellopro.fr": auth.RoleReadOnly}
	grants := &fakeServerAuth{grants: map[string]map[string]bool{"gated-1": {"admin@hellopro.fr": true}}}
	levels := &fakeAccessLevels{rows: map[string]string{
		"gated-1|admin@hellopro.fr": db.AccessLevelDeny,
		"pub-1|admin@hellopro.fr":   db.AccessLevelDeny,
		"gated-1|ro@hellopro.fr":    db.AccessLevelSelf,
		"gated-2|ro@hellopro.fr":    db.AccessLevelTeam,
		"gated-3|ro@hellopro.fr":    db.AccessLevelAll,
		"gated-4|ro@hellopro.fr":    "bogus",
	}}
	failing := &fakeAccessLevels{err: errors.New("db down")}

	cases := []struct {
		name, minRole, server, email string
		levels                       AccessLevelLookup
		want                         bool
	}{
		{"deny beats admin role and grant", auth.RoleAdmin, "gated-1", "admin@hellopro.fr", levels, false},
		{"deny beats empty min_role", "", "pub-1", "admin@hellopro.fr", levels, false},
		{"self opens a server below min_role", auth.RoleAdmin, "gated-1", "ro@hellopro.fr", levels, true},
		{"team opens a server below min_role", auth.RoleAdmin, "gated-2", "ro@hellopro.fr", levels, true},
		{"all opens a server below min_role", auth.RoleAdmin, "gated-3", "ro@hellopro.fr", levels, true},
		{"unknown level denies", "", "gated-4", "ro@hellopro.fr", levels, false},
		{"no row keeps the role rule (allow)", auth.RoleAdmin, "gated-9", "admin@hellopro.fr", levels, true},
		{"no row keeps the role rule (deny)", auth.RoleAdmin, "gated-9", "ro@hellopro.fr", levels, false},
		{"no row keeps a public server open", "", "pub-9", "ro@hellopro.fr", levels, true},
		{"nil lookup keeps the role rule", auth.RoleAdmin, "gated-1", "admin@hellopro.fr", nil, true},
		{"nil lookup keeps the deny rule", auth.RoleAdmin, "gated-1", "ro@hellopro.fr", nil, false},
		{"lookup error denies an admin", auth.RoleAdmin, "gated-1", "admin@hellopro.fr", failing, false},
		{"lookup error denies a public server", "", "pub-1", "ro@hellopro.fr", failing, false},
		{"no email skips the lookup", "", "pub-1", "", failing, true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := GateOrGrantAllowsEmail(c.minRole, c.server, c.email, users, grants, c.levels); got != c.want {
				t.Fatalf("got %t, want %t", got, c.want)
			}
		})
	}

	t.Run("FilterServersByGate applies the row", func(t *testing.T) {
		servers := []db.MCPServer{{ID: "pub-1"}, {ID: "gated-1", MinRole: auth.RoleAdmin}, {ID: "gated-9", MinRole: auth.RoleAdmin}}
		got := FilterServersByGate(servers, "ro@hellopro.fr", users, nil, levels)
		if len(got) != 2 || got[0].ID != "pub-1" || got[1].ID != "gated-1" {
			t.Fatalf("ro: got %v, want [pub-1 gated-1]", got)
		}
		got = FilterServersByGate(servers, "admin@hellopro.fr", users, nil, levels)
		if len(got) != 1 || got[0].ID != "gated-9" {
			t.Fatalf("admin: got %v, want [gated-9]", got)
		}
	})

	t.Run("runtime: deny row hides and refuses a public server", func(t *testing.T) {
		sg := newGateTestGateway(users)
		sg.SetAccessLevels(levels)
		ctx := context.WithValue(context.Background(), scopetoken.EndUserEmailContextKey, "admin@hellopro.fr")
		for _, n := range toolNames(t, sg.handleToolsList(ctx, &mcp.Request{ID: json.RawMessage(`1`)})) {
			if n == "pub_tool" || n == "gated_tool" {
				t.Fatalf("denied admin sees %s", n)
			}
		}
		resp := sg.handleToolsCall(ctx, &mcp.Request{ID: json.RawMessage(`1`), Params: json.RawMessage(`{"name":"pub_tool","arguments":{}}`)})
		if resp.Error == nil || !strings.Contains(resp.Error.Message, "is not allowed") {
			t.Fatalf("tools/call on a denied server not refused: %+v", resp.Error)
		}
	})

	t.Run("runtime: self row opens a server below min_role", func(t *testing.T) {
		sg := newGateTestGateway(users)
		sg.SetAccessLevels(levels)
		ctx := context.WithValue(context.Background(), scopetoken.EndUserEmailContextKey, "ro@hellopro.fr")
		names := toolNames(t, sg.handleToolsList(ctx, &mcp.Request{ID: json.RawMessage(`1`)}))
		if !strings.Contains(strings.Join(names, ","), "gated_tool") {
			t.Fatalf("self row holder does not see gated_tool in %v", names)
		}
		resp := sg.handleToolsCall(ctx, &mcp.Request{ID: json.RawMessage(`1`), Params: json.RawMessage(`{"name":"gated_tool","arguments":{}}`)})
		if resp.Error != nil && strings.Contains(resp.Error.Message, "is not allowed") {
			t.Fatalf("self row holder refused by the gate: %q", resp.Error.Message)
		}
	})
}
