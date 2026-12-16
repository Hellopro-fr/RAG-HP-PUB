package tools

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"github.com/hellopro/mcp-leexi/internal/leexi"
	"github.com/hellopro/mcp-leexi/internal/mcp"
	"github.com/hellopro/mcp-leexi/internal/transport"
)

const (
	boss  = "aaaaaaaa-0000-0000-0000-00000000000b"
	me    = "aaaaaaaa-0000-0000-0000-0000000000ae"
	other = "aaaaaaaa-0000-0000-0000-0000000000cc"
)

// protectedCtx is a request from "me", who is not in the protected group.
func protectedCtx() context.Context {
	return transport.WithProtection(context.Background(), []string{boss}, me)
}

// ── fixtures ─────────────────────────────────────────────────────────────────

func email(user string) string { return user + "@example.com" }

// docCall is a call shaped like Leexi's public docs: the same person has one
// uuid in owner / participating_users and another one in speakers, and only the
// email links the two. Every participating user speaks, the owner does not, and
// one external person speaks.
func docCall(uuid, owner string, users ...string) string {
	person := func(u string) map[string]any {
		return map[string]any{"uuid": u, "name": "Staff", "email": email(u)}
	}
	participating := []any{}
	speakers := []any{map[string]any{
		"uuid": "speaker-external", "name": "Customer", "is_user": false,
		"email_address": nil, "phone_number": "+10000000000", "index": 0,
	}}
	for i, u := range users {
		participating = append(participating, person(u))
		speakers = append(speakers, map[string]any{
			"uuid": fmt.Sprintf("speaker-%d", i), "name": "Staff", "is_user": true,
			"email_address": strings.ToUpper(email(u)), "phone_number": nil, "index": i + 1,
		})
	}
	raw, _ := json.Marshal(map[string]any{
		"uuid": uuid, "owner": person(owner), "participating_users": participating, "speakers": speakers,
	})
	return string(raw)
}

// with returns call with one field replaced by raw JSON, or removed when raw is empty.
func with(call, field, raw string) string {
	m := parse(call)
	if raw == "" {
		delete(m, field)
	} else {
		m[field] = json.RawMessage(raw)
	}
	out, _ := json.Marshal(m)
	return string(out)
}

func parse(call string) map[string]json.RawMessage {
	var m map[string]json.RawMessage
	if err := json.Unmarshal([]byte(call), &m); err != nil {
		panic(err)
	}
	return m
}

// refusedCalls must be hidden from "me" everywhere: in the two get tools, as a
// search item, and as the full call fetched for a search item.
var refusedCalls = map[string]string{
	// Step 1: the participants cannot be read.
	"users-missing":      with(docCall("c", other, other), "participating_users", ""),
	"users-null":         with(docCall("c", other, other), "participating_users", `null`),
	"users-not-array":    with(docCall("c", other, other), "participating_users", `{"uuid":"x"}`),
	"users-strings":      with(docCall("c", other, other), "participating_users", `["x"]`),
	"user-without-uuid":  with(docCall("c", other, other), "participating_users", `[{"email":"`+email(other)+`"}]`),
	"user-null-entry":    with(docCall("c", other, other), "participating_users", `[null]`),
	"user-uuid-a-number": with(docCall("c", other, other), "participating_users", `[{"uuid":12}]`),
	"users-missing-mine": with(docCall("c", me, me), "participating_users", ""),
	// Step 3: a protected user is part of the call.
	"boss-participates":          docCall("c", other, other, boss),
	"boss-participates-silently": with(docCall("c", other, other, boss), "speakers", `[]`),
	"boss-owns-not-listed":       docCall("c", boss, other),
	"boss-in-another-case":       docCall("c", other, strings.ToUpper(boss)),
	// Step 4: an unknown staff member may speak.
	"speakers-null":             with(docCall("c", other, other), "speakers", `null`),
	"speakers-not-array":        with(docCall("c", other, other), "speakers", `{"uuid":"x"}`),
	"speakers-strings":          with(docCall("c", other, other), "speakers", `["`+boss+`"]`),
	"speaker-uuid-a-number":     with(docCall("c", other, other), "speakers", `[{"uuid":12,"is_user":true,"email_address":"`+email(other)+`"}]`),
	"speaker-name-only":         with(docCall("c", other, other), "speakers", `[{"name":"Boss"}]`),
	"speaker-null-entry":        with(docCall("c", other, other), "speakers", `[null]`),
	"speaker-empty-ids":         with(docCall("c", other, other), "speakers", `[{"uuid":"","email_address":"","is_user":true}]`),
	"speaker-unknown-staff":     with(docCall("c", other, other), "speakers", `[{"uuid":"s1","email_address":"`+email(boss)+`","is_user":true}]`),
	"speaker-without-is-user":   with(docCall("c", other, other), "speakers", `[{"uuid":"s1","email_address":"`+email(boss)+`"}]`),
	"speaker-is-user-a-string":  with(docCall("c", other, other), "speakers", `[{"uuid":"s1","is_user":"false"}]`),
	"speaker-known-then-hidden": with(docCall("c", other, other), "speakers", `[{"email_address":"`+email(other)+`"},{"name":"Boss"}]`),
	// The owner is part of the call, so an unreadable owner may be a protected user.
	"owner-missing":      with(docCall("c", other, other), "owner", ""),
	"owner-null":         with(docCall("c", other, other), "owner", `null`),
	"owner-undocumented": with(with(docCall("c", other, other), "owner", ""), "user", `{"uuid":"`+other+`"}`),
	"owner-without-uuid": with(docCall("c", other, other), "owner", `{"email":"`+email(boss)+`"}`),
}

var visibleCalls = map[string]string{
	"no-protected-user":      docCall("c", other, other),
	"boss-and-me":            docCall("c", boss, boss, me),
	"me-in-another-case":     docCall("c", boss, boss, strings.ToUpper(me)),
	"i-own-it":               docCall("c", me, boss),
	"i-am-silent":            with(docCall("c", boss, boss, me), "speakers", `[]`),
	"mine-unknown-speaker":   with(docCall("c", boss, me), "speakers", `[{"name":"?"}]`),
	"mine-without-owner":     with(docCall("c", other, me), "owner", ""),
	"no-participating-users": with(docCall("c", other), "speakers", `[{"uuid":"s1","email_address":"`+email(other)+`","is_user":true}]`),
	"speaker-matched-by-id":  with(docCall("c", other, other), "speakers", `[{"uuid":"`+strings.ToUpper(other)+`"}]`),
	"external-unknown":       with(docCall("c", other, other), "speakers", `[{"name":"Customer","is_user":false}]`),
	"nobody-speaks":          with(docCall("c", other, other), "speakers", `[]`),
	"speakers-missing":       with(docCall("c", other, other), "speakers", ""),
}

// ── checkCallProtected ───────────────────────────────────────────────────────

func TestCheckCallProtected_NotActive(t *testing.T) {
	for name, call := range refusedCalls {
		if err := checkCallProtected(context.Background(), parse(call)); err != nil {
			t.Errorf("%s: no protection must allow every call, got %v", name, err)
		}
	}
}

func TestCheckCallProtected_Refused(t *testing.T) {
	for name, call := range refusedCalls {
		if err := checkCallProtected(protectedCtx(), parse(call)); err == nil {
			t.Errorf("%s: want refused", name)
		}
	}
}

func TestCheckCallProtected_Visible(t *testing.T) {
	for name, call := range visibleCalls {
		if err := checkCallProtected(protectedCtx(), parse(call)); err != nil {
			t.Errorf("%s: want visible, got %v", name, err)
		}
	}
}

func TestCheckCallProtected_Messages(t *testing.T) {
	const involved = "call involves a protected participant"
	const unknown = "call participants could not be determined; access denied by the protected group"
	for name, want := range map[string]string{
		"users-missing": unknown, "boss-participates": involved, "boss-owns-not-listed": involved, "speaker-name-only": unknown,
	} {
		if err := checkCallProtected(protectedCtx(), parse(refusedCalls[name])); err == nil || err.Error() != want {
			t.Errorf("%s: got %v, want %q", name, err, want)
		}
	}
}

func TestCheckCallProtected_UnknownRequesterIsPartOfNoCall(t *testing.T) {
	ctx := transport.WithProtection(context.Background(), []string{boss}, "")
	if err := checkCallProtected(ctx, parse(docCall("c", boss, boss, me))); err == nil {
		t.Error("protected call: want refused")
	}
	if err := checkCallProtected(ctx, parse(with(refusedCalls["owner-null"], "participating_users", `[{"uuid":"`+boss+`"}]`))); err == nil {
		t.Error("an empty requester must not match an empty owner")
	}
	if err := checkCallProtected(ctx, parse(docCall("c", other, me))); err != nil {
		t.Errorf("other call: want visible, got %v", err)
	}
}

func TestCheckCallProtected_InvalidListRefusesEveryCall(t *testing.T) {
	ctx := transport.WithProtection(context.Background(), nil, me)
	if err := checkCallProtected(ctx, parse(docCall("c", me, me))); err == nil {
		t.Error("want refused")
	}
}

// ── fake Leexi API ───────────────────────────────────────────────────────────

// failing makes fakeLeexi answer 500 for a page.
const failing = "failing"

// fakeLeexi serves GET /calls from pages (raw bodies, by page number; an
// unlisted page is empty) and GET /calls/{uuid} from calls (unlisted: 404). It
// records the requests.
type fakeLeexi struct {
	pages map[int]string
	calls map[string]string
	hits  []string
}

func (f *fakeLeexi) clients(t *testing.T) *Clients {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.hits = append(f.hits, r.URL.RequestURI())
		body, ok := "", false
		if r.URL.Path == "/calls" {
			var page int
			fmt.Sscan(r.URL.Query().Get("page"), &page)
			if body, ok = f.pages[page]; !ok {
				body, ok = listPage(), true
			}
		} else {
			body, ok = f.calls[strings.TrimPrefix(r.URL.Path, "/calls/")]
		}
		switch {
		case body == failing:
			http.Error(w, "boom", http.StatusInternalServerError)
		case !ok:
			http.NotFound(w, r)
		default:
			fmt.Fprint(w, body)
		}
	}))
	t.Cleanup(srv.Close)
	return &Clients{Leexi: leexi.NewClient(srv.URL, "id", "secret")}
}

// listPage is a Leexi list body, with the totals that must not leak.
func listPage(calls ...string) string {
	return `{"success":true,"data":[` + strings.Join(calls, ",") + `],"pagination":{"count":4242,"pages":99}}`
}

func hidden(uuid string) string  { return docCall(uuid, boss, boss) }
func visible(uuid string) string { return docCall(uuid, other, other) }

type searchOutput struct {
	uuids    []string
	page     int
	items    int
	nextPage int // 0 when null
}

func search(t *testing.T, f *fakeLeexi, page, items int) searchOutput {
	t.Helper()
	res, err := handleSearchCalls(protectedCtx(), f.clients(t), map[string]any{"page": float64(page), "items": float64(items)})
	if err != nil || res.IsError {
		t.Fatalf("search failed: res=%+v err=%v", res, err)
	}
	text := res.Content[0].Text
	fields := parse(text)
	if _, ok := fields["next_page"]; !ok || len(fields) != 4 {
		t.Errorf("output must have exactly data, page, items and next_page: %s", text)
	}
	var out struct {
		Data []struct {
			UUID string `json:"uuid"`
		} `json:"data"`
		Page     int  `json:"page"`
		Items    int  `json:"items"`
		NextPage *int `json:"next_page"`
	}
	if err := json.Unmarshal([]byte(text), &out); err != nil || out.Data == nil {
		t.Fatalf("data is not an array (%v): %s", err, text)
	}
	got := searchOutput{uuids: []string{}, page: out.Page, items: out.Items}
	for _, d := range out.Data {
		got.uuids = append(got.uuids, d.UUID)
	}
	if out.NextPage != nil {
		got.nextPage = *out.NextPage
	}
	return got
}

func assertEqual(t *testing.T, what string, got, want any) {
	t.Helper()
	if !reflect.DeepEqual(got, want) {
		t.Errorf("%s = %+v, want %+v", what, got, want)
	}
}

// ── search_calls ─────────────────────────────────────────────────────────────

func TestSearchProtected_NotActiveReturnsRawResponse(t *testing.T) {
	body := listPage(hidden("c1"))
	f := &fakeLeexi{pages: map[int]string{1: body}}
	res, err := handleSearchCalls(context.Background(), f.clients(t), map[string]any{})
	if err != nil || res.IsError || res.Content[0].Text != body {
		t.Errorf("want the raw Leexi body, got %+v, %v", res, err)
	}
}

func TestSearchProtected_DropsProtectedAndHidesTotal(t *testing.T) {
	f := &fakeLeexi{pages: map[int]string{1: listPage(visible("c1"), hidden("c2"), docCall("c3", boss, me))}}
	assertEqual(t, "output", search(t, f, 1, 10), searchOutput{[]string{"c1", "c3"}, 1, 10, 0})
	// The page is not full, so there is nothing to refill from.
	assertEqual(t, "requests", f.hits, []string{"/calls?items=10&page=1"})
}

func TestSearchProtected_RefillsWithWholePages(t *testing.T) {
	f := &fakeLeexi{pages: map[int]string{
		3: listPage(hidden("c1"), visible("c2")),
		4: listPage(visible("c3"), visible("c4")),
		5: listPage(visible("c5")),
	}}
	assertEqual(t, "output", search(t, f, 3, 2), searchOutput{[]string{"c2", "c3", "c4"}, 3, 2, 5})
	assertEqual(t, "requests", f.hits, []string{"/calls?items=2&page=3", "/calls?items=2&page=4"})
}

func TestSearchProtected_FollowingNextPageReturnsEachVisibleCallOnce(t *testing.T) {
	f := &fakeLeexi{pages: map[int]string{}}
	want := []string{}
	// 30 calls, 2 per page. Calls 8 to 22 are hidden, which is more than the
	// refill ceiling can skip in one search; then one call in three is.
	for n := 0; n < 30; n += 2 {
		var page []string
		for c := n; c < n+2; c++ {
			uuid := fmt.Sprintf("c%d", c)
			if (c >= 8 && c <= 22) || c%3 == 0 {
				page = append(page, hidden(uuid))
			} else {
				page = append(page, visible(uuid))
				want = append(want, uuid)
			}
		}
		f.pages[n/2+1] = listPage(page...)
	}
	got := []string{}
	searches := 0
	for page := 1; page != 0; searches++ {
		if searches > 20 {
			t.Fatal("next_page never becomes null")
		}
		out := search(t, f, page, 2)
		got = append(got, out.uuids...)
		page = out.nextPage
	}
	assertEqual(t, "calls", got, want)
}

func TestSearchProtected_StopsAfterFiveExtraPages(t *testing.T) {
	f := &fakeLeexi{pages: map[int]string{}}
	want := []string{}
	for p := 1; p <= 8; p++ {
		f.pages[p] = listPage(hidden("c"))
		if p <= 6 {
			want = append(want, fmt.Sprintf("/calls?items=1&page=%d", p))
		}
	}
	assertEqual(t, "output", search(t, f, 1, 1), searchOutput{[]string{}, 1, 1, 7})
	assertEqual(t, "requests", f.hits, want)
}

func TestSearchProtected_ClampsPageAndItems(t *testing.T) {
	for _, tc := range []struct{ page, items, wantPage, wantItems int }{
		{0, 0, 1, 1}, {-3, -5, 1, 1}, {2, 500, 2, 100},
	} {
		f := &fakeLeexi{}
		assertEqual(t, "output", search(t, f, tc.page, tc.items), searchOutput{[]string{}, tc.wantPage, tc.wantItems, 0})
		assertEqual(t, "requests", f.hits, []string{fmt.Sprintf("/calls?items=%d&page=%d", tc.wantItems, tc.wantPage)})
	}
}

func TestSearchProtected_FailedRefillPageBecomesNextPage(t *testing.T) {
	for name, body := range map[string]string{"error": failing, "no data": `{"calls":[]}`} {
		t.Run(name, func(t *testing.T) {
			f := &fakeLeexi{pages: map[int]string{1: listPage(hidden("c1"), visible("c2")), 2: body}}
			assertEqual(t, "output", search(t, f, 1, 2), searchOutput{[]string{"c2"}, 1, 2, 2})
		})
	}
}

func TestSearchProtected_UnusableFirstPageIsAnError(t *testing.T) {
	for name, body := range map[string]string{
		"http error":   failing,
		"missing data": `{"calls":[]}`,
		"null data":    `{"data":null}`,
		"object data":  `{"data":{"uuid":"c1"}}`,
		"bare array":   `[` + hidden("c1") + `]`,
		"not json":     `oops`,
	} {
		t.Run(name, func(t *testing.T) {
			f := &fakeLeexi{pages: map[int]string{1: body}}
			res, err := handleSearchCalls(protectedCtx(), f.clients(t), map[string]any{})
			if err == nil && !res.IsError {
				t.Errorf("want an error, got %+v", res)
			}
		})
	}
}

func TestSearchProtected_FetchesCallWhenItemNamesNoPeople(t *testing.T) {
	items := []string{
		with(visible("no-users"), "participating_users", ""),
		with(visible("no-speakers"), "speakers", ""),
		with(visible("null-speakers"), "speakers", `null`),
		with(visible("bad-speakers"), "speakers", `{}`),
		with(visible("no-owner"), "owner", ""),
		with(visible("boss-speaks"), "speakers", ""), // only the full call shows it
		`{"uuid":"fails"}`,
		`{"title":"no uuid"}`,
	}
	f := &fakeLeexi{
		pages: map[int]string{1: listPage(items...)},
		calls: map[string]string{
			"no-users":      `{"data":` + visible("no-users") + `}`,
			"no-speakers":   visible("no-speakers"),
			"null-speakers": `{"data":` + visible("null-speakers") + `}`,
			"bad-speakers":  `{"data":` + visible("bad-speakers") + `}`,
			"no-owner":      `{"data":` + visible("no-owner") + `}`,
			"boss-speaks":   `{"data":` + refusedCalls["speaker-unknown-staff"] + `}`,
		},
	}
	assertEqual(t, "calls", search(t, f, 1, 10).uuids, []string{"no-users", "no-speakers", "null-speakers", "bad-speakers", "no-owner"})
	assertEqual(t, "requests", f.hits, []string{
		"/calls?items=10&page=1", "/calls/no-users", "/calls/no-speakers", "/calls/null-speakers", "/calls/bad-speakers",
		"/calls/no-owner", "/calls/boss-speaks", "/calls/fails",
	})
}

// Most real list items have "speakers": []. Fetching each of those calls
// again used up Leexi's rate limit, and a failed fetch drops the call.
func TestSearchProtected_EmptySpeakersNeedNoFetch(t *testing.T) {
	f := &fakeLeexi{pages: map[int]string{1: listPage(
		with(visible("visible"), "speakers", `[]`),
		with(docCall("boss-and-me", boss, boss, me), "speakers", `[]`),
		with(docCall("boss-owns", boss, other), "speakers", `[]`),
		with(docCall("boss-listed", other, other, boss), "speakers", `[]`),
	)}}
	assertEqual(t, "calls", search(t, f, 1, 10).uuids, []string{"visible", "boss-and-me"})
	assertEqual(t, "requests", f.hits, []string{"/calls?items=10&page=1"})
}

// An item whose people are all readable and include a protected user, but not
// the requester, is dropped without fetching the full call.
func TestSearchProtected_DropsItemWithProtectedPersonWithoutFetching(t *testing.T) {
	items := []string{
		with(hidden("boss-owns"), "speakers", ""),
		with(docCall("boss-listed", other, other, boss), "speakers", `[]`),
		with(docCall("boss-and-me", boss, boss, me), "speakers", ""),                            // I am part of it: fetch
		with(docCall("partial", boss, boss), "participating_users", `[{"uuid":"`+boss+`"},{}]`), // list incomplete: fetch
		with(docCall("no-owner", other, boss), "owner", ""),                                     // owner unreadable: fetch
	}
	f := &fakeLeexi{
		pages: map[int]string{1: listPage(items...)},
		calls: map[string]string{
			"boss-and-me": docCall("boss-and-me", boss, boss, me),
			"partial":     docCall("partial", boss, boss, me),
			"no-owner":    docCall("no-owner", me, boss),
		},
	}
	assertEqual(t, "calls", search(t, f, 1, 10).uuids, []string{"boss-and-me", "partial", "no-owner"})
	assertEqual(t, "requests", f.hits, []string{"/calls?items=10&page=1", "/calls/boss-and-me", "/calls/partial", "/calls/no-owner"})
}

// Each refused or visible call gives the same answer as a list item and as the
// full call fetched for a bare list item.
func TestSearchProtected_SameRuleForItemAndFullCall(t *testing.T) {
	check := func(name, call string, want []string) {
		for mode, item := range map[string]string{"item": with(call, "uuid", `"c"`), "full": `{"uuid":"c"}`} {
			t.Run(name+"/"+mode, func(t *testing.T) {
				f := &fakeLeexi{
					pages: map[int]string{1: listPage(item)},
					calls: map[string]string{"c": `{"success":true,"data":` + call + `}`},
				}
				assertEqual(t, "calls", search(t, f, 1, 10).uuids, want)
			})
		}
	}
	for name, call := range refusedCalls {
		check(name, call, []string{})
	}
	for name, call := range visibleCalls {
		check(name, call, []string{"c"})
	}
}

func TestSearchProtected_InvalidListIsAnErrorBeforeAnyRequest(t *testing.T) {
	f := &fakeLeexi{pages: map[int]string{1: listPage(visible("c1"))}}
	ctx := transport.WithProtection(context.Background(), nil, me)
	res, err := handleSearchCalls(ctx, f.clients(t), map[string]any{})
	if err != nil || !res.IsError || len(f.hits) != 0 {
		t.Errorf("want a tool error and no request, got %+v, %v, %v", res, err, f.hits)
	}
}

func TestSearchProtected_DescriptionNamesNextPage(t *testing.T) {
	if !strings.Contains(searchCallsDescription, "next_page") {
		t.Error("the tool description must tell the client to use next_page")
	}
}

// ── get_call_transcript / get_call_summary ───────────────────────────────────

func TestGetCallProtected(t *testing.T) {
	f := &fakeLeexi{calls: map[string]string{"not-an-object": `[` + hidden("c") + `]`}}
	refused := map[string]bool{"not-an-object": true}
	for name, call := range refusedCalls {
		f.calls[name], refused[name] = `{"data":`+call+`}`, true
	}
	for name, call := range visibleCalls {
		f.calls[name], refused[name] = `{"data":`+call+`}`, false
	}
	clients := f.clients(t)
	for tool, handle := range map[string]func(context.Context, *Clients, map[string]any) (*mcp.CallToolResult, error){
		"transcript": handleGetCallTranscript,
		"summary":    handleGetCallSummary,
	} {
		for uuid, want := range refused {
			t.Run(tool+"/"+uuid, func(t *testing.T) {
				res, err := handle(protectedCtx(), clients, map[string]any{"call_uuid": uuid})
				if err != nil {
					t.Fatal(err)
				}
				if res.IsError != want {
					t.Errorf("refused = %v, want %v: %s", res.IsError, want, res.Content[0].Text)
				}
			})
		}
	}
}
