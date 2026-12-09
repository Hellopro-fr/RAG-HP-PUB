#!/bin/bash

# Les jetons ?token= des pages sont lus hors du code, dans
# no_read_access/typesense/jetons_typesense.php (jamais copie dans un depot).
# Verifier qu'ils sont lisibles, sans rien lancer : bash moteur_solr.sh --verifier
JETONS="$(cd "$(dirname "$0")/../.." && pwd)/no_read_access/typesense/jetons_typesense.php"
jeton() {
    sed -n "s/^[[:space:]]*'$1'[[:space:]]*=>[[:space:]]*'\([A-Za-z0-9_-]*\)'.*/\1/p" "$JETONS" 2>/dev/null | head -n 1
}
CLES="HTTP_INGESTION_SOLR_V2 HTTP_SYNC_TYPESENSE HTTP_SYNC_SYNONYMS HTTP_AUTO_GEN_SYNONYMS HTTP_SEED_SYNONYMS"
if [ "$1" = "--verifier" ]; then
    for k in $CLES; do
        if [ -n "$(jeton "$k")" ]; then echo "$k : OK"; else echo "$k : ABSENT"; fi
    done
    echo "Fichier : $JETONS"
    exit 0
fi
for k in $CLES; do
    [ -n "$(jeton "$k")" ] || echo "moteur_solr.sh : jeton $k introuvable dans $JETONS" >&2
done
T_SOLR_V2=$(jeton HTTP_INGESTION_SOLR_V2)
T_SYNC_TYPESENSE=$(jeton HTTP_SYNC_TYPESENSE)
T_SYNC_SYNONYMS=$(jeton HTTP_SYNC_SYNONYMS)
T_AUTO_GEN=$(jeton HTTP_AUTO_GEN_SYNONYMS)
T_SEED=$(jeton HTTP_SEED_SYNONYMS)

$LAUNCHER /usr/local/linkbynet/scripts/cron/wget https://script.hellopro.fr/script/annuaire/mt_solr/alimente_core_hellopro_produit.php&
$LAUNCHER /usr/local/linkbynet/scripts/cron/wget https://script.hellopro.fr/script/annuaire/mt_solr/alimente_core_hellopro_societe.php&
$LAUNCHER /usr/local/linkbynet/scripts/cron/wget https://script.hellopro.fr/script/annuaire/mt_solr/alimente_core_hellopro_di.php&

# === V2 (core0, text_fr stemmer) - delta J-1 ===
$LAUNCHER /usr/local/linkbynet/scripts/cron/wget "https://script.hellopro.fr/script/annuaire/mt_solr/v2/alimente_core_v2_http.php?token=${T_SOLR_V2}&no_full_reindex=1" &

# === Sync Typesense quotidien (Milvus -> Typesense via api.hellopro.eu) ===
$LAUNCHER /usr/local/linkbynet/scripts/cron/wget "https://script.hellopro.fr/script/rag/sync_typesense_daily.php?token=${T_SYNC_TYPESENSE}"&

# === Synonymes Typesense - sync quotidien (pull cache local) ===
$LAUNCHER /usr/local/linkbynet/scripts/cron/wget "https://script.hellopro.fr/script/typesense/sync_synonyms_daily.php?token=${T_SYNC_SYNONYMS}"&

# === Synonymes Typesense - regen hebdo (lundi uniquement) ===
if [ $(date +%u) -eq 1 ]; then
    $LAUNCHER /usr/local/linkbynet/scripts/cron/wget "https://script.hellopro.fr/script/typesense/auto_generate_synonyms_weekly.php?token=${T_AUTO_GEN}"&
    $LAUNCHER /usr/local/linkbynet/scripts/cron/wget "https://script.hellopro.fr/script/typesense/seed_synonyms_metier.php?token=${T_SEED}"&
fi
