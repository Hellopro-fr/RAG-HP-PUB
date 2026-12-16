package gateway

import (
	"context"
	"errors"
	"slices"
	"testing"

	"mcp-gateway/internal/accountdir"
	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/leexiadmin"
)

// fakeGroups holds the group order of protectedServerID and the account-service
// directory. It counts the reads: a server without rows must never cause one of
// the directory.
type fakeGroups struct {
	rows            []db.ServerGroupLevel
	groups          []accountdir.Group
	rowsErr, dirErr error

	rowReads, dirReads int
}

func (f *fakeGroups) ListByServer(serverID string) ([]db.ServerGroupLevel, error) {
	f.rowReads++
	if f.rowsErr != nil || serverID != protectedServerID {
		return nil, f.rowsErr
	}
	return f.rows, nil
}

func (f *fakeGroups) Groups() ([]accountdir.Group, error) {
	f.dirReads++
	return f.groups, f.dirErr
}

func groupLevel(groupID string, rank int, level string) db.ServerGroupLevel {
	return db.ServerGroupLevel{ServerID: protectedServerID, GroupID: groupID, Rank: rank, Level: level}
}

// orgGroups is the order of the spec: CEO, then Admin, then Developpeur and User.
// "g-sales" is an account-service group that has no rank on the server.
func orgGroups() *fakeGroups {
	return &fakeGroups{
		rows: []db.ServerGroupLevel{
			groupLevel("g-ceo", 1, db.AccessLevelAll),
			groupLevel("g-admin", 2, db.AccessLevelAll),
			groupLevel("g-dev", 3, db.AccessLevelSelf),
			groupLevel("g-user", 3, db.AccessLevelSelf),
		},
		groups: []accountdir.Group{
			{ID: "g-user", Members: []string{"user@example.com", "ceo2@example.com"}},
			{ID: "g-dev", Members: []string{"dev@example.com"}},
			{ID: "g-sales", Members: []string{"sales@example.com", "admin@example.com"}},
			{ID: "g-admin", Members: []string{"admin@example.com"}},
			{ID: "g-ceo", Members: []string{"ceo@example.com", "ceo2@example.com"}},
		},
	}
}

func TestGroupAccess(t *testing.T) {
	noRows := &fakeAccessLevels{}
	ceos := []string{"ceo2@example.com", "ceo@example.com"}
	ceosAdmin := []string{"admin@example.com", "ceo2@example.com", "ceo@example.com"}
	everyRanked := []string{"admin@example.com", "ceo2@example.com", "ceo@example.com", "dev@example.com", "user@example.com"}

	for _, tc := range []struct {
		name, email string
		level       string // "" = no group decides
		higher      []string
	}{
		{"CEO", "ceo@example.com", db.AccessLevelAll, nil},
		{"CEO who is also a User is a CEO", "ceo2@example.com", db.AccessLevelAll, nil},
		{"Admin", "admin@example.com", db.AccessLevelAll, ceos},
		{"Developpeur: a User of the same rank is not higher", "dev@example.com", db.AccessLevelSelf, ceosAdmin},
		{"User", "user@example.com", db.AccessLevelSelf, ceosAdmin},
		{"upper case", "Admin@Example.COM", db.AccessLevelAll, ceos},
		{"only an unranked group", "sales@example.com", "", everyRanked},
		{"no group", "nobody@example.com", "", everyRanked},
		{"no email", "", "", everyRanked},
		{"accented look-alike of a CEO", "céo@example.com", "", everyRanked},
		{"control character", "ceo@example.com\u0001", "", everyRanked},
		// strings.ToLower turns U+0130 into a plain "i".
		{"letter that lower-cases to ASCII", "admİn@example.com", "", everyRanked},
	} {
		t.Run("person/"+tc.name, func(t *testing.T) {
			groups := orgGroups()
			a := NewGroupAccess(noRows, groups, groups)

			level, found, err := a.Level(protectedServerID, tc.email)
			if err != nil || level != tc.level || found != (tc.level != "") {
				t.Errorf("Level = %q, %t, %v, want %q", level, found, err, tc.level)
			}
			higher, configured, err := a.HigherMembers(protectedServerID, tc.email)
			slices.Sort(higher)
			if err != nil || !configured || !slices.Equal(higher, tc.higher) {
				t.Errorf("HigherMembers = %v, %t, %v, want %v", higher, configured, err, tc.higher)
			}
		})
	}

	// The order of the rows must not matter, so each pair is tried both ways.
	for _, tc := range []struct{ a, b, want string }{
		{db.AccessLevelDeny, db.AccessLevelSelf, db.AccessLevelDeny},
		{db.AccessLevelSelf, db.AccessLevelTeam, db.AccessLevelSelf},
		{db.AccessLevelTeam, db.AccessLevelAll, db.AccessLevelTeam},
		{db.AccessLevelDeny, db.AccessLevelAll, db.AccessLevelDeny},
	} {
		t.Run("same rank/"+tc.a+" and "+tc.b, func(t *testing.T) {
			for _, levels := range [][2]string{{tc.a, tc.b}, {tc.b, tc.a}} {
				groups := &fakeGroups{
					rows: []db.ServerGroupLevel{groupLevel("g-1", 2, levels[0]), groupLevel("g-2", 2, levels[1])},
					groups: []accountdir.Group{
						{ID: "g-1", Members: []string{"x@example.com"}},
						{ID: "g-2", Members: []string{"x@example.com"}},
					},
				}
				if got, _, err := NewGroupAccess(noRows, groups, groups).Level(protectedServerID, "x@example.com"); err != nil || got != tc.want {
					t.Errorf("%v: Level = %q, %v, want %q", levels, got, err, tc.want)
				}
			}
		})
	}

	t.Run("a higher rank wins even with a more restrictive level", func(t *testing.T) {
		groups := orgGroups()
		groups.rows[0].Level = db.AccessLevelDeny
		if got, _, err := NewGroupAccess(noRows, groups, groups).Level(protectedServerID, "ceo2@example.com"); err != nil || got != db.AccessLevelDeny {
			t.Errorf("Level = %q, %v, want deny", got, err)
		}
	})

	t.Run("a group listed twice keeps all its members", func(t *testing.T) {
		groups := orgGroups()
		groups.groups = append(groups.groups, accountdir.Group{ID: "g-ceo", Members: []string{"ceo3@example.com"}})
		higher, _, err := NewGroupAccess(noRows, groups, groups).HigherMembers(protectedServerID, "admin@example.com")
		if err != nil || len(higher) != 3 {
			t.Errorf("HigherMembers = %v, %v, want the 3 CEOs", higher, err)
		}
	})

	for name, edit := range map[string]func(*fakeGroups){
		"order lookup fails":        func(g *fakeGroups) { g.rowsErr = errors.New("db down") },
		"directory fails":           func(g *fakeGroups) { g.dirErr = errors.New("account-service down") },
		"configured group is gone":  func(g *fakeGroups) { g.groups = g.groups[:4] },
		"directory has no group":    func(g *fakeGroups) { g.groups = nil },
		"unknown level":             func(g *fakeGroups) { g.rows[3].Level = "root" },
		"empty level":               func(g *fakeGroups) { g.rows[3].Level = "" },
		"rank 0":                    func(g *fakeGroups) { g.rows[3].Rank = 0 },
		"negative rank":             func(g *fakeGroups) { g.rows[3].Rank = -1 },
		"broken row of empty group": func(g *fakeGroups) { g.rows[3].Rank, g.groups[0].Members = 0, nil },
	} {
		t.Run("refuses/"+name, func(t *testing.T) {
			groups := orgGroups()
			edit(groups)
			a := NewGroupAccess(noRows, groups, groups)
			for _, email := range []string{"ceo@example.com", "admin@example.com", "nobody@example.com"} {
				if level, found, err := a.Level(protectedServerID, email); err == nil {
					t.Errorf("%s: Level = %q, %t without an error", email, level, found)
				}
				if higher, _, err := a.HigherMembers(protectedServerID, email); err == nil {
					t.Errorf("%s: HigherMembers = %v without an error", email, higher)
				}
				// The callers: no Leexi level and no server, even with an admin role and a grant.
				sg := &ScopedGateway{serverAuth: anyGrant{}}
				sg.SetAccessLevels(a)
				if got := sg.EffectiveLeexiLevel(context.Background(), email, protectedServerID); got != db.AccessLevelDeny {
					t.Errorf("%s: effective level = %q, want deny", email, got)
				}
				if GateOrGrantAllowsEmail("", protectedServerID, email, fakeUsers{email: auth.RoleAdmin}, anyGrant{}, a) {
					t.Errorf("%s: the server gate is open", email)
				}
			}
		})
	}

	// Level runs for every server on every tools/list: an account-service outage
	// must not touch a server that has no order.
	t.Run("a server without rows never reads the directory", func(t *testing.T) {
		groups := orgGroups()
		groups.dirErr = errors.New("account-service down")
		a := NewGroupAccess(noRows, groups, groups)
		if level, found, err := a.Level("srv-other", "ceo@example.com"); level != "" || found || err != nil {
			t.Errorf("Level = %q, %t, %v, want no decision", level, found, err)
		}
		if higher, configured, err := a.HigherMembers("srv-other", "nobody@example.com"); higher != nil || configured || err != nil {
			t.Errorf("HigherMembers = %v, %t, %v, want not configured", higher, configured, err)
		}
		if groups.dirReads != 0 {
			t.Errorf("directory read %d times, want 0", groups.dirReads)
		}
	})

	t.Run("an individual row wins before any group read", func(t *testing.T) {
		groups := orgGroups()
		groups.rowsErr = errors.New("never read")
		for _, level := range []string{db.AccessLevelDeny, db.AccessLevelSelf, db.AccessLevelTeam, db.AccessLevelAll} {
			individual := &fakeAccessLevels{rows: map[string]string{protectedServerID + "|ceo@example.com": level}}
			got, found, err := NewGroupAccess(individual, groups, groups).Level(protectedServerID, "ceo@example.com")
			if got != level || !found || err != nil {
				t.Errorf("Level = %q, %t, %v, want %q", got, found, err, level)
			}
		}
		if groups.rowReads+groups.dirReads != 0 {
			t.Errorf("groups read %d times, want 0", groups.rowReads+groups.dirReads)
		}
	})

	t.Run("an individual row does not change who is higher", func(t *testing.T) {
		groups := orgGroups()
		higher, _, err := NewGroupAccess(anyLevels(db.AccessLevelAll), groups, groups).HigherMembers(protectedServerID, "user@example.com")
		slices.Sort(higher)
		if err != nil || !slices.Equal(higher, ceosAdmin) {
			t.Errorf("HigherMembers = %v, %v, want %v", higher, err, ceosAdmin)
		}
	})

	t.Run("an individual lookup error refuses", func(t *testing.T) {
		groups := orgGroups()
		dbDown := errors.New("db down")
		if _, found, err := NewGroupAccess(&fakeAccessLevels{err: dbDown}, groups, groups).Level(protectedServerID, "ceo@example.com"); !errors.Is(err, dbDown) || found {
			t.Errorf("Level found=%t err=%v, want the lookup error", found, err)
		}
	})

	// Step 3 of the rule stays with the callers: grant, else Leexi account, else deny.
	t.Run("effective Leexi level", func(t *testing.T) {
		leexi := leexiadmin.NewClient(leexiUsersServer(t, leexiUsersBody), "tok") // knows admin@, not user@ nor nobody@
		groups := orgGroups()
		groups.rows[1].Level = db.AccessLevelTeam
		for _, tc := range []struct {
			name, email string
			grant       bool
			want        string
		}{
			{"group beats a grant", "user@example.com", true, db.AccessLevelSelf},
			{"group beats the Leexi account", "admin@example.com", false, db.AccessLevelTeam},
			{"no group, grant", "nobody@example.com", true, db.AccessLevelAll},
			{"no group, Leexi account", "creator@example.com", false, db.AccessLevelSelf},
			{"no group, nothing", "nobody@example.com", false, db.AccessLevelDeny},
		} {
			t.Run(tc.name, func(t *testing.T) {
				sg := &ScopedGateway{leexiAdmin: leexi}
				sg.SetAccessLevels(NewGroupAccess(noRows, groups, groups))
				if tc.grant {
					sg.serverAuth = anyGrant{}
				}
				if got := sg.EffectiveLeexiLevel(context.Background(), tc.email, protectedServerID); got != tc.want {
					t.Errorf("level = %q, want %q", got, tc.want)
				}
			})
		}
	})

	// Same functions as the consent screens and the MCP runtime.
	t.Run("server gate", func(t *testing.T) {
		groups := orgGroups()
		groups.rows[2].Level = db.AccessLevelDeny // Developpeur
		a := NewGroupAccess(noRows, groups, groups)
		users := fakeUsers{"dev@example.com": auth.RoleAdmin, "nobody@example.com": auth.RoleReadOnly}
		for _, tc := range []struct {
			name, email, minRole string
			want                 bool
		}{
			{"deny hides a public server from an admin", "dev@example.com", "", false},
			{"self opens a server below min_role", "user@example.com", auth.RoleAdmin, true},
			{"no group keeps the role rule (deny)", "nobody@example.com", auth.RoleAdmin, false},
			{"no group keeps the role rule (allow)", "nobody@example.com", auth.RoleReadOnly, true},
		} {
			t.Run(tc.name, func(t *testing.T) {
				servers := []db.MCPServer{{ID: protectedServerID, MinRole: tc.minRole}}
				if got := len(FilterServersByGate(servers, tc.email, users, nil, a)) == 1; got != tc.want {
					t.Errorf("consent screen shows the server = %t, want %t", got, tc.want)
				}
				sg := &ScopedGateway{gatewayUsers: users, accessLevels: a}
				if got := sg.minRoleAllows(ctxWithEmail(tc.email), &BackendServer{ID: protectedServerID, MinRole: tc.minRole}); got != tc.want {
					t.Errorf("runtime gate = %t, want %t", got, tc.want)
				}
			})
		}
	})
}
