"""A727 — rejet d'une page interne dont la description produit est dans une autre langue.

Le service juge la langue sur le texte de la page entière, que le menu et le gabarit français
diluent : une fiche dont la description est en anglais passait. La règle relit le premier bloc
de texte d'au moins 150 caractères après le premier <h1 (mesure LEDGER A727, variante D1_150).
"""
import pytest
from unittest.mock import AsyncMock, patch

from app.api.routes import _detect_single_url
from app.core.config import settings
from app.core.domain_fr import DomainFR
from app.models.schemas import DetectionMode, DetectionResponse
from app.services.description_language import (
    DESCRIPTION_FOREIGN_SUFFIX,
    foreign_description,
)
from app.services.language_detector import LanguageDetector

URL = "https://www.toa.fr/produits/a-3548d-1ce/"
EN = ("The A-3548D is a class D mixer amplifier with 480 watts output. It comes with emergency "
      "and priority paging, and it suits small and medium installations in schools and offices.")
FR = ("Le A-2030D-EB est un amplificateur-mélangeur haut de gamme performant adapté à la "
      "diffusion d'appel ou de musique dans les petites et moyennes installations du tertiaire.")
SHORT_EN = "The short English line about the product."


def page(*blocks, h1=True):
    """Gabarit français (menu + bandeau) AVANT le <h1, puis les blocs donnés."""
    head = ('<html lang="fr"><body><nav><ul><li>Accueil des produits et solutions de '
            'sonorisation pour vos bâtiments</li></ul></nav><div><p>' + "Bienvenue " * 20 + "</p></div>")
    body = "".join(f"<p>{b}</p>" for b in blocks)
    return head + ("<h1>Produit</h1>" if h1 else "") + body + "</body></html>"


class FakeModel:
    """fastText factice : anglais si le bloc commence par 'The ', anglais faible si 'LOW ', sinon français."""

    def predict(self, text, k=1):
        if text.startswith("LOW "):
            return (("__label__en",), [0.7])
        if text.startswith("The "):
            return (("__label__en",), [0.95])
        return (("__label__fr",), [0.99])


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(LanguageDetector, "_fasttext_model", FakeModel(), raising=False)


def test_lengths_of_fixtures():
    # garde du jeu de test lui-même : les deux descriptions franchissent le seuil, la courte non
    assert len(EN) >= 150 and len(FR) >= 150 and len(SHORT_EN) < 150


def test_page_without_h1_is_never_foreign(model):
    assert foreign_description(page(EN, h1=False)) is None


def test_english_description_is_foreign(model):
    assert foreign_description(page(EN)) == ("en", 0.95)


def test_french_description_with_english_annex_is_kept(model):
    assert foreign_description(page(FR, EN)) is None


def test_short_block_is_skipped(model):
    assert foreign_description(page(SHORT_EN, FR)) is None


def test_low_confidence_is_kept(model):
    assert foreign_description(page("LOW " + EN)) is None


def test_model_absent_fails_open(monkeypatch):
    monkeypatch.delattr(LanguageDetector, "_fasttext_model", raising=False)
    assert foreign_description(page(EN)) is None


def _accepted(method="langHtml+nlp_confirmed"):
    return DetectionResponse(ok=True, url=URL, method=method, confidence=0.99)


async def _run(html, mode=DetectionMode.SIMPLE):
    with patch.object(DomainFR, "check_page_if_french", AsyncMock(return_value=_accepted())):
        return await _detect_single_url(url=URL, html_content=html, mode=mode, force_refresh=True)


@pytest.mark.asyncio
async def test_pipeline_rejects_foreign_description(model):
    res = await _run(page(EN))
    assert res.ok is False
    assert res.method == "langHtml+nlp_confirmed+" + DESCRIPTION_FOREIGN_SUFFIX
    assert DESCRIPTION_FOREIGN_SUFFIX == "description_foreign"


@pytest.mark.asyncio
async def test_pipeline_complete_mode_untouched(model):
    res = await _run(page(EN), mode=DetectionMode.COMPLETE)
    assert res.ok is True and res.method == "langHtml+nlp_confirmed"


@pytest.mark.asyncio
async def test_pipeline_kill_switch(model, monkeypatch):
    monkeypatch.setattr(settings, "DESCRIPTION_LANG_CHECK_ENABLED", False)
    res = await _run(page(EN))
    assert res.ok is True and res.method == "langHtml+nlp_confirmed"


@pytest.mark.asyncio
async def test_pipeline_french_description_untouched(model):
    res = await _run(page(FR, EN))
    assert res.ok is True and res.method == "langHtml+nlp_confirmed"
