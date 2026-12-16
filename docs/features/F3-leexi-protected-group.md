# F3 · Leexi access from the account-service groups
Not shipped yet (rewritten 2026-12-16) · project RAG-HP-PUB · level D3

## For everyone
- **Why:** with F2, anyone with "all calls" could also read the management's calls. Only the top group must have full access. An admin sees everything except the calls of a higher group they were not part of.
- **What it does now:**
  - Groups (CEO, Admin, Developpeur, User) and their members are managed in account-service.
  - For the Leexi server, an admin gives each group a rank and an access level. Rank 1 is the highest, and several groups can share a rank. A person in several groups gets the highest one.
  - The group gives the level, and hides every call of a higher group that the person was not part of.
  - A level set for one person wins over their group's level, but never shows a call of a higher group.
- **How to use it:**
  1. In account-service, create the groups and add the members. Each person must have signed in once.
  2. In the gateway, on the Leexi server's card, click "Accès" and fill in "Priorité des groupes".
  3. Check with an admin who is not in the top group: a top-group call they were not part of must not appear.
- **Limits:**
  - Nothing is hidden until the order is set.
  - "Part of a call" means owner or listed participant in Leexi.
  - A person of a higher group without a Leexi account is not protected.
  - Nobody can add or remove themselves from a group. Any gateway admin can still change the order; it is logged.
  - If account-service is down for more than 10 minutes, or a ranked group is deleted there, all Leexi calls are refused. For a deleted group, remove its row in "Accès" and save.
  - An older token without a Leexi filter keeps reading every call except those of higher groups, until it is edited.

## For Claude
- **Files (mcp-gateway-service):**
  - `internal/accountdir/`: cached client of the account-service directory.
  - `internal/gateway/group_access.go`: the rule. `leexi_level.go`: level and headers.
  - `internal/db/models.go`, `internal/repository/server_group_level_repo.go`: table `server_group_levels`.
  - `internal/api/server_group_level_handlers.go`: `/api/v1/server-group-levels`.
  - `internal/app/app.go`: wiring, covered by `TestGroupAccessWired`.
- **Files (account-service-backend):** `internal/api/admin_group_handlers.go`: 403 on one's own membership.
- **Files (mcp-gateway-frontend):** `ServerAccessLevelsModal.vue`, `api/server-group-levels.ts`. The "Groupes" page is removed.
- **Files (mcp-leexi-service, live since 2026-12-15):** `internal/tools/calls.go`, `internal/transport/scope.go`, `internal/leexi/users.go`.
- **Incident of 2026-12-15:** the first version (#959) migrated gateway models onto `user_groups` and `user_group_members`, which account-service owns in the same MySQL database. The gateway exited at boot (Error 1068), every MCP route answered 502, and production was rolled back. The local test had missed it because its database had no account-service tables. `TestConnectBesideAccountService` now replays it; it needs `MCP_TEST_MYSQL_DSN` and does not run in CI.
- **Decisions:** groups are read through the API, not in SQL. Order and level stay in the gateway. Every doubt refuses. No super-admin and no bypass. Protected search returns whole Leexi pages and `next_page`, without a total.
- **Cut (ponytail):** groups on other servers, an audit table, drag-and-drop ordering.
- **Verified by:** Go tests (`TestGroupAccess*`, `TestLeexiProtectedHeaders`, `TestServerGroupLevel*`, `accountdir`), mutation tests in both reviews, the boot test on MySQL 8.4.13 (2026-12-16), vitest for the window.
- **Deployment and rollback:** spec §7. Order: account-service-backend, mcp-gateway-service, mcp-gateway-frontend, then the groups, then the order. Do not roll back to the first F3 image: it does not start.
- **Left / watch:**
  1. Form of `speakers` on calls where nobody speaks (spec §7). Settle it before the order is set.
  2. If Leexi fails while one call of a search is checked, that call is left out with only a server log.
  3. F2 search asks Leexi only for calls where the user is a listed participant, so a call they own without being listed may be missing from it.
  4. After a Leexi server is enabled again or its URL changes, it is registered for an instant without its tool prefix, so a call in that instant gets no Leexi header.
  5. Specs: `docs/superpowers/specs/2026-12-15-leexi-account-groups-design.md`, and `2026-12-14-leexi-protected-group-design.md` for the headers and the call rule.
