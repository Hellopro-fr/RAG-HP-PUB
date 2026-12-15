package repository

import (
	"errors"
	"reflect"
	"testing"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"mcp-gateway/internal/db"
)

func newUserGroupTestDB(t *testing.T) *gorm.DB {
	t.Helper()
	gdb, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{})
	if err != nil {
		t.Fatalf("open sqlite: %v", err)
	}
	// Raw DDL, like the F2 repo tests: AutoMigrate's datetime(3) does not scan back in SQLite.
	const ddl = `
		CREATE TABLE user_groups (
			id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
			created_by TEXT NOT NULL DEFAULT '', created_at datetime, updated_at datetime
		);
		CREATE TABLE user_group_members (
			group_id TEXT NOT NULL, email TEXT NOT NULL,
			created_by TEXT NOT NULL DEFAULT '', created_at datetime,
			PRIMARY KEY (group_id, email)
		);
		CREATE TABLE server_protected_groups (
			server_id TEXT PRIMARY KEY, group_id TEXT NOT NULL,
			created_by TEXT NOT NULL DEFAULT '', created_at datetime, updated_at datetime
		);
	`
	if err := gdb.Exec(ddl).Error; err != nil {
		t.Fatalf("create tables: %v", err)
	}
	return gdb
}

func TestUserGroupRepo(t *testing.T) {
	gdb := newUserGroupTestDB(t)
	repo := NewUserGroupRepo(gdb)

	// create + duplicate name
	g, err := repo.Create("Bosses", "adm")
	if err != nil || g.ID == "" || g.Name != "Bosses" {
		t.Fatalf("Create: %+v %v", g, err)
	}
	if _, err := repo.Create("Bosses", "adm"); !errors.Is(err, ErrGroupNameTaken) {
		t.Fatalf("duplicate Create: want ErrGroupNameTaken, got %v", err)
	}
	other, _ := repo.Create("Other", "adm")

	// rename
	r, err := repo.Rename(g.ID, "Chiefs")
	if err != nil || r.Name != "Chiefs" {
		t.Fatalf("Rename: %+v %v", r, err)
	}
	if _, err := repo.Rename(g.ID, "Other"); !errors.Is(err, ErrGroupNameTaken) {
		t.Fatalf("Rename to taken: got %v", err)
	}
	if _, err := repo.Rename("nope", "X"); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("Rename unknown: got %v", err)
	}

	// add member: lower-cased, idempotent, sorted, unknown group
	for _, e := range []string{"B@x.com", "a@x.com", "A@X.com"} {
		if err := repo.AddMember(g.ID, e, "adm"); err != nil {
			t.Fatalf("AddMember %s: %v", e, err)
		}
	}
	if err := repo.AddMember("nope", "a@x.com", "adm"); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("AddMember unknown group: got %v", err)
	}
	mem, err := repo.Members(g.ID)
	if err != nil || !reflect.DeepEqual(mem, []string{"a@x.com", "b@x.com"}) {
		t.Fatalf("Members: %v %v", mem, err)
	}

	if mem, err := repo.Members(other.ID); err != nil || len(mem) != 0 {
		t.Fatalf("membership leaked across groups: %v %v", mem, err)
	}

	// List
	list, err := repo.List()
	if err != nil || len(list) != 2 {
		t.Fatalf("List: %+v %v", list, err)
	}
	for _, l := range list {
		if l.ID == g.ID && !reflect.DeepEqual(l.Members, []string{"a@x.com", "b@x.com"}) {
			t.Fatalf("List members: %v", l.Members)
		}
	}

	// remove member
	if err := repo.RemoveMember(g.ID, "A@x.com"); err != nil {
		t.Fatalf("RemoveMember: %v", err)
	}
	if err := repo.RemoveMember(g.ID, "a@x.com"); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("RemoveMember missing: got %v", err)
	}

	// protected group set / get / clear
	if _, found, err := repo.ProtectedGroup("s1"); err != nil || found {
		t.Fatalf("ProtectedGroup empty: %v %v", found, err)
	}
	if err := repo.SetProtectedGroup("s1", "nope", "adm"); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("Set unknown group: got %v", err)
	}
	if err := repo.SetProtectedGroup("s1", g.ID, "adm"); err != nil {
		t.Fatalf("Set: %v", err)
	}
	if err := repo.SetProtectedGroup("s1", other.ID, "adm"); err != nil { // upsert
		t.Fatalf("Set upsert: %v", err)
	}
	if id, found, err := repo.ProtectedGroup("s1"); err != nil || !found || id != other.ID {
		t.Fatalf("ProtectedGroup: %q %v %v", id, found, err)
	}

	// delete in use / unknown / ok
	if err := repo.Delete(other.ID); !errors.Is(err, ErrGroupInUse) {
		t.Fatalf("Delete in use: got %v", err)
	}
	if err := repo.Delete("nope"); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("Delete unknown: got %v", err)
	}
	if err := repo.ClearProtectedGroup("s1"); err != nil {
		t.Fatalf("Clear: %v", err)
	}
	if err := repo.ClearProtectedGroup("s1"); err != nil {
		t.Fatalf("Clear twice: %v", err)
	}
	if err := repo.Delete(g.ID); err != nil {
		t.Fatalf("Delete: %v", err)
	}
	var n int64
	gdb.Model(&db.UserGroupMember{}).Where("group_id = ?", g.ID).Count(&n)
	if n != 0 {
		t.Fatalf("members left after Delete: %d", n)
	}
}

// Lookup errors must surface, never read as "not a member" / "no group".
func TestUserGroupRepo_LookupErrorsSurface(t *testing.T) {
	gdb := newUserGroupTestDB(t)
	repo := NewUserGroupRepo(gdb)
	sqlDB, _ := gdb.DB()
	_ = sqlDB.Close()
	if _, err := repo.Members("g"); err == nil {
		t.Fatal("Members: want error")
	}
	if _, found, err := repo.ProtectedGroup("s"); err == nil || found {
		t.Fatalf("ProtectedGroup: want error, got %v %v", found, err)
	}
}

// A protected-group row can point to a deleted group (no FK). Members must
// then fail, so the Leexi rule refuses instead of protecting nobody.
func TestUserGroupRepo_MembersOfMissingGroup(t *testing.T) {
	repo := NewUserGroupRepo(newUserGroupTestDB(t))
	if _, err := repo.Members("missing"); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatalf("want ErrRecordNotFound, got %v", err)
	}
	g, err := repo.Create("Empty", "admin@x.com")
	if err != nil {
		t.Fatal(err)
	}
	if mem, err := repo.Members(g.ID); err != nil || len(mem) != 0 {
		t.Fatalf("existing empty group: got %v %v", mem, err)
	}
}

// Deleting a server drops its protected-group row: the row would otherwise block
// the group's own delete for ever.
func TestServerRepo_DeleteDropsProtectedGroup(t *testing.T) {
	gdb := newUserGroupTestDB(t)
	if err := gdb.Exec("CREATE TABLE mcp_servers (id TEXT PRIMARY KEY); INSERT INTO mcp_servers (id) VALUES ('srv-1'), ('srv-2')").Error; err != nil {
		t.Fatalf("seed servers: %v", err)
	}
	groups := NewUserGroupRepo(gdb)
	g, err := groups.Create("Bosses", "adm")
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	for _, id := range []string{"srv-1", "srv-2"} {
		if err := groups.SetProtectedGroup(id, g.ID, "adm"); err != nil {
			t.Fatalf("SetProtectedGroup(%s): %v", id, err)
		}
	}

	servers := NewServerRepo(gdb, nil)
	if err := servers.Delete("srv-1"); err != nil {
		t.Fatalf("Delete srv-1: %v", err)
	}
	if _, found, err := groups.ProtectedGroup("srv-1"); err != nil || found {
		t.Errorf("srv-1 row after delete: found=%t err=%v, want none", found, err)
	}
	if _, found, err := groups.ProtectedGroup("srv-2"); err != nil || !found {
		t.Errorf("srv-2 row after deleting srv-1: found=%t err=%v, want kept", found, err)
	}
	if err := servers.Delete("srv-2"); err != nil {
		t.Fatalf("Delete srv-2: %v", err)
	}
	if err := groups.Delete(g.ID); err != nil {
		t.Errorf("Delete group after its servers are gone: %v", err)
	}
}
