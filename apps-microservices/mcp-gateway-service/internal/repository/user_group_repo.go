package repository

import (
	"errors"
	"strings"

	"github.com/google/uuid"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"mcp-gateway/internal/db"
)

var (
	ErrGroupNameTaken = errors.New("user group: name already taken")
	ErrGroupInUse     = errors.New("user group: used as protected group")
)

// UserGroupRepo is the data layer for user_groups, user_group_members and
// server_protected_groups (F3). Emails are lower-cased here. Lookup methods
// return DB errors as-is so callers can fail closed.
type UserGroupRepo struct {
	db *gorm.DB
}

func NewUserGroupRepo(d *gorm.DB) *UserGroupRepo { return &UserGroupRepo{db: d} }

// group loads a group by id (gorm.ErrRecordNotFound when missing).
func (r *UserGroupRepo) group(tx *gorm.DB, id string) (*db.UserGroup, error) {
	var g db.UserGroup
	if err := tx.Where("id = ?", id).First(&g).Error; err != nil {
		return nil, err
	}
	return &g, nil
}

func (r *UserGroupRepo) fillMembers(g *db.UserGroup) error {
	m, err := r.Members(g.ID)
	g.Members = m
	return err
}

// List returns every group with its sorted members.
func (r *UserGroupRepo) List() ([]db.UserGroup, error) {
	var groups []db.UserGroup
	if err := r.db.Order("name").Find(&groups).Error; err != nil {
		return nil, err
	}
	var rows []db.UserGroupMember
	if err := r.db.Order("email").Find(&rows).Error; err != nil {
		return nil, err
	}
	byGroup := map[string][]string{}
	for _, m := range rows {
		byGroup[m.GroupID] = append(byGroup[m.GroupID], m.Email)
	}
	for i := range groups {
		groups[i].Members = byGroup[groups[i].ID]
		if groups[i].Members == nil {
			groups[i].Members = []string{}
		}
	}
	return groups, nil
}

// Create inserts a group. The unique name index decides duplicates, so MySQL's
// case-insensitive collation applies.
func (r *UserGroupRepo) Create(name, createdBy string) (*db.UserGroup, error) {
	g := &db.UserGroup{ID: uuid.NewString(), Name: name, CreatedBy: createdBy, Members: []string{}}
	if err := r.db.Create(g).Error; err != nil {
		if isDuplicateKeyErr(err) {
			return nil, ErrGroupNameTaken
		}
		return nil, err
	}
	return g, nil
}

// Rename changes the group name.
func (r *UserGroupRepo) Rename(id, name string) (*db.UserGroup, error) {
	g, err := r.group(r.db, id)
	if err != nil {
		return nil, err
	}
	if err := r.db.Model(g).Update("name", name).Error; err != nil {
		if isDuplicateKeyErr(err) {
			return nil, ErrGroupNameTaken
		}
		return nil, err
	}
	return g, r.fillMembers(g)
}

// Delete removes the group and its members unless a server still uses it as
// protected group.
func (r *UserGroupRepo) Delete(id string) error {
	return r.db.Transaction(func(tx *gorm.DB) error {
		if _, err := r.group(tx, id); err != nil {
			return err
		}
		var n int64
		if err := tx.Model(&db.ServerProtectedGroup{}).Where("group_id = ?", id).Count(&n).Error; err != nil {
			return err
		}
		if n > 0 {
			return ErrGroupInUse
		}
		if err := tx.Where("group_id = ?", id).Delete(&db.UserGroupMember{}).Error; err != nil {
			return err
		}
		return tx.Where("id = ?", id).Delete(&db.UserGroup{}).Error
	})
}

// AddMember is idempotent. gorm.ErrRecordNotFound when the group is unknown.
func (r *UserGroupRepo) AddMember(groupID, email, createdBy string) error {
	if _, err := r.group(r.db, groupID); err != nil {
		return err
	}
	return r.db.Clauses(clause.OnConflict{DoNothing: true}).Create(&db.UserGroupMember{
		GroupID: groupID, Email: strings.ToLower(email), CreatedBy: createdBy,
	}).Error
}

// RemoveMember returns gorm.ErrRecordNotFound when the membership is absent.
func (r *UserGroupRepo) RemoveMember(groupID, email string) error {
	res := r.db.Where("group_id = ? AND email = ?", groupID, strings.ToLower(email)).Delete(&db.UserGroupMember{})
	if res.Error != nil {
		return res.Error
	}
	if res.RowsAffected == 0 {
		return gorm.ErrRecordNotFound
	}
	return nil
}

func (r *UserGroupRepo) IsMember(groupID, email string) (bool, error) {
	var n int64
	err := r.db.Model(&db.UserGroupMember{}).
		Where("group_id = ? AND email = ?", groupID, strings.ToLower(email)).Count(&n).Error
	return n > 0, err
}

// Members returns the group's emails, sorted. An unknown group is
// gorm.ErrRecordNotFound, never an empty list: the caller fails closed on it.
func (r *UserGroupRepo) Members(groupID string) ([]string, error) {
	if _, err := r.group(r.db, groupID); err != nil {
		return nil, err
	}
	out := []string{}
	err := r.db.Model(&db.UserGroupMember{}).Where("group_id = ?", groupID).Order("email").Pluck("email", &out).Error
	return out, err
}

// ProtectedGroup returns ("", false, nil) when the server has none.
func (r *UserGroupRepo) ProtectedGroup(serverID string) (string, bool, error) {
	var row db.ServerProtectedGroup
	err := r.db.Where("server_id = ?", serverID).First(&row).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return "", false, nil
	}
	if err != nil {
		return "", false, err
	}
	return row.GroupID, true, nil
}

// SetProtectedGroup upserts on server_id. Server existence is the handler's job.
func (r *UserGroupRepo) SetProtectedGroup(serverID, groupID, by string) error {
	if _, err := r.group(r.db, groupID); err != nil {
		return err
	}
	return r.db.Clauses(clause.OnConflict{
		Columns:   []clause.Column{{Name: "server_id"}},
		DoUpdates: clause.AssignmentColumns([]string{"group_id", "created_by", "updated_at"}),
	}).Create(&db.ServerProtectedGroup{ServerID: serverID, GroupID: groupID, CreatedBy: by}).Error
}

// ClearProtectedGroup is idempotent.
func (r *UserGroupRepo) ClearProtectedGroup(serverID string) error {
	return r.db.Where("server_id = ?", serverID).Delete(&db.ServerProtectedGroup{}).Error
}
