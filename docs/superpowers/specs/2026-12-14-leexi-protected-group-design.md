# F3 — Global user groups and the Leexi protected group

Status: §2.1, §2.3, §2.4, §5, §6 and the "requester in G" part of §3 replaced by `2026-12-15-leexi-account-groups-design.md`. The first version (#959) stopped the gateway at boot on 2026-12-15 and was rolled back · Board: RAG-HP-PUB / F3 · Level: D3
Branch: `feat/leexi-protected-group`, created from `feat/leexi-access-level` (F2, PR #958, not merged yet).

## 1. Problem

On the Leexi MCP server, several people have F2 level `all`. They must not read the calls of the managers (the "Boss" group), except the calls they took part in. The organisation has three groups:

- **Boss**: sees every call.
- **Admin**: sees every call, except a call that a Boss is part of and the Admin is not.
- **User**: sees only the calls they are part of (F2 default `self`).

A group is an organisation membership, not a privilege. A Boss can be a read-only gateway user.

## 2. Decisions (from the product owner)

1. Groups are a new **global** gateway feature. Nothing in the group model is Leexi-specific.
2. F2 levels (`deny/self/team/all`) do not change.
3. A Leexi server has one optional **protected group**.
4. A group grants nothing. Visibility is still the F2 level; the protected group only hides calls.
5. Any gateway admin manages groups and members. An admin cannot add or remove **themself** (403), the same as the F2 self-edit rule.
6. No super-admin, no env-var bypass, no two-person rule, no audit table. Each membership change writes one log line.
7. Default without a row: F2 rules unchanged (Leexi account → `self`).
8. Accepted risk: an admin can remove a Boss from the group, read, and add them back. The log line records it.

## 3. The rule

For a request to a Leexi server that has a protected group G:

- Requester **in G** → no extra filter. Their F2 level applies.
- Requester **not in G** → a call is *protected* when a member of G is part of it. A protected call is visible only when the requester is part of it too. This filter is AND-ed with the F2 allow-list.

**"Part of a call"** (decided by the user on 2026-12-15, after the TODO 6 review) = the call's `owner` plus its `participating_users[].uuid`. Speaking is not required. `speakers[].uuid` is **not** used as a user id: Leexi's public docs give the same person one id in `owner` / `participating_users` and another in `speakers`.

When the protection is active, a call is decided in this order:
1. `participating_users` missing, null, not an array, or with an entry that has no `uuid` → refused.
2. The requester is part of the call → visible.
3. A member of G is part of the call → refused.
4. `owner` unreadable (the hidden owner may be a Boss), or `speakers` present but unreadable (null included), or a speaker whose `is_user` is not `false` and who matches no participant (owner or `participating_users`) by uuid or by email → refused, because an unknown staff member speaks. A speaker with `is_user: false` is external and is ignored. Known limits: a Boss whom Leexi marks as external, or who speaks but appears in none of the three fields, is not detected.
5. Otherwise → visible.

UUIDs and emails are compared case-insensitively; an empty value never matches. In the gateway, a requester email with a character outside printable ASCII matches neither a group member nor a Leexi user (lower-casing turns some letters into ASCII ones).

The requester is:

- the end-user email (OAuth2 authorization_code / refresh_token), or
- the **creator** (`created_by`) of the scope token or OAuth2 client (X-MCP-Scope-Token, client_credentials).

## 4. Header contract (gateway → mcp-leexi-service)

| Header | Value | Meaning |
|---|---|---|
| `X-Leexi-Protected-Participants` | comma-separated Leexi user UUIDs | Absent or empty: no protection. |
| `X-Leexi-Requester-UUID` | one Leexi user UUID | Absent or empty: the requester is part of no call, so every protected call is hidden. |

The F2 header `X-Leexi-Allowed-Participants` keeps its meaning. On any lookup error for the group or its members, the gateway sends the F2 deny sentinel `00000000-0000-0000-0000-000000000000` in `X-Leexi-Allowed-Participants` (fail closed).

The gateway must never forward a client-supplied `X-Leexi-*` header.

One malformed UUID in `X-Leexi-Protected-Participants` refuses every call: dropping only that entry would expose that person. UUIDs are compared case-insensitively. So the gateway sends only valid UUIDs, or the deny sentinel.

**Deploy order:** mcp-leexi-service first, then the gateway. The old service ignores the new headers. The old gateway never sends them. So no step alone applies the protection. TODO 8 also changes F2 in mcp-leexi-service: the participant check, and a short user list is an error. So after step 1, `self`/`team` users can already see a difference.

**Rollback:** rolling back either service alone turns the protection off without an error, and level `all` then reads the protected calls. Before a rollback, disable the Leexi server, or lower the `all` levels and the unfiltered tokens of everyone outside the group.

## 5. Data model (gateway, MySQL, GORM AutoMigrate)

```
user_groups              id char(36) PK, name varchar(100) UNIQUE NOT NULL,
                         created_by varchar(255), created_at, updated_at
user_group_members       group_id char(36) PK, email varchar(255) PK,
                         created_by varchar(255), created_at
server_protected_groups  server_id char(36) PK, group_id char(36) NOT NULL,
                         created_by varchar(255), created_at, updated_at
```

Emails are stored lower-cased and must be printable ASCII 0x21–0x7E (MySQL `utf8mb4_0900_ai_ci` ignores control characters; F2 lesson).

## 6. Admin API (all admin-only, JSON)

| Method + path | Body / query | Success | Errors |
|---|---|---|---|
| GET `/api/v1/user-groups` | — | 200 `[{id,name,members:[email],created_by,created_at}]` | |
| POST `/api/v1/user-groups` | `{name}` | 201 group | 400 empty name, 409 name taken |
| PATCH `/api/v1/user-groups/{id}` | `{name}` | 200 group | 400, 404, 409 |
| DELETE `/api/v1/user-groups/{id}` | — | 204 | 404, 409 when a server uses it as protected group |
| PUT `/api/v1/user-groups/{id}/members` | `{email}` | 204 | 400 non-ASCII/empty, 403 own email, 404 group |
| DELETE `/api/v1/user-groups/{id}/members/{email}` | — | 204 | 403 own email, 404 |
| GET `/api/v1/server-protected-groups?server_id=` | — | 200 `{server_id, group_id}` or `{server_id, group_id:null}` | 400 no server_id |
| PUT `/api/v1/server-protected-groups` | `{server_id, group_id}` (`null` = remove) | 204 | 400, 404 server or group |

Error body: `{"error": "<message>"}`, like the rest of the gateway. Handlers return 503 when the repo is not wired, like F2.

Each membership or protected-group change logs one line: `[groups] <actor> added|removed <email> in group <id>` / `[groups] <actor> set protected group of server <id> to <group|none>`.

## 7. Search in mcp-leexi-service

Leexi's `GET /calls` has no "exclude participant" filter (`internal/leexi/client.go`, `SearchCalls` sends only `participating_user_uuid[]`). So, only when `X-Leexi-Protected-Participants` is non-empty:

1. Fetch the requested page.
2. For each item in `data`: apply the rule of §3. If the item has no `participating_users` array, or no `speakers`, fetch the call with `GetCall` and decide on that. If it still cannot be decided, or the fetch fails, drop the item (fail closed).
3. `page` is clamped to at least 1 and `items` to 1–100 (Leexi's documented maximum), so a short page really is the last one. Keep visible items. While fewer than `items` are kept and Leexi returned a full page, fetch the next page. Stop after 5 extra pages (`ponytail:` ceiling; raise if real searches come back short).
4. Use whole Leexi pages: never cut `data` at `items`, so it can hold more than `items` calls (fewer than 2 × `items`). Return `{"data": [...kept], "page": <requested page>, "items": <requested items>, "next_page": <last fetched page + 1, or null when Leexi has no more>}`. The client continues from `next_page`, so no call is repeated or skipped. When the 5-page ceiling stops the search, `next_page` is set even if `data` is short or empty. The tool description tells the client to use `next_page`. Leexi's own pagination and total fields are **not** returned, so hidden calls do not leak through totals. Accepted limit: a client can still estimate how many calls were hidden from the pages read versus the calls returned; it learns a number only. By filtering on a Boss and a narrow date range, a user with level `all` can estimate that Boss's call volume. The filter is not refused, because it is also how a user finds their own calls with a Boss.
5. A first page that fails, or has no top-level `data` array → tool error (fail closed). When a refill page fails the same way, return what is kept, with `next_page` = the page that failed, so nothing is lost silently.

Without the header, search returns Leexi's raw JSON unchanged (F2 behaviour).

Note: the field names of the Leexi list response were not checked against production. **Before deployment, compare real calls with `GET /users`** (read-only check, card q-fa069007): the rule of §3 rests on Leexi's docs only. If list items have no participants or no speakers, each item costs one extra `GET /calls/{uuid}` (up to about 600 for items=100 over 6 pages).

## 8. Out of scope

Per-user exclusions, exemption lists, per-call ACL, groups used by other features, two-person approval, audit table, external speakers (the boss as a non-Leexi participant is not detected).

## 9. TODOs

All Go TODOs run `go test ./...`, `go vet ./...` and `gofmt -l .` in their service. The frontend TODO runs vitest on its spec files, `vue-tsc` and eslint on the changed files.

### TODO 1 — Gateway: group tables and repository
Owner: claude          Status: done (sonnet medium)
Depends on: none
Can run in parallel with: TODO 4, TODO 6
Difficulty: D2 — new tables, repo pattern exists (F2 `ServerAccessLevelRepo`)
Touches: personal-data, migration
Estimate: M — uncertainty: low

Context: F3 adds global user groups and a per-server protected group (spec §5). The data layer comes first so the API and the header TODOs can build on it.
Goal: models + AutoMigrate + one repository for groups, members and server protected groups.
Scope: in — the 3 tables of §5, repository methods below, unit tests / out — HTTP handlers, header logic.

Where: `apps-microservices/mcp-gateway-service/internal/db/models.go`, `internal/db/mysql.go` (AutoMigrate list), new `internal/repository/user_group_repo.go` + `_test.go`.
Contract (package `repository`, type `UserGroupRepo`, constructor `NewUserGroupRepo(*gorm.DB)`):
- `List() ([]db.UserGroup, error)` — each with `Members []string` (lower-cased emails, sorted).
- `Create(name, createdBy string) (*db.UserGroup, error)` — `ErrGroupNameTaken` on duplicate.
- `Rename(id, name string) (*db.UserGroup, error)` — `gorm.ErrRecordNotFound`, `ErrGroupNameTaken`.
- `Delete(id string) error` — `ErrGroupInUse` when `server_protected_groups` references it.
- `AddMember(groupID, email, createdBy string) error` (idempotent), `RemoveMember(groupID, email string) error`.
- ~~`IsMember`~~ (removed by TODO 9), `Members(groupID string) ([]string, error)` (`gorm.ErrRecordNotFound` for a missing group, so TODO 3 fails closed on a dangling protected-group row).
- `ProtectedGroup(serverID string) (groupID string, found bool, err error)`, `SetProtectedGroup(serverID, groupID, by string) error`, `ClearProtectedGroup(serverID string) error`.
Emails are lower-cased by the repo.
Approach: copy the style of `server_access_level_repo.go`. Use a transaction in `Delete` (check reference, then delete members and group).
Config / env: none.

Done when: `TestUserGroupRepo` covers create, duplicate name, rename, add/remove member, idempotent add, case-insensitive member, delete-in-use, protected group set/get/clear.
How to test: `go test ./internal/repository/ -run TestUserGroupRepo` in `mcp-gateway-service` (same test DB helper as the F2 repo tests).

Checklist before commit:
- [ ] Tests written first and passing
- [ ] `go test ./...`, `go vet ./...`, `gofmt -l .` clean
- [ ] AutoMigrate adds the 3 tables; no change to existing tables
- [ ] No email logged; diff surgical
- [ ] Commit references F3 TODO 1

### TODO 2 — Gateway: groups and protected-group admin API
Owner: claude          Status: done (sonnet medium)
Depends on: TODO 1 (`UserGroupRepo`)
Can run in parallel with: TODO 4, TODO 6
Difficulty: D2 — admin CRUD with two guards
Touches: auth, personal-data
Estimate: M — uncertainty: low

Context: admins manage groups and set a Leexi server's protected group (spec §6). Guards: no self-membership change, ASCII emails.
Goal: the 8 endpoints of spec §6, admin-only.
Scope: in — handlers, routes, `isAdminOnly`, wiring in `internal/app/app.go`, tests / out — UI, header logic.

Where: new `internal/api/user_group_handlers.go` + `_test.go`, `internal/api/handler.go` (routes + `isAdminOnly` prefixes `/api/v1/user-groups`, `/api/v1/server-protected-groups`), `internal/app/app.go` (wire repo), `internal/api/openapi.go` if F2 endpoints are listed there.
Contract: spec §6 exactly (paths, bodies, status codes, error body, log lines).
Approach: copy `server_access_level_handlers.go` (503 when repo nil, caller email from the auth context, `isPrintableASCII`, `strings.EqualFold` for the own-email check). Check that the server exists with the server repo for the protected-group PUT.
Config / env: none.

Done when: `TestUserGroupHandlers` covers each row of §6, including 403 own email on add and remove, 400 `\u0001` email, 409 delete-in-use, non-admin 403 via `isAdminOnly`.
How to test: `go test ./internal/api/ -run 'TestUserGroup|TestServerProtectedGroup'`.

Checklist before commit:
- [ ] Tests first; every §6 status code covered
- [ ] `go test ./...`, `go vet ./...`, `gofmt -l .` clean
- [ ] Routes admin-only (tested with a non-admin caller)
- [ ] One log line per change, no other personal data logged
- [ ] Commit references F3 TODO 2

### TODO 3 — Gateway: send the protection headers
Owner: claude          Status: done (opus high)
Depends on: TODO 1, TODO 4
Can run in parallel with: TODO 5, TODO 6
Difficulty: D3 — access-control path, fail-closed rules, token path
Touches: auth, personal-data
Estimate: M — uncertainty: low

Context: the gateway turns the protected group into the two headers of spec §4 for every request to a Leexi server.
Goal: `X-Leexi-Protected-Participants` and `X-Leexi-Requester-UUID` set per spec §3–§4.
Scope: in — header injection for both paths (end-user email, token/client creator), fail-closed cases, tests / out — mcp-leexi-service, admin API.

Where: `internal/gateway/leexi_level.go` (+ new test file `leexi_protected_test.go`), `internal/gateway/scoped_gateway.go` (header constants, setter `SetUserGroups`), `internal/app/app.go` (wire).
Contract:
- New interface in package `gateway`: `ProtectedGroupLookup { ProtectedGroup(serverID string) (string, bool, error); Members(groupID string) ([]string, error) }`, satisfied by `repository.UserGroupRepo`.
- Constants `LeexiProtectedParticipantsHeader = "X-Leexi-Protected-Participants"`, `LeexiRequesterUUIDHeader = "X-Leexi-Requester-UUID"`.
- Requester email = `scopetoken.EndUserEmailFromContext`, else `scopetoken.CreatorEmailFromContext` (TODO 4).
- No protected group for the server → no new header.
- Requester in the group → no new header.
- Otherwise: Protected = Leexi UUIDs of the members found by `leexiAdmin.FindUserByEmail` (members without a Leexi user are skipped; empty UUIDs dropped). Requester-UUID = the requester's Leexi UUID, or omitted when none.
- Group set but no member resolves to a UUID → no protected header (nothing to protect).
- A member without a Leexi user is not protected: log the count of such members (no emails), so a typo is visible.
- Any error (group lookup, membership, Leexi user list) → `X-Leexi-Allowed-Participants: 00000000-0000-0000-0000-000000000000`, no other Leexi header.
- No requester email at all (no end user, no creator) and a group is set → deny sentinel.
- Incoming client headers named `X-Leexi-*` are never forwarded (test it; fix if they are).
Approach: call it from `injectLeexiHeader` after the F2 header logic, for both branches. Keep F2 behaviour unchanged when no group is set.
Config / env: none.

Done when: `TestLeexiProtectedHeaders` covers: no group; requester in group; requester not in group with and without a Leexi UUID; token path uses the creator; each error → sentinel; no requester → sentinel; client-supplied header not forwarded; F2 tests still pass.
How to test: `go test ./internal/gateway/ -run 'TestLeexi'`.

Checklist before commit:
- [ ] Tests first; each fail-closed case covered
- [ ] `go test ./...`, `go vet ./...`, `gofmt -l .` clean
- [ ] F2 header tests unchanged and green
- [ ] No email or UUID list logged beyond the existing F2 log style
- [ ] Commit references F3 TODO 3

### TODO 4 — Gateway: creator email in the request context
Owner: claude          Status: done
Depends on: none
Can run in parallel with: TODO 1, TODO 2, TODO 6
Difficulty: D1 — one context value in two middlewares
Touches: auth
Estimate: S — uncertainty: low

Context: on the scope-token and client_credentials paths there is no end-user email. F3 uses the credential creator as the requester (spec §3).
Goal: `scopetoken.CreatorEmailFromContext(ctx) (string, bool)` returns the token's or OAuth2 client's `created_by`.
Scope: in — context key + getter, set it in `internal/scopetoken/middleware.go` (scope token) and `internal/oauth2/middleware.go` (every OAuth2 grant: the client's `created_by`) / out — any use of it.
Where: the two middleware files and their tests.
Contract: `const CreatorEmailContextKey = "scope_creator_email"`; the getter returns `("", false)` when absent or empty. Set for every authenticated scope token and OAuth2 client, whatever its Leexi filter mode (also `none`).
Approach: next to the existing `EndUserEmailContextKey` code.
Config / env: none.

Done when: tests show the value set for a scope token, a client_credentials client and an authorization_code client, and absent for an empty `created_by`.
How to test: `go test ./internal/scopetoken/ ./internal/oauth2/`.

Checklist before commit:
- [ ] Tests first and passing
- [ ] `go test ./...`, `go vet ./...`, `gofmt -l .` clean
- [ ] Diff surgical; no behaviour change for existing filters
- [ ] Commit references F3 TODO 4

### TODO 5 — Frontend: Groups page and protected-group select
Owner: claude          Status: done (sonnet medium)
Depends on: TODO 2 (API contract of spec §6; can start against the contract)
Can run in parallel with: TODO 3, TODO 6
Difficulty: D2 — new admin page + one select
Touches: personal-data
Estimate: M — uncertainty: low

Context: admins need a screen to manage groups and to pick the protected group of the Leexi server.
Goal: admin page "Groupes" and a "Groupe protégé" select in the existing Leexi "Accès" window.
Scope: in — API client, types, page, route, nav entry (admin only), select, specs / out — any other server type.

Where: `apps-microservices/mcp-gateway-frontend/src/api/user-groups.ts` + spec, `src/types/user-group.ts`, `src/views/UserGroupsView.vue` + spec, `src/router/index.ts` (route `/admin/groups`, admin guard like the other admin routes), `src/components/layout/AppSidebar.vue` (admin nav entry), `src/components/servers/ServerAccessLevelsModal.vue` + spec (select above the level list).
Contract: spec §6. UI text in French: "Groupes", "Nouveau groupe", "Membres", "Ajouter un membre", "Groupe protégé", "Aucun". Own email: no remove button, label "(vous)".
Approach: copy the patterns of `server-access-levels.ts` and `ServerAccessLevelsModal.vue` (local error, admin-only, snap back on error). Show the API `error` message on failure.
Config / env: none.

Done when: specs cover list/create/rename/delete group, add/remove member, own-email lock, 409 message, select save and clear.
How to test: `npx vitest run src/api/user-groups.spec.ts src/views/UserGroupsView.spec.ts src/components/servers/ServerAccessLevelsModal.spec.ts`, `npx vue-tsc --noEmit -p tsconfig.app.json`, `npx eslint <changed files>`.

Checklist before commit:
- [ ] Specs first and passing
- [ ] vue-tsc and eslint clean on changed files (20 vitest files already fail on the base branch: not ours)
- [ ] Admin-only: no admin API call for non-admins
- [ ] `tsconfig.app.tsbuildinfo` not committed
- [ ] Commit references F3 TODO 5

### TODO 6 — mcp-leexi-service: enforce the protected group
Owner: claude          Status: done (opus high, 1 fix round)
Depends on: none (contract of spec §4)
Can run in parallel with: TODO 1, TODO 2, TODO 3, TODO 4, TODO 5
Difficulty: D3 — access control + search refill
Touches: auth, personal-data, external-api
Estimate: L — uncertainty: medium (Leexi list shape)

Context: mcp-leexi-service is the only place that sees call content, so it enforces spec §3 and §7.
Goal: transcript and summary refuse protected calls; search filters, refills and hides totals.
Scope: in — read the two headers, the rule of §3, the search of §7, tests / out — gateway.

Where: `apps-microservices/mcp-leexi-service/internal/transport/scope.go` (parse headers into the context like `AllowedParticipantsHeader`), `internal/tools/calls.go` + `calls_test.go`, `CLAUDE.md` of the service.
Contract:
- `transport.ProtectionFromContext(ctx) (protected []string, requester string, active bool)`; `active` = protected header non-empty. An unusable header gives `active` with an empty list, and every call is refused.
- `checkCallProtected(ctx, call) error`: nil when not active; otherwise the five steps of §3, in that order. Step 3 returns "call involves a protected participant"; steps 1 and 4 return "call participants could not be determined; access denied by the protected group".
- Repeated protected or requester headers are joined (`r.Header.Values`) before parsing; more than one requester value → no requester.
- `handleGetCallTranscript` and `handleGetCallSummary` call it after `checkCallParticipantAllowed`.
- `handleSearchCalls`: spec §7 when active; unchanged otherwise.
Approach: one helper returns the participants of a call (owner + `participating_users`), so TODO 8 can reuse it. Do not change `checkCallParticipantAllowed` here. Mark the 5-page ceiling with a `ponytail:` comment.
Config / env: none.

Done when: tests cover: not active; each of the five steps of §3; a fixture shaped like Leexi's docs (speaker uuid different from the user uuid); Boss owns but is not in `participating_users` → refused; speakers as plain strings, a non-string uuid, or a name without uuid and email → refused; repeated headers; search drops protected items, refills from the next page, stops at 5 extra pages, fetches a call when an item has no `participating_users` or no `speakers`, clamps `page` and `items`, drops an item whose fetch fails, output has no Leexi total, following `next_page` returns every visible call exactly once, `next_page` is null at the end and set at the 5-page ceiling, missing `data` → error.
How to test: `go test ./...` in `mcp-leexi-service` (fake Leexi HTTP server like the existing tests).

Checklist before commit:
- [ ] Tests first; each fail-closed case covered
- [ ] `go test ./...`, `go vet ./...`, `gofmt -l .` clean
- [ ] F2 tests unchanged and green
- [ ] Service CLAUDE.md documents the two headers and the search output
- [ ] Commit references F3 TODO 6

### TODO 7 — Docs: gateway CLAUDE.md
Owner: claude          Status: done (main session)
Depends on: TODO 2, TODO 3
Can run in parallel with: none
Difficulty: D1 — docs
Touches: none
Estimate: S — uncertainty: low

Context: the gateway CLAUDE.md documents F2's Leexi access rules; F3 adds groups and the protected group.
Goal: one bullet for user groups (API, guards) and one for the Leexi protected group (rule, headers, fail-closed, deploy order).
Scope: in — the gateway CLAUDE.md / out — code.
Where: `apps-microservices/mcp-gateway-service/CLAUDE.md`.
Contract: matches spec §3–§6.
Config / env: none.
Done when: the two bullets exist and no older bullet contradicts them.
How to test: read it against spec §3–§6.

Checklist before commit:
- [ ] Bullets match the code that shipped
- [ ] Commit references F3 TODO 7

### TODO 8 — mcp-leexi-service: F2 participant check and complete user list
Owner: claude          Status: done (sonnet high, 1 fix round)
Depends on: TODO 6 (its participants helper)
Can run in parallel with: TODO 5, TODO 7
Difficulty: D2 — access control, small change
Touches: auth, personal-data, external-api
Estimate: S — uncertainty: low

Context: the F2 check (`checkCallParticipantAllowed`) compares user UUIDs with `speakers[].uuid`, which are probably other ids, so `self` and `team` users may be refused their own transcripts. Separately, `FetchAllUsers` can return a partial user list without an error; a missing Boss would then not be protected (found in the TODO 3 review).
Goal: F2 uses the same "part of a call" as §3, and a user list that may be incomplete is an error.
Scope: in — those two functions and their tests / out — the gateway, the F3 rule.

Where: `apps-microservices/mcp-leexi-service/internal/tools/calls.go`, the file that holds `FetchAllUsers`, their tests, `CLAUDE.md` of the service.
Contract:
- `checkCallParticipantAllowed`: allowed when at least one allowed UUID is the owner or in `participating_users`; otherwise refused. No participant can be read → refused. The refusal text names no UUID.
- `FetchAllUsers`: a response without a `data` array → error. Read pages until `pagination.pages` when Leexi gives it, else until an empty page; never stop on a short page. Ending with fewer users than `pagination.count` → error. Keep a page ceiling; reaching it → error.
- Added after review: a transcript or summary body that is not a JSON object also goes through the F2 check; a search item whose own complete people list names a protected user and not the requester is dropped without a fetch.
Approach: reuse the helper of TODO 6. Delete `extractSpeakerUUIDs` if nothing uses it any more.
Config / env: none.

Done when: tests cover: docs-shaped call allowed for a participant and refused for others; owner only; no participants; a page without `data` → error; a short page followed by a full one is read to the end; the ceiling → error.
How to test: `go test ./...` in `mcp-leexi-service`.

Checklist before commit:
- [ ] Tests first
- [ ] `go test ./...`, `go vet ./...` clean
- [ ] Service CLAUDE.md states the rule
- [ ] Commit references F3 TODO 8 and F2

### TODO 9 — Gateway: four fixes found by the reviews
Owner: claude          Status: done (opus high)
Depends on: TODO 2, TODO 3
Can run in parallel with: TODO 6, TODO 8
Difficulty: D3 — authentication, small changes
Touches: auth, personal-data
Estimate: S — uncertainty: low

Context: the F3 reviews found gaps in older gateway code that F3 relies on. The user approved all four on 2026-12-15 (card q-16984fdf). One commit per fix.
Goal: the four fixes below, each with its own test.
Scope: in — these four / out — anything else in the token flow, the F2 rule, mcp-leexi-service.

Where: under `apps-microservices/mcp-gateway-service/internal`: `authserver/token_endpoint.go`; `gateway/leexi_level.go`; `api/server_access_level_handlers.go`; `repository/user_group_repo.go`; their tests.
Contract:
- A. `authorization_code` and `refresh_token` grants with an empty (after trim) user email → OAuth error `invalid_grant`, HTTP 400, no token issued, and one log line with the client id only. `client_credentials` is unchanged. Today such a token counts as its creator.
- B. Every F2 write of `X-Leexi-Allowed-Participants` first removes the same header in any letter case, so a static server header cannot override the computed level. At level `all`, where nothing is written, the static header stays.
- C. PUT and DELETE on an access level answer 403 when the caller's session email is empty or not printable ASCII, the same as `checkMemberEmail` (MySQL folds accents).
- D. `IsMember` is removed from `ProtectedGroupLookup`, from `UserGroupRepo` and from the tests. Membership = exact match of the lower-cased email in `Members`.
Approach: reuse `deleteHeader` (B) and `isPrintableASCII` (C).
Config / env: none.

Done when: tests cover: A each grant with an empty and a blank email, and a normal email still works; B a static header in another case never wins at `self` and `deny` (repeat the assertion, map order is random) and stays at `all`; C accented and empty caller on both methods; D the look-alike email case still refuses.
How to test: `go test ./...` in `mcp-gateway-service`.

Checklist before commit:
- [ ] Tests first
- [ ] `go test ./...`, `go vet ./...` clean, changed files gofmt-clean
- [ ] No email in the new log line
- [ ] One commit per fix, each referencing F3 TODO 9

### TODO 10 — Gateway: F2 refuses look-alike emails
Owner: claude          Status: done (sonnet high)
Depends on: TODO 9
Can run in parallel with: TODO 8
Difficulty: D2 — access control, two small guards
Touches: auth, personal-data
Estimate: S — uncertainty: low

Context: found in the TODO 9 review. The F2 level lookup and the server grants compare emails in SQL, and MySQL folds accents, so an account `ädmin@` gets the level or grant of `admin@`. The grant endpoint also lets an admin logged in as `ädmin@` grant access to `admin@`, which is then their own.
Goal: an email outside printable ASCII never matches another person's level, grant or Leexi user.
Scope: in — the two guards below / out — other servers' rules, existing rows, account creation.

Where: under `apps-microservices/mcp-gateway-service/internal`: `gateway/leexi_level.go`, `api/server_authorization_handlers.go`, their tests.
Contract:
- `EffectiveLeexiLevel`: an email that does not match `asciiEmailRe` → level `deny`, before any lookup.
- Grant add and remove: 403 when the caller's session email is empty or not printable ASCII, the same check as on access levels.
Approach: reuse `asciiEmailRe` and `isPrintableASCII`.
Config / env: none.

Done when: tests cover: an accented email and U+0130 at each level and with a grant → deny; a normal email unchanged; accented and empty caller on grant add and remove → 403, no row written.
How to test: `go test ./...` in `mcp-gateway-service`.

Checklist before commit:
- [ ] Tests first
- [ ] `go test ./...`, `go vet ./...` clean, changed files gofmt-clean
- [ ] Commit references F3 TODO 10
