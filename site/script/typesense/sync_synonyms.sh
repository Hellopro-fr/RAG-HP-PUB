#!/bin/bash

# Les jetons ?token= des pages sont lus hors du code, dans
# no_read_access/typesense/jetons_typesense.php (jamais copie dans un depot).
# Verifier qu'ils sont lisibles, sans rien lancer : bash sync_synonyms.sh --verifier
JETONS="$(cd "$(dirname "$0")/../.." && pwd)/no_read_access/typesense/jetons_typesense.php"
jeton() {
    sed -n "s/^[[:space:]]*'$1'[[:space:]]*=>[[:space:]]*'\([A-Za-z0-9_-]*\)'.*/\1/p" "$JETONS" 2>/dev/null | head -n 1
}
CLES="HTTP_SYNC_SYNONYMS HTTP_AUTO_GEN_SYNONYMS"
if [ "$1" = "--verifier" ]; then
    for k in $CLES; do
        if [ -n "$(jeton "$k")" ]; then echo "$k : OK"; else echo "$k : ABSENT"; fi
    done
    echo "Fichier : $JETONS"
    exit 0
fi
for k in $CLES; do
    [ -n "$(jeton "$k")" ] || echo "sync_synonyms.sh : jeton $k introuvable dans $JETONS" >&2
done
T_SYNC_SYNONYMS=$(jeton HTTP_SYNC_SYNONYMS)
T_AUTO_GEN=$(jeton HTTP_AUTO_GEN_SYNONYMS)

# =============================================================================
# sync_synonyms.sh
# -----------------------------------------------------------------------------
# Wrapper Linkbynet pour le cron des synonymes Typesense.
#
# Quotidien : sync_synonyms_daily.php (pull cache depuis API VM)
# Hebdo (lundi) : auto_generate_synonyms_weekly.php (regenere depuis Typesense)
#
# Pattern : Ecritel -> API VM (comme moteur_solr.sh)
#
# Cron suggere :
#   0 3 * * *   /script/typesense/sync_synonyms.sh   # tous les jours 3h
#
# Le script gere lui-meme la logique daily/weekly via [ $(date +%u) -eq 1 ].
# =============================================================================

LAUNCHER=/usr/local/linkbynet/scripts/cron/launcher.sh

# === DAILY : Sync cache local PHP front depuis API VM ===
$LAUNCHER /usr/local/linkbynet/scripts/cron/wget "https://script.hellopro.fr/script/typesense/sync_synonyms_daily.php?token=${T_SYNC_SYNONYMS}"&

# === WEEKLY (Lundi) : Auto-generate synonymes depuis catalogue Typesense ===
# Lance uniquement le lundi (jour 1 = lundi en POSIX). Si nouvelle ingestion
# en cours de semaine, lancer manuellement le script via curl.
if [ $(date +%u) -eq 1 ]; then
    $LAUNCHER /usr/local/linkbynet/scripts/cron/wget "https://script.hellopro.fr/script/typesense/auto_generate_synonyms_weekly.php?token=${T_AUTO_GEN}"&
fi
