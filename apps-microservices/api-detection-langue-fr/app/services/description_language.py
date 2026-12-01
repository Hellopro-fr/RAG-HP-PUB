"""Langue de la description produit : premier bloc de texte long après le premier <h1.

A727 — le contrôle de langue juge le texte de la page entière ; sur un site au gabarit
français, une description étrangère y est diluée et la page passe pour française. Ce module
relit le premier bloc d'au moins DESCRIPTION_MIN_BLOCK_CHARS caractères après le <h1 (zone
produit) avec le modèle fastText déjà chargé par le pipeline. Mesure : LEDGER A715 § A727
(Marketplace), variante D1_150 — 194 pages rejetées sur 17 502, 0 faux rejet lu.

Fail-open : sans modèle chargé, sans <h1, sans bloc long ou sur erreur de prédiction, rien
n'est rejeté.
"""
import logging
from typing import Optional, Tuple

from bs4 import BeautifulSoup

from app.core.config import settings
from app.services.language_detector import LanguageDetector

logger = logging.getLogger(__name__)

DESCRIPTION_FOREIGN_SUFFIX = "description_foreign"

_BLOCK_TAGS = ["p", "li", "td", "h2", "h3", "dd"]
_CONTAINER_TAGS = ["p", "li", "td"]
_STRIP_TAGS = ["script", "style", "noscript", "nav", "header", "footer"]


def first_description_block(html: str) -> Optional[str]:
    """Premier bloc (le plus interne) d'au moins DESCRIPTION_MIN_BLOCK_CHARS après le premier <h1, ou None."""
    start = html.lower().find("<h1")
    if start < 0:
        return None
    soup = BeautifulSoup(html[start:], "lxml")
    for tag in soup(_STRIP_TAGS):
        tag.decompose()
    for tag in soup.find_all(_BLOCK_TAGS):
        if tag.find(_CONTAINER_TAGS):
            continue  # blocs les plus internes seulement
        text = " ".join(tag.get_text(" ", strip=True).split())
        if len(text) >= settings.DESCRIPTION_MIN_BLOCK_CHARS:
            return text
    return None


def foreign_description(html: str) -> Optional[Tuple[str, float]]:
    """(langue, confiance) si la description est étrangère, sinon None."""
    model = getattr(LanguageDetector, "_fasttext_model", None)
    if model is None or not html:
        return None
    block = first_description_block(html)
    if block is None:
        return None
    try:
        labels, scores = model.predict(block, k=1)
    except Exception as exc:  # fail-open : jamais de rejet sur une erreur du modèle
        logger.warning(f"[description_foreign] predict a échoué : {exc}")
        return None
    lang = labels[0].replace("__label__", "")
    confidence = float(scores[0])
    if lang != "fr" and confidence >= settings.DESCRIPTION_FOREIGN_MIN_CONF:
        return lang, confidence
    return None
