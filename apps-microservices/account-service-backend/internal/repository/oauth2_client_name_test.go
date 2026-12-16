package repository

import (
	"strings"
	"testing"

	"gorm.io/driver/mysql"
	"gorm.io/gorm"
)

// captureSQL returns a repo that builds its queries without a database (DryRun),
// and the last SQL it built.
func captureSQL(t *testing.T) (*OAuth2ClientRepo, *string) {
	t.Helper()
	g, err := gorm.Open(mysql.New(mysql.Config{DSN: "u:p@tcp(127.0.0.1:1)/x", SkipInitializeWithVersion: true}),
		&gorm.Config{DryRun: true, DisableAutomaticPing: true})
	if err != nil {
		t.Fatal(err)
	}
	var sql string
	if err := g.Callback().Query().After("gorm:query").Register("test:sql", func(tx *gorm.DB) {
		sql = tx.Statement.SQL.String()
	}); err != nil {
		t.Fatal(err)
	}
	return NewOAuth2ClientRepo(g), &sql
}

// Other services read their sign-in settings by name at startup.
func TestOAuth2ClientGetByName_OldestFirst(t *testing.T) {
	repo, sql := captureSQL(t)
	if _, err := repo.GetByName("mcp-gateway"); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(*sql, "name = ? AND is_active = ?") || !strings.Contains(*sql, "ORDER BY created_at, id LIMIT") {
		t.Errorf("GetByName must return the oldest active client, SQL: %s", *sql)
	}
}

func TestOAuth2ClientNameExists_CountsInactive(t *testing.T) {
	repo, sql := captureSQL(t)
	if _, err := repo.NameExists("mcp-gateway"); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(*sql, "name = ?") || strings.Contains(*sql, "is_active") {
		t.Errorf("NameExists must also count inactive clients, SQL: %s", *sql)
	}
}
