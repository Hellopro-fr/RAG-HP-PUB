# mcp-qualification-service

Custom MCP server exposing the BO's qualification tools over Streamable HTTP.
Three read-only tools backed by the BO endpoint (spec:
`docs/superpowers/specs/2026-12-11-mcp-qualification-design.md`, § 5.1 BO contract, § 5.2 tools).

## Tech Stack

- **Language:** Go 1.24
- **Protocol:** MCP (JSON-RPC 2.0 over Streamable HTTP, single `/mcp` endpoint — no SSE)
- **Dependencies:** Go stdlib only (`go.mod` declares none)
- Modelled on `mcp-hellodata-service` (same access check, transport and config loader)

## Build / Run

- **Port:** 8598
- **Docker build:** 2-stage (builder → runtime Alpine, non-root user)
- **Run:** `/bin/mcp-qualification`
- **Health check:** `GET /health` — no identity check, no business data (`initialize` on `/mcp` also answers without identity, and reveals nothing)

```bash
# Docker build (from repo root)
docker build -f apps-microservices/mcp-qualification-service/Dockerfile .
# Tests
cd apps-microservices/mcp-qualification-service && go vet ./... && gofmt -l . && go test ./...
```

## Folder Structure

```
mcp-qualification-service/
├── cmd/server/main.go          # Entry point: wiring, HTTP mux, /health
├── internal/
│   ├── config/config.go        # Environment-based configuration (Charger)
│   ├── mcp/types.go            # MCP protocol types (JSON-RPC, tools)
│   ├── acces/acces.go          # Authorization re-check (admin role OR gateway-reported grant)
│   ├── qualif/client.go        # BO client: Appeler(ctx, action, body) → raw `response`
│   ├── tools/handler.go        # initialize, tools/list, tools/call
│   ├── tools/registry.go       # tool definitions (cible, leads_matches, scores)
│   ├── tools/appels.go         # argument validation + BO call + result shape
│   └── transport/http.go       # /mcp handler, identity extraction from headers
├── Dockerfile
└── go.mod
```

## MCP Tools

The gateway prefixes backend names with `qualif`; the service itself registers them without prefix.

| Tool (as the LLM sees it) | Backend name | Arguments | Description |
|------|------|------|-------------|
| `qualif_cible` | `cible` | `id_societe` (required), `version` | Supplier qualification sheet + criteria |
| `qualif_leads_matches` | `leads_matches` | `id_societe` (required), `verdicts` (DANS_CIBLE/ENTRE_DEUX/HORS_CIBLE/ECARTE/ERREUR), `version`, `archives`, `limite` (1–200, default 50), `decalage` (≥0) | Leads matched to a supplier, with verdicts |
| `qualif_scores` | `scores` | `id_demande` (required) | Step of a quote request + candidate scores |

Arguments are validated before any BO call (ids are strict integers > 0). A BO or validation
failure returns an MCP tool result with `isError: true` and text `<erreur>: <message>`
(e.g. `introuvable: …`). Calls are logged as `outil=… demandeur=… droit=…` only.

## MCP Endpoints

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/mcp` | POST | Streamable HTTP transport (stateless JSON-RPC) |
| `/health` | GET | Liveness probe — no identity required, no business data returned |

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `MCP_PORT` | 8598 | HTTP server port |
| `QUALIF_BASE_URL` | — | Base URL of the BO qualification endpoint, required. Form: `https://<hote-bo>/admin/mcp/qualification` (no `/index.php`; the client adds `/index.php?action=<outil>`) |
| `QUALIF_TOKEN` | — | Token presented to the BO as `Authorization: Bearer` and as `X-Qualif-Token` (Ecritel PHP-FPM strips `Authorization`), required |

## Accès

**Le gateway décide, ce service re-vérifie.** Règle : rôle `admin` dans
`gateway_users`, **ou** une ligne `server_authorizations` pour ce serveur,
gérée depuis l'écran `/server-authorizations` du gateway. Un appelant refusé
reçoit un `tools/list` vide et voit ses `tools/call` refusés
(`acces_refuse`), sans appel au BO.

Le gateway injecte trois en-têtes non signés : `X-End-User-Email`,
`X-End-User-Role` (seulement si le rôle est résolu) et
`X-End-User-Granted: true` (seulement si un grant existe — jamais `false`).
`internal/acces` refuse sans e-mail, puis accepte `admin` ou `granted` ;
seule la valeur exacte `true` compte (`TRUE`, `1`, `yes` ne sont pas un
grant). Chaque appel d'outil accepté est journalisé avec l'adresse et la
source du droit (`admin` ou `grant`). Seuls `/health` et `initialize` répondent sans identité ; aucun ne renvoie de donnée métier.

Cette re-vérification n'a de sens que si le service n'est **joignable que
depuis le réseau Docker interne** — `expose:` et jamais `ports:` : si un
tiers peut atteindre le port 8598 directement, il peut forger
`X-End-User-Role: admin` ou `X-End-User-Granted: true`. La frontière réseau
**est** la garantie.

Même règle que hellodata : `docs/superpowers/specs/2026-09-28-mcp-hellodata-server-authorizations-design.md`.
