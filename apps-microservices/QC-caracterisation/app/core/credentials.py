from pydantic_settings import BaseSettings
from functools import lru_cache
from typing import Optional


class Settings(BaseSettings):
    """Configuration pour QC-caracterisation (utilise DeepSeek)"""
    
    # RabbitMQ
    RABBITMQ_URL: str = "amqp://user:password@localhost:5672/"
    MAX_CONCURRENCY: int = 10  # Nombre de messages traités en parallèle
    
    # Batching configuration
    BATCH_SIZE: int = 10  # Nombre maximum de messages par batch
    BATCH_TIMEOUT_SECONDS: float = 10.0  # Délai d'attente max pour collecter les messages
    
    # LLM - DeepSeek (utilisé par ce service)
    DEEPSEEK_API_KEY: str
    DEEPSEEK_MODEL_NAME: str = "deepseek-v4-pro"
    DEEPSEEK_API_URL: str = "https://api.deepseek.com/v1"
    
    # API HelloPro
    HP_TOKEN: str

    # LLM - Claude : caractérisation produit BO par lots (Message Batches), étape 15 en production.
    # Le 3e consumer (file qc_caracterisation_batch_bo_queue) ne démarre que si
    # CLAUDE_BATCH_ENABLED est vrai ET ANTHROPIC_API_KEY renseignée (main.py).
    CLAUDE_BATCH_ENABLED: bool = True
    ANTHROPIC_API_KEY: str = ""
    CLAUDE_BATCH_MODEL: str = "claude-haiku-5-5"
    CLAUDE_BATCH_EFFORT: str = "medium"
    CLAUDE_BATCH_MAX_TOKENS: int = 24000
    # CLAUDE_BATCH_MIN_REQUESTS: int = 50  # phase de test
    # CLAUDE_BATCH_MAX_REQUESTS: int = 100  # phase de test
    CLAUDE_BATCH_MIN_REQUESTS: int = 500
    CLAUDE_BATCH_MAX_REQUESTS: int = 1000  # une catégorie qui tient dans un lot n'est pas coupée (repartir)
    CLAUDE_BATCH_MAX_IN_FLIGHT: int = 10  # lots en cours chez Anthropic, tous pods confondus (+1 possible par pod)
    CLAUDE_BATCH_IDLE_SECONDS: float = 120.0  # fichier ouvert envoyé après ce délai sans ajout
    CLAUDE_BATCH_POLL_SECONDS: float = 60.0  # délai entre deux vérifications d'un lot (file de suivi)
    CLAUDE_BATCH_CACHE_TTL: str = ""  # "" = pas de cache ; "5m" ou "1h"
    # Catégories confiées d'avance à un pod (messages non acquittés) : au moins
    # 2 x MIN_REQUESTS / 10 (10 produits par catégorie au tirage test), pour remplir un fichier
    # pendant qu'un autre attend sa place. 100 avec 500 / 1000.
    # CLAUDE_BATCH_PREFETCH: int = 10  # phase de test
    CLAUDE_BATCH_PREFETCH: int = 100

    class Config:
        env_file = ".env"
        case_sensitive = True


@lru_cache()
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
