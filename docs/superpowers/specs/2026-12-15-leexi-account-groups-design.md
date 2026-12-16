# F3 rework — Leexi access from the account-service groups

Status: built, reviewed and tested locally 2026-12-16, not deployed (see `2026-12-15-leexi-account-groups-passation.md`) · Board: RAG-HP-PUB / F3 · Level: D3
Branch: `fix/mcp-gateway-group-tables`, from `features/poc`
Replaces, in `2026-12-14-leexi-protected-group-design.md`: §2.1, §2.3, §2.4, §5, §6 and the "requester in G" part of §3. Its header contract (§4), call rule (§3) and search rule (§7) stay.

## 1. Problem

The F3 gateway created its own `user_groups` and `user_group_members` tables. account-service-backend already owns tables with these names, in the same MySQL database, with other columns. On 2026-12-15 the gateway failed at boot with `Error 1068: Multiple primary key defined` on `user_group_members`, and every MCP route answered 502. Production was rolled back.

account-service already manages groups and serves them on `GET /internal/directory`. A second group store is not needed.

## 2. Decisions (product owner, 2026-12-15)

1. Groups and members live in account-service only. The gateway stores their order and Leexi level.
2. Order: CEO, then Admin, then Developpeur and User at the same rank. A person in several groups gets the highest one.
3. The highest group gives the Leexi level **and** the hiding.
4. An individual level (`server_access_levels`) wins over the group level. It never shows a call of a higher group.
5. The group level wins over a server authorization (grant).
6. The gateway reads the groups through the account-service API, with a cache.
7. An account-service admin cannot add or remove their own email in a group.

## 3. The rule

Configuration, per Leexi server: a list of (group, rank, level). Rank 1 is the highest. Several groups can share a rank.

**Rank of a person** = the smallest rank among their configured groups. No configured group = below every rank.

**Level of a person**, first match wins:
1. individual level row;
2. level of their highest group. If groups of the same rank have different levels, the most restrictive one applies (`deny` < `self` < `team` < `all`);
3. today's rule: grant = `all`, else Leexi account = `self`, else `deny`.

**Hiding**: a call that involves a person of a strictly higher rank is visible only when the requester is part of it. It is AND-ed with the level. "Part of a call" and the requester (end user, else creator of the token or client) are defined in the previous spec, §3.

| Requester | Sees |
|---|---|
| CEO (rank 1, `all`) | every call |
| Admin (rank 2, `all`) | every call, except a call with a CEO that the Admin is not part of |
| Developpeur, User (rank 3, `self`) | their own calls |
| User with individual level `all` | calls of rank 3 and of people without a group; calls with a CEO or Admin only when part of them |

**Server gate**: steps 1 and 2 also decide access to the server, as individual levels do today (`levelDecides`): `deny` hides it, any other level opens it even below `min_role`.

**Nothing configured** for a server: no group lookup, no hiding. The directory is never read for such a server, so an account-service outage cannot affect it.

**Fails closed**: when a server is configured and the directory is unavailable, or a configured group no longer exists, or no requester email is known, Leexi calls are refused.

## 4. Data model (gateway, GORM AutoMigrate)

```
server_group_levels   server_id char(36) PK, group_id char(36) PK,
                      rank_no int NOT NULL, level varchar(8) NOT NULL,
                      created_by varchar(255), created_at
```

The column is `rank_no` because `RANK` is a reserved word in MySQL 8.

Removed from the gateway code: models `UserGroup`, `UserGroupMember`, `ServerProtectedGroup`. No DROP in any database: `user_groups` and `user_group_members` belong to account-service, and the failed boot stopped before it created `server_protected_groups`.

## 5. Admin API (gateway, admin-only)

| Method + path | Body | Success | Errors |
|---|---|---|---|
| GET `/api/v1/server-group-levels?server_id=` | — | 200 `{"groups":[{"id","name","member_count"}],"levels":[{"group_id","rank","level"}]}` | 400 no server_id, 502 directory unavailable |
| PUT `/api/v1/server-group-levels` | `{"server_id","levels":[{"group_id","rank","level"}]}` replaces the whole list; `[]` removes it | 204 | 400 (missing `levels`, rank < 1 or above 2147483647, unknown level, duplicate group, server not Leexi), 404 server or group, 502 |

Each PUT logs one line: `[groups] <actor> set group levels of server <id>: <group_id>=<rank>/<level> ...`.
Removed: `/api/v1/user-groups*` and `/api/v1/server-protected-groups`.

Accepted risk: a gateway admin can change the order in their own favour. The log line records it. F3 accepted the same risk for the protected group.

## 6. Components

- `internal/accountdir` (new): client of `GET /internal/directory`. Cache-aside: fresh for 60 s; on error the last copy serves until it is 10 min old, then an error.
- `repository.ServerGroupLevelRepo` (new): list and replace the rows of a server.
- `gateway.GroupAccess` (new): the rule of §3. It implements the existing `AccessLevelLookup` around `ServerAccessLevelRepo`. The server gate, the consent screens, the Leexi level and the token filter cap already call that interface, so they follow the group without any change.
- mcp-leexi-service: no change. It receives the members of all higher groups in `X-Leexi-Protected-Participants`.

Rejected: reading the tables of account-service in SQL (couples the gateway to a schema it does not own); storing order and level in account-service (puts Leexi rules in a service shared by every app).

## 7. Deployment and rollback

1. Read-only check: `SHOW CREATE TABLE user_groups`. The failed boot may have changed `name` to varchar(100) and `created_by` to NOT NULL. account-service's AutoMigrate should restore `name` at its next start; TODO 1 verifies this on MySQL 8.
2. account-service-backend, then mcp-gateway-service, then mcp-gateway-frontend.
3. Create the four groups and their members in account-service. Each person must have signed in once.
4. Set the order in the Leexi "Accès" window. Before this step nothing is hidden.

On 2026-12-15 a read-only check of 50 real calls found that every `owner` (50/50) and `participating_users` (51/51) id is a `GET /users` id. The form of `speakers` is settled: calls without speakers have `[]`, never `null` (50 calls), and 63 of 63 of them also had no speakers when opened one by one (2026-12-16). mcp-leexi-service judges them on owner and participants, without a second request (#965).

Before step 4, list the scope tokens and OAuth2 clients whose Leexi filter mode is `none`. Their level is checked only when they are created or edited, so they keep reading every call except those of higher groups, even when the group of their creator gives `self`. Edit or delete the ones that should not.

Rollback: the previous image runs with the new table present. It applies no hiding, so disable the Leexi server first when an order is set.

## 8. Out of scope

- Groups on servers other than Leexi.
- `audit_logs`: account-service and the gateway also share this table name. Broken when both services create it (checked 2026-12-16 on a local shared MySQL): each model adds NOT NULL columns that the other does not fill, so every insert of both services fails with Error 1364. account-service ignores the error. Confirmed in production, fixed by B1: account-service uses `account_audit_logs` (`2026-12-16-audit-log-shared-table-design.md`).

## 9. TODOs

Order: 1, then 2 and 3 and 6 in parallel, then 4, then 5, then 7. Owner of all TODOs: claude, unless reassigned.
Go TODOs run `go test ./...`, `go vet ./...` and `gofmt -l .` in their service.

### TODO 1 — Gateway: remove the F3 group store, add `server_group_levels`
Owner: claude          Status: done (opus high, 989a2f3)
Depends on: none
Can run in parallel with: TODO 6
Difficulty: D3 — fixes the production boot failure
Touches: migration
Estimate: M — uncertainty: low

Context: the gateway's AutoMigrate tries to alter two tables owned by account-service and exits at boot.
Goal: the gateway boots on a database where account-service already created its tables, and does not alter them.
Scope: in — models, AutoMigrate list, repositories, handlers, routes, wiring, tests of the removed code / out — group rule, new API, frontend.

Where (under `apps-microservices/mcp-gateway-service/internal`): `db/models.go`, `db/mysql.go`, `db/mysql_test.go`, `repository/user_group_repo.go` and its test (delete), new `repository/server_group_level_repo.go` and test, `repository/server_repo.go` (server delete cascade), `api/user_group_handlers.go` and its test (delete), `api/handler.go`, `api/server_handlers.go`, `app/app.go`.
Contract:
- `db.ServerGroupLevel{ServerID, GroupID string; Rank int (column rank_no); Level, CreatedBy string; CreatedAt time.Time}`, table `server_group_levels`.
- `NewServerGroupLevelRepo(*gorm.DB)`; `ListByServer(serverID string) ([]db.ServerGroupLevel, error)` ordered by rank then group id; `Replace(serverID string, rows []db.ServerGroupLevel) error` in one transaction.
- Deleting a server deletes its rows.
- `isPrintableASCII`, `writeInternalErr`, `errCallerIdentity` stay available: other handlers use some of them.
Approach: in `gateway/leexi_level.go`, keep `ProtectedGroupLookup` compiling but unwired; TODO 3 replaces it.
Config / env: none.

Done when: `TestNoAccountServiceTables` fails if a migrated gateway model uses `user_groups` or `user_group_members`; `TestServerGroupLevelRepo` covers list order, replace, replace with an empty list, server delete.
How to test: `go test ./...`. Then on a throwaway `mysql:8.0` container: run account-service's AutoMigrate, insert one group and one member, run the gateway's `Connect` twice, compare `SHOW CREATE TABLE` of both tables before and after. First run the same steps on the old code and keep the 1068 error as proof. Last, run account-service's AutoMigrate after the old gateway code and record whether `user_groups` is restored.

Checklist before commit:
- [ ] Failure reproduced on the old code, gone on the new code
- [ ] Both account-service tables identical before and after the gateway boot
- [ ] Tests, vet, gofmt clean
- [ ] Temporary reproduction tests (`zz_repro_test.go`, 2 files) deleted
- [ ] Commit references F3 TODO 1

### TODO 2 — Gateway: account-service directory client
Owner: claude          Status: done (sonnet high, 1 fix round, 721c8ff)
Depends on: none
Can run in parallel with: TODO 1, TODO 6
Difficulty: D2 — small HTTP client with a cache
Touches: auth, personal-data
Estimate: S — uncertainty: low

Context: the gateway needs the groups and member emails that account-service serves on `GET {ACCOUNT_INTERNAL_URL}/internal/directory` with header `X-Admin-Token`. Response: `{"users":[...],"groups":[{"id","name","description","members":["email"]}]}`.
Goal: a cached, concurrency-safe client.
Scope: in — package and tests / out — any use of it.

Where: new `internal/accountdir/client.go` and `client_test.go`.
Contract: `type Group struct{ID, Name string; Members []string}` with lower-cased emails; `New(baseURL, token string) *Client`; `(*Client) Groups() ([]Group, error)`. HTTP timeout 5 s. Fresh 60 s. On error the last copy serves until 10 min after its fetch, then the error is returned. After a failed refresh, wait 10 s before the next try, so an outage does not add 5 s to each call. Non-200, invalid JSON or a missing `groups` key is an error. Empty URL or token is an error.
Approach: mutex and timestamps, with an injectable clock for tests. Same behaviour as `agent-task-manager-backend/crates/server/src/directory.rs`, plus the 10 min limit.
Config / env: existing `ACCOUNT_INTERNAL_URL`, `ACCOUNT_INTERNAL_TOKEN`.

Done when: tests cover fresh, refresh, stale served, stale too old, retry wait, 401, bad JSON, missing `groups`, token header sent.
How to test: `go test -race ./internal/accountdir/`.

Checklist before commit:
- [ ] Tests first; race detector clean
- [ ] No token or email logged
- [ ] vet, gofmt clean
- [ ] Commit references F3 TODO 2

### TODO 3 — Gateway: the group rule
Owner: claude          Status: done (opus high, reviewed 2026-12-16, 41b582d)
Depends on: TODO 1 (`ServerGroupLevelRepo`), TODO 2 (`Groups()`)
Can run in parallel with: TODO 6
Difficulty: D3 — access control
Touches: auth, personal-data
Estimate: M — uncertainty: low

Context: the highest account-service group of a person decides their Leexi level and which calls are hidden from them (§3).
Goal: level and hiding come from the groups, everywhere levels are read today.
Scope: in — `GroupAccess`, the change in `leexiProtection`, wiring, tests / out — HTTP API, mcp-leexi-service.

Where: new `internal/gateway/group_access.go` and test; `internal/gateway/leexi_level.go`, `leexi_protected_test.go`, `gateway.go`, `scoped_gateway.go`; `internal/app/app.go`.
Contract:
- `NewGroupAccess(levels AccessLevelLookup, rows <ListByServer>, dir <Groups>) *GroupAccess`.
- `Level(serverID, email string) (string, bool, error)`: §3 steps 1 and 2; `found=false` leaves step 3 to the callers. A row in step 1 returns before any group lookup.
- `HigherMembers(serverID, email string) (emails []string, configured bool, err error)`: people whose own highest rank is strictly above the requester's. It replaces `ProtectedGroupLookup`.
- `leexiProtection`: not configured = no header; configured and no requester email = error; no higher member = no header. The Leexi UUID resolution, malformed UUID, empty user list and "member without a Leexi user" log stay as they are.
- A configured group missing from the directory is an error in both methods.
- An email outside printable ASCII matches no member. Compare in Go, never in SQL.
- One `GroupAccess` value is passed to `gw.SetAccessLevels` and `authSrv.SetAccessLevels`. The admin handlers of individual levels keep the plain repo.
Config / env: none.

Done when: tests cover each line of the §3 table; a person in CEO and User = CEO; same rank with different levels; individual level beats group; group beats grant; no group with a grant = `all` without higher calls; directory error and missing group refuse Leexi; a server with no rows never calls the directory; token path uses the creator; consent screen and token cap follow the group; look-alike email.
How to test: `go test ./internal/gateway/ ./internal/authserver/ ./internal/api/`.

Checklist before commit:
- [ ] Tests first; each fail-closed case covered
- [ ] Existing level tests unchanged and green
- [ ] No email or UUID list logged
- [ ] Wiring in `app.go` covered by a check, because a missing call turns the rule off silently
- [ ] Commit references F3 TODO 3

### TODO 4 — Gateway: admin API for the order
Owner: claude          Status: done (sonnet high, reviewed 2026-12-16)
Depends on: TODO 1, TODO 2
Can run in parallel with: TODO 3, TODO 6
Difficulty: D2 — one admin resource
Touches: auth
Estimate: S — uncertainty: low

Context: admins set the order and level of the account-service groups for a Leexi server.
Goal: the two endpoints of §5.
Scope: in — handler, routes, `isAdminOnly`, wiring, tests / out — group and member management, UI.

Where: new `internal/api/server_group_level_handlers.go` and test; `internal/api/handler.go`, `internal/api/server_handlers.go`, `internal/app/app.go`.
Contract: §5 exactly. Error body `{"error":"<message>"}`. 503 when not wired. GET: `groups` is the whole directory and `levels` is every stored row. A configured group that no longer exists is therefore in `levels` but not in `groups`, so the UI can show it.
Approach: copy the structure of `server_access_level_handlers.go`, including its Leexi check on the server.
Config / env: none.

Done when: tests cover every status code of §5, a missing `levels` key, `[]`, a non-admin caller (403) and the log line.
How to test: `go test ./internal/api/ -run TestServerGroupLevel`.

Checklist before commit:
- [ ] Tests first
- [ ] Admin-only tested with a non-admin caller
- [ ] vet, gofmt clean
- [ ] Commit references F3 TODO 4

### TODO 5 — Frontend: order of the groups in the "Accès" window
Owner: claude          Status: done (sonnet high, reviewed, 1 fix round)
Depends on: TODO 4 (contract of §5)
Can run in parallel with: TODO 6
Difficulty: D2 — one form, one page removed
Touches: none
Estimate: M — uncertainty: low

Context: the "Groupe protégé" select and the "Groupes" page used the removed API.
Goal: edit the order and level of the groups of a Leexi server.
Scope: in — the window, API client, types, specs, removal of the page, route and sidebar entry / out — group management (done in account-service).

Where (under `apps-microservices/mcp-gateway-frontend/src`): `components/servers/ServerAccessLevelsModal.vue` and spec; new `api/server-group-levels.ts` and spec; delete `views/UserGroupsView.vue`, `api/user-groups.ts`, `types/user-group.ts` and their specs; `router/index.ts`; `components/layout/AppSidebar.vue`.
Contract: a table "Priorité des groupes": group name, member count, rank (number, empty = not ranked), level (existing `ACCESS_LEVEL_LABELS`), one "Enregistrer" button. A configured group that no longer exists shows "Groupe supprimé" and can be removed. A load error shows the message and no table, never an empty order. Saving asks for confirmation when a ranked group is removed or its rank changes. UI text in French.
Config / env: none.

Done when: specs cover load, load error, save, same rank twice, removed group, confirmation, API error.
How to test: `npx vitest run` on the changed specs, `npx vue-tsc --noEmit -p tsconfig.app.json`, `npx eslint <changed files>`.

Checklist before commit:
- [ ] Specs first and passing; vue-tsc and eslint clean on changed files
- [ ] No reference left to the removed API or page
- [ ] `tsconfig.app.tsbuildinfo` not committed
- [ ] Commit references F3 TODO 5

### TODO 6 — account-service: no change of one's own membership
Owner: claude          Status: done (sonnet high, 15103b9)
Depends on: none
Can run in parallel with: TODO 1, TODO 2, TODO 3, TODO 4, TODO 5
Difficulty: D2 — small authorization guard
Touches: auth
Estimate: S — uncertainty: low

Context: groups now give access to Leexi calls. Today an account-service admin can add themself to the CEO group.
Goal: 403 when the target email is the caller's own, on add and remove, for every group.
Scope: in — the two handlers and tests / out — group create, rename, delete.

Where: `apps-microservices/account-service-backend/internal/api/admin_group_handlers.go`, `admin_group_handlers_test.go`, the service `CLAUDE.md`.
Contract: `writeJSONErr(w, 403, "own_membership", "you cannot change your own group membership")`. Compare after trim, case-insensitive. An empty or non-printable-ASCII caller or target email is refused too (403 for the caller, 400 for the target): MySQL folds accents, so a look-alike could reach the caller's row.
Known limit: an admin can still delete and recreate a group; the audit log records it since B1 (see `audit_logs` in §8).
Config / env: none.

Done when: tests cover own email on add and remove, another case, spaces, an accented variant, another person still works.
How to test: `go test ./internal/api/ -run Group`.

Checklist before commit:
- [ ] Tests first
- [ ] Account-service admin UI shows the 403 message (read the code; no change expected)
- [ ] vet, gofmt clean
- [ ] Commit references F3 TODO 6

### TODO 7 — Docs
Owner: claude          Status: done (2026-12-16)
Depends on: TODO 1 to TODO 6
Can run in parallel with: none
Difficulty: D1 — docs
Touches: none
Estimate: S — uncertainty: low

Context: the service docs describe the removed group store.
Goal: docs match the shipped code.
Scope: in — `apps-microservices/mcp-gateway-service/CLAUDE.md`, `docs/features/F3-leexi-protected-group.md`, a "replaced by" line in the 2026-12-14 spec / out — code.
Where: the three files above.
Contract: rule of §3, API of §5, deployment of §7 with the limit on existing tokens, and the incident of 2026-12-15 with its cause. Code comments that say only a `server_access_levels` row decides (`gateway/access_gate.go`, `gateway/scoped_gateway.go`, `gateway/leexi_level.go`, `authserver/server_access.go`) must say "individual level, else group level".
Config / env: none.
Done when: `grep -rn "server_protected_groups\|/api/v1/user-groups"` in the gateway docs finds only the history.
How to test: read against §3 to §7.

Checklist before commit:
- [ ] No text contradicts the code
- [ ] Commit references F3 TODO 7
