package main

import (
	"fmt"
	"log"
	"net/http"

	"mcp-qualification/internal/config"
	"mcp-qualification/internal/qualif"
	"mcp-qualification/internal/tools"
	"mcp-qualification/internal/transport"
)

func main() {
	c, err := config.Charger()
	if err != nil {
		log.Fatalf("configuration: %v", err)
	}

	mux := http.NewServeMux()
	mux.Handle("/mcp", transport.MCP(tools.Nouveau(qualif.Nouveau(c.BaseURL, c.Token))))
	// /health ne porte aucune donnee metier : c'est le seul endpoint qui
	// repond sans identite, et il doit le rester.
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"status":"ok"}`)
	})

	adresse := fmt.Sprintf(":%d", c.Port)
	log.Printf("mcp-qualification-service ecoute sur %s", adresse)
	log.Fatal(http.ListenAndServe(adresse, mux))
}
