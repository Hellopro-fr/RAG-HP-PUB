package tools

import "mcp-qualification/internal/mcp"

// Plafond et defaut de limite pour leads_matches. Le BO accepte jusqu'a
// 1000 ; l'outil plafonne a 200 pour proteger le contexte du LLM.
const (
	LimiteMax    = 200
	LimiteDefaut = 50
)

// Verdicts valides, ceux que le BO accepte (spec § 5.1).
var verdicts = []string{"DANS_CIBLE", "ENTRE_DEUX", "HORS_CIBLE", "ECARTE", "ERREUR"}

func objet(props map[string]interface{}, requis ...string) map[string]interface{} {
	o := map[string]interface{}{"type": "object", "properties": props}
	if len(requis) > 0 {
		o["required"] = requis
	}
	return o
}

func entier(desc string) map[string]interface{} {
	return map[string]interface{}{"type": "integer", "description": desc}
}

// Definitions : les noms sont SANS prefixe ; le gateway ajoute "qualif_".
func Definitions() []mcp.Outil {
	return []mcp.Outil{
		{
			Nom:         "cible",
			Description: "Fiche de qualification d'un fournisseur (societe) et ses criteres.",
			SchemaEntre: objet(map[string]interface{}{
				"id_societe": entier("Identifiant de la societe (> 0)."),
				"version":    entier("Version de la fiche (> 0). Defaut : la fiche active."),
			}, "id_societe"),
		},
		{
			Nom:         "leads_matches",
			Description: "Leads rapproches d'un fournisseur avec leur verdict de qualification.",
			SchemaEntre: objet(map[string]interface{}{
				"id_societe": entier("Identifiant de la societe (> 0)."),
				"verdicts": map[string]interface{}{
					"type":        "array",
					"items":       map[string]interface{}{"type": "string", "enum": verdicts},
					"description": "Filtre sur les verdicts.",
				},
				"version":  entier("Version de la fiche (> 0)."),
				"archives": map[string]interface{}{"type": "boolean", "description": "Inclure les archives."},
				"limite": map[string]interface{}{
					"type": "integer", "minimum": 1, "maximum": LimiteMax,
					"description": "Nombre de lignes (1 a 200, defaut 50).",
				},
				"decalage": map[string]interface{}{"type": "integer", "minimum": 0, "description": "Lignes a sauter (>= 0)."},
			}, "id_societe"),
		},
		{
			Nom:         "scores",
			Description: "Etape d'une demande de devis et scores des candidats.",
			SchemaEntre: objet(map[string]interface{}{
				"id_demande": entier("Identifiant de la demande de devis (> 0)."),
			}, "id_demande"),
		},
	}
}
