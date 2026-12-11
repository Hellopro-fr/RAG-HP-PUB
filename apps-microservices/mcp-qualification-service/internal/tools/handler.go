package tools

import (
	"context"
	"encoding/json"
	"log"

	"mcp-qualification/internal/acces"
	"mcp-qualification/internal/mcp"
)

// Identite est ce que le gateway injecte en X-End-User-Email,
// X-End-User-Role et X-End-User-Granted. Les champs vides signifient "on
// ignore qui appelle", ce qui vaut refus — pas confiance.
type Identite struct {
	Email string
	Role  string
	// Granted : le gateway a constate un grant server_authorizations sur
	// ce serveur (en-tete exactement "true").
	Granted bool
}

type Handler struct{}

// Nouveau : le client BO s'ajoutera ici avec les outils.
func Nouveau() *Handler {
	return &Handler{}
}

// Definitions : aucun outil pour l'instant.
func Definitions() []mcp.Outil {
	return []mcp.Outil{}
}

func (h *Handler) Traiter(ctx context.Context, id Identite, req mcp.Requete) mcp.Reponse {
	switch req.Methode {
	case "initialize":
		// initialize ne divulgue rien et doit repondre meme sans identite,
		// sinon aucun client ne peut se connecter pour decouvrir qu'il n'a
		// pas acces.
		return mcp.OK(req.ID, map[string]interface{}{
			"protocolVersion": "2025-03-26",
			"capabilities":    map[string]interface{}{"tools": map[string]interface{}{}},
			"serverInfo":      map[string]interface{}{"name": "mcp-qualification", "version": "1.0.0"},
		})

	case "tools/list":
		// Liste variable selon l'appelant : un non autorise ne voit rien,
		// donc son LLM n'essaie pas d'appeler ce qu'il ne peut pas obtenir.
		if !acces.Autorise(id.Email, id.Role, id.Granted) {
			return mcp.OK(req.ID, map[string]interface{}{"tools": []mcp.Outil{}})
		}
		return mcp.OK(req.ID, map[string]interface{}{"tools": Definitions()})

	case "tools/call":
		// Le masquage de tools/list est du confort. La barriere est ici :
		// un outil non liste reste appelable directement.
		if !acces.Autorise(id.Email, id.Role, id.Granted) {
			return mcp.Echec(req.ID, mcp.CodeParamsInvalides,
				"acces_refuse: ce service est reserve aux administrateurs et aux utilisateurs autorises")
		}
		var p struct {
			Name      string          `json:"name"`
			Arguments json.RawMessage `json:"arguments"`
		}
		if err := json.Unmarshal(req.Params, &p); err != nil {
			return mcp.Echec(req.ID, mcp.CodeParamsInvalides, "params illisibles: "+err.Error())
		}
		log.Printf("[qualification] appel outil=%s demandeur=%s droit=%s", p.Name, id.Email, acces.Source(id.Role))
		return mcp.Echec(req.ID, mcp.CodeParamsInvalides, "outil inconnu: "+p.Name)
	}
	return mcp.Echec(req.ID, mcp.CodeMethodeInconnue, "methode inconnue: "+req.Methode)
}
