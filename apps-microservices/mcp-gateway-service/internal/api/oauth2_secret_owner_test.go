package api

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"mcp-gateway/internal/auth"
	"mcp-gateway/internal/crypto"
	"mcp-gateway/internal/repository"
)

// TestOAuth2SecretOwnerOnly: the decrypted OAuth2 client secret is returned
// only to the client's creator (case-insensitive email) on list, get, update
// and revoke. Another admin sees the same JSON without client_secret, so a
// capped admin cannot copy a wider client. The create response is unchanged.
func TestOAuth2SecretOwnerOnly(t *testing.T) {
	h, _, gdb := newAccessLevelTestEnv(t)
	const ddl = `
		CREATE TABLE oauth2_clients (
			id TEXT PRIMARY KEY,
			name TEXT NOT NULL DEFAULT '',
			description TEXT NOT NULL DEFAULT '',
			secret_hash TEXT NOT NULL,
			secret_prefix TEXT NOT NULL DEFAULT '',
			encrypted_secret BLOB,
			redirect_uris TEXT,
			grant_types TEXT,
			token_auth_method TEXT NOT NULL DEFAULT 'client_secret_post',
			dynamically_registered INTEGER NOT NULL DEFAULT 0,
			access_token_ttl INTEGER NOT NULL DEFAULT 3600,
			expires_at DATETIME,
			is_active INTEGER NOT NULL DEFAULT 1,
			created_by TEXT NOT NULL DEFAULT '',
			created_at DATETIME,
			updated_at DATETIME,
			leexi_filter_mode TEXT NOT NULL DEFAULT 'none',
			leexi_allowed_user_uuids TEXT,
			leexi_allowed_team_uuids TEXT,
			ringover_filter_mode TEXT NOT NULL DEFAULT 'none',
			ringover_allowed_user_ids TEXT,
			ringover_allowed_team_ids TEXT,
			zoho_filter_mode TEXT NOT NULL DEFAULT 'none',
			zoho_allowed_emails TEXT,
			inject_instructions_into_tools INTEGER NOT NULL DEFAULT 0
		);
		CREATE TABLE oauth2_client_servers (client_id TEXT NOT NULL, server_id TEXT NOT NULL, PRIMARY KEY (client_id, server_id));
		CREATE TABLE oauth2_client_tools (client_id TEXT NOT NULL, server_id TEXT NOT NULL, tool_name TEXT NOT NULL, PRIMARY KEY (client_id, server_id, tool_name));
		CREATE TABLE oauth2_client_instructions (client_id TEXT NOT NULL, instruction_id TEXT NOT NULL);
		CREATE TABLE oauth2_client_bdd_tables (client_id TEXT NOT NULL, used_table_id TEXT NOT NULL);`
	if err := gdb.Exec(ddl).Error; err != nil {
		t.Fatalf("create oauth2 tables: %v", err)
	}
	enc, err := crypto.NewEncryptor(strings.Repeat("ab", 32))
	if err != nil {
		t.Fatalf("encryptor: %v", err)
	}
	h.SetOAuth2Repo(repository.NewOAuth2Repo(gdb, enc), nil)

	as := func(email, method, target, body string) *http.Request {
		r := httptest.NewRequest(method, target, strings.NewReader(body))
		return r.WithContext(ctxWith(auth.RoleAdmin, email))
	}

	// Create response is unchanged: the creator gets the raw secret.
	rec := httptest.NewRecorder()
	h.createOAuth2Client(rec, as(testCallerEmail, http.MethodPost, "/api/v1/oauth2/clients",
		`{"name":"c","server_ids":["srv-other"]}`))
	if rec.Code != http.StatusCreated {
		t.Fatalf("create status = %d body = %s", rec.Code, rec.Body.String())
	}
	var created CreateOAuth2ClientResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &created); err != nil || created.ClientSecret == "" {
		t.Fatalf("create response must carry the raw secret, err=%v body=%s", err, rec.Body.String())
	}
	secret, id := created.ClientSecret, created.ID

	decode := func(what, email string, rec *httptest.ResponseRecorder) map[string]interface{} {
		t.Helper()
		var body map[string]interface{}
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || rec.Code != http.StatusOK {
			t.Fatalf("%s as %s: status=%d err=%v body=%s", what, email, rec.Code, err, rec.Body.String())
		}
		return body
	}
	list := func(email string) map[string]interface{} {
		t.Helper()
		rec := httptest.NewRecorder()
		h.listOAuth2Clients(rec, as(email, http.MethodGet, "/api/v1/oauth2/clients", ""))
		var body struct {
			Clients []map[string]interface{} `json:"clients"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || len(body.Clients) != 1 {
			t.Fatalf("list as %s: status=%d err=%v body=%s", email, rec.Code, err, rec.Body.String())
		}
		return body.Clients[0]
	}
	get := func(email string) map[string]interface{} {
		t.Helper()
		rec := httptest.NewRecorder()
		h.getOAuth2Client(rec, as(email, http.MethodGet, "/api/v1/oauth2/clients/"+id, ""), id)
		return decode("get", email, rec)
	}
	update := func(email string) map[string]interface{} {
		t.Helper()
		rec := httptest.NewRecorder()
		h.updateOAuth2Client(rec, as(email, http.MethodPut, "/api/v1/oauth2/clients/"+id, `{"description":"d"}`), id)
		return decode("update", email, rec)
	}
	revoke := func(email string) map[string]interface{} {
		t.Helper()
		rec := httptest.NewRecorder()
		h.revokeOAuth2Client(rec, as(email, http.MethodPost, "/api/v1/oauth2/clients/"+id+"/revoke", ""), id)
		return decode("revoke", email, rec)
	}

	const other = "bob@example.com"
	for name, resp := range map[string]map[string]interface{}{
		"other admin list":   list(other),
		"other admin get":    get(other),
		"other admin update": update(other),
		"other admin revoke": revoke(other),
	} {
		if v, ok := resp["client_secret"]; ok {
			t.Errorf("%s: client_secret key present (%v), want it omitted", name, v)
		}
		if resp["id"] != id || resp["secret_prefix"] == "" {
			t.Errorf("%s: rest of the client JSON must stay, got %v", name, resp)
		}
	}

	creatorOtherCase := strings.ToUpper(testCallerEmail)
	for name, resp := range map[string]map[string]interface{}{
		"creator list":   list(creatorOtherCase),
		"creator get":    get(creatorOtherCase),
		"creator update": update(creatorOtherCase),
		"creator revoke": revoke(creatorOtherCase),
	} {
		if resp["client_secret"] != secret {
			t.Errorf("%s: client_secret = %v, want the raw secret", name, resp["client_secret"])
		}
	}
}
