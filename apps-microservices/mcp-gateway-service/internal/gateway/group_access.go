package gateway

import (
	"fmt"
	"slices"
	"strings"

	"mcp-gateway/internal/accountdir"
	"mcp-gateway/internal/db"
)

// levelsByRestriction: when groups of the same rank disagree, the first one wins.
var levelsByRestriction = []string{db.AccessLevelDeny, db.AccessLevelSelf, db.AccessLevelTeam, db.AccessLevelAll}

// groupLevelRows abstracts repository.ServerGroupLevelRepo.
type groupLevelRows interface {
	ListByServer(serverID string) ([]db.ServerGroupLevel, error)
}

// groupDirectory abstracts accountdir.Client. An error means "unknown", never
// "no groups".
type groupDirectory interface {
	Groups() ([]accountdir.Group, error)
}

// GroupAccess applies the order of the account-service groups on a server (spec
// 2026-12-15-leexi-account-groups-design.md, section 3): the highest group of a
// person gives their level, and the calls of people in a higher group are hidden
// from them. Every doubt is an error, and the callers refuse on an error.
type GroupAccess struct {
	levels AccessLevelLookup
	rows   groupLevelRows
	dir    groupDirectory
}

var _ AccessLevelLookup = (*GroupAccess)(nil)

// NewGroupAccess wraps levels, the individual rows, which win over the groups.
func NewGroupAccess(levels AccessLevelLookup, rows groupLevelRows, dir groupDirectory) *GroupAccess {
	return &GroupAccess{levels: levels, rows: rows, dir: dir}
}

// Level returns the individual level of email on serverID, else the level of
// their highest group. found=false leaves the decision to the caller's usual
// rule (grant, Leexi account, role).
func (a *GroupAccess) Level(serverID, email string) (string, bool, error) {
	level, found, err := a.levels.Level(serverID, email)
	if err != nil || found {
		return level, found, err
	}
	people, _, err := a.rankedPeople(serverID)
	if err != nil {
		return "", false, err
	}
	row, found := findPerson(people, email)
	return row.Level, found, nil
}

// HigherMembers returns the people whose own highest rank is strictly above the
// one of email. Somebody without a configured group is below every rank.
// configured=false means that serverID has no group order: nothing to hide.
func (a *GroupAccess) HigherMembers(serverID, email string) (emails []string, configured bool, err error) {
	people, configured, err := a.rankedPeople(serverID)
	if err != nil || !configured {
		return nil, configured, err
	}
	requester, ranked := findPerson(people, email)
	for member, row := range people {
		if !ranked || row.Rank < requester.Rank {
			emails = append(emails, member)
		}
	}
	return emails, true, nil
}

// rankedPeople maps each member of a configured group to the row of their
// highest group. The rows are read first: Level runs for every server on every
// tools/list, and a server without rows must not depend on account-service.
func (a *GroupAccess) rankedPeople(serverID string) (people map[string]db.ServerGroupLevel, configured bool, err error) {
	rows, err := a.rows.ListByServer(serverID)
	if err != nil {
		return nil, false, fmt.Errorf("read the group order: %w", err)
	}
	if len(rows) == 0 {
		return nil, false, nil
	}
	groups, err := a.dir.Groups()
	if err != nil {
		return nil, true, fmt.Errorf("read the account-service groups: %w", err)
	}
	people = make(map[string]db.ServerGroupLevel)
	for _, row := range rows {
		if row.Rank < 1 || !db.ValidAccessLevel(row.Level) {
			return nil, true, fmt.Errorf("group %s has an invalid rank %d or level %q", row.GroupID, row.Rank, row.Level)
		}
		exists := false
		for _, group := range groups {
			if group.ID != row.GroupID {
				continue
			}
			exists = true
			for _, member := range group.Members {
				if best, ok := people[member]; !ok || outranks(row, best) {
					people[member] = row
				}
			}
		}
		if !exists {
			return nil, true, fmt.Errorf("configured group %s is not in account-service", row.GroupID)
		}
	}
	return people, true, nil
}

// outranks reports whether row decides over best for a member of both groups.
func outranks(row, best db.ServerGroupLevel) bool {
	if row.Rank != best.Rank {
		return row.Rank < best.Rank
	}
	return slices.Index(levelsByRestriction, row.Level) < slices.Index(levelsByRestriction, best.Level)
}

// findPerson matches email in Go, not in SQL: MySQL's collation folds accents
// and control characters. The ASCII check comes before strings.ToLower, which
// maps some non-ASCII letters to ASCII ones (U+0130 to "i").
func findPerson(people map[string]db.ServerGroupLevel, email string) (db.ServerGroupLevel, bool) {
	if !asciiEmailRe.MatchString(email) {
		return db.ServerGroupLevel{}, false
	}
	row, ok := people[strings.ToLower(email)]
	return row, ok
}
