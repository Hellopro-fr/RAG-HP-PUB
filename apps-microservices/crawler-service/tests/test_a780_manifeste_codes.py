"""A780 tâche 11 (B1) : codes de GET /html/{crawl}/{run}/manifeste, 422 du POST, clé d'URL.

Tests HTTP (TestClient) sur le routeur réel, avec le gestionnaire global : seuls les verrous
et la sonde disque sont doublés. Le démon GCS n'est PAS doublé : _retrieve_from_gcs_daemon()
lit les marqueurs .error / .done écrits sous tmp_path (délai 1 s). Datasets et tars réels sous
tmp_path ; aucun Redis, aucun réseau. Codes attendus APRÈS les tâches 9 (run absent de GCS :
404 run_inconnu) et 10 (substitut isolé : absent du manifeste ET du POST, plus de 500).
Le manifeste n'a ni corps ni paramètre de requête (router/crawler.py, get_run_manifest) : son
422 n'existe pas, celui du POST est épinglé ici.
Les vecteurs de clé sont ceux de la section T04 (copie à l'octet, contrôle t11_vecteurs.py).
"""
import hashlib
import json
import logging
import os
import tarfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.crawler_manager import GCS_OBJECT_MISSING_PREFIX, crawler_manager
from app.router import crawler as crawler_router

R_OLD = "20261201T100000Z-aaaaaaaa"
R_CUR = "20261214T100000Z-bbbbbbbb"
R_FUTURE = "20261231T100000Z-cccccccc"
URL_A = "https://www.x.fr/produit/abc"
URL_B = "https://www.x.fr/produit/def"
RUN_NAME = f"7__run__{R_OLD}"
MISSING_LINE = f"{GCS_OBJECT_MISSING_PREFIX} gs://b/crawls/{RUN_NAME}.tar.gz is absent from GCS at now"
FAILED_LINE = f"Download failed from gs://b/crawls/{RUN_NAME}.tar.gz at now"


def _err(code):
    return {"detail": {"error_code": code}}


def _write_dataset(root, pages, domain="x.fr"):
    """{root}/storage/datasets/{domain}/ : un fichier 000000001.json… par (url, content)."""
    d = os.path.join(str(root), "storage", "datasets", domain)
    os.makedirs(d, exist_ok=True)
    for i, (url, content) in enumerate(pages, start=1):
        with open(os.path.join(d, f"{i:09d}.json"), "w", encoding="utf-8") as f:
            json.dump({"url": url, "content": content}, f)
    return str(root)


def _write_run_tar(tmp_path, tar_path, pages, domain="x.fr"):
    """Tar réel aux membres storage/datasets/{domain}/… (même disposition que
    tests/test_a780_html_run.py:_write_run_tar)."""
    src = tmp_path / ("src_" + os.path.basename(str(tar_path)).replace(".", "_"))
    _write_dataset(src, pages, domain=domain)
    with tarfile.open(str(tar_path), "w:gz") as tar:
        tar.add(str(src), arcname="")
    return str(tar_path)


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Routeur réel, jeton coupé, chemins partagés sous tmp, crawl « 7 » au run courant R_CUR ;
    verrous et sonde disque doublés ; démon GCS réel (marqueurs sous tmp, délai 1 s)."""
    monkeypatch.setattr(settings, "API_KEY", None, raising=False)
    archives = tmp_path / "archives"
    requests_dir = tmp_path / "download_requests"
    results = tmp_path / "download_results"
    for d in (archives, requests_dir, results):
        d.mkdir()
    monkeypatch.setattr(settings, "ARCHIVES_SHARED_PATH", str(archives), raising=False)
    monkeypatch.setattr(settings, "DOWNLOAD_REQUESTS_PATH", str(requests_dir), raising=False)
    monkeypatch.setattr(settings, "DOWNLOAD_RESULTS_PATH", str(results), raising=False)
    monkeypatch.setattr(settings, "GCS_DOWNLOAD_TIMEOUT_SECONDS", 1, raising=False)
    state = {"lock": True, "acquired": []}

    async def _acquire(lock_key, ttl_seconds):
        state["acquired"].append(lock_key)
        return "lock" if state["lock"] else None

    async def _release(lock_key, expected_value):
        return True

    monkeypatch.setattr(crawler_manager, "_acquire_ownership_lock", _acquire, raising=False)
    monkeypatch.setattr(crawler_manager, "_release_ownership_lock", _release, raising=False)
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
    return {"client": TestClient(app), "job": job, "state": state, "tmp": tmp_path,
            "archives": archives, "requests": requests_dir, "results": results,
            "current": current}


def _manifest(env, run_id):
    return env["client"].get(f"/html/7/{run_id}/manifeste")


def _error_marker(env, line):
    """Marqueur .error tel que le démon l'écrit pour le tar du run R_OLD."""
    (env["results"] / f"{RUN_NAME}.error").write_text(line + "\n", encoding="utf-8")


def _old_tar(env, pages, domain="x.fr"):
    return _write_run_tar(env["tmp"], env["archives"] / f"{RUN_NAME}.tar.gz", pages, domain)


# --- Vecteurs de clé : _normalize_url_key() = html_sfpi_cle_url() (tâche 4) -------------
VECTEURS = (
# DEBUT vecteurs de cle A780
[
    ["HTTPS://WWW.X.FR:443/Produit/ABC/", "x.fr/Produit/ABC"],
    ["http://x.fr/a", "x.fr/a"],
    ["https://x.fr/a", "x.fr/a"],
    ["https://x.fr/a?#frag", "x.fr/a"],
    ["https://x.fr/a?b=c&d=e", "x.fr/a?b=c&d=e"],
    ["https://x.fr/références/", "x.fr/références"],
    ["https://user:pass@x.fr/a", "x.fr/a"],
    ["www.x.fr/a/", "www.x.fr/a"],
    ["", ""],
    ["  https://x.fr/a/  ", "x.fr/a"],
    ["//WWW.X.FR/a", "x.fr/a"],
    ["https://x.fr", "x.fr"],
    ["https://x.fr/", "x.fr"],
    ["https://x.fr/a///", "x.fr/a"],
    ["https://x.fr/a?b=/", "x.fr/a?b="],
    ["https://x.fr/A/B?Q=1#x", "x.fr/A/B?Q=1"],
    ["https://x.fr:8080", "x.fr"],
    ["https://u@www.x.fr:80/a", "x.fr/a"],
    ["/produit/a/", "/produit/a"],
    ["x.fr/a#frag", "x.fr/a"],
    ["https://x.fr/a%20b?c=%C3%A9", "x.fr/a%20b?c=%C3%A9"],
    ["ftp://www.x.fr/a", "x.fr/a"],
    ["https://x.fr/a?b=c?d", "x.fr/a?b=c?d"],
    ["https://www.x.fr?b=1", "x.fr?b=1"],
    ["https://x.fr:/a", "x.fr:/a"],
    ["https://a@b@x.fr/a", "b@x.fr/a"],
    ["WWW.X.FR/A/", "WWW.X.FR/A"]
]
# FIN vecteurs de cle A780
)


def test_vectors_block_shape():
    assert len(VECTEURS) == 27
    assert all(len(v) == 2 and all(isinstance(s, str) for s in v) for v in VECTEURS)


@pytest.mark.parametrize("entree,cle", VECTEURS, ids=[f"v{n:02d}" for n in range(1, 28)])
def test_normalize_url_key_vectors(entree, cle):
    assert crawler_manager._normalize_url_key(entree) == cle


# --- 404 -----------------------------------------------------------------------------------

def test_manifest_donnees_introuvables_current_run(env):
    resp = _manifest(env, R_CUR)
    assert resp.status_code == 404
    assert resp.json() == _err("donnees_introuvables")


def test_manifest_donnees_introuvables_old_run(env):
    """Tar de l'ancien run sans dataset du domaine du crawl."""
    _old_tar(env, [(URL_A, "<html>Y</html>")], domain="y.fr")
    resp = _manifest(env, R_OLD)
    assert resp.status_code == 404
    assert resp.json() == _err("donnees_introuvables")


@pytest.mark.parametrize("run_id", ["pas-un-run", R_FUTURE, "20261214T100000Z-bbbbbbb"])
def test_manifest_run_inconnu_forms(env, run_id):
    resp = _manifest(env, run_id)
    assert resp.status_code == 404
    assert resp.json() == _err("run_inconnu")
    assert env["state"]["acquired"] == [] and list(env["requests"].iterdir()) == []


@pytest.mark.parametrize("blob_run_id", [R_CUR, None], ids=["blob_with_run_id", "blob_without_run_id"])
def test_manifest_run_missing_from_gcs_is_run_inconnu(env, blob_run_id):
    """Tâche 9 (T09.md, Step 2.2, test_manifest_run_missing_from_gcs_is_run_inconnu) : objet
    absent de GCS (marqueur NOT_FOUND du démon) => 404 run_inconnu, blob avec ou sans run_id."""
    if blob_run_id is None:
        env["job"].pop("run_id")
    _error_marker(env, MISSING_LINE)
    resp = _manifest(env, R_OLD)
    assert resp.status_code == 404
    assert resp.json() == _err("run_inconnu")
    assert not (env["results"] / f"{RUN_NAME}.error").exists()


# --- 409 -----------------------------------------------------------------------------------

def test_manifest_409_old_run_lock_held(env):
    env["state"]["lock"] = False
    resp = _manifest(env, R_OLD)
    assert resp.status_code == 409
    assert resp.json() == _err("extraction_en_cours")
    assert list(env["requests"].iterdir()) == []


def test_manifest_409_current_run_archived_lock_held(env):
    """Crawl archivé sans données locales, verrou de désarchivage tenu : 409, aucun rapatriement."""
    env["job"]["status"] = "archived"
    env["state"]["lock"] = False
    resp = _manifest(env, R_CUR)
    assert resp.status_code == 409
    assert resp.json() == _err("extraction_en_cours")
    assert list(env["requests"].iterdir()) == []


# --- 502, 503, 504 -------------------------------------------------------------------------

def test_manifest_502_download_failure(env):
    _error_marker(env, FAILED_LINE)
    resp = _manifest(env, R_OLD)
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert isinstance(detail, str)
    assert detail.startswith(f"GCS download failed for '{RUN_NAME}': Download failed from ")
    assert not (env["results"] / f"{RUN_NAME}.error").exists()


def test_manifest_502_extract_failed(env):
    """Tar de run illisible : 502 EXTRACT_FAILED, aucun dossier d'extraction laissé."""
    (env["archives"] / f"{RUN_NAME}.tar.gz").write_bytes(b"pas une archive")
    resp = _manifest(env, R_OLD)
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert detail["error_code"] == "EXTRACT_FAILED" and "exception" in detail
    runs = env["results"] / "html_runs"
    assert not (runs / RUN_NAME).exists() and not (runs / f"{RUN_NAME}.partial").exists()


def test_manifest_503_insufficient_disk_space(env, monkeypatch):
    tar = _old_tar(env, [(URL_A, "<html>OLD</html>")])
    assert os.path.getsize(tar) * 2 < 500 * 1024 * 1024
    monkeypatch.setattr(crawler_manager, "_get_archives_disk_state",
                        lambda path: {"free_bytes": 1}, raising=False)
    resp = _manifest(env, R_OLD)
    assert resp.status_code == 503
    assert resp.json() == {"detail": {"error_code": "INSUFFICIENT_DISK_SPACE",
                                      "required_bytes": 500 * 1024 * 1024,
                                      "available_bytes": 1}}
    assert not (env["results"] / "html_runs" / RUN_NAME).exists()


def test_manifest_504_download_daemon_not_running(env):
    resp = _manifest(env, R_OLD)
    assert resp.status_code == 504
    detail = resp.json()["detail"]
    assert isinstance(detail, str)
    assert detail.startswith(f"GCS download timed out after 1s for '{RUN_NAME}'")
    assert not (env["requests"] / f"{RUN_NAME}.request").exists()


# --- ancien run : 200 ----------------------------------------------------------------------

def _expected_entries(pages):
    out = []
    for url, content in sorted(pages, key=lambda p: crawler_manager._normalize_url_key(p[0])):
        data = content.encode("utf-8")
        out.append({"url": url, "cle": crawler_manager._normalize_url_key(url),
                    "sha256": hashlib.sha256(data).hexdigest(), "taille": len(data)})
    return out


def test_manifest_old_run_reads_its_own_local_tar_once(env):
    _write_dataset(env["current"], [(URL_A, "<html>NEW</html>")])
    old_pages = [(URL_B, "<p>é</p>"), (URL_A, "<html>OLD</html>")]
    tar = _old_tar(env, old_pages)
    first = _manifest(env, R_OLD)
    assert first.status_code == 200
    assert first.json() == {"crawl_id": "7", "run_id": R_OLD, "pages": _expected_entries(old_pages)}
    assert list(env["requests"].iterdir()) == []
    os.remove(tar)
    second = _manifest(env, R_OLD)
    assert second.json() == first.json()
    assert len(env["state"]["acquired"]) == 1  # 2e appel : cache .complete, sans verrou
    cur = _manifest(env, R_CUR).json()["pages"]
    assert cur == _expected_entries([(URL_A, "<html>NEW</html>")])


def test_manifest_old_run_from_gcs_cleans_the_download(env):
    """Tar présent côté démon (marqueur .done) : lu, puis supprimé après usage."""
    pages = [(URL_A, "<html>GCS</html>")]
    _write_run_tar(env["tmp"], env["results"] / f"{RUN_NAME}.tar.gz", pages)
    (env["results"] / f"{RUN_NAME}.done").write_text("", encoding="utf-8")
    resp = _manifest(env, R_OLD)
    assert resp.status_code == 200
    assert resp.json()["pages"] == _expected_entries(pages)
    assert not (env["results"] / f"{RUN_NAME}.tar.gz").exists()
    assert not (env["results"] / f"{RUN_NAME}.done").exists()
    assert (env["results"] / "html_runs" / RUN_NAME / ".complete").is_file()


# --- tâche 10 : substitut isolé ------------------------------------------------------------

def test_manifest_and_post_agree_on_a_non_encodable_page(env, caplog):
    """Tâche 10 (T10.md, But (1) et Step 3.4-3.5) : fiche au substitut isolé absente du manifeste
    ET du POST (url_absente), réponses 200 sérialisables (plus de 500)."""
    bad = "<html>" + chr(0xD800) + "</html>"
    _write_dataset(env["current"], [(URL_A, "<html>ok</html>"), (URL_B, bad)])
    caplog.set_level(logging.WARNING)
    man = _manifest(env, R_CUR)
    assert man.status_code == 200
    assert man.json()["pages"] == _expected_entries([(URL_A, "<html>ok</html>")])
    post = env["client"].post(f"/html/7/{R_CUR}", json={"urls": [URL_B, URL_A]})
    assert post.status_code == 200
    assert post.json()["pages"] == [
        {"url": URL_B, "etat": "introuvable", "code": "url_absente", "html": None},
        {"url": URL_A, "etat": "present", "code": None, "html": "<html>ok</html>"},
    ]
    assert "HTML_PAGE_NOT_ENCODABLE" in caplog.text


# --- 422 du POST ---------------------------------------------------------------------------

@pytest.mark.parametrize("body", [{}, {"urls": "pas-une-liste"}, {"urls": None}],
                         ids=["sans_urls", "urls_chaine", "urls_null"])
def test_post_422_invalid_body(env, body):
    resp = env["client"].post(f"/html/7/{R_CUR}", json=body)
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], list) and resp.json()["detail"]
    assert env["state"]["acquired"] == [] and list(env["requests"].iterdir()) == []
