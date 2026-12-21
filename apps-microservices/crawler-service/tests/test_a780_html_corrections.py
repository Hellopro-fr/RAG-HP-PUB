"""A780 tâche 10 : corrections crawler-service avant P4.

- Minor 12 : une fiche dont le content porte un substitut isolé est absente du
  manifeste ET du POST (url_absente) ; la réponse du POST se sérialise (plus de 500).
- M-r2-1 / M-r2-3 : _persist_terminal_webhook_request_id() ne prend ni ne pose le
  request_id sur le blob d'un autre run ; priorité blob puis copie épinglée.
- Minor 9 / M1 R1a : archive_crawl() n'adopte comme tar du run ni un tar en attente
  plus ancien que le début du run, ni le tar de crawl du repli GCS.
Aucun Redis, aucun GCS, aucun réseau.
"""
import json
import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.responses import JSONResponse

from app.core import crawler_manager
from app.core.config import settings
from app.core.crawler_manager import CrawlerManager, _run_started_epoch

RUN_ID = "20261214T150000Z-0a1b2c3d"
OTHER_RUN_ID = "20261215T090000Z-ffff0000"
RUN_NAME = f"900__run__{RUN_ID}"
RUN_START = datetime(2026, 12, 14, 15, 0, 0, tzinfo=timezone.utc).timestamp()

URL_OK = "https://x.fr/p/ok"
URL_BAD = "https://x.fr/p/bad"
# substitut isolé construit par chr() : aucun échappement dans le source
CONTENT_BAD = "<html>" + chr(0xD800) + "</html>"


# --- Minor 12 : substitut isolé ------------------------------------------------

def _dataset(tmp_path):
    d = tmp_path / "dataset"
    d.mkdir()
    # json.dumps (ensure_ascii par défaut) écrit le substitut en échappement ASCII ;
    # json.load le rend en chaîne Python, comme une fiche réelle du dataset.
    (d / "000000001.json").write_text(
        json.dumps({"url": URL_OK, "content": "<html>ok</html>"}), encoding="utf-8")
    (d / "000000002.json").write_text(
        json.dumps({"url": URL_BAD, "content": CONTENT_BAD}), encoding="utf-8")
    return str(d)


def test_post_and_manifest_agree_on_a_non_encodable_page(tmp_path, caplog):
    m = CrawlerManager.__new__(CrawlerManager)
    d = _dataset(tmp_path)
    assert m.build_run_pages(d, [URL_OK, URL_BAD]) == [
        {"url": URL_OK, "etat": "present", "code": None, "html": "<html>ok</html>"},
        {"url": URL_BAD, "etat": "introuvable", "code": "url_absente", "html": None},
    ]
    assert [p["cle"] for p in m.build_run_manifest(d)] == [m._normalize_url_key(URL_OK)]
    assert "HTML_PAGE_NOT_ENCODABLE" in caplog.text


def test_post_response_serialises_with_a_non_encodable_page(tmp_path):
    m = CrawlerManager.__new__(CrawlerManager)
    pages = m.build_run_pages(_dataset(tmp_path), [URL_BAD, URL_OK])
    # même rendu que la route : JSON ensure_ascii=False puis UTF-8 (500 avant le correctif)
    body = JSONResponse(content={"crawl_id": "900", "run_id": RUN_ID, "pages": pages}).body
    assert [p["code"] for p in json.loads(body)["pages"]] == ["url_absente", None]


# --- M-r2-1 / M-r2-3 : request_id terminal ------------------------------------

def _copy(tmp_path, **extra):
    storage = tmp_path / "storage"
    storage.mkdir(exist_ok=True)
    (storage / "_callback_payload.json").write_text("{}", encoding="utf-8")
    job = {"crawl_id": "900", "status": "finished", "domain": "x.fr",
           "storage_path": str(storage), "callback_url": "http://cb.invalid/x",
           "run_id": RUN_ID}
    job.update(extra)
    return job


def _without_rid(job):
    return {k: v for k, v in job.items() if k != "terminal_webhook_request_id"}


def _webhook_setup(monkeypatch, blob):
    """Patron de tests/test_a780_terminal_webhook_fresh.py:_setup : store = blob (None = absent)."""
    store = {} if blob is None else dict(blob)
    writes = []
    cache = MagicMock()

    async def _get(key):
        return dict(store) if store else None

    async def _set(key, value, *args, **kwargs):
        writes.append(dict(value))
        store.clear()
        store.update(value)

    cache.get_json = AsyncMock(side_effect=_get)
    cache.set_json = AsyncMock(side_effect=_set)
    monkeypatch.setattr(crawler_manager, "cache_service", cache)
    m = CrawlerManager()
    sent = []

    async def _send(url, params, crawl_id, webhook_type, *a, **k):
        sent.append(dict(params))

    m._send_webhook_with_retry = AsyncMock(side_effect=_send)
    m._send_webhook_once = AsyncMock(side_effect=_send)
    return m, store, sent, writes


async def _fire(m, job, kind):
    if kind == "success":
        await m._send_success_webhook(job)
    else:
        await m._send_stop_webhook(job, "finished")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["success", "stop"])
async def test_blob_of_another_run_neither_gives_nor_takes_the_rid(
        monkeypatch, tmp_path, kind, caplog):
    job = _copy(tmp_path)
    other = dict(job, run_id=OTHER_RUN_ID, status="running",
                 terminal_webhook_request_id="R-other")
    m, store, sent, writes = _webhook_setup(monkeypatch, other)
    await _fire(m, job, kind)
    assert sent[0]["request_id"] != "R-other"
    assert sent[0]["request_id"] == job["terminal_webhook_request_id"]
    assert store["terminal_webhook_request_id"] == "R-other"
    assert all(w.get("terminal_webhook_request_id") == "R-other" for w in writes)
    assert (f"TERMINAL_RID_NOT_PERSISTED crawl_id=900 run_id={RUN_ID} "
            f"blob_run_id={OTHER_RUN_ID}") in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["success", "stop"])
async def test_blob_rid_wins_over_the_copy_rid(monkeypatch, tmp_path, kind):
    job = _copy(tmp_path, terminal_webhook_request_id="R-copy")
    m, store, sent, _ = _webhook_setup(
        monkeypatch, dict(job, terminal_webhook_request_id="R-blob"))
    await _fire(m, job, kind)
    assert sent[0]["request_id"] == "R-blob"
    assert store["terminal_webhook_request_id"] == "R-blob"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["success", "stop"])
async def test_copy_rid_used_when_the_same_run_blob_has_none(monkeypatch, tmp_path, kind):
    job = _copy(tmp_path, terminal_webhook_request_id="R-copy")
    m, store, sent, _ = _webhook_setup(monkeypatch, _without_rid(job))
    await _fire(m, job, kind)
    assert sent[0]["request_id"] == "R-copy"
    assert store["terminal_webhook_request_id"] == "R-copy"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["success", "stop"])
async def test_blobs_without_run_id_are_the_same_run(monkeypatch, tmp_path, kind):
    job = {k: v for k, v in _copy(tmp_path).items() if k != "run_id"}
    m, store, sent, _ = _webhook_setup(
        monkeypatch, dict(job, terminal_webhook_request_id="R-blob"))
    await _fire(m, job, kind)
    assert sent[0]["request_id"] == "R-blob"
    assert store["terminal_webhook_request_id"] == "R-blob"


# --- Minor 9 / M1 R1a : tar adopté sous le run --------------------------------

class _NoHeartbeat:
    """Patron de tests/test_a780_archive_run.py : aucun Redis, aucune tâche de fond."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _finished_job(tmp_path):
    storage = tmp_path / "storage"
    dataset = storage / "storage" / "datasets" / "x.fr"
    dataset.mkdir(parents=True, exist_ok=True)
    (dataset / "000000001.json").write_text(
        '{"url": "https://x.fr/p/a", "content": "<html>a</html>"}', encoding="utf-8")
    return {"crawl_id": "900", "status": "finished", "domain": "x.fr",
            "storage_path": str(storage), "run_id": RUN_ID}


def _archive_manager(monkeypatch, tmp_path, job):
    """Patron de tests/test_a780_archive_run.py:_archive_manager (mêmes mocks)."""
    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=job)
    cache.set_json = AsyncMock()
    cache.redis_client = AsyncMock()
    cache.scan_keys_by_prefix = AsyncMock(return_value=[])
    monkeypatch.setattr(crawler_manager, "cache_service", cache)
    monkeypatch.setattr(crawler_manager, "_LockHeartbeat", _NoHeartbeat)
    archives = tmp_path / "archives"
    archives.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, "ARCHIVES_SHARED_PATH", str(archives))
    m = CrawlerManager()
    m._acquire_ownership_lock = AsyncMock(return_value="replica")
    m._release_ownership_lock = AsyncMock(return_value=True)
    m._mark_as_archived = AsyncMock()
    m._record_run_archive = AsyncMock()
    m.cleanup_temp_download = MagicMock()
    m._retrieve_from_gcs_daemon = AsyncMock(
        side_effect=crawler_manager.HTTPException(status_code=502, detail="not in GCS (test)"))
    m._get_archives_disk_state = MagicMock(return_value={"free_bytes": None})
    m._estimate_archive_required_bytes = MagicMock(return_value=0)
    m.get_status = AsyncMock(side_effect=RuntimeError("no status in this test"))
    m._read_snapshot_state = MagicMock(return_value=None)
    m._put_back_snapshot_state = MagicMock()
    m._archive_post_tar_conflict = AsyncMock(return_value=None)
    return m, archives


def test_run_started_epoch_reads_the_run_id():
    assert _run_started_epoch(RUN_ID) == RUN_START
    assert _run_started_epoch("20261214T150000Z") is None
    assert _run_started_epoch(None) is None


@pytest.mark.asyncio
async def test_pending_tar_older_than_the_run_is_not_adopted(monkeypatch, tmp_path, caplog):
    job = _finished_job(tmp_path)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    tar = archives / "900.tar.gz"
    tar.write_bytes(b"older-run-tar")
    os.utime(tar, (RUN_START - 3600, RUN_START - 3600))
    result = await m.archive_crawl(job)
    assert result["archive_status"] == "pending_upload"
    assert not (archives / f"{RUN_NAME}.tar.gz").exists()
    m._record_run_archive.assert_not_awaited()
    m._mark_as_archived.assert_not_awaited()
    assert tar.read_bytes() == b"older-run-tar"  # A780 C3 (T51) : jamais écrasé
    assert (f"RUN_ARCHIVE_NOT_ADOPTED crawl_id=900 run_id={RUN_ID} "
            f"source=pending_local") in caplog.text


@pytest.mark.asyncio
async def test_pending_tar_from_the_run_start_is_adopted(monkeypatch, tmp_path):
    job = _finished_job(tmp_path)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    tar = archives / "900.tar.gz"
    tar.write_bytes(b"same-run-tar")
    os.utime(tar, (RUN_START, RUN_START))  # borne incluse
    result = await m.archive_crawl(job)
    assert result["archive_status"] == "pending_upload"
    assert (archives / f"{RUN_NAME}.tar.gz").read_bytes() == b"same-run-tar"
    m._record_run_archive.assert_awaited_once_with("900", RUN_ID)


@pytest.mark.asyncio
async def test_gcs_fallback_tar_is_not_adopted(monkeypatch, tmp_path, caplog):
    job = {k: v for k, v in _finished_job(tmp_path).items() if k != "run_id"}
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    downloaded = tmp_path / "dl.tar.gz"
    downloaded.write_bytes(b"gcs-crawl-tar")
    m._retrieve_from_gcs_daemon = AsyncMock(return_value=str(downloaded))
    result = await m.archive_crawl(job)
    assert result["archive_status"] == "already_in_gcs"
    assert not (archives / f"{RUN_NAME}.tar.gz").exists()
    m._record_run_archive.assert_not_awaited()
    m.cleanup_temp_download.assert_called_once_with("900")
    m._mark_as_archived.assert_awaited_once_with("900")
    assert "RUN_ARCHIVE_NOT_ADOPTED" not in caplog.text
