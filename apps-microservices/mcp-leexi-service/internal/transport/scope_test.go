package transport

import (
	"context"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/hellopro/mcp-leexi/internal/mcp"
)

func TestEnrichRequestContext_HeaderAbsent(t *testing.T) {
	r := httptest.NewRequest("GET", "/sse", nil)
	ctx := enrichRequestContext(r)
	if _, restricted := AllowedParticipantsFromContext(ctx); restricted {
		t.Error("absent header should yield unrestricted ctx")
	}
}

func TestEnrichRequestContext_HeaderPresent(t *testing.T) {
	r := httptest.NewRequest("GET", "/sse", nil)
	r.Header.Set(AllowedParticipantsHeader, "uuid-a, uuid-b")
	ctx := enrichRequestContext(r)
	got, restricted := AllowedParticipantsFromContext(ctx)
	if !restricted {
		t.Fatal("expected restricted=true")
	}
	if !reflect.DeepEqual(got, []string{"uuid-a", "uuid-b"}) {
		t.Errorf("got %v", got)
	}
}

func TestEnrichRequestContext_HeaderPresentButEmpty(t *testing.T) {
	// Non-empty header that parses to zero valid UUIDs → deny-all.
	r := httptest.NewRequest("GET", "/sse", nil)
	r.Header.Set(AllowedParticipantsHeader, " , , ")
	ctx := enrichRequestContext(r)
	got, restricted := AllowedParticipantsFromContext(ctx)
	if !restricted {
		t.Fatal("expected restricted=true (deny-all), got unrestricted")
	}
	if len(got) != 0 {
		t.Errorf("expected empty allow-list, got %v", got)
	}
}

func TestWithAllowedParticipantsForTest_Unrestricted(t *testing.T) {
	ctx := WithAllowedParticipantsForTest(nil, nil, false)
	_ = ctx // ensure signature compiles; absent header = no-op
}

func TestParseAllowedParticipantsHeader(t *testing.T) {
	cases := map[string][]string{
		"":                    nil,
		"uuid-a":              {"uuid-a"},
		"uuid-a,uuid-b":       {"uuid-a", "uuid-b"},
		" uuid-a , uuid-b  ":  {"uuid-a", "uuid-b"},
		",,":                  {},
		"  ,uuid-a,,uuid-b,,": {"uuid-a", "uuid-b"},
	}
	for in, want := range cases {
		got := parseAllowedParticipantsHeader(in)
		if len(got) == 0 && len(want) == 0 {
			continue
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("parse(%q) = %v, want %v", in, got, want)
		}
	}
}

// ── protected group ──────────────────────────────────────────────────────────

const (
	bossUUID      = "11111111-1111-1111-1111-11111111111a"
	boss2UUID     = "22222222-2222-2222-2222-22222222222b"
	requesterUUID = "33333333-3333-3333-3333-33333333333c"
)

func TestEnrichRequestContext_Protection(t *testing.T) {
	cases := []struct {
		name          string
		protected     string
		requester     string
		wantProtected []string
		wantRequester string
		wantActive    bool
	}{
		{"absent header", "", requesterUUID, nil, "", false},
		{"one uuid", bossUUID, requesterUUID, []string{bossUUID}, requesterUUID, true},
		{"list with spaces and empty entries", " " + bossUUID + " ,, " + boss2UUID, " " + requesterUUID + " ", []string{bossUUID, boss2UUID}, requesterUUID, true},
		{"no requester", bossUUID, "", []string{bossUUID}, "", true},
		{"separators only fails closed", " , ,", requesterUUID, nil, requesterUUID, true},
		{"no valid uuid fails closed", "boss@example.com", requesterUUID, nil, requesterUUID, true},
		// Dropping only the bad entry would silently unprotect one person.
		{"one malformed entry fails closed", bossUUID + ",not-a-uuid", requesterUUID, nil, requesterUUID, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := httptest.NewRequest("POST", "/mcp", nil)
			r.Header.Set(ProtectedParticipantsHeader, tc.protected)
			r.Header.Set(RequesterUUIDHeader, tc.requester)
			protected, requester, active := ProtectionFromContext(enrichRequestContext(r))
			if !slices.Equal(protected, tc.wantProtected) || requester != tc.wantRequester || active != tc.wantActive {
				t.Errorf("got (%v, %q, %v), want (%v, %q, %v)",
					protected, requester, active, tc.wantProtected, tc.wantRequester, tc.wantActive)
			}
		})
	}
}

func TestEnrichRequestContext_ProtectionRepeatedHeaders(t *testing.T) {
	cases := []struct {
		name          string
		protected     []string
		requester     []string
		wantProtected []string
		wantRequester string
	}{
		{"protected lists are joined", []string{bossUUID, boss2UUID}, []string{requesterUUID}, []string{bossUUID, boss2UUID}, requesterUUID},
		{"an empty first value hides nothing", []string{"", bossUUID}, nil, []string{bossUUID}, ""},
		{"a malformed second value fails closed", []string{bossUUID, "x"}, nil, nil, ""},
		{"two requesters mean no requester", []string{bossUUID}, []string{requesterUUID, boss2UUID}, []string{bossUUID}, ""},
		{"two requesters in one value", []string{bossUUID}, []string{requesterUUID + "," + boss2UUID}, []string{bossUUID}, ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := httptest.NewRequest("POST", "/mcp", nil)
			r.Header[http.CanonicalHeaderKey(ProtectedParticipantsHeader)] = tc.protected
			r.Header[http.CanonicalHeaderKey(RequesterUUIDHeader)] = tc.requester
			protected, requester, active := ProtectionFromContext(enrichRequestContext(r))
			if !slices.Equal(protected, tc.wantProtected) || requester != tc.wantRequester || !active {
				t.Errorf("got (%v, %q, %v), want (%v, %q, true)", protected, requester, active, tc.wantProtected, tc.wantRequester)
			}
		})
	}
}

func TestEnrichRequestContext_ProtectionAndAllowListTogether(t *testing.T) {
	r := httptest.NewRequest("POST", "/mcp", nil)
	r.Header.Set(AllowedParticipantsHeader, "uuid-a")
	r.Header.Set(ProtectedParticipantsHeader, bossUUID)
	ctx := enrichRequestContext(r)
	if allowed, restricted := AllowedParticipantsFromContext(ctx); !restricted || !reflect.DeepEqual(allowed, []string{"uuid-a"}) {
		t.Errorf("allow-list lost: (%v, %v)", allowed, restricted)
	}
	if _, _, active := ProtectionFromContext(ctx); !active {
		t.Error("protection lost")
	}
}

// ctxHandler hands the context of each request it receives to the test.
type ctxHandler chan context.Context

func (h ctxHandler) Handle(ctx context.Context, _ *mcp.Request) *mcp.Response {
	h <- ctx
	return nil
}

func TestTransports_CarryProtection(t *testing.T) {
	seen := make(ctxHandler, 1)
	sse := NewSSEServer(seen)
	sse.sessions["s1"] = &session{id: "s1", ch: make(chan *mcp.Response, 1)}
	mux := http.NewServeMux()
	sse.Register(mux)
	NewStreamableHTTPServer(seen).Register(mux)

	for _, path := range []string{"/message?sessionId=s1", "/mcp"} {
		t.Run(path, func(t *testing.T) {
			r := httptest.NewRequest("POST", path, strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"ping"}`))
			r.Header.Set(ProtectedParticipantsHeader, bossUUID)
			r.Header.Set(RequesterUUIDHeader, requesterUUID)
			w := httptest.NewRecorder()
			mux.ServeHTTP(w, r)
			if w.Code != http.StatusAccepted {
				t.Fatalf("status %d: %s", w.Code, w.Body)
			}
			protected, requester, active := ProtectionFromContext(<-seen)
			if !active || requester != requesterUUID || !reflect.DeepEqual(protected, []string{bossUUID}) {
				t.Errorf("got (%v, %q, %v)", protected, requester, active)
			}
		})
	}
}

func TestEnrichRequestContext_RequesterEmail(t *testing.T) {
	cases := []struct {
		name      string
		protected bool
		values    []string
		want      string
	}{
		{"one value, lower-cased", true, []string{" Admin@Example.com "}, "admin@example.com"},
		{"two values mean no email", true, []string{"a@example.com", "b@example.com"}, ""},
		{"a list in one value", true, []string{"a@example.com,b@example.com"}, ""},
		{"non-ASCII email", true, []string{"\u212aate@example.com"}, ""},
		{"not an email", true, []string{"admin"}, ""},
		{"ignored without protection", false, []string{"admin@example.com"}, ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := httptest.NewRequest("POST", "/mcp", nil)
			if tc.protected {
				r.Header.Set(ProtectedParticipantsHeader, bossUUID)
			}
			r.Header[http.CanonicalHeaderKey(RequesterEmailHeader)] = tc.values
			if got := RequesterEmailFromContext(enrichRequestContext(r)); got != tc.want {
				t.Errorf("got %q, want %q", got, tc.want)
			}
		})
	}
}
