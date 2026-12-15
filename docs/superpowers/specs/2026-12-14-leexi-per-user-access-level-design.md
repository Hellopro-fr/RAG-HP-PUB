# Per-user access level per MCP server (Leexi first): design

Board task: F2 (project RAG-HP-PUB). Level: D3. Base branch: `origin/features/poc` (commit 352b41853).
Service: `apps-microservices/mcp-gateway-service` (Go) + `apps-microservices/mcp-gateway-frontend` (Vue 3 / Vite).
No change in `apps-microservices/mcp-leexi-service`: it already enforces `X-Leexi-Allowed-Participants`.

## 1. Problem

A gateway admin can read every Leexi call. Today (`origin/features/poc`) three paths give "all calls":

1. A `server_authorizations` row on the Leexi server: `requestHeadersFor` Step 0 sends no participant header.
2. An admin whose email has no Leexi match (or the Leexi lookup fails): `tryAutoSelfLeexi` falls through
   to the token/client filter, and filter `none` sends no header.
3. An `mcp_…` scope token (no end-user email) with Leexi filter `none`. Any admin can create one.

Goal: an admin sets, per user and per server, an access level that has absolute priority over role,
`min_role`, grants and token filters. v1 covers the Leexi server only. The table is keyed per server,
so a later service only adds its own meaning of the levels.

## 2. Decisions (board F2, answered 2026-12-14)

- Levels: `deny`, `self`, `team`, `all`.
- Absolute priority both ways: `deny` blocks even an admin; `self`/`team`/`all` open a server even below `min_role`.
- Who sets levels: any gateway admin, never on their own email (create, change or delete).
- v1 service: Leexi only. The API refuses a row on a server whose `tool_prefix` is not `leexi`.
- Scope tokens: when a token or OAuth2 client includes the Leexi server, its Leexi filter is capped by the
  creator's effective level. Existing tokens are not changed.

## 3. Data model

New GORM model in `internal/db/models.go`, added to `AutoMigrate` in `internal/db/mysql.go`:

```go
const (
    AccessLevelDeny = "deny"
    AccessLevelSelf = "self"
    AccessLevelTeam = "team"
    AccessLevelAll  = "all"
)

type ServerAccessLevel struct {
    ServerID  string    `gorm:"type:char(36);primaryKey" json:"server_id"`
    Email     string    `gorm:"type:varchar(255);primaryKey" json:"email"`
    Level     string    `gorm:"type:varchar(8);not null" json:"level"`
    CreatedBy string    `gorm:"type:varchar(255);not null;default:''" json:"created_by"`
    CreatedAt time.Time `gorm:"type:datetime(3);autoCreateTime" json:"created_at"`
    UpdatedAt time.Time `gorm:"type:datetime(3);autoUpdateTime" json:"updated_at"`
}
func (ServerAccessLevel) TableName() string { return "server_access_levels" }
```

`server_authorizations` does not change. `ServerAuthorizationRepo.IsAuthorized` keeps its meaning
("full access"), because the gate, the consent screens, the Zoho admin escalation and the hellodata
`X-End-User-Granted` header all read it that way. A level row never goes through `IsAuthorized`.

## 4. Resolution rules

### 4.1 Effective Leexi level of an email (one function, used by 4.2 and 4.4)

`effectiveLeexiLevel(email, serverID)`, in this order:
1. Level lookup error → `deny` (fail closed, logged).
2. A `server_access_levels` row → its level.
3. A `server_authorizations` row on `serverID` → `all` (today's Step 0).
4. The email matches a Leexi user → `self` (today's auto-self).
5. Otherwise → `deny`. This closes path 2: an admin with no Leexi match no longer falls through.

### 4.2 Leexi participant header (`requestHeadersFor`, Leexi branch)

- Request with an end-user email: compute 4.1, then
  - `deny` → deny sentinel `00000000-0000-0000-0000-000000000000`;
  - `self` → the user's Leexi UUID (no match → sentinel);
  - `team` → `ResolveTeamMembers([user.team_uuid])` (no team → the user's own UUID; error → sentinel);
  - `all` → no header.
  The token/client Leexi filter is not read on this path (today auto-self already overrides it).
- Request without email (scope token, client_credentials): the token filter, as today (`resolveLeexiParticipants`).

The Step 0 bypass must not skip the level: a `server_access_levels` row is read before Step 0 for the Leexi
backend. Other backends keep Step 0 as is.

Behaviour change to announce: an admin with no Leexi account loses all-calls access until an admin
gives them an `all` row. A user who holds a grant and gets a `self` row is restricted (row wins).

### 4.3 Server gate (visibility and call)

`GateOrGrantAllowsEmail` (and so `FilterServersByGate`, the runtime gate and the consent screens) reads
the level row first:
- row `deny` → false, whatever the role, the grant or `min_role` (an empty `min_role` included);
- row `self`/`team`/`all` → true;
- no row or nil lookup → today's rule; lookup error → false.

### 4.4 Creator cap on tokens and OAuth2 clients

On create and update of a scope token or OAuth2 client whose `server_ids` include a server with
`tool_prefix = leexi`, compute 4.1 for the creator email (`auth.UserEmailFromContext`), then:
- `all` → any Leexi filter mode is accepted;
- `team` → accepted modes: `creator`, `self` (OAuth2 only), `teams` with exactly the creator's own team UUID;
- `self` → accepted modes: `creator`, `self` (OAuth2 only);
- `deny` → the request is refused.
Refused → HTTP 400 `{"error": "leexi filter exceeds your Leexi access level (<level>)"}`.
`none` counts as "all calls", so only a creator with `all` can save it.

## 5. Admin API

Registered next to `/api/v1/server-authorizations` in `internal/api/handler.go`, same admin-only guard:

- `GET /api/v1/server-access-levels?server_id=<id>` → `200 {"levels": [ServerAccessLevel...]}`
- `PUT /api/v1/server-access-levels` body `{"server_id", "email", "level"}` → `200` with the row (upsert)
- `DELETE /api/v1/server-access-levels/{server_id}/{email}` → `204`

Errors: `400` invalid level, empty email or unknown server; `400` server `tool_prefix` is not `leexi`;
`403 {"error": "you cannot change your own access level"}` when `email` equals the caller email
(case-insensitive); `503` when the repository is not wired. `created_by` = caller email.

## 6. Rejected options

- B: a generic policy engine with a per-service level catalogue. No second service needs it yet.
- C: only close path 2. Gives no per-user control.

## 7. Residual risks

- Leexi is identified only by `tool_prefix == "leexi"`. An admin can register the mcp-leexi-service URL under another
  prefix (or edit the prefix); calls through that server get no header and no creator cap, and mcp-leexi-service reads an
  absent header as unrestricted. Accepted for v1 (decision 2026-12-14): registering servers is admin-only. Robust fix if
  needed: mcp-leexi-service denies on an absent header and the gateway sends an explicit `all` marker.
- Existing `mcp_…` tokens with filter `none` keep reading all calls. Audit them once with
  `SELECT id, name, created_by FROM scope_tokens WHERE leexi_filter_mode = 'none'` on the gateway DB, then
  revoke or edit them. Out of scope for the code. (Table name from `db.ScopeToken`: verify `TableName()`.)
- An admin can still raise another admin's level. Accepted (q4: "any admin, not on self").
- One extra indexed DB read per Leexi call (no cache, so a change applies on the next call).

## 8. TODOs

Run all Go commands from `apps-microservices/mcp-gateway-service`, all frontend commands from
`apps-microservices/mcp-gateway-frontend`. Work on a branch made from `origin/features/poc`.
Each TODO uses the standard "Checklist before commit" of the team spec format; additions are listed per TODO.
The runnable gates are in `.unlazy/F2/gates/leaf-todo-<n>.md`; they win over the Gates lines below.

### TODO 1 — Model and repository for `server_access_levels`
Owner: unassigned          Status: todo
Depends on: none
Can run in parallel with: none (TODOs 2–5 use its contract)
Difficulty: D1 — one table, additive
Touches: migration
Estimate: S — uncertainty: low

Context: per-user access levels need a table. It sits beside `server_authorizations` and never changes it.
Goal: the `ServerAccessLevel` model, its AutoMigrate entry and a repository.
Scope: in — model, constants, AutoMigrate, repo + tests / out — any use of the repo.

Where: `internal/db/models.go`, `internal/db/mysql.go`, new `internal/repository/server_access_level_repo.go` + `_test.go`.
Contract: model and constants exactly as in section 3. Repository:
```go
func NewServerAccessLevelRepo(d *gorm.DB) *ServerAccessLevelRepo
// Level returns (level, true, nil) for a row, ("", false, nil) for no row, ("", false, err) on a DB error.
func (r *ServerAccessLevelRepo) Level(serverID, email string) (string, bool, error)
func (r *ServerAccessLevelRepo) Upsert(row *db.ServerAccessLevel) error // insert or update level + created_by
func (r *ServerAccessLevelRepo) Delete(serverID, email string) error
func (r *ServerAccessLevelRepo) ListByServer(serverID string) ([]db.ServerAccessLevel, error)
func ValidAccessLevel(level string) bool // in package db
```
Approach: copy the style of `server_authorization_repo.go` and its test setup. Unlike `IsAuthorized`,
`Level` must return the DB error (callers fail closed on it). Compare emails the same way grants do.
Config / env: none

Done when: `TestServerAccessLevelRepo_*` cover row, no row, upsert overwrite, delete, list, and a closed-DB error.
How to test: `go test ./internal/repository/ -run ServerAccessLevel -v`

Gates:
- CHECK: `go test ./internal/repository/ -run ServerAccessLevel` EXPECT: exit 0
- CHECK: `go vet ./internal/db/ ./internal/repository/` EXPECT: exit 0
- CHECK: `grep -n "ServerAccessLevel{}" internal/db/mysql.go` EXPECT: one match

Checklist additions: migration by AutoMigrate checked on a local MySQL boot if available, else N/A with reason.
"Risky? feature flag" N/A: additive table, unused until TODO 2.

### TODO 2 — Level-first Leexi participant header
Owner: unassigned          Status: todo
Depends on: TODO 1 (repo contract)
Can run in parallel with: TODO 3, TODO 4, TODO 6
Difficulty: D3 — decides which calls a user reads
Touches: auth, personal-data
Estimate: M — uncertainty: low (code paths read)

Context: `requestHeadersFor` in `internal/gateway/scoped_gateway.go` builds `X-Leexi-Allowed-Participants`.
Today Step 0 (grant) and the admin fall-through in `tryAutoSelfLeexi` can send no header (all calls).
Goal: for requests with an end-user email, the header comes only from the effective level (spec 4.1, 4.2).
Scope: in — Leexi branch of `requestHeadersFor`, `injectLeexiHeader`, `tryAutoSelfLeexi`, a new
`EffectiveLeexiLevel` / out — Ringover, Zoho, BDD, hellodata branches; the server gate (TODO 3).

Where: `internal/gateway/scoped_gateway.go`, new `internal/gateway/leexi_level.go` + `leexi_level_test.go`, wiring in `internal/app/app.go`.
Contract:
```go
type AccessLevelLookup interface { Level(serverID, email string) (string, bool, error) }
func (sg *ScopedGateway) SetAccessLevels(l AccessLevelLookup)
// EffectiveLeexiLevel implements spec 4.1. Exported: TODO 4 calls it for the creator cap.
func (sg *ScopedGateway) EffectiveLeexiLevel(ctx context.Context, email, serverID string) string
```
Approach: in `requestHeadersFor`, for a backend with `ToolPrefix == leexiToolPrefix` and an email on ctx,
run the level path before Step 0. Keep identity forwarding (`injectAgentIdentity`) first. Reuse
`leexiAdmin.FindUserByEmail` and `leexiAdmin.ResolveTeamMembers`. Every error → deny sentinel. A nil
`AccessLevelLookup` behaves as "no row".
Config / env: none

Done when: table test `TestLeexiLevelHeader` covers: row deny/self/team/all; team with no team_uuid; grant
without row → no header; grant + row self → own UUID; admin with no Leexi match and no row → sentinel;
level lookup error → sentinel; no email → token filter unchanged.
How to test: `go test ./internal/gateway/ -run 'LeexiLevel|Leexi' -v`, then `go test ./...`

Gates:
- CHECK: `go test ./internal/gateway/ -run LeexiLevel` EXPECT: exit 0
- CHECK: `go test ./...` EXPECT: exit 0
- CHECK: `go vet ./...` EXPECT: exit 0

Checklist additions: log lines carry the level and mode only, never the participant UUID list.

### TODO 3 — Level row first in the server gate
Owner: unassigned          Status: todo
Depends on: TODO 1 (repo contract), TODO 2 (`AccessLevelLookup` interface)
Can run in parallel with: TODO 4, TODO 6
Difficulty: D3 — visibility of servers for every user
Touches: auth
Estimate: S — uncertainty: low

Context: `GateOrGrantAllowsEmail` in `internal/gateway/access_gate.go` decides who sees and calls a server
(runtime and OAuth2 consent screens via `FilterServersByGate`).
Goal: a level row wins (spec 4.3).
Scope: in — `GateOrGrantAllowsEmail`, `FilterServersByGate`, their callers / out — `Neo4jAccess` (Leexi is
not a restricted backend), `IsAuthorized`.

Where: `internal/gateway/access_gate.go` + `access_gate_test.go`; callers from `grep -rn "GateOrGrantAllowsEmail\|FilterServersByGate" internal/`.
Contract: add a final parameter `levels AccessLevelLookup` to both functions; nil keeps today's behaviour.
Approach: level check first, before the empty-`min_role` shortcut, so `deny` also hides a public server.
Lookup error → false.
Config / env: none

Done when: `TestGateLevelRow` covers deny with admin role, deny with empty min_role, self below min_role,
no row (unchanged), nil lookup (unchanged), lookup error.
How to test: `go test ./internal/gateway/ ./internal/authserver/ -v -run 'Gate|Level'`, then `go test ./...`

Gates:
- CHECK: `go test ./internal/gateway/ -run GateLevelRow` EXPECT: exit 0
- CHECK: `go test ./...` EXPECT: exit 0

Checklist additions: none.

### TODO 4 — Admin API for access levels + creator cap on tokens
Owner: unassigned          Status: todo
Depends on: TODO 1, TODO 2 (`EffectiveLeexiLevel`)
Can run in parallel with: TODO 3, TODO 6
Difficulty: D3 — admin write path and token creation
Touches: auth
Estimate: M — uncertainty: low

Context: admins need to set levels; a restricted admin must not get around their level with a token.
Goal: the endpoints of spec section 5 and the cap of spec 4.4.
Scope: in — new handlers, route registration, cap in scope-token and OAuth2-client create/update / out — UI.

Where: new `internal/api/server_access_level_handlers.go` + `_test.go`, `internal/api/handler.go`,
`internal/api/token_handlers.go`, `internal/api/oauth2_handlers.go`, `internal/api/leexi_filter.go`.
Contract: HTTP exactly as spec section 5. Cap:
```go
// capLeexiFilter returns a non-nil error (HTTP 400 message) when mode/teamUUIDs exceed level.
func capLeexiFilter(level, mode string, teamUUIDs []string, creatorTeamUUID string, forOAuth2 bool) error
```
Approach: copy `server_authorization_handlers.go` for guard, JSON and errors. Self-edit check compares
emails case-insensitively. The cap runs only when `server_ids` contain a server with `tool_prefix = leexi`
(read the server rows through the existing server repo). Call the cap after `resolveLeexiFilterForCreate`.
Config / env: none

Done when: `TestServerAccessLevelHandlers` and `TestCapLeexiFilter` cover: PUT/GET/DELETE happy path; PUT own email → 403; DELETE own email → 403; bad level → 400;
non-Leexi server → 400; `capLeexiFilter` table (all/team/self/deny × none/users/teams/creator/self);
token create with `none` by a `self` creator → 400; token without the Leexi server → not capped.
How to test: `go test ./internal/api/ -run 'AccessLevel|CapLeexi' -v`, then `go test ./...`

Gates:
- CHECK: `go test ./internal/api/ -run AccessLevel` EXPECT: exit 0
- CHECK: `go test ./internal/api/ -run CapLeexi` EXPECT: exit 0
- CHECK: `go test ./...` EXPECT: exit 0

Checklist additions: refusal paths log no more personal data than `server_authorization_handlers.go` does.

### TODO 5 — Access-level panel in the gateway frontend
Owner: unassigned          Status: todo
Depends on: TODO 4 (HTTP contract)
Can run in parallel with: none
Difficulty: D1 — one panel, admin only
Touches: none
Estimate: S — uncertainty: low

Context: admins set levels from the server details of the Leexi server.
Goal: list, add/change and delete rows for one server. UI text in French.
Scope: in — API client, type, panel in `ServerDetailsModal.vue` shown only when `tool_prefix === 'leexi'` / out — other servers.

Where: new `src/api/server-access-levels.ts` + `.spec.ts`, new `src/types/server-access-level.ts`,
`src/components/servers/ServerDetailsModal.vue`.
Contract: consumes spec section 5. Labels: `Aucun accès`, `Ses appels`, `Appels de son équipe`, `Tous les appels`.
Approach: copy `src/api/server-authorizations.ts` and its spec. Show the API error text on 400/403.
Config / env: none

Done when: the API spec tests list/put/delete and error mapping; the panel is hidden for non-Leexi servers.
How to test: `npm test -- server-access-levels`, `npm run type-check`, `npm run lint`

Gates:
- CHECK: `npm test -- server-access-levels` EXPECT: exit 0
- CHECK: `npm run type-check` EXPECT: exit 0
- CHECK: `npm run lint` EXPECT: exit 0

Checklist additions: a row on the viewer's own email shows the edit controls disabled.

### TODO 6 — Docs: gateway CLAUDE.md
Owner: unassigned          Status: todo
Depends on: none (write from this spec; adjust after TODOs 2–4 if a contract changed)
Can run in parallel with: TODO 2, TODO 3, TODO 4
Difficulty: D0 — docs only
Touches: none
Estimate: S — uncertainty: low

Context: `apps-microservices/mcp-gateway-service/CLAUDE.md` documents the Leexi filter (Conventions) and
the endpoints (API Endpoints). Both change.
Goal: document `server_access_levels`, the resolution order of spec 4.1–4.4 and the three endpoints.
Scope: in — that file / out — feature doc (written at ship time).

Where: `apps-microservices/mcp-gateway-service/CLAUDE.md`.
Contract: none.
Approach: edit the existing Leexi bullet under Conventions; add the endpoints to the API table.
Config / env: none

Done when: the Leexi bullet names the level table and states that a row wins over role, grant and filter.
How to test: read the diff.

Gates:
- CHECK: `grep -c "server_access_levels" CLAUDE.md` EXPECT: 2 or more

Checklist additions: none.

### TODO 7 — No empty Leexi header on the token path
Owner: claude          Status: todo
Depends on: TODO 3 (both edit internal/gateway; run after it is committed)
Can run in parallel with: TODO 4, TODO 5
Difficulty: D2 — one guard, fail-open fix
Touches: auth
Estimate: S — uncertainty: low

Context: added 2026-12-14 after the TODO 2 review. mcp-leexi-service reads an empty `X-Leexi-Allowed-Participants`
as unrestricted (`transport/scope.go`, `raw == ""`). On requests without an end-user email (scope tokens,
client_credentials), `resolveLeexiParticipants` can return UUID lists that contain only empty strings
(modes `users`/`creator` with a stored empty UUID, mode `teams` whose members all have an empty UUID).
The join then gives `""` and the call reads every Leexi call.
Goal: the token path never emits an empty participant value; empty entries are dropped, and an empty result sends the deny sentinel.
Scope: in — the no-email Leexi path in `internal/gateway/leexi_level.go` (`resolveLeexiParticipants` or its caller) / out — the email path (TODO 2), stored token data.

Where: `internal/gateway/leexi_level.go` (or `scoped_gateway.go` if `resolveLeexiParticipants` lives there) + `internal/gateway/leexi_level_test.go`.
Contract: no signature change.
Approach: filter empty strings once, right before the join; reuse the TODO 2 helper if one exists.
Config / env: none

Done when: `TestLeexiTokenPathDropsEmpty` covers: mode users with `[""]` → sentinel; mode users with `["", "u-1"]` → `u-1`; mode teams whose members all have an empty UUID → sentinel.
How to test: `go test ./internal/gateway/ -run TestLeexiTokenPathDropsEmpty -v`, then `go test ./...`

### TODO 8 — Raw scope-token value only for its creator
Owner: claude          Status: todo
Depends on: TODO 4 (both edit internal/api/token_handlers.go; run after it is committed)
Can run in parallel with: TODO 5, TODO 7
Difficulty: D3 — secret exposure, admin behaviour change
Touches: auth, secrets
Estimate: S — uncertainty: low

Context: added 2026-12-14 after the TODO 4 review (decision: hide others' raw tokens). `GET /api/v1/tokens` and the
single-token GET return the decrypted raw value of every scope token to every admin (`token_handlers.go` ~:56-68,
`ListAll`). An admin restricted to Leexi level `self` can copy another admin's Leexi token with filter `none` and read
every call, so the per-user level does not hold for admins.
Goal: the raw token value is returned only to the token's creator (`created_by`, case-insensitive). Other callers get the
same JSON without the raw value (field omitted or empty, the same shape for list and get).
Scope: in — list and get token responses, their tests, and the gateway frontend if it reads the raw value of a token it
did not create (show "—" or hide the copy button) / out — the create response (the creator always gets it), OAuth2
client secrets, the token data in the DB.

Where: `internal/api/token_handlers.go` (+ the token DTO file if the raw field lives there), `internal/api/*token*_test.go`;
`apps-microservices/mcp-gateway-frontend/src/**` only if a view breaks on a missing raw value.
Contract: no new endpoint; the raw-value field becomes absent/empty for non-creators.
Approach: one helper that blanks the raw value unless `strings.EqualFold(token.CreatedBy, callerEmail)`; apply it in list and get.

Done when: `TestTokenRawValueOwnerOnly` covers: creator sees the raw value in list and get; another admin sees no raw value in
list and get; create response unchanged.
How to test: `go test ./internal/api/ -run TestTokenRawValueOwnerOnly -v`, then `go test ./...`

### TODO 9 — OAuth2 client secret only for its creator
Owner: claude          Status: todo
Depends on: TODO 8 (same package, same pattern; run after it is committed)
Can run in parallel with: TODO 5
Difficulty: D3 — secret exposure, admin behaviour change
Touches: auth, secrets
Estimate: S — uncertainty: low

Context: added 2026-12-14 after the TODO 8 report (decision: same rule as scope tokens). `oauth2_handlers.go` returns the
decrypted client secret (`DecryptSecret`) to every admin in list, get, update and revoke (~:60, :297, :485, :530).
An admin at Leexi level `self` can copy another admin's OAuth2 client that has Leexi filter `none` and read every call.
Goal: a decrypted OAuth2 client secret is returned only to the client's creator (case-insensitive on the stored creator
email). Others get the same JSON without the secret. Same rule and helper style as TODO 8 (`rawTokenFor`).
Scope: in — every OAuth2 client response that returns the decrypted secret, its test, the frontend only if a view breaks on
a missing secret / out — the create response (the creator always gets it), scope tokens (TODO 8), stored data.
Note: OAuth2 clients have no regenerate/rotate endpoint (checked 2026-12-14); the 4th response is revoke.
DCR clients are stored with an empty creator, so no admin sees their secret after this change (fail-closed, same as TODO 8).

Where: `internal/api/oauth2_handlers.go`, new `internal/api/oauth2_secret_owner_test.go`.
Contract: no new endpoint; the secret field becomes absent/empty for non-creators.
Done when: `TestOAuth2SecretOwnerOnly` covers list, get, update and revoke for creator and non-creator, and create unchanged.
How to test: `go test ./internal/api/ -run TestOAuth2SecretOwnerOnly -v`, then `go test ./...`

### TODO 10 — No self-grant through server-authorizations
Owner: claude          Status: done (sonnet high)
Depends on: TODO 4 (reuses `isPrintableASCII`)
Can run in parallel with: none
Difficulty: D2 — one handler, one guard, auth path
Touches: auth
Estimate: S — uncertainty: low

Context: added 2026-12-14 after the whole-branch review (decision: refuse self-grant on every server). A grant resolves to
Leexi level `all` when the user has no level row (rule 4.1). `POST /api/v1/server-authorizations` had no own-email check, so
an admin could grant themselves and read every Leexi call, which defeats "never on their own email".
Goal: `handleCreateServerAuthorization` refuses a grant on the caller's own email, on every server.
Scope: in — the create handler and its test / out — list and delete of grants (deleting your own grant only lowers access),
existing grant rows.

Where: `internal/api/server_authorization_handlers.go`, `internal/api/server_authorization_handlers_test.go`.
Contract: POST returns 400 `{"error":"email must be printable ASCII"}` when the trimmed email has a byte outside 0x21–0x7E,
and 403 `{"error":"you cannot grant yourself access"}` when `strings.EqualFold(email, caller)`; otherwise unchanged.
Approach: same order as the level PUT handler: trim, printable-ASCII check, EqualFold against `auth.UserEmailFromContext`.

Done when: `TestServerAuthorizationNoSelfGrant` covers: own email → 403 and no row; own email in other case → 403;
`own\u0001` → 400; another email → 201. Seen red before the fix.
How to test: `go test ./internal/api/ -run TestServerAuthorizationNoSelfGrant -v`, then `go test ./...`

### TODO 11 — "Accès" button on the server card
Owner: claude          Status: done (sonnet medium)
Depends on: TODO 5
Can run in parallel with: none
Difficulty: D1 — frontend only, moves an existing panel
Touches: none
Estimate: S — uncertainty: low

Context: added 2026-12-14 after the user checked F2 locally: the access-level panel should open from a button on the
server card, next to "Supprimer", not from inside the "Détails" window.
Goal: an admin-only "Accès" icon button on the card of the Leexi server opens the access-level panel in its own modal;
the panel is removed from ServerDetailsModal.
Scope: in — move the panel (same API calls, labels, own-row lock, error handling) into a new modal, the card button, the
view wiring, the component tests / out — backend, the API client, other servers.

Where: new `src/components/servers/ServerAccessLevelsModal.vue` + `ServerAccessLevelsModal.spec.ts`,
`src/components/servers/ServerCard.vue`, `src/views/ServersView.vue`, `src/components/servers/ServerDetailsModal.vue`
(remove the panel) + `ServerDetailsModal.spec.ts` (drop or move the panel tests).
Contract: ServerCard emits `accessLevels(serverId)`; the button shows only when `isAdmin && server.tool_prefix === 'leexi'`,
with title "Accès" and the card's existing icon-button style.
Done when: tests prove the button shows for admin+Leexi, is absent for non-admin and for other servers, and the new modal
lists rows and locks the viewer's own row; ServerDetailsModal no longer calls the access-level API.
How to test: `npx vitest run src/components/servers src/api/server-access-levels.spec.ts`, `npm run type-check`, eslint on the changed files.
