package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"strconv"
	"strings"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/db"
	"mcp-gateway/internal/leexiadmin"
	"mcp-gateway/internal/mcp"
	"mcp-gateway/internal/ringoveradmin"
	"mcp-gateway/internal/scopetoken"
	"mcp-gateway/internal/transport"
)

// gatewayUserFinder abstracts the slice of *repository.UserRepo that the
// auto-self override needs (admin-role lookup by email). Defining it as an
// interface lets tests substitute an in-memory fake without spinning up GORM.
type gatewayUserFinder interface {
	GetByEmail(email string) (*db.GatewayUser, error)
}

// serverAuthorizer abstracts repository.ServerAuthorizationRepo. Defining as
// an interface keeps tests in the gateway package free of GORM. nil disables
// Step-0 bypass — the gateway falls through to auto-self override + admin
// config like before.
type serverAuthorizer interface {
	IsAuthorized(serverID, email string) bool
}

// leexiToolPrefix is the convention used when registering the Leexi backend.
// When a backend's ToolPrefix matches this string, the scoped gateway treats
// it as the Leexi backend for the purposes of participant-scope header injection.
const leexiToolPrefix = "leexi"

// ringoverToolPrefix is the ToolPrefix matched to inject the Ringover
// user-scope header onto outbound MCP requests.
const ringoverToolPrefix = "ringover"

// bddToolPrefix is the convention used when registering BDD-tagged backends.
// Mirrors leexiToolPrefix — every backend whose ToolPrefix matches this
// string receives the X-BDD-Allowed-Tables header when the active token /
// OAuth2 client declares a BDD scope.
const bddToolPrefix = "bdd"

// hellodataToolPrefix identifies the mcp-hellodata-service backend. The
// gateway decides access to it (Neo4jAccess: admin OR server_authorizations
// grant) and posts the end-user's identity so the service re-checks it.
const hellodataToolPrefix = "hellodata"

// identityRecheck is true for the backends that re-check the gateway's access
// decision from the X-End-User-* headers: mcp-hellodata-service and
// mcp-qualification-service. Same treatment for both: restricted to admins and
// grant holders, live per-caller tools/list, identity headers on every call.
func identityRecheck(prefix string) bool {
	return prefix == hellodataToolPrefix || prefix == "qualif"
}

// Identity headers. X-End-User-Email already existed as a literal on the
// Zoho path (injectZohoIdentity); it is named here and the literal is
// replaced with the constant. X-End-User-Granted is posted to hellodata
// only, and only as "true".
const (
	EndUserEmailHeader   = "X-End-User-Email"
	EndUserRoleHeader    = "X-End-User-Role"
	EndUserGrantedHeader = "X-End-User-Granted"
)

// LeexiAllowedParticipantsHeader mirrors the constant defined in mcp-leexi-service
// (transport.AllowedParticipantsHeader). Duplicated here to avoid a cross-module
// import; both sides MUST stay in sync.
const LeexiAllowedParticipantsHeader = "X-Leexi-Allowed-Participants"

// RingoverAllowedUserIDsHeader mirrors the constant defined in
// mcp-ringover-service (transport.AllowedUserIDsHeader). Both sides MUST stay
// in sync.
const RingoverAllowedUserIDsHeader = "X-Ringover-Allowed-User-IDs"

// BDDAllowedTablesHeader is the JSON-encoded allow-list passed downstream to
// BDD-tagged backends. Same duplication caveat as the Leexi header — both
// sides of the contract live in different services and must stay in sync.
const BDDAllowedTablesHeader = "X-BDD-Allowed-Tables"

// ZohoAllowedUserHeader carries one or more comma-separated emails when the
// active backend is Zoho-tagged and a filter (auto or admin) applies.
const ZohoAllowedUserHeader = "X-Zoho-Allowed-User"

// zohoDenySentinel is the email value injected when the admin-configured
// Zoho filter resolves to an empty allow-list. The Zoho MCP backend treats
// any unknown email as no-access; this value is intentionally never a real
// account.
const zohoDenySentinel = "deny-all@hellopro.fr.deny"

// zohoToolPrefix is the ToolPrefix value identifying Zoho backends in the
// in-memory registry. Mirrors leexiToolPrefix / ringoverToolPrefix.
const zohoToolPrefix = "zoho"

// ScopedGateway wraps a Gateway but filters results to only the allowed server IDs
// and optionally to specific tools per server.
// It implements the transport.Handler interface.
type ScopedGateway struct {
	name         string
	version      string
	registry     *Registry
	allowedIDs   map[string]bool
	allowedTools map[string]map[string]bool // server_id → tool_name → true; nil = all tools
	// instructions are the LLM instruction snippets the token / OAuth2 client
	// has selected (already filtered by allowed servers upstream). Rendered into
	// the MCP initialize response's `instructions` field — or, when
	// injectInstructionsIntoTools is set, appended to tool descriptions.
	instructions []InstructionView
	// injectInstructionsIntoTools mirrors the OAuth2 client flag: deliver the
	// instructions through tool descriptions (tools/list) instead of the
	// initialize `instructions` field, for hosts that ignore the latter
	// (claude.ai web). Never both — that would double-inject on compliant hosts.
	injectInstructionsIntoTools bool
	// leexiAdmin (optional) is used to expand "teams" filter mode to user
	// UUIDs at request time. nil = no team expansion (treat empty list).
	leexiAdmin *leexiadmin.Client
	// ringoverAdmin (optional) — same role as leexiAdmin for Ringover.
	ringoverAdmin *ringoveradmin.Client
	// bddResolver (optional) translates bdd_used_tables.id values into
	// (database_id, table_name) pairs for the X-BDD-Allowed-Tables header.
	// nil = fail-closed: when the token has a BDD scope, an empty allow-list
	// is sent so the backend denies every BDD call.
	bddResolver BDDTableResolver
	// gatewayUsers (optional) is consulted by auto-self override to learn
	// whether an authenticated end-user is a gateway admin. nil disables the
	// admin-fallback branch — non-admin behavior applies to everyone.
	gatewayUsers gatewayUserFinder
	// serverAuth (optional) is consulted by the Step-0 bypass in
	// requestHeadersFor. When the end-user has a full-access grant for the
	// target backend, every filter header is skipped. nil disables Step-0.
	serverAuth serverAuthorizer
	// zohoCatalog (optional) resolves a viewer's persisted Zoho catalog
	// state. Consulted on tools/list and tools/call so unconfigured
	// viewers get no Zoho tools (instead of an admin-catalog fallback).
	// nil falls back to the legacy behavior (live-fetch + admin fallback).
	zohoCatalog ZohoUserCatalog
	// neo4jAccess (optional) hides Neo4j template instances from callers
	// that are neither gateway admins nor holders of a server_authorizations
	// grant on that instance. nil allows everything.
	neo4jAccess *Neo4jAccess
}

// NewScopedGateway creates a handler that only exposes tools/resources/prompts
// from the given server IDs, optionally filtered to specific tools per server.
// instructions may be nil/empty — the composer then returns an empty string
// and the initialize response omits the `instructions` field.
func NewScopedGateway(gw *Gateway, allowedServerIDs map[string]bool, allowedTools map[string]map[string]bool, instructions []InstructionView) *ScopedGateway {
	return &ScopedGateway{
		name:          gw.name,
		version:       gw.version,
		registry:      gw.registry,
		allowedIDs:    allowedServerIDs,
		allowedTools:  allowedTools,
		instructions:  instructions,
		leexiAdmin:    gw.leexiAdmin,
		ringoverAdmin: gw.ringoverAdmin,
		bddResolver:   gw.bddResolver,
		gatewayUsers:  gw.gatewayUsers,
		serverAuth:    gw.serverAuth,
		zohoCatalog:   gw.zohoCatalog,
		neo4jAccess:   gw.neo4jAccess,
	}
}

// SetInjectInstructionsIntoTools switches instruction delivery from the
// initialize `instructions` field to tool descriptions. Called by the scope
// factory when the active OAuth2 client carries the flag.
func (sg *ScopedGateway) SetInjectInstructionsIntoTools(v bool) {
	sg.injectInstructionsIntoTools = v
}

// Handle dispatches a JSON-RPC request with scope filtering.
func (sg *ScopedGateway) Handle(ctx context.Context, req *mcp.Request) *mcp.Response {
	switch req.Method {
	case "initialize":
		return sg.handleInitialize(ctx, req)
	case "tools/list":
		return sg.handleToolsList(ctx, req)
	case "tools/call":
		return sg.handleToolsCall(ctx, req)
	case "resources/list":
		return sg.handleResourcesList(ctx, req)
	case "resources/read":
		return sg.handleResourcesRead(ctx, req)
	case "prompts/list":
		return sg.handlePromptsList(ctx, req)
	case "prompts/get":
		return sg.handlePromptsGet(ctx, req)
	default:
		return errorResp(req.ID, mcp.ErrMethodNotFound, fmt.Sprintf("method not found: %s", req.Method))
	}
}

func (sg *ScopedGateway) handleInitialize(ctx context.Context, req *mcp.Request) *mcp.Response {
	visible := sg.withoutDeniedNeo4j(ctx, sg.allowedIDs)
	caps := sg.registry.MergedCapabilitiesFiltered(visible)
	if caps.Tools == nil {
		caps.Tools = &mcp.ToolsCapability{}
	}
	name := sg.name
	if v, ok := ctx.Value(scopetoken.ScopeNameContextKey).(string); ok && v != "" {
		name = v
	}
	result := mcp.InitializeResult{
		ProtocolVersion: mcp.ProtocolVersion,
		Capabilities:    caps,
		ServerInfo:      mcp.Implementation{Name: name, Version: sg.version},
	}
	// Tool-description injection mode omits the initialize field entirely so
	// hosts that honor both channels never receive the text twice.
	if !sg.injectInstructionsIntoTools {
		instructions := sg.instructions
		if sg.neo4jAccess != nil {
			instructions = instructionsForVisible(instructions, visible)
		}
		result.Instructions = ComposeInstructions(instructions, name)
	}
	return okResp(req.ID, result)
}

// instructionsForVisible drops every per_server instruction none of whose
// linked servers is in visible, so an instruction bound to a hidden Neo4j
// instance (typically its graph schema) never reaches a denied caller.
// General rows (and rows with an empty Kind, treated as general) are kept.
// Applied only when the gate is wired, so the unwired path is unchanged.
func instructionsForVisible(instructions []InstructionView, visible map[string]bool) []InstructionView {
	out := make([]InstructionView, 0, len(instructions))
	for _, ins := range instructions {
		if ins.Kind == db.LLMInstructionRowKindPerServer && !anyVisible(ins.ServerIDs, visible) {
			continue
		}
		out = append(out, ins)
	}
	return out
}

func anyVisible(ids []string, visible map[string]bool) bool {
	for _, id := range ids {
		if visible[id] {
			return true
		}
	}
	return false
}

func (sg *ScopedGateway) handleToolsList(ctx context.Context, req *mcp.Request) *mcp.Response {
	// Narrow the scope to backends this caller may reach (min_role gate,
	// then the Neo4j template instance gate) before any of the Zoho
	// branching below reads sg.allowedIDs.
	allowedIDs := sg.withoutDeniedNeo4j(ctx, sg.allowedIDsMinusGated(ctx))

	// Backends hellodata : leur catalogue depend de l'appelant, donc il ne
	// peut pas venir du cache du registre. On les retire de la fusion et
	// on les interroge en direct.
	hdBackends := sg.hellodataBackendsInScope(allowedIDs)
	var hdTools []mcp.Tool
	if len(hdBackends) > 0 {
		sansHD := make(map[string]bool, len(allowedIDs))
		for id, ok := range allowedIDs {
			sansHD[id] = ok
		}
		for _, b := range hdBackends {
			delete(sansHD, b.ID)
			hdTools = append(hdTools, sg.fetchHellodataTools(ctx, b)...)
		}
		allowedIDs = sansHD
	}

	// Per-user Zoho tools/list — when an end-user identity is on the context
	// AND the scope contains a Zoho-tagged backend, fetch the tool catalog
	// live from mcp-zoho-service with the user's identity headers so the
	// client sees the user's own Zoho tools instead of the cached admin
	// catalog. Default flow (no identity, or no Zoho in scope) keeps using
	// the merged registry cache.
	email, hasEmail := scopetoken.EndUserEmailFromContext(ctx)
	zohoBackends := sg.zohoBackendsInScope()
	if !hasEmail || len(zohoBackends) == 0 {
		tools := sg.registry.MergedToolsFilteredWithTools(allowedIDs, sg.allowedTools)
		tools = append(tools, hdTools...)
		return sg.toolsListResp(req.ID, tools, nil)
	}

	// When the viewer is not configured for Zoho (no admin row + no per-user
	// row), drop every Zoho-tagged backend from the result. Returning the
	// admin catalog by fallback would leak admin tools onto a non-admin
	// client and let them issue calls against the admin upstream via the
	// findZohoFallback path.
	if sg.zohoCatalog != nil {
		granted := sg.zohoGranted(ctx, zohoBackends)
		state := sg.zohoCatalog.StateForEmail(ctx, email, granted)
		if !state.Configured {
			log.Printf("[scoped] tools/list email=%s: zoho catalog unconfigured (granted=%t) — omitting %d zoho backend(s) from result", email, granted, len(zohoBackends))
			tools := sg.registry.MergedToolsFilteredWithTools(sg.nonZohoAllowedIDs(allowedIDs, zohoBackends), sg.allowedTools)
			tools = append(tools, hdTools...)
			return sg.toolsListResp(req.ID, tools, nil)
		}
	}

	tools := sg.registry.MergedToolsFilteredWithTools(sg.nonZohoAllowedIDs(allowedIDs, zohoBackends), sg.allowedTools)
	// Live-fetched Zoho tools are absent from the registry index — record
	// their owning backend so per-server instruction rows still reach them.
	zohoIndex := make(map[string]string)
	for _, b := range zohoBackends {
		zt := sg.fetchZohoTools(ctx, b)
		for _, t := range zt {
			zohoIndex[t.Name] = b.ID
		}
		tools = append(tools, zt...)
	}
	tools = append(tools, hdTools...)
	return sg.toolsListResp(req.ID, tools, zohoIndex)
}

// toolsListResp finalizes a tools/list result. When tool-description
// injection is enabled, it appends the scope's instruction blocks to the
// matching tool descriptions (general rows → every tool, per_server rows →
// that server's tools). extraIndex supplements the registry's tool→server
// index for live-fetched tools the registry doesn't know (per-user Zoho).
func (sg *ScopedGateway) toolsListResp(id json.RawMessage, tools []mcp.Tool, extraIndex map[string]string) *mcp.Response {
	if tools == nil {
		tools = []mcp.Tool{}
	}
	if sg.injectInstructionsIntoTools && len(sg.instructions) > 0 {
		idx := sg.registry.ToolServerIndex(sg.allowedIDs)
		for name, sid := range extraIndex {
			idx[name] = sid
		}
		tools = DecorateToolsWithInstructions(tools, sg.instructions, idx, sg.name)
	}
	return okResp(id, mcp.ListToolsResult{Tools: tools})
}

// nonZohoAllowedIDs returns allowedIDs minus every backend in zohoBackends.
// Used by handleToolsList to split the merged-from-registry result from the
// per-user Zoho live-fetch (or the unconfigured-viewer omission).
func (sg *ScopedGateway) nonZohoAllowedIDs(allowedIDs map[string]bool, zohoBackends []*BackendServer) map[string]bool {
	zohoIDs := make(map[string]bool, len(zohoBackends))
	for _, b := range zohoBackends {
		zohoIDs[b.ID] = true
	}
	out := make(map[string]bool, len(allowedIDs))
	for id, ok := range allowedIDs {
		if ok && !zohoIDs[id] {
			out[id] = true
		}
	}
	return out
}

// gatedOutIDs returns the subset of sg.allowedIDs whose backend carries a
// min_role the caller behind ctx does not meet. Modelled on
// nonZohoAllowedIDs: the scope is narrowed per request rather than at cache
// build time, because the answer depends on who is asking.
func (sg *ScopedGateway) gatedOutIDs(ctx context.Context) map[string]bool {
	out := make(map[string]bool)
	for _, s := range sg.registry.All() {
		if !sg.allowedIDs[s.ID] || s.MinRole == "" {
			continue
		}
		if !sg.minRoleAllows(ctx, s) {
			out[s.ID] = true
		}
	}
	return out
}

// minRoleAllows applies b's min_role gate to the caller behind ctx: the
// caller's role reaches min_role, OR the caller holds a server_authorizations
// grant on b. The grant arm needs an end-user email (isServerAuthorized), so
// scope tokens and client_credentials stay gated exactly as before.
func (sg *ScopedGateway) minRoleAllows(ctx context.Context, b *BackendServer) bool {
	return GateAllows(b.MinRole, ctx, sg.gatewayUsers) || sg.isServerAuthorized(ctx, b.ID)
}

// allowedIDsMinusGated returns sg.allowedIDs without the gated-out backends.
// Returns sg.allowedIDs itself when nothing is gated, so the overwhelmingly
// common all-public case allocates nothing.
func (sg *ScopedGateway) allowedIDsMinusGated(ctx context.Context) map[string]bool {
	gated := sg.gatedOutIDs(ctx)
	if len(gated) == 0 {
		return sg.allowedIDs
	}
	out := make(map[string]bool, len(sg.allowedIDs))
	for id, ok := range sg.allowedIDs {
		if ok && !gated[id] {
			out[id] = true
		}
	}
	return out
}

// findZohoFallback returns the in-scope Zoho stub backend that owns the
// given tool name, along with the unprefixed name to forward upstream.
// Used by handleToolsCall when the registry lookup misses (the user's
// per-instance Zoho catalog exposes tools the admin instance doesn't,
// so they aren't cached in the registry). Matches happen on the
// (optional) Zoho tool_prefix or, when the stub has no prefix, on every
// Zoho-tagged backend in scope. Returns (nil, "") when no Zoho backend
// is in scope.
func (sg *ScopedGateway) findZohoFallback(name string) (*BackendServer, string) {
	zohoBackends := sg.zohoBackendsInScope()
	if len(zohoBackends) == 0 {
		return nil, ""
	}
	for _, b := range zohoBackends {
		if b.ToolPrefix == "" {
			return b, name
		}
		prefix := b.ToolPrefix + "_"
		if len(name) > len(prefix) && name[:len(prefix)] == prefix {
			return b, name[len(prefix):]
		}
	}
	return nil, ""
}

// zohoBackendsInScope returns the allowed backends carrying the Zoho tag
// (or the legacy "zoho" tool_prefix). Order is undefined — caller must not
// rely on it. Empty when no Zoho backend is in scope.
func (sg *ScopedGateway) zohoBackendsInScope() []*BackendServer {
	var out []*BackendServer
	for _, s := range sg.registry.All() {
		if !sg.allowedIDs[s.ID] {
			continue
		}
		if s.HasTag(zohoToolPrefix) || s.ToolPrefix == zohoToolPrefix {
			out = append(out, s)
		}
	}
	return out
}

// fetchZohoTools live-fetches a Zoho backend's tool catalog using the
// end-user identity headers from ctx. On error, falls back to the cached
// admin catalog so the client never sees an empty tool list because of a
// transient upstream failure. Applies the same per-server allow-list
// filter as the cached path.
func (sg *ScopedGateway) fetchZohoTools(ctx context.Context, b *BackendServer) []mcp.Tool {
	headers := sg.requestHeadersFor(ctx, b)
	client := transport.NewBackendClientWithEndpoint(b.MessageURL, headers)
	liveTools, err := client.ListTools(ctx)
	if err != nil {
		log.Printf("[scoped] zoho tools/list live-fetch backend=%s err=%v — falling back to cached admin tools", b.ID, err)
		return sg.registry.MergedToolsFilteredWithTools(map[string]bool{b.ID: true}, sg.allowedTools)
	}
	log.Printf("[scoped] zoho tools/list live-fetch backend=%s live_count=%d", b.ID, len(liveTools))
	// Zoho catalogs are per-viewer and dynamic. The OAuth2 client / scope
	// token's tool allow-list (sg.allowedTools[b.ID]) was selected against
	// the admin catalog at issuance time and cannot represent the live
	// per-user catalog 1:1. Surface every live tool to the MCP client so
	// they actually see their own catalog — buildServerList (JSON API)
	// and the consent HTML already do the same. Non-Zoho backends keep
	// their per-tool filter via MergedToolsFilteredWithTools.
	out := make([]mcp.Tool, 0, len(liveTools))
	for _, t := range liveTools {
		out = append(out, mcp.Tool{
			Name:        PrefixedToolName(b.ToolPrefix, t.Name),
			Description: t.Description,
			InputSchema: t.InputSchema,
			IsActive:    true,
		})
	}
	return out
}

// hellodataBackendsInScope returns the allowed hellodata backends in the
// current scope. Order is undefined.
func (sg *ScopedGateway) hellodataBackendsInScope(allowedIDs map[string]bool) []*BackendServer {
	var out []*BackendServer
	for _, s := range sg.registry.All() {
		if allowedIDs[s.ID] && identityRecheck(s.ToolPrefix) {
			out = append(out, s)
		}
	}
	return out
}

// findHellodataFallback returns the in-scope hellodata backend whose
// prefix the tool name carries, with the unprefixed name to forward.
// (nil, "") when none matches.
func (sg *ScopedGateway) findHellodataFallback(name string) (*BackendServer, string) {
	for _, b := range sg.hellodataBackendsInScope(sg.allowedIDs) {
		prefix := b.ToolPrefix + "_"
		if len(name) > len(prefix) && name[:len(prefix)] == prefix {
			return b, name[len(prefix):]
		}
	}
	return nil, ""
}

// fetchHellodataTools queries the backend with the caller's identity. The
// backend returns its tools to an authorized caller, an empty list
// otherwise.
//
// DELIBERATE DIVERGENCE from fetchZohoTools: on failure, the fallback is the
// EMPTY LIST, not the cached catalog. Falling back to the cache would make
// the tools visible to everyone the moment the backend is unreachable,
// which is exactly what this hiding exists to prevent. Do not "harmonize"
// with the Zoho path.
func (sg *ScopedGateway) fetchHellodataTools(ctx context.Context, b *BackendServer) []mcp.Tool {
	headers := sg.requestHeadersFor(ctx, b)
	client := transport.NewBackendClientWithEndpoint(b.MessageURL, headers)
	liveTools, err := client.ListTools(ctx)
	if err != nil {
		log.Printf("[scoped] hellodata tools/list live-fetch backend=%s err=%v — liste vide (pas de repli sur le cache)", b.ID, err)
		return nil
	}
	if len(liveTools) == 0 {
		return nil
	}
	// Le catalogue vient du live-fetch, JAMAIS du registre : celui-ci est
	// alimente par DiscoverAndRegister, qui interroge le backend sans
	// X-End-User-Email et recoit donc toujours la liste vide. S'appuyer sur
	// lui rendrait la liste vide pour tout le monde, y compris un admin.
	out := make([]mcp.Tool, 0, len(liveTools))
	for _, t := range liveTools {
		out = append(out, mcp.Tool{
			Name:        PrefixedToolName(b.ToolPrefix, t.Name),
			Description: t.Description,
			InputSchema: t.InputSchema,
			IsActive:    true,
		})
	}
	return out
}

func (sg *ScopedGateway) handleToolsCall(ctx context.Context, req *mcp.Request) *mcp.Response {
	var params mcp.CallToolParams
	if err := json.Unmarshal(req.Params, &params); err != nil {
		return errorResp(req.ID, mcp.ErrInvalidParams, "invalid params")
	}

	backend, originalName := sg.registry.FindByToolFilteredWithTools(params.Name, sg.allowedIDs, sg.allowedTools)
	if backend == nil {
		// hellodata fallback: the registry never holds hellodata tools —
		// discovery queries the service without identity and gets an empty
		// list (see fetchHellodataTools) — so a "hellodata_" name is routed
		// to the in-scope hellodata backend. Checked before the Zoho branch,
		// whose unconfigured-catalog refusal would otherwise answer first.
		// The min_role and Neo4jAccess checks below still decide access.
		backend, originalName = sg.findHellodataFallback(params.Name)
	}
	if backend == nil {
		// Zoho fallback: the registry only caches the admin tool catalog;
		// per-user upstreams expose tools the admin instance doesn't have
		// (see tools/list live-fetch path). When the unknown tool name
		// targets the Zoho stub (matching prefix, or no prefix and a Zoho
		// backend is in scope) and the caller carries an end-user identity,
		// route to that stub so mcp-zoho-service can forward to the user's
		// upstream where the tool actually lives. Skip the fallback when
		// the viewer has no resolved Zoho catalog — calling through to the
		// stub would surface admin tools to a non-configured user.
		if email, hasEmail := scopetoken.EndUserEmailFromContext(ctx); hasEmail {
			if sg.zohoCatalog != nil {
				granted := sg.zohoGranted(ctx, sg.zohoBackendsInScope())
				state := sg.zohoCatalog.StateForEmail(ctx, email, granted)
				if !state.Configured {
					log.Printf("[scoped] tools/call email=%s name=%s: zoho catalog unconfigured — refusing fallback", email, params.Name)
					return errorResp(req.ID, mcp.ErrInvalidParams, fmt.Sprintf("unknown tool: %s", params.Name))
				}
			}
			if b, orig := sg.findZohoFallback(params.Name); b != nil {
				log.Printf("[scoped] tools/call zoho fallback name=%s backend=%s original=%s — registry miss but routing to zoho stub", params.Name, b.ID, orig)
				backend = b
				originalName = orig
			}
		}
		if backend == nil {
			return errorResp(req.ID, mcp.ErrInvalidParams, fmt.Sprintf("unknown tool: %s", params.Name))
		}
	}

	if !sg.minRoleAllows(ctx, backend) {
		email, _ := scopetoken.EndUserEmailFromContext(ctx)
		log.Printf("[scoped] tools/call DENIED name=%s backend=%s min_role=%q email=%q — caller does not meet the server's required role", params.Name, backend.ID, backend.MinRole, email)
		return errorResp(req.ID, mcp.ErrInvalidParams, fmt.Sprintf("tool %q is not allowed: this server requires the gateway role %q", params.Name, backend.MinRole))
	}
	if denied := sg.neo4jDenied(ctx, req.ID, backend, "tools/call"); denied != nil {
		return denied
	}

	// Compute per-request backend headers, starting from the static auth
	// headers configured at registration. Augment with the Leexi participant-scope
	// header when the request is bound for the Leexi backend AND the active
	// scope token / OAuth2 client declares a participant filter.
	headers := sg.requestHeadersFor(ctx, backend)

	// Forward with the original (unprefixed) tool name to the backend
	backendParams := mcp.CallToolParams{Name: originalName, Arguments: params.Arguments}
	client := transport.NewBackendClientWithEndpoint(backend.MessageURL, headers)
	result, err := client.CallTool(ctx, backendParams)
	if err != nil {
		return errorResp(req.ID, mcp.ErrInternalError, err.Error())
	}
	return okResp(req.ID, result)
}

// requestHeadersFor returns the set of headers to send to backend on this
// particular tool call. It clones backend.AuthHeaders so the static map is
// never mutated, and adds the per-backend ownership headers when applicable
// (X-Leexi-Allowed-Participants for the Leexi backend, X-BDD-Allowed-Tables
// for BDD-tagged backends).
func (sg *ScopedGateway) requestHeadersFor(ctx context.Context, backend *BackendServer) map[string]string {
	headers := make(map[string]string, len(backend.AuthHeaders)+1)
	for k, v := range backend.AuthHeaders {
		headers[k] = v
	}
	// Identity forwarding is independent of every filter step below, so it
	// also applies under a server-level full-access grant.
	injectAgentIdentity(ctx, headers, backend)

	// Step 0 — server-level full-access grant. When the end-user is granted
	// unfiltered access on this specific server, skip every filter header
	// and let the backend treat the call as unrestricted. Per-server (matched
	// by backend.ID) and per-email (from EndUserEmailContextKey).
	if sg.isServerAuthorized(ctx, backend.ID) {
		log.Printf("[scoped] server-authorization bypass for backend %s", backend.ID)
		// Zoho routes per-identity downstream: mcp-zoho-service's resolver keys
		// on X-End-User-Email to pick the upstream and only escalates to the
		// admin row when that email holds a grant (resolver Branch 2). Keep the
		// identity headers so the granted caller actually resolves to the admin
		// Zoho account — the bypass only skips the X-Zoho-Allowed-User *filter*.
		if backend.HasTag(zohoToolPrefix) || backend.ToolPrefix == zohoToolPrefix {
			sg.injectZohoIdentity(ctx, headers, backend)
		}
		// hellodata authenticates on these headers, it is not filtered by
		// them: dropping the identity here would make the grant refuse the
		// very caller it authorizes.
		if identityRecheck(backend.ToolPrefix) {
			sg.injectHellodataIdentity(ctx, headers, true)
		}
		return headers
	}

	// Zoho dispatch fires on either the "zoho" tag (preferred) OR
	// tool_prefix=="zoho" (legacy). Tag-based identification lets operators
	// configure the proxy stub `mcp_servers` row independently of the
	// tool_prefix used to namespace tools. Leexi / Ringover / BDD still
	// dispatch on tool_prefix.
	if backend.HasTag(zohoToolPrefix) || backend.ToolPrefix == zohoToolPrefix {
		sg.injectZohoHeader(ctx, headers, backend)
	} else {
		switch backend.ToolPrefix {
		case leexiToolPrefix:
			sg.injectLeexiHeader(ctx, headers)
		case ringoverToolPrefix:
			sg.injectRingoverHeader(ctx, headers)
		case bddToolPrefix:
			sg.injectBDDHeader(ctx, headers)
		default:
			if identityRecheck(backend.ToolPrefix) {
				sg.injectHellodataIdentity(ctx, headers, false)
			}
		}
	}
	return headers
}

// injectHellodataIdentity posts the end-user's identity for
// mcp-hellodata-service, which re-checks the gateway's decision: admin role,
// or granted (a server_authorizations row on this backend, found by Step 0).
//
// Fail-closed at emission: when the role cannot be resolved — repository not
// wired, SQL error, email with no row in gateway_users — NO role header is
// sent at all. X-End-User-Granted is sent only as "true", never "false":
// downstream, any default would become an effective right.
//
// With no email on the context, nothing is posted at all. That covers scope
// tokens, client_credentials grants, and health probes; the backend will
// refuse, and that is the intended behavior.
func (sg *ScopedGateway) injectHellodataIdentity(ctx context.Context, headers map[string]string, granted bool) {
	email, ok := scopetoken.EndUserEmailFromContext(ctx)
	if !ok || email == "" {
		return
	}
	headers[EndUserEmailHeader] = email
	if granted {
		headers[EndUserGrantedHeader] = "true"
	}
	role, ok := gatewayUserRole(sg.gatewayUsers, email)
	if !ok {
		log.Printf("[scoped] hellodata: role non resolu pour %s — aucun en-tete de role envoye", email)
		return
	}
	headers[EndUserRoleHeader] = role
}

// isServerAuthorized returns true when the request's end-user has an explicit
// full-access grant for this server. Returns false when:
//   - serverAuthorizer is not configured (boot-time choice)
//   - no email in context (client_credentials grant — there's no user to
//     match a grant against)
//   - email is in context but no row in server_authorizations
func (sg *ScopedGateway) isServerAuthorized(ctx context.Context, serverID string) bool {
	if sg.serverAuth == nil {
		return false
	}
	email, ok := scopetoken.EndUserEmailFromContext(ctx)
	if !ok {
		return false
	}
	return sg.serverAuth.IsAuthorized(serverID, email)
}

// zohoGranted reports whether the request's end-user holds a server-auth grant
// on any in-scope Zoho backend. A grant routes the caller to the admin Zoho
// row downstream (mcp-zoho-service resolver Branch 2), so the gateway must
// surface the admin catalog instead of omitting Zoho for a viewer who has no
// personal zoho_imports row. Returns false for client_credentials grants (no
// email on context) and when serverAuth is not wired.
func (sg *ScopedGateway) zohoGranted(ctx context.Context, zohoBackends []*BackendServer) bool {
	for _, b := range zohoBackends {
		if sg.isServerAuthorized(ctx, b.ID) {
			return true
		}
	}
	return false
}

// injectLeexiHeader resolves the active Leexi filter and writes the
// X-Leexi-Allowed-Participants header. Mutates the headers map in place.
//
// Resolution order:
//  1. Auto-self override — when the request carries an end-user email and
//     that email maps to a Leexi user, the request is locked to that user
//     regardless of the admin-configured filter (per-backend independent).
//  2. Admin-configured filter — used when no email is on context (typically
//     a client_credentials grant) OR when the end-user is a gateway admin
//     without a Leexi account.
//  3. Otherwise (email present, no Leexi match, not a gateway admin) —
//     deny-sentinel so the downstream service rejects every call.
func (sg *ScopedGateway) injectLeexiHeader(ctx context.Context, headers map[string]string) {
	// Step 1 — auto-self override (per-backend independent).
	if uuid, denied := sg.tryAutoSelfLeexi(ctx); uuid != "" {
		headers[LeexiAllowedParticipantsHeader] = uuid
		return
	} else if denied {
		log.Printf("[scoped] leexi auto-self denied: end-user has no Leexi match and is not a gateway admin")
		headers[LeexiAllowedParticipantsHeader] = "00000000-0000-0000-0000-000000000000"
		return
	}

	// Step 2 — admin-configured filter (existing path; reached when no email
	// in context OR end-user is a gateway admin without a Leexi account).
	filter, ok := scopetoken.LeexiFilterFromContext(ctx)
	if !ok || filter == nil {
		return
	}
	participants := sg.resolveLeexiParticipants(ctx, filter)
	if len(participants) == 0 {
		log.Printf("[scoped] leexi filter mode=%q resolved to empty allow-list — sending deny sentinel", filter.Mode)
		headers[LeexiAllowedParticipantsHeader] = "00000000-0000-0000-0000-000000000000"
		return
	}
	headers[LeexiAllowedParticipantsHeader] = strings.Join(participants, ",")
}

// tryAutoSelfLeexi runs the auto-self override for the Leexi backend. Return
// values:
//   - (uuid, false) — override succeeded, caller should inject the UUID.
//   - ("", true)    — email present, no Leexi match, end-user is not a
//     gateway admin → caller should inject deny-sentinel.
//   - ("", false)   — no email OR end-user is a gateway admin → caller should
//     fall through to the admin-configured filter.
func (sg *ScopedGateway) tryAutoSelfLeexi(ctx context.Context) (string, bool) {
	email, ok := scopetoken.EndUserEmailFromContext(ctx)
	if !ok {
		return "", false
	}
	if sg.leexiAdmin == nil || !sg.leexiAdmin.Enabled() {
		return "", false
	}
	user, err := sg.leexiAdmin.FindUserByEmail(ctx, email)
	if err == nil {
		return user.UUID, false
	}
	if sg.isGatewayAdmin(email) {
		return "", false
	}
	return "", true
}

// isGatewayAdmin returns true when the email belongs to a gateway_users row
// with Role=admin. Returns false when the repo isn't configured, the row is
// missing, or the role is anything else.
//
// Note the asymmetry with the access gate: here false means "not an admin, so
// fall through to the admin-configured filter" — permissive by design for the
// Leexi/Ringover auto-self override. GateAllowsEmail treats the same
// uncertainty as a denial. Both share gatewayUserRole; only the reading of a
// failed lookup differs.
func (sg *ScopedGateway) isGatewayAdmin(email string) bool {
	role, ok := gatewayUserRole(sg.gatewayUsers, email)
	return ok && role == auth.RoleAdmin
}

// injectRingoverHeader is the Ringover-side mirror of injectLeexiHeader:
// auto-self override first, admin-configured filter second, deny-sentinel
// for non-admin end-users without a Ringover match. See injectLeexiHeader
// for the full resolution-order rationale.
func (sg *ScopedGateway) injectRingoverHeader(ctx context.Context, headers map[string]string) {
	// Step 1 — auto-self override (per-backend independent).
	if id, denied := sg.tryAutoSelfRingover(ctx); id != "" {
		headers[RingoverAllowedUserIDsHeader] = id
		return
	} else if denied {
		log.Printf("[scoped] ringover auto-self denied: end-user has no Ringover match and is not a gateway admin")
		headers[RingoverAllowedUserIDsHeader] = "0"
		return
	}

	// Step 2 — admin-configured filter (existing path).
	filter, ok := scopetoken.RingoverFilterFromContext(ctx)
	if !ok || filter == nil {
		return
	}
	ids := sg.resolveRingoverAllowedUsers(ctx, filter)
	if len(ids) == 0 {
		log.Printf("[scoped] ringover filter mode=%q resolved to empty allow-list — sending deny sentinel", filter.Mode)
		headers[RingoverAllowedUserIDsHeader] = "0"
		return
	}
	parts := make([]string, len(ids))
	for i, id := range ids {
		parts[i] = strconv.Itoa(id)
	}
	headers[RingoverAllowedUserIDsHeader] = strings.Join(parts, ",")
}

// tryAutoSelfRingover mirrors tryAutoSelfLeexi for the Ringover backend.
func (sg *ScopedGateway) tryAutoSelfRingover(ctx context.Context) (string, bool) {
	email, ok := scopetoken.EndUserEmailFromContext(ctx)
	if !ok {
		return "", false
	}
	if sg.ringoverAdmin == nil || !sg.ringoverAdmin.Enabled() {
		return "", false
	}
	user, err := sg.ringoverAdmin.FindUserByEmail(ctx, email)
	if err == nil {
		return strconv.Itoa(user.UserID), false
	}
	if sg.isGatewayAdmin(email) {
		return "", false
	}
	return "", true
}

// injectBDDHeader resolves the active BDD allow-list (a slice of
// bdd_used_tables.id values) into a JSON array of {database_id, table_name}
// pairs and writes the X-BDD-Allowed-Tables header. Behaviour:
//   - No BDD scope on the request → no header (full access).
//   - Filter set, every referenced ID resolves successfully → header with the
//     full list.
//   - Filter set, some/all IDs absent from the registry (deleted upstream)
//     → header with whatever resolved; if nothing resolved, an empty JSON
//     array is sent so the backend denies every call (fail-closed).
//   - bddResolver not configured but filter set → empty array (also fail-closed).
func (sg *ScopedGateway) injectBDDHeader(ctx context.Context, headers map[string]string) {
	ids, ok := scopetoken.BDDFilterFromContext(ctx)
	if !ok {
		return
	}
	pairs := sg.resolveBDDPairs(ctx, ids)
	encoded, err := json.Marshal(pairs)
	if err != nil {
		// json.Marshal of []bddTablePair never fails in practice. Log and
		// fall back to a safe deny-all so we never accidentally lift the
		// scope on a transient error.
		log.Printf("[scoped] marshal bdd allow-list: %v", err)
		headers[BDDAllowedTablesHeader] = "[]"
		return
	}
	headers[BDDAllowedTablesHeader] = string(encoded)
	if len(pairs) == 0 {
		log.Printf("[scoped] bdd filter resolved to empty allow-list — sending deny-all (header=[])")
	}
}

// bddTablePair is the wire shape for a single entry in X-BDD-Allowed-Tables.
// Mirrors the contract documented in the task brief: numeric database id +
// catalog table name, no other metadata.
type bddTablePair struct {
	DatabaseID int    `json:"database_id"`
	TableName  string `json:"table_name"`
}

// resolveBDDPairs translates a slice of bdd_used_tables.id values into the
// corresponding (database_id, table_name) tuples. Missing rows (deleted
// in the registry between cache load and this call) are skipped silently —
// the caller decides what an empty result means.
func (sg *ScopedGateway) resolveBDDPairs(ctx context.Context, ids []string) []bddTablePair {
	if sg.bddResolver == nil {
		return nil
	}
	out := make([]bddTablePair, 0, len(ids))
	for _, id := range ids {
		row, err := sg.bddResolver.GetTable(ctx, id)
		if err != nil {
			log.Printf("[scoped] bdd resolve id=%s: %v (skipped)", id, err)
			continue
		}
		out = append(out, bddTablePair{DatabaseID: row.DatabaseID, TableName: row.Name})
	}
	return out
}

// resolveLeexiParticipants turns a (mode, allowed-users, allowed-teams) tuple
// into a flat list of participant UUIDs to authorise. For "teams" mode it
// consults the leexiadmin client cache; for the other modes it simply returns
// the stored user UUIDs.
func (sg *ScopedGateway) resolveLeexiParticipants(ctx context.Context, f *scopetoken.LeexiFilterContext) []string {
	switch f.Mode {
	case "users", "creator":
		return f.AllowedUserUUIDs
	case "teams":
		if sg.leexiAdmin == nil || !sg.leexiAdmin.Enabled() {
			log.Printf("[scoped] leexi filter mode=teams but leexiadmin client is not configured")
			return nil
		}
		uuids, err := sg.leexiAdmin.ResolveTeamMembers(ctx, f.AllowedTeamUUIDs)
		if err != nil {
			log.Printf("[scoped] resolve team members: %v", err)
			return nil
		}
		return uuids
	case "self":
		email, ok := scopetoken.EndUserEmailFromContext(ctx)
		if !ok {
			log.Printf("[scoped] leexi filter mode=self but no end-user email on context (likely client_credentials grant) — deny-all")
			return nil
		}
		if sg.leexiAdmin == nil || !sg.leexiAdmin.Enabled() {
			log.Printf("[scoped] leexi filter mode=self but leexiadmin client is not configured")
			return nil
		}
		user, err := sg.leexiAdmin.FindUserByEmail(ctx, email)
		if err != nil {
			log.Printf("[scoped] leexi self-mode: email %q not found: %v", email, err)
			return nil
		}
		return []string{user.UUID}
	default:
		return nil
	}
}

// resolveRingoverAllowedUsers is the Ringover-side mirror of
// resolveLeexiParticipants. Returns the user-id set to inject into the
// outbound header.
func (sg *ScopedGateway) resolveRingoverAllowedUsers(ctx context.Context, f *scopetoken.RingoverFilterContext) []int {
	switch f.Mode {
	case "users", "creator":
		return f.AllowedUserIDs
	case "teams":
		if sg.ringoverAdmin == nil || !sg.ringoverAdmin.Enabled() {
			log.Printf("[scoped] ringover filter mode=teams but ringoveradmin client is not configured")
			return nil
		}
		ids, err := sg.ringoverAdmin.ResolveTeamMembers(ctx, f.AllowedTeamIDs)
		if err != nil {
			log.Printf("[scoped] resolve ringover team members: %v", err)
			return nil
		}
		return ids
	case "self":
		email, ok := scopetoken.EndUserEmailFromContext(ctx)
		if !ok {
			log.Printf("[scoped] ringover filter mode=self but no end-user email on context (likely client_credentials grant) — deny-all")
			return nil
		}
		if sg.ringoverAdmin == nil || !sg.ringoverAdmin.Enabled() {
			log.Printf("[scoped] ringover filter mode=self but ringoveradmin client is not configured")
			return nil
		}
		user, err := sg.ringoverAdmin.FindUserByEmail(ctx, email)
		if err != nil {
			log.Printf("[scoped] ringover self-mode: email %q not found: %v", email, err)
			return nil
		}
		return []int{user.UserID}
	default:
		return nil
	}
}

// injectZohoHeader resolves the Zoho filter for this request.
//
// Step 1 — when the backend is an imported Zoho server (non-empty
// TemplateSlug + non-empty CreatedBy), inject the server's created_by as
// the allowed user. Per-server, deterministic; end-user identity is not
// consulted.
//
// Step 2 — otherwise, resolve the admin-configured per-token /
// per-OAuth2-client filter:
//   - mode "none" or no filter on ctx → no header (unrestricted backend)
//   - mode "users" with non-empty list → comma-joined emails
//   - mode "users" with empty list → deny sentinel
//   - mode "creator" with non-empty CreatorEmail → single email
//   - mode "creator" with empty CreatorEmail → deny sentinel
func (sg *ScopedGateway) injectZohoIdentity(ctx context.Context, headers map[string]string, backend *BackendServer) {
	// Identity headers for mcp-zoho-service. Independent of the X-Zoho-Allowed-User
	// filter feature: these are always injected on Zoho backends when an end-user
	// is on context, so the downstream router can pick the right per-user upstream.
	if email, ok := scopetoken.EndUserEmailFromContext(ctx); ok {
		headers[EndUserEmailHeader] = email
		if at := strings.IndexByte(email, '@'); at > 0 {
			headers["X-End-User-Login"] = email[:at]
		}
		log.Printf("[scoped] zoho injectHeaders backend=%s tool_prefix=%s email=%s — forwarding identity", backend.ID, backend.ToolPrefix, email)
	} else {
		log.Printf("[scoped] zoho injectHeaders backend=%s tool_prefix=%s NO end_user_email in ctx — discovery/health probe or non-OAuth2 grant", backend.ID, backend.ToolPrefix)
	}
}

func (sg *ScopedGateway) injectZohoHeader(ctx context.Context, headers map[string]string, backend *BackendServer) {
	sg.injectZohoIdentity(ctx, headers, backend)

	// Step 1 — auto-filter on imported Zoho servers.
	if backend.TemplateSlug != "" && backend.CreatedBy != "" {
		headers[ZohoAllowedUserHeader] = backend.CreatedBy
		return
	}

	// Step 2 — admin-configured filter.
	filter, ok := scopetoken.ZohoFilterFromContext(ctx)
	if !ok || filter == nil || filter.Mode == "none" {
		return
	}
	switch filter.Mode {
	case "users":
		if len(filter.AllowedEmails) == 0 {
			headers[ZohoAllowedUserHeader] = zohoDenySentinel
			return
		}
		headers[ZohoAllowedUserHeader] = strings.Join(filter.AllowedEmails, ",")
	case "creator":
		if filter.CreatorEmail == "" {
			headers[ZohoAllowedUserHeader] = zohoDenySentinel
			return
		}
		headers[ZohoAllowedUserHeader] = filter.CreatorEmail
	}
}

func (sg *ScopedGateway) handleResourcesList(ctx context.Context, req *mcp.Request) *mcp.Response {
	// Narrow the scope to backends this caller may reach — mirrors
	// handleToolsList so a gated backend's resources never appear for a
	// caller that doesn't meet its min_role (including mcp_… scope tokens
	// and client_credentials grants, which never carry an end-user email).
	resources := sg.registry.MergedResourcesFiltered(sg.withoutDeniedNeo4j(ctx, sg.allowedIDsMinusGated(ctx)))
	if resources == nil {
		resources = []mcp.Resource{}
	}
	return okResp(req.ID, mcp.ListResourcesResult{Resources: resources})
}

func (sg *ScopedGateway) handleResourcesRead(ctx context.Context, req *mcp.Request) *mcp.Response {
	var params mcp.ReadResourceParams
	if err := json.Unmarshal(req.Params, &params); err != nil {
		return errorResp(req.ID, mcp.ErrInvalidParams, "invalid params")
	}

	backend := sg.registry.FindByResourceFiltered(params.URI, sg.allowedIDs)
	if backend == nil {
		return errorResp(req.ID, mcp.ErrInvalidParams, fmt.Sprintf("unknown resource: %s", params.URI))
	}
	if denied := sg.neo4jDenied(ctx, req.ID, backend, "resources/read"); denied != nil {
		return denied
	}

	if !sg.minRoleAllows(ctx, backend) {
		email, _ := scopetoken.EndUserEmailFromContext(ctx)
		log.Printf("[scoped] resources/read DENIED uri=%s backend=%s min_role=%q email=%q — caller does not meet the server's required role", params.URI, backend.ID, backend.MinRole, email)
		return errorResp(req.ID, mcp.ErrInvalidParams, fmt.Sprintf("resource %q is not allowed: this server requires the gateway role %q", params.URI, backend.MinRole))
	}

	client := transport.NewBackendClientWithEndpoint(backend.MessageURL, backend.AuthHeaders)
	result, err := client.ReadResource(ctx, params)
	if err != nil {
		return errorResp(req.ID, mcp.ErrInternalError, err.Error())
	}
	return okResp(req.ID, result)
}

func (sg *ScopedGateway) handlePromptsList(ctx context.Context, req *mcp.Request) *mcp.Response {
	// See handleResourcesList: same gate-aware narrowing.
	prompts := sg.registry.MergedPromptsFiltered(sg.withoutDeniedNeo4j(ctx, sg.allowedIDsMinusGated(ctx)))
	if prompts == nil {
		prompts = []mcp.Prompt{}
	}
	return okResp(req.ID, mcp.ListPromptsResult{Prompts: prompts})
}

func (sg *ScopedGateway) handlePromptsGet(ctx context.Context, req *mcp.Request) *mcp.Response {
	var params mcp.GetPromptParams
	if err := json.Unmarshal(req.Params, &params); err != nil {
		return errorResp(req.ID, mcp.ErrInvalidParams, "invalid params")
	}

	backend := sg.registry.FindByPromptFiltered(params.Name, sg.allowedIDs)
	if backend == nil {
		return errorResp(req.ID, mcp.ErrInvalidParams, fmt.Sprintf("unknown prompt: %s", params.Name))
	}
	if denied := sg.neo4jDenied(ctx, req.ID, backend, "prompts/get"); denied != nil {
		return denied
	}

	if !sg.minRoleAllows(ctx, backend) {
		email, _ := scopetoken.EndUserEmailFromContext(ctx)
		log.Printf("[scoped] prompts/get DENIED name=%s backend=%s min_role=%q email=%q — caller does not meet the server's required role", params.Name, backend.ID, backend.MinRole, email)
		return errorResp(req.ID, mcp.ErrInvalidParams, fmt.Sprintf("prompt %q is not allowed: this server requires the gateway role %q", params.Name, backend.MinRole))
	}

	client := transport.NewBackendClientWithEndpoint(backend.MessageURL, backend.AuthHeaders)
	result, err := client.GetPrompt(ctx, params)
	if err != nil {
		return errorResp(req.ID, mcp.ErrInternalError, err.Error())
	}
	return okResp(req.ID, result)
}

// withoutDeniedNeo4j returns ids minus every registered backend the
// request's caller may not reach under the Neo4j template instance gate.
// With no gate wired it returns ids unchanged. Omissions are not logged —
// listing verbs would log one line per hidden backend on every call.
func (sg *ScopedGateway) withoutDeniedNeo4j(ctx context.Context, ids map[string]bool) map[string]bool {
	if sg.neo4jAccess == nil {
		return ids
	}
	out := make(map[string]bool, len(ids))
	for id, ok := range ids {
		if !ok {
			continue
		}
		if b := sg.registry.FindByID(id); b != nil && !sg.neo4jAccess.Allows(ctx, b) {
			continue
		}
		out[id] = true
	}
	return out
}

// neo4jDenied returns the access-denied JSON-RPC error when backend is a
// Neo4j template instance the caller may not reach, nil otherwise. Every
// denial is logged with the backend id, template slug and caller email.
func (sg *ScopedGateway) neo4jDenied(ctx context.Context, id json.RawMessage, backend *BackendServer, verb string) *mcp.Response {
	if sg.neo4jAccess.Allows(ctx, backend) {
		return nil
	}
	email, _ := scopetoken.EndUserEmailFromContext(ctx)
	log.Printf("[neo4j-access] %s denied backend=%s template_slug=%q email=%q", verb, backend.ID, sg.neo4jAccess.DenialSlug(backend), email)
	return errorResp(id, mcp.ErrInvalidRequest, Neo4jAccessDeniedMessage)
}
