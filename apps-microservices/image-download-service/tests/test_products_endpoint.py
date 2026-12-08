"""Tests -- A679 3.3 : routes produits du BO (POST /products/enqueue, POST /products/images).

Couvre (fiche A679 3.3, section 2 V2 point B2, V3 points B3 et 8, addendum conditions 6 et 7) :
  - drapeau ENABLE_PRODUCTS_ROUTES eteint => 404 sur les deux routes ;
  - jeton serveur absent ou vide => 503 ; en-tete absent ou faux => 401 ; rien publie ni lu ;
  - enfilage : une publication par produit sur l'exchange interne et la cle demande_bo ;
    produit dont un fichier main existe => ignores, aucune publication, fichiers intacts ;
  - lecture : fichier_present = main ET thumb, sans errors.json ; ids en chaine ; entree v1 ;
  - liaison de la file dans le consumer ; parite de _recupere_domaine avec le downloader.

Conventions (miroir test_logos_endpoint.py) : TestClient(main_module.app) sans lifespan,
connexion RabbitMQ injectee en mock, STORAGE_BASE vers tmp_path.
"""

import asyncio
import json
import os
import sys

import pytest
from unittest.mock import AsyncMock, MagicMock

from conftest import _patch_package_imports


JETON = "jeton-de-test-a679"
DOMAINE = "acme.fr"


# =============================================================================
# Fixture TestClient
# =============================================================================

def _alias_main_dependencies(monkeypatch):
    _patch_package_imports(monkeypatch)

    import core.archiver as real_archiver
    _orig_archiver_init = real_archiver.Archiver.__init__

    def _archiver_init_envaware(self, storage_base: str = None):
        if storage_base is None:
            storage_base = os.environ.get("STORAGE_BASE", "/app/storage")
        return _orig_archiver_init(self, storage_base)

    monkeypatch.setattr(real_archiver.Archiver, "__init__", _archiver_init_envaware)
    monkeypatch.setitem(sys.modules, "image_download_service.core.archiver", real_archiver)

    import core.downloader as real_downloader
    monkeypatch.setitem(sys.modules, "image_download_service.core.downloader", real_downloader)

    import messaging as real_messaging
    monkeypatch.setitem(sys.modules, "image_download_service.messaging", real_messaging)
    import messaging.consumer as real_consumer
    monkeypatch.setitem(sys.modules, "image_download_service.messaging.consumer", real_consumer)
    import messaging.page_image_consumer as real_page_image_consumer
    monkeypatch.setitem(
        sys.modules, "image_download_service.messaging.page_image_consumer", real_page_image_consumer
    )
    import messaging.logo_consumer as real_logo_consumer
    monkeypatch.setitem(sys.modules, "image_download_service.messaging.logo_consumer", real_logo_consumer)

    import routers as real_routers
    monkeypatch.setitem(sys.modules, "image_download_service.routers", real_routers)
    import routers.albums as real_routers_albums
    monkeypatch.setitem(sys.modules, "image_download_service.routers.albums", real_routers_albums)
    import routers.pages as real_routers_pages
    monkeypatch.setitem(sys.modules, "image_download_service.routers.pages", real_routers_pages)
    import routers.logos as real_routers_logos
    monkeypatch.setitem(sys.modules, "image_download_service.routers.logos", real_routers_logos)
    import routers.products as real_routers_products
    monkeypatch.setitem(sys.modules, "image_download_service.routers.products", real_routers_products)


@pytest.fixture
def client(tmp_path, monkeypatch):
    _alias_main_dependencies(monkeypatch)
    monkeypatch.setenv("STORAGE_BASE", str(tmp_path))
    monkeypatch.setenv("ENABLE_PRODUCTS_ROUTES", "true")
    monkeypatch.setenv("PRODUCTS_ROUTES_TOKEN", JETON)
    (tmp_path / "images").mkdir()

    for mod_key in ("main", "image_download_service.main"):
        if mod_key in sys.modules:
            del sys.modules[mod_key]

    import main as main_module
    monkeypatch.setitem(sys.modules, "image_download_service.main", main_module)

    mock_channel = MagicMock()
    mock_exchange = MagicMock()
    mock_exchange.publish = AsyncMock()
    mock_channel.declare_exchange = AsyncMock(return_value=mock_exchange)
    mock_channel_cm = MagicMock()
    mock_channel_cm.__aenter__ = AsyncMock(return_value=mock_channel)
    mock_channel_cm.__aexit__ = AsyncMock(return_value=False)

    mock_connection = MagicMock()
    mock_connection.is_closed = False
    mock_connection.channel = MagicMock(return_value=mock_channel_cm)

    main_module.app.state.rabbitmq_connection = mock_connection

    from fastapi.testclient import TestClient
    return TestClient(main_module.app), tmp_path, mock_channel, mock_exchange


# =============================================================================
# Helpers
# =============================================================================

def _entete(jeton=JETON):
    return {"X-Products-Token": jeton}


def _produit(id_produit="60001", url="https://acme.fr/img/a.jpg"):
    return {
        "id_produit": id_produit,
        "domaine": DOMAINE,
        "domaine_dspi": f"https://www.{DOMAINE}/",
        "nom_produit": "Produit test",
        "url_images": url,
    }


def _ecrire_manifeste(tmp_path, produits, domaine=DOMAINE):
    dossier = tmp_path / "images" / domaine
    dossier.mkdir(parents=True, exist_ok=True)
    (dossier / "manifest.json").write_text(
        json.dumps({"products": produits, "last_updated": ""}), encoding="utf-8"
    )
    return dossier


def _poser_fichier(dossier, relatif):
    chemin = dossier / relatif
    chemin.parent.mkdir(parents=True, exist_ok=True)
    chemin.write_bytes(b"x")
    return chemin


def _entree(id_produit, url="https://acme.fr/img/a.jpg", main="produit/a.jpg", thumb="produit/thumb/a.jpg"):
    return {
        "id_produit": id_produit,
        "nom": "Produit test",
        "images": [{"url_source": url, "main": main, "thumb": thumb, "filename": "a.jpg"}],
    }


# =============================================================================
# Garde : drapeau et jeton
# =============================================================================

@pytest.mark.parametrize("valeur", ["false", "", "1", "on", "yes"])
def test_drapeau_eteint_404_sur_les_deux_routes(client, monkeypatch, valeur):
    c, _tmp, _channel, mock_exchange = client
    monkeypatch.setenv("ENABLE_PRODUCTS_ROUTES", valeur)

    r1 = c.post("/products/enqueue", json={"produits": [_produit()]}, headers=_entete())
    r2 = c.post("/products/images", json={"domaine": DOMAINE, "ids": ["60001"]}, headers=_entete())

    assert r1.status_code == 404
    assert r2.status_code == 404
    mock_exchange.publish.assert_not_awaited()


def test_drapeau_absent_404(client, monkeypatch):
    c, _tmp, _channel, mock_exchange = client
    monkeypatch.delenv("ENABLE_PRODUCTS_ROUTES", raising=False)

    r = c.post("/products/enqueue", json={"produits": [_produit()]}, headers=_entete())

    assert r.status_code == 404
    mock_exchange.publish.assert_not_awaited()


@pytest.mark.parametrize("jeton_serveur", ["", "   "])
@pytest.mark.parametrize("entete", [{}, {"X-Products-Token": ""}, {"X-Products-Token": "   "}])
def test_jeton_serveur_vide_503_quel_que_soit_l_entete(client, monkeypatch, jeton_serveur, entete):
    c, _tmp, _channel, mock_exchange = client
    monkeypatch.setenv("PRODUCTS_ROUTES_TOKEN", jeton_serveur)

    r1 = c.post("/products/enqueue", json={"produits": [_produit()]}, headers=entete)
    r2 = c.post("/products/images", json={"domaine": DOMAINE, "ids": ["60001"]}, headers=entete)

    assert r1.status_code == 503
    assert r2.status_code == 503
    mock_exchange.publish.assert_not_awaited()


def test_jeton_serveur_absent_503(client, monkeypatch):
    c, _tmp, _channel, mock_exchange = client
    monkeypatch.delenv("PRODUCTS_ROUTES_TOKEN", raising=False)

    r = c.post("/products/enqueue", json={"produits": [_produit()]}, headers=_entete())

    assert r.status_code == 503
    mock_exchange.publish.assert_not_awaited()


@pytest.mark.parametrize("entete", [{}, {"X-Products-Token": ""}, {"X-Products-Token": "faux"}])
def test_entete_absent_ou_faux_401_sans_publication(client, entete):
    c, _tmp, mock_channel, mock_exchange = client

    r1 = c.post("/products/enqueue", json={"produits": [_produit()]}, headers=entete)
    r2 = c.post("/products/images", json={"domaine": DOMAINE, "ids": ["60001"]}, headers=entete)

    assert r1.status_code == 401
    assert r2.status_code == 401
    mock_channel.declare_exchange.assert_not_awaited()
    mock_exchange.publish.assert_not_awaited()


def test_jeton_verifie_avant_le_corps(client):
    """Un appel sans jeton reçoit 401 même avec un corps invalide : rien n'est validé ni lu."""
    c, _tmp, _channel, _exchange = client

    r = c.post("/products/enqueue", json={"produits": []})

    assert r.status_code == 401


# =============================================================================
# POST /products/enqueue
# =============================================================================

def test_enqueue_202_une_publication_par_produit(client):
    c, _tmp, mock_channel, mock_exchange = client
    produits = [_produit("60001"), _produit("60002", "https://acme.fr/img/b.jpg, https://acme.fr/img/c.jpg")]

    r = c.post("/products/enqueue", json={"produits": produits}, headers=_entete())

    assert r.status_code == 202
    assert r.json() == {"status": "accepted", "enfilees": ["60001", "60002"], "ignores": []}
    exchange_args, _ = mock_channel.declare_exchange.call_args
    assert exchange_args[0] == "image_download_internal_exchange"
    assert mock_exchange.publish.await_count == 2
    corps = []
    for appel in mock_exchange.publish.await_args_list:
        args, kwargs = appel
        assert kwargs["routing_key"] == "image_download.demande_bo"
        corps.append(json.loads(args[0].body.decode()))
    assert corps[0] == {
        "id_produit": "60001",
        "domaine": DOMAINE,
        "domaine_dspi": f"https://www.{DOMAINE}/",
        "nom_produit": "Produit test",
        "url_images": "https://acme.fr/img/a.jpg",
        "source": "SITEWEB",
    }
    assert corps[1]["url_images"] == "https://acme.fr/img/b.jpg, https://acme.fr/img/c.jpg"


def test_enqueue_source_imposee_siteweb(client):
    """Un champ source envoyé par l'appelant est ignoré : le message porte SITEWEB."""
    c, _tmp, _channel, mock_exchange = client
    produit = dict(_produit(), source="BO")

    r = c.post("/products/enqueue", json={"produits": [produit]}, headers=_entete())

    assert r.status_code == 202
    args, _ = mock_exchange.publish.await_args
    assert json.loads(args[0].body.decode())["source"] == "SITEWEB"


def test_enqueue_ignore_un_produit_dont_un_main_existe(client):
    c, tmp, _channel, mock_exchange = client
    dossier = _ecrire_manifeste(tmp, [_entree("60001")])
    main = _poser_fichier(dossier, "produit/a.jpg")
    thumb = _poser_fichier(dossier, "produit/thumb/a.jpg")

    r = c.post(
        "/products/enqueue",
        json={"produits": [_produit("60001", "https://acme.fr/img/autre.jpg"), _produit("60002")]},
        headers=_entete(),
    )

    assert r.status_code == 202
    assert r.json()["ignores"] == ["60001"]
    assert r.json()["enfilees"] == ["60002"]
    assert mock_exchange.publish.await_count == 1
    args, _ = mock_exchange.publish.await_args
    assert json.loads(args[0].body.decode())["id_produit"] == "60002"
    assert main.exists() and thumb.exists()


def test_enqueue_ignore_aussi_un_main_sans_vignette(client):
    """Règle B2 : un fichier main suffit à refuser l'enfilage (aucune suppression possible)."""
    c, tmp, _channel, mock_exchange = client
    dossier = _ecrire_manifeste(tmp, [_entree("60001")])
    main = _poser_fichier(dossier, "produit/a.jpg")

    r = c.post("/products/enqueue", json={"produits": [_produit("60001")]}, headers=_entete())

    assert r.json()["ignores"] == ["60001"]
    mock_exchange.publish.assert_not_awaited()
    assert main.exists()


def test_enqueue_publie_un_produit_au_manifeste_sans_fichier(client):
    c, tmp, _channel, mock_exchange = client
    _ecrire_manifeste(tmp, [_entree("60001")])

    r = c.post("/products/enqueue", json={"produits": [_produit("60001")]}, headers=_entete())

    assert r.json()["enfilees"] == ["60001"]
    assert r.json()["ignores"] == []
    mock_exchange.publish.assert_awaited_once()


@pytest.mark.parametrize("id_manifeste,id_envoye", [("60001", 60001), (60001, "60001"), (60001, 60001)])
def test_enqueue_id_compare_en_chaine(client, id_manifeste, id_envoye):
    c, tmp, _channel, mock_exchange = client
    dossier = _ecrire_manifeste(tmp, [_entree(id_manifeste)])
    _poser_fichier(dossier, "produit/a.jpg")

    r = c.post("/products/enqueue", json={"produits": [_produit(id_envoye)]}, headers=_entete())

    assert r.json()["ignores"] == ["60001"]
    mock_exchange.publish.assert_not_awaited()


def test_enqueue_id_entier_publie_en_chaine(client):
    c, _tmp, _channel, mock_exchange = client

    r = c.post("/products/enqueue", json={"produits": [_produit(60001)]}, headers=_entete())

    assert r.json()["enfilees"] == ["60001"]
    args, _ = mock_exchange.publish.await_args
    assert json.loads(args[0].body.decode())["id_produit"] == "60001"


@pytest.mark.parametrize("domaine_dspi", ["../etc", "a b", "..", "acme.fr%2F..", " ", "é.fr"])
def test_enqueue_domaine_invalide_400_sans_publication(client, domaine_dspi):
    c, _tmp, _channel, mock_exchange = client
    produit = dict(_produit(), domaine_dspi=domaine_dspi)

    r = c.post("/products/enqueue", json={"produits": [_produit("60002"), produit]}, headers=_entete())

    assert r.status_code == 400
    mock_exchange.publish.assert_not_awaited()


def test_enqueue_plus_de_500_produits_422(client):
    c, _tmp, _channel, mock_exchange = client
    produits = [_produit(str(60000 + i)) for i in range(501)]

    r = c.post("/products/enqueue", json={"produits": produits}, headers=_entete())

    assert r.status_code == 422
    mock_exchange.publish.assert_not_awaited()


@pytest.mark.parametrize("champ,valeur", [("url_images", ""), ("id_produit", ""), ("id_produit", 1.5), ("id_produit", True)])
def test_enqueue_champ_invalide_422(client, champ, valeur):
    c, _tmp, _channel, mock_exchange = client
    produit = dict(_produit(), **{champ: valeur})

    r = c.post("/products/enqueue", json={"produits": [produit]}, headers=_entete())

    assert r.status_code == 422
    mock_exchange.publish.assert_not_awaited()


def test_enqueue_503_si_rabbitmq_absent(client):
    c, _tmp, _channel, _exchange = client
    import main as main_module
    main_module.app.state.rabbitmq_connection = None

    r = c.post("/products/enqueue", json={"produits": [_produit()]}, headers=_entete())

    assert r.status_code == 503


def test_enqueue_503_si_publication_echoue(client):
    c, _tmp, _channel, mock_exchange = client
    mock_exchange.publish.side_effect = RuntimeError("canal ferme")

    r = c.post("/products/enqueue", json={"produits": [_produit()]}, headers=_entete())

    assert r.status_code == 503


# =============================================================================
# POST /products/images
# =============================================================================

def test_lecture_main_et_vignette_presents(client):
    c, tmp, _channel, _exchange = client
    dossier = _ecrire_manifeste(tmp, [_entree("60001")])
    _poser_fichier(dossier, "produit/a.jpg")
    _poser_fichier(dossier, "produit/thumb/a.jpg")

    r = c.post("/products/images", json={"domaine": DOMAINE, "ids": ["60001", "60009"]}, headers=_entete())

    assert r.status_code == 200
    assert r.json() == {
        "domaine": DOMAINE,
        "produits": {"60001": {"images": [{
            "url_source": "https://acme.fr/img/a.jpg",
            "main": "produit/a.jpg",
            "thumb": "produit/thumb/a.jpg",
            "fichier_present": True,
        }]}},
        "absents": ["60009"],
    }


def test_lecture_main_sans_vignette_fichier_absent(client):
    """Condition 6 : main présent, vignette absente => fichier_present faux."""
    c, tmp, _channel, _exchange = client
    dossier = _ecrire_manifeste(tmp, [_entree("60001")])
    _poser_fichier(dossier, "produit/a.jpg")

    r = c.post("/products/images", json={"domaine": DOMAINE, "ids": ["60001"]}, headers=_entete())

    assert r.json()["produits"]["60001"]["images"][0]["fichier_present"] is False


def test_lecture_fichier_disparu(client):
    c, tmp, _channel, _exchange = client
    _ecrire_manifeste(tmp, [_entree("60001")])

    r = c.post("/products/images", json={"domaine": DOMAINE, "ids": ["60001"]}, headers=_entete())

    assert r.json()["produits"]["60001"]["images"][0]["fichier_present"] is False
    assert r.json()["absents"] == []


@pytest.mark.parametrize("contenu_errors", [None, "pas du json", json.dumps([{"url": "https://acme.fr/img/a.jpg"}])])
def test_lecture_ignore_errors_json(client, contenu_errors):
    """B3 : une URL listée dans errors.json avec ses fichiers présents reste fichier_present vrai ;
    errors.json absent, corrompu ou rempli donne la même réponse."""
    c, tmp, _channel, _exchange = client
    dossier = _ecrire_manifeste(tmp, [_entree("60001")])
    _poser_fichier(dossier, "produit/a.jpg")
    _poser_fichier(dossier, "produit/thumb/a.jpg")
    if contenu_errors is not None:
        (dossier / "errors.json").write_text(contenu_errors, encoding="utf-8")

    r = c.post("/products/images", json={"domaine": DOMAINE, "ids": ["60001"]}, headers=_entete())

    assert r.json()["produits"]["60001"]["images"][0]["fichier_present"] is True


@pytest.mark.parametrize("id_manifeste,id_demande", [("60001", 60001), (60001, "60001"), ("60001", "60001")])
def test_lecture_id_compare_en_chaine(client, id_manifeste, id_demande):
    """Condition 7 : un id envoyé en entier donne la même réponse qu'en chaîne."""
    c, tmp, _channel, _exchange = client
    dossier = _ecrire_manifeste(tmp, [_entree(id_manifeste)])
    _poser_fichier(dossier, "produit/a.jpg")
    _poser_fichier(dossier, "produit/thumb/a.jpg")

    r = c.post("/products/images", json={"domaine": DOMAINE, "ids": [id_demande]}, headers=_entete())

    assert list(r.json()["produits"]) == ["60001"]
    assert r.json()["absents"] == []


def test_lecture_entree_v1_sans_url_source(client):
    """Condition 8 : une entrée v1 est rendue avec url_source vide."""
    c, tmp, _channel, _exchange = client
    entree_v1 = {"id_produit": "60001", "nom": "x", "images": [{"main": "produit/a.jpg", "thumb": "produit/thumb/a.jpg"}]}
    dossier = _ecrire_manifeste(tmp, [entree_v1])
    _poser_fichier(dossier, "produit/a.jpg")
    _poser_fichier(dossier, "produit/thumb/a.jpg")

    r = c.post("/products/images", json={"domaine": DOMAINE, "ids": ["60001"]}, headers=_entete())

    image = r.json()["produits"]["60001"]["images"][0]
    assert image["url_source"] == ""
    assert image["fichier_present"] is True


def test_lecture_domaine_normalise_comme_le_downloader(client):
    c, tmp, _channel, _exchange = client
    _ecrire_manifeste(tmp, [_entree("60001")])

    r = c.post("/products/images", json={"domaine": "https://www.ACME.fr/", "ids": ["60001"]}, headers=_entete())

    assert r.status_code == 200
    assert r.json()["domaine"] == DOMAINE
    assert "60001" in r.json()["produits"]


def test_lecture_domaine_sans_dossier_tout_absent(client):
    c, _tmp, _channel, _exchange = client

    r = c.post("/products/images", json={"domaine": "inconnu.fr", "ids": ["1", "2"]}, headers=_entete())

    assert r.json() == {"domaine": "inconnu.fr", "produits": {}, "absents": ["1", "2"]}


def test_lecture_manifeste_corrompu_tout_absent(client):
    c, tmp, _channel, _exchange = client
    dossier = tmp / "images" / DOMAINE
    dossier.mkdir(parents=True)
    (dossier / "manifest.json").write_text("{pas du json", encoding="utf-8")

    r = c.post("/products/images", json={"domaine": DOMAINE, "ids": ["60001"]}, headers=_entete())

    assert r.status_code == 200
    assert r.json()["absents"] == ["60001"]


@pytest.mark.parametrize("domaine", ["../etc", "a b", ".."])
def test_lecture_domaine_invalide_400(client, domaine):
    c, _tmp, _channel, _exchange = client

    r = c.post("/products/images", json={"domaine": domaine, "ids": ["1"]}, headers=_entete())

    assert r.status_code == 400


def test_lecture_plus_de_500_ids_422(client):
    c, _tmp, _channel, _exchange = client

    r = c.post("/products/images", json={"domaine": DOMAINE, "ids": [str(i) for i in range(501)]}, headers=_entete())

    assert r.status_code == 422


def test_lecture_ne_touche_pas_au_manifeste(client):
    c, tmp, _channel, _exchange = client
    dossier = _ecrire_manifeste(tmp, [_entree("60001")])
    avant = (dossier / "manifest.json").read_bytes()

    c.post("/products/images", json={"domaine": DOMAINE, "ids": ["60001"]}, headers=_entete())

    assert (dossier / "manifest.json").read_bytes() == avant


# =============================================================================
# Consumer et parité du domaine
# =============================================================================

def test_consumer_lie_la_file_a_la_cle_demande_bo(monkeypatch):
    _patch_package_imports(monkeypatch)
    import messaging.consumer as consumer_mod

    monkeypatch.setattr(consumer_mod, "Downloader", MagicMock())
    consumer = consumer_mod.Consumer(MagicMock())

    exchanges = {}

    async def _declare_exchange(nom, *_a, **_k):
        exchanges[nom] = MagicMock(name=nom)
        return exchanges[nom]

    files = {}

    async def _declare_queue(nom, *_a, **_k):
        q = MagicMock(name=nom)
        q.bind = AsyncMock()
        files[nom] = q
        return q

    channel = MagicMock()
    channel.declare_exchange = AsyncMock(side_effect=_declare_exchange)
    channel.declare_queue = AsyncMock(side_effect=_declare_queue)

    asyncio.run(consumer._setup_queues(channel))

    liaisons = [
        (args[0], args[1])
        for args, _kw in files["image_download_tasks_queue"].bind.await_args_list
    ]
    assert (exchanges["image_download_internal_exchange"], "image_download.demande_bo") in liaisons
    assert (exchanges["data_exchange_produits"], "new_data.product") in liaisons
    assert (exchanges["image_download_internal_exchange"], "image_download.retry") in liaisons


@pytest.mark.parametrize("entree", [
    "acme.fr", "www.acme.fr", "https://www.Acme.FR/", "http://acme.fr/chemin?x=1",
    "WWW.acme.fr/page", "sous.acme.fr", "",
])
def test_recupere_domaine_identique_au_downloader(monkeypatch, entree):
    _patch_package_imports(monkeypatch)
    import core.downloader as downloader_mod
    import routers.products as products_mod

    attendu = downloader_mod.Downloader._recupere_domaine(None, entree)

    assert products_mod._recupere_domaine(entree) == attendu
