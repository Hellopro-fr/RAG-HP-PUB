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

// TestTokenRawValueOwnerOnly: the decrypted scope-token value is returned only
// to the token's creator (case-insensitive email). Another admin sees the same
// token without the raw value, so a capped admin cannot copy a wider token.
func TestTokenRawValueOwnerOnly(t *testing.T) {
	h, _, gdb := newAccessLevelTestEnv(t)
	enc, err := crypto.NewEncryptor(strings.Repeat("ab", 32))
	if err != nil {
		t.Fatalf("encryptor: %v", err)
	}
	h.SetTokenRepo(repository.NewTokenRepo(gdb, enc), nil)

	as := func(email, method, target, body string) *http.Request {
		r := httptest.NewRequest(method, target, strings.NewReader(body))
		return r.WithContext(ctxWith(auth.RoleAdmin, email))
	}

	// Create response is unchanged: the creator gets the raw value.
	rec := httptest.NewRecorder()
	h.createToken(rec, as(testCallerEmail, http.MethodPost, "/api/v1/tokens",
		`{"name":"t","server_ids":["srv-other"],"mcp_command":"npx"}`))
	if rec.Code != http.StatusCreated {
		t.Fatalf("create status = %d body = %s", rec.Code, rec.Body.String())
	}
	var created CreateTokenResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &created); err != nil || created.Token == "" {
		t.Fatalf("create response must carry the raw token, err=%v body=%s", err, rec.Body.String())
	}
	raw, id := created.Token, created.ID

	list := func(email string) map[string]interface{} {
		t.Helper()
		rec := httptest.NewRecorder()
		h.listTokens(rec, as(email, http.MethodGet, "/api/v1/tokens", ""))
		var body struct {
			Tokens []map[string]interface{} `json:"tokens"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || len(body.Tokens) != 1 {
			t.Fatalf("list as %s: status=%d err=%v body=%s", email, rec.Code, err, rec.Body.String())
		}
		return body.Tokens[0]
	}
	get := func(email string) map[string]interface{} {
		t.Helper()
		rec := httptest.NewRecorder()
		h.getToken(rec, as(email, http.MethodGet, "/api/v1/tokens/"+id, ""), id)
		var body map[string]interface{}
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || rec.Code != http.StatusOK {
			t.Fatalf("get as %s: status=%d err=%v body=%s", email, rec.Code, err, rec.Body.String())
		}
		return body
	}

	creatorOtherCase := strings.ToUpper(testCallerEmail)
	for name, resp := range map[string]map[string]interface{}{
		"creator list": list(creatorOtherCase),
		"creator get":  get(creatorOtherCase),
	} {
		if resp["token"] != raw {
			t.Errorf("%s: token = %v, want the raw value", name, resp["token"])
		}
	}
	for name, resp := range map[string]map[string]interface{}{
		"other admin list": list("bob@example.com"),
		"other admin get":  get("bob@example.com"),
	} {
		if v, ok := resp["token"]; ok {
			t.Errorf("%s: token key present (%v), want it omitted", name, v)
		}
		if resp["id"] != id || resp["token_prefix"] == "" {
			t.Errorf("%s: rest of the token JSON must stay, got %v", name, resp)
		}
	}
}
