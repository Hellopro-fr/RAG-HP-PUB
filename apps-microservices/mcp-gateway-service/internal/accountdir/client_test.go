package accountdir

import (
	"bytes"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const okBody = `{"users":[],"groups":[` +
	`{"id":"g1","name":"CEO","description":"","members":["Boss@HelloPro.fr","b@x.fr"]},` +
	`{"id":"g2","name":"Dev","members":[]}]}`

// fixture is a fake account-service plus a fake clock.
type fixture struct {
	srv    *httptest.Server
	calls  atomic.Int32
	mu     sync.Mutex
	status int
	body   string
	delay  time.Duration
	during time.Duration // clock advance while a request is served
	token  string        // last X-Admin-Token received
	path   string
	now    time.Time
	c      *Client
}

func newFixture(t *testing.T) *fixture {
	t.Helper()
	f := &fixture{status: 200, body: okBody, now: time.Unix(1_000_000, 0)}
	f.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.calls.Add(1)
		f.mu.Lock()
		status, body, delay := f.status, f.body, f.delay
		f.token, f.path = r.Header.Get("X-Admin-Token"), r.URL.Path
		f.now = f.now.Add(f.during)
		f.mu.Unlock()
		time.Sleep(delay)
		w.WriteHeader(status)
		_, _ = w.Write([]byte(body))
	}))
	t.Cleanup(f.srv.Close)
	f.c = New(f.srv.URL+"/", "secret")
	f.c.now = func() time.Time {
		f.mu.Lock()
		defer f.mu.Unlock()
		return f.now
	}
	return f
}

func (f *fixture) set(status int, body string) {
	f.mu.Lock()
	f.status, f.body = status, body
	f.mu.Unlock()
}

func (f *fixture) advance(d time.Duration) {
	f.mu.Lock()
	f.now = f.now.Add(d)
	f.mu.Unlock()
}

func TestGroups(t *testing.T) {
	t.Run("fetches, sends token, lower-cases emails", func(t *testing.T) {
		f := newFixture(t)
		got, err := f.c.Groups()
		if err != nil {
			t.Fatal(err)
		}
		want := []Group{
			{ID: "g1", Name: "CEO", Members: []string{"boss@hellopro.fr", "b@x.fr"}},
			{ID: "g2", Name: "Dev", Members: []string{}},
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("got %+v want %+v", got, want)
		}
		if f.token != "secret" || f.path != "/internal/directory" {
			t.Fatalf("token %q path %q", f.token, f.path)
		}
	})

	t.Run("fresh copy is served without a fetch", func(t *testing.T) {
		f := newFixture(t)
		f.c.Groups()
		f.advance(59 * time.Second)
		if _, err := f.c.Groups(); err != nil {
			t.Fatal(err)
		}
		if n := f.calls.Load(); n != 1 {
			t.Fatalf("fetches = %d, want 1", n)
		}
	})

	t.Run("refreshes after 60 s", func(t *testing.T) {
		f := newFixture(t)
		f.c.Groups()
		f.set(200, `{"groups":[{"id":"g9","name":"New","members":["n@x.fr"]}]}`)
		f.advance(60 * time.Second)
		got, err := f.c.Groups()
		if err != nil || len(got) != 1 || got[0].ID != "g9" {
			t.Fatalf("got %+v err %v", got, err)
		}
	})

	t.Run("stale copy served when refresh fails, then too old", func(t *testing.T) {
		f := newFixture(t)
		f.c.Groups()
		f.set(500, "boom")
		f.advance(61 * time.Second)
		got, err := f.c.Groups()
		if err != nil || len(got) != 2 {
			t.Fatalf("stale: got %+v err %v", got, err)
		}
		f.advance(9 * time.Minute) // 10 min 1 s after the fetch
		if _, err := f.c.Groups(); err == nil {
			t.Fatal("copy older than 10 min must not be served")
		}
	})

	t.Run("stale limit counts from the fetch, not the failed retry", func(t *testing.T) {
		f := newFixture(t)
		f.c.Groups()
		f.set(500, "boom")
		for i := 0; i < 59; i++ { // failed retries, 10 s apart, until the copy is 9 min 50 s old
			f.advance(10 * time.Second)
			if _, err := f.c.Groups(); err != nil {
				t.Fatalf("copy younger than 10 min must be served, step %d: %v", i, err)
			}
		}
		f.advance(11 * time.Second) // 10 min 1 s after the fetch
		if _, err := f.c.Groups(); err == nil {
			t.Fatal("expected error after 10 min without a good fetch")
		}
	})

	t.Run("retry wait of 10 s after a failed refresh", func(t *testing.T) {
		f := newFixture(t)
		f.c.Groups()
		f.set(500, "boom")
		f.advance(61 * time.Second)
		f.c.Groups() // fails, fetch #2
		f.advance(9 * time.Second)
		f.c.Groups() // inside the wait: no fetch
		if n := f.calls.Load(); n != 2 {
			t.Fatalf("fetches = %d, want 2", n)
		}
		f.set(200, okBody)
		f.advance(time.Second)
		f.c.Groups() // wait over: fetch #3
		if n := f.calls.Load(); n != 3 {
			t.Fatalf("fetches = %d, want 3", n)
		}
	})

	t.Run("no copy: error, and the retry wait still applies", func(t *testing.T) {
		f := newFixture(t)
		f.set(500, "boom")
		for i := 0; i < 2; i++ {
			if _, err := f.c.Groups(); err == nil {
				t.Fatal("expected error")
			}
		}
		if n := f.calls.Load(); n != 1 {
			t.Fatalf("fetches = %d, want 1", n)
		}
	})

	for _, tc := range []struct {
		name         string
		status       int
		body         string
		errSubstring string
	}{
		{"401", 401, `{"error":"unauthorized"}`, "401"},
		{"bad JSON", 200, `{"groups":`, "decode"},
		{"missing groups", 200, `{"users":[]}`, "groups"},
		{"null groups", 200, `{"groups":null}`, "groups"},
		{"missing members", 200, `{"groups":[{"id":"g1","name":"CEO"}]}`, "members"},
		{"null members", 200, `{"groups":[{"id":"g1","name":"CEO","members":null}]}`, "members"},
		{"empty member email", 200, `{"groups":[{"id":"g1","name":"CEO","members":["a@x.fr",""]}]}`, "empty"},
		{"null member email", 200, `{"groups":[{"id":"g1","name":"CEO","members":["a@x.fr",null]}]}`, "empty"},
		{"body over the 5 MB cap", 200, `{"groups":[{"id":"g1","name":"` + strings.Repeat("a", 6<<20) + `","members":[]}]}`, "decode"},
	} {
		t.Run("error: "+tc.name, func(t *testing.T) {
			f := newFixture(t)
			f.set(tc.status, tc.body)
			got, err := f.c.Groups()
			if err == nil || got != nil {
				t.Fatalf("got %+v err %v, want nil and an error", got, err)
			}
			if !strings.Contains(err.Error(), tc.errSubstring) {
				t.Fatalf("error %q lacks %q", err, tc.errSubstring)
			}
			if strings.Contains(err.Error(), "unauthorized") {
				t.Fatalf("response body leaked in error: %q", err)
			}
		})
	}

	t.Run("empty groups list is valid", func(t *testing.T) {
		f := newFixture(t)
		f.set(200, `{"groups":[]}`)
		got, err := f.c.Groups()
		if err != nil || len(got) != 0 {
			t.Fatalf("got %+v err %v", got, err)
		}
	})

	t.Run("empty URL or token is an error, no request", func(t *testing.T) {
		f := newFixture(t)
		for _, c := range []*Client{New("", "t"), New(f.srv.URL, ""), nil} {
			if _, err := c.Groups(); err == nil {
				t.Fatal("expected error")
			}
		}
		if n := f.calls.Load(); n != 0 {
			t.Fatalf("fetches = %d, want 0", n)
		}
	})

	t.Run("non-ASCII member emails are dropped, not lower-cased", func(t *testing.T) {
		f := newFixture(t)
		// U+0130 lower-cases to "i" in strings.ToLower: "İvan@x.fr" would match "ivan@x.fr".
		f.set(200, `{"groups":[{"id":"g1","name":"A","members":["İvan@x.fr","ivan@x.fr","café@x.fr","Ok@X.fr"]}]}`)
		got, err := f.c.Groups()
		if err != nil {
			t.Fatal(err)
		}
		if want := []string{"ivan@x.fr", "ok@x.fr"}; !reflect.DeepEqual(got[0].Members, want) {
			t.Fatalf("members %v want %v", got[0].Members, want)
		}
	})

	t.Run("caller cannot change the cache, on every path", func(t *testing.T) {
		want := []Group{
			{ID: "g1", Name: "CEO", Members: []string{"boss@hellopro.fr", "b@x.fr"}},
			{ID: "g2", Name: "Dev", Members: []string{}},
		}
		abuse := func(g []Group) {
			g[0].Name = "HACKED"
			g[0].Members[0] = "evil@x.fr"
			g[1].ID = "g-evil"
			_ = append(g[:1], Group{ID: "extra"}) // writes into g[1] when the array is shared
		}
		f := newFixture(t)
		got, _ := f.c.Groups() // fetch path
		abuse(got)
		got, _ = f.c.Groups() // fresh-hit path
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("after the fetch path: %+v", got)
		}
		abuse(got)
		f.set(500, "boom")
		f.advance(61 * time.Second)
		got, err := f.c.Groups() // stale-hit path, refresh fails
		if err != nil || !reflect.DeepEqual(got, want) {
			t.Fatalf("after the fresh-hit path: %+v err %v", got, err)
		}
		abuse(got)
		f.advance(time.Second) // stale hit again, inside the retry wait
		got, err = f.c.Groups()
		if err != nil || !reflect.DeepEqual(got, want) {
			t.Fatalf("after the stale-hit path: %+v err %v", got, err)
		}
	})

	t.Run("a redirect is an error and the token goes nowhere else", func(t *testing.T) {
		var hitsB atomic.Int32
		b := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			hitsB.Add(1)
			_, _ = w.Write([]byte(`{"groups":[]}`))
		}))
		t.Cleanup(b.Close)
		a := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			http.Redirect(w, r, b.URL+"/internal/directory", http.StatusFound)
		}))
		t.Cleanup(a.Close)
		got, err := New(a.URL, "secret").Groups()
		if err == nil || got != nil {
			t.Fatalf("got %+v err %v, want nil and an error", got, err)
		}
		if n := hitsB.Load(); n != 0 {
			t.Fatalf("redirect target was called %d time(s)", n)
		}
	})

	t.Run("copy 9 min old is served after failed refreshes", func(t *testing.T) {
		f := newFixture(t)
		f.c.Groups()
		f.set(500, "boom")
		f.advance(9 * time.Minute)
		for i := 0; i < 2; i++ {
			if got, err := f.c.Groups(); err != nil || len(got) != 2 {
				t.Fatalf("call %d: got %+v err %v", i, got, err)
			}
			f.advance(11 * time.Second)
		}
	})

	t.Run("retry wait counts from the failure, not from the fetch start", func(t *testing.T) {
		f := newFixture(t)
		f.set(500, "boom")
		f.during = 4 * time.Second // the failed fetch takes 4 s of clock time
		f.c.Groups()
		f.advance(7 * time.Second) // 11 s after the start, 7 s after the failure
		f.c.Groups()
		if n := f.calls.Load(); n != 1 {
			t.Fatalf("fetches = %d, want 1 (still inside the 10 s wait)", n)
		}
	})

	t.Run("a failed refresh logs once, with the age and the error, nothing secret", func(t *testing.T) {
		var buf bytes.Buffer
		log.SetOutput(&buf)
		t.Cleanup(func() { log.SetOutput(os.Stderr) })
		f := newFixture(t)
		f.c.Groups()
		f.set(500, "boom Boss@HelloPro.fr")
		f.advance(90 * time.Second)
		f.c.Groups() // refresh fails, copy served
		f.advance(time.Second)
		f.c.Groups() // retry wait: no new fetch, no new line
		out := buf.String()
		if strings.Count(out, "\n") != 1 || !strings.Contains(out, "1m30s") || !strings.Contains(out, "HTTP 500") {
			t.Fatalf("log = %q", out)
		}
		for _, bad := range []string{"secret", "boom", "hellopro", "boss@", "b@x.fr"} {
			if strings.Contains(strings.ToLower(out), bad) {
				t.Fatalf("log leaks %q: %q", bad, out)
			}
		}
	})

	t.Run("concurrent callers start one fetch", func(t *testing.T) {
		f := newFixture(t)
		f.delay = 100 * time.Millisecond
		var wg sync.WaitGroup
		for i := 0; i < 20; i++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				if _, err := f.c.Groups(); err != nil {
					t.Error(err)
				}
			}()
		}
		wg.Wait()
		if n := f.calls.Load(); n != 1 {
			t.Fatalf("fetches = %d, want 1", n)
		}
	})
}
