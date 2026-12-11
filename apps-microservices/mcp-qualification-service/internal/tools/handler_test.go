package tools

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"mcp-qualification/internal/mcp"
	"mcp-qualification/internal/qualif"
)

// Handler dont le BO est injoignable : suffisant pour les tests qui ne
// doivent faire aucun appel reseau.
func nouveauTest() *Handler { return Nouveau(qualif.Nouveau("http://127.0.0.1:1", "t")) }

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

// Admin et grant voient les 3 outils ; les autres, aucun.
func TestToolsList_VariableSelonLAppelant(t *testing.T) {
	h := nouveauTest()
	cas := []struct {
		nom string
		id  Identite
		n   int
	}{
		{"admin", Identite{"dave@example.test", "admin", false}, 3},
		{"titulaire d un grant", Identite{"alice@example.test", "readonly", true}, 3},
		{"grant sans email", Identite{"", "", true}, 0},
		{"non autorise", Identite{"dave@example.test", "readonly", false}, 0},
		{"sans identite", Identite{"", "", false}, 0},
	}
	for _, c := range cas {
		t.Run(c.nom, func(t *testing.T) {
			if n := nbOutils(t, h.Traiter(context.Background(), c.id, req("tools/list", `{}`))); n != c.n {
				t.Errorf("%d outils, attendu %d", n, c.n)
			}
		})
	}
}

func TestInitialize_SansIdentite(t *testing.T) {
	r := nouveauTest().Traiter(context.Background(), Identite{}, req("initialize", `{}`))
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
			r := nouveauTest().Traiter(context.Background(), c.id, req("tools/call", `{"name":"x","arguments":{}}`))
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
		r := nouveauTest().Traiter(context.Background(), id, req("tools/call", `{"name":"x","arguments":{}}`))
		if r.Error == nil || !strings.Contains(r.Error.Message, "outil inconnu") {
			t.Errorf("%+v : attendu outil inconnu, obtenu %+v", id, r.Error)
		}
	}
}

func TestToolsCall_ParamsIllisibles(t *testing.T) {
	r := nouveauTest().Traiter(context.Background(), Identite{"dave@example.test", "admin", false}, req("tools/call", `"x"`))
	if r.Error == nil || !strings.Contains(r.Error.Message, "params illisibles") {
		t.Errorf("obtenu %+v", r.Error)
	}
}

func TestMethodeInconnue(t *testing.T) {
	r := nouveauTest().Traiter(context.Background(), Identite{}, req("foo", `{}`))
	if r.Error == nil || r.Error.Code != mcp.CodeMethodeInconnue {
		t.Errorf("obtenu %+v", r.Error)
	}
}
