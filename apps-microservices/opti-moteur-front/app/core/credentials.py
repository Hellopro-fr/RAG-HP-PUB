"""
Settings du microservice opti-moteur-front.
Conventions alignees avec les autres services RAG-HP-PUB (ZILLIZ_*, .env file).
"""
from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # --- Milvus (credentials communs au repo) ---
    ZILLIZ_URI: str
    ZILLIZ_PORT: str = "19530"
    ZILLIZ_USER: str
    ZILLIZ_PASSWORD: str
    MILVUS_COLLECTION: str = "produits_3"

    # --- Typesense ---
    TYPESENSE_HOST: str = "localhost"
    TYPESENSE_PORT: str = "8108"
    TYPESENSE_PROTOCOL: str = "http"
    # Obligatoire, sans valeur par defaut : variable d'environnement (ou .env en local).
    TYPESENSE_API_KEY: str
    TYPESENSE_COLLECTION: str = "produits_prod"
    TYPESENSE_CONNECTION_TIMEOUT: int = 60

    # --- Alimentation Milvus -> Typesense (sync + ingestion) ---
    # produits_3 contient aussi les fiches scrapees (source == "SITEWEB") dont les
    # id_produit recouvrent ceux du BO : Typesense n'indexe que le BO.
    # Vide = aucun filtre (comportement d'avant le 2026-11-30).
    MILVUS_SOURCE_FILTER: str = 'source == "BO"'
    # Fiches scrapees : seule la purge (/sync/purge-scrapes) les lit, pour les
    # retirer de Typesense.
    MILVUS_SCRAPED_FILTER: str = 'source == "SITEWEB"'
    # Marge (heures) retranchee a `since` : date_ajout est ecrit a l'heure du
    # service qui alimente Milvus, `since` arrive du cron PHP Ecritel. L'upsert
    # est idempotent, le recouvrement est sans effet.
    SYNC_SINCE_MARGIN_HOURS: float = 12
    # Garde-fou : au-dela de ce nombre d'orphelins, la sync ne supprime rien et
    # le signale (lecture Milvus partielle, changement de filtre, grosse purge
    # a faire volontairement avec vm/delete_orphans.py).
    SYNC_MAX_ORPHAN_DELETE: int = 50000

    # --- OpenSearch (optionnel, pour benchmark) ---
    OPENSEARCH_URL: str = "http://localhost:9200"
    OPENSEARCH_INDEX: str = "produits_hellopro_cam"

    # --- Embedding ---
    EMBEDDING_DIMENSION: int = 1024

    # --- Recherche : parametres HNSW ---
    HNSW_EF_SEARCH: int = 128

    # --- Re-rank Python : poids ---
    RERANK_W_VECTOR: float = 0.55
    RERANK_W_BM25: float = 0.10
    RERANK_W_NAME: float = 0.25
    RERANK_W_CAT: float = 0.10

    # --- Detection categorie ---
    # Threshold bas (0.30) car la validation est deja stricte via le
    # prefix-match sur les tokens (is_prefix_match dans utils/text.py).
    # Confidence < 0.30 = query vraiment ambigue, on laisse filter_by=null.
    CAT_FILTER_THRESHOLD: float = 0.30
    CAT_FILTER_TOP_N: int = 3
    CAT_PREFIX_LOOKAHEAD: int = 2

    # --- Search ---
    CANDIDATES_TOP_K: int = 50
    DEFAULT_TOP_K: int = 10

    # --- Service ---
    SERVICE_PORT: int = 8570

    # --- Jetons d'en-tete (obligatoires, sans valeur par defaut) ---
    # Variables d'environnement du deploiement (ou .env en local) ; le service
    # refuse de demarrer si l'une manque ou fait moins de 16 caracteres.
    # ADMIN_TOKEN : en-tete X-Admin-Token des routes /admin et /ingest.
    # SYNC_TOKEN  : en-tete X-Sync-Token des routes /sync (cron Ecritel).
    ADMIN_TOKEN: str = Field(..., min_length=16)
    SYNC_TOKEN: str = Field(..., min_length=16)

    # --- Persistance IDF via GCS (alternative au PVC ReadWriteMany) ---
    # Si defini, le service upload/download idf_nom_produit.json vers/depuis
    # ce bucket. Le SA Kubernetes du pod doit avoir le role
    # `roles/storage.objectAdmin` sur ce bucket (Workload Identity).
    # Vide -> pas de persistance GCS, fallback fichier local du pod.
    GCS_IDF_BUCKET: str = ""
    GCS_IDF_OBJECT: str = "idf_nom_produit.json"

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
