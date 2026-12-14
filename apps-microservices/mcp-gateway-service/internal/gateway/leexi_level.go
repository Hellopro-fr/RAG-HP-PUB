package gateway

import (
	"context"
	"log"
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
// lookup error → deny; a level row → its level; a server_authorizations grant
// → all; a Leexi user with this email → self; otherwise deny. Every failure
// resolves to deny.
func (sg *ScopedGateway) EffectiveLeexiLevel(ctx context.Context, email, serverID string) string {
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
