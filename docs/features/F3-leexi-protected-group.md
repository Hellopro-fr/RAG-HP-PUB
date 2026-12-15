# F3 · User groups and Leexi protected group
Not shipped yet (written 2026-12-15) · project RAG-HP-PUB · level D3 · deploy together with F2

## For everyone
- **Why:** with F2, anyone with "all calls" could also read the Boss's calls. Only the Boss must have full access. An admin sees everything except the Boss's calls they were not part of.
- **What it does now:**
  - Admins can create groups of users (for example Boss, Admin, User). A group gives no right by itself.
  - One group can be set as the protected group of the Leexi server. A call that a member is part of is visible only to people who are part of it too. This holds for admins and for access level "all calls".
  - Members of the protected group are not filtered by it. Their own access level still applies.
- **How to use it:**
  1. Open "Groupes" in the menu, create a group and add the emails.
  2. On the Leexi server's card, click "Accès" and choose the group under "Groupe protégé".
  3. Give each group member the access level they need there too: the group does not give "all calls".
- **Limits:**
  - "Part of a call" means owner or listed participant in Leexi. A Boss who speaks but is listed nowhere, or whom Leexi marks as external, is not detected.
  - A group member without a Leexi account is not protected.
  - Any gateway admin can still turn the protection off: by removing the protected group or a member (logged), or by changing the Leexi server's tool prefix or adding a second server on the same URL.
  - Nobody can add or remove themselves. Another admin must do it.
  - Search does not show hidden calls or a total, but someone could estimate how many calls are hidden.

## For Claude
- **Files (mcp-gateway-service):**
  - `internal/db/models.go`, `mysql.go`: tables `user_groups`, `user_group_members`, `server_protected_groups`.
  - `internal/repository/user_group_repo.go`: groups, members, protected group per server.
  - `internal/api/user_group_handlers.go`: `/api/v1/user-groups`, `/api/v1/server-protected-groups` (admin only).
  - `internal/gateway/leexi_level.go`: `injectLeexiProtection`, `leexiProtection`; non-ASCII emails get level `deny`.
  - `internal/scopetoken/`, `internal/oauth2/`: the creator's email reaches the request context.
  - `internal/authserver/token_endpoint.go`: no user token without an email.
  - `internal/api/server_access_level_handlers.go`, `server_authorization_handlers.go`: 403 for an empty or non-ASCII caller.
  - `internal/app/app.go`: `gw.SetUserGroups(...)`. Without this line the protection is silently off.
- **Files (mcp-leexi-service):**
  - `internal/transport/scope.go`: parses `X-Leexi-Protected-Participants` and `X-Leexi-Requester-UUID`.
  - `internal/tools/calls.go`: `checkCallProtected`, protected search with `next_page`, F2 check on owner and participants.
  - `internal/leexi/users.go`: `FetchAllUsers` never returns a partial list.
- **Files (mcp-gateway-frontend):** `UserGroupsView.vue`, `ServerAccessLevelsModal.vue`, `api/user-groups.ts`, the route and the menu entry.
- **Decisions:**
  - Groups, not roles: a Boss can be a read-only user of the gateway. There is no super-admin and no env bypass.
  - Any gateway admin manages groups, but never their own membership.
  - `speakers[].uuid` is not a user id. Leexi's docs give the same person another id there. F2 compared the wrong ids; TODO 8 fixes it.
  - Every doubt refuses: lookup error, malformed UUID, unreadable participants, unknown staff speaker, no requester email.
  - Protected search reads whole Leexi pages and returns `next_page`. It gives no total.
- **Cut (ponytail):** per-user exclusion rules, two-person approval, an audit table (log lines `[groups]` only), groups for other servers. Add one when a second feature needs it.
- **Verified by:** Go tests of both services (`TestLeexiProtectedHeaders`, `protected_test.go`, `user_group_handlers_test.go`, `users_test.go`), vitest for the screens, and the gates in `.unlazy/F3/gates/` (local, untracked). SQLite tests do not prove MySQL behaviour.
- **Before deploy:**
  1. **Open:** run the read-only check against the real Leexi account. It must confirm that `participating_users` and `owner` hold user ids, that `speakers` is present in lists, and that `pagination.count` is not higher than the number of listed users. If it is higher, every user-list read fails and most people lose access.
  2. Count active logins without an email: `oauth2_refresh_tokens` with `TRIM(user_email)=''` and `revoked_at IS NULL`. These people must log in again.
  3. List Leexi tokens and OAuth2 clients with an empty `created_by`. Once a protected group is set, they get no calls.
- **Deploy order:** mcp-leexi-service, then mcp-gateway-service, then the frontend. Set the protected group last, and test it with an admin who is not in the group.
- **Rollback:** rolling back mcp-leexi-service or the gateway alone turns the protection off without an error. First disable the Leexi server, or lower the "all calls" levels and unfiltered tokens of everyone outside the group.
- **Left / watch:**
  1. If Leexi fails while one call of a search is checked, that call is left out with only a server log. A search during an outage can look like "no calls".
  2. F2 search asks Leexi only for calls where the user is a listed participant. A call they own without being listed opens by id, but may be missing from search.
  3. An account with an accented look-alike email can still see that the Leexi server exists and its tool names, but reads no calls.
  4. User tokens issued without an email before the deploy work until they expire (one hour by default).
  5. After a Leexi server is enabled again or its URL changes, it is registered for an instant without its tool prefix, so a call in that instant gets no Leexi header (already in F2). Fix: set the prefix before `Register`.
  6. Spec: `docs/superpowers/specs/2026-12-14-leexi-protected-group-design.md`.
