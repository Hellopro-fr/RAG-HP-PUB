package repository

import (
	"reflect"
	"testing"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"mcp-gateway/internal/db"
)

func newServerGroupLevelTestDB(t *testing.T) *gorm.DB {
	t.Helper()
	gdb, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{})
	if err != nil {
		t.Fatalf("open sqlite: %v", err)
	}
	// Raw DDL, like the other repo tests: AutoMigrate's datetime(3) does not scan back in SQLite.
	const ddl = `
		CREATE TABLE server_group_levels (
			server_id TEXT NOT NULL, group_id TEXT NOT NULL,
			rank_no INTEGER NOT NULL, level TEXT NOT NULL,
			created_by TEXT NOT NULL DEFAULT '', created_at datetime,
			PRIMARY KEY (server_id, group_id)
		);
		CREATE TABLE mcp_servers (id TEXT PRIMARY KEY);
		INSERT INTO mcp_servers (id) VALUES ('s1'), ('s2');
	`
	if err := gdb.Exec(ddl).Error; err != nil {
		t.Fatalf("create tables: %v", err)
	}
	return gdb
}

func TestServerGroupLevelRepo(t *testing.T) {
	gdb := newServerGroupLevelTestDB(t)
	repo := NewServerGroupLevelRepo(gdb)

	replace := func(serverID string, rows ...db.ServerGroupLevel) {
		t.Helper()
		if err := repo.Replace(serverID, rows); err != nil {
			t.Fatalf("Replace(%s): %v", serverID, err)
		}
	}
	expect := func(serverID string, want ...string) {
		t.Helper()
		rows, err := repo.ListByServer(serverID)
		if err != nil {
			t.Fatalf("ListByServer(%s): %v", serverID, err)
		}
		var got []string
		for _, r := range rows {
			got = append(got, r.GroupID+"="+r.Level)
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("ListByServer(%s) = %v, want %v", serverID, got, want)
		}
	}

	expect("s1")

	// Ordered by rank, then by group id.
	replace("s1",
		db.ServerGroupLevel{GroupID: "g-user", Rank: 3, Level: db.AccessLevelSelf},
		db.ServerGroupLevel{GroupID: "g-dev", Rank: 3, Level: db.AccessLevelTeam},
		db.ServerGroupLevel{GroupID: "g-top", Rank: 1, Level: db.AccessLevelAll, CreatedBy: "adm@x.com"},
	)
	replace("s2", db.ServerGroupLevel{GroupID: "g-top", Rank: 1, Level: db.AccessLevelAll})
	expect("s1", "g-top=all", "g-dev=team", "g-user=self")
	rows, _ := repo.ListByServer("s1")
	if r := rows[0]; r.ServerID != "s1" || r.Rank != 1 || r.CreatedBy != "adm@x.com" || r.CreatedAt.IsZero() {
		t.Fatalf("stored row = %+v", r)
	}

	// The whole list is replaced, for this server only.
	replace("s1", db.ServerGroupLevel{GroupID: "g-dev", Rank: 1, Level: db.AccessLevelDeny})
	expect("s1", "g-dev=deny")
	expect("s2", "g-top=all")

	// A failed insert keeps the previous list.
	dup := db.ServerGroupLevel{GroupID: "g-top", Rank: 1, Level: db.AccessLevelAll}
	if err := repo.Replace("s1", []db.ServerGroupLevel{dup, dup}); err == nil {
		t.Fatal("Replace with a duplicate group: want an error")
	}
	expect("s1", "g-dev=deny")

	// Deleting a server deletes its rows, and no other.
	if err := NewServerRepo(gdb, nil).Delete("s1"); err != nil {
		t.Fatalf("delete server: %v", err)
	}
	expect("s1")
	expect("s2", "g-top=all")

	// An empty list removes the configuration.
	replace("s2")
	expect("s2")

	// A DB error must surface, never read as "nothing configured".
	sqlDB, _ := gdb.DB()
	_ = sqlDB.Close()
	if _, err := repo.ListByServer("s2"); err == nil {
		t.Fatal("ListByServer on a closed DB: want an error")
	}
}
