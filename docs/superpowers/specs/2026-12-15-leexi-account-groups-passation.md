# Passation — F3 rework: Leexi access from the account-service groups

Date: 2026-12-15 · Branch: `fix/mcp-gateway-group-tables`, from `features/poc` · No PR yet
Spec (source of truth, 7 TODOs): `2026-12-15-leexi-account-groups-design.md`, same folder

## 1. Where it stands

**Do not deploy this branch yet.** TODO 3 has not been reviewed, and TODOs 4 and 5 are missing: there is no way to set the order of the groups, and the frontend still calls removed routes.

| TODO | State |
|---|---|
| 1. Gateway boot fix, table `server_group_levels` | Done, reviewed (`989a2f301`) |
| 2. Cached client of the account-service directory | Done, reviewed (`721c8ffd9`) |
| 3. The group rule | Code written, 4/4 checks pass, **not reviewed** (`wip` commit) |
| 4. Admin API for the order | Not started |
| 5. Frontend: order in the "Accès" window | Not started, depends on 4 |
| 6. account-service: nobody changes their own membership | Done, reviewed (`15103b9db`) |
| 7. Docs | Not started, last |

## 2. Why this work exists

The first F3 version (#959) created gateway tables named `user_groups` and `user_group_members`. account-service owns tables with these names in the same MySQL database. On 2026-12-15 the gateway stopped at boot (`Error 1068: Multiple primary key defined`) and every MCP route answered 502. Production was rolled back to the version before F3.

**Until this branch ships, do not rebuild the gateway from `features/poc`: it still holds the code that crashes.** Never roll back to the first F3 image either.

## 3. Decisions already made by the product owner

Do not reopen them. Details: spec §2 and §3.

- Groups live in account-service. The gateway stores only their order and Leexi level.
- CEO, then Admin, then Developpeur and User at the same rank. The highest group of a person wins.
- The highest group gives the level and the hiding of calls.
- An individual level wins over the group level, but never shows a call of a higher group.
- The group level wins over a server authorization.
- Groups are read through the API with a cache: fresh for 60 s, last copy used for up to 10 min, then refusal.

## 4. Next steps

1. **Review TODO 3.** It decides who sees which calls. Main file: `internal/gateway/group_access.go`.
   The work was interrupted during a test that breaks the code on purpose. One sabotage was left (`if false && !exists`, so a deleted group no longer blocked access). It was found and removed, and the checks pass again. The production diff was read and a search found no other one. Read the test files with the same care.
2. When it passes, remove the `wip` status (spec TODO 3, this file).
3. TODO 4, then TODO 5, then TODO 7. Each TODO in the spec is self-contained.
4. Review the whole branch, then open the PR to `features/poc`.

Checks of TODO 3, from `apps-microservices/mcp-gateway-service`:

```bash
go test ./internal/gateway/ -run 'TestGroupAccess|TestLeexiProtectedHeaders' -count=1
go test ./internal/app/ -run TestGroupAccessWired -count=1
go vet ./...
go test ./... -count=1
```

`TestConnectBesideAccountService` (`internal/db`) is skipped without `MCP_TEST_MYSQL_DSN`. Give it a throwaway local `mysql:8.0` only.

## 5. Deployment, when everything is ready

Follow spec §7. Short version:

1. Read-only check on the shared database: `SHOW CREATE TABLE user_groups;`. The failed boots probably changed `name` to varchar(100) and `created_by` to NOT NULL. A restart of account-service restores both (tested on a local MySQL 8).
2. Deploy account-service-backend, then mcp-gateway-service, then mcp-gateway-frontend.
3. Create the four groups and their members in account-service.
4. Set the order in the Leexi "Accès" window. **Before this step, nothing is hidden.**

Before step 4, check on a real call that the `owner` and `participating_users` ids of Leexi match `GET /users`. This was never verified, and the hiding depends on it.

## 6. Open points

- The gateway tests do not run in CI, so the test that protects against this crash runs only by hand. Separate task.
- That test (`TestNoAccountServiceTables`) does not follow GORM relations (`belongs-to`, `many2many`). No current model has one.
- `audit_logs` is also shared by the two services. It works today. Separate task.
- A member or admin whose email is not printable ASCII cannot be managed through the group endpoints. The number of such users is unknown.
- A higher-group member without a Leexi account is not protected. Only the count is logged.
- The Cloud Run deployment of mcp-leexi-service (#960, #961) was not checked after the merge.
