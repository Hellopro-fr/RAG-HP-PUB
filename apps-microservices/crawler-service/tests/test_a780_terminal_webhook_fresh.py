"""A780 (fix round 2, I-3): the terminal webhooks (success, stop) re-read the job
blob before persisting terminal_webhook_request_id and write ONLY that key, so a
stash/archive write that landed after the caller's in-memory copy was taken keeps
stashed_at / run_archive / run_archive_pending. Redis simulated by a dict.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import crawler_manager
from app.core.crawler_manager import CrawlerManager

RUN_ID = "20261214T150000Z-0a1b2c3d"


def _stale_copy(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir(exist_ok=True)
    (storage / "_callback_payload.json").write_text("{}", encoding="utf-8")
    return {"crawl_id": "900", "status": "finished", "domain": "x.fr",
            "storage_path": str(storage), "callback_url": "http://cb.invalid/x",
            "run_id": RUN_ID}


def _fresh_blob(job, **extra):
    blob = dict(job)
    blob.update(extra)
    return blob


def _setup(monkeypatch, blob):
    """Store = blob (None = absent). Returns (manager, store, sent params, writes)."""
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


STASH_KEYS = {"stashed_at": "2026-12-15T10:00:00", "run_archive": {"run_id": RUN_ID},
              "run_archive_pending": True}


async def _fire(m, job, kind):
    if kind == "success":
        await m._send_success_webhook(job)
    else:
        await m._send_stop_webhook(job, "finished")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["success", "stop"])
async def test_terminal_webhook_keeps_keys_written_after_the_copy(monkeypatch, tmp_path, kind):
    job = _stale_copy(tmp_path)
    m, store, sent, _ = _setup(monkeypatch, _fresh_blob(job, **STASH_KEYS))
    await _fire(m, job, kind)
    for k, v in STASH_KEYS.items():
        assert store.get(k) == v, k
    assert store["terminal_webhook_request_id"]
    assert sent[0]["request_id"] == store["terminal_webhook_request_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["success", "stop"])
async def test_terminal_webhook_reuses_the_request_id_of_the_blob(monkeypatch, tmp_path, kind):
    job = _stale_copy(tmp_path)
    m, store, sent, _ = _setup(
        monkeypatch, _fresh_blob(job, terminal_webhook_request_id="R-existing"))
    await _fire(m, job, kind)
    assert sent[0]["request_id"] == "R-existing"
    assert store["terminal_webhook_request_id"] == "R-existing"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["success", "stop"])
async def test_terminal_webhook_does_not_recreate_a_vanished_blob(monkeypatch, tmp_path, kind):
    job = _stale_copy(tmp_path)
    m, store, sent, writes = _setup(monkeypatch, None)
    await _fire(m, job, kind)
    assert writes == []
    assert sent and sent[0]["request_id"]


@pytest.mark.asyncio
async def test_terminal_webhook_still_sends_when_the_read_fails(monkeypatch, tmp_path):
    job = _stale_copy(tmp_path)
    m, store, sent, writes = _setup(monkeypatch, _fresh_blob(job))
    crawler_manager.cache_service.get_json = AsyncMock(side_effect=RuntimeError("redis down"))
    await m._send_success_webhook(job)
    assert writes == []
    assert sent and sent[0]["request_id"]
