package config

import (
	"os"
	"strings"
	"testing"
)

func poser(t *testing.T, kv map[string]string) {
	t.Helper()
	for _, k := range []string{"QUALIF_BASE_URL", "QUALIF_TOKEN", "MCP_PORT"} {
		os.Unsetenv(k)
	}
	for k, v := range kv {
		os.Setenv(k, v)
	}
}

// complete rend un environnement minimal valide ; les tests en retirent
// ou en modifient une entree.
func complete() map[string]string {
	return map[string]string{
		"QUALIF_BASE_URL": "https://bo.example.test/admin/mcp/qualification",
		"QUALIF_TOKEN":    "jeton",
	}
}

func sans(cle string) map[string]string {
	env := complete()
	delete(env, cle)
	return env
}

func TestCharger_ValeursParDefaut(t *testing.T) {
	poser(t, complete())
	c, err := Charger()
	if err != nil {
		t.Fatalf("erreur inattendue: %v", err)
	}
	if c.Port != 8598 {
		t.Errorf("Port = %d, attendu 8598", c.Port)
	}
}

// Une URL ou un jeton manquant doit empecher le demarrage, et l'erreur
// nomme la variable absente.
func TestCharger_RefuseUneConfigIncomplete(t *testing.T) {
	cas := []struct {
		nom, nomme string
		env        map[string]string
	}{
		{"sans URL", "QUALIF_BASE_URL", sans("QUALIF_BASE_URL")},
		{"sans jeton", "QUALIF_TOKEN", sans("QUALIF_TOKEN")},
	}
	for _, c := range cas {
		t.Run(c.nom, func(t *testing.T) {
			poser(t, c.env)
			_, err := Charger()
			if err == nil || !strings.Contains(err.Error(), c.nomme) {
				t.Fatalf("erreur = %v, attendu une erreur nommant %s", err, c.nomme)
			}
		})
	}
}

func TestCharger_PortInvalide(t *testing.T) {
	env := complete()
	env["MCP_PORT"] = "pas-un-nombre"
	poser(t, env)
	if _, err := Charger(); err == nil {
		t.Fatal("attendu une erreur sur un port illisible")
	}
}

func TestCharger_RetireLeSlashFinal(t *testing.T) {
	env := complete()
	env["QUALIF_BASE_URL"] = "https://bo.example.test/admin/mcp/qualification/"
	poser(t, env)
	c, _ := Charger()
	if c.BaseURL != "https://bo.example.test/admin/mcp/qualification" {
		t.Errorf("BaseURL = %q, slash final non retire", c.BaseURL)
	}
}

// Controle positif des refus ci-dessus : l'environnement complet demarre,
// sinon un Charger qui refuse tout ferait passer ces tests.
func TestCharger_EnvironnementCompletDemarre(t *testing.T) {
	poser(t, complete())
	c, err := Charger()
	if err != nil {
		t.Fatalf("erreur inattendue: %v", err)
	}
	if c.Token != "jeton" {
		t.Errorf("Token = %q", c.Token)
	}
}
