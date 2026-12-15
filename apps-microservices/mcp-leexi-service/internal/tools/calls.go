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

// checkCallParticipantAllowed verifies that at least one of the allowed
// participant UUIDs appears in the call's participants/speakers list. Falls
// back to checking owner_uuid when participant data is unavailable.
// Denies access when the gateway declared a restricted scope and no match is found.
func checkCallParticipantAllowed(ctx context.Context, call map[string]json.RawMessage) error {
	allowed, restricted := transport.AllowedParticipantsFromContext(ctx)
	if !restricted {
		return nil
	}
	if len(allowed) == 0 {
		return fmt.Errorf("access denied: token scope grants access to no Leexi participants")
	}

	allowedSet := make(map[string]struct{}, len(allowed))
	for _, a := range allowed {
		allowedSet[a] = struct{}{}
	}

	// Try speakers[].uuid first (most reliable participant data).
	if uuids := extractSpeakerUUIDs(call); len(uuids) > 0 {
		for _, u := range uuids {
			if _, ok := allowedSet[u]; ok {
				return nil
			}
		}
		return fmt.Errorf("none of the call participants are permitted by the current token scope")
	}

	// Fallback: check owner_uuid (the owner is always a participant).
	ownerUUID := extractOwnerUUID(call)
	if ownerUUID != "" {
		if _, ok := allowedSet[ownerUUID]; ok {
			return nil
		}
		return fmt.Errorf("call participant/owner %q is not permitted by the current token scope", ownerUUID)
	}

	// Neither speakers nor owner could be determined — fail closed.
	return fmt.Errorf("call participants could not be determined; access denied by token scope")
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
// (zero UUID when it cannot be read), then participating_users. ok is false, and
// only the owner is returned, when participating_users cannot be read in full.
// speakers is not used: Leexi gives the same person another uuid there.
func callParticipants(call map[string]json.RawMessage) (people []participant, ok bool) {
	var owner participant
	_ = json.Unmarshal(call["owner"], &owner)
	people = []participant{owner}

	var users []participant
	if err := json.Unmarshal(call["participating_users"], &users); err != nil || users == nil {
		return people, false
	}
	for _, u := range users {
		if u.UUID == "" {
			return people, false
		}
	}
	return append(people, users...), true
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
	isPartOfCall := func(uuid string) bool {
		return slices.ContainsFunc(people, func(p participant) bool { return sameID(p.UUID, uuid) })
	}
	if isPartOfCall(requester) {
		return nil
	}
	if slices.ContainsFunc(protected, isPartOfCall) {
		return errors.New("call involves a protected participant")
	}
	if people[0].UUID == "" || hasUnknownStaffSpeaker(call, people) {
		return errUnknownParticipants
	}
	return nil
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

// extractSpeakerUUIDs returns the UUIDs from the call's "speakers" array.
// Tolerates both {uuid: "..."} objects and plain string entries.
func extractSpeakerUUIDs(call map[string]json.RawMessage) []string {
	raw, ok := call["speakers"]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	// Try array of objects with uuid field.
	var speakers []struct {
		UUID string `json:"uuid"`
	}
	if json.Unmarshal(raw, &speakers) == nil {
		uuids := make([]string, 0, len(speakers))
		for _, s := range speakers {
			if s.UUID != "" {
				uuids = append(uuids, s.UUID)
			}
		}
		if len(uuids) > 0 {
			return uuids
		}
	}
	return nil
}

// extractOwnerUUID tolerates the common shapes Leexi uses to expose the
// owning user on a call payload: top-level "owner_uuid", nested
// {"owner":{"uuid":…}}, or nested {"user":{"uuid":…}}.
func extractOwnerUUID(call map[string]json.RawMessage) string {
	if raw, ok := call["owner_uuid"]; ok {
		var s string
		if json.Unmarshal(raw, &s) == nil && s != "" {
			return s
		}
	}
	for _, key := range []string{"owner", "user"} {
		if raw, ok := call[key]; ok && len(raw) > 0 && string(raw) != "null" {
			var nested struct {
				UUID string `json:"uuid"`
			}
			if json.Unmarshal(raw, &nested) == nil && nested.UUID != "" {
				return nested.UUID
			}
		}
	}
	return ""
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
// when the item does not name its participants or its speakers.
func isCallVisible(ctx context.Context, clients *Clients, call map[string]json.RawMessage) bool {
	people, ok := callParticipants(call)
	var speakers []json.RawMessage
	_ = json.Unmarshal(call["speakers"], &speakers)
	if !ok || people[0].UUID == "" || len(speakers) == 0 {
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
		if err := checkCallProtected(ctx, nil); err != nil {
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
		if err := checkCallProtected(ctx, nil); err != nil {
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
