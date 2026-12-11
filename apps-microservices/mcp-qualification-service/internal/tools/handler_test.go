package tools

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"mcp-qualification/internal/mcp"
)

func req(methode string, params string) mcp.Requete {
	return mcp.Requete{JSONRPC: "2.0", ID: json.RawMessage(`1`),
		Methode: methode, Params: json.RawMessage(params)}
}

func nbOutils(t *testing.T, r mcp.Reponse) int {
	t.Helper()
	b, _ := json.Marshal(r.Result)
	var out struct {
		Tools []interface{} `json:"tools"`
	}
	if err := json.Unmarshal(b, &out); err != nil || out.Tools == nil {
		t.Fatalf("tools/list sans tableau tools: %s (%v)", b, err)
	}
	return len(out.Tools)
}

// Pas d'outil encore : admin et grant voient une liste vide, comme les
// autres. La difference avec un refus se voit a tools/call ci-dessous.
func TestToolsList_VariableSelonLAppelant(t *testing.T) {
	h := Nouveau()
	cas := []struct {
		nom string
		id  Identite
	}{
		{"admin", Identite{"dave@example.test", "admin", false}},
		{"titulaire d un grant", Identite{"alice@example.test", "readonly", true}},
		{"grant sans email", Identite{"", "", true}},
		{"non autorise", Identite{"dave@example.test", "readonly", false}},
		{"sans identite", Identite{"", "", false}},
	}
	for _, c := range cas {
		t.Run(c.nom, func(t *testing.T) {
			if n := nbOutils(t, h.Traiter(context.Background(), c.id, req("tools/list", `{}`))); n != len(Definitions()) {
				t.Errorf("%d outils, attendu %d", n, len(Definitions()))
			}
		})
	}
}

func TestInitialize_SansIdentite(t *testing.T) {
	r := Nouveau().Traiter(context.Background(), Identite{}, req("initialize", `{}`))
	b, _ := json.Marshal(r.Result)
	if r.Error != nil || !strings.Contains(string(b), `"mcp-qualification"`) {
		t.Errorf("initialize = %s / %+v", b, r.Error)
	}
}

// Le masquage est du confort. La barriere, c'est le refus a l'appel :
// un outil non liste reste appelable directement.
func TestToolsCall_RefuseUnNonAutorise(t *testing.T) {
	cas := []struct {
		nom string
		id  Identite
	}{
		{"role sans grant", Identite{"dave@example.test", "readonly", false}},
		{"sans identite", Identite{}},
		{"grant sans email", Identite{"", "", true}},
	}
	for _, c := range cas {
		t.Run(c.nom, func(t *testing.T) {
			r := Nouveau().Traiter(context.Background(), c.id, req("tools/call", `{"name":"x","arguments":{}}`))
			if r.Error == nil || !strings.Contains(r.Error.Message, "acces_refuse") {
				t.Fatalf("attendu acces_refuse, obtenu %+v", r.Error)
			}
		})
	}
}

// Controle positif : un appelant autorise passe la barriere et n'est refuse
// que parce que l'outil n'existe pas.
func TestToolsCall_AutoriseOutilInconnu(t *testing.T) {
	for _, id := range []Identite{{"dave@example.test", "admin", false}, {"alice@example.test", "readonly", true}} {
		r := Nouveau().Traiter(context.Background(), id, req("tools/call", `{"name":"x","arguments":{}}`))
		if r.Error == nil || !strings.Contains(r.Error.Message, "outil inconnu") {
			t.Errorf("%+v : attendu outil inconnu, obtenu %+v", id, r.Error)
		}
	}
}

func TestToolsCall_ParamsIllisibles(t *testing.T) {
	r := Nouveau().Traiter(context.Background(), Identite{"dave@example.test", "admin", false}, req("tools/call", `"x"`))
	if r.Error == nil || !strings.Contains(r.Error.Message, "params illisibles") {
		t.Errorf("obtenu %+v", r.Error)
	}
}

func TestMethodeInconnue(t *testing.T) {
	r := Nouveau().Traiter(context.Background(), Identite{}, req("foo", `{}`))
	if r.Error == nil || r.Error.Code != mcp.CodeMethodeInconnue {
		t.Errorf("obtenu %+v", r.Error)
	}
}
