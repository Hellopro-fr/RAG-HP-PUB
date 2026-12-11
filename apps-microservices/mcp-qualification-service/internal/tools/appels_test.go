package tools

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"mcp-qualification/internal/mcp"
	"mcp-qualification/internal/qualif"
)

var admin = Identite{"dave@example.test", "admin", false}

// BO factice : compte les appels et garde le dernier corps recu.
type boFactice struct {
	srv    *httptest.Server
	appels atomic.Int32
	action string
	corps  string
}

func nouveauBO(t *testing.T, statut int, reponse string) (*boFactice, *Handler) {
	t.Helper()
	b := &boFactice{}
	b.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b.appels.Add(1)
		b.action = r.URL.Query().Get("action")
		var raw json.RawMessage
		_ = json.NewDecoder(r.Body).Decode(&raw)
		b.corps = string(raw)
		w.WriteHeader(statut)
		w.Write([]byte(reponse))
	}))
	t.Cleanup(b.srv.Close)
	return b, Nouveau(qualif.Nouveau(b.srv.URL, "t"))
}

func appel(h *Handler, id Identite, nom, args string) mcp.Reponse {
	return h.Traiter(context.Background(), id, req("tools/call", `{"name":"`+nom+`","arguments":`+args+`}`))
}

func texte(t *testing.T, r mcp.Reponse) (string, bool) {
	t.Helper()
	if r.Error != nil {
		t.Fatalf("erreur RPC inattendue: %+v", r.Error)
	}
	b, _ := json.Marshal(r.Result)
	var out struct {
		Content []struct{ Text string } `json:"content"`
		IsError bool                    `json:"isError"`
	}
	if err := json.Unmarshal(b, &out); err != nil || len(out.Content) != 1 {
		t.Fatalf("resultat inattendu: %s", b)
	}
	return out.Content[0].Text, out.IsError
}

func TestOutils_DonneesBOTransmises(t *testing.T) {
	bo, h := nouveauBO(t, 200, `{"code":200,"response":{"criteres":[1,2]}}`)
	txt, erreur := texte(t, appel(h, admin, "cible", `{"id_societe":42}`))
	if erreur || txt != `{"criteres":[1,2]}` {
		t.Errorf("txt=%s erreur=%v", txt, erreur)
	}
	// Corps : id_societe seul, version omise.
	if bo.action != "cible" || bo.corps != `{"id_societe":42}` {
		t.Errorf("action=%s corps=%s", bo.action, bo.corps)
	}
}

func TestLeadsMatches_LimiteParDefautEtOptionnelsOmis(t *testing.T) {
	bo, h := nouveauBO(t, 200, `{"code":200,"response":[]}`)
	texte(t, appel(h, admin, "leads_matches", `{"id_societe":7,"verdicts":["DANS_CIBLE"]}`))
	if bo.corps != `{"id_societe":7,"verdicts":["DANS_CIBLE"],"limite":50}` {
		t.Errorf("corps = %s", bo.corps)
	}
}

func TestScores_Passe(t *testing.T) {
	bo, h := nouveauBO(t, 200, `{"code":200,"response":{"etape":2}}`)
	txt, _ := texte(t, appel(h, Identite{"alice@example.test", "readonly", true}, "scores", `{"id_demande":9}`))
	if txt != `{"etape":2}` || bo.corps != `{"id_demande":9}` {
		t.Errorf("txt=%s corps=%s", txt, bo.corps)
	}
}

func TestOutil_ErreurBOIntrouvable(t *testing.T) {
	_, h := nouveauBO(t, 404, `{"code":404,"response":{"erreur":"introuvable","message":"aucune fiche active"}}`)
	txt, erreur := texte(t, appel(h, admin, "cible", `{"id_societe":42}`))
	if !erreur || txt != "introuvable: aucune fiche active" {
		t.Errorf("txt=%s erreur=%v", txt, erreur)
	}
}

// Validation avant tout appel reseau : le BO ne doit jamais etre touche.
func TestOutils_RefusSansAppelHTTP(t *testing.T) {
	cas := []struct{ nom, outil, args, motif string }{
		{"verdict invalide", "leads_matches", `{"id_societe":1,"verdicts":["PEUT_ETRE"]}`, "verdict"},
		{"limite 500", "leads_matches", `{"id_societe":1,"limite":500}`, "limite"},
		{"limite 0", "leads_matches", `{"id_societe":1,"limite":0}`, "limite"},
		{"decalage negatif", "leads_matches", `{"id_societe":1,"decalage":-1}`, "decalage"},
		{"id nul", "cible", `{"id_societe":0}`, "id_societe"},
		{"id absent", "scores", `{}`, "id_demande"},
		{"id en chaine", "cible", `{"id_societe":"42"}`, "arguments invalides"},
		{"id decimal", "scores", `{"id_demande":4.5}`, "arguments invalides"},
		{"version negative", "cible", `{"id_societe":1,"version":-2}`, "version"},
	}
	for _, c := range cas {
		t.Run(c.nom, func(t *testing.T) {
			bo, h := nouveauBO(t, 200, `{"code":200,"response":{}}`)
			txt, erreur := texte(t, appel(h, admin, c.outil, c.args))
			if !erreur || !strings.Contains(txt, c.motif) {
				t.Errorf("txt=%s erreur=%v", txt, erreur)
			}
			if n := bo.appels.Load(); n != 0 {
				t.Errorf("%d appel(s) HTTP, attendu 0", n)
			}
		})
	}
}

func TestOutils_NonAutoriseSansAppelHTTP(t *testing.T) {
	bo, h := nouveauBO(t, 200, `{"code":200,"response":{}}`)
	r := appel(h, Identite{"dave@example.test", "readonly", false}, "cible", `{"id_societe":1}`)
	if r.Error == nil || !strings.Contains(r.Error.Message, "acces_refuse") {
		t.Fatalf("obtenu %+v", r.Error)
	}
	if n := bo.appels.Load(); n != 0 {
		t.Errorf("%d appel(s) HTTP, attendu 0", n)
	}
}
