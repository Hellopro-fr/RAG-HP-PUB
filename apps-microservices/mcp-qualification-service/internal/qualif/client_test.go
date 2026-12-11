package qualif

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestAppeler_EnvoieBearerEtCorps(t *testing.T) {
	var auth, jeton, action, methode, corps string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		auth, jeton, action, methode = r.Header.Get("Authorization"), r.Header.Get("X-Qualif-Token"), r.URL.Query().Get("action"), r.Method
		b, _ := io.ReadAll(r.Body)
		corps = string(b)
		w.Write([]byte(`{"code":200,"response":{"ok":true}}`))
	}))
	defer srv.Close()

	out, err := Nouveau(srv.URL, "s3cret").Appeler(context.Background(), "cible", map[string]int{"id_societe": 42})
	if err != nil {
		t.Fatal(err)
	}
	if auth != "Bearer s3cret" || action != "cible" || methode != http.MethodPost {
		t.Errorf("auth=%q action=%q methode=%q", auth, action, methode)
	}
	// Ecritel (PHP-FPM) retire Authorization : le jeton doit aussi partir dans X-Qualif-Token.
	if jeton != "s3cret" {
		t.Errorf("X-Qualif-Token = %q", jeton)
	}
	if corps != `{"id_societe":42}` {
		t.Errorf("corps = %s", corps)
	}
	if string(out) != `{"ok":true}` {
		t.Errorf("response = %s", out)
	}
}

func TestAppeler_ErreurBO(t *testing.T) {
	cas := []struct {
		nom, corps string
		statut     int
		attendu    string
	}{
		{"introuvable", `{"code":404,"response":{"erreur":"introuvable","message":"aucune fiche active"}}`, 404, "introuvable: aucune fiche active"},
		{"hors enveloppe", `<html>oops</html>`, 502, "bo_http_502"},
	}
	for _, c := range cas {
		t.Run(c.nom, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(c.statut)
				w.Write([]byte(c.corps))
			}))
			defer srv.Close()
			_, err := Nouveau(srv.URL, "t").Appeler(context.Background(), "cible", struct{}{})
			if err == nil || err.Error() != c.attendu {
				t.Errorf("err = %v, attendu %q", err, c.attendu)
			}
		})
	}
}

// Un 200 qui n'est pas l'enveloppe (page HTML, redirection) ne doit pas
// passer pour un resultat vide.
func TestAppeler_200HorsContrat(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`<html>login</html>`))
	}))
	defer srv.Close()
	_, err := Nouveau(srv.URL, "t").Appeler(context.Background(), "cible", struct{}{})
	if err == nil || !strings.Contains(err.Error(), "hors contrat") {
		t.Errorf("err = %v", err)
	}
}
