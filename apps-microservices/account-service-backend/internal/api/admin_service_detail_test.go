package api

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"account-service/internal/db"
)

func TestAdminServices_RotateSecret(t *testing.T) {
	repo := &fakeServiceRepo{
		clients: []db.OAuth2Client{{ID: "id-1", ClientID: "cli-1", Name: "Example", ClientSecretEnc: []byte("ENC:old")}},
	}
	h := NewAdminServiceDetailHandler(AdminServiceDetailDeps{
		Repo:    repo,
		Encrypt: func(p []byte) ([]byte, error) { return append([]byte("ENC:"), p...), nil },
	})

	r := httptest.NewRequest(http.MethodPost, "/api/v1/admin/services/id-1/rotate-secret", nil)
	r.SetPathValue("id", "id-1")
	r.SetPathValue("op", "rotate-secret")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("Code=%d", w.Code)
	}
	var body map[string]interface{}
	_ = json.Unmarshal(w.Body.Bytes(), &body)
	if body["client_secret"] == "" {
		t.Fatal("missing client_secret in response")
	}
}

func TestAdminServices_Update(t *testing.T) {
	repo := &fakeServiceRepo{
		clients: []db.OAuth2Client{{ID: "id-1", Name: "Old"}},
	}
	h := NewAdminServiceDetailHandler(AdminServiceDetailDeps{Repo: repo})
	body, _ := json.Marshal(map[string]interface{}{"name": "New"})
	r := httptest.NewRequest(http.MethodPut, "/api/v1/admin/services/id-1", bytes.NewReader(body))
	r.SetPathValue("id", "id-1")
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("Code=%d body=%s", w.Code, w.Body.String())
	}
	if repo.clients[0].Name != "New" {
		t.Fatalf("name=%q", repo.clients[0].Name)
	}
}

type updateRecorder struct {
	ServiceRepo
	fields map[string]interface{}
}

func (u *updateRecorder) Update(_ string, fields map[string]interface{}) error {
	u.fields = fields
	return nil
}

func (u *updateRecorder) GetByID(string) (*db.OAuth2Client, error) { return &db.OAuth2Client{}, nil }

func TestAdminServiceUpdate_OnlyEditableFields(t *testing.T) {
	body := `{
		"name": "n", "description": "d", "logo_url": "l", "brand_color": "b",
		"redirect_uris": ["https://app.example.com/cb"], "allowed_roles": ["r"],
		"logout_webhook_url": "w", "token_ttl_s": 90, "refresh_ttl_s": 900,
		"claim_mappings": {"a": "email"}, "scope": "s", "is_active": false,
		"id": "x", "ID": "x", "client_id": "x", "ClientID": "x", "CLIENT_ID": "x",
		"client_secret_enc": "x", "ClientSecretEnc": "x", "created_by": "x", "CreatedBy": "x"
	}`
	want := map[string]interface{}{
		"name": "n", "description": "d", "logo_url": "l", "brand_color": "b",
		"redirect_uris": `["https://app.example.com/cb"]`, "allowed_roles": `["r"]`,
		"logout_webhook_url": "w", "token_ttl_seconds": 90.0, "refresh_ttl_seconds": 900.0,
		"claim_mappings": `{"a":"email"}`, "scope": "s", "is_active": false,
	}

	repo := &updateRecorder{}
	r := httptest.NewRequest(http.MethodPut, "/api/v1/admin/services/id-1", strings.NewReader(body))
	r.SetPathValue("id", "id-1")
	w := httptest.NewRecorder()
	NewAdminServiceDetailHandler(AdminServiceDetailDeps{Repo: repo}).ServeHTTP(w, r)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d: %s", w.Code, w.Body.String())
	}
	if !reflect.DeepEqual(repo.fields, want) {
		t.Errorf("updated fields:\n got %v\nwant %v", repo.fields, want)
	}
}
