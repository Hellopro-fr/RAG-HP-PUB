# mcp-qualification-service

Custom MCP server exposing the BO's qualification tools over Streamable HTTP.
Skeleton only for now: no tools yet (the BO client and tools come with TODO 3
of `docs/superpowers/specs/2026-12-11-mcp-qualification-design.md`).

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
│   ├── tools/handler.go        # initialize, tools/list, tools/call (empty tool list)
│   └── transport/http.go       # /mcp handler, identity extraction from headers
├── Dockerfile
└── go.mod
```

## MCP Tools

| Tool | Backend name | Description |
|------|------|-------------|
| _(none yet — filled by TODO 3)_ | | |

## MCP Endpoints

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/mcp` | POST | Streamable HTTP transport (stateless JSON-RPC) |
| `/health` | GET | Liveness probe — no identity required, no business data returned |

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `MCP_PORT` | 8598 | HTTP server port |
| `QUALIF_BASE_URL` | — | Base URL of the BO qualification endpoint, required |
| `QUALIF_TOKEN` | — | Bearer token presented to the BO, required |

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
