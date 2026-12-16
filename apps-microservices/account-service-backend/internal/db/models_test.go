package db

import (
	"sync"
	"testing"

	"gorm.io/gorm/schema"
)

// account-service shares its MySQL database with mcp-gateway-service, which owns
// `audit_logs` with other columns. Two services, one table name, made every
// insert fail (Error 1364).
func TestAuditTableName(t *testing.T) {
	s, err := schema.Parse(&AuditLog{}, &sync.Map{}, schema.NamingStrategy{})
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if s.Table == "audit_logs" {
		t.Fatalf("AuditLog migrates audit_logs, which mcp-gateway-service owns")
	}
	if s.Table != "account_audit_logs" {
		t.Errorf("table = %q, want account_audit_logs", s.Table)
	}
}
