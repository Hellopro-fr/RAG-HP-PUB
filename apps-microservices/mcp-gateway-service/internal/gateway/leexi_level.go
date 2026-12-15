package gateway

import (
	"context"
	"errors"
	"log"
	"maps"
	"regexp"
	"slices"
	"strings"

	"mcp-gateway/internal/db"
	"mcp-gateway/internal/leexiadmin"
	"mcp-gateway/internal/scopetoken"
)

// leexiDenyAll is the X-Leexi-Allowed-Participants value mcp-leexi-service
// reads as "no participant allowed".
const leexiDenyAll = "00000000-0000-0000-0000-000000000000"

// AccessLevelLookup abstracts repository.ServerAccessLevelRepo: (level, true,
// nil) for a server_access_levels row, ("", false, nil) for no row, an error
// otherwise.
type AccessLevelLookup interface {
	Level(serverID, email string) (string, bool, error)
}

// SetAccessLevels wires the per-user access level lookup. nil = no row for
// anybody.
func (sg *ScopedGateway) SetAccessLevels(l AccessLevelLookup) {
	sg.accessLevels = l
}

// EffectiveLeexiLevel returns the Leexi level of email on serverID (spec 4.1):
// non-printable-ASCII email → deny before any lookup (MySQL folds accents, so
// a look-alike would inherit another person's row or grant); lookup error →
// deny; a level row → its level; a server_authorizations grant
// → all; a Leexi user with this email → self; otherwise deny. Every failure
// resolves to deny.
func (sg *ScopedGateway) EffectiveLeexiLevel(ctx context.Context, email, serverID string) string {
	if !asciiEmailRe.MatchString(email) {
		return db.AccessLevelDeny
	}
	if sg.accessLevels != nil {
		level, found, err := sg.accessLevels.Level(serverID, email)
		if err != nil {
			log.Printf("[scoped] leexi level lookup failed for backend %s: %v — level=deny", serverID, err)
			return db.AccessLevelDeny
		}
		if found {
			if !db.ValidAccessLevel(level) {
				log.Printf("[scoped] leexi level row on backend %s has unknown level %q — level=deny", serverID, level)
				return db.AccessLevelDeny
			}
			return level
		}
	}
	if sg.serverAuth != nil && sg.serverAuth.IsAuthorized(serverID, email) {
		return db.AccessLevelAll
	}
	if sg.findLeexiUser(ctx, email) != nil {
		return db.AccessLevelSelf
	}
	return db.AccessLevelDeny
}

// injectLeexiHeader writes X-Leexi-Allowed-Participants for a call to the
// Leexi backend serverID. With an end-user email the header comes only from
// the effective level (spec 4.2) and the token/client filter is not read.
// Without one (scope tokens, client_credentials) the token filter applies.
func (sg *ScopedGateway) injectLeexiHeader(ctx context.Context, headers map[string]string, serverID string) {
	if email, ok := scopetoken.EndUserEmailFromContext(ctx); ok {
		sg.injectLeexiLevelHeader(ctx, headers, email, serverID)
		return
	}
	filter, ok := scopetoken.LeexiFilterFromContext(ctx)
	if !ok || filter == nil {
		return
	}
	participants := make([]string, 0)
	for _, p := range sg.resolveLeexiParticipants(ctx, filter) {
		if p != "" { // an empty header value means "unrestricted" downstream
			participants = append(participants, p)
		}
	}
	// A static auth header of the backend row must not compete with this value.
	deleteHeader(headers, LeexiAllowedParticipantsHeader)
	if len(participants) == 0 {
		log.Printf("[scoped] leexi filter mode=%q resolved to empty allow-list — sending deny sentinel", filter.Mode)
		headers[LeexiAllowedParticipantsHeader] = leexiDenyAll
		return
	}
	headers[LeexiAllowedParticipantsHeader] = strings.Join(participants, ",")
}

func (sg *ScopedGateway) injectLeexiLevelHeader(ctx context.Context, headers map[string]string, email, serverID string) {
	level := sg.EffectiveLeexiLevel(ctx, email, serverID)
	if level == db.AccessLevelAll {
		log.Printf("[scoped] leexi level=all backend=%s — no participant header", serverID)
		return
	}
	participants := sg.leexiLevelParticipants(ctx, level, email)
	deleteHeader(headers, LeexiAllowedParticipantsHeader)
	if len(participants) == 0 {
		log.Printf("[scoped] leexi level=%s backend=%s — sending deny sentinel", level, serverID)
		headers[LeexiAllowedParticipantsHeader] = leexiDenyAll
		return
	}
	headers[LeexiAllowedParticipantsHeader] = strings.Join(participants, ",")
}

// leexiLevelParticipants maps a self/team level to the participant UUIDs.
// nil means deny (level deny, no Leexi user, team lookup error or empty team).
// Empty UUIDs are dropped: an empty header value means "unrestricted" to
// mcp-leexi-service.
func (sg *ScopedGateway) leexiLevelParticipants(ctx context.Context, level, email string) []string {
	if level != db.AccessLevelSelf && level != db.AccessLevelTeam {
		return nil
	}
	user := sg.findLeexiUser(ctx, email)
	if user == nil {
		return nil
	}
	if level == db.AccessLevelSelf || user.TeamUUID == "" {
		return []string{user.UUID}
	}
	members, err := sg.leexiAdmin.ResolveTeamMembers(ctx, []string{user.TeamUUID})
	if err != nil {
		log.Printf("[scoped] leexi level=team: resolve team members: %v", err)
		return nil
	}
	out := make([]string, 0, len(members))
	for _, m := range members {
		if m != "" {
			out = append(out, m)
		}
	}
	return out
}

// findLeexiUser returns the Leexi user for email, or nil when the client is
// not configured, the lookup fails, nobody matches or the match has no UUID
// (an empty UUID would become an "unrestricted" empty header). leexiadmin caches the
// user list, so calling it twice per request costs one HTTP fetch at most.
func (sg *ScopedGateway) findLeexiUser(ctx context.Context, email string) *leexiadmin.User {
	if sg.leexiAdmin == nil || !sg.leexiAdmin.Enabled() {
		return nil
	}
	user, err := sg.leexiAdmin.FindUserByEmail(ctx, email)
	if err != nil || user.UUID == "" {
		return nil
	}
	return user
}

// ProtectedGroupLookup has no implementation wired in app.go: F3 rework TODO 3
// replaces it with the account-service groups. Members returns
// lower-cased emails and an error for an unknown group.
type ProtectedGroupLookup interface {
	ProtectedGroup(serverID string) (string, bool, error)
	Members(groupID string) ([]string, error)
}

var asciiEmailRe = regexp.MustCompile(`^[!-~]+$`)

// leexiUUIDRe mirrors uuidRe in mcp-leexi-service (internal/transport/scope.go),
// which refuses every call when one protected UUID does not match it.
var leexiUUIDRe = regexp.MustCompile(`^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$`)

// injectLeexiProtection adds the protected-group headers (F3 spec 3-4) after
// injectLeexiHeader, whatever that one decided. On any error the deny sentinel
// replaces every Leexi header.
func (sg *ScopedGateway) injectLeexiProtection(ctx context.Context, headers map[string]string, serverID string) {
	// Static auth headers of the backend row must not fake these two.
	deleteHeader(headers, LeexiProtectedParticipantsHeader)
	deleteHeader(headers, LeexiRequesterUUIDHeader)

	protected, requester, err := sg.leexiProtection(ctx, serverID)
	if err != nil {
		log.Printf("[scoped] leexi protected group backend=%s: %v — sending deny sentinel", serverID, err)
		deleteHeader(headers, LeexiAllowedParticipantsHeader)
		headers[LeexiAllowedParticipantsHeader] = leexiDenyAll
		return
	}
	if len(protected) == 0 {
		return
	}
	headers[LeexiProtectedParticipantsHeader] = strings.Join(protected, ",")
	if requester != "" {
		headers[LeexiRequesterUUIDHeader] = requester
	}
}

// deleteHeader removes name from headers in any letter case.
func deleteHeader(headers map[string]string, name string) {
	maps.DeleteFunc(headers, func(k, _ string) bool { return strings.EqualFold(k, name) })
}

// leexiProtection returns the Leexi UUIDs of serverID's protected group and the
// requester's own UUID ("" = none). An empty list means nothing to protect: no
// group, requester in the group, or no member with a Leexi user. The caller
// must deny on error.
func (sg *ScopedGateway) leexiProtection(ctx context.Context, serverID string) (protected []string, requester string, err error) {
	if sg.userGroups == nil {
		return nil, "", nil
	}
	groupID, found, err := sg.userGroups.ProtectedGroup(serverID)
	if err != nil || !found {
		return nil, "", err
	}
	email, ok := scopetoken.EndUserEmailFromContext(ctx)
	if !ok {
		email, ok = scopetoken.CreatorEmailFromContext(ctx)
	}
	if !ok {
		return nil, "", errors.New("no requester email")
	}
	// strings.ToLower maps some non-ASCII letters to ASCII ones (U+0130 to "i"),
	// so a non-ASCII email matches neither a member nor a Leexi user.
	ascii := asciiEmailRe.MatchString(email)
	email = strings.ToLower(email)
	members, err := sg.userGroups.Members(groupID)
	if err != nil {
		return nil, "", err
	}
	// Matched here, not in SQL: MySQL's collation folds accents and control
	// characters, so a query would accept look-alike emails.
	if ascii && slices.Contains(members, email) {
		return nil, "", nil
	}

	// Not FindUserByEmail: its error does not tell "no such user" from an outage.
	users, err := sg.leexiAdmin.ListUsers(ctx, false)
	if err != nil {
		return nil, "", err
	}
	if len(users) == 0 {
		return nil, "", errors.New("empty Leexi user list")
	}
	resolved := make(map[string]bool, len(members))
	for _, u := range users {
		userEmail := strings.ToLower(u.Email)
		valid := leexiUUIDRe.MatchString(u.UUID)
		if requester == "" && ascii && valid && userEmail == email {
			requester = u.UUID
		}
		if u.UUID == "" || !slices.Contains(members, userEmail) {
			continue
		}
		if !valid {
			return nil, "", errors.New("a protected-group member has a malformed Leexi UUID")
		}
		protected = append(protected, u.UUID)
		resolved[userEmail] = true
	}
	if n := len(members) - len(resolved); n > 0 {
		log.Printf("[scoped] leexi backend=%s: %d protected-group member(s) without a Leexi user are not protected", serverID, n)
	}
	return protected, requester, nil
}
