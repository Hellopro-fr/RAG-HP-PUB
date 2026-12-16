# B1 · Audit log: one table per service
Date 2026-12-16 · level D3 · kind bug · decisions: board card q-0ae30ff1

## 1. Problem
No audit entry has been stored since 2026-05-04, in mcp-gateway-service and in account-service-backend. Admin actions, group member changes included, leave no trace in the database. The lost entries cannot be recovered.

## 2. Root cause
Both services use the same MySQL database and the same table name, `audit_logs`, with different columns.

- mcp-gateway-service (model of 2026-04-09) requires `user_email`, `action`, `response_status`.
- account-service-backend (model of 2026-05-04) requires `event`.

Each AutoMigrate adds its NOT NULL columns. Neither service fills the columns of the other, so MySQL in strict mode refuses every insert (Error 1364).

Evidence in production (2026-12-16, read-only query): `strict` = 1; required columns without default = `user_email,action,response_status,event`; last entry = 2026-05-04 14:01:48. The same failure was reproduced locally on a shared MySQL with both services.

It stayed unseen because account-service discards the insert error (`internal/app/routes.go`, `internal/app/app.go`), and the gateway only logs it.

`audit_logs` is the only table name that both services migrate. The login tables differ: GORM names the account-service ones `o_auth2_*`.

## 3. Decisions
1. account-service uses its own table, `account_audit_logs`. The gateway keeps `audit_logs` and its entries from before 2026-05-04. Rejected: one shared table with optional columns, because each audit page would show the other service's entries half empty and the coupling would remain.
2. The gateway makes the leftover column `event` optional at startup. It does not drop it: no data is deleted. The other leftover columns are already optional.
3. The gateway hides secrets before it stores a request body, in the same change. Today an `X-Api-Key` inside `auth_headers`, an `api_key` field, and the second `token` of a request are stored in clear text.
4. One entry per MCP request is kept, as today. Nothing deletes old entries: measure the table one week after the deployment.

## 4. Out of scope
Deletion of old entries, changes to the audit pages, the tool name and the author in MCP entries, recovery of lost entries, a second database.

## 5. Deployment and rollback
1. account-service-backend first. It creates `account_audit_logs` and no longer touches `audit_logs`.
2. mcp-gateway-service second. It makes `event` optional, then recording starts. This first start rebuilds the table (about 20 s for 262,000 rows on a busy test machine) and waits for open transactions on it: do not deploy during a database backup.

The other order also works for the gateway: a restart of the old account-service does not make `event` required again (checked with both real services on MySQL 8.0.46, see TODO 4).

Check after the deployment: add and remove a test member in a group, change something in the gateway, then look at both audit pages. The gateway log must not show `[audit] failed to insert audit log`.

Rollback: both previous images start with the new table and the optional column present. After a rollback of account-service, its own entries are lost again (old fault), and the gateway keeps recording.

After one week: `SELECT COUNT(*), MIN(created_at) FROM audit_logs WHERE resource_type = 'mcp' AND created_at > '2026-12-16'`.

## 6. TODOs
Owner of all TODOs: claude, unless reassigned. TODO 1, 2 and 3 touch different files and can run in parallel. TODO 4 comes last.

### TODO 1 — account-service: own audit table, and log insert errors
Owner: claude          Status: done
Depends on: none
Can run in parallel with: TODO 2, TODO 3
Difficulty: D2 — new table in production, small code change
Touches: migration
Estimate: S — uncertainty: low

Context: account-service-backend shares its MySQL database with mcp-gateway-service, and both migrate `audit_logs`. Every insert fails, and the error is discarded.
Goal: account-service records its audit entries in its own table, and a failed insert is visible in its log.
Scope: in — table name, insert error log / out — copy of old rows (there are none from this service), audit page, other discarded errors.

Where (under `apps-microservices/account-service-backend/internal`): `db/models.go`, `app/app.go`, `app/routes.go`, new `db/models_test.go` (no build tag), `db/mysql_test.go` (expected table name of the audit table only).
Contract:
- `func (AuditLog) TableName() string { return "account_audit_logs" }`. Columns do not change.
- Both audit closures (`catAudit`, `groupAudit`) log a failed insert as `[audit] failed to insert audit log: <error>`. The admin action still succeeds. No email in the log line.
Approach: one small helper in package `app` used by both closures. MySQL index names are per table, so the existing index tags stay.
Config / env: none.

Done when:
- `TestAuditTableName` fails if a model migrated by account-service is named `audit_logs`.
- `TestInsertAuditLogsError` fails if the insert error is discarded.
How to test: `go test ./internal/db/ ./internal/app/`, `go vet ./internal/...`, `gofmt -l internal` (compare with HEAD: older files may already be listed).

Checklist before commit:
- [ ] Both tests written first, seen failing, then passing
- [ ] Packages above green, vet clean, no new gofmt entry
- [ ] No personal data in the new log line
- [ ] Diff touches only the files above

### TODO 2 — Gateway: `event` no longer blocks inserts
Owner: claude          Status: done
Depends on: none (deploy order: after TODO 1, see §5)
Can run in parallel with: TODO 1, TODO 3
Difficulty: D3 — schema change on a production table at startup
Touches: migration
Estimate: S — uncertainty: low

Context: production `audit_logs` still has the column `event varchar(32) NOT NULL`, created by account-service. The gateway never fills it, so every insert fails with Error 1364.
Goal: after one start of the gateway, its audit inserts succeed and the old rows are unchanged.
Scope: in — one startup step, tests / out — drop of columns or indexes, change of the `AuditLog` model.

Where (under `apps-microservices/mcp-gateway-service/internal/db`): `mysql.go`, `account_service_test.go`.
Contract:
- In `Connect`, after AutoMigrate, next to the `mcp_headers` step: if `audit_logs` has a required (NOT NULL) column `event`, run `ALTER TABLE audit_logs MODIFY event varchar(32) NULL`. On error, log a warning and continue, like the `mcp_headers` step: a missing audit entry must not stop the gateway.
- `accountServiceTables` also lists `account_audit_logs`, so that `TestNoAccountServiceTables` guards it.
Approach: the step reads `information_schema` and runs the ALTER only once. An ALTER at each start would wait for every open transaction on the table (review finding, 2026-12-16). A fresh database has no `event` column and skips it.
Config / env: none.

Done when: `TestConnectRepairsSharedAuditTable` (real MySQL, needs `MCP_TEST_MYSQL_DSN`) starts from the production shape of `audit_logs` (columns of both services, one old gateway row), shows that an insert fails before `Connect`, then that it succeeds after it, that the old row is unchanged, and that a second `Connect` works.
How to test: `go test ./internal/db/` with `MCP_TEST_MYSQL_DSN` set to a throwaway MySQL 8.0 on 127.0.0.1, then `go vet ./...` and `gofmt -l internal/db`.

Checklist before commit:
- [ ] Test seen failing before the fix on MySQL 8.0, then passing
- [ ] `TestConnectBesideAccountService` still passes on the same MySQL
- [ ] No row and no column deleted
- [ ] Diff touches only the two files

### TODO 3 — Gateway: hide secrets in stored request bodies
Owner: claude          Status: done
Depends on: none
Can run in parallel with: TODO 1, TODO 2
Difficulty: D3 — secrets
Touches: secrets
Estimate: S — uncertainty: low

Context: the audit middleware stores the body of each admin write, up to 10 KB. `sanitizeBody` searches text: it hides only the first match of a fixed list of keys, and only when the value is a string.
Goal: no value under a sensitive key reaches the table.
Scope: in — `sanitizeBody`, and since 2026-12-16 (review findings, approved by the owner) the stored error responses the length of stored values, and the author (`user_email`, always empty before: audit wraps the sign-in middleware, so `auth.WithUserEmail` passes the email back) / out — what is audited, the audit page.

Where (under `apps-microservices/mcp-gateway-service/internal/auth`): `audit.go`, `audit_test.go`.
Contract: `sanitizeBody(body string) string`
- Valid JSON: at any depth, objects and arrays included, replace the whole value of a sensitive key with `"***"`, whatever its type. Other values stay, large numbers included.
- A key is sensitive when its lower-case form, without `-` and `_`, contains `password`, `secret`, `token`, `authorization`, `apikey`, `credential`, `cookie` or `privatekey`, or ends with `headers`, `env` or `args` (amended 2026-12-16: the first list missed the real fields `mcp_env`, `default_env` and `extra_env`).
- Anything else (cut at 10 KB, or not JSON): store `[body not recorded: not valid JSON or over 10 KB]`. A partial body cannot be checked.
- Empty body: stays empty.
- The response body stored for a status of 400 or more goes through the same function. A plain-text error becomes the placeholder.
- `action`, `resource_type`, `resource_id`, `request_method`, `request_path` and `ip_address` are cut to the size of their column, and invalid UTF-8 is replaced: MySQL refuses the whole entry otherwise (Error 1406).
Approach: `encoding/json` with `UseNumber`, and one recursive function. Known limit, in a comment: a secret inside the value of another key, such as a token in a `url`, is not detected.
Config / env: none.

Done when: `TestSanitizeBody_*` covers a header map, `api_key`, the same key twice, a nested array, a non-string value, upper case, `args`, a cut body, a non-JSON body and an unchanged harmless body. `TestAuditMiddleware_PreservesFullBody` still passes.
How to test: `go test ./internal/auth/ -race`, `go vet ./internal/auth/`, `gofmt -l internal/auth`.

Checklist before commit:
- [ ] Tests written first, seen failing, then passing
- [ ] Only fake values in the tests
- [ ] The handler still receives the full, unchanged body
- [ ] Diff touches only the two files

### TODO 4 — Check both services together, then the docs
Owner: claude          Status: done
Depends on: TODO 1, TODO 2, TODO 3
Can run in parallel with: none
Difficulty: D1
Touches: none
Estimate: S — uncertainty: low

Goal: proof that both services record entries in one shared database, and docs that match.
Where: `apps-microservices/mcp-gateway-service/CLAUDE.md`, `apps-microservices/account-service-backend/CLAUDE.md`, `docs/features/F3-leexi-protected-group.md` (its point about `audit_logs`), `docs/superpowers/specs/2026-12-15-leexi-account-groups-design.md` (§8).
Approach: on a local MySQL 8.0, start the old versions of both services to get the production shape, then the new account-service, then the new gateway. Add a group member, change a server, and read both tables.

Done when: each table has the new entry, and the docs name both tables and the deploy order.
How to test: the local run above, with its result in the report.

Checklist before commit:
- [ ] Local run done with both real services, result reported
- [ ] Everything started for the run is stopped
- [ ] No secret and no personal data in the docs
