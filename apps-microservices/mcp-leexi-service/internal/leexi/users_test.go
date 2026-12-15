package leexi

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// usersPage is a Leexi /users body: n users numbered from first, then an
// optional pagination block (raw JSON, "" for none).
func usersPage(first, n int, pagination string) string {
	users := make([]string, n)
	for i := range users {
		users[i] = fmt.Sprintf(`{"uuid":"u%d","name":"User %d","email":"u%d@example.com"}`, first+i, first+i, first+i)
	}
	body := `{"data":[` + strings.Join(users, ",") + `]`
	if pagination != "" {
		body += `,"pagination":` + pagination
	}
	return body + `}`
}

// usersServer serves GET /users from pages (by page number; an unlisted page is
// empty). It returns the client and the number of requests so far.
func usersServer(t *testing.T, pages map[int]string) (*Client, *[]string) {
	t.Helper()
	hits := &[]string{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		*hits = append(*hits, r.URL.RequestURI())
		var page int
		fmt.Sscan(r.URL.Query().Get("page"), &page)
		body, ok := pages[page]
		switch {
		case !ok:
			fmt.Fprint(w, usersPage(0, 0, ""))
		case body == "500":
			http.Error(w, "boom", http.StatusInternalServerError)
		default:
			fmt.Fprint(w, body)
		}
	}))
	t.Cleanup(srv.Close)
	return NewClient(srv.URL, "id", "secret"), hits
}

func TestFetchAllUsers_ReadsUntilAnEmptyPage(t *testing.T) {
	// A short page is not the end: page 2 is full after the short page 1.
	c, hits := usersServer(t, map[int]string{1: usersPage(0, 3, ""), 2: usersPage(3, 100, "")})
	users, err := c.FetchAllUsers(t.Context())
	if err != nil || len(users) != 103 {
		t.Fatalf("got %d users, %v; want 103", len(users), err)
	}
	if len(*hits) != 3 {
		t.Errorf("requests = %v, want pages 1 to 3 (3 is empty)", *hits)
	}
}

func TestFetchAllUsers_PageCountEndsTheReadWithoutAnExtraRequest(t *testing.T) {
	c, hits := usersServer(t, map[int]string{
		1: usersPage(0, 2, `{"page":1,"items":2,"count":4,"pages":2}`),
		2: usersPage(2, 2, `{"page":2,"items":2,"count":4,"pages":2}`),
	})
	users, err := c.FetchAllUsers(t.Context())
	if err != nil || len(users) != 4 || len(*hits) != 2 {
		t.Errorf("got %d users, %d requests, %v; want 4 users, 2 requests", len(users), len(*hits), err)
	}
}

func TestFetchAllUsers_NoUsableCountFallsBackToTheEmptyPage(t *testing.T) {
	for name, pagination := range map[string]string{"absent": "", "zero": `{"pages":0}`, "null": `null`} {
		t.Run(name, func(t *testing.T) {
			c, hits := usersServer(t, map[int]string{1: usersPage(0, 2, pagination)})
			users, err := c.FetchAllUsers(t.Context())
			if err != nil || len(users) != 2 || len(*hits) != 2 {
				t.Errorf("got %d users, %d requests, %v; want 2 users, 2 requests", len(users), len(*hits), err)
			}
		})
	}
}

func TestFetchAllUsers_PageWithoutDataIsAnError(t *testing.T) {
	for name, body := range map[string]string{
		"no data":    `{"success":true}`,
		"null data":  `{"data":null}`,
		"object":     `{"data":{"uuid":"u1"}}`,
		"bare array": `[{"uuid":"u1"}]`,
		"not json":   `oops`,
	} {
		t.Run(name, func(t *testing.T) {
			// The bad page comes after a good one: nothing partial may be returned.
			c, _ := usersServer(t, map[int]string{1: usersPage(0, 100, ""), 2: body})
			if users, err := c.FetchAllUsers(t.Context()); err == nil {
				t.Errorf("want an error, got %d users", len(users))
			}
		})
	}
}

func TestFetchAllUsers_ErrorStatusIsAnErrorNotTheEnd(t *testing.T) {
	c, _ := usersServer(t, map[int]string{1: usersPage(0, 100, ""), 2: "500"})
	if users, err := c.FetchAllUsers(t.Context()); err == nil {
		t.Errorf("want an error, got %d users", len(users))
	}
}

func TestFetchAllUsers_PageCeilingIsAnError(t *testing.T) {
	pages := map[int]string{}
	for p := 1; p <= maxUserPages+5; p++ {
		pages[p] = usersPage(p, 1, "")
	}
	c, hits := usersServer(t, pages)
	if users, err := c.FetchAllUsers(t.Context()); err == nil {
		t.Errorf("want an error, got %d users", len(users))
	}
	if len(*hits) != maxUserPages {
		t.Errorf("requests = %d, want the ceiling (%d)", len(*hits), maxUserPages)
	}
}

func TestFetchAllUsers_LastPageAtTheCeilingIsNotAnError(t *testing.T) {
	pages := map[int]string{}
	for p := 1; p <= maxUserPages; p++ {
		pages[p] = usersPage(p, 1, fmt.Sprintf(`{"pages":%d}`, maxUserPages))
	}
	c, _ := usersServer(t, pages)
	if users, err := c.FetchAllUsers(t.Context()); err != nil || len(users) != maxUserPages {
		t.Errorf("got %d users, %v", len(users), err)
	}
}

func TestFetchAllUsers_FewerUsersThanTheCountIsAnError(t *testing.T) {
	for name, tc := range map[string]struct {
		pages     map[int]string
		wantCount string
	}{
		"one page":                   {map[int]string{1: usersPage(0, 100, `{"count":150,"pages":1}`)}, "150"},
		"empty page before the last": {map[int]string{1: usersPage(0, 100, `{"count":250,"pages":3}`)}, "250"},
		"empty page, no page count":  {map[int]string{1: usersPage(0, 100, `{"count":101}`)}, "101"},
	} {
		t.Run(name, func(t *testing.T) {
			c, _ := usersServer(t, tc.pages)
			users, err := c.FetchAllUsers(t.Context())
			if err == nil {
				t.Fatalf("want an error, got %d users", len(users))
			}
			if got := err.Error(); !strings.Contains(got, "read 100 ") || !strings.Contains(got, tc.wantCount) || strings.Contains(got, "example.com") {
				t.Errorf("the error must name the two numbers and nothing else: %q", got)
			}
		})
	}
}

func TestFetchAllUsers_CountIsCheckedAgainstTheUsersRead(t *testing.T) {
	for name, pagination := range map[string]string{
		"exact match":     `{"count":3,"pages":1}`,
		"more than count": `{"count":1,"pages":1}`,
		"count is absent": `{"pages":1}`,
		"count is zero":   `{"count":0,"pages":1}`,
	} {
		t.Run(name, func(t *testing.T) {
			c, _ := usersServer(t, map[int]string{1: usersPage(0, 3, pagination)})
			if users, err := c.FetchAllUsers(t.Context()); err != nil || len(users) != 3 {
				t.Errorf("got %d users, %v; want 3 users", len(users), err)
			}
		})
	}
}
