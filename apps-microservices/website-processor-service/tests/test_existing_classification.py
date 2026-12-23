"""Type de page déjà connu dans Milvus : repris seulement s'il a été posé après CUTOFF (A941).

Avant CUTOFF, le type a été choisi sur le texte d'avant le correctif A831 des pages sans
<main> : la page repasse par le LLM. MilvusWebsiteCrud est remplacé par une base aux lignes
données ; les lignes reprennent celles de joskin.com dans siteweb_2 (relevé du 2026-12-18).
"""

import logging
import sys
import types
from datetime import datetime

import pytest

from website_processor_service.core import processor

COBRA2 = "https://www.joskin.com/fr/equipement/cobra2/epandage"
TONNES = "https://www.joskin.com/fr/tonnes-%C3%A0-eau"
TRAIN = "https://www.joskin.com/fr/equipement/trans_ktp-9;11;15/train-roulant"


def row(page_type, date_ajout, id=1):
    return {"id": id, "page_type": page_type, "date_ajout": date_ajout}


# Page renvoyée le 17/12 après le déploiement de la PR 972 : 3 morceaux, une insertion.
RECENT = [
    row("listing_produit", "2026-12-17T14:44:43.049205", 1),
    row("listing_produit", "2026-12-17T14:44:43.049924", 2),
    row("listing_produit", "2026-12-17T14:44:43.050593", 3),
]
# Page non renvoyée depuis le 25/02.
OLD = [row("fiche_produit", "2026-02-25T05:18:33.506108", 4)]
# En-tête et pied du site, rangés sous l'URL d'une vraie page et insérés après elle.
TRAIN_ROWS = [
    row("fiche_produit", "2026-12-17T14:46:40.100009", 5),
    row("fiche_produit", "2026-12-17T14:46:40.100633", 6),
    row("header", "2026-12-17T15:05:19.554698", 7),
    row("footer", "2026-12-17T15:05:19.746703", 8),
]


@pytest.fixture
def milvus(monkeypatch):
    """Remplace MilvusWebsiteCrud, importé à la demande par le service."""
    base = types.SimpleNamespace(rows=[], error=None)

    class FakeMilvusWebsiteCrud:
        def __init__(self):
            if base.error:
                raise base.error

        def get_website(self, url, page_type, domaine):
            return {"status": "success", "data": base.rows}

    module = types.ModuleType("common_utils.database.MilvusWebsiteCrud")
    module.MilvusWebsiteCrud = FakeMilvusWebsiteCrud
    monkeypatch.setitem(sys.modules, "common_utils.database.MilvusWebsiteCrud", module)
    return base


def check(url, caplog):
    caplog.set_level(logging.INFO)
    return processor._check_existing_classification(url, "joskin.com")


def test_cutoff_is_after_a831_deployment():
    # PR 972 déployée le 2026-12-17 à 13:44:20 UTC ; renvoi de joskin.com dès 14:34:18 UTC.
    assert processor.CUTOFF == datetime(2026, 12, 17, 14, 30, 0)


def test_recent_type_reused(milvus, caplog):
    milvus.rows = RECENT

    assert check(COBRA2, caplog) == "listing_produit"
    assert "Classification existante trouvée: 'listing_produit' (date_ajout 2026-12-17T14:44:43.0" in caplog.text


def test_type_before_cutoff_reclassified(milvus, caplog):
    milvus.rows = OLD

    assert check(TONNES, caplog) is None
    assert "type antérieur au correctif, reclassement : 'fiche_produit', date_ajout 2026-02-25T05:18:33.506108" in caplog.text
    assert "Classification existante" not in caplog.text


def test_type_at_cutoff_reclassified(milvus, caplog):
    milvus.rows = [row("fiche_produit", "2026-12-17T14:30:00")]

    assert check(TONNES, caplog) is None
    assert "type antérieur au correctif" in caplog.text


@pytest.mark.parametrize("date_ajout", ["", "   ", None, "17/12/2026 14:44", "inconnue"])
def test_empty_or_unreadable_date_reclassified(milvus, caplog, date_ajout):
    milvus.rows = RECENT + [row("listing_produit", date_ajout, 9)]

    assert check(COBRA2, caplog) is None
    assert "date_ajout vide ou illisible, reclassement" in caplog.text


def test_missing_date_reclassified(milvus, caplog):
    milvus.rows = [{"id": 1, "page_type": "listing_produit"}]

    assert check(COBRA2, caplog) is None


@pytest.mark.parametrize("order", [1, -1], ids=["old_first", "recent_first"])
def test_mixed_ages_latest_row_decides(milvus, caplog, order):
    # Suppression avant réinsertion échouée : une ligne du 25/02 reste à côté des nouvelles.
    milvus.rows = (OLD + RECENT)[::order]

    assert check(COBRA2, caplog) == "listing_produit"


@pytest.mark.parametrize("order", [1, -1], ids=["page_first", "header_first"])
def test_recent_page_with_newer_header_and_footer(milvus, caplog, order):
    milvus.rows = TRAIN_ROWS[::order]

    assert check(TRAIN, caplog) == "fiche_produit"


def test_header_or_footer_dates_are_not_read(milvus, caplog):
    milvus.rows = TRAIN_ROWS[:2] + [row("header", "", 7), row("footer", None, 8)]

    assert check(TRAIN, caplog) == "fiche_produit"


def test_header_or_footer_only(milvus, caplog):
    milvus.rows = TRAIN_ROWS[2:]

    assert check(TRAIN, caplog) is None
    assert "Classification existante" not in caplog.text


def test_unknown_url(milvus, caplog):
    milvus.rows = []

    assert check(COBRA2, caplog) is None


@pytest.mark.parametrize(
    "date_ajout, expected",
    [("2026-12-17T17:44:43+03:00", "listing_produit"), ("2026-12-17T17:20:00+03:00", None)],
    ids=["after_cutoff_in_utc", "before_cutoff_in_utc"],
)
def test_date_with_time_zone_compared_in_utc(milvus, caplog, date_ajout, expected):
    milvus.rows = [row("listing_produit", date_ajout)]

    assert check(COBRA2, caplog) == expected


def test_milvus_access_missing(milvus, caplog):
    # Ce que fait le service sur GKE tant que les variables ZILLIZ_* manquent.
    milvus.error = ValueError("Zilliz Cloud URI and Port and User and Password must be set in the environment.")
    milvus.rows = RECENT

    assert check(COBRA2, caplog) is None
    assert "Bypass check échoué (non-bloquant): Zilliz Cloud URI and Port and User and Password must be set" in caplog.text
