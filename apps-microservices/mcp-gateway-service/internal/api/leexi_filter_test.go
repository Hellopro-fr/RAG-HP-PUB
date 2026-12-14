package api

import (
	"context"
	"testing"
)

// TestResolveLeexiFilterForCreate_NoneMode locks in the unrestricted-mode
// contract: a nil filter (or an explicit "none" mode) returns mode="none"
// with no UUID columns and no error. This protects the existing modes from
// regression as new modes (e.g. "self") are added to the validator.
func TestResolveLeexiFilterForCreate_NoneMode(t *testing.T) {
	mode, users, teams, err := resolveLeexiFilterForCreate(context.Background(), nil, nil, "", false)
	if err != nil {
		t.Fatalf("unexpected error for nil filter: %v", err)
	}
	if mode != LeexiFilterModeNone {
		t.Fatalf("expected mode=none for nil filter, got %q", mode)
	}
	if users != nil || teams != nil {
		t.Fatalf("expected nil UUID columns for none mode, got users=%v teams=%v", users, teams)
	}

	dto := &LeexiFilterDTO{Mode: LeexiFilterModeNone}
	mode, users, teams, err = resolveLeexiFilterForCreate(context.Background(), nil, dto, "", false)
	if err != nil {
		t.Fatalf("unexpected error for explicit none: %v", err)
	}
	if mode != LeexiFilterModeNone {
		t.Fatalf("expected mode=none, got %q", mode)
	}
	if users != nil || teams != nil {
		t.Fatalf("expected nil UUID columns for none mode, got users=%v teams=%v", users, teams)
	}
}

func TestResolveLeexiFilterForCreate_InvalidMode(t *testing.T) {
	dto := &LeexiFilterDTO{Mode: "bogus"}
	_, _, _, err := resolveLeexiFilterForCreate(context.Background(), nil, dto, "", false)
	if err == nil {
		t.Fatalf("expected error for invalid mode, got nil")
	}
}

func TestCapLeexiFilter(t *testing.T) {
	const own, other = "team-own", "team-other"
	type input struct {
		name      string
		mode      string
		teams     []string
		forOAuth2 bool
	}
	inputs := []input{
		{"none", LeexiFilterModeNone, nil, false},
		{"empty mode", "", nil, false},
		{"users", LeexiFilterModeUsers, nil, false},
		{"teams own", LeexiFilterModeTeams, []string{own}, false},
		{"teams other", LeexiFilterModeTeams, []string{other}, false},
		{"teams own+other", LeexiFilterModeTeams, []string{own, other}, false},
		{"creator", LeexiFilterModeCreator, nil, false},
		{"self oauth2", LeexiFilterModeSelf, nil, true},
		{"self token", LeexiFilterModeSelf, nil, false},
	}
	allowed := map[string]map[string]bool{
		"all":  {"none": true, "empty mode": true, "users": true, "teams own": true, "teams other": true, "teams own+other": true, "creator": true, "self oauth2": true, "self token": true},
		"team": {"teams own": true, "creator": true, "self oauth2": true},
		"self": {"creator": true, "self oauth2": true},
		"deny": {},
	}
	for level, ok := range allowed {
		for _, in := range inputs {
			err := capLeexiFilter(level, in.mode, in.teams, own, in.forOAuth2)
			if ok[in.name] && err != nil {
				t.Errorf("level=%s mode=%s: unexpected refusal: %v", level, in.name, err)
			}
			if !ok[in.name] {
				want := "leexi filter exceeds your Leexi access level (" + level + ")"
				if err == nil || err.Error() != want {
					t.Errorf("level=%s mode=%s: err = %v, want %q", level, in.name, err, want)
				}
			}
		}
	}

	// A creator with no Leexi team never matches a teams filter, even [""].
	if err := capLeexiFilter("team", LeexiFilterModeTeams, []string{""}, "", false); err == nil {
		t.Error("team level with no creator team accepted teams [\"\"]")
	}
}
