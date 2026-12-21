# mcp-leexi-service

Custom MCP server exposing Leexi call transcription, search, and summary as MCP tools over SSE and streamable HTTP.

## Tech Stack

- **Language:** Go 1.24
- **Protocol:** MCP v2025-03-26 (JSON-RPC 2.0 over SSE + Streamable HTTP)
- **Backend communication:** Leexi public REST API (`https://public-api.leexi.ai/v1`)
- **Authentication:** HTTP Basic Auth (API Key ID + Key Secret, base64-encoded)
- **Dependencies:** Go stdlib only (no external deps)

## Build / Run

- **Port:** 8589
- **Docker build:** 2-stage (builder → runtime Alpine)
- **Run:** `/bin/mcp-leexi` (binary, no arguments needed)
- **Health check:** `GET /health`

```bash
# Docker build (from repo root)
docker compose --profile mcp build mcp-leexi-service
docker compose --profile mcp up mcp-leexi-service
```

## Folder Structure

```
mcp-leexi-service/
├── cmd/server/main.go              # Entry point, HTTP client setup, MCP server start
├── internal/
│   ├── config/config.go            # Environment-based configuration
│   ├── mcp/types.go                # MCP protocol types (JSON-RPC, tools)
│   ├── leexi/client.go             # HTTP client wrapping Leexi REST API (Basic Auth)
│   ├── tools/
│   │   ├── registry.go             # Tool registration and dispatch
│   │   ├── handler.go              # MCP request handler (initialize, tools/list, tools/call)
│   │   └── calls.go                # search_calls, get_call_transcript, get_call_summary tools
│   └── transport/
│       ├── sse.go                  # SSE server (MCP transport layer)
│       └── streamable_http.go      # Streamable HTTP transport
├── Dockerfile                      # 2-stage build
└── go.mod
```

## MCP Tools

| Tool | Leexi API Endpoint | Description |
|------|-------------------|-------------|
| `search_calls` | `GET /calls` | Search and list calls/meetings with optional date filters and pagination |
| `get_call_transcript` | `GET /calls/{uuid}` | Get the full transcript (word-level + paragraph-level timestamps) |
| `get_call_summary` | `GET /calls/{uuid}` | Get the AI-generated summary, chaptering, and key topics |

## MCP Endpoints

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/sse` | GET | Open SSE stream, receive message endpoint URL |
| `/message` | POST | Send JSON-RPC request (requires `sessionId` query param) |
| `/mcp` | POST | Streamable HTTP transport (stateless) |
| `/health` | GET | Liveness probe |
| `/admin/users` | GET | Internal: list Leexi workspace users (requires `X-Admin-Token`) |
| `/admin/teams` | GET | Internal: list Leexi teams derived from users (requires `X-Admin-Token`) |

## Participant-scope enforcement

The gateway may restrict a request to a subset of Leexi users by setting the
`X-Leexi-Allowed-Participants` header with a comma-separated list of user UUIDs.
When present:

- `search_calls` force-injects the allowed list as `participating_user_uuid[]`
  query params, or rejects the call if the user-supplied
  `participating_user_uuid` is not in the set.
- `get_call_transcript` and `get_call_summary` allow the call when at least one
  allowed UUID is a person who is part of it, with the same "part of a call" as the
  protected group below: its `owner` or an entry of `participating_users`
  (`speakers[].uuid` is not a user id). This is an allow rule: one match is enough,
  even when other entries cannot be read. An empty UUID never matches; UUIDs are
  compared case-insensitively. No match, or nobody readable, is refused with an MCP
  error that names no UUID.

Absent header = unrestricted (preserves behaviour for direct, non-gateway
callers). A header parsed to zero valid UUIDs is treated as "deny-all", not
"unrestricted" — the context carries an explicit `restricted` flag so empty
allow-lists fail closed.

## Protected-group enforcement

The gateway may also hide the calls of a protected group of Leexi users. This
filter is AND-ed with the participant scope above.

| Header | Value | Absent or empty |
|---|---|---|
| `X-Leexi-Protected-Participants` | comma-separated user UUIDs | no protection |
| `X-Leexi-Requester-UUID` | one user UUID | the requester is part of no call |
| `X-Leexi-Requester-Email` | one ASCII email, read only with the protected header | the requester is part of no call by email |

A user is "part of a call" when they are its `owner` or in `participating_users`.
`speakers[].uuid` is not a user id: Leexi's docs give the same person another uuid
there. A call is decided in this order (`checkCallProtected`):

1. `participating_users` cannot be read in full: refused.
2. The requester is part of the call, or his email is a `speakers[].email_address`,
   a `meeting_event.attendees[].email` or the `meeting_event.organizer.email`
   (any `is_user`; only ASCII emails match): visible. The email rule is for
   requesters without a Leexi user, whom Leexi names only there. `attendees`
   means invited, not present: an invitee who declined or did not come sees
   the call too. The organizer is never in `attendees` (0 of 10 Meet calls,
   2026-12-21). Ringover calls have `meeting_event: null`.
3. A protected user is part of the call: refused.
4. The owner cannot be read, `speakers` is present but unreadable, or a speaker
   whose `is_user` is not `false` matches no participant by uuid or email: refused.
5. Otherwise: visible.

UUIDs and emails are compared case-insensitively. A protected header with no valid
UUID or with one malformed entry refuses every call. Repeated headers are joined;
more than one requester (UUID or email) means no requester.

- `get_call_transcript` and `get_call_summary` refuse a hidden call.
- `search_calls` drops hidden calls and refills from at most 5 more Leexi pages. It
  returns only `{"data", "page", "items", "next_page"}`, without Leexi's totals,
  which count the hidden calls.
  - Leexi pages are used whole, so `data` can hold more than `items` calls. The
    client must continue from `next_page` (not `page + 1`) until it is `null`.
  - `next_page` can be set with a short or empty `data`: the 5-page ceiling was
    reached, or that page failed. A failure of the first page is an error.
  - `page` is clamped to at least 1 and `items` to 1-100.
  - A list item without readable participants or without a readable `speakers` list
    costs one extra `GET /calls/{uuid}`; it is dropped when that fails. `"speakers": []`
    needs no fetch: `owner` and `participating_users` alone decide, so a protected
    person who is in neither is not detected. Checked on 2026-12-16: 35 of 50 real list
    items had `[]`, and the full call had `[]` too for the 5 opened. No fetch is made when the
    item's full list of people already holds a protected user and not the requester:
    it is dropped.

## Workspace user list

`/admin/users` and `/admin/teams` read all of Leexi's `GET /users` (`FetchAllUsers`,
100 per page) and never return a partial list, because a missing user would lose its
protection. The end is `pagination.pages` when the response has it (the docs list
`page`, `items`, `count` and `pages` without describing them), else the first empty
page. It is an error when the list ends with fewer users than `pagination.count` (more
is fine; an absent or zero count skips the check), when a page has no `data` array, on
an error status, or after 50 pages without an end.

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `MCP_PORT` | 8589 | HTTP server port |
| `MCP_SERVICE_NAME` | mcp-leexi | Service name for MCP handshake |
| `MCP_SERVICE_VERSION` | 0.1.0 | Service version |
| `LEEXI_API_KEY_ID` | — | Leexi API Key ID (required) |
| `LEEXI_API_KEY_SECRET` | — | Leexi API Key Secret (required) |
| `LEEXI_API_BASE_URL` | `https://public-api.leexi.ai/v1` | Leexi API base URL |
| `MCP_LEEXI_ADMIN_TOKEN` | — | Shared secret enabling `/admin/*` endpoints. When empty the endpoints are disabled. |

## Prerequisites

1. Leexi account with API access
2. API Key ID and Key Secret from Leexi settings

## Optional: Gateway Registration

```bash
curl -X POST http://localhost:8581/api/v1/servers \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Leexi",
    "url": "http://mcp-leexi-service:8589",
    "tags": ["telephony", "leexi", "transcription", "meetings"],
    "tool_prefix": "leexi"
  }'
```

## What This Provides to Other Services

- MCP-accessible call transcription and summary from Leexi AI notetaker.
- Searchable call/meeting index for AI agents.
