# MCP qualification — read-only access to supplier qualification and lead matching

Date: 2026-12-11 · Board task: RAG-HP-PUB / F1 · Level: D3 (cross-repo, access control)

## 1. Why

The BO already reads a CLIENT supplier's qualification sheet, its matched leads and the
scores of a quote request through one class, `OpenclawCible` (+ trait `OpenclawSignaux`),
deployed in prod on 2026-11-13. Nobody can reach that data from an LLM today. This feature
exposes the three READ methods as MCP tools through `mcp-gateway-service`, for admins first;
the user grants named users later from the gateway, with no code change.

## 2. Scope

In:
- BO endpoint `/admin/mcp/qualification/` (PHP 7.4, beside `/admin/mcp/hellodata/`), three
  actions that call `OpenclawCible::cible`, `leadsMatches`, `scores`. No SQL of its own.
- Go service `apps-microservices/mcp-qualification-service` (MCP Streamable HTTP), a trimmed
  copy of `mcp-hellodata-service`.
- Root `docker-compose.yml` block, profile `mcp`, `expose` only.

Out (cut on purpose):
- `qualifier`, `matcher`, `etatMatching`: they start paid LLM jobs on signaux-api or need its
  secret. Add later as a separate feature if asked.
- CSV / download links, cache, filter trees, campaign tools (hellodata features not needed).
- Gateway code beyond TODO 6. Correction (whole-branch review, 2026-12-11): the gateway
  restricts access, posts `X-End-User-*` headers, live-fetches `tools/list` and refreshes the
  admin catalog only for `tool_prefix = "hellodata"` (branch `features/poc`). A `qualif` row
  alone got no identity, so every call was refused. TODO 6 extends those paths to `qualif`.
- Cloud Run deploy workflow (hellodata has `deploy-mcp-hellodata-service.yml`): not asked;
  add when the service must leave the VM.
- A shared Go package with hellodata: two users do not justify it (rule of three).

Anti-goal: a non-admin, non-granted gateway user must never see or call these tools.

## 3. Approaches considered

| | Approach | Trade-off | Decision |
|---|---|---|---|
| A | Go wrapper, trimmed copy of `mcp-hellodata-service` | ~450 lines, stdlib only, same access re-check and ops habits as a reviewed live service | **Chosen** |
| B | Python FastAPI wrapper | Most repo services are Python, but no MCP template with the access re-check exists; more deps | Rejected |
| C | No wrapper, BO PHP speaks MCP itself | Laziest, but the gateway would call Ecritel directly: the Docker-network boundary that protects the unsigned identity headers disappears | Rejected |

Patterns: Adapter (Go client wraps the BO REST contract) and Facade (each BO action wraps one
`OpenclawCible` call). Nothing else.

## 4. Architecture

```
claude.ai / agent ──OAuth──▶ mcp-gateway-service ──(X-End-User-Email/Role/Granted)──▶
  mcp-qualification-service :8598 /mcp   (services-net only)
      ──Bearer QUALIF_TOKEN──▶ BO https://…/admin/mcp/qualification/index.php?action=…
            ──▶ new OpenclawCible($link, 'mcp_qualification') ──▶ BO MySQL (read only)
```

Access (decided by the gateway, re-checked by the service on every call):
- Gateway server row: `min_role = admin`, `tool_prefix = qualif` (prefix set by the user at
  registration; the service names tools WITHOUT prefix).
- Service rule, copied from `mcp-hellodata-service/internal/acces`: refuse without
  `X-End-User-Email`; accept `X-End-User-Role: admin` or `X-End-User-Granted: true` (exact).
- The service is reachable only on the Docker network (`expose`, never `ports`): that boundary is
  what makes the unsigned headers trustworthy.

## 5. Contracts

### 5.1 BO REST contract (TODO 1 provides, TODO 3 consumes)

`POST {QUALIF_BASE_URL}/index.php?action=<name>` · header `Authorization: Bearer <token>` ·
JSON body ≤ 256 KB · answer always `{"code": <http>, "response": <payload>}`.

| action | body | 200 `response` |
|---|---|---|
| `cible` | `{"id_societe": int>0, "version"?: int>0}` | the array returned by `OpenclawCible::cible()` as is |
| `leads_matches` | `{"id_societe": int>0, "verdicts"?: ["DANS_CIBLE"\|"ENTRE_DEUX"\|"HORS_CIBLE"\|"ECARTE"\|"ERREUR"], "version"?: int>0, "archives"?: bool, "limite"?: 1..1000, "decalage"?: int>=0}` | the array returned by `leadsMatches()` as is |
| `scores` | `{"id_demande": int>0}` | the array returned by `scores()` as is |

Errors (`response = {"erreur": <code>, "message": <text>}`; never a raw MySQL message):

| http | erreur | when |
|---|---|---|
| 401 | `non_autorise` | missing/invalid Bearer, or `MCP_QUALIF_TOKEN` not set (closed by default) |
| 404 | `action_inconnue` | unknown action |
| 413 | `charge_trop_grande` | body > 256 KB |
| 400 | `json_invalide` | body is not a JSON object |
| 400 | `parametre_invalide` | `InvalidArgumentException` from `OpenclawCible` (bad id, unknown verdict) |
| 404 | `introuvable` | method returned `null` and `erreurs()` is empty (no active sheet, unknown version, request outside the system) |
| 500 | `erreur_bdd` | method returned `null` and `erreurs()` is not empty (details go to `error_log` only) |

### 5.2 MCP tools (TODO 3 provides; the LLM sees `qualif_<name>`)

| tool | arguments | notes |
|---|---|---|
| `cible` | `id_societe` (integer, required), `version` (integer) | supplier qualification sheet + criteria |
| `leads_matches` | `id_societe` (required), `verdicts` (array of the 5 enum values), `version`, `archives` (boolean), `limite` (1–200, default 50), `decalage` (≥0) | tool caps `limite` at 200 to protect the LLM context (my call; the BO allows 1000) |
| `scores` | `id_demande` (integer, required) | step of a quote request + candidate scores |

Tool result: `content: [{type: "text", text: <BO response JSON>}]`. A BO error becomes an MCP
tool error whose text starts with the BO `erreur` code (e.g. `introuvable: …`).

## 6. Config

- BO (Ecritel): `MCP_QUALIF_TOKEN` read with `getenv`, same mechanism as `MCP_HELLODATA_TOKEN`.
- Service: `MCP_PORT` (default 8598), `QUALIF_BASE_URL` (required), `QUALIF_TOKEN` (required);
  the service refuses to start without the two required values.
- Same token value on both sides. Never commit it.

## 7. Risks

1. BO DB link (mostly resolved, confirmed by the user in TODO 1 G7): reuse hellodata's
   sessionless include `no_read_access/connexion_bdd_hellopro_data.php` →
   `$GLOBALS['LINK_MYSQLI_HELLOPRO_DATA']`. Per limit-frns
   `dashboard_limit_frns/src/DepotQualification.php` (comment near line 445),
   `LINK_MYSQLI_HELLOPRO_DATA` and `LINK_MYSQLI_ANNUAIRE_BO` point to the same server and base
   `edgb2b`, where the `limite_fournisseur_*` tables live. Never include
   `admin/secure/check_session.php`.
2. `OpenclawCible.php` / `OpenclawSignaux.php` exist on limit-frns only on branch
   `feat/openclaw-cible-fiche-active` (commit `faf3e19` says "as deployed in prod 2026-11-13").
   TODO 1 requires them from `fichiers_communs_bo_front/partenaires_externes/openclaw/` on the BO
   host; verify they are present there.
3. `fiche_prose` is long free text; `json_encode` fails on invalid UTF-8. Use
   `JSON_INVALID_UTF8_SUBSTITUTE` (PHP ≥ 7.2) in the endpoint envelope.

## 8. Rollout / rollback

Rollout: FTP upload of the BO folder → set `MCP_QUALIF_TOKEN` on Ecritel and in the VM `.env` →
`docker compose --profile mcp up -d mcp-qualification-service` → register the server in the
gateway with `min_role=admin` → smoke test (admin sees 3 tools; non-admin sees none).
Rollback: delete the gateway server row (instant), stop the container, remove the BO folder.

## 9. TODOs

### TODO 1 — BO endpoint `/admin/mcp/qualification/` over OpenclawCible
Owner: claude          Status: done (79bf0dfd2 doc; PHP not committed, FTP upload in TODO 5; G7 manual) · sonnet high
Depends on: none
Can run in parallel with: TODO 2, TODO 3
Difficulty: D2 — auth boundary on a public BO host, FTP-only deploy
Touches: auth, secrets
Estimate: M — uncertainty: high (BO DB include, see Risk 1)

Context: The BO already has a token-protected JSON endpoint at `site/admin/mcp/hellodata/`
(RAG-HP-PUB, untracked, deployed by FTP to Ecritel). We need a sibling endpoint that exposes three
read methods of the existing class `OpenclawCible` (file
`fichiers_communs_bo_front/partenaires_externes/openclaw/OpenclawCible.php` on the BO host; source
on limit-frns branch `feat/openclaw-cible-fiche-active`) to an internal MCP wrapper.
Goal: `POST /admin/mcp/qualification/index.php?action=cible|leads_matches|scores` answers per § 5.1.
Scope: in — router, Bearer check, 3 actions, error mapping, tests, deploy doc. / out — any SQL of
its own, `qualifier`/`matcher`/`etatMatching`, caching.

Where: create `site/admin/mcp/qualification/{index.php,auth.php,reponse.php,bdd.php,actions/cible.php,actions/leads_matches.php,actions/scores.php,test/*.test.php,test/_assert.php}`;
create `site/moteur_recherche/MCP_QUALIFICATION_2026-12-11.md` (deploy doc, per `site/CLAUDE.md`).
Contract: § 5.1 exactly (actions, bodies, envelope, error codes and HTTP statuses).
Approach:
- Copy `hellodata/index.php`, `auth.php`, `reponse.php` and `test/_assert.php`; change the token
  env var to `MCP_QUALIF_TOKEN`, the log prefix to `[mcp-qualification]`, the route table to the
  3 actions. Add `JSON_INVALID_UTF8_SUBSTITUTE` to both `json_encode` calls.
- `bdd.php`: copy hellodata's `bdd.php` (include `no_read_access/connexion_bdd_hellopro_data.php`,
  use `$GLOBALS['LINK_MYSQLI_HELLOPRO_DATA']`, `utf8mb4`), see Risk 1; NEVER include
  `admin/secure/check_session.php`.
- Each action: build `new OpenclawCible(bdd_lien(), 'mcp_qualification')`, call the method with
  the body fields, map `InvalidArgumentException` → 400 `parametre_invalide`, `null` + empty
  `erreurs()` → 404 `introuvable`, `null` + non-empty `erreurs()` → `journaliser` the errors and
  500 `erreur_bdd`; else `repondre($resultat)`.
- PHP 7.4: no PHP 8 syntax.
Config / env: `MCP_QUALIF_TOKEN` (Ecritel environment).

Done when: `test/auth.test.php` and `test/actions.test.php` pass (actions tested with a stub
`OpenclawCible` subclass overriding `lignes()`, its documented test seam); on Ecritel, curl
without token → 401, with token `action=cible` on a known supplier → 200 with `criteres`.
How to test: `for f in site/admin/mcp/qualification/test/*.test.php; do php "$f" || exit 1; done`
(PHP 7.4 CLI); `php -l` on each file; after FTP upload, the two curl calls above.

Checklist before commit:
- [ ] Tests written first and passing; 401/400/404/500 paths covered
- [ ] `php -l` clean on every file, PHP 7.4 compatible
- [ ] Secret scan clean; token only from `getenv`
- [ ] Input validation: ids are positive ints, verdicts in the enum, body ≤ 256 KB
- [ ] No raw MySQL error in any response; errors go to `error_log`
- [ ] `check_session.php` not included anywhere
- [ ] Deploy doc `.md` written; no PR on the `.php` files (`site/CLAUDE.md`)
- [ ] Diff is surgical; contract § 5.1 respected exactly
- [ ] New dependency: N/A
- [ ] Migration: N/A

### TODO 2 — Go service skeleton: config, MCP types, access, transport, health
Owner: claude          Status: done (f3cba503b) · sonnet medium
Depends on: none
Can run in parallel with: TODO 1
Difficulty: D2 — access re-check is the security boundary
Touches: auth
Estimate: S — uncertainty: low (copy of a reviewed service)

Context: `apps-microservices/mcp-hellodata-service` (Go 1.24, stdlib only) is a reviewed MCP
wrapper. Its access check (`internal/acces`), transport (`internal/transport/http.go`), MCP types
(`internal/mcp/types.go`) and config loader are generic. This TODO creates the new service with
those parts and no tools yet.
Goal: a runnable `mcp-qualification` binary that answers `/health`, `initialize`, an empty
`tools/list` for unauthorised callers and refuses `tools/call` for them.
Scope: in — module, `cmd/server/main.go`, `internal/{config,mcp,acces,transport}`, a `tools`
handler with an empty tool list, Dockerfile, `CLAUDE.md`. / out — BO client and tools (TODO 3).

Where: create `apps-microservices/mcp-qualification-service/` (module `mcp-qualification`).
Contract:
- Env: `MCP_PORT` (default `8598`), `QUALIF_BASE_URL`, `QUALIF_TOKEN` (both required:
  `config.Charger()` returns an error naming the missing one).
- `transport.IdentiteDepuis(r)` and `acces.Autorise(email, role, granted)` identical to hellodata.
- `tools.Handler.Traiter(ctx, Identite, mcp.Requete) mcp.Reponse`; `serverInfo.name =
  "mcp-qualification"`; TODO 3 adds tools behind the same access check.
- Routes: `POST /mcp`, `GET /health` (no identity, no business data).
Approach: copy the listed hellodata files and their tests, rename the module and log prefix
`[qualification]`, delete everything about filters, CSV, download, tokens, campaigns, webhook.
Dockerfile: same 2-stage shape as hellodata (pinned `golang:1.25-alpine`, `alpine:3.20`,
non-root uid 10001, `EXPOSE 8598`).
Config / env: `MCP_PORT`, `QUALIF_BASE_URL`, `QUALIF_TOKEN` (names only).

Done when: `go test ./...` passes with copied tests for `acces`, `transport`, `config`, handler
(no identity → empty list; admin → list; non-admin without grant → `acces_refuse`;
`X-End-User-Granted: TRUE` is not a grant); `docker build -f apps-microservices/mcp-qualification-service/Dockerfile .` succeeds.
How to test: `cd apps-microservices/mcp-qualification-service && go vet ./... && gofmt -l . && go test ./...`.

Checklist before commit:
- [ ] Tests copied/written first and passing; refusal paths covered
- [ ] `go vet`, `gofmt -l` clean
- [ ] Secret scan clean; config only from env
- [ ] No dependency in `go.mod` (stdlib only)
- [ ] Dockerfile: pinned images, non-root, no secret in `ENV`
- [ ] `CLAUDE.md` written (tools table filled by TODO 3)
- [ ] Diff is surgical; nothing in `mcp-hellodata-service` changed

### TODO 3 — BO client and the three MCP tools
Owner: claude          Status: done (1c1df5f54) · sonnet medium
Depends on: TODO 2 (handler and module); TODO 1 contract § 5.1 only (tests use `httptest`)
Can run in parallel with: TODO 1
Difficulty: D2 — maps BO errors and validates LLM input
Touches: external-api
Estimate: M — uncertainty: low

Context: The service from TODO 2 has no tools. This TODO adds an HTTP client for the BO endpoint
(§ 5.1) and the three tools (§ 5.2).
Goal: `tools/list` returns `cible`, `leads_matches`, `scores` to an authorised caller and
`tools/call` returns the BO data.
Scope: in — `internal/qualif/client.go` (+types), `internal/tools/{registry.go,appels.go}`,
handler dispatch, tests, `CLAUDE.md` tools table. / out — retries, cache.

Where: `apps-microservices/mcp-qualification-service/internal/{qualif,tools}/`.
Contract:
- `qualif.Nouveau(baseURL, token string) *Client`;
  `(c *Client) Appeler(ctx, action string, corps any) (json.RawMessage, error)` — POST
  `index.php?action=…`, Bearer, 30 s budget, returns `response` raw on 200; on non-200 returns
  an error whose text is `<erreur>: <message>` from the envelope (or `bo_http_<code>`).
- Tool schemas and argument rules per § 5.2; validation before any network call (ids > 0,
  verdicts in enum, `limite` 1–200 default 50, `decalage` ≥ 0).
- Tool result: one text content with the raw `response` JSON; BO error → `isError: true` with
  the error text.
Approach: reuse the hellodata client's `poster/requete/executer/erreurDepuis` shape, trimmed to
one generic method. Log each call `outil=… demandeur=… droit=…` (no arguments, no data).
Config / env: none new.

Done when: `go test ./...` passes with `httptest` tests: Bearer sent; 200 → data passed through;
404 `introuvable` → tool error `introuvable: …`; invalid verdict → refused without HTTP call;
`limite` 500 → refused; unauthorised caller → `acces_refuse`, no HTTP call.
How to test: `cd apps-microservices/mcp-qualification-service && go vet ./... && gofmt -l . && go test ./...`.

Checklist before commit:
- [ ] Tests written first and passing; error and refusal paths covered
- [ ] `go vet`, `gofmt -l` clean
- [ ] No token or response body in logs
- [ ] Contract § 5.1 / § 5.2 respected exactly
- [ ] `CLAUDE.md` tools table and env table filled
- [ ] No new dependency

### TODO 4 — Root docker-compose block
Owner: claude          Status: done (d5089a487)
Depends on: TODO 2 (Dockerfile path, port)
Can run in parallel with: TODO 1, TODO 3
Difficulty: D1 — one compose block; `expose` vs `ports` is the security point
Touches: secrets
Estimate: S — uncertainty: low

Context: Services start from the root `docker-compose.yml`. `mcp-hellodata-service` (block
"MCP HelloData Service") is the model: profile `mcp`, `expose` only, env from `.env`, wget health
check, `services-net`, `*logging_defaults`.
Goal: `docker compose --profile mcp up -d mcp-qualification-service` starts the service.
Scope: in — one block right after `mcp-hellodata-service`. / out — `.env` values, gateway row.

Where: `docker-compose.yml`.
Contract: service and container name `mcp-qualification-service`; `expose: ["8598"]`; env
`MCP_PORT=8598`, `QUALIF_BASE_URL=${QUALIF_BASE_URL}`, `QUALIF_TOKEN=${QUALIF_TOKEN}`; health
check `wget -qO- http://localhost:8598/health`; comment explaining why `ports:` must never be added.
Approach: copy the hellodata block, change names, port and env.
Config / env: `QUALIF_BASE_URL`, `QUALIF_TOKEN` in the VM `.env` (names only).

Done when: `docker compose config --services | grep -x mcp-qualification-service` prints the name
and `docker compose config` shows no `ports:` for it.
How to test: the two commands above (profile `mcp`).

Checklist before commit:
- [ ] `docker compose --profile mcp config` valid
- [ ] `expose` only, no `ports`
- [ ] No secret value in the file
- [ ] Diff is surgical: only the new block

### TODO 5 — Go live: upload, env, gateway registration, smoke test (human)
Owner: Sandratra (human actions)          Status: todo
Depends on: TODO 1, TODO 3, TODO 4, TODO 6 (deployed gateway)
Can run in parallel with: none
Difficulty: D3 — prod BO and gateway access
Touches: prod, secrets, auth
Estimate: S — uncertainty: medium (Risk 1, Risk 2)

Context: Code is ready; prod needs the BO files, a shared token and a gateway server row.
Goal: admins see `qualif_cible`, `qualif_leads_matches`, `qualif_scores`; others see nothing.
Scope: in — steps below. / out — granting named users (done later in `/server-authorizations`).

Steps:
1. Generate one token; set `MCP_QUALIF_TOKEN` on Ecritel and `QUALIF_TOKEN` + `QUALIF_BASE_URL` in
   the VM `.env`.
2. FTP-upload `site/admin/mcp/qualification/` (not `test/`) to the BO.
3. `docker compose --profile mcp up -d --build mcp-qualification-service`.
4. Gateway admin: add server `qualification`, URL `http://mcp-qualification-service:8598/mcp`,
   `tool_prefix = qualif`, `min_role = admin`.
5. Smoke test: admin account → 3 tools, `qualif_cible` on a known supplier returns data;
   non-admin without grant → server absent at consent, empty `tools/list`.

Done when: step 5 passes. Rollback: delete the gateway row, stop the container, remove the folder.

### TODO 6 — Gateway: treat `qualif` like `hellodata` (access, identity, tools/list, catalog)
Owner: claude          Status: done (85a738eae on feat/mcp-gateway-qualif-identity) · sonnet high
Depends on: none (contract of TODO 2: headers `X-End-User-Email`, `X-End-User-Role`, `X-End-User-Granted: true`)
Can run in parallel with: none
Difficulty: D2 — auth path, small diff, pattern already exists
Touches: auth
Estimate: S — uncertainty: low

Context: `mcp-gateway-service` (branch `features/poc`, the one deployed on the VM) hard-codes the
prefix `"hellodata"` in five places. mcp-qualification-service needs the same treatment, so an
admin or a grant holder reaches it and everyone else is refused.
Goal: a server row with `tool_prefix = qualif` behaves exactly like the hellodata row.
Scope: in — the five sites below, tests. / out — a DB flag or tag per server (rejected: two
backends do not justify a migration), any change to Zoho/Leexi/Ringover/BDD dispatch, renaming
the existing hellodata functions.

Where: new branch `feat/mcp-gateway-qualif-identity` from `origin/features/poc`;
`apps-microservices/mcp-gateway-service/internal/gateway/{scoped_gateway.go,neo4j_access.go}`,
`internal/api/hellodata_catalog.go`, their tests.
Contract: one helper per package, e.g. `func identityRecheck(prefix string) bool` true for
`"hellodata"` and `"qualif"` only. Use it at:
1. `neo4j_access.go` `restricted()` — both prefix checks (hint and row): restricted to admins and
   `server_authorizations` holders.
2. `scoped_gateway.go` `hellodataBackendsInScope` — live per-caller `tools/list`.
3. `scoped_gateway.go` grant-bypass path (`if backend.ToolPrefix == hellodataToolPrefix` →
   `injectHellodataIdentity(ctx, headers, true)`).
4. `scoped_gateway.go` normal dispatch `switch` (`case hellodataToolPrefix:` →
   `injectHellodataIdentity(..., false)`).
5. `internal/api/hellodata_catalog.go` `if prefix != hellodataToolPrefix` — admin catalog refresh.
Also check any routing fallback built on `hellodataBackendsInScope` (e.g. `findHellodataFallback`).
Headers and fail-closed rules stay exactly as today (no role header when unresolved; Granted only
as `"true"`; nothing without an email).
Approach: copy each existing hellodata test that covers these paths into a `qualif` case
(table-driven where the test already is). Tests first.
Config / env: none.

Done when: `go test ./...` passes; new tests prove for prefix `qualif`: restricted (non-admin
without grant refused, grant holder allowed); identity headers posted on both paths; live
`tools/list` used; catalog refresh for admin; and a prefix such as `leexi` is NOT restricted and
gets no `X-End-User-*` header.
How to test: `cd apps-microservices/mcp-gateway-service && go vet ./... && gofmt -l . && go test ./...`.

Checklist before commit:
- [ ] Tests written first and passing; `qualif` and a negative prefix covered
- [ ] `go vet`, `gofmt -l` clean
- [ ] Hellodata behaviour unchanged (existing tests green, untouched)
- [ ] Diff limited to the five sites, the helper and tests
- [ ] No new dependency
