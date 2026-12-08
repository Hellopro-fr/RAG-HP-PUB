"""
Le mot de passe du proxy ne doit jamais sortir du service.

Cas réel (A659, 2026-12-08) : une erreur aiohttp du proxy Apify porte l'URL du proxy
avec son userinfo ; `_classify_network_error()` la recopiait telle quelle dans le
texte rangé dans errors.json (servi par une route GET) et dans les logs.
Forme réelle lue dans un errors.json (mot de passe masqué) :
    Erreur réseau: 590, message='UPSTREAM503', url='http://auto:<pw>@proxy.apify.com:8000'
"""

import asyncio
import logging
import secrets

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from conftest import _patch_package_imports

# Valeur factice tirée à chaque run : aucun mot de passe réel ni figé dans le dépôt.
SECRET = "apify_proxy_" + secrets.token_hex(8)
PROXY = f"http://auto:{SECRET}@proxy.apify.com:8000"
MASKED = "http://auto:***@proxy.apify.com:8000"


def _proxy_error(status=590, message="UPSTREAM503"):
    """Exception aiohttp réelle, dont le texte porte l'URL du proxy (real_url)."""
    info = aiohttp.RequestInfo(
        URL("https://www.as-up.fr/img/a.jpg"),
        "GET",
        CIMultiDictProxy(CIMultiDict()),
        URL(PROXY),
    )
    return aiohttp.ClientHttpProxyError(info, (), status=status, message=message)


def test_real_aiohttp_proxy_error_text_carries_the_password():
    # Garde de l'oracle : sans masquage, la fuite existe bien dans str(exc).
    assert SECRET in str(_proxy_error())


def test_classify_masks_proxy_password_in_reason():
    from core.downloader import _classify_network_error

    reason, categorie, severite = _classify_network_error(_proxy_error())

    assert SECRET not in reason
    assert MASKED in reason
    assert "590" in reason and "UPSTREAM503" in reason
    assert (categorie, severite) == ("network", "warning")


@pytest.mark.parametrize(
    "text",
    [
        f"DNS lookup failed via {PROXY}",
        f"Cannot connect to host via {PROXY}",
        f"ssl handshake failed via {PROXY}",
    ],
)
def test_classify_masks_password_in_every_branch(text):
    from core.downloader import _classify_network_error

    reason, _cat, _sev = _classify_network_error(Exception(text))

    assert SECRET not in reason
    assert MASKED in reason


def test_classify_masks_any_scheme_and_user():
    from core.downloader import _classify_network_error

    text = "boom socks5://bob:p4ss-w0rd@10.0.0.1:1080 and https://u:v@h.example/x"
    reason, _cat, _sev = _classify_network_error(Exception(text))

    assert "p4ss-w0rd" not in reason
    assert "socks5://bob:***@10.0.0.1:1080" in reason
    assert "https://u:***@h.example/x" in reason


@pytest.mark.parametrize(
    "text",
    [
        "Cannot connect to host www.lap.paris:443 ssl:True "
        "[SSLCertVerificationError: certificate verify failed]",
        "Erreur sur https://example.com/img/a:b@2x.jpg",
        "Erreur sur http://user@host.example/a.jpg",
        "Erreur sur https://example.com:8443/a.jpg",
    ],
)
def test_classify_leaves_text_without_credentials_unchanged(text):
    from core.downloader import _classify_network_error

    reason, _cat, _sev = _classify_network_error(Exception(text))

    assert text in reason


def test_generic_proxy_url_is_masked_in_startup_log(monkeypatch, caplog):
    _patch_package_imports(monkeypatch)
    import core.downloader as dl

    monkeypatch.delenv("APIFY_PROXY", raising=False)
    monkeypatch.setenv("PROXY_URL", PROXY)

    with caplog.at_level(logging.INFO, logger=dl.logger.name):
        d = dl.Downloader()

    assert d.proxy_url == PROXY  # la connexion garde le vrai mot de passe
    assert SECRET not in caplog.text
    assert MASKED in caplog.text


def test_download_failure_log_and_returned_reason_are_masked(
    monkeypatch, tmp_path, caplog
):
    _patch_package_imports(monkeypatch)
    import core.downloader as dl
    from unittest.mock import MagicMock

    d = dl.Downloader.__new__(dl.Downloader)
    d.image_processor = MagicMock()
    d.proxy_password = SECRET
    d.proxy_url = PROXY

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, **kwargs):
            raise _proxy_error()

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(dl.aiohttp, "ClientSession", _FakeSession)
    monkeypatch.setattr(dl.asyncio, "sleep", _no_sleep)

    with caplog.at_level(logging.WARNING, logger=dl.logger.name):
        result = asyncio.run(
            d.download_and_process(
                "https://www.as-up.fr/img/a.jpg",
                "as-up.fr",
                "151417",
                "produit",
                storage_base=str(tmp_path),
            )
        )

    assert result["status"] == "error"
    assert SECRET not in result["reason"]
    assert MASKED in result["reason"]
    assert "Error downloading" in caplog.text
    assert SECRET not in caplog.text
