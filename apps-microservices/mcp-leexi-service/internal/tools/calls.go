package tools

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"slices"
	"strings"

	"github.com/hellopro/mcp-leexi/internal/mcp"
	"github.com/hellopro/mcp-leexi/internal/transport"
)

// effectiveParticipantUUIDs computes the final participating_user_uuid[] list
// sent to the Leexi API, combining any user-supplied filter with the
// gateway-enforced scope.
//
// Returns:
//   - participants: the intersection to pass to the API (may be empty = unrestricted)
//   - err:          non-nil when the caller requested a participant UUID outside
//                   the scope allowed by the token (access denial).
func effectiveParticipantUUIDs(ctx context.Context, requested string) ([]string, error) {
	allowed, restricted := transport.AllowedParticipantsFromContext(ctx)
	if !restricted {
		// No scope enforcement — honour the user-supplied filter as before.
		if requested == "" {
			return nil, nil
		}
		return []string{requested}, nil
	}
	// Gateway scope active.
	if len(allowed) == 0 {
		return nil, fmt.Errorf("access denied: token scope grants access to no Leexi participants")
	}
	if requested == "" {
		// User did not specify — force the full allowed list.
		return allowed, nil
	}
	// User did specify — only accept if it intersects the allowed set.
	for _, a := range allowed {
		if a == requested {
			return []string{requested}, nil
		}
	}
	return nil, fmt.Errorf("participating_user_uuid %q is not permitted by the current token scope", requested)
}

// isParticipantAllowed reports whether a single UUID is within the scope
// declared by the gateway (or true when no scope is declared).
func isParticipantAllowed(ctx context.Context, uuid string) bool {
	allowed, restricted := transport.AllowedParticipantsFromContext(ctx)
	if !restricted {
		return true
	}
	for _, a := range allowed {
		if a == uuid {
			return true
		}
	}
	return false
}

// checkCallParticipantAllowed refuses a call unless one of the allowed user
// uuids is a person who is part of it: its owner or in participating_users (the
// same "part of a call" as checkCallProtected). It is an allow rule, so unreadable
// entries never refuse a call that another entry allows. Nobody readable means
// refused. The refusal names no uuid.
func checkCallParticipantAllowed(ctx context.Context, call map[string]json.RawMessage) error {
	allowed, restricted := transport.AllowedParticipantsFromContext(ctx)
	if !restricted {
		return nil
	}
	if len(allowed) == 0 {
		return fmt.Errorf("access denied: token scope grants access to no Leexi participants")
	}
	people, _ := callParticipants(call)
	if slices.ContainsFunc(allowed, func(uuid string) bool { return isPartOf(people, uuid) }) {
		return nil
	}
	return errors.New("none of the call participants are permitted by the current token scope")
}

var (
	errInvalidProtectedList = errors.New("access denied: the protected participants list is invalid")
	errUnknownParticipants  = errors.New("call participants could not be determined; access denied by the protected group")
)

type participant struct {
	UUID  string `json:"uuid"`
	Email string `json:"email"`
}

// callParticipants returns the users who are part of a call: the owner first
// (zero UUID when it cannot be read), then every readable entry of
// participating_users. ok is false when participating_users cannot be read in
// full: people is then incomplete, so only an allow rule may use it.
// speakers is not used: Leexi gives the same person another uuid there.
func callParticipants(call map[string]json.RawMessage) (people []participant, ok bool) {
	var owner participant
	_ = json.Unmarshal(call["owner"], &owner)
	people = []participant{owner}

	var entries []json.RawMessage
	if err := json.Unmarshal(call["participating_users"], &entries); err != nil || entries == nil {
		return people, false
	}
	ok = true
	for _, raw := range entries {
		var u participant
		if json.Unmarshal(raw, &u) != nil || u.UUID == "" {
			ok = false
			continue
		}
		people = append(people, u)
	}
	return people, ok
}

// isPartOf reports whether uuid is one of people. An empty uuid is nobody.
func isPartOf(people []participant, uuid string) bool {
	return slices.ContainsFunc(people, func(p participant) bool { return sameID(p.UUID, uuid) })
}

// sameID compares two UUIDs or two emails. An empty value matches nothing.
func sameID(a, b string) bool { return a != "" && strings.EqualFold(a, b) }

// checkCallProtected refuses a call that a member of the protected group is part
// of, unless the requester is part of it too. A call whose people cannot all be
// identified is refused, because one of them may be a protected user.
func checkCallProtected(ctx context.Context, call map[string]json.RawMessage) error {
	protected, requester, active := transport.ProtectionFromContext(ctx)
	if !active {
		return nil
	}
	if len(protected) == 0 {
		return errInvalidProtectedList
	}

	people, ok := callParticipants(call)
	if !ok {
		return errUnknownParticipants
	}
	if isPartOf(people, requester) || isNamedInCall(call, transport.RequesterEmailFromContext(ctx)) {
		return nil
	}
	if slices.ContainsFunc(protected, func(uuid string) bool { return isPartOf(people, uuid) }) {
		return errors.New("call involves a protected participant")
	}
	if people[0].UUID == "" || hasUnknownStaffSpeaker(call, people) {
		return errUnknownParticipants
	}
	return nil
}

// isNamedInCall reports whether email is a speaker, an invitee or the organizer
// of the call. It lets a requester without a Leexi user be part of a call, as
// Leexi names him only there; meeting_event also covers invitees who did not
// speak. attendees means invited, not present. is_user is not read, as such a
// requester is often marked external. Only ASCII emails match: strings.EqualFold
// folds U+212A (Kelvin) into "k".
func isNamedInCall(call map[string]json.RawMessage, email string) bool {
	if email == "" {
		return false
	}
	type address struct {
		Email        string `json:"email"`
		EmailAddress string `json:"email_address"`
	}
	var speakers []address
	_ = json.Unmarshal(call["speakers"], &speakers)
	var meeting struct {
		Organizer address   `json:"organizer"`
		Attendees []address `json:"attendees"`
	}
	_ = json.Unmarshal(call["meeting_event"], &meeting)
	named := []string{meeting.Organizer.Email}
	for _, s := range speakers {
		named = append(named, s.EmailAddress)
	}
	for _, a := range meeting.Attendees {
		named = append(named, a.Email)
	}
	for _, n := range named {
		if isASCII(n) && sameID(n, email) {
			return true
		}
	}
	return false
}

func isASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] > 0x7e {
			return false
		}
	}
	return true
}

// hasUnknownStaffSpeaker reports whether speakers is unreadable or names someone
// who is neither external (is_user false) nor one of people.
func hasUnknownStaffSpeaker(call map[string]json.RawMessage, people []participant) bool {
	raw, present := call["speakers"]
	if !present {
		return false
	}
	var speakers []struct {
		UUID   string `json:"uuid"`
		Email  string `json:"email_address"`
		IsUser *bool  `json:"is_user"`
	}
	if err := json.Unmarshal(raw, &speakers); err != nil || speakers == nil {
		return true
	}
	for _, s := range speakers {
		if s.IsUser != nil && !*s.IsUser {
			continue
		}
		if !slices.ContainsFunc(people, func(p participant) bool {
			return sameID(p.UUID, s.UUID) || sameID(p.Email, s.Email)
		}) {
			return true
		}
	}
	return false
}

// ── search_calls ─────────────────────────────────────────────────────────────

const searchCallsDescription = "Search and list calls/meetings from Leexi. Supports date range filtering, sorting, participant filtering, and pagination. When the response has a next_page field, get more results by calling again with page = next_page and the same other arguments, even if data is short or empty; next_page null means there are no more results."
const searchCallsInputSchema = `{
	"type": "object",
	"properties": {
		"from": {
			"type": "string",
			"description": "Start date filter (ISO 8601, e.g. 2026-04-01T00:00:00.000Z)"
		},
		"to": {
			"type": "string",
			"description": "End date filter (ISO 8601, e.g. 2026-04-03T23:59:59.000Z)"
		},
		"order": {
			"type": "string",
			"description": "Sort order for results",
			"enum": ["created_at desc", "created_at asc", "performed_at desc", "performed_at asc", "updated_at desc", "updated_at asc"],
			"default": "created_at desc"
		},
		"participating_user_uuid": {
			"type": "string",
			"description": "Filter by participating user UUID"
		},
		"with_simple_transcript": {
			"type": "boolean",
			"description": "Include transcript text in list results (default: false)",
			"default": false
		},
		"page": {
			"type": "integer",
			"description": "Page number for pagination (default: 1)",
			"default": 1
		},
		"items": {
			"type": "integer",
			"description": "Number of results per page (1-100, default: 10)",
			"default": 10
		}
	}
}`

func handleSearchCalls(ctx context.Context, clients *Clients, args map[string]any) (*mcp.CallToolResult, error) {
	from, _ := args["from"].(string)
	to, _ := args["to"].(string)
	order, _ := args["order"].(string)
	participantUUID, _ := args["participating_user_uuid"].(string)
	withTranscript := false
	if v, ok := args["with_simple_transcript"].(bool); ok {
		withTranscript = v
	}
	page := 1
	if v, ok := args["page"]; ok {
		if f, ok := v.(float64); ok {
			page = int(f)
		}
	}
	items := 10
	if v, ok := args["items"]; ok {
		if f, ok := v.(float64); ok {
			items = int(f)
		}
	}

	participantUUIDs, err := effectiveParticipantUUIDs(ctx, participantUUID)
	if err != nil {
		return errorResult(err.Error()), nil
	}

	if _, _, active := transport.ProtectionFromContext(ctx); active {
		// Leexi's limits: an out-of-range value would make a full page look short.
		page, items = max(page, 1), min(max(items, 1), 100)
		return searchVisibleCalls(ctx, clients, page, items, func(p int) (json.RawMessage, error) {
			return clients.Leexi.SearchCalls(ctx, from, to, order, participantUUIDs, withTranscript, p, items)
		})
	}

	data, err := clients.Leexi.SearchCalls(ctx, from, to, order, participantUUIDs, withTranscript, page, items)
	if err != nil {
		return nil, fmt.Errorf("SearchCalls: %w", err)
	}
	return rawJSONResult(data), nil
}

// ponytail: at most 5 extra Leexi pages per search; raise it if real searches come back short.
const maxRefillPages = 5

// searchVisibleCalls drops the protected calls from the requested page and
// refills it from the next Leexi pages. Pages are used whole, so that following
// next_page repeats and skips nothing. Leexi's totals are not returned: they
// count the hidden calls.
func searchVisibleCalls(ctx context.Context, clients *Clients, page, items int, fetchPage func(page int) (json.RawMessage, error)) (*mcp.CallToolResult, error) {
	if protected, _, _ := transport.ProtectionFromContext(ctx); len(protected) == 0 {
		return errorResult(errInvalidProtectedList.Error()), nil
	}

	kept := []map[string]json.RawMessage{}
	next := page
	more := true
	for more && len(kept) < items && next <= page+maxRefillPages {
		calls, err := decodeCallList(fetchPage(next))
		if err != nil {
			if next == page {
				return nil, fmt.Errorf("SearchCalls: %w", err)
			}
			// Keep what we have: the client meets the error when it asks for next_page.
			log.Printf("[tools] search_calls: refill stopped at page %d: %v", next, err)
			break
		}
		for _, call := range calls {
			if isCallVisible(ctx, clients, call) {
				kept = append(kept, call)
			}
		}
		more = len(calls) >= items
		next++
	}

	out := map[string]any{"data": kept, "page": page, "items": items, "next_page": nil}
	if more {
		out["next_page"] = next
	}
	result, err := json.Marshal(out)
	if err != nil {
		return nil, fmt.Errorf("encode search result: %w", err)
	}
	return rawJSONResult(result), nil
}

// decodeCallList returns the calls of a Leexi list response.
func decodeCallList(raw json.RawMessage, err error) ([]map[string]json.RawMessage, error) {
	if err != nil {
		return nil, err
	}
	var body struct {
		Data []map[string]json.RawMessage `json:"data"`
	}
	if err := json.Unmarshal(raw, &body); err != nil || body.Data == nil {
		return nil, errors.New("unexpected Leexi response: no list of calls in \"data\"")
	}
	return body.Data, nil
}

// isCallVisible applies checkCallProtected to a list item, or to the full call
// when the item does not name its participants or has no readable speakers list.
// An empty list needs no fetch: the full call has an empty list too. An item that
// already names a protected person and not the requester is dropped unfetched.
func isCallVisible(ctx context.Context, clients *Clients, call map[string]json.RawMessage) bool {
	people, ok := callParticipants(call)
	var speakers []json.RawMessage
	_ = json.Unmarshal(call["speakers"], &speakers)
	if !ok || people[0].UUID == "" || speakers == nil {
		// A complete list of people (owner readable too) that already settles it (§3 steps 2-3) needs no fetch.
		// Not with a requester email: only the full call's speakers can name him.
		if protected, requester, _ := transport.ProtectionFromContext(ctx); ok && people[0].UUID != "" && !isPartOf(people, requester) &&
			transport.RequesterEmailFromContext(ctx) == "" &&
			slices.ContainsFunc(protected, func(uuid string) bool { return isPartOf(people, uuid) }) {
			return false
		}
		var uuid string
		if err := json.Unmarshal(call["uuid"], &uuid); err != nil || uuid == "" {
			return false
		}
		data, err := clients.Leexi.GetCall(ctx, uuid)
		if err != nil {
			log.Printf("[tools] search_calls: call %s dropped, its participants could not be read: %v", uuid, err)
			return false
		}
		var full map[string]json.RawMessage
		if err := json.Unmarshal(data, &full); err != nil {
			return false
		}
		if inner, exists := full["data"]; exists {
			// On error full has no participants, so the check below refuses it.
			_ = json.Unmarshal(inner, &full)
		}
		call = full
	}
	return checkCallProtected(ctx, call) == nil
}

// ── get_call_transcript ──────────────────────────────────────────────────────

const getCallTranscriptDescription = "Get the full transcript of a call or meeting by UUID. Returns paragraph-level and word-level timestamped transcription with speaker attribution."
const getCallTranscriptInputSchema = `{
	"type": "object",
	"properties": {
		"call_uuid": {
			"type": "string",
			"description": "The unique identifier (UUID) of the call or meeting"
		}
	},
	"required": ["call_uuid"]
}`

func handleGetCallTranscript(ctx context.Context, clients *Clients, args map[string]any) (*mcp.CallToolResult, error) {
	callUUID, ok := args["call_uuid"].(string)
	if !ok || callUUID == "" {
		return errorResult("'call_uuid' parameter is required"), nil
	}

	data, err := clients.Leexi.GetCall(ctx, callUUID)
	if err != nil {
		return nil, fmt.Errorf("GetCall: %w", err)
	}

	// Extract transcript-related fields from the full call response.
	var full map[string]json.RawMessage
	if err := json.Unmarshal(data, &full); err != nil {
		// Not a call object: nobody can be identified, so both checks refuse it when active.
		if err := errors.Join(checkCallParticipantAllowed(ctx, nil), checkCallProtected(ctx, nil)); err != nil {
			return errorResult(err.Error()), nil
		}
		return rawJSONResult(data), nil
	}

	// Unwrap the "data" envelope if present.
	if inner, exists := full["data"]; exists {
		if err := json.Unmarshal(inner, &full); err == nil {
			// full now contains the actual call fields
		}
	}

	// Enforce participant-based scope: if the request context declares a
	// restricted set, reject calls whose participants are outside it.
	if err := checkCallParticipantAllowed(ctx, full); err != nil {
		return errorResult(err.Error()), nil
	}
	if err := checkCallProtected(ctx, full); err != nil {
		return errorResult(err.Error()), nil
	}

	transcript := map[string]json.RawMessage{}
	for _, key := range []string{"uuid", "title", "transcript", "simple_transcript", "call_topics", "speakers", "duration"} {
		if v, exists := full[key]; exists {
			transcript[key] = v
		}
	}

	result, err := json.MarshalIndent(transcript, "", "  ")
	if err != nil {
		return rawJSONResult(data), nil
	}
	return textResult(string(result)), nil
}

// ── get_call_summary ─────────────────────────────────────────────────────────

const getCallSummaryDescription = "Get the AI-generated summary of a call or meeting by UUID. Includes AI prompts/completions, chapters, and key topics."
const getCallSummaryInputSchema = `{
	"type": "object",
	"properties": {
		"call_uuid": {
			"type": "string",
			"description": "The unique identifier (UUID) of the call or meeting"
		}
	},
	"required": ["call_uuid"]
}`

func handleGetCallSummary(ctx context.Context, clients *Clients, args map[string]any) (*mcp.CallToolResult, error) {
	callUUID, ok := args["call_uuid"].(string)
	if !ok || callUUID == "" {
		return errorResult("'call_uuid' parameter is required"), nil
	}

	data, err := clients.Leexi.GetCall(ctx, callUUID)
	if err != nil {
		return nil, fmt.Errorf("GetCall: %w", err)
	}

	// Extract summary-related fields from the full call response.
	var full map[string]json.RawMessage
	if err := json.Unmarshal(data, &full); err != nil {
		// Not a call object: nobody can be identified, so both checks refuse it when active.
		if err := errors.Join(checkCallParticipantAllowed(ctx, nil), checkCallProtected(ctx, nil)); err != nil {
			return errorResult(err.Error()), nil
		}
		return rawJSONResult(data), nil
	}

	// Unwrap the "data" envelope if present.
	if inner, exists := full["data"]; exists {
		if err := json.Unmarshal(inner, &full); err == nil {
			// full now contains the actual call fields
		}
	}

	// Enforce participant-based scope before returning anything.
	if err := checkCallParticipantAllowed(ctx, full); err != nil {
		return errorResult(err.Error()), nil
	}
	if err := checkCallProtected(ctx, full); err != nil {
		return errorResult(err.Error()), nil
	}

	summary := map[string]json.RawMessage{}
	for _, key := range []string{"uuid", "title", "prompts", "chapters", "call_topics", "duration", "performed_at", "speakers"} {
		if v, exists := full[key]; exists {
			summary[key] = v
		}
	}

	result, err := json.MarshalIndent(summary, "", "  ")
	if err != nil {
		return rawJSONResult(data), nil
	}
	return textResult(string(result)), nil
}
