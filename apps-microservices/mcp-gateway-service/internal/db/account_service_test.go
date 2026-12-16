package db

import (
	"bytes"
	"log"
	"net"
	"os"
	"reflect"
	"regexp"
	"strings"
	"sync"
	"testing"

	"gorm.io/driver/mysql"
	"gorm.io/gorm"
	"gorm.io/gorm/schema"
)

// accountServiceTables are the group and audit tables of account-service-backend,
// which shares the gateway's MySQL database.
var accountServiceTables = []string{"user_groups", "user_group_members", "account_audit_logs"}

// accountServiceDDL is the SHOW CREATE TABLE output of account-service's own
// AutoMigrate on MySQL 8.0.45 (2026-12-15), and 8.4.13 for account_audit_logs
// (2026-12-16).
var accountServiceDDL = []string{
	"CREATE TABLE `user_groups` (" +
		"`id` char(36) NOT NULL," +
		"`name` varchar(120) NOT NULL," +
		"`description` varchar(500) DEFAULT NULL," +
		"`created_by` varchar(255) DEFAULT NULL," +
		"`created_at` datetime(3) DEFAULT NULL," +
		"`updated_at` datetime(3) DEFAULT NULL," +
		"PRIMARY KEY (`id`)," +
		"UNIQUE KEY `idx_user_groups_name` (`name`)" +
		") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci",
	"CREATE TABLE `user_group_members` (" +
		"`group_id` char(36) NOT NULL," +
		"`user_email` varchar(255) NOT NULL," +
		"`added_by` varchar(255) DEFAULT NULL," +
		"`created_at` datetime(3) DEFAULT NULL," +
		"PRIMARY KEY (`group_id`,`user_email`)," +
		"KEY `idx_user_group_members_user_email` (`user_email`)" +
		") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci",
	"CREATE TABLE `account_audit_logs` (" +
		"`id` bigint NOT NULL AUTO_INCREMENT," +
		"`event` varchar(32) NOT NULL," +
		"`actor_email` varchar(255) DEFAULT NULL," +
		"`target_email` varchar(255) DEFAULT NULL," +
		"`client_id` varchar(64) DEFAULT NULL," +
		"`ip_addr` varchar(64) DEFAULT NULL," +
		"`user_agent` varchar(512) DEFAULT NULL," +
		"`metadata` json DEFAULT NULL," +
		"`created_at` datetime(3) DEFAULT NULL," +
		"PRIMARY KEY (`id`)," +
		"KEY `idx_audit_event` (`event`,`created_at`)," +
		"KEY `idx_audit_actor` (`actor_email`,`created_at`)" +
		") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci",
}

// sharedAuditDDL is the SHOW CREATE TABLE output of audit_logs after both
// services migrated it, as in production since 2026-05-04 (MySQL 8.4.13).
const sharedAuditDDL = "CREATE TABLE `audit_logs` (" +
	"`id` bigint unsigned NOT NULL AUTO_INCREMENT," +
	"`user_email` varchar(255) NOT NULL," +
	"`action` varchar(50) NOT NULL," +
	"`resource_type` varchar(50) DEFAULT NULL," +
	"`resource_id` varchar(255) DEFAULT NULL," +
	"`request_method` varchar(10) DEFAULT NULL," +
	"`request_path` varchar(500) DEFAULT NULL," +
	"`request_body` text," +
	"`response_status` bigint NOT NULL," +
	"`response_body` text," +
	"`ip_address` varchar(45) DEFAULT NULL," +
	"`created_at` datetime(3) DEFAULT NULL," +
	"`event` varchar(32) NOT NULL," +
	"`actor_email` varchar(255) DEFAULT NULL," +
	"`target_email` varchar(255) DEFAULT NULL," +
	"`client_id` varchar(64) DEFAULT NULL," +
	"`ip_addr` varchar(64) DEFAULT NULL," +
	"`user_agent` varchar(512) DEFAULT NULL," +
	"`metadata` json DEFAULT NULL," +
	"PRIMARY KEY (`id`)," +
	"KEY `idx_audit_user_date` (`user_email`,`created_at`)," +
	"KEY `idx_audit_action` (`action`)," +
	"KEY `idx_audit_event` (`event`,`created_at`)," +
	"KEY `idx_audit_actor` (`actor_email`,`created_at`)" +
	") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci"

func TestNoAccountServiceTables(t *testing.T) {
	for _, model := range migratedModels {
		s, err := schema.Parse(model, &sync.Map{}, schema.NamingStrategy{})
		if err != nil {
			t.Fatalf("parse %T: %v", model, err)
		}
		for _, table := range accountServiceTables {
			if s.Table == table {
				t.Errorf("%T migrates %s, which account-service owns", model, table)
			}
		}
	}
}

// TestConnectBesideAccountService replays the failed boot of 2026-12-15
// (Error 1068) on a real MySQL. It works in its own database, which it drops
// and recreates, so it never touches the tables of the DSN's database.
func TestConnectBesideAccountService(t *testing.T) {
	dsn := newTestDB(t, "mcp_gateway_account_service_test")
	account := openMySQL(t, dsn)
	for _, ddl := range accountServiceDDL {
		mustExec(t, account, ddl)
	}
	mustExec(t, account, "INSERT INTO user_groups VALUES ('g-1', 'CEO', 'Direction', 'admin@example.com', NOW(3), NOW(3))")
	mustExec(t, account, "INSERT INTO user_group_members VALUES ('g-1', 'ceo@example.com', 'admin@example.com', NOW(3))")
	mustExec(t, account, "INSERT INTO account_audit_logs (event, actor_email, created_at) VALUES ('login', 'admin@example.com', NOW(3))")
	before := snapshotAccountTables(t, account)

	for boot := 1; boot <= 2; boot++ {
		gdb, err := Connect(dsn)
		if err != nil {
			t.Fatalf("boot %d: Connect: %v", boot, err)
		}
		closeOnCleanup(t, gdb)
		if !gdb.Migrator().HasTable("server_group_levels") {
			t.Fatalf("boot %d: server_group_levels was not created", boot)
		}
		if after := snapshotAccountTables(t, account); !reflect.DeepEqual(before, after) {
			t.Fatalf("boot %d changed the account-service tables:\nbefore: %v\nafter:  %v", boot, before, after)
		}
	}
}

// TestConnectRepairsSharedAuditTable replays Error 1364 of 2026-05-04: the
// NOT NULL `event` column of account-service refuses every gateway entry.
func TestConnectRepairsSharedAuditTable(t *testing.T) {
	dsn := newTestDB(t, "mcp_gateway_shared_audit_test")
	shared := openMySQL(t, dsn)
	mustExec(t, shared, sharedAuditDDL)
	mustExec(t, shared, "INSERT INTO audit_logs (user_email, action, request_body, response_status, created_at, event)"+
		" VALUES ('old@example.com', 'create', '{}', 201, '2026-05-04 14:01:48.617', '')")
	newEntry := func() *AuditLog {
		return &AuditLog{UserEmail: "new@example.com", Action: "update", ResponseStatus: 200}
	}

	err := shared.Create(newEntry()).Error
	if err == nil || !strings.Contains(err.Error(), "Error 1364") || !strings.Contains(err.Error(), "'event'") {
		t.Fatalf("insert before Connect: got %v, want Error 1364 on 'event'", err)
	}
	ddl, oldRow := snapshotAudit(t, shared)
	wantDDL := strings.Replace(ddl, "`event` varchar(32) NOT NULL", "`event` varchar(32) DEFAULT NULL", 1)

	for boot := 1; boot <= 2; boot++ {
		gdb, err := Connect(dsn)
		if err != nil {
			t.Fatalf("boot %d: Connect: %v", boot, err)
		}
		closeOnCleanup(t, gdb)
		if err := gdb.Create(newEntry()).Error; err != nil {
			t.Fatalf("boot %d: insert after Connect: %v", boot, err)
		}
		gotDDL, gotRow := snapshotAudit(t, shared)
		if gotDDL != wantDDL {
			t.Errorf("boot %d: audit_logs is\n%s\nwant\n%s", boot, gotDDL, wantDDL)
		}
		if !reflect.DeepEqual(gotRow, oldRow) {
			t.Errorf("boot %d changed the old row:\nbefore: %v\nafter:  %v", boot, oldRow, gotRow)
		}
	}

	// A repaired table needs no ALTER: it would wait for every open transaction
	// that read audit_logs, for up to lock_wait_timeout (one year by default).
	reader := shared.Begin()
	defer reader.Rollback()
	mustExec(t, reader, "SELECT id FROM audit_logs LIMIT 1")
	var logs bytes.Buffer
	stderr := log.Writer()
	log.SetOutput(&logs)
	defer log.SetOutput(stderr)
	gdb, err := Connect(dsn + "&lock_wait_timeout=1")
	if err != nil {
		t.Fatalf("Connect during a transaction: %v", err)
	}
	closeOnCleanup(t, gdb)
	if strings.Contains(logs.String(), "audit_logs.event migration failed") {
		t.Errorf("Connect ran the ALTER on a repaired table:\n%s", logs.String())
	}
}

var autoIncrement = regexp.MustCompile(` AUTO_INCREMENT=\d+`)

// snapshotAudit returns SHOW CREATE TABLE of audit_logs, without the
// AUTO_INCREMENT counter, and its first row.
func snapshotAudit(t *testing.T, gdb *gorm.DB) (string, map[string]any) {
	t.Helper()
	var name, ddl string
	if err := gdb.Raw("SHOW CREATE TABLE audit_logs").Row().Scan(&name, &ddl); err != nil {
		t.Fatalf("show create audit_logs: %v", err)
	}
	row := map[string]any{}
	if err := gdb.Table("audit_logs").Where("id = 1").Take(&row).Error; err != nil {
		t.Fatalf("old row of audit_logs: %v", err)
	}
	return autoIncrement.ReplaceAllString(ddl, ""), row
}

// newTestDB creates an empty database on the MySQL of MCP_TEST_MYSQL_DSN, drops
// it at the end, and returns its DSN. It skips the test without that variable.
func newTestDB(t *testing.T, name string) string {
	t.Helper()
	dsn := os.Getenv("MCP_TEST_MYSQL_DSN")
	if dsn == "" {
		t.Skip("MCP_TEST_MYSQL_DSN is not set")
	}
	cfg := mysql.Open(dsn).(*mysql.Dialector).DSNConfig
	if cfg == nil {
		t.Fatal("MCP_TEST_MYSQL_DSN is not a valid DSN")
	}
	host, _, err := net.SplitHostPort(cfg.Addr)
	if err != nil || (host != "127.0.0.1" && host != "localhost") {
		t.Fatalf("refusing to drop a database on %q: only 127.0.0.1 or localhost", cfg.Addr)
	}

	admin := openMySQL(t, dsn)
	mustExec(t, admin, "DROP DATABASE IF EXISTS "+name)
	mustExec(t, admin, "CREATE DATABASE "+name)
	t.Cleanup(func() { mustExec(t, admin, "DROP DATABASE "+name) })
	cfg.DBName = name
	return cfg.FormatDSN()
}

// snapshotAccountTables returns SHOW CREATE TABLE and the rows of each table.
func snapshotAccountTables(t *testing.T, gdb *gorm.DB) map[string][]any {
	t.Helper()
	out := map[string][]any{}
	for _, table := range accountServiceTables {
		var name, ddl string
		if err := gdb.Raw("SHOW CREATE TABLE "+table).Row().Scan(&name, &ddl); err != nil {
			t.Fatalf("show create %s: %v", table, err)
		}
		var rows []map[string]any
		if err := gdb.Table(table).Find(&rows).Error; err != nil || len(rows) != 1 {
			t.Fatalf("rows of %s: got %d, err %v, want 1", table, len(rows), err)
		}
		out[table] = []any{ddl, rows}
	}
	return out
}

func openMySQL(t *testing.T, dsn string) *gorm.DB {
	t.Helper()
	gdb, err := gorm.Open(mysql.Open(dsn), &gorm.Config{})
	if err != nil {
		t.Fatalf("open mysql: %v", err)
	}
	closeOnCleanup(t, gdb)
	return gdb
}

func closeOnCleanup(t *testing.T, gdb *gorm.DB) {
	t.Helper()
	t.Cleanup(func() {
		if sqlDB, err := gdb.DB(); err == nil {
			sqlDB.Close()
		}
	})
}

func mustExec(t *testing.T, gdb *gorm.DB, sql string) {
	t.Helper()
	if err := gdb.Exec(sql).Error; err != nil {
		t.Fatalf("%s: %v", sql, err)
	}
}
