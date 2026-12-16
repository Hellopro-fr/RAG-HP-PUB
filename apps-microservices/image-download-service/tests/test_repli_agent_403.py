"""A679 · 7579 : 2e essai avec l'agent par défaut d'aiohttp après un 403.

Un site fournisseur refuse (403) un agent de navigateur seul et accepte l'agent par défaut d'aiohttp.
Les téléchargements des produits, des pages et des logos retentent donc une fois, sans
en-tête User-Agent et par le même proxy, après un 403 ; tout autre statut garde le
comportement d'avant, et un 403 au 2e essai s'écrit dans errors.json comme avant.

Conventions : celles de test_logos_endpoint.py et test_process_page_image_flow.py
(asyncio.run, aiohttp.ClientSession mocké, _STORAGE_BASE redirigé vers tmp_path).
Le premier test passe par un vrai serveur HTTP local pour prouver l'agent réellement envoyé.
"""

import asyncio
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from conftest import _patch_package_imports, make_opaque_jpeg


PROXY = "http://proxy.test:8000"
URL_IMAGE = "https://www.fournisseur-403.fr/wp-content/uploads/image.jpg"


def _downloader(monkeypatch, tmp_path, proxy_url=None):
    """Downloader avec le vrai ImageProcessor (images réellement écrites sous tmp_path)."""
    _patch_package_imports(monkeypatch)
    import core.downloader as dl
    from core.image_processor import ImageProcessor, process_logo

    monkeypatch.setattr(dl, "_STORAGE_BASE", str(tmp_path))
    d = dl.Downloader.__new__(dl.Downloader)
    d.image_processor = ImageProcessor()
    d.process_logo = process_logo
    d.proxy_password = None
    d.proxy_url = proxy_url
    return d


def _produit(url):
    return {
        "id_produit": "60001",
        "domaine": "https://www.fournisseur-403.fr",
        "nom": "Produit témoin",
        "url_images": url,
    }


def _session(status, content=b""):
    response = MagicMock()
    response.status = status
    response.read = AsyncMock(return_value=content)
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(return_value=response)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


def _agents(client_session_mock):
    """User-Agent passé à chaque ClientSession créée ; None = aucun en-tête (agent d'aiohttp)."""
    return [
        (appel.kwargs.get("headers") or {}).get("User-Agent")
        for appel in client_session_mock.call_args_list
    ]


def _lire_json(chemin):
    with open(chemin, encoding="utf-8") as f:
        return json.load(f)


# =============================================================================
# Produit, vrai serveur HTTP local : 403 sur un agent de navigateur, 200 sur l'agent aiohttp
# =============================================================================

def test_produit_403_puis_200_agent_aiohttp_image_enregistree(tmp_path, monkeypatch):
    d = _downloader(monkeypatch, tmp_path)
    jpeg = make_opaque_jpeg((200, 200))
    agents_recus = []

    async def image(request):
        agent = request.headers.get("User-Agent", "")
        agents_recus.append(agent)
        if agent.startswith("Mozilla/"):  # comme le site en cause : un agent de navigateur seul est refusé
            return web.Response(status=403, text="Forbidden")
        return web.Response(body=jpeg, content_type="image/jpeg")

    async def scenario():
        app = web.Application()
        app.router.add_get("/wp-content/uploads/image.jpg", image)
        serveur = TestServer(app)
        await serveur.start_server()
        try:
            url = str(serveur.make_url("/wp-content/uploads/image.jpg"))
            await d.process_product(_produit(url))
            return url
        finally:
            await serveur.close()

    url = asyncio.run(scenario())

    assert len(agents_recus) == 2, agents_recus
    assert agents_recus[0].startswith("Mozilla/")
    assert agents_recus[1].startswith("Python/") and "aiohttp/" in agents_recus[1], agents_recus[1]

    dossier = tmp_path / "images" / "fournisseur-403.fr"
    manifest = _lire_json(dossier / "manifest.json")
    produits = [p for p in manifest["products"] if p["id_produit"] == "60001"]
    assert len(produits) == 1
    images = produits[0]["images"]
    assert len(images) == 1 and images[0]["url_source"] == url
    assert os.path.getsize(dossier / images[0]["main"]) > 0, "image principale écrite sur disque"
    assert os.path.getsize(dossier / images[0]["thumb"]) > 0, "vignette écrite sur disque"
    assert not (dossier / "errors.json").exists(), "aucune erreur attendue"


# =============================================================================
# Produit, aiohttp mocké
# =============================================================================

def test_produit_403_puis_200_meme_proxy_aux_deux_essais(tmp_path, monkeypatch):
    import core.downloader as dl
    d = _downloader(monkeypatch, tmp_path, proxy_url=PROXY)
    sessions = [_session(403), _session(200, make_opaque_jpeg((200, 200)))]

    with patch("aiohttp.ClientSession", side_effect=sessions) as client_session:
        asyncio.run(d.process_product(_produit(URL_IMAGE)))

    agents = _agents(client_session)
    assert len(agents) == 2
    assert agents[0] in dl.USER_AGENTS
    assert agents[1] is None, "2e essai sans en-tête User-Agent : agent par défaut d'aiohttp"
    for s in sessions:
        assert s.get.call_args.args[0] == URL_IMAGE
        assert s.get.call_args.kwargs.get("proxy") == PROXY
    assert (tmp_path / "images" / "fournisseur-403.fr" / "manifest.json").exists()


def test_produit_403_deux_fois_erreur_inchangee(tmp_path, monkeypatch):
    import core.downloader as dl
    d = _downloader(monkeypatch, tmp_path, proxy_url=PROXY)

    with patch("aiohttp.ClientSession", side_effect=[_session(403), _session(403)]) as client_session:
        asyncio.run(d.process_product(_produit(URL_IMAGE)))

    assert client_session.call_count == 2, "un seul 2e essai, pas de reprise sur un 4xx"
    dossier = tmp_path / "images" / "fournisseur-403.fr"
    erreurs = _lire_json(dossier / "errors.json")
    assert len(erreurs) == 1
    assert erreurs[0]["categorie"] == "http_client"
    assert erreurs[0]["erreur"] == dl._classify_http_error(403)[0], "texte d'erreur inchangé (D2 a)"
    assert not (dossier / "manifest.json").exists()


def test_produit_404_pas_de_second_essai(tmp_path, monkeypatch):
    import core.downloader as dl
    d = _downloader(monkeypatch, tmp_path)

    with patch("aiohttp.ClientSession", side_effect=[_session(404)]) as client_session:
        asyncio.run(d.process_product(_produit(URL_IMAGE)))

    agents = _agents(client_session)
    assert len(agents) == 1 and agents[0] in dl.USER_AGENTS
    erreurs = _lire_json(tmp_path / "images" / "fournisseur-403.fr" / "errors.json")
    assert erreurs[0]["erreur"] == dl._classify_http_error(404)[0]


def test_produit_200_au_premier_essai_inchange(tmp_path, monkeypatch):
    import core.downloader as dl
    d = _downloader(monkeypatch, tmp_path)

    with patch("aiohttp.ClientSession", side_effect=[_session(200, make_opaque_jpeg((200, 200)))]) as client_session:
        asyncio.run(d.process_product(_produit(URL_IMAGE)))

    agents = _agents(client_session)
    assert len(agents) == 1 and agents[0] in dl.USER_AGENTS
    assert (tmp_path / "images" / "fournisseur-403.fr" / "manifest.json").exists()


# =============================================================================
# Pages et logos, aiohttp mocké
# =============================================================================

def test_page_403_puis_200(tmp_path, monkeypatch):
    import core.downloader as dl
    d = _downloader(monkeypatch, tmp_path, proxy_url=PROXY)
    payload = {
        "id_image_isi": 1001,
        "domaine": "fournisseur-403.fr",
        "url_image": URL_IMAGE,
        "url_page_source": "https://www.fournisseur-403.fr/page",
        "page_type": "produit",
        "alt_text": "alt",
        "contexte_h1": "h1",
        "contexte_h2": "h2",
    }
    sessions = [_session(403), _session(200, make_opaque_jpeg((200, 200)))]

    with patch("aiohttp.ClientSession", side_effect=sessions) as client_session:
        resultat = asyncio.run(d.process_page_image(payload))

    agents = _agents(client_session)
    assert len(agents) == 2 and agents[0] in dl.USER_AGENTS and agents[1] is None
    assert sessions[1].get.call_args.kwargs.get("proxy") == PROXY
    assert resultat is not None and resultat["url_source"] == URL_IMAGE
    assert os.path.getsize(tmp_path / "images" / "fournisseur-403.fr" / resultat["main"]) > 0


def test_logo_403_puis_200(tmp_path, monkeypatch):
    import core.downloader as dl
    d = _downloader(monkeypatch, tmp_path, proxy_url=PROXY)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 60"><rect/></svg>'
    payload = {"domaine": "fournisseur-403.fr", "url_logo": "https://www.fournisseur-403.fr/logo.svg", "key": "logo-principal"}
    sessions = [_session(403), _session(200, svg)]

    with patch("aiohttp.ClientSession", side_effect=sessions) as client_session:
        resultat = asyncio.run(d.process_logo_download(payload))

    agents = _agents(client_session)
    assert len(agents) == 2 and agents[0] in dl.USER_AGENTS and agents[1] is None
    assert sessions[1].get.call_args.kwargs.get("proxy") == PROXY
    assert resultat is not None and resultat["key"] == "logo-principal"
    assert os.path.exists(tmp_path / "images" / "fournisseur-403.fr" / resultat["hosted_path"])
