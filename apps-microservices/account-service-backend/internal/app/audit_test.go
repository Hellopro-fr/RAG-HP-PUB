package app

import (
	"bytes"
	"errors"
	"log"
	"strings"
	"testing"

	"account-service/internal/db"
)

type failingAudit struct{}

func (failingAudit) Insert(*db.AuditLog) error { return errors.New("boom 1364") }

func TestInsertAuditLogsError(t *testing.T) {
	var buf bytes.Buffer
	stderr := log.Writer()
	log.SetOutput(&buf)
	defer log.SetOutput(stderr)

	insertAudit(failingAudit{}, &db.AuditLog{Event: "x", ActorEmail: "who@example.com"})

	out := buf.String()
	if !strings.Contains(out, "[audit] failed to insert audit log: boom 1364") {
		t.Errorf("log = %q, want the insert error", out)
	}
	if strings.Contains(out, "who@example.com") {
		t.Errorf("log line leaks an email: %q", out)
	}
}
