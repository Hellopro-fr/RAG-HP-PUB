# QC-caracterisation

QC pipeline step 7 (final) -- generates product characterizations via LLM for a given category.

## Tech Stack

- Python 3.10, asyncio
- RabbitMQ (aio_pika) -- async consumer/publisher
- gRPC (grpcio, protobuf) via shared `grpc-stubs`
- LLM: **DeepSeek v4-pro** via client OpenAI-compatible (`DEEPSEEK_MODEL = "deepseek-v4-pro"`,
  `caracterisation_produit.py`). `google-genai` et `openai` sont installés mais ce chemin-là
  n'est plus utilisé pour la caractérisation — mesuré sur 30 jours : 46 707 appels DeepSeek
  (`type_ia=2`, `id_process=30`), zéro appel Gemini depuis ce service.
- LLM (caractérisation produit BO, étape 15) : **Claude Haiku 5.5** via Message Batches
  (`anthropic==0.116.0`, `caracterisation_produit_batch.py`) — voir la section dédiée.
- Pydantic Settings, tenacity (retry), requests

## Build / Run

- **Docker-only build** (context = repo root):
  ```
  docker build -f apps-microservices/QC-caracterisation/Dockerfile .
  ```
- Entrypoint: `python main.py` (RabbitMQ consumer, no HTTP server)
- Shared libs installed at build: `libs/common-utils`, `libs/grpc-stubs`
- Protos compiled at build from `protos/`

## Folder Structure

```
QC-caracterisation/
  main.py                          # asyncio entrypoint
  Dockerfile
  requirements.txt
  app/
    core/
      caracterisation_produit.py   # business logic (CaracterisationProduitGenerator)
      caracterisation_produit_batch.py  # caractérisation BO par lots Claude (étape 15)
      api_client.py                # HelloPro API client
      credentials.py               # pydantic-settings config
      ConnexionManager.py
      utils.py
    messaging/
      consumer.py                  # listens on qc.step7.start
      consumer_bo.py               # listens on qc.caracterisation_bo.start
      consumer_batch_bo.py         # listens on qc.caracterisation_batch_bo.start + .suivi (lots Claude)
      publisher.py                 # publishes to qc.complete
    schemas/
      question_caracteristique.py  # RequestProcessus model
```

## Messaging

| Direction | Exchange              | Routing Key                        | Queue                              |
|-----------|-----------------------|------------------------------------|------------------------------------|
| Consumes  | qc_pipeline_exchange  | qc.step7.start                     | qc_caracterisation_queue           |
| Consumes  | qc_pipeline_exchange  | qc.caracterisation_bo.start        | qc_caracterisation_bo_queue        |
| Consumes  | qc_pipeline_exchange  | qc.caracterisation_batch_bo.start  | qc_caracterisation_batch_bo_queue  |
| Consumes  | qc_pipeline_exchange  | qc.caracterisation_batch_bo.suivi  | qc_caracterisation_batch_bo_suivi_queue |
| Publishes | (default)             | --                                 | qc_caracterisation_batch_bo_suivi_attente |
| Publishes | qc_pipeline_exchange  | qc.complete                        | --                                 |

- Retry: `qc_retry_exchange` / `<queue>_retry` (TTL 30s)
- DLQ: `qc_dead_letter_exchange` / `<queue>_dlq`
- Max retries: 3, concurrency controlled via `settings.MAX_CONCURRENCY` (consumer batch :
  `CLAUDE_BATCH_PREFETCH` catégories, 2 suivis à la fois)
- La file batch n'a de consumer que si `CLAUDE_BATCH_ENABLED` est vrai et `ANTHROPIC_API_KEY`
  renseignée (`main.py`).
- `qc_caracterisation_batch_bo_suivi_attente` n'a pas de consumer : chaque message y expire après
  son délai (`expiration`), puis revient par dead-letter dans la file de suivi.

## Fenêtre tarifaire DeepSeek (heures creuses)

DeepSeek facture les heures pleines **au double** depuis le 16-08-2026, avec des bornes
fixées **en UTC** : `01:00-04:00` et `06:00-10:00`. Les deux consumers DeepSeek (step 7 et
BO) **se détachent de leur file** pendant ces fenêtres, puis reprennent. Le consumer des lots
Claude (`consumer_batch_bo.py`) n'a pas cette garde : le tarif des lots ne dépend pas de l'heure.

Le module vit dans **`libs/common-utils/src/common_utils/autres/fenetre_tarifaire.py`**
depuis le 20-08-2026 : il était local à ce service (`app/core/`), et trois autres en ont
désormais besoin (QC-fabricant-reference, template-llm-service,
nettoyage-bruit-ocr-service). Il est sous `autres/` — namespace package sans
`__init__.py` et sans dépendance hors stdlib — parce qu'il est importé **à l'import du
consumer** : sous `rabbitmq/` ou `concurrency/`, l'`__init__` tirerait
`prometheus_client`/`redis`, que nettoyage-bruit-ocr-service n'installe pas, et le
conteneur mourrait au démarrage en boucle. Même leçon que `autres/graceful.py`
(commit `f74c83fc`).

La boucle est isolée dans **`Consumer.consommer_avec_garde(queue, sur_message)`** — pas
par goût de l'abstraction, mais parce que le test d'intégration en gardait une *copie* et
pouvait donc rester vert alors que le code livré avait changé. Il appelle maintenant cette
méthode.

Pourquoi se détacher plutôt que refuser les messages — les deux autres approches sont
des pièges mesurés sur ce service :

- un `nack` enverrait le message en **DLQ en 90 s** (`RETRY_TTL_MS` 30 s x `MAX_RETRIES` 3) ;
- le garder non-acké heurterait **`x-consumer-timeout` = 7 200 000 ms (2 h)**, alors qu'une
  fenêtre pleine dure 3 à 4 h.

Détaché, le consumer laisse les messages en `READY`. Vérifié sur le broker le 18-08-2026 :
aucune policy (`policy` et `operator_policy` à `null`, `effective_policy_definition` vide),
et les files sont `durable=true` / `auto_delete=false` — donc rien n'expire et rien ne
disparaît pendant la suspension. **Si une policy `message-ttl` ou `expires` était ajoutée
un jour sur ces files, cette garde deviendrait destructrice** : le vérifier avant.

Vérifié sur **aio_pika 9.6.2**, la version réellement déployée sur la VM (relevée le
18-08-2026 ; `requirements.txt` ne dit que `>=9.0.0`). Le `QueueIterator._on_close` de
cette version est identique à celui de 10.0.1 : `basic_cancel` puis
`nack(requeue=True, multiple=False)` sur tout le buffer de prefetch. L'horloge de la VM
a été relevée juste à la seconde le même jour.

Le message déjà sorti de l'itérateur au moment de la bascule est remis en file par un
`nack(requeue=True)` explicite (pas de dead-letter, pas de `x-death`, donc le compteur de
retry n'est pas touché). Ceux encore dans le buffer de prefetch le sont par la sortie du
`async with`, qui fait `basic_cancel` puis `nack(requeue=True)`.

Effet réel, remesuré le 20-08-2026 — **le chiffre annoncé ici auparavant (131,76 USD/mois)
était faux** : il reposait sur un total de 30 jours dominé par une **campagne ponctuelle**.
Découpage par semaine du process 30 :

| Semaine | Appels | Coût | dont heures pleines |
|---|---|---|---|
| **3 → 9 août** | **44 671** | **372,15 $** | 68,55 $ |
| 10 → 16 août | 534 | 5,80 $ | **0** |
| 17 → 19 août | 106 | 1,94 $ | **0** |

**95,5 % du volume tient dans une seule semaine**, et depuis le 10 août ce service ne fait
plus **aucun** appel en heures pleines. Sur 30 jours : 391,13 $ dont 69,74 $ au tarif
double, soit **34,87 USD/mois** récupérables — mais **0 en régime de croisière**.

La garde n'est donc pas une économie récurrente sur ce service : c'est une **assurance**,
qui aurait rendu 34 $ sur la seule semaine du 3-9 août et qui se rentabilisera à la
prochaine campagne de caractérisation. Contrepartie assumée : ces caractérisations sont
décalées de 3 à 4 h.

### Surcharger la grille horaire

La variable d'environnement **`DEEPSEEK_FENETRES_PLEINES`** remplace la grille, au format
`"1-4,6-10"` (heure de début incluse, heure de fin exclue, en UTC). Absente, la grille
DeepSeek s'applique. Une valeur illisible est **ignorée avec un avertissement** — jamais
une exception, sinon le conteneur mourrait à l'import et `restart: unless-stopped` le
relancerait en boucle. Toute surcharge active est signalée en `WARNING` au démarrage.

Deux usages : ajuster sans rebuild si DeepSeek change ses horaires, et forcer une fenêtre
courte pour **tester la garde contre un vrai broker** sans attendre 1 h du matin.

    DEEPSEEK_FENETRES_PLEINES=0-24   # tout est heure pleine : la garde suspend en permanence

### Tests

Les deux affirmations qui figuraient ici — « la boucle n'est pas couverte par les tests »
et « `aio_pika` n'est pas installable dans l'environnement de test local » — **étaient
fausses** ; corrigées le 20-08-2026.

| Quoi | Où | Comment le lancer |
|---|---|---|
| Bornes de la fenêtre, surcharge, innocuité de l'import (13 tests) | `libs/common-utils/tests/test_fenetre_tarifaire.py` | `PYTHONPATH=libs/common-utils/src pytest libs/common-utils/tests/test_fenetre_tarifaire.py -q` |
| Câblage : le consumer utilise-t-il la **vraie** garde ou un `MagicMock` ? (3 tests) | `tests/test_garde_fenetre_cablage.py` | `PYTHONPATH=. pytest tests/ -q` |
| Boucle réelle contre un **vrai** broker : rien perdu, rien en DLQ, aucun doublon | `tests/test_integration_garde_broker.py` | `RABBITMQ_URL_TEST=amqp://guest:guest@localhost:5672/ PYTHONPATH=. pytest tests/ -k integration -s` |

`aio-pika==9.6.2` s'installe sans difficulté dans un venv local, et un RabbitMQ jetable
(WSL, image Docker) suffit pour l'intégration. Validé le 20-08-2026 contre RabbitMQ 3.12.1 :
30 messages publiés, 14 traités, **16 en attente pendant la fenêtre**, 30/30 au retour,
0 en DLQ, 0 doublon.

Deux garde-fous à ne pas retirer :

- **anti-faux-vert** : le test d'intégration **échoue** si aucun message n'attendait
  pendant la fenêtre. Vécu deux fois — le 18-08 parce que le traitement était instantané,
  le 20-08 parce que le passage à un traitement concurrent vidait la file avant la
  bascule. Les deux fois, le test aurait affiché vert sans avoir rien suspendu ;
- **anti-faux-objet** : `tests/test_garde_fenetre_cablage.py` échoue si `common_utils` est
  stubbé. Un `MagicMock` est vrai en contexte booléen, donc une garde stubbée se croirait
  en heure pleine à toute heure et tous les tests de la boucle passeraient sur du vide.

## Caractérisation produit BO par lots Claude (étape 15)

L'étape PSI 15 (caractérisation produit BO) passe par **Claude Haiku 5.5** en Message Batches
(-50 %), effort `medium`, prompt 100. Elle écrit comme le chemin DeepSeek : `caracterisation/produit_bo/save`,
PSI de l'étape 15, mails de fin. Le chemin DeepSeek (`consumer_bo.py`) reste en place mais ne
reçoit plus rien depuis la MEP BO `ticket_caracterisation_bo_lots_haiku_Hosana_BO`, qui publie
l'étape 15 vers `qc.caracterisation_batch_bo.start` et renomme le champ API des manifestes en
`produit_bo_batch` (ce service se déploie avant cette MEP). Le code de la phase de test (demi-jeu,
10 produits figés, résultats en JSON sur le BO) reste en commentaire, marqué `# phase de test`.

- **Entrée** : cron BO de l'étape 15, ou api-ingestion (service `caracterisation_batch_bo`) ->
  routing key `qc.caracterisation_batch_bo.start`. Le consumer lit `id_categorie` et `is_reset`.
- **Préparation** (`CaracterisationProduitBatch._preparer`) : `category/info/get`,
  `utils.get_prompt("100")`, PSI de l'étape 15 (`process/get`, `source: bo`). `can_start` faux :
  exception, puis DLQ et mail d'erreur (nouvel essai seulement sur une erreur passagère).
  `is_reset` : `process/reset`, `done[]` vidé. Puis jeu complet (`_charger_jeu`) et
  `caracterisation/produits_bo/get` ; les produits déjà dans `done[]` sont écartés. Aucun produit
  à caractériser : message acquitté.
- **Requête par produit** : le prompt de DeepSeek (`_construire_prompt`), sans message système
  ni `temperature` ; `output_config.effort`, réflexion adaptative par défaut ;
  `custom_id = c{id_categorie}_p{id_produit}`.
- **Fichiers de lot** (`repartir`) : une catégorie qui tient dans `CLAUDE_BATCH_MAX_REQUESTS`
  reste dans un seul lot : si elle ferait déborder le fichier ouvert, celui-ci part d'abord. Une
  catégorie plus grande remplit le fichier au maximum et le reste ouvre le suivant. Dès
  `CLAUDE_BATCH_MIN_REQUESTS` le fichier part ; sinon il part après `CLAUDE_BATCH_IDLE_SECONDS`
  sans ajout. Au plus `CLAUDE_BATCH_MAX_IN_FLIGHT` lots en cours chez Anthropic, comptés sur les
  manifestes `envoye` du BO (`manifest_list`), tous pods confondus : un lot de plus par pod est
  possible quand plusieurs pods créent au même instant.
- **Envoi** (`_envoyer`) : création du lot -> inscription dans le PSI de ses catégories
  (`_marquer_envoyes` : `lots[]`, `envoi_termine`, statut 0) -> publication du suivi ->
  acquittement. Cet ordre parce qu'un suivi lu avant l'inscription verrait une catégorie sans ce
  lot, et qu'un message acquitté avant le suivi ne serait pas relivré si le pod s'arrête entre les
  deux. `_maj_psi` relit le PSI puis le réécrit (garde `done[]` / `lots[]` écrits par un autre
  lot) ; deux lots de la même catégorie au même instant peuvent encore s'écraser (accepté).
- **Acquittement** : le message d'une catégorie est acquitté quand tous ses produits sont partis
  (lot créé, inscrit dans le PSI, suivi publié). Échec de création : retry 30 s x3 puis DLQ et mail. Création jamais rejouée par le
  SDK (`max_retries=0`) ; toute erreur de création, même réseau ou 5xx, compte comme un échec
  (un lot créé quand même est payé en double, aucune catégorie n'est perdue). Un message relivré
  pour une catégorie en attente, ou partie depuis moins de 30 min sur le même pod, ne relance pas
  de tirage. `x-consumer-timeout` de la file : 25 h (un message peut attendre la fin d'un lot en
  cours avant d'avoir une place).
- **Suivi** : chaque lot créé publie un message de suivi (manifeste + avancement) dans la file
  d'attente ; il revient dans `qc_caracterisation_batch_bo_suivi_queue` après
  `CLAUDE_BATCH_POLL_SECONDS`, où n'importe quel pod le traite, puis le republie tant que le lot
  n'est pas fini. Rien n'est gardé en mémoire : plusieurs pods peuvent tourner ensemble, un pod
  arrêté ne perd aucun lot. 20 erreurs de suivi de suite : `echec_suivi` (`clore_en_echec`).
- **Manifeste** sur le BO (`caracterisation/produit_bo_batch/manifest_save` ; lectures
  `manifest_list`, `manifest_get`), écrit AVANT la création : `preparation` -> `envoye` -> `fini`
  (lot terminé chez Anthropic, hors plafond) -> `termine`, ou `echec_creation`,
  `echec_enregistrement`, `echec_suivi`, `suivi_non_publie` (lot créé dont le suivi n'a pas pu
  être publié : résultats à récupérer à la main). Bilan de chaque catégorie dans `fin_categories`.
- **Résultats** (`_traiter_resultats`) : produit `ok` (`_analyser_reponse` + `_post_traiter`) ->
  `caracterisation/produit_bo/save` (liste vide = produit sans caractéristique, comme DeepSeek),
  puis ajouté au `done[]` du PSI ; réponse `False` du BO : `enregistrement_refuse`. Autres statuts
  (`coupee`, `refus`, `expiree`, `erreur`, `absent`, `json_illisible` — dont NaN / Infinity —,
  `reponse_non_liste`, `erreur_post_traitement`) : rien d'enregistré, le produit est repris au cron
  suivant. Chaque requête facturée passe au suivi LLM (`_suivre_cout` : `type_ia` 4, process 30,
  `is_batch: 1` = tarif par lots). Le bilan de la catégorie est écrit sur le BO avant
  `_fin_categorie`. Catégorie dont le jeu est indisponible : retentée au suivi suivant, 10 fois au
  plus (puis `echec_enregistrement`).
- **Fin de catégorie** (`_fin_categorie`) : rien tant que `envoi_termine` est faux. Sinon, lots de
  la catégorie = `lots[]` du PSI + lot courant ; tant que l'un d'eux est en cours sans bilan pour
  elle, rien. Puis aucune anomalie -> mail de succès (PSI 1) ; au moins une -> mail d'erreur
  (PSI 2) avec les statuts. Lot clos en erreur (`echec_enregistrement`, `echec_suivi`,
  `suivi_non_publie`) : ses catégories pas encore conclues passent par la même fin, en erreur.
- **Mails** : `caracterisation/mail/error` (PSI 2, catégorie relancée par le cron suivant),
  message préfixé `[Lot Haiku]` ; `caracterisation/mail/success` (PSI 1, récap quotidien).

Réglages (`credentials.py`) : `CLAUDE_BATCH_ENABLED=true`,
`ANTHROPIC_API_KEY=""` (env, posée par DevSecOps), `CLAUDE_BATCH_MODEL=claude-haiku-5-5`,
`CLAUDE_BATCH_EFFORT=medium`, `CLAUDE_BATCH_MAX_TOKENS=24000`, `CLAUDE_BATCH_MIN_REQUESTS=500`,
`CLAUDE_BATCH_MAX_REQUESTS=1000`, `CLAUDE_BATCH_MAX_IN_FLIGHT=10`,
`CLAUDE_BATCH_IDLE_SECONDS=120`, `CLAUDE_BATCH_POLL_SECONDS=60`, `CLAUDE_BATCH_CACHE_TTL=""`,
`CLAUDE_BATCH_PREFETCH=100` (au moins 2 x MIN / 10). Valeurs du test (50 / 100 / 10) en
commentaire. Une variable d'environnement `CLAUDE_BATCH_*` posée dans GKE remplace ces valeurs.

## Dependencies on Other Services

- **Upstream**: QC-equivalence (step 6) publishes to `qc.step7.start`
- **HelloPro API**: REST calls via `HelloProAPIClient`
- **Anthropic API** (Message Batches) : consumer batch seulement, clé `ANTHROPIC_API_KEY`
- **RabbitMQ**: required infrastructure
- **common-utils**: DLQPropertiesAsync, shared utilities

## Conventions

- Category-level deduplication via in-memory lock (per-replica only)
- Tracking files generated per run for observability
