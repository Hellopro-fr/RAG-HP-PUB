package repository

import (
	"errors"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"mcp-gateway/internal/db"
)

// ServerAccessLevelRepo is the CRUD layer for the server_access_levels table
// (per-user access level on a server). It sits beside ServerAuthorizationRepo
// and never touches it.
type ServerAccessLevelRepo struct {
	db *gorm.DB
}

func NewServerAccessLevelRepo(d *gorm.DB) *ServerAccessLevelRepo {
	return &ServerAccessLevelRepo{db: d}
}

// Level returns (level, true, nil) for a row, ("", false, nil) for no row and
// ("", false, err) on a DB error. Unlike IsAuthorized it surfaces the error so
// callers can fail closed on it.
func (r *ServerAccessLevelRepo) Level(serverID, email string) (string, bool, error) {
	var row db.ServerAccessLevel
	err := r.db.Where("server_id = ? AND email = ?", serverID, email).First(&row).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return "", false, nil
	}
	if err != nil {
		return "", false, err
	}
	return row.Level, true, nil
}

// Upsert inserts the row or, on (server_id, email) conflict, overwrites
// level and created_by.
func (r *ServerAccessLevelRepo) Upsert(row *db.ServerAccessLevel) error {
	return r.db.Clauses(clause.OnConflict{
		Columns:   []clause.Column{{Name: "server_id"}, {Name: "email"}},
		DoUpdates: clause.AssignmentColumns([]string{"level", "created_by", "updated_at"}),
	}).Create(row).Error
}

// Delete removes a row. Missing rows are not an error.
func (r *ServerAccessLevelRepo) Delete(serverID, email string) error {
	return r.db.Where("server_id = ? AND email = ?", serverID, email).
		Delete(&db.ServerAccessLevel{}).Error
}

// ListByServer returns every row for the server, newest first.
func (r *ServerAccessLevelRepo) ListByServer(serverID string) ([]db.ServerAccessLevel, error) {
	var rows []db.ServerAccessLevel
	err := r.db.Where("server_id = ?", serverID).Order("created_at DESC").Find(&rows).Error
	return rows, err
}
