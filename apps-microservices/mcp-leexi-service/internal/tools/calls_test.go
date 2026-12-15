package tools

import (
	"context"
	"reflect"
	"strings"
	"testing"

	"github.com/hellopro/mcp-leexi/internal/mcp"
	"github.com/hellopro/mcp-leexi/internal/transport"
)

// scopedCtx returns a ctx with the given allowed participant UUIDs attached,
// as if the gateway had set the X-Leexi-Allowed-Participants header.
func scopedCtx(uuids ...string) context.Context {
	ctx := context.Background()
	if uuids == nil {
		return transport.WithAllowedParticipantsForTest(ctx, nil, false)
	}
	return transport.WithAllowedParticipantsForTest(ctx, uuids, true)
}

// ── effectiveParticipantUUIDs ────────────────────────────────────────────────

func TestEffectiveParticipantUUIDs_Unrestricted(t *testing.T) {
	ctx := context.Background()

	uuids, err := effectiveParticipantUUIDs(ctx, "")
	if err != nil || uuids != nil {
		t.Errorf("empty, unrestricted: got (%v, %v)", uuids, err)
	}

	uuids, err = effectiveParticipantUUIDs(ctx, "uuid-x")
	if err != nil || !reflect.DeepEqual(uuids, []string{"uuid-x"}) {
		t.Errorf("caller, unrestricted: got (%v, %v)", uuids, err)
	}
}

func TestEffectiveParticipantUUIDs_RestrictedNoCaller(t *testing.T) {
	ctx := scopedCtx("uuid-a", "uuid-b")
	uuids, err := effectiveParticipantUUIDs(ctx, "")
	if err != nil {
		t.Fatalf("err: %v", err)
	}
	if !reflect.DeepEqual(uuids, []string{"uuid-a", "uuid-b"}) {
		t.Errorf("got %v", uuids)
	}
}

func TestEffectiveParticipantUUIDs_RestrictedCallerInSet(t *testing.T) {
	ctx := scopedCtx("uuid-a", "uuid-b")
	uuids, err := effectiveParticipantUUIDs(ctx, "uuid-b")
	if err != nil {
		t.Fatalf("err: %v", err)
	}
	if !reflect.DeepEqual(uuids, []string{"uuid-b"}) {
		t.Errorf("got %v", uuids)
	}
}

func TestEffectiveParticipantUUIDs_RestrictedCallerOutsideSet(t *testing.T) {
	ctx := scopedCtx("uuid-a", "uuid-b")
	_, err := effectiveParticipantUUIDs(ctx, "uuid-z")
	if err == nil {
		t.Fatal("expected access-denied for caller outside scope")
	}
}

func TestEffectiveParticipantUUIDs_DenyAll(t *testing.T) {
	// Restricted=true with empty allowed list → deny-all.
	ctx := transport.WithAllowedParticipantsForTest(context.Background(), nil, true)
	_, err := effectiveParticipantUUIDs(ctx, "")
	if err == nil {
		t.Fatal("expected deny-all error")
	}
	_, err = effectiveParticipantUUIDs(ctx, "uuid-a")
	if err == nil {
		t.Fatal("expected deny-all error even with caller-supplied uuid")
	}
}

// ── checkCallParticipantAllowed ──────────────────────────────────────────────

// F2 allows a call when an allowed user uuid is its owner or in
// participating_users (docCall's shape). speakers[].uuid is not a user id.

func TestCheckCallParticipantAllowed_Unrestricted(t *testing.T) {
	if err := checkCallParticipantAllowed(context.Background(), parse(docCall("c", other, other))); err != nil {
		t.Errorf("unrestricted should allow: %v", err)
	}
}

func TestCheckCallParticipantAllowed_DenyAll(t *testing.T) {
	ctx := transport.WithAllowedParticipantsForTest(context.Background(), nil, true)
	if err := checkCallParticipantAllowed(ctx, parse(docCall("c", me, me))); err == nil {
		t.Error("expected deny-all error")
	}
}

func TestCheckCallParticipantAllowed_Allowed(t *testing.T) {
	for name, tc := range map[string]struct {
		allowed []string
		call    string
	}{
		"participant":              {[]string{me}, docCall("c", other, other, me)},
		"one of several allowed":   {[]string{boss, me}, docCall("c", other, other, me)},
		"owner":                    {[]string{other}, docCall("c", other, me)},
		"owner only":               {[]string{me}, docCall("c", me)},
		"owner, no participants":   {[]string{me}, with(docCall("c", me), "participating_users", "")},
		"owner, bad participants":  {[]string{me}, with(docCall("c", me), "participating_users", `{"uuid":"x"}`)},
		"upper case allowed":       {[]string{strings.ToUpper(me)}, docCall("c", other, me)},
		"upper case in the call":   {[]string{me}, docCall("c", other, strings.ToUpper(me))},
		"participant, owner gone":  {[]string{me}, with(docCall("c", other, me), "owner", "")},
		"participant, owner null":  {[]string{me}, with(docCall("c", other, me), "owner", `null`)},
		"unreadable entries first": {[]string{me}, with(docCall("c", other), "participating_users", `[null,{"email":"x"},"y",{"uuid":"`+me+`"}]`)},
	} {
		if err := checkCallParticipantAllowed(scopedCtx(tc.allowed...), parse(tc.call)); err != nil {
			t.Errorf("%s: want allowed, got %v", name, err)
		}
	}
}

func TestCheckCallParticipantAllowed_Refused(t *testing.T) {
	for name, tc := range map[string]struct {
		allowed []string
		call    string
	}{
		"not a participant":       {[]string{boss}, docCall("c", other, other, me)},
		"speaker uuid is no id":   {[]string{"speaker-0"}, docCall("c", other, me)},
		"external speaker uuid":   {[]string{"speaker-external"}, docCall("c", other, me)},
		"email is no id":          {[]string{email(me)}, docCall("c", other, me)},
		"top-level owner_uuid":    {[]string{me}, `{"owner_uuid":"` + me + `"}`},
		"no participants":         {[]string{me}, `{}`},
		"nothing readable":        {[]string{me}, `{"owner":null,"participating_users":null}`},
		"unreadable do not help":  {[]string{boss}, with(docCall("c", other), "participating_users", `[null,{"uuid":"`+other+`"}]`)},
		"empty allowed id":        {[]string{""}, `{"owner":{"email":"x"},"participating_users":[{"uuid":"","email":"y"}]}`},
		"empty ids on both sides": {[]string{"", me}, `{"owner":{},"participating_users":[{"uuid":""}]}`},
	} {
		if err := checkCallParticipantAllowed(scopedCtx(tc.allowed...), parse(tc.call)); err == nil {
			t.Errorf("%s: want refused", name)
		}
	}
}

func TestCheckCallParticipantAllowed_RefusalNamesNoUUID(t *testing.T) {
	err := checkCallParticipantAllowed(scopedCtx(boss), parse(docCall("c", other, me)))
	if err == nil {
		t.Fatal("want refused")
	}
	for _, id := range []string{boss, other, me} {
		if strings.Contains(err.Error(), id) {
			t.Errorf("the refusal must name no uuid: %q", err)
		}
	}
}

// ── get_call_transcript / get_call_summary: bodies that are not a call ────────

// A body that is not a JSON object cannot show who is part of the call, so a
// restricted token or the deny-all sentinel must refuse it. Without any
// restriction the raw body is returned as before.
func TestGetCall_ParticipantScopeOnBodiesThatAreNotACall(t *testing.T) {
	bodies := map[string]string{
		"array":            `[` + docCall("c", me, me) + `]`,
		"string":           `"oops"`,
		"not json":         `oops`,
		"data is a string": `{"data":"oops"}`,
		"data is an array": `{"data":[` + docCall("c", me, me) + `]}`,
		"data is null":     `{"data":null}`,
	}
	f := &fakeLeexi{calls: map[string]string{}}
	for name, body := range bodies {
		f.calls[name] = body
	}
	clients := f.clients(t)
	deny := transport.WithAllowedParticipantsForTest(context.Background(), nil, true)
	for tool, handle := range map[string]func(context.Context, *Clients, map[string]any) (*mcp.CallToolResult, error){
		"transcript": handleGetCallTranscript,
		"summary":    handleGetCallSummary,
	} {
		for name, body := range bodies {
			args := map[string]any{"call_uuid": name}
			for ctxName, ctx := range map[string]context.Context{"restricted": scopedCtx(me), "deny-all": deny} {
				res, err := handle(ctx, clients, args)
				if err != nil || !res.IsError {
					t.Errorf("%s/%s/%s: want refused, got %+v, %v", tool, name, ctxName, res, err)
				}
			}
			// "data" shapes that still parse as an object are not raw bodies: only the refusal is asserted for them.
			if strings.HasPrefix(name, "data") {
				continue
			}
			res, err := handle(context.Background(), clients, args)
			if err != nil || res.IsError || res.Content[0].Text != body {
				t.Errorf("%s/%s/unrestricted: want the raw body, got %+v, %v", tool, name, res, err)
			}
		}
	}
}

// The restricted token is checked against the call inside {"data": ...}.
func TestGetCall_ParticipantAllowedOnTheWrappedCall(t *testing.T) {
	f := &fakeLeexi{calls: map[string]string{
		"mine":   `{"data":` + docCall("mine", other, me) + `}`,
		"theirs": `{"data":` + docCall("theirs", other, other) + `}`,
	}}
	clients := f.clients(t)
	for tool, handle := range map[string]func(context.Context, *Clients, map[string]any) (*mcp.CallToolResult, error){
		"transcript": handleGetCallTranscript,
		"summary":    handleGetCallSummary,
	} {
		for uuid, wantRefused := range map[string]bool{"mine": false, "theirs": true} {
			res, err := handle(scopedCtx(me), clients, map[string]any{"call_uuid": uuid})
			if err != nil || res.IsError != wantRefused {
				t.Errorf("%s/%s: refused = %v, want %v (%+v, %v)", tool, uuid, err == nil && res.IsError, wantRefused, res, err)
			}
		}
	}
}
