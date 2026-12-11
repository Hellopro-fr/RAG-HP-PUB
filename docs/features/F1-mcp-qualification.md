# F1 · MCP qualification (lead and qualification reads)
Shipped 2026-12-11 · project RAG-HP-PUB · level D3

## For everyone
- **Why:** admins want the LLM to read a supplier's qualification data (its target, its leads with a verdict, a request's scores) through MCP, reusing the BO code that already computes them, instead of writing new code.
- **What it does now:** three read-only tools, `qualif_cible`, `qualif_leads_matches`, `qualif_scores`, available through the MCP gateway. Admins see them; nobody else does. Named users can get access later with a server grant.
- **How to use it:** after go-live (spec TODO 5), connect to the gateway as an admin and call e.g. `qualif_cible` with an `id_societe`.
- **Limits:** reads only (no write, no CSV export). Results come from the BO class `OpenclawCible`, as it is deployed on the BO host. `qualif_leads_matches` returns at most 200 rows per call.

## For Claude
- **Files:**
  - `site/admin/mcp/qualification/` (not in git, FTP): router `index.php`, Bearer `MCP_QUALIF_TOKEN`, actions `cible`, `leads_matches`, `scores` over `OpenclawCible`; tests in `test/` (CLI-only guard). Deploy doc: `site/moteur_recherche/MCP_QUALIFICATION_2026-12-11.md`.
  - `apps-microservices/mcp-qualification-service/`: Go stdlib MCP server (port 8598), BO client `internal/qualif`, tools `internal/tools`, access re-check `internal/acces`.
  - `docker-compose.yml`: block `mcp-qualification-service`, profile `mcp`, `expose` only.
  - `mcp-gateway-service` (branch `feat/mcp-gateway-qualif-identity`, base `features/poc`): `identityRecheck(prefix)` = hellodata or qualif, used by the access gate, identity headers, live tools/list and admin catalog.
- **Decisions:** trimmed Go copy of mcp-hellodata-service, no shared lib (two users, rule of three). Gateway: a prefix set, not a per-server DB flag (no migration for two backends). Tool `limite` capped at 200 (BO accepts 1000). Argument errors are `isError` tool results so the LLM can correct them.
- **Cut (ponytail):** no retries, cache, CSV, Cloud Run workflow, column filter (the reads return no personal data). Add a DB flag only when a third identity backend appears.
- **Verified by:** `go test -race ./...` in both Go services; PHP tests `test/auth.test.php`, `test/actions.test.php` under php:7.4; docker build; gitleaks; unlazy ledger `.unlazy/mcp-qualification/` (untracked).
- **Left / watch:** spec TODO 5 (human go-live); gate TODO 1 G7 (DB link without session on the BO host); confirm the BO runs `OpenclawCible` from limit-frns `fc2d73a` or `faf3e19`; the gateway's hard-coded prefixes (memory P1).
