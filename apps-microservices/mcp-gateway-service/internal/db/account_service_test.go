package db

import (
	"net"
	"os"
	"reflect"
	"sync"
	"testing"

	"gorm.io/driver/mysql"
	"gorm.io/gorm"
	"gorm.io/gorm/schema"
)

// accountServiceTables are the group tables of account-service-backend, which
// shares the gateway's MySQL database.
var accountServiceTables = []string{"user_groups", "user_group_members"}

// accountServiceDDL is the SHOW CREATE TABLE output of account-service's own
// AutoMigrate on MySQL 8.0.45 (2026-12-15).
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
}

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

	const testDB = "mcp_gateway_account_service_test"
	admin := openMySQL(t, dsn)
	mustExec(t, admin, "DROP DATABASE IF EXISTS "+testDB)
	mustExec(t, admin, "CREATE DATABASE "+testDB)
	t.Cleanup(func() { mustExec(t, admin, "DROP DATABASE "+testDB) })
	cfg.DBName = testDB
	dsn = cfg.FormatDSN()

	account := openMySQL(t, dsn)
	for _, ddl := range accountServiceDDL {
		mustExec(t, account, ddl)
	}
	mustExec(t, account, "INSERT INTO user_groups VALUES ('g-1', 'CEO', 'Direction', 'admin@example.com', NOW(3), NOW(3))")
	mustExec(t, account, "INSERT INTO user_group_members VALUES ('g-1', 'ceo@example.com', 'admin@example.com', NOW(3))")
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
