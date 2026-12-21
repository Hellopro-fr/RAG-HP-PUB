package transport

import (
	"context"
	"net/http"
	"regexp"
	"strings"
)

// AllowedParticipantsHeader is the HTTP header the gateway sets to restrict a
// request to a specific set of Leexi participant UUIDs. When absent the service
// runs unrestricted (preserving current behaviour for direct callers).
//
// A non-empty header that parsed to zero valid UUIDs is treated as "deny-all"
// (not "unrestricted") — the gateway relies on this to signal an empty scope
// safely without ambiguity.
const AllowedParticipantsHeader = "X-Leexi-Allowed-Participants"

// Protected-group headers set by the gateway. ProtectedParticipantsHeader lists
// the Leexi users whose calls are hidden, except the calls that the user of
// RequesterUUIDHeader is part of too. An absent protected list means no protection.
const (
	ProtectedParticipantsHeader = "X-Leexi-Protected-Participants"
	RequesterUUIDHeader         = "X-Leexi-Requester-UUID"
	// RequesterEmailHeader lets a requester without a Leexi user be part of a
	// call as a speaker. Read only together with ProtectedParticipantsHeader.
	RequesterEmailHeader = "X-Leexi-Requester-Email"
)

var asciiEmailRe = regexp.MustCompile(`^[!-~]+@[!-~]+$`)

var uuidRe = regexp.MustCompile(`^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$`)

// ctxKey is an unexported type for context keys defined in this package so
// collisions with keys defined elsewhere are impossible.
type ctxKey int

const (
	allowedParticipantsKey ctxKey = iota
	restrictedKey
	protectionKey
	requesterEmailKey
)

type protection struct {
	protected []string
	requester string
}

// WithProtection attaches an active protection to ctx. An empty protected list
// means the gateway sent an unusable list: callers must refuse every call.
func WithProtection(ctx context.Context, protected []string, requester string) context.Context {
	return context.WithValue(ctx, protectionKey, protection{protected, requester})
}

// ProtectionFromContext returns the protected UUIDs and the requester's UUID
// (empty when unknown or ambiguous). active is false when no protection was declared. Active
// with an empty list means "refuse every call", like AllowedParticipantsFromContext.
func ProtectionFromContext(ctx context.Context) (protected []string, requester string, active bool) {
	p, active := ctx.Value(protectionKey).(protection)
	return p.protected, p.requester, active
}

// WithRequesterEmail attaches the requester's lower-cased ASCII email.
func WithRequesterEmail(ctx context.Context, email string) context.Context {
	return context.WithValue(ctx, requesterEmailKey, email)
}

// RequesterEmailFromContext returns the requester's email, "" when unknown.
func RequesterEmailFromContext(ctx context.Context) string {
	email, _ := ctx.Value(requesterEmailKey).(string)
	return email
}

// withAllowedParticipants embeds the parsed allowed-participants slice in the
// context. The "restricted" flag is stored separately so a deny-all scope
// (non-empty header that parsed to no valid UUIDs) can be distinguished from
// an absent header.
func withAllowedParticipants(ctx context.Context, participants []string, restricted bool) context.Context {
	if !restricted {
		return ctx
	}
	ctx = context.WithValue(ctx, restrictedKey, true)
	if len(participants) > 0 {
		ctx = context.WithValue(ctx, allowedParticipantsKey, participants)
	}
	return ctx
}

// AllowedParticipantsFromContext returns the allowed participant UUIDs attached
// to ctx by the transport layer. The second return value is false when no
// restriction was declared (unrestricted access). A true value with an empty
// slice means "deny all" (the scope was declared but contained no valid UUIDs).
func AllowedParticipantsFromContext(ctx context.Context) ([]string, bool) {
	if restricted, _ := ctx.Value(restrictedKey).(bool); !restricted {
		return nil, false
	}
	v, _ := ctx.Value(allowedParticipantsKey).([]string)
	return v, true
}

// parseAllowedParticipantsHeader splits a comma-separated list, trims
// whitespace, and discards empty entries.
func parseAllowedParticipantsHeader(h string) []string {
	if h == "" {
		return nil
	}
	parts := strings.Split(h, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		p = strings.TrimSpace(p)
		if p != "" {
			out = append(out, p)
		}
	}
	return out
}

// parseProtectedParticipantsHeader returns an empty list when any entry is not a
// UUID. A bad entry in an allow-list only denies more; here it would match
// nobody and silently expose that person's calls.
func parseProtectedParticipantsHeader(h string) []string {
	uuids := parseAllowedParticipantsHeader(h)
	for _, u := range uuids {
		if !uuidRe.MatchString(u) {
			return nil
		}
	}
	return uuids
}

// enrichRequestContext reads the allowed-participants and protected-group
// headers from r and returns a new context carrying them. Safe to call on every
// transport entry point.
// When the header is absent the context is returned unchanged (unrestricted).
// When the header is present (even if it parsed to zero valid UUIDs) the
// context is flagged as restricted — preserving fail-closed semantics.
func enrichRequestContext(r *http.Request) context.Context {
	ctx := r.Context()
	// Repeated headers are joined, so that no protected user is missed.
	if raw := strings.Join(r.Header.Values(ProtectedParticipantsHeader), ","); raw != "" {
		requester := ""
		if ids := parseAllowedParticipantsHeader(strings.Join(r.Header.Values(RequesterUUIDHeader), ",")); len(ids) == 1 {
			requester = ids[0]
		}
		ctx = WithProtection(ctx, parseProtectedParticipantsHeader(raw), requester)
		// One value only, as for the requester UUID: two requesters mean none.
		if v := r.Header.Values(RequesterEmailHeader); len(v) == 1 {
			if e := strings.TrimSpace(v[0]); asciiEmailRe.MatchString(e) && !strings.Contains(e, ",") {
				ctx = WithRequesterEmail(ctx, strings.ToLower(e))
			}
		}
	}
	raw := r.Header.Get(AllowedParticipantsHeader)
	if raw == "" {
		return ctx
	}
	participants := parseAllowedParticipantsHeader(raw)
	return withAllowedParticipants(ctx, participants, true)
}

// WithAllowedParticipantsForTest is exported so tests in sibling packages can
// build a scoped context without constructing an *http.Request.
func WithAllowedParticipantsForTest(ctx context.Context, participants []string, restricted bool) context.Context {
	return withAllowedParticipants(ctx, participants, restricted)
}
