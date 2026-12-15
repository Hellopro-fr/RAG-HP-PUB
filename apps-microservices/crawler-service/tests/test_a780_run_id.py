"""A780 (décision D3) : un run_id par lancement de crawl.

start_crawl() non-restart crée un run_id neuf (YYYYMMDDTHHMMSSZ-<8 hex>, UTC) ;
la relance OOM (is_restart=True, carry_run_id) et la reprise d'un crawl stashé le
conservent. Il est exposé par job_data (Redis), CrawlStatus (constructeur et
snapshot) et les webhooks succès / arrêt / échec. Aucun réseau, aucun Redis réel.
"""
import ast
import json
import os as _os
import re
from collections import namedtuple
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import crawler_manager
from app.core.crawler_manager import CrawlerManager
from app.core.config import settings

RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
NOW = datetime(2026, 12, 14, 15, 0, 7)
KNOWN_RUN = "20261214T150007Z-0123abcd"
OTHER_RUN = "20261201T080000Z-89abcdef"
STASHED_AT = "2026-12-01T00:00:00"


class _Sentinel(Exception):
    """Raised by a stubbed step to stop start_crawl right after the job_data write."""


# --- pure helpers -------------------------------------------------------------

def test_new_run_id_format():
    run_id = crawler_manager._new_run_id(NOW)
    assert RUN_ID_RE.match(run_id), run_id
    assert run_id.startswith("20261214T150007Z-")
    assert len(run_id) <= 64


def test_new_run_id_differs_between_calls():
    assert crawler_manager._new_run_id(NOW) != crawler_manager._new_run_id(NOW)


def test_resolve_restart_keeps_carried_run():
    assert crawler_manager._resolve_run_id(NOW, True, KNOWN_RUN, None, False) == KNOWN_RUN


def test_resolve_restart_without_carry_creates_run():
    run_id = crawler_manager._resolve_run_id(NOW, True, None, None, False)
    assert RUN_ID_RE.match(run_id) and run_id.startswith("20261214T150007Z-")


def test_resolve_stash_resume_keeps_prior_run():
    prior = {"stashed_at": STASHED_AT, "run_id": KNOWN_RUN}
    assert crawler_manager._resolve_run_id(NOW, False, None, prior, False) == KNOWN_RUN


def test_resolve_stash_resume_without_prior_run_creates_run():
    prior = {"stashed_at": STASHED_AT}
    run_id = crawler_manager._resolve_run_id(NOW, False, None, prior, False)
    assert RUN_ID_RE.match(run_id)


def test_resolve_stash_with_dropdata_creates_run():
    prior = {"stashed_at": STASHED_AT, "run_id": KNOWN_RUN}
    run_id = crawler_manager._resolve_run_id(NOW, False, None, prior, True)
    assert run_id != KNOWN_RUN and RUN_ID_RE.match(run_id)


def test_resolve_plain_resume_creates_run():
    """Same crawl_id relaunched on local data (no stash, no dropdata), run-tar state unknown
    (prior_run_archive_state=None): new launch, new run. At start_crawl level a `finished`
    `missing` blob without marker keeps its run (I1, tests below)."""
    prior = {"status": "finished", "run_id": KNOWN_RUN}
    run_id = crawler_manager._resolve_run_id(NOW, False, None, prior, False)
    assert run_id != KNOWN_RUN and RUN_ID_RE.match(run_id)


# I1 : une relance sans dropdata d'un crawl `finished` jamais archivé garde son run_id,
# sur preuve positive (état `missing`, ni run_archive ni run_archive_pending).

def test_resolve_plain_resume_missing_without_marker_keeps_run():
    prior = {"status": "finished", "run_id": KNOWN_RUN}
    assert crawler_manager._resolve_run_id(
        NOW, False, None, prior, False, prior_run_archive_state="missing") == KNOWN_RUN


@pytest.mark.parametrize("prior, state, dropdata", [
    ({"status": "finished", "run_id": KNOWN_RUN, "run_archive_pending": "x"}, "missing", False),
    ({"status": "finished", "run_id": KNOWN_RUN, "run_archive": "x"}, "missing", False),
    ({"status": "finished", "run_id": KNOWN_RUN}, "dead_letter", False),
    ({"status": "finished", "run_id": KNOWN_RUN}, "local", False),
    ({"status": "finished", "run_id": KNOWN_RUN}, "uploaded", False),
    ({"status": "stopped", "run_id": KNOWN_RUN}, "not_archivable", False),
    ({"status": "archived", "run_id": KNOWN_RUN}, "missing", False),
    ({"status": "finished", "run_id": KNOWN_RUN}, "missing", True),
    ({"status": "finished"}, "no_run_id", False),
], ids=["pending", "recorded", "dead_letter", "local", "uploaded", "stopped",
        "archived", "dropdata", "no_run_id"])
def test_resolve_plain_resume_other_states_create_run(prior, state, dropdata):
    run_id = crawler_manager._resolve_run_id(
        NOW, False, None, prior, dropdata, prior_run_archive_state=state)
    assert run_id != KNOWN_RUN and RUN_ID_RE.match(run_id)


# --- start_crawl / OOM relaunch -------------------------------------------------

def _setup(monkeypatch, tmp_path, get_json_return):
    """Copied from tests/test_gcs_tar_stale_a456.py:91-118 (A456)."""
    _UnameStub = namedtuple("uname_result", ["sysname", "nodename", "release", "version", "machine"])
    monkeypatch.setattr(_os, "uname",
                        lambda: _UnameStub("Linux", "test-replica", "5.0", "#1", "x86_64"),
                        raising=False)
    monkeypatch.setattr(settings, "CRAWLER_STORAGE_PATH", str(tmp_path))
    cache_mocks = {
        "get_key": AsyncMock(),
        "set_json": AsyncMock(),
        "increment_key": AsyncMock(),
        "safe_decrement_key": AsyncMock(),
        "delete_key": AsyncMock(),
        "get_json": AsyncMock(return_value=get_json_return),
    }
    for name, mock in cache_mocks.items():
        monkeypatch.setattr(crawler_manager.cache_service, name, mock, raising=False)
    redis_mock = AsyncMock()
    redis_mock.set = AsyncMock(return_value=True)
    monkeypatch.setattr(crawler_manager.cache_service, "redis_client", redis_mock)
    cache_mocks["get_key"].side_effect = ["10", "1"]
    cache_mocks["increment_key"].return_value = 2
    manager = CrawlerManager()
    manager.local_processes = {}
    monkeypatch.setattr(manager, "_cleanup_stale_state_for_relaunch",
                        AsyncMock(side_effect=_Sentinel()))
    return manager, cache_mocks


async def _start(manager, params, **kw):
    kw.setdefault("is_restart", False)
    return await manager.start_crawl(
        domain="x.fr", start_url="https://x.fr/", crawl_id="900",
        callback_url="https://cb", failure_callback_url=None, params=params, **kw)


def _written_run_ids(cache_mocks):
    return [c.args[1].get("run_id") for c in cache_mocks["set_json"].await_args_list if len(c.args) > 1]


@pytest.mark.asyncio
async def test_start_writes_run_id_in_job_data(monkeypatch, tmp_path):
    manager, cache_mocks = _setup(monkeypatch, tmp_path, None)
    with pytest.raises(_Sentinel):
        await _start(manager, {})
    run_ids = _written_run_ids(cache_mocks)
    assert run_ids, "start_crawl must have written the fresh job_data"
    assert RUN_ID_RE.match(run_ids[0] or ""), run_ids


@pytest.mark.asyncio
async def test_two_starts_get_two_runs(monkeypatch, tmp_path):
    seen = []
    for _ in range(2):
        # I1 : `archived` (et non plus `finished`) — un crawl `finished` jamais archivé garde son run
        prior = {"crawl_id": "900", "status": "archived", "run_id": KNOWN_RUN}
        manager, cache_mocks = _setup(monkeypatch, tmp_path, prior)
        with pytest.raises(_Sentinel):
            await _start(manager, {})
        seen.append(_written_run_ids(cache_mocks)[0])
    assert all(RUN_ID_RE.match(r or "") for r in seen), seen
    assert seen[0] != seen[1] and KNOWN_RUN not in seen


@pytest.mark.asyncio
async def test_start_restart_keeps_carried_run_id(monkeypatch, tmp_path):
    manager, cache_mocks = _setup(monkeypatch, tmp_path, None)
    with pytest.raises(_Sentinel):
        await _start(manager, {"dropdata": False}, is_restart=True,
                     oom_restart_count=1, carry_run_id=KNOWN_RUN)
    assert _written_run_ids(cache_mocks)[0] == KNOWN_RUN


@pytest.mark.asyncio
async def test_start_stash_resume_keeps_run_id(monkeypatch, tmp_path):
    prior = {"crawl_id": "900", "status": "finished", "domain": "x.fr",
             "storage_path": str(tmp_path / "900"), "stashed_at": STASHED_AT,
             "run_id": KNOWN_RUN}
    manager, cache_mocks = _setup(monkeypatch, tmp_path, prior)
    manager.unstash_crawl = AsyncMock(return_value={"status": "unstashed"})
    with pytest.raises(_Sentinel):
        await _start(manager, {})
    manager.unstash_crawl.assert_awaited_once()
    assert _written_run_ids(cache_mocks)[0] == KNOWN_RUN


def _archives_dir(monkeypatch, tmp_path):
    archives = tmp_path / "archives"
    archives.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, "ARCHIVES_SHARED_PATH", str(archives))
    return archives


def _prior_finished(**extra):
    prior = {"crawl_id": "900", "status": "finished", "domain": "x.fr", "run_id": KNOWN_RUN}
    prior.update(extra)
    return prior


@pytest.mark.asyncio
async def test_start_plain_resume_missing_without_marker_keeps_run(monkeypatch, tmp_path, caplog):
    _archives_dir(monkeypatch, tmp_path)
    manager, cache_mocks = _setup(monkeypatch, tmp_path, _prior_finished())
    with pytest.raises(_Sentinel):
        await _start(manager, {})
    assert _written_run_ids(cache_mocks)[0] == KNOWN_RUN
    assert "PREVIOUS_RUN_ARCHIVE_UNCERTAIN" not in caplog.text


@pytest.mark.asyncio
async def test_start_plain_resume_missing_with_pending_marker_creates_run_and_warns(
        monkeypatch, tmp_path, caplog):
    _archives_dir(monkeypatch, tmp_path)
    prior = _prior_finished(run_archive_pending=f"900__run__{KNOWN_RUN}")
    manager, cache_mocks = _setup(monkeypatch, tmp_path, prior)
    with pytest.raises(_Sentinel):
        await _start(manager, {})
    run_id = _written_run_ids(cache_mocks)[0]
    assert run_id != KNOWN_RUN and RUN_ID_RE.match(run_id)
    assert (f"PREVIOUS_RUN_ARCHIVE_UNCERTAIN crawl_id=900 run_id={KNOWN_RUN} "
            f"state=missing pending=True") in caplog.text


@pytest.mark.asyncio
async def test_start_plain_resume_dead_letter_creates_run_and_warns(monkeypatch, tmp_path, caplog):
    archives = _archives_dir(monkeypatch, tmp_path)
    (archives / "dead_letter").mkdir()
    (archives / "dead_letter" / f"900__run__{KNOWN_RUN}.tar.gz").write_bytes(b"x")
    manager, cache_mocks = _setup(monkeypatch, tmp_path, _prior_finished())
    with pytest.raises(_Sentinel):
        await _start(manager, {})
    run_id = _written_run_ids(cache_mocks)[0]
    assert run_id != KNOWN_RUN and RUN_ID_RE.match(run_id)
    assert (f"PREVIOUS_RUN_ARCHIVE_UNCERTAIN crawl_id=900 run_id={KNOWN_RUN} "
            f"state=dead_letter pending=False") in caplog.text


@pytest.mark.asyncio
async def test_start_plain_resume_uploaded_creates_run_without_warning(monkeypatch, tmp_path, caplog):
    _archives_dir(monkeypatch, tmp_path)
    prior = _prior_finished(run_archive=f"900__run__{KNOWN_RUN}")
    manager, cache_mocks = _setup(monkeypatch, tmp_path, prior)
    with pytest.raises(_Sentinel):
        await _start(manager, {})
    assert _written_run_ids(cache_mocks)[0] != KNOWN_RUN
    assert "PREVIOUS_RUN_ARCHIVE_UNCERTAIN" not in caplog.text


@pytest.mark.asyncio
async def test_start_plain_resume_stopped_creates_run_without_warning(monkeypatch, tmp_path, caplog):
    _archives_dir(monkeypatch, tmp_path)
    manager, cache_mocks = _setup(monkeypatch, tmp_path, _prior_finished(status="stopped"))
    with pytest.raises(_Sentinel):
        await _start(manager, {})
    assert _written_run_ids(cache_mocks)[0] != KNOWN_RUN
    assert "PREVIOUS_RUN_ARCHIVE_UNCERTAIN" not in caplog.text


@pytest.mark.asyncio
async def test_oom_relaunch_passes_run_id(monkeypatch):
    """Pattern of tests/test_gcs_tar_stale_a456.py:170-195."""
    job = {"crawl_id": "900", "status": "restarting_oom", "domain": "x.fr",
           "start_url": "https://x.fr/", "callback_url": "https://cb",
           "oom_restart_count": 0, "params": {"dropdata": False}, "run_id": KNOWN_RUN}
    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=dict(job))
    monkeypatch.setattr(crawler_manager, "cache_service", cache)
    monkeypatch.setattr(crawler_manager.asyncio, "sleep", AsyncMock())
    m = CrawlerManager()
    m.start_crawl = AsyncMock()
    await m._relaunch_oom_crawl(job)
    assert m.start_crawl.await_args.kwargs.get("carry_run_id") == KNOWN_RUN


# --- webhooks -------------------------------------------------------------------

def _webhook_manager(monkeypatch):
    cache = MagicMock()
    cache.set_json = AsyncMock()
    cache.get_json = AsyncMock(return_value=None)
    monkeypatch.setattr(crawler_manager, "cache_service", cache)
    m = CrawlerManager()
    m._send_webhook_with_retry = AsyncMock()
    m._send_webhook_once = AsyncMock()
    return m


def _terminal_job(tmp_path, **extra):
    storage = tmp_path / "900"
    storage.mkdir(exist_ok=True)
    (storage / "_callback_payload.json").write_text(
        json.dumps({"id_domaine": "900", "isError": ""}), encoding="utf-8")
    job = {"crawl_id": "900", "status": "finished", "domain": "x.fr",
           "start_url": "https://x.fr/", "start_time": "2026-12-14T15:00:07",
           "storage_path": str(storage), "callback_url": "https://cb"}
    job.update(extra)
    return job


@pytest.mark.asyncio
async def test_success_webhook_carries_run_id(monkeypatch, tmp_path):
    m = _webhook_manager(monkeypatch)
    await m._send_success_webhook(_terminal_job(tmp_path, run_id=KNOWN_RUN))
    assert m._send_webhook_with_retry.await_args.args[1]["run_id"] == KNOWN_RUN


@pytest.mark.asyncio
async def test_success_webhook_without_run_id_sends_no_param(monkeypatch, tmp_path):
    """Witness (passes before and after): a blob started before A780 sends no run_id."""
    m = _webhook_manager(monkeypatch)
    await m._send_success_webhook(_terminal_job(tmp_path))
    assert "run_id" not in m._send_webhook_with_retry.await_args.args[1]


@pytest.mark.asyncio
async def test_stop_webhook_carries_run_id(monkeypatch, tmp_path):
    m = _webhook_manager(monkeypatch)
    await m._send_stop_webhook(_terminal_job(tmp_path, run_id=KNOWN_RUN), "stopped")
    assert m._send_webhook_with_retry.await_args.args[1]["run_id"] == KNOWN_RUN


@pytest.mark.asyncio
async def test_failure_webhook_carries_run_id(monkeypatch):
    m = _webhook_manager(monkeypatch)
    await m._send_failure_webhook("https://fail", "900", "x.fr", 1,
                                  request_id="r-1", run_id=KNOWN_RUN)
    params = m._send_webhook_with_retry.await_args.args[1]
    assert params["run_id"] == KNOWN_RUN and params["request_id"] == "r-1"


def test_every_failure_webhook_call_passes_run_id():
    """The 6 call sites of _send_failure_webhook (crawler_manager.py @352b418:
    890, 955, 1438, 1555, 2317, 4246) all pass run_id."""
    tree = ast.parse(Path(crawler_manager.__file__).read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "_send_failure_webhook"]
    assert len(calls) == 6, len(calls)
    missing = [c.lineno for c in calls if "run_id" not in {k.arg for k in c.keywords}]
    assert missing == [], missing


# --- CrawlStatus (both paths of get_status) ------------------------------------

def _write_snapshot(job, **extra):
    snap = {"crawl_id": "900", "id_domaine": "900", "status": "archived", "domain": "x.fr",
            "start_url": "https://x.fr/", "start_time": "2026-12-14T15:00:07",
            "urls_crawled": 7}
    snap.update(extra)
    Path(job["storage_path"], "_status_snapshot.json").write_text(json.dumps(snap), encoding="utf-8")


@pytest.mark.asyncio
async def test_status_constructor_exposes_run_id(monkeypatch, tmp_path):
    m = _webhook_manager(monkeypatch)
    st = await m.get_status(_terminal_job(tmp_path, run_id=KNOWN_RUN))
    assert st.urls_crawled == 0  # constructor path: empty dataset on disk
    assert st.run_id == KNOWN_RUN


@pytest.mark.asyncio
async def test_status_snapshot_exposes_run_id(monkeypatch, tmp_path):
    m = _webhook_manager(monkeypatch)
    job = _terminal_job(tmp_path, status="archived", run_id=KNOWN_RUN)
    _write_snapshot(job)
    st = await m.get_status(job)
    assert st.urls_crawled == 7  # snapshot path taken, not the fallback
    assert st.run_id == KNOWN_RUN


@pytest.mark.asyncio
async def test_status_snapshot_keeps_its_run_id_when_redis_lacks_it(monkeypatch, tmp_path):
    m = _webhook_manager(monkeypatch)
    job = _terminal_job(tmp_path, status="archived")
    _write_snapshot(job, run_id=OTHER_RUN)
    st = await m.get_status(job)
    assert st.urls_crawled == 7
    assert st.run_id == OTHER_RUN
