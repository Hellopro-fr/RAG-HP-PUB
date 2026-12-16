# Passation — F3 rework: Leexi access from the account-service groups

Date: 2026-12-15 · Branch: `fix/mcp-gateway-group-tables`, from `features/poc` · PR #964 into `features/poc`
Spec (source of truth, 7 TODOs): `2026-12-15-leexi-account-groups-design.md`, same folder

## 1. Where it stands

All TODOs are done. The whole branch is reviewed and was run locally in a browser on 2026-12-16 (details in `docs/features/F3-leexi-protected-group.md`). Left: the PR to `features/poc`, then the deployment (spec §7).

| TODO | State |
|---|---|
| 1. Gateway boot fix, table `server_group_levels` | Done, reviewed (`989a2f301`) |
| 2. Cached client of the account-service directory | Done, reviewed (`721c8ffd9`) |
| 3. The group rule | Done, reviewed (`41b582d8c`) |
| 4. Admin API for the order | Done, reviewed |
| 5. Frontend: order in the "Accès" window | Done, reviewed |
| 6. account-service: nobody changes their own membership | Done, reviewed (`15103b9db`) |
| 7. Docs | Done |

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

1. TODO 3 was reviewed on 2026-12-16: PASS, no sabotage left, 30 of 30 mutants caught by the tests. Its commit keeps `wip` and `NOT REVIEWED` in its message because it was already pushed.
2. Review the whole branch and run it locally, then open the PR to `features/poc`.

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

On 2026-12-15 a read-only check of 50 real calls found that every `owner` (50/50) and `participating_users` (51/51) id is a `GET /users` id. The form of `speakers` is settled: calls without speakers have `[]`, never `null` (50 calls), and 63 of 63 of them also had no speakers when opened one by one (2026-12-16). mcp-leexi-service judges them on owner and participants, without a second request (#965).

Before step 4, list the scope tokens and OAuth2 clients whose Leexi filter mode is `none`. Their level is checked only when they are created or edited, so they keep reading every call except those of higher groups, even when the group of their creator gives `self`. Edit or delete the ones that should not.

## 6. Open points

- The gateway tests do not run in CI, so the test that protects against this crash runs only by hand. Separate task.
- That test (`TestNoAccountServiceTables`) does not follow GORM relations (`belongs-to`, `many2many`). No current model has one.
- `audit_logs` is also shared by the two services. Broken when both services create it (checked 2026-12-16 on a local shared MySQL): each model adds NOT NULL columns that the other does not fill, so every insert of both services fails with Error 1364. account-service ignores the error. Production not checked. Separate task.
- A member or admin whose email is not printable ASCII cannot be managed through the group endpoints. The number of such users is unknown.
- A higher-group member without a Leexi account is not protected. Only the count is logged.
- mcp-leexi-service: the #960 deployment failed, the #961 one succeeded (2026-12-15). No real call was tested after it.
