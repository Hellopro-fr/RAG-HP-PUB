"""Tests de embed_input_data() (app/core/processor.py) : retrait des liens pour la seule collection siteweb.

Embedding (gRPC) et les métriques Prometheus ne sont pas installés sur les postes de dev : ils sont remplacés dans
sys.modules, et processor.py est chargé par son chemin (même méthode que test_consumer_tunables.py). Le faux
Embedding garde une copie du dictionnaire reçu par embed_data_clean().
"""
import asyncio
import copy
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1]
PROCESSOR_PATH = SERVICE / "app" / "core" / "processor.py"
LIENS_WEB_PATH = SERVICE / "app" / "core" / "liens_web.py"
COMMON_UTILS_SRC = SERVICE.parents[1] / "libs" / "common-utils" / "src"

MOTIFS = ("](http", "](/", "](#", "](javascript:")
TEXTE_AVEC_LIENS = (
    "## Silos\nNos [silos](/produits/silos) et [trémies](https://www.exemple.fr/tremies). "
    "[Ouvrir](javascript:void(0);) ![Trémie](/media/tremie.jpg) [Haut](#haut) "
    "[Écrivez-nous](mailto:contact@exemple.fr)"
)


def _charger_module(nom, chemin):
    spec = importlib.util.spec_from_file_location(nom, chemin)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _charger_processor(monkeypatch):
    """Rend (liste des data reçus par embed_data_clean, module processor)."""
    try:
        import common_utils.autres.CollectionName  # noqa: F401
    except ImportError:
        monkeypatch.syspath_prepend(str(COMMON_UTILS_SRC))

    recus = []

    class EmbeddingEspion:
        def __init__(self, *args, **kwargs):
            pass

        async def embed_data_clean(self, data):
            recus.append(copy.deepcopy(data))
            return [{**data, "embedding": [0.0], "chunk_id": "1", "chunk_number": 1, "total_chunks": 1}]

    faux_embedding = types.ModuleType("common_utils.embedding.Embedding")
    faux_embedding.Embedding = EmbeddingEspion
    monkeypatch.setitem(sys.modules, "common_utils.embedding.Embedding", faux_embedding)

    fausses_metriques = types.ModuleType("common_utils.metrics.prometheus")
    fausses_metriques.measure_processing_time = lambda **kwargs: (lambda fonction: fonction)
    monkeypatch.setitem(sys.modules, "common_utils.metrics.prometheus", fausses_metriques)

    monkeypatch.setitem(
        sys.modules, "embedding_service.core.liens_web", _charger_module("liens_web_under_test", LIENS_WEB_PATH)
    )
    return recus, _charger_module("processor_under_test", PROCESSOR_PATH)


def _octets(objet):
    return json.dumps(objet, ensure_ascii=False, sort_keys=True).encode("utf-8")


# Point 5 du « Réussi si » : les autres collections traversent embed_input_data() inchangées à l'octet.
@pytest.mark.parametrize("collection", ["produits", "prix_siteweb", None])
def test_autres_collections_inchangees(monkeypatch, collection):
    recus, processor = _charger_processor(monkeypatch)
    data = {"text": TEXTE_AVEC_LIENS, "url": "https://www.exemple.fr/produits/silos", "id_produit": 12345}
    message = {"data": data, "database": "milvus"}
    if collection is not None:
        message["collection"] = collection
    message_avant = _octets(message)

    asyncio.run(processor.embed_input_data(message))

    assert len(recus) == 1
    assert _octets(recus[0]) == _octets(data)
    assert _octets(message) == message_avant


# Point 6 du « Réussi si » : les trois chemins d'arrivée d'une page siteweb ressortent sans lien web.
MESSAGES_SITEWEB = {
    # Chemin 1 : page classée par template-llm-service (page_type posé par le classeur, champs de diagnostic).
    "apres_classeur": {
        "data": {"text": TEXTE_AVEC_LIENS, "url": "https://www.exemple.fr/produits/silos",
                 "domaine": "exemple.fr", "page_type": "fiche_produit"},
        "collection": "siteweb", "database": "milvus",
        "_diag_content_length": len(TEXTE_AVEC_LIENS), "_diag_token_count": 120,
    },
    # Chemin 2 : contournement du classeur (page_type déjà connu) en sortie de website-processor-service.
    "contournement": {
        "data": {"text": TEXTE_AVEC_LIENS, "url": "https://www.exemple.fr/produits/silos",
                 "domaine": "exemple.fr", "page_type": "fiche_produit"},
        "collection": "siteweb", "database": "milvus", "routing_key": "data.ready_for_embedding",
    },
    # Chemin 3 : en-tête ou pied de page extrait par lot (texte brut ; un lien éventuel est retiré aussi).
    "entete_pied": {
        "data": {"text": "Accueil Produits Contact 01 23 45 67 89 Suivez-nous sur "
                         "[LinkedIn](https://www.linkedin.com/company/exemple)",
                 "url": "https://www.exemple.fr/", "domaine": "exemple.fr", "page_type": "footer"},
        "collection": "siteweb", "database": "milvus", "routing_key": "data.ready_for_embedding",
    },
}


@pytest.mark.parametrize("chemin", sorted(MESSAGES_SITEWEB))
def test_siteweb_sans_lien_web(monkeypatch, chemin):
    recus, processor = _charger_processor(monkeypatch)
    message = copy.deepcopy(MESSAGES_SITEWEB[chemin])
    message_avant = _octets(message)
    module_liens = sys.modules["embedding_service.core.liens_web"]

    asyncio.run(processor.embed_input_data(message))

    assert len(recus) == 1
    texte_recu = recus[0]["text"]
    for motif in MOTIFS:
        assert motif not in texte_recu
    assert texte_recu == module_liens.retirer_liens_web(message["data"]["text"])
    # Seul le texte change ; le message reçu n'est pas modifié.
    assert {k: v for k, v in recus[0].items() if k != "text"} == {
        k: v for k, v in message["data"].items() if k != "text"
    }
    assert _octets(message) == message_avant


def test_siteweb_texte_attendu(monkeypatch):
    recus, processor = _charger_processor(monkeypatch)
    asyncio.run(processor.embed_input_data(copy.deepcopy(MESSAGES_SITEWEB["apres_classeur"])))
    assert recus[0]["text"] == (
        "## Silos\nNos silos et trémies. Ouvrir Trémie Haut Écrivez-nous (contact@exemple.fr)"
    )


def test_siteweb_sans_texte_inchange(monkeypatch):
    # Texte absent ou non textuel : le message suit le chemin d'avant (embed_data_clean décide).
    recus, processor = _charger_processor(monkeypatch)
    data = {"text": None, "url": "https://www.exemple.fr/"}
    asyncio.run(processor.embed_input_data({"data": data, "collection": "siteweb"}))
    assert recus == [data]
