# B2 · MCP gateway: login token validation

Service: `apps-microservices/mcp-gateway-service`.

## Rules
1. A login token must have an expiry date, and the date must not be past.
2. The access token of an MCP client (`token_type: oauth2_access`) is valid for `/mcp`, not as a login.
3. The OAuth2 consent API (`/api/v1/oauth2/authorize/info` and `/consent`) identifies the user by the `mcp_session` cookie only.
4. `/health` answers 200 without a login, so the Docker healthcheck works.

## Impact
- SSO mode: the admin UI session (`gw_session`) does not change. A user with no valid `mcp_session` signs in again on the MCP consent page.
- MCP clients that are already connected keep working.
- No migration, no configuration change. Only `mcp-gateway-service` needs a deployment. Undo: deploy the previous image.
