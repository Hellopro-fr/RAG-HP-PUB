"""A780 tâche 7 : routes /html (jeton X-API-Key, codes E3, POST par run, manifeste).

Tests HTTP (TestClient) sur le routeur réel. Le manager est l'instance globale ;
seuls ses verrous, le démon GCS et la sonde disque sont doublés. Datasets et tars
réels sous tmp_path ; aucun Redis, aucun réseau.
"""
import hashlib
import json
import os
import tarfile
import time
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.crawler_manager import crawler_manager
from app.router import crawler as crawler_router

R_OLD = "20261201T100000Z-aaaaaaaa"
R_CUR = "20261214T100000Z-bbbbbbbb"
R_FUTURE = "20261231T100000Z-cccccccc"
URL_A = "https://www.x.fr/produit/abc"
URL_B = "https://www.x.fr/produit/def"

ROUTES_7 = [
    ("get", "/html/7", {"params": {"url": URL_A}}),
    ("post", f"/html/7/{R_CUR}", {"json": {"urls": [URL_A]}}),
    ("get", f"/html/7/{R_CUR}/manifeste", {}),
]
ROUTES_999 = [
    ("get", "/html/999", {"params": {"url": URL_A}}),
    ("post", f"/html/999/{R_CUR}", {"json": {"urls": [URL_A]}}),
    ("get", f"/html/999/{R_CUR}/manifeste", {}),
]


def _write_dataset(root, pages, domain="x.fr", index=None):
    """{root}/storage/datasets/{domain}/ : un fichier 000000001.json… par (url, content),
    html_index.json optionnel au format de buildHtmlIndex(). Rend root."""
    d = os.path.join(str(root), "storage", "datasets", domain)
    os.makedirs(d, exist_ok=True)
    for i, (url, content) in enumerate(pages, start=1):
        with open(os.path.join(d, f"{i:09d}.json"), "w", encoding="utf-8") as f:
            json.dump({"url": url, "content": content}, f)
    if index is not None:
        with open(os.path.join(d, "html_index.json"), "w", encoding="utf-8") as f:
            json.dump({"version": "1.0", "domain": domain, "index": index}, f)
    return str(root)


def _write_run_tar(tmp_path, tar_path, pages, domain="x.fr"):
    """Tar réel aux membres storage/datasets/{domain}/… (disposition de
    _generate_archive_sync, comme tests/test_html_endpoint.py:_build_archive_tar)."""
    src = tmp_path / ("src_" + os.path.basename(str(tar_path)).replace(".", "_"))
    _write_dataset(src, pages, domain=domain)
    with tarfile.open(str(tar_path), "w:gz") as tar:
        tar.add(str(src), arcname="")
    return str(tar_path)


def _call(client, method, path, kwargs, headers=None):
    if headers is not None:
        kwargs = dict(kwargs, headers=headers)
    return getattr(client, method)(path, **kwargs)


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Routeur réel, jeton coupé, chemins partagés sous tmp, crawl « 7 » au run courant
    R_CUR ; verrous, démon GCS et sonde disque doublés sur l'instance globale."""
    monkeypatch.setattr(settings, "API_KEY", None, raising=False)
    archives = tmp_path / "archives"
    results = tmp_path / "download_results"
    archives.mkdir()
    results.mkdir()
    monkeypatch.setattr(settings, "ARCHIVES_SHARED_PATH", str(archives), raising=False)
    monkeypatch.setattr(settings, "DOWNLOAD_RESULTS_PATH", str(results), raising=False)
    state = {"lock": True, "acquired": [], "retrieved": []}

    async def _acquire(lock_key, ttl_seconds):
        state["acquired"].append(lock_key)
        return "lock" if state["lock"] else None

    async def _release(lock_key, expected_value):
        return True

    async def _retrieve(name):
        state["retrieved"].append(name)
        raise HTTPException(status_code=502, detail=f"GCS download failed for '{name}'")

    monkeypatch.setattr(crawler_manager, "_acquire_ownership_lock", _acquire, raising=False)
    monkeypatch.setattr(crawler_manager, "_release_ownership_lock", _release, raising=False)
    monkeypatch.setattr(crawler_manager, "_retrieve_from_gcs_daemon", _retrieve, raising=False)
    monkeypatch.setattr(crawler_manager, "_get_archives_disk_state",
                        lambda path: {"free_bytes": None}, raising=False)
    current = tmp_path / "current"
    job = {"crawl_id": "7", "status": "finished", "domain": "x.fr",
           "storage_path": str(current), "run_id": R_CUR}
    app = FastAPI()
    app.include_router(crawler_router.router)

    async def _job(crawl_id: str):
        return job

    app.dependency_overrides[crawler_router.get_html_job] = _job
    return {"client": TestClient(app), "app": app, "job": job, "state": state,
            "tmp": tmp_path, "archives": archives, "results": results, "current": current}


def _unknown_crawl(env, monkeypatch):
    """Vraie dépendance : ni Redis (get_json -> None) ni dossier de stockage."""
    env["app"].dependency_overrides.clear()
    monkeypatch.setattr(crawler_router.cache_service, "get_json",
                        AsyncMock(return_value=None), raising=False)
    monkeypatch.setattr(settings, "CRAWLER_STORAGE_PATH", str(env["tmp"] / "empty"), raising=False)


# --- E6 : jeton --------------------------------------------------------------------

@pytest.mark.parametrize("method,path,kwargs", ROUTES_7)
def test_routes_require_api_key(env, monkeypatch, method, path, kwargs):
    _write_dataset(env["current"], [(URL_A, "<html>A</html>")])
    monkeypatch.setattr(settings, "API_KEY", "sekret", raising=False)
    client = env["client"]
    assert _call(client, method, path, kwargs).status_code == 401
    assert _call(client, method, path, kwargs, {"X-API-Key": "faux"}).status_code == 401
    assert _call(client, method, path, kwargs, {"X-API-Key": "sekret"}).status_code == 200


def test_api_key_checked_before_crawl_lookup(env, monkeypatch):
    """Crawl inconnu sans jeton : 401, jamais 404 (le jeton est jugé d'abord)."""
    monkeypatch.setattr(settings, "API_KEY", "sekret", raising=False)
    _unknown_crawl(env, monkeypatch)
    assert env["client"].get("/html/999", params={"url": URL_A}).status_code == 401


# --- E3 : codes distincts ------------------------------------------------------------

@pytest.mark.parametrize("method,path,kwargs", ROUTES_999)
def test_crawl_inconnu(env, monkeypatch, method, path, kwargs):
    _unknown_crawl(env, monkeypatch)
    resp = _call(env["client"], method, path, kwargs)
    assert resp.status_code == 404
    assert resp.json() == {"detail": {"error_code": "crawl_inconnu"}}


def test_get_donnees_introuvables(env):
    resp = env["client"].get("/html/7", params={"url": URL_A})
    assert resp.status_code == 404
    assert resp.json() == {"detail": {"error_code": "donnees_introuvables"}}


def test_get_url_absente(env):
    _write_dataset(env["current"], [(URL_A, "<html>A</html>")])
    resp = env["client"].get("/html/7", params={"url": URL_B})
    assert resp.status_code == 404
    assert resp.json() == {"detail": {"error_code": "url_absente"}}


def test_get_extraction_en_cours(env):
    """Crawl archivé sans données locales, verrou tenu ailleurs : 409, aucun rapatriement."""
    env["job"]["status"] = "archived"
    env["state"]["lock"] = False
    resp = env["client"].get("/html/7", params={"url": URL_A})
    assert resp.status_code == 409
    assert resp.json() == {"detail": {"error_code": "extraction_en_cours"}}
    assert env["state"]["retrieved"] == []


def test_get_200_unchanged(env):
    _write_dataset(env["current"], [(URL_A, "<html>A</html>")])
    resp = env["client"].get("/html/7", params={"url": "http://x.fr/produit/abc/"})
    assert resp.status_code == 200
    assert resp.json() == {"url": "http://x.fr/produit/abc/", "content": "<html>A</html>"}


# --- E4 : POST par run ---------------------------------------------------------------

def test_post_current_run_pages_in_order(env):
    _write_dataset(env["current"], [(URL_A, "<html>A</html>"), (URL_B, "")])
    urls = [URL_B, "https://x.fr/absente", "http://x.fr/produit/abc/", URL_B]
    resp = env["client"].post(f"/html/7/{R_CUR}", json={"urls": urls})
    assert resp.status_code == 200
    assert resp.json() == {"crawl_id": "7", "run_id": R_CUR, "pages": [
        {"url": URL_B, "etat": "present", "code": None, "html": ""},
        {"url": "https://x.fr/absente", "etat": "introuvable", "code": "url_absente", "html": None},
        {"url": "http://x.fr/produit/abc/", "etat": "present", "code": None, "html": "<html>A</html>"},
        {"url": URL_B, "etat": "present", "code": None, "html": ""},
    ]}
    assert env["state"]["acquired"] == [] and env["state"]["retrieved"] == []


@pytest.mark.parametrize("run_id", ["pas-un-run", R_FUTURE, "20261214T100000Z-bbbbbbb"])
def test_post_run_inconnu_without_disk_or_gcs(env, run_id):
    resp = env["client"].post(f"/html/7/{run_id}", json={"urls": [URL_A]})
    assert resp.status_code == 404
    assert resp.json() == {"detail": {"error_code": "run_inconnu"}}
    assert env["state"]["acquired"] == [] and env["state"]["retrieved"] == []


def test_post_old_run_reads_its_own_tar_once(env):
    _write_dataset(env["current"], [(URL_A, "<html>NEW</html>")])
    tar = env["archives"] / f"7__run__{R_OLD}.tar.gz"
    _write_run_tar(env["tmp"], tar, [(URL_A, "<html>OLD</html>")])
    first = env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]})
    assert first.status_code == 200
    assert first.json()["pages"][0]["html"] == "<html>OLD</html>"
    assert env["state"]["retrieved"] == []
    os.remove(str(tar))
    second = env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]})
    assert second.json()["pages"][0]["html"] == "<html>OLD</html>"
    assert len(env["state"]["acquired"]) == 1  # 2e appel : cache .complete, sans verrou
    cur = env["client"].post(f"/html/7/{R_CUR}", json={"urls": [URL_A]})
    assert cur.json()["pages"][0]["html"] == "<html>NEW</html>"


def test_post_old_run_from_gcs_cleans_download(env, monkeypatch):
    name = f"7__run__{R_OLD}"
    dl = env["results"] / f"{name}.tar.gz"

    async def _retrieve(n):
        env["state"]["retrieved"].append(n)
        _write_run_tar(env["tmp"], dl, [(URL_A, "<html>GCS</html>")])
        return str(dl)

    monkeypatch.setattr(crawler_manager, "_retrieve_from_gcs_daemon", _retrieve, raising=False)
    resp = env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]})
    assert resp.status_code == 200
    assert resp.json()["pages"][0]["html"] == "<html>GCS</html>"
    assert env["state"]["retrieved"] == [name]
    assert not dl.exists()


def test_post_old_run_gcs_failure_stays_5xx(env):
    """Décision U3c : tar absent de GCS = même .error que la panne ⇒ 502 ; run_inconnu = run inconnu de Redis seulement."""
    resp = env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]})
    assert resp.status_code == 502
    assert env["state"]["retrieved"] == [f"7__run__{R_OLD}"]


def test_post_old_run_lock_held(env):
    env["state"]["lock"] = False
    resp = env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]})
    assert resp.status_code == 409
    assert resp.json() == {"detail": {"error_code": "extraction_en_cours"}}
    assert env["state"]["retrieved"] == []


def test_post_old_run_tar_without_domain_dataset(env):
    tar = env["archives"] / f"7__run__{R_OLD}.tar.gz"
    _write_run_tar(env["tmp"], tar, [(URL_A, "<html>Y</html>")], domain="y.fr")
    resp = env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]})
    assert resp.status_code == 404
    assert resp.json() == {"detail": {"error_code": "donnees_introuvables"}}


# --- Manifeste -----------------------------------------------------------------------

def test_manifest_run_inconnu(env):
    resp = env["client"].get(f"/html/7/{R_FUTURE}/manifeste")
    assert resp.status_code == 404
    assert resp.json() == {"detail": {"error_code": "run_inconnu"}}


def test_manifest_sha256_and_utf8_size(env):
    pages = [(URL_B, "<p>é</p>"), (URL_A, "<html>A</html>")]
    _write_dataset(env["current"], pages)
    resp = env["client"].get(f"/html/7/{R_CUR}/manifeste")
    assert resp.status_code == 200
    body = resp.json()
    assert body["crawl_id"] == "7" and body["run_id"] == R_CUR
    expected = []
    for url, content in sorted(pages, key=lambda p: crawler_manager._normalize_url_key(p[0])):
        data = content.encode("utf-8")
        expected.append({"url": url, "cle": crawler_manager._normalize_url_key(url),
                         "sha256": hashlib.sha256(data).hexdigest(), "taille": len(data)})
    assert body["pages"] == expected
    assert [p["taille"] for p in body["pages"] if p["url"] == URL_B] == [len("<p>é</p>") + 1]


def test_manifest_and_post_agree_on_duplicate_key(env):
    """Deux fichiers de même clé : html_index.json désigne le 2e ; manifeste et POST le suivent."""
    cle = crawler_manager._normalize_url_key(URL_A)
    _write_dataset(env["current"],
                   [(URL_A, "<html>V1</html>"), ("http://x.fr/produit/abc/", "<html>V2</html>")],
                   index={cle: "000000002.json"})
    man = env["client"].get(f"/html/7/{R_CUR}/manifeste").json()["pages"]
    assert [p["cle"] for p in man] == [cle]
    assert man[0]["sha256"] == hashlib.sha256(b"<html>V2</html>").hexdigest()
    page = env["client"].post(f"/html/7/{R_CUR}", json={"urls": [URL_A]}).json()["pages"][0]
    assert page["html"] == "<html>V2</html>"


def test_old_extracted_runs_are_swept(env):
    stale = env["results"] / "html_runs" / "7__run__20261101T000000Z-dddddddd"
    stale.mkdir(parents=True)
    old = time.time() - 2 * 24 * 3600
    os.utime(str(stale), (old, old))
    tar = env["archives"] / f"7__run__{R_OLD}.tar.gz"
    _write_run_tar(env["tmp"], tar, [(URL_A, "<html>OLD</html>")])
    assert env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]}).status_code == 200
    assert not stale.exists()
    assert (env["results"] / "html_runs" / f"7__run__{R_OLD}" / ".complete").is_file()
