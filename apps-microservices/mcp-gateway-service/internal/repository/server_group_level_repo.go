package repository

import (
	"gorm.io/gorm"

	"mcp-gateway/internal/db"
)

// ServerGroupLevelRepo is the data layer for server_group_levels: the rank and
// access level of the account-service groups on a server.
type ServerGroupLevelRepo struct {
	db *gorm.DB
}

func NewServerGroupLevelRepo(d *gorm.DB) *ServerGroupLevelRepo {
	return &ServerGroupLevelRepo{db: d}
}

// ListByServer returns the rows of the server, highest rank (1) first.
func (r *ServerGroupLevelRepo) ListByServer(serverID string) ([]db.ServerGroupLevel, error) {
	var rows []db.ServerGroupLevel
	err := r.db.Where("server_id = ?", serverID).Order("rank_no, group_id").Find(&rows).Error
	return rows, err
}

// Replace stores rows as the whole list of the server; an empty list removes
// it. It sets ServerID on every row.
func (r *ServerGroupLevelRepo) Replace(serverID string, rows []db.ServerGroupLevel) error {
	for i := range rows {
		rows[i].ServerID = serverID
	}
	return r.db.Transaction(func(tx *gorm.DB) error {
		if err := tx.Where("server_id = ?", serverID).Delete(&db.ServerGroupLevel{}).Error; err != nil {
			return err
		}
		if len(rows) == 0 { // GORM refuses to create an empty slice
			return nil
		}
		return tx.Create(&rows).Error
	})
}
