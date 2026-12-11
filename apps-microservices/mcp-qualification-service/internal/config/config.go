package config

import (
	"fmt"
	"os"
	"strconv"
	"strings"
)

// Config porte tout ce que le service lit de son environnement.
// Aucune URL ni aucun jeton n'est code en dur (.claude/rules/security.md).
type Config struct {
	Port int
	// BaseURL du moteur de qualification sur le BO.
	BaseURL string
	// Token presente au BO en Bearer.
	Token string
}

func Charger() (Config, error) {
	c := Config{
		Port:    8598,
		BaseURL: strings.TrimRight(os.Getenv("QUALIF_BASE_URL"), "/"),
		Token:   os.Getenv("QUALIF_TOKEN"),
	}
	if v := os.Getenv("MCP_PORT"); v != "" {
		p, err := strconv.Atoi(v)
		if err != nil || p < 1 || p > 65535 {
			return Config{}, fmt.Errorf("MCP_PORT invalide: %q", v)
		}
		c.Port = p
	}
	if c.BaseURL == "" {
		return Config{}, fmt.Errorf("QUALIF_BASE_URL est requis")
	}
	if c.Token == "" {
		return Config{}, fmt.Errorf("QUALIF_TOKEN est requis")
	}
	return c, nil
}
