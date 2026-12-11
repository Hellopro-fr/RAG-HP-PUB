// Package qualif parle au endpoint BO /admin/mcp/qualification (spec § 5.1) :
// POST index.php?action=<nom>, Bearer, enveloppe {code, response}.
package qualif

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"time"
)

// Budget d'un appel au BO. Une seule valeur : les trois actions sont des
// lectures de meme ordre de grandeur.
const budget = 30 * time.Second

// Plafond de lecture : un BO qui deraille ne doit pas epuiser la memoire.
const corpsMax = 16 << 20

type Client struct {
	baseURL string
	token   string
	http    *http.Client
}

// Pas de Timeout sur le http.Client : le budget passe par le contexte.
func Nouveau(baseURL, token string) *Client {
	return &Client{baseURL: baseURL, token: token, http: &http.Client{}}
}

type enveloppe struct {
	Response json.RawMessage `json:"response"`
}

// Appeler rend le `response` brut sur 200. Sur un autre statut, l'erreur
// porte "<erreur>: <message>" de l'enveloppe, ou "bo_http_<code>".
func (c *Client) Appeler(ctx context.Context, action string, corps any) (json.RawMessage, error) {
	ctx, annule := context.WithTimeout(ctx, budget)
	defer annule()

	brut, err := json.Marshal(corps)
	if err != nil {
		return nil, fmt.Errorf("%s: encodage: %w", action, err)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost,
		c.baseURL+"/index.php?action="+url.QueryEscape(action), bytes.NewReader(brut))
	if err != nil {
		return nil, fmt.Errorf("%s: construction: %w", action, err)
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	// Ecritel (PHP-FPM) retire Authorization avant le PHP : jeton en doublon (comme X-Hellodata-Token).
	req.Header.Set("X-Qualif-Token", c.token)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")

	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", action, err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, corpsMax))
	if err != nil {
		return nil, fmt.Errorf("%s: lecture: %w", action, err)
	}

	var env enveloppe
	ok := json.Unmarshal(body, &env) == nil && env.Response != nil
	if resp.StatusCode != http.StatusOK {
		if ok {
			var e struct{ Erreur, Message string }
			// Les cles JSON "erreur"/"message" sont minuscules ; le decodeur
			// ignore la casse, donc les champs exportes suffisent.
			if json.Unmarshal(env.Response, &e) == nil && e.Erreur != "" {
				return nil, fmt.Errorf("%s: %s", e.Erreur, e.Message)
			}
		}
		return nil, fmt.Errorf("bo_http_%d", resp.StatusCode)
	}
	if !ok {
		// Page HTML d'Apache ou redirection de session : pas un succes.
		return nil, fmt.Errorf("%s: reponse hors contrat (enveloppe {code, response} attendue)", action)
	}
	return env.Response, nil
}
