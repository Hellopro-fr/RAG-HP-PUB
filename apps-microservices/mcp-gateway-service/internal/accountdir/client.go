// Package accountdir reads the account-service groups from
// GET {ACCOUNT_INTERNAL_URL}/internal/directory. The gateway uses it to know
// who is in which group. An error must never look like "no groups": callers
// refuse the Leexi calls when Groups returns one.
package accountdir

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"strings"
	"sync"
	"time"
)

// Time limits are constants on purpose: nobody needs to tune them.
const (
	httpTimeout = 5 * time.Second
	freshFor    = 60 * time.Second // a copy this young is served without a fetch
	staleLimit  = 10 * time.Minute // on fetch errors, a copy this young is still served
	retryWait   = 10 * time.Second // after a failed fetch, no new try before this
	maxBody     = 5 << 20
)

// Group is an account-service group. Members are lower-cased printable-ASCII emails.
type Group struct {
	ID      string
	Name    string
	Members []string
}

// Client is safe for concurrent use. The mutex is held during a fetch, so
// concurrent callers wait for the one fetch in progress instead of starting more.
// ponytail: callers wait up to 5 s for that fetch; upgrade path = serve the
// copy while one goroutine refreshes.
type Client struct {
	baseURL string
	token   string
	http    *http.Client
	now     func() time.Time // injectable for tests

	mu        sync.Mutex
	groups    []Group
	fetchedAt time.Time
	nextTry   time.Time
	lastErr   error
}

// New returns a client. An empty baseURL or token is reported by Groups, not here.
func New(baseURL, token string) *Client {
	return &Client{
		baseURL: strings.TrimRight(baseURL, "/"),
		token:   token,
		// A redirect would carry X-Admin-Token to another host: a 3xx is an error.
		http: &http.Client{
			Timeout:       httpTimeout,
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
		now: time.Now,
	}
}

// Groups returns the groups, from the cache when fresh. When a refresh fails,
// the last copy is served until it is staleLimit old, then the error is returned.
// The result is a copy: the caller may change it.
func (c *Client) Groups() ([]Group, error) {
	if c == nil || c.baseURL == "" || c.token == "" {
		return nil, errors.New("accountdir: ACCOUNT_INTERNAL_URL and ACCOUNT_INTERNAL_TOKEN must both be set")
	}
	c.mu.Lock()
	defer c.mu.Unlock()

	now := c.now()
	if c.groups != nil && now.Sub(c.fetchedAt) < freshFor {
		return clone(c.groups), nil
	}
	if now.Before(c.nextTry) {
		return c.fallback(now, c.lastErr)
	}
	groups, err := c.fetch()
	if err != nil {
		// The wait counts from the failure: the fetch may have taken up to 5 s.
		failedAt := c.now()
		c.nextTry, c.lastErr = failedAt.Add(retryWait), err
		if c.groups != nil {
			log.Printf("[accountdir] refresh failed, copy is %s old: %v", failedAt.Sub(c.fetchedAt).Round(time.Second), err)
		}
		return c.fallback(failedAt, err)
	}
	c.groups, c.fetchedAt, c.lastErr = groups, now, nil
	return clone(groups), nil
}

// fallback serves the last copy while it is young enough, else the error.
func (c *Client) fallback(now time.Time, err error) ([]Group, error) {
	if c.groups != nil && now.Sub(c.fetchedAt) < staleLimit {
		return clone(c.groups), nil
	}
	return nil, err
}

func (c *Client) fetch() ([]Group, error) {
	req, err := http.NewRequest(http.MethodGet, c.baseURL+"/internal/directory", nil)
	if err != nil {
		return nil, fmt.Errorf("accountdir: build request: %w", err)
	}
	req.Header.Set("X-Admin-Token", c.token)
	req.Header.Set("Accept", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("accountdir: fetch directory: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("accountdir: directory returned HTTP %d", resp.StatusCode) // no body: it may hold emails
	}

	// Pointers tell a missing or null key from an empty one.
	var payload struct {
		Groups *[]struct {
			ID      string    `json:"id"`
			Name    string    `json:"name"`
			Members *[]string `json:"members"`
		} `json:"groups"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, maxBody)).Decode(&payload); err != nil {
		return nil, fmt.Errorf("accountdir: decode directory: %w", err)
	}
	if payload.Groups == nil {
		return nil, errors.New("accountdir: directory has no groups key")
	}
	out := make([]Group, 0, len(*payload.Groups))
	for _, g := range *payload.Groups {
		if g.Members == nil {
			return nil, fmt.Errorf("accountdir: group %q has no members key", g.ID)
		}
		members := make([]string, 0, len(*g.Members))
		dropped := 0
		for _, m := range *g.Members {
			if m == "" { // also what a JSON null decodes to
				return nil, fmt.Errorf("accountdir: group %q has an empty member email", g.ID)
			}
			if !printableASCII(m) {
				dropped++
				continue
			}
			members = append(members, strings.ToLower(m))
		}
		if dropped > 0 {
			log.Printf("[accountdir] group %s: dropped %d member email(s) outside printable ASCII", g.ID, dropped)
		}
		out = append(out, Group{ID: g.ID, Name: g.Name, Members: members})
	}
	return out, nil
}

// printableASCII: strings.ToLower maps some non-ASCII letters to ASCII ones
// (U+0130 becomes "i"), so a look-alike could match a real person.
func printableASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < 0x20 || s[i] > 0x7e {
			return false
		}
	}
	return true
}

func clone(in []Group) []Group {
	out := make([]Group, len(in))
	for i, g := range in {
		members := make([]string, len(g.Members))
		copy(members, g.Members)
		out[i] = Group{ID: g.ID, Name: g.Name, Members: members}
	}
	return out
}
