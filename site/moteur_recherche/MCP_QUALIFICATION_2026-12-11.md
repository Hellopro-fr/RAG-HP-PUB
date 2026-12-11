# Endpoint BO `/admin/mcp/qualification/` : lecture de la qualification fournisseur

**Date** : 2026-12-11
**Statut** : Prêt à uploader (PHP front/BO Ecritel, non tracké git, pas de PR sur les `.php`)
**Spec** : `docs/superpowers/specs/2026-12-11-mcp-qualification-design.md` § 5.1
**Dossier** : `site/admin/mcp/qualification/` (frère de `site/admin/mcp/hellodata/`)

## 1. Contexte

Le BO lit déjà la fiche de qualification d'un fournisseur CLIENT, ses leads matchés et les scores d'une demande
dans la classe `OpenclawCible` (`fichiers_communs_bo_front/partenaires_externes/openclaw/`, déployée le 2026-11-13).
Ce endpoint expose ces **trois lectures** à un wrapper MCP interne (`mcp-qualification-service`).
Il n'a aucun SQL propre. `qualifier`, `matcher` et `etatMatching` ne sont PAS exposés.

L'accès est protégé par un Bearer (jeton `_MCP_QUALIF_TOKEN_`, voir Configuration), sans session BO. Sans le fichier jeton,
tout appel répond 500 `jeton_absent` (fermé par défaut).

## 2. Les 3 actions

`POST /admin/mcp/qualification/index.php?action=<nom>`, en-tête `Authorization: Bearer <jeton>`, corps JSON ≤ 256 Ko.
Ecritel (PHP-FPM) retire `Authorization` avant le PHP : envoyer aussi le jeton dans `X-Qualif-Token: <jeton>` (même schéma que `X-Hellodata-Token`). Les exemples ci-dessous passent par ce doublon.
Réponse : toujours `{"code": <http>, "response": <payload>}`.

```bash
# cible : fiche active (ou `version`) + critères
curl -s -X POST -H "Authorization: Bearer $MCP_QUALIF_TOKEN" -H "X-Qualif-Token: $MCP_QUALIF_TOKEN" -H 'Content-Type: application/json' \
  -d '{"id_societe": 2715798}' \
  'https://<hote-bo>/admin/mcp/qualification/index.php?action=cible'

# leads_matches : leads matchés (verdicts, version, archives, limite 1..1000, decalage >= 0 optionnels)
curl -s -X POST -H "Authorization: Bearer $MCP_QUALIF_TOKEN" -H "X-Qualif-Token: $MCP_QUALIF_TOKEN" -H 'Content-Type: application/json' \
  -d '{"id_societe": 2715798, "verdicts": ["DANS_CIBLE","ENTRE_DEUX"], "limite": 50}' \
  'https://<hote-bo>/admin/mcp/qualification/index.php?action=leads_matches'

# scores : étape d'une demande et scores de ses candidats
curl -s -X POST -H "Authorization: Bearer $MCP_QUALIF_TOKEN" -H "X-Qualif-Token: $MCP_QUALIF_TOKEN" -H 'Content-Type: application/json' \
  -d '{"id_demande": 3802346}' \
  'https://<hote-bo>/admin/mcp/qualification/index.php?action=scores'
```

Verdicts : `DANS_CIBLE`, `ENTRE_DEUX`, `HORS_CIBLE`, `ECARTE`, `ERREUR`. Les ids sont des entiers > 0 (JSON, pas des chaînes).

Erreurs (`response = {"erreur", "message"}`, jamais de message MySQL brut, le détail va dans `error_log` avec le préfixe `[mcp-qualification]`) :

| http | erreur | quand |
|---|---|---|
| 401 | `non_autorise` | Bearer et `X-Qualif-Token` absents ou faux |
| 500 | `jeton_absent` | `no_read_access/mcp_qualification/jeton_bo.php` absent, ou `_MCP_QUALIF_TOKEN_` vide |
| 404 | `action_inconnue` | action hors des 3 lectures |
| 413 | `charge_trop_grande` | corps > 256 Ko |
| 400 | `json_invalide` | corps non objet JSON |
| 400 | `parametre_invalide` | id, version, verdict, limite, decalage ou archives invalide |
| 404 | `introuvable` | pas de fiche active / version inconnue / demande hors dispositif |
| 500 | `erreur_bdd` | erreur SQL (voir `error_log`) |

## 3. Configuration

- `no_read_access/mcp_qualification/jeton_bo.php` (dépôt manuel, comme hellodata) : `define('_MCP_QUALIF_TOKEN_', '<jeton>');`. Même valeur que `QUALIF_TOKEN` côté VM. Ne jamais le committer. En dev : `jeton_dev.php` à côté de `index.php`, jamais uploadé.
- `QUALIF_BASE_URL` (côté VM) : `https://<hote-bo>/admin/mcp/qualification`, sans `/index.php` ; le service ajoute `/index.php?action=<outil>`.
- Connexion BDD : `no_read_access/connexion_bdd_hellopro_data.php` (`$GLOBALS['LINK_MYSQLI_HELLOPRO_DATA']`), comme hellodata. Aucune inclusion de la vérification de session du BO.

## 4. Fichiers à uploader (FTP, vers `admin/mcp/qualification/`)

```
index.php  auth.php  reponse.php  bdd.php  commun.php
actions/cible.php  actions/leads_matches.php  actions/scores.php
```

**Ne PAS uploader `test/`** (tests et copies de fixtures de la classe, hors prod).
Prérequis : `fichiers_communs_bo_front/partenaires_externes/openclaw/OpenclawCible.php` et `OpenclawSignaux.php` présents sur l'hôte BO (à vérifier par SFTP avant l'upload).

## 5. Tests post-déploiement

1. Sans jeton : `curl -s -X POST '.../index.php?action=cible'` → `{"code":401,...,"erreur":"non_autorise"}`. Cette sonde est sûre : elle est rejetée avant tout effet.
2. Avec jeton, fournisseur connu : `action=cible` + `{"id_societe": <id>}` → `code 200`, `response.criteres` présent.
3. `action=leads_matches` sur le même fournisseur → `code 200`, `response.compte` et `response.total`.
4. `action=scores` avec une demande du dispositif → `code 200`, `response.systeme.etape`.
5. `{"id_societe": 0}` → 400 `parametre_invalide`. `action=qualifier` → 404 `action_inconnue`.
6. Vérifier que la connexion BDD fonctionne sans session (G7 : réponse 200 en 2, pas 500 `erreur_bdd`).

## 6. Rollback

Supprimer le dossier `admin/mcp/qualification/` du BO (ou supprimer `jeton_bo.php` : tout répond alors 500 `jeton_absent`).
Côté VM : arrêter `mcp-qualification-service` et supprimer la ligne serveur de la passerelle.

## 7. Tests locaux

```bash
cd site/admin/mcp/qualification
for f in test/*.test.php; do php "$f" || exit 1; done   # scripts PHP nus, sans composer
```

## Correctifs de mise en production (2026-12-11)

Constatés sur le BO prod, uploadés par FTP (MEP `mep-1797000821` et `mep-1797001325`) :

1. **Ecritel (PHP-FPM) ne transmet pas `Authorization` au PHP** (diagnostic : aucune clé `*AUTH*` dans `$_SERVER`, jeton chargé correct). `index.php` lit aussi `X-Qualif-Token` quand aucun Bearer n'arrive ; le wrapper envoie les deux en-têtes.
```diff
+// Ecritel (PHP-FPM) retire Authorization avant le PHP : le wrapper double le jeton dans X-Qualif-Token.
+if ($entete === null && !empty($_SERVER['HTTP_X_QUALIF_TOKEN']) && is_string($_SERVER['HTTP_X_QUALIF_TOKEN'])) {
+    $entete = 'Bearer ' . $_SERVER['HTTP_X_QUALIF_TOKEN'];
+}
```
2. **`bdd.php` incluait le fichier de connexion dans une fonction** : les `$LINK_*` restaient locaux, réponse 500 `erreur_bdd`. Il inclut désormais `include/connexion.php` au niveau fichier et passe `LINK_MYSQLI_ANNUAIRE_BO` à `OpenclawCible`.
```diff
+require_once($_SERVER['DOCUMENT_ROOT'] . 'include/connexion.php');
 function bdd_lien() {
-    require_once($_SERVER['DOCUMENT_ROOT'] . 'no_read_access/connexion_bdd_hellopro_data.php');
-    $lien = $GLOBALS['LINK_MYSQLI_HELLOPRO_DATA'];
+    return $GLOBALS['LINK_MYSQLI_ANNUAIRE_BO'];   // apres isset + mysqli_set_charset utf8mb4
```
Validé sur prod : `cible` et `leads_matches` répondent 200 avec données (id_societe 2820137).
