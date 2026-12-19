"""A780 tâche 9 (U3c, Minor 15) : tar de run absent de GCS, ou blob sans run_id => 404 run_inconnu.

Côté service : le VRAI _retrieve_from_gcs_daemon() lit des marqueurs écrits sous tmp_path
(aucun démon, aucun Redis, aucun réseau). Côté démon : download_error_line() de
tools/download_daemon.sh, sourcé par bash avec un gcloud factice. Le littéral NOT_FOUND:
est le même des deux côtés (test_daemon_writes_prefix_and_uses_helper).
"""
import asyncio
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.crawler_manager import (
    GCS_OBJECT_MISSING_PREFIX,
    GcsObjectMissingError,
    crawler_manager,
)
from app.router import crawler as crawler_router

R_OLD = "20261201T100000Z-aaaaaaaa"
R_CUR = "20261214T100000Z-bbbbbbbb"
URL_A = "https://www.x.fr/produit/abc"
RUN_NAME = f"7__run__{R_OLD}"
DAEMON = Path(__file__).resolve().parents[3] / "tools" / "download_daemon.sh"
MISSING_LINE = f"{GCS_OBJECT_MISSING_PREFIX} gs://b/crawls/{RUN_NAME}.tar.gz is absent from GCS at now"
FAILED_LINE = f"Download failed from gs://b/crawls/{RUN_NAME}.tar.gz at now"
RUN_INCONNU = {"detail": {"error_code": "run_inconnu"}}

RUNNER = (
    "#!/bin/bash\n"
    'BIN="$1"; DAEMON_SH="$2"; URL="$3"\n'
    "if command -v cygpath >/dev/null 2>&1; then\n"
    '    BIN="$(cygpath -u "$BIN")"; DAEMON_SH="$(cygpath -u "$DAEMON_SH")"\n'
    "fi\n"
    'export PATH="$BIN:$PATH"\n'
    'source "$DAEMON_SH" --source-functions-only\n'
    'download_error_line "$URL"\n'
)
FAKE_GCLOUD = (
    "#!/bin/bash\n"
    "# storage ls URL : object present when the URL contains 'present'\n"
    'if [ "$2" = "ls" ]; then\n'
    '    case "$3" in\n'
    "        *present*) exit 0 ;;\n"
    "        *) exit 1 ;;\n"
    "    esac\n"
    "fi\n"
    "exit 1\n"
)


def _write_run_tar(tmp_path, tar_path, pages, domain="x.fr"):
    """Tar réel aux membres storage/datasets/{domain}/… (même disposition que
    tests/test_a780_html_run.py:_write_run_tar)."""
    src = tmp_path / "src_run"
    d = src / "storage" / "datasets" / domain
    d.mkdir(parents=True)
    for i, (url, content) in enumerate(pages, start=1):
        with open(d / f"{i:09d}.json", "w", encoding="utf-8") as f:
            json.dump({"url": url, "content": content}, f)
    with tarfile.open(str(tar_path), "w:gz") as tar:
        tar.add(str(src), arcname="")
    return str(tar_path)


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Routeur réel, jeton coupé, verrous et sonde disque doublés ; le démon GCS n'est
    PAS doublé : _retrieve_from_gcs_daemon() lit les marqueurs sous tmp_path (délai 5 s)."""
    monkeypatch.setattr(settings, "API_KEY", None, raising=False)
    archives = tmp_path / "archives"
    requests_dir = tmp_path / "download_requests"
    results = tmp_path / "download_results"
    for d in (archives, requests_dir, results):
        d.mkdir()
    monkeypatch.setattr(settings, "ARCHIVES_SHARED_PATH", str(archives), raising=False)
    monkeypatch.setattr(settings, "DOWNLOAD_REQUESTS_PATH", str(requests_dir), raising=False)
    monkeypatch.setattr(settings, "DOWNLOAD_RESULTS_PATH", str(results), raising=False)
    monkeypatch.setattr(settings, "GCS_DOWNLOAD_TIMEOUT_SECONDS", 5, raising=False)

    async def _acquire(lock_key, ttl_seconds):
        return "lock"

    async def _release(lock_key, expected_value):
        return True

    monkeypatch.setattr(crawler_manager, "_acquire_ownership_lock", _acquire, raising=False)
    monkeypatch.setattr(crawler_manager, "_release_ownership_lock", _release, raising=False)
    monkeypatch.setattr(crawler_manager, "_get_archives_disk_state",
                        lambda path: {"free_bytes": None}, raising=False)
    job = {"crawl_id": "7", "status": "finished", "domain": "x.fr",
           "storage_path": str(tmp_path / "current"), "run_id": R_CUR}
    app = FastAPI()
    app.include_router(crawler_router.router)

    async def _job(crawl_id: str):
        return job

    app.dependency_overrides[crawler_router.get_html_job] = _job
    return {"client": TestClient(app), "job": job, "tmp": tmp_path,
            "archives": archives, "results": results}


def _error_marker(env, line):
    """Marqueur .error tel que le démon l'écrit pour le tar du run R_OLD."""
    (env["results"] / f"{RUN_NAME}.error").write_text(line + "\n", encoding="utf-8")


def test_post_run_missing_from_gcs_is_run_inconnu(env):
    _error_marker(env, MISSING_LINE)
    resp = env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]})
    assert resp.status_code == 404
    assert resp.json() == RUN_INCONNU
    assert not (env["results"] / f"{RUN_NAME}.error").exists()


def test_manifest_run_missing_from_gcs_is_run_inconnu(env):
    _error_marker(env, MISSING_LINE)
    resp = env["client"].get(f"/html/7/{R_OLD}/manifeste")
    assert resp.status_code == 404
    assert resp.json() == RUN_INCONNU


def test_download_failure_stays_502(env):
    _error_marker(env, FAILED_LINE)
    resp = env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]})
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert isinstance(detail, str)
    assert detail.startswith(f"GCS download failed for '{RUN_NAME}': Download failed from ")


def test_blob_without_run_id_missing_tar_is_run_inconnu(env):
    """Minor 15 / U9 : blob sans run_id (antérieur à A780 ou reconstruit) et tar absent."""
    env["job"].pop("run_id")
    _error_marker(env, MISSING_LINE)
    resp = env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]})
    assert resp.status_code == 404
    assert resp.json() == RUN_INCONNU
    _error_marker(env, MISSING_LINE)
    resp = env["client"].get(f"/html/7/{R_OLD}/manifeste")
    assert resp.status_code == 404
    assert resp.json() == RUN_INCONNU


def test_blob_without_run_id_local_tar_still_served(env):
    """Non-régression : un tar de run présent en copie locale reste lu, blob sans run_id."""
    env["job"].pop("run_id")
    _write_run_tar(env["tmp"], env["archives"] / f"{RUN_NAME}.tar.gz", [(URL_A, "<html>L</html>")])
    resp = env["client"].post(f"/html/7/{R_OLD}", json={"urls": [URL_A]})
    assert resp.status_code == 200
    assert resp.json()["pages"][0]["html"] == "<html>L</html>"


def test_other_callers_keep_502(env):
    """Les appelants hors lecture par run attrapent HTTPException : statut 502 inchangé."""
    _error_marker(env, MISSING_LINE)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(crawler_manager._retrieve_from_gcs_daemon(RUN_NAME))
    assert type(exc_info.value) is GcsObjectMissingError
    assert exc_info.value.status_code == 502


def test_daemon_writes_prefix_and_uses_helper():
    text = DAEMON.read_text(encoding="utf-8")
    assert f'echo "{GCS_OBJECT_MISSING_PREFIX} $source_url is absent from GCS at $(date)"' in text
    assert 'download_error_line "$source_url" > "$error_marker"' in text
    assert 'echo "Download failed from $source_url at $(date)" > "$error_marker"' not in text


def _bash():
    """bash de Git sous Windows (jamais celui de WSL sous System32), sinon celui du PATH."""
    if os.name == "nt":
        for cand in ("C:/Program Files/Git/bin/bash.exe", "C:/Program Files/Git/usr/bin/bash.exe"):
            if os.path.isfile(cand):
                return cand
        pytest.fail("bash de Git introuvable sous C:/Program Files/Git")
    found = shutil.which("bash")
    if not found:
        pytest.fail("bash introuvable dans le PATH")
    return found


@pytest.mark.parametrize("url,prefix", [
    ("gs://b/crawls/present.tar.gz", "Download failed from gs://b/crawls/present.tar.gz at "),
    ("gs://b/crawls/absent.tar.gz",
     f"{GCS_OBJECT_MISSING_PREFIX} gs://b/crawls/absent.tar.gz is absent from GCS at "),
], ids=["present", "absent"])
def test_daemon_error_line_missing_vs_failure(tmp_path, url, prefix):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gcloud = bin_dir / "gcloud"
    gcloud.write_bytes(FAKE_GCLOUD.encode("utf-8"))
    os.chmod(gcloud, 0o755)
    runner = tmp_path / "run.sh"
    runner.write_bytes(RUNNER.encode("utf-8"))
    env = dict(os.environ, GCS_BUCKET_NAME="b",
               DOWNLOAD_REQUESTS_PATH=(tmp_path / "req").as_posix(),
               DOWNLOAD_RESULTS_PATH=(tmp_path / "res").as_posix(),
               MOVE_REQUESTS_PATH=(tmp_path / "mreq").as_posix(),
               MOVE_RESULTS_PATH=(tmp_path / "mres").as_posix())
    out = subprocess.run([_bash(), runner.as_posix(), bin_dir.as_posix(), DAEMON.as_posix(), url],
                         capture_output=True, text=True, cwd=str(tmp_path), env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.splitlines()
    assert len(lines) == 1, out.stdout
    assert lines[0].startswith(prefix), lines[0]
