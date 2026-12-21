package tools

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/hellopro/mcp-leexi/internal/transport"
)

// A requester without a Leexi user has no UUID. He is part of a call when
// Leexi lists his email as a speaker (seen 2026-12-21: a CEO-owned call that
// lists only the CEO in participating_users, the admin only in speakers).
func emailCtx(requesterEmail string) context.Context {
	ctx := transport.WithProtection(context.Background(), []string{boss}, "")
	return transport.WithRequesterEmail(ctx, requesterEmail)
}

func bossCallWithSpeaker(speaker string) string {
	return with(docCall("c", boss, boss), "speakers",
		`[{"uuid":"s0","email_address":"`+email(boss)+`","is_user":true},`+speaker+`]`)
}

func TestCheckCallProtected_RequesterEmailSpeaker(t *testing.T) {
	cases := []struct {
		name, requester, call string
		visible               bool
	}{
		{"speaker without Leexi user", "admin@example.com", bossCallWithSpeaker(`{"uuid":"s1","email_address":"Admin@Example.com","is_user":false}`), true},
		{"speaker marked as user", "admin@example.com", bossCallWithSpeaker(`{"uuid":"s1","email_address":"admin@example.com","is_user":true}`), true},
		{"other speaker", "admin@example.com", bossCallWithSpeaker(`{"uuid":"s1","email_address":"someone@example.com","is_user":false}`), false},
		{"no requester email", "", bossCallWithSpeaker(`{"uuid":"s1","email_address":"","is_user":false}`), false},
		{"look-alike speaker email", "kate@example.com", bossCallWithSpeaker(`{"uuid":"s1","email_address":"\u212aate@example.com","is_user":false}`), false},
		{"participants unreadable", "admin@example.com", with(bossCallWithSpeaker(`{"email_address":"admin@example.com"}`), "participating_users", `null`), false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := checkCallProtected(emailCtx(tc.requester), parse(tc.call))
			if (err == nil) != tc.visible {
				t.Errorf("visible = %t (err %v), want %t", err == nil, err, tc.visible)
			}
		})
	}
}

// The search shortcut drops an item that names the boss and not the requester
// without fetching it. With a requester email the item has to be fetched, as
// its speakers may name him.
func TestSearchProtected_RequesterEmailFetchesItem(t *testing.T) {
	mine := with(bossCallWithSpeaker(`{"uuid":"s1","email_address":"admin@example.com","is_user":false}`), "uuid", `"mine"`)
	f := &fakeLeexi{
		pages: map[int]string{1: listPage(with(mine, "speakers", ""), with(hidden("boss-only"), "speakers", ""))},
		calls: map[string]string{"mine": `{"data":` + mine + `}`, "boss-only": hidden("boss-only")},
	}
	res, err := handleSearchCalls(emailCtx("admin@example.com"), f.clients(t), map[string]any{"page": float64(1), "items": float64(10)})
	if err != nil || res.IsError {
		t.Fatalf("search failed: %+v %v", res, err)
	}
	var out struct {
		Data []struct {
			UUID string `json:"uuid"`
		} `json:"data"`
	}
	if err := json.Unmarshal([]byte(res.Content[0].Text), &out); err != nil || len(out.Data) != 1 || out.Data[0].UUID != "mine" {
		t.Errorf("want only the call he spoke in, got %s", res.Content[0].Text)
	}
	assertEqual(t, "requests", f.hits, []string{"/calls?items=10&page=1", "/calls/mine", "/calls/boss-only"})
}

// bossMeeting is a CEO Google Meet call where the requester did not speak:
// Leexi names him only in meeting_event (real shape seen 2026-12-21).
func bossMeeting(meetingEvent string) string {
	return with(bossCallWithSpeaker(`{"uuid":"s1","email_address":"someone@example.com","is_user":false}`), "meeting_event", meetingEvent)
}

func TestCheckCallProtected_RequesterEmailMeetingEvent(t *testing.T) {
	cases := []struct {
		name, meetingEvent string
		visible            bool
	}{
		{"silent invitee", `{"organizer":{"email":"` + email(boss) + `"},"attendees":[{"email":"Admin@Example.com"}]}`, true},
		{"silent organizer", `{"organizer":{"email":"admin@example.com"},"attendees":[{"email":"` + email(boss) + `"}]}`, true},
		{"not invited", `{"organizer":{"email":"` + email(boss) + `"},"attendees":[{"email":"someone@example.com"}]}`, false},
		{"no meeting event", `null`, false},
		{"attendees not a list", `{"attendees":"admin@example.com"}`, false},
		{"organizer not an object", `{"organizer":"admin@example.com"}`, false},
		{"look-alike attendee", `{"attendees":[{"email":"\u212aate@example.com"}]}`, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			requester := "admin@example.com"
			if tc.name == "look-alike attendee" {
				requester = "kate@example.com"
			}
			err := checkCallProtected(emailCtx(requester), parse(bossMeeting(tc.meetingEvent)))
			if (err == nil) != tc.visible {
				t.Errorf("visible = %t (err %v), want %t", err == nil, err, tc.visible)
			}
		})
	}
}

// A list item with an empty speakers list is decided without a fetch (#965);
// its meeting_event alone lets the silent invitee see it.
func TestSearchProtected_SilentInviteeWithoutFetch(t *testing.T) {
	item := with(with(bossMeeting(`{"attendees":[{"email":"admin@example.com"}]}`), "speakers", `[]`), "uuid", `"invited"`)
	f := &fakeLeexi{pages: map[int]string{1: listPage(item, with(hidden("boss-only"), "speakers", `[]`))}}
	res, err := handleSearchCalls(emailCtx("admin@example.com"), f.clients(t), map[string]any{"page": float64(1), "items": float64(10)})
	if err != nil || res.IsError {
		t.Fatalf("search failed: %+v %v", res, err)
	}
	var out struct {
		Data []struct {
			UUID string `json:"uuid"`
		} `json:"data"`
	}
	if err := json.Unmarshal([]byte(res.Content[0].Text), &out); err != nil || len(out.Data) != 1 || out.Data[0].UUID != "invited" {
		t.Errorf("want only the meeting he was invited to, got %s", res.Content[0].Text)
	}
	assertEqual(t, "requests", f.hits, []string{"/calls?items=10&page=1"})
}
