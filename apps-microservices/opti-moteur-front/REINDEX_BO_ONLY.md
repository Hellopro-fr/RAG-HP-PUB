# Typesense « BO seulement » : correctif de la synchro et nettoyage de `produits_prod` (2026-11-30)

Branche : `fix/typesense-bo-only-sync`. Registre d'origine côté Marketplace : A692 (collision d'ids), A725 (synchro inerte).

**Décision : nettoyage sur place de `produits_prod`, sans nouvelle collection.**

## Où tournent les briques (vérifié le 30/11/2026)

- **Typesense** tourne sur GKE. Il n'est pas joignable directement depuis la VM ni depuis Ecritel : on y accède par le service Python `opti-moteur-front`, déployé sur le même cluster. Adresse interne `http://10.0.1.240:8570`, publique `https://api.hellopro.eu/optimoteur-service` (voir `vm/RUNBOOK_INGESTION_GKE_2026-05-22.md`).
- **Le code en production correspond à `features/poc`** : les 20 routes publiées par `/openapi.json` et la réponse de `/sync/incremental` sont celles du code.
- **Le déploiement GKE passe par la branche `prod`** : workflow `.github/workflows/deploy-gke-opti-moteur-front.yml`, présent sur `prod` seulement. Un push sur `prod` qui touche `apps-microservices/opti-moteur-front/**` lance le job « Approbation production » (environnement GitHub `production`, relecteurs obligatoires). Après approbation viennent la construction de l'image, `kubectl set image`, le rollout, et un `rollout undo` en cas d'échec. Fusionner dans `features/poc` ne déploie rien. Le workflow conseille d'éviter d'approuver vers 19 h UTC.
- L'image contient tout le dossier du service, `vm/` compris (`COPY apps-microservices/opti-moteur-front .`). Les scripts `vm/` peuvent donc tourner dans le cluster, avec les variables d'environnement du pod.

## Pourquoi

Constats du 27 et du 30/11/2026, en production :

1. **Typesense est figé depuis le chargement de mai 2026** : la collection a été créée le 13/05 et remplie jusqu'au 22/05.
   - La synchro quotidienne ne prenait que les lignes Milvus avec `date_maj >= since`.
   - Or `date_maj` est vide sur **toutes** les lignes de `produits_3` : `MilvusProduitCrud.insert_produits()` (common-utils) le remet à `None` à chaque écriture, y compris lors d'une mise à jour (suppression puis réinsertion).
   - Résultat : `produits_prod` compte 2 030 095 documents, le même nombre le 25/11 et le 30/11. Environ 211 000 produits du site créés depuis fin mai n'y sont pas, et les produits modifiés y gardent leur version de mai.
2. **`produits_prod` contient les fiches scrapées** (`source == "SITEWEB"`).
   - Leurs `id_produit` recouvrent ceux du BO, et l'id document `{id_produit}_{chunk}` ne porte pas la source : une fiche scrapée peut écraser le produit BO de même id. Cas réel : l'id 501466 est une « Traverse adhésive » sur le site, mais Milvus n'a sous cet id qu'un nettoyeur haute pression scrapé.
   - Sur 20 vraies recherches, **60 % des candidats** que Typesense renvoie au site sont jetés, car ce ne sont pas des produits du site. Pour « nettoyeur haute pression », c'est 301 sur 313, et la page 2 n'affiche que 12 produits.

## Ce que change le code

| Fichier | Changement |
|---|---|
| `app/utils/milvus_filters.py` (nouveau) | Fonctions pures : combinaison de filtres, filtre de date (`date_ajout` ou `date_maj`), marge sur `since`, première image. |
| `app/services/sync_service.py` | Ne lit que le BO (`MILVUS_SOURCE_FILTER`). Repère les ajouts et les modifications par `date_ajout`, en reculant `since` de `SYNC_SINCE_MARGIN_HOURS`. Calcule les orphelins sur le BO seulement. Au-delà de `max_orphan_delete` orphelins, ne supprime rien et le signale (`ts_orphans_skipped`). |
| `app/router/sync.py` | Réponse enrichie : `since_effective_iso`, `ts_orphans_found`, `ts_orphans_skipped`. Paramètre facultatif `max_orphan_delete` (0 = compter sans supprimer). Ensuite : route `POST /sync/purge-scrapes` (étape 4), et routes longues en `def` pour ne plus geler le pod pendant la synchro. |
| `app/services/purge_service.py` (ajout) | Classement des documents Typesense (fiches scrapées seules, collisions, autres orphelins) ; suppression plafonnée et vérifiée ; réécriture des collisions depuis le BO ; rattrapage des produits BO absents de Typesense (étape `rattraper`, ajoutée ensuite). |
| `app/services/ingestion_service.py` | Ingestion par catégorie (`/ingest/...`) limitée au BO. `url_images` réduit au premier chemin : Milvus stocke parfois une liste, que le front collerait telle quelle dans l'URL. |
| `vm/*.py` (5 scripts) | `SOURCE_FILTER` (défaut `source == "BO"`), appliqué aussi à la phase « `id_produit in [...]` ». `ingest_full_milvus.py` ne pose plus de question (plantait sous `nohup`) et vérifie que la collection cible existe. |
| `site/script/rag/sync_typesense_daily.php` | Repart de la version de production. Affiche les nouveaux compteurs. L'objet du mail signale « ATTENTION … orphelins NON supprimés (plafond) ». La collection reste `produits_prod`. |

Nouveaux réglages (variables d'environnement du service, valeurs par défaut dans `app/core/credentials.py`) :

| Variable | Défaut | Rôle |
|---|---|---|
| `MILVUS_SOURCE_FILTER` | `source == "BO"` | Vide = ancien comportement (tout Milvus). |
| `SYNC_SINCE_MARGIN_HOURS` | `12` | Recul de `since` : les fuseaux du cron PHP et de l'écriture Milvus peuvent différer. L'upsert est idempotent. |
| `SYNC_MAX_ORPHAN_DELETE` | `50000` | Garde-fou de la purge quotidienne. |

## Effet du seul déploiement, avant le nettoyage

Dès la synchro de 20 h :

- les produits BO ajoutés ou modifiés depuis environ 36 h sont copiés. **Les nouveautés recommencent à entrer**, mais le retard accumulé depuis mai reste ;
- les documents de fiches scrapées ressortent comme orphelins (de l'ordre du million) : c'est au-dessus du plafond, donc **rien n'est supprimé**. Le mail du soir porte « ATTENTION … orphelins NON supprimés (plafond) » si le PHP est à jour (sinon, voir `ts_orphans_skipped` dans le corps du mail). C'est attendu jusqu'à l'étape 4.

## Procédure (sur place, collection `produits_prod`)

Rôles : relecteur habilité de l'environnement `production` pour approuver le déploiement ; DevOps pour la sauvegarde Typesense et l'exécution dans le cluster ; développeur front pour l'upload FTP du PHP (après sauvegarde du fichier en place).

`$API_INT` = `http://10.0.1.240:8570` (depuis la VM) ; `$API` = `https://api.hellopro.eu/optimoteur-service`. Les jetons ne sont pas recopiés ici.

0. **Sauvegarde de Typesense (retour arrière).** Le nettoyage modifie la collection servie. C'est la seule voie de retour : prendre un instantané avant l'étape 3, soit `POST /operations/snapshot?snapshot_path=...` sur Typesense, soit un instantané du disque persistant du pod.
1. **Déployer le service** : fusionner la PR vers `prod`, puis approuver le job « Approbation production » du workflow `deploy-gke-opti-moteur-front`. Aucun changement d'environnement. Ce déploiement seul est sans risque pour les données, grâce au plafond des orphelins.
2. **Uploader `site/script/rag/sync_typesense_daily.php`** dans `/script/rag/` sur Ecritel. Facultatif mais conseillé (alerte dans l'objet du mail) ; l'ordre avec l'étape 1 est indifférent.
3. **Recharger tous les produits BO dans `produits_prod`** (upsert : les documents écrasés par une fiche scrapée retrouvent le contenu BO, et les ~211 000 produits manquants entrent). Le site continue d'être servi pendant ce temps.
   - **Recommandé**, dans le cluster (Job ponctuel avec la même image, ou `kubectl exec` dans un pod `opti-moteur-front` ; un `rollout` en cours de route l'interromprait, mais une relance reprend sans dommage) :
     ```bash
     cd /app/vm
     export MILVUS_HOST="$ZILLIZ_URI" MILVUS_PORT="$ZILLIZ_PORT" \
            MILVUS_USER="$ZILLIZ_USER" MILVUS_PASSWORD="$ZILLIZ_PASSWORD" \
            TS_HOST="$TYPESENSE_HOST" TS_PORT="$TYPESENSE_PORT" \
            TS_API_KEY="$TYPESENSE_API_KEY" TS_COLLECTION="produits_prod"
     nohup python3 -u ingest_full_milvus.py > /tmp/ingest_bo.log 2>&1 &
     ```
     Le script parcourt tout Milvus sans plafond par catégorie (2 à 4 h). Il appelle Typesense en `http://` : si `TYPESENSE_PROTOCOL` n'est pas `http` dans le pod, l'adapter avant.
   - **Sans accès au cluster**, depuis la VM : `vm/migrate_to_gke.sh` (routes `/ingest/categories/batch`, désormais limitées au BO). Limite : 16 384 lignes Milvus par catégorie ; au-delà, la catégorie est tronquée (3 catégories l'étaient le 22/05).
   - **Depuis Ecritel, sans accès au cluster** : étape `rattraper` de `POST /sync/purge-scrapes` (voir l'étape 4, point 4). Elle écrit la version BO des produits dont un document manque dans Typesense ; avec `"perimetre": "tous"`, elle réécrit tous les produits BO, comme le script ci-dessus.
4. **Compter, puis supprimer les documents qui ne sont pas des produits BO** (fiches scrapées, morceaux en surplus des collisions, produits BO supprimés).
   - **Depuis Ecritel, sans accès au cluster (route `POST /sync/purge-scrapes`, ajoutée après la première version de cette procédure)**. Un outil en ligne de commande, hors dépôt, enchaîne les appels par lots, avec le jeton du cron quotidien :
     1. `compter` : rien ne change. Donne les documents de fiches scrapées à supprimer (id présent en `SITEWEB`, absent du BO), les collisions (id présent dans les deux), les autres orphelins et les produits BO absents.
     2. `supprimer`, avec `plafond` = le comptage + 5 % : supprime par lots de 100 000 documents. Les autres orphelins restent à la synchro quotidienne. Refus (409, rien de supprimé) si le nombre dépasse le plafond, ou si la lecture des produits BO dans Milvus n'atteint pas 99,5 % de son `count(*)`.
     3. `reecrire` : réécrit la version BO des documents en collision, par lots de 20 000 produits, avec reprise par `apres_id`. Cette étape remplace l'étape 3 pour le contenu scrapé, mais **pas pour le retard** (produits BO absents ou modifiés depuis mai).
     4. `rattraper` : écrit (upsert) la version BO des produits dont au moins un document BO de Milvus manque dans Typesense, par lots de produits, avec reprise par `apres_id`. Ne supprime rien. Avec `"perimetre": "tous"`, réécrit tous les produits BO, ce qui remet aussi à jour ceux modifiés sans avoir été resynchronisés : c'est alors l'équivalent de l'étape 3. Avant de lancer, `compter` avec `"echantillon": 200` renvoie 200 `id_produit` absents tirés au hasard (`exemples_bo_absents`) : vérifier dans la base du site qu'ils sont bien en ligne, sinon le rattrapage ajouterait des produits que le site écarte ensuite. Après le rattrapage, régénérer l'IDF (étape 6).
     Chaque appel recalcule tout (quelques minutes) et traite au plus `lot` éléments ; tout est rejouable. Éviter de lancer vers 20 h (synchro quotidienne).
   - Variante par `/sync/incremental`, pour compter sans suppression, depuis la VM :
     `curl --max-time 3600 -X POST "$API_INT/sync/incremental" -H "X-Sync-Token: …" -H "Content-Type: application/json" -d '{"delete_orphans": true, "max_orphan_delete": 0}'`
     puis lire `ts_orphans_found` (attendu : de l'ordre du million) et vérifier que `ts_docs_before - ts_orphans_found` est proche du nombre de morceaux annoncé à la fin du journal de l'étape 3 (`[DONE] N chunks ingeres`) ;
   - suppression : le même appel avec `"max_orphan_delete": <ts_orphans_found + 5 %>`. La durée peut atteindre l'heure (environ 10 000 lots de 100 ids), d'où l'appel interne avec un long délai. Autre voie, dans le cluster : `DRY_RUN=1 python3 vm/delete_orphans.py`, puis sans `DRY_RUN`, avec les mêmes variables qu'à l'étape 3.
5. **Contrôles**, par `POST $API/search/text` avec `"top_k": 50` :
   - `GET $API/sync/health` : le nombre de documents a baissé de l'ordre de `ts_orphans_found` ;
   - « barriere infrarouge IR5000 » renvoie l'id 3130 (Autochim) ;
   - « compresseur air respirable SMART 330 bars » ne renvoie **pas** l'id 3130 (c'est une fiche scrapée de même id) ;
   - « Container 20 pieds dry openside » ne renvoie **pas** l'id 65109 (fiche scrapée CAPSA) ;
   - « Remorque sanitaire 1 WC femme 1 WC homme electrique solaire ECO-FLEURIE » renvoie l'id 19840158 (produit créé le 30/11) ;
   - sur le site, `https://www.hellopro.fr/moteur_recherche/search_ajax.php?mot_cles=nettoyeur%20haute%20pression&page=2&typesense=1` : le rapport `nb_filtered_bdd` / `nb_api` s'effondre (301 sur 313 avant) et la page approche 40 produits.
6. **Régénérer l'IDF** (le vocabulaire change sans le million de fiches scrapées) : `POST $API/admin/compute-idf`, puis `reload-idf` 5 fois (voir `CLAUDE.md`, « Regeneration IDF »). Les synonymes et les marques ne bougent pas (même collection) ; un `rollout restart` rafraîchit le cache des marques.
7. **Le lendemain** : le mail de 20 h ne porte plus « ATTENTION », et `ts_orphans_found` reste de l'ordre des suppressions de la journée.

**Retour arrière** : restaurer l'instantané de l'étape 0. Le code seul (étape 1) peut aussi revenir à l'image précédente sans toucher aux données.

## Hors périmètre, à traiter à part

- **`date_maj` remis à `None` par common-utils** (`MilvusProduitCrud.insert_produits`, l. 251) : la correction touche une librairie partagée par d'autres services. La synchro lit aussi `date_maj`, et en tiendra compte le jour où il sera renseigné.
- **Produits du site absents de Milvus** (9 sur 24 dans un échantillon du 30/11) : ils ne peuvent pas entrer dans Typesense.
- **`url_images` n'est pas chargé par `vm/ingest_full_milvus.py`**, comme dans l'index actuel : les vignettes viennent de la base. Seuls les documents écrits par la synchro ou par `/ingest/...` le portent.
