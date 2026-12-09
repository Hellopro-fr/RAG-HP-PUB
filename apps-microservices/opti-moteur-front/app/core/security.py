"""Controle des jetons d'en-tete (X-Admin-Token, X-Sync-Token).

Les valeurs attendues viennent uniquement de l'environnement (voir
app/core/credentials.py) : aucune valeur par defaut dans le code.
"""
import hmac
from typing import Optional

from fastapi import Header, HTTPException

from app.core.credentials import settings


def jeton_valide(recu: Optional[str], attendu: str) -> bool:
    """Comparaison en temps constant ; un jeton vide n'est jamais valide."""
    if not recu or not attendu:
        return False
    return hmac.compare_digest(recu.encode("utf-8"), attendu.encode("utf-8"))


def require_admin_token(
    x_admin_token: Optional[str] = Header(None, description="Jeton d'administration"),
) -> None:
    """Dependance FastAPI des routes /admin et /ingest : 403 sans X-Admin-Token valide."""
    if not jeton_valide(x_admin_token, settings.ADMIN_TOKEN):
        raise HTTPException(status_code=403, detail="Missing or invalid X-Admin-Token header")


def check_sync_token(x_sync_token: Optional[str]) -> None:
    """Controle du X-Sync-Token des routes /sync : 403 si absent ou invalide."""
    if not jeton_valide(x_sync_token, settings.SYNC_TOKEN):
        raise HTTPException(status_code=403, detail="Invalid or missing X-Sync-Token header")
