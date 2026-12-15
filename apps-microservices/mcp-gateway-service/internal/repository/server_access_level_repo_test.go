package repository

import (
	"testing"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"mcp-gateway/internal/db"
)

func newAccessLevelTestDB(t *testing.T) *gorm.DB {
	t.Helper()
	gdb, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{})
	if err != nil {
		t.Fatalf("open sqlite: %v", err)
	}
	const ddl = `
		CREATE TABLE server_access_levels (
			server_id  TEXT NOT NULL,
			email      TEXT NOT NULL,
			level      TEXT NOT NULL,
			created_by TEXT NOT NULL DEFAULT '',
			created_at datetime,
			updated_at datetime,
			PRIMARY KEY (server_id, email)
		);
	`
	if err := gdb.Exec(ddl).Error; err != nil {
		t.Fatalf("create table: %v", err)
	}
	return gdb
}

func TestServerAccessLevelRepo_Level(t *testing.T) {
	repo := NewServerAccessLevelRepo(newAccessLevelTestDB(t))
	if err := repo.Upsert(&db.ServerAccessLevel{ServerID: "s1", Email: "a@x.com", Level: db.AccessLevelTeam}); err != nil {
		t.Fatalf("Upsert: %v", err)
	}

	lvl, ok, err := repo.Level("s1", "a@x.com")
	if err != nil || !ok || lvl != db.AccessLevelTeam {
		t.Fatalf("row: got (%q,%v,%v)", lvl, ok, err)
	}
	for _, c := range [][2]string{{"s1", "b@x.com"}, {"s2", "a@x.com"}} {
		lvl, ok, err = repo.Level(c[0], c[1])
		if err != nil || ok || lvl != "" {
			t.Fatalf("no row %v: got (%q,%v,%v)", c, lvl, ok, err)
		}
	}
}

func TestServerAccessLevelRepo_UpsertOverwrites(t *testing.T) {
	repo := NewServerAccessLevelRepo(newAccessLevelTestDB(t))
	_ = repo.Upsert(&db.ServerAccessLevel{ServerID: "s1", Email: "a@x.com", Level: db.AccessLevelSelf, CreatedBy: "adm1"})
	if err := repo.Upsert(&db.ServerAccessLevel{ServerID: "s1", Email: "a@x.com", Level: db.AccessLevelAll, CreatedBy: "adm2"}); err != nil {
		t.Fatalf("second Upsert: %v", err)
	}
	rows, _ := repo.ListByServer("s1")
	if len(rows) != 1 || rows[0].Level != db.AccessLevelAll || rows[0].CreatedBy != "adm2" {
		t.Fatalf("expected 1 overwritten row, got %+v", rows)
	}
}

func TestServerAccessLevelRepo_Delete(t *testing.T) {
	repo := NewServerAccessLevelRepo(newAccessLevelTestDB(t))
	_ = repo.Upsert(&db.ServerAccessLevel{ServerID: "s1", Email: "a@x.com", Level: db.AccessLevelDeny})
	if err := repo.Delete("s1", "a@x.com"); err != nil {
		t.Fatalf("Delete: %v", err)
	}
	if _, ok, _ := repo.Level("s1", "a@x.com"); ok {
		t.Fatal("row still present after Delete")
	}
	if err := repo.Delete("s1", "a@x.com"); err != nil {
		t.Fatalf("Delete of missing row must not error: %v", err)
	}
}

func TestServerAccessLevelRepo_ListByServer(t *testing.T) {
	repo := NewServerAccessLevelRepo(newAccessLevelTestDB(t))
	_ = repo.Upsert(&db.ServerAccessLevel{ServerID: "s1", Email: "a@x.com", Level: db.AccessLevelSelf})
	_ = repo.Upsert(&db.ServerAccessLevel{ServerID: "s1", Email: "b@x.com", Level: db.AccessLevelTeam})
	_ = repo.Upsert(&db.ServerAccessLevel{ServerID: "s2", Email: "a@x.com", Level: db.AccessLevelAll})
	rows, err := repo.ListByServer("s1")
	if err != nil || len(rows) != 2 {
		t.Fatalf("expected 2 rows for s1, got %d, err %v", len(rows), err)
	}
}

func TestServerAccessLevelRepo_ClosedDBReturnsError(t *testing.T) {
	gdb := newAccessLevelTestDB(t)
	repo := NewServerAccessLevelRepo(gdb)
	sqlDB, _ := gdb.DB()
	_ = sqlDB.Close()
	if _, ok, err := repo.Level("s1", "a@x.com"); err == nil || ok {
		t.Fatalf("expected DB error, got ok=%v err=%v", ok, err)
	}
}

func TestValidAccessLevel(t *testing.T) {
	for _, l := range []string{"deny", "self", "team", "all"} {
		if !db.ValidAccessLevel(l) {
			t.Errorf("%q should be valid", l)
		}
	}
	for _, l := range []string{"", "ALL", "admin"} {
		if db.ValidAccessLevel(l) {
			t.Errorf("%q should be invalid", l)
		}
	}
}
