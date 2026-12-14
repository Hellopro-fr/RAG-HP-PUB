# F2 · Per-user Leexi access level
Shipped 2026-12-14 · project RAG-HP-PUB · level D3

## For everyone
- **Why:** gateway admins could read every Leexi call. An admin must see only their own calls unless someone gives them more.
- **What it does now:** each user has an access level on the Leexi server: no access, own calls, team calls, or all calls. The level wins over the gateway role, in both directions: "no access" blocks even an admin, and a level opens Leexi to a user below the server's minimum role. A user with no level row gets all calls if they hold a server grant, else their own calls if they have a Leexi account, else nothing.
- **How to use it:** an admin opens the Leexi server's details in the gateway UI and sets a level per email. Nobody can change their own level.
- **Also:** a scope token or OAuth2 client cannot read more Leexi calls than its creator's level. Each raw token value or client secret is shown only to the user who created it.
- **Limits:** Leexi only (v1). Existing tokens keep their stored filter until someone edits them (see Left / watch).

## For Claude
- **Files (mcp-gateway-service):**
  - `internal/db/models.go`: `ServerAccessLevel` model (table `server_access_levels`, PK server_id + email).
  - `internal/repository/server_access_level_repo.go`: repository.
  - `internal/gateway/leexi_level.go`: `EffectiveLeexiLevel`, and the header injection, which never sends an empty `X-Leexi-Allowed-Participants`.
  - `internal/gateway/access_gate.go` and `scoped_gateway.go`: a level row decides before `min_role`.
  - `internal/api/server_access_level_handlers.go`: admin GET/PUT/DELETE at `/api/v1/server-access-levels`.
  - `internal/api/leexi_filter.go`: creator cap on token and OAuth2 Leexi filters.
  - `token_handlers.go` (`rawTokenFor`) and `oauth2_handlers.go` (`clientSecretFor`): raw value only for the creator.
  - `CLAUDE.md`: new bullet.
  - Frontend: `src/api/server-access-levels.ts`, `src/types/server-access-level.ts`, and the panel in `src/components/servers/ServerDetailsModal.vue` (admins only).
- **Decisions:**
  - Levels are deny/self/team/all. Priority: row, then grant = all, then a Leexi match = self, then deny.
  - Any admin may set levels, but never on their own email (403).
  - Emails must be printable ASCII. Why: the MySQL `utf8mb4_0900_ai_ci` collation ignores control characters, so `admin@x\u0001` would hit the admin's own row.
  - No cache: one PK lookup per call.
  - Header rule: an empty value means unrestricted to mcp-leexi-service, so an empty list sends the deny sentinel `00000000-…`.
  - Any lookup error fails closed.
  - Design option A was chosen over a generic per-tool policy engine.
- **Cut (ponytail):** a generic level for other servers is not built. Add it when a second server needs it: the table is already keyed by server_id. There is no UI audit log of level changes, and no component test for the select snap-back.
- **Verified by:**
  - Go: `go test ./...` in mcp-gateway-service (920+ tests). The key tests are `TestLeexiLevelHeader`, `TestGateLevelRow`, `TestServerAccessLevelHandlers`, `TestCapLeexiFilter`, `TestLeexiTokenPathDropsEmpty`, `TestTokenRawValueOwnerOnly` and `TestOAuth2SecretOwnerOnly`.
  - Frontend: vitest (`server-access-levels.spec.ts`, `ServerDetailsModal.spec.ts`), vue-tsc and eslint.
  - All gates are in `.unlazy/F2/gates/` (local, untracked).
- **Left / watch:**
  1. At deploy, admins without a Leexi account and without a level row lose Leexi access. Set their rows first.
  2. Audit existing tokens and clients with Leexi filter `none` (`SELECT id,name,created_by FROM scope_tokens WHERE leexi_filter_mode='none'`; check the table name first). The creator cap applies only on create or update.
  3. Tokens and DCR clients with an empty `created_by` no longer show their raw value to anyone.
  4. MINORs left: the consent submission doesn't filter by level; a wrong `min_role ""` error text; a `.mcp.json` copy that uses the masked token for non-creators; `gofmt` alignment in `token_dto.go`.
  5. `npm run lint` on mcp-gateway-frontend already fails at HEAD (12 errors).
  6. Spec: `docs/superpowers/specs/2026-12-14-leexi-per-user-access-level-design.md`.
