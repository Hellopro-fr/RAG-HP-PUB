package gateway

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/mcp"
)

// "qualif" (mcp-qualification-service) gets exactly the hellodata treatment;
// "leexi" is the negative control: no restriction, no X-End-User-* header.
const qualifPrefix = "qualif"

func TestIdentityRecheck(t *testing.T) {
	for prefix, want := range map[string]bool{
		hellodataToolPrefix: true,
		qualifPrefix:        true,
		leexiToolPrefix:     false,
		"":                  false,
		"Qualif":            false,
	} {
		if got := identityRecheck(prefix); got != want {
			t.Errorf("identityRecheck(%q) = %v, want %v", prefix, got, want)
		}
	}
}

// srv-q is qualif (known by tool_prefix, no template), srv-l is leexi.
func newQualifAccess() *Neo4jAccess {
	return NewNeo4jAccess(
		&countingTemplates{rows: map[string]*db.Template{}},
		&countingServerSlugs{prefixes: map[string]string{"srv-q": qualifPrefix, "srv-l": leexiToolPrefix}},
		&countingUsers{rows: map[string]*db.GatewayUser{
			hdAdmin:   {Email: hdAdmin, Role: auth.RoleAdmin, IsAllowed: true},
			hdLecteur: {Email: hdLecteur, Role: "readonly", IsAllowed: true},
		}},
		&countingGrants{grants: map[string]map[string]bool{"srv-q": {hdGranted: true}}},
	)
}

func TestNeo4jAccess_QualifRestreintAuxAdminsEtAuxGrants(t *testing.T) {
	cas := []struct {
		nom    string
		email  string
		attend bool
	}{
		{"admin", hdAdmin, true},
		{"grant on the qualif server", hdGranted, true},
		{"readonly without grant", hdLecteur, false},
		{"no email", "", false},
	}
	for _, c := range cas {
		t.Run(c.nom+" / registry backend", func(t *testing.T) {
			b := &BackendServer{ID: "srv-q", ToolPrefix: qualifPrefix}
			if got := newQualifAccess().Allows(ctxWithEmail(c.email), b); got != c.attend {
				t.Errorf("Allows = %v, want %v", got, c.attend)
			}
		})
		t.Run(c.nom+" / id only (consent)", func(t *testing.T) {
			if got := newQualifAccess().AllowsEmail(c.email, "srv-q", ""); got != c.attend {
				t.Errorf("AllowsEmail = %v, want %v", got, c.attend)
			}
		})
	}
}

func TestNeo4jAccess_LeexiNEstPasRestreint(t *testing.T) {
	a := newQualifAccess()
	if a.Restricted(&BackendServer{ID: "srv-l", ToolPrefix: leexiToolPrefix}) {
		t.Error("leexi (hint) must not be restricted")
	}
	if !a.AllowsEmail(hdLecteur, "srv-l", "") {
		t.Error("leexi (row lookup) must stay open to a readonly user")
	}
	if !a.Restricted(&BackendServer{ID: "srv-q"}) {
		t.Error("srv-q must be restricted through its tool_prefix read from the DB row")
	}
}

func TestRequestHeaders_QualifIdentiteEtGranted(t *testing.T) {
	sg := &ScopedGateway{
		gatewayUsers: fakeUsers{hdGranted: "readonly", hdLecteur: "readonly"},
		serverAuth:   &countingGrants{grants: map[string]map[string]bool{"srv-q": {hdGranted: true}}},
	}
	b := &BackendServer{ID: "srv-q", ToolPrefix: qualifPrefix}

	h := sg.requestHeadersFor(ctxWithEmail(hdGranted), b) // grant bypass path
	if h[EndUserEmailHeader] != hdGranted || h[EndUserRoleHeader] != "readonly" || h[EndUserGrantedHeader] != "true" {
		t.Errorf("grant path headers = %v", h)
	}
	h = sg.requestHeadersFor(ctxWithEmail(hdLecteur), b) // normal dispatch path
	if h[EndUserEmailHeader] != hdLecteur || h[EndUserRoleHeader] != "readonly" {
		t.Errorf("normal path headers = %v", h)
	}
	if v, ok := h[EndUserGrantedHeader]; ok {
		t.Errorf("%s = %q, want absent without grant", EndUserGrantedHeader, v)
	}
	if h = sg.requestHeadersFor(ctxWithEmail(""), b); len(h) != 0 {
		t.Errorf("no email: headers = %v, want none", h)
	}
}

func TestRequestHeaders_LeexiNeRecoitAucunEnTeteIdentite(t *testing.T) {
	sg := &ScopedGateway{
		gatewayUsers: fakeUsers{hdGranted: "admin"},
		serverAuth:   &countingGrants{grants: map[string]map[string]bool{"srv-l": {hdGranted: true}}},
	}
	b := &BackendServer{ID: "srv-l", ToolPrefix: leexiToolPrefix}
	// Both paths: grant bypass (srv-l granted) and normal dispatch.
	for _, email := range []string{hdGranted, hdLecteur} {
		h := sg.requestHeadersFor(ctxWithEmail(email), b)
		for _, k := range []string{EndUserEmailHeader, EndUserRoleHeader, EndUserGrantedHeader} {
			if v, ok := h[k]; ok {
				t.Errorf("%s: %s = %q on leexi, want absent", email, k, v)
			}
		}
	}
}

// newPrefixGateFixture is newHellodataGateFixture for any tool prefix: the
// upstream records every request it gets and lists one tool, "lister".
func newPrefixGateFixture(t *testing.T, prefix string) *hellodataGateFixture {
	t.Helper()
	f := &hellodataGateFixture{}
	amont := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			Method string `json:"method"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		f.mu.Lock()
		f.recues = append(f.recues, r.Header.Clone())
		f.methode = append(f.methode, req.Method)
		f.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if req.Method == "tools/list" {
			_, _ = w.Write([]byte(`{"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"lister"}]}}`))
			return
		}
		_, _ = w.Write([]byte(`{"jsonrpc":"2.0","id":1,"result":{}}`))
	}))
	t.Cleanup(amont.Close)

	reg := NewRegistry()
	srv := &BackendServer{ID: "srv-x", MessageURL: amont.URL, ToolPrefix: prefix}
	if prefix == leexiToolPrefix { // an ordinary backend has its tools in the registry
		srv.Tools = []mcp.Tool{{Name: "lister", IsActive: true}}
	}
	reg.Register(srv)
	gw := New("gw", "1.0", reg)
	grants := &countingGrants{grants: map[string]map[string]bool{"srv-x": {hdGranted: true}}}
	users := &countingUsers{rows: map[string]*db.GatewayUser{
		hdAdmin:   {Email: hdAdmin, Role: auth.RoleAdmin, IsAllowed: true},
		hdGranted: {Email: hdGranted, Role: "readonly", IsAllowed: true},
		hdLecteur: {Email: hdLecteur, Role: "readonly", IsAllowed: true},
	}}
	gw.SetGatewayUserFinder(users)
	gw.SetServerAuthorizer(grants)
	gw.SetNeo4jAccess(NewNeo4jAccess(&countingTemplates{}, &countingServerSlugs{}, users, grants))
	f.sg = NewScopedGateway(gw, map[string]bool{"srv-x": true}, nil, nil)
	return f
}

func TestScopedGateway_QualifRefuseSansAtteindreLeBackend(t *testing.T) {
	for _, email := range []string{hdLecteur, ""} {
		t.Run("caller "+email, func(t *testing.T) {
			f := newPrefixGateFixture(t, qualifPrefix)
			list := f.appeler(t, email, "tools/list", nil)
			if n := len(listedNames(t, list)); n != 0 {
				t.Errorf("tools/list: %d tools, want 0", n)
			}
			call := f.appeler(t, email, "tools/call", mcp.CallToolParams{Name: "qualif_lister"})
			if call.Error == nil || call.Error.Message != Neo4jAccessDeniedMessage {
				t.Errorf("tools/call = %+v, want the access denial %q", call.Error, Neo4jAccessDeniedMessage)
			}
			if n := f.nbRecues(); n != 0 {
				t.Errorf("upstream got %d request(s), want 0 (no live-fetch, no forward)", n)
			}
		})
	}
}

// Positive control: grant holder and admin see the live tool and their call
// reaches the upstream with their identity; Granted only for the grant holder.
func TestScopedGateway_QualifGrantEtAdminAtteignentLeBackend(t *testing.T) {
	for _, c := range []struct{ email, granted string }{{hdGranted, "true"}, {hdAdmin, ""}} {
		t.Run(c.email, func(t *testing.T) {
			f := newPrefixGateFixture(t, qualifPrefix)
			if !listedNames(t, f.appeler(t, c.email, "tools/list", nil))["qualif_lister"] {
				t.Fatal("tools/list must show qualif_lister (live fetch)")
			}
			if call := f.appeler(t, c.email, "tools/call", mcp.CallToolParams{Name: "qualif_lister"}); call.Error != nil {
				t.Fatalf("tools/call refused: %+v", call.Error)
			}
			f.mu.Lock()
			defer f.mu.Unlock()
			if len(f.recues) != 2 || f.methode[0] != "tools/list" || f.methode[1] != "tools/call" {
				t.Fatalf("upstream requests = %v, want [tools/list tools/call]", f.methode)
			}
			for i, h := range f.recues { // live list and call both carry identity
				if h.Get(EndUserEmailHeader) != c.email {
					t.Errorf("request %d: %s = %q", i, EndUserEmailHeader, h.Get(EndUserEmailHeader))
				}
			}
			if got := f.recues[1].Get(EndUserGrantedHeader); got != c.granted {
				t.Errorf("%s = %q, want %q", EndUserGrantedHeader, got, c.granted)
			}
		})
	}
}

// Negative control end to end: a readonly user reaches leexi, whose upstream
// gets no X-End-User-* header.
func TestScopedGateway_LeexiOuvertSansEnTeteIdentite(t *testing.T) {
	f := newPrefixGateFixture(t, leexiToolPrefix)
	if call := f.appeler(t, hdLecteur, "tools/call", mcp.CallToolParams{Name: "leexi_lister"}); call.Error != nil {
		t.Fatalf("tools/call refused: %+v", call.Error)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.recues) != 1 {
		t.Fatalf("upstream requests = %v, want one tools/call", f.methode)
	}
	for _, k := range []string{EndUserEmailHeader, EndUserRoleHeader, EndUserGrantedHeader} {
		if v := f.recues[0].Get(k); v != "" {
			t.Errorf("%s = %q on leexi, want absent", k, v)
		}
	}
}
