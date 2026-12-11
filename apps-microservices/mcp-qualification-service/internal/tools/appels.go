package tools

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
)

// Les champs optionnels sont des pointeurs avec omitempty : absent du
// corps quand le LLM ne les donne pas. Les ids sont decodes en *int, donc
// "42" ou 4.5 sont refuses ici, avant tout appel reseau.
type argsCible struct {
	IDSociete *int `json:"id_societe"`
	Version   *int `json:"version,omitempty"`
}

type argsLeads struct {
	IDSociete *int     `json:"id_societe"`
	Verdicts  []string `json:"verdicts,omitempty"`
	Version   *int     `json:"version,omitempty"`
	Archives  *bool    `json:"archives,omitempty"`
	Limite    *int     `json:"limite,omitempty"`
	Decalage  *int     `json:"decalage,omitempty"`
}

type argsScores struct {
	IDDemande *int `json:"id_demande"`
}

// positif valide un id > 0 ; requis refuse l'absence.
func positif(nom string, v *int, requis bool) error {
	if v == nil {
		if requis {
			return fmt.Errorf("%s est requis", nom)
		}
		return nil
	}
	if *v <= 0 {
		return fmt.Errorf("%s doit etre un entier > 0", nom)
	}
	return nil
}

// valider decode les arguments dans a (un des types ci-dessus) et applique
// les regles de la spec § 5.2.
func valider(brut json.RawMessage, a interface{}) error {
	if len(brut) == 0 {
		brut = json.RawMessage(`{}`)
	}
	if err := json.Unmarshal(brut, a); err != nil {
		return fmt.Errorf("arguments invalides: %w", err)
	}
	switch a := a.(type) {
	case *argsCible:
		if err := positif("id_societe", a.IDSociete, true); err != nil {
			return err
		}
		return positif("version", a.Version, false)
	case *argsScores:
		return positif("id_demande", a.IDDemande, true)
	case *argsLeads:
		if err := positif("id_societe", a.IDSociete, true); err != nil {
			return err
		}
		if err := positif("version", a.Version, false); err != nil {
			return err
		}
		for _, v := range a.Verdicts {
			if !slices.Contains(verdicts, v) {
				return fmt.Errorf("verdict inconnu %q (attendu : %v)", v, verdicts)
			}
		}
		if a.Limite == nil {
			d := LimiteDefaut
			a.Limite = &d
		} else if *a.Limite < 1 || *a.Limite > LimiteMax {
			return fmt.Errorf("limite doit etre entre 1 et %d", LimiteMax)
		}
		if a.Decalage != nil && *a.Decalage < 0 {
			return fmt.Errorf("decalage doit etre >= 0")
		}
	}
	return nil
}

// appeler valide puis interroge le BO. Un echec (validation ou BO) devient
// un resultat d'outil isError : le LLM le lit et peut corriger.
func (h *Handler) appeler(ctx context.Context, nom string, brut json.RawMessage) interface{} {
	var a interface{}
	switch nom {
	case "cible":
		a = &argsCible{}
	case "leads_matches":
		a = &argsLeads{}
	case "scores":
		a = &argsScores{}
	}
	if err := valider(brut, a); err != nil {
		return resultat(err.Error(), true)
	}
	rep, err := h.bo.Appeler(ctx, nom, a)
	if err != nil {
		return resultat(err.Error(), true)
	}
	return resultat(string(rep), false)
}

func resultat(texte string, erreur bool) map[string]interface{} {
	r := map[string]interface{}{
		"content": []map[string]interface{}{{"type": "text", "text": texte}},
	}
	if erreur {
		r["isError"] = true
	}
	return r
}
