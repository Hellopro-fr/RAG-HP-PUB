"""A850 -- archive_crawl never archives a crawl that an in-flight update crawl
reads as its previous_crawl_id, nor a crawl relaunched while its tar ran
(mirror of the A549 stash tests in test_crawler_manager_stash.py). All Redis +
filesystem effects are mocked."""
import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.core import crawler_manager as cm_module
from app.core.crawler_manager import CrawlerManager


@pytest.fixture
def mock_cache_service(monkeypatch):
    mock = MagicMock()
    mock.redis_client = AsyncMock()
    mock.get_json = AsyncMock(return_value=None)
    mock.set_json = AsyncMock()
    mock.scan_keys_by_prefix = AsyncMock(return_value=[])
    monkeypatch.setattr(cm_module, "cache_service", mock)
    return mock


@pytest.fixture
def cm_instance(mock_cache_service):
    return CrawlerManager()


@pytest.fixture
def base_job_info(tmp_path):
    storage = tmp_path / "crawl_data"
    storage.mkdir()
    (storage / "crawler.log").write_text("log content")
    (storage / "dataset.json").write_text('{"records": [1,2,3]}')
    return {
        "crawl_id": "test_id",
        "status": "finished",
        "storage_path": str(storage),
        "domain": "example.com",
    }


def _a850_env(cm_instance, mock_cache_service, monkeypatch, tmp_path, blob, others=None):
    """Same Redis fake as _a549_env: get_json serves a copy of `blob`,
    scan_keys_by_prefix + mget serve `others` (crawl_id -> blob). Archive side:
    no GCS copy (502), plenty of disk, status snapshot stubbed."""
    archives_dir = tmp_path / "archives"
    archives_dir.mkdir()
    monkeypatch.setattr(cm_module.settings, "ARCHIVES_SHARED_PATH", str(archives_dir))
    monkeypatch.setattr(
        cm_instance,
        "_get_archives_disk_state",
        lambda d: {"free_bytes": 10**12, "total_bytes": 10**12, "used_pct": 0.0,
                   "file_count": 0, "oldest_file_age_seconds": None},
    )

    async def _not_in_gcs(*args, **kwargs):
        raise HTTPException(status_code=502, detail="not in GCS")

    monkeypatch.setattr(cm_instance, "_retrieve_from_gcs_daemon", _not_in_gcs)
    snapshot = MagicMock()
    snapshot.model_dump = MagicMock(return_value={})
    monkeypatch.setattr(cm_instance, "get_status", AsyncMock(return_value=snapshot))
    others = others if others is not None else {}
    mock_cache_service.redis_client.set = AsyncMock(return_value=True)
    mock_cache_service.redis_client.eval = AsyncMock(return_value=1)
    mock_cache_service.get_json = AsyncMock(side_effect=lambda key: dict(blob))
    mock_cache_service.scan_keys_by_prefix = AsyncMock(
        side_effect=lambda prefix: [f"crawl_job:{cid}" for cid in others])
    mock_cache_service.redis_client.mget = AsyncMock(
        side_effect=lambda keys: [json.dumps(others[k.split(":", 1)[1]]) for k in keys])
    return archives_dir


def _seed_heavy_storage(job_info):
    heavy = os.path.join(job_info["storage_path"], "storage", "datasets", "default")
    os.makedirs(heavy)
    with open(os.path.join(heavy, "000000001.json"), "w") as f:
        f.write("{}")
    return heavy


def _snapshot(job_info):
    return os.path.join(job_info["storage_path"], "_status_snapshot.json")


def _assert_nothing_archived(archives_dir, mock_cache_service, heavy):
    """No tar for the upload daemon, no 'archived' status written, storage/ intact."""
    assert not (archives_dir / "test_id.tar.gz").exists()
    staging = archives_dir / ".staging"
    if staging.exists():
        assert list(staging.iterdir()) == []
    for call in mock_cache_service.set_json.call_args_list:
        assert call[0][1].get("status") != "archived"
    assert os.path.isfile(os.path.join(heavy, "000000001.json"))


def _assert_409(exc, error_code):
    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == error_code
    # The PHP cron matches these two texts (test_archive_409_body_strings_unchanged).
    body = json.dumps(exc.value.detail)
    assert "already been archived" not in body
    assert "is already in progress" not in body


def _assert_in_use_409(exc, dependent):
    _assert_409(exc, "IN_USE_AS_PREVIOUS")
    assert exc.value.detail["dependent_crawl_id"] == dependent


@pytest.mark.asyncio
@pytest.mark.parametrize("dependent_status", cm_module.IN_FLIGHT_STATUSES)
async def test_a850_archive_refuses_when_live_job_uses_it_as_previous(
        cm_instance, base_job_info, mock_cache_service, monkeypatch, tmp_path, dependent_status):
    """Mirror of test_a549_stash_refuses_when_running_job_uses_it_as_previous."""
    blob = dict(base_job_info)
    others = {"maj_1": {"crawl_id": "maj_1", "status": dependent_status,
                        "previous_crawl_id": "test_id"}}
    archives_dir = _a850_env(cm_instance, mock_cache_service, monkeypatch, tmp_path, blob, others)
    heavy = _seed_heavy_storage(base_job_info)
    with pytest.raises(HTTPException) as exc:
        await cm_instance.archive_crawl(dict(base_job_info))
    _assert_in_use_409(exc, "maj_1")
    _assert_nothing_archived(archives_dir, mock_cache_service, heavy)


@pytest.mark.asyncio
async def test_a850_terminal_dependent_does_not_block(cm_instance, base_job_info, mock_cache_service,
                                                      monkeypatch, tmp_path):
    """Mirror of test_a549_terminal_dependent_does_not_block: archive proceeds."""
    blob = dict(base_job_info)
    others = {"maj_1": {"crawl_id": "maj_1", "status": "finished", "previous_crawl_id": "test_id"}}
    archives_dir = _a850_env(cm_instance, mock_cache_service, monkeypatch, tmp_path, blob, others)
    _seed_heavy_storage(base_job_info)
    result = await cm_instance.archive_crawl(dict(base_job_info))
    assert result["archive_status"] == "pending_upload"
    assert (archives_dir / "test_id.tar.gz").exists()
    assert list((archives_dir / ".staging").iterdir()) == []
    assert not os.path.exists(os.path.join(base_job_info["storage_path"], "storage"))
    assert os.path.isfile(_snapshot(base_job_info))  # kept, as before A850


@pytest.mark.asyncio
@pytest.mark.parametrize("job_status, code, text", [
    ("archived", 409, "already been archived"),
    ("failed", 400, "not in 'finished' state"),
    ("stopped", 400, "not in 'finished' state"),
])
async def test_a850_other_statuses_keep_their_answer(cm_instance, base_job_info, mock_cache_service,
                                                     monkeypatch, tmp_path, job_status, code, text):
    """Choice 1b: only a finished crawl gets IN_USE_AS_PREVIOUS; the other statuses
    keep today's answers (nothing is deleted on those paths), without a SCAN."""
    job = dict(base_job_info, status=job_status)
    others = {"maj_1": {"crawl_id": "maj_1", "status": "running", "previous_crawl_id": "test_id"}}
    _a850_env(cm_instance, mock_cache_service, monkeypatch, tmp_path, job, others)
    with pytest.raises(HTTPException) as exc:
        await cm_instance.archive_crawl(dict(job))
    assert exc.value.status_code == code
    assert text in exc.value.detail
    mock_cache_service.scan_keys_by_prefix.assert_not_awaited()


def _mutate_during_tar(monkeypatch, mutate):
    real = cm_module.shutil.make_archive

    def tar_then_mutate(*a, **k):
        path = real(*a, **k)
        mutate()
        return path
    monkeypatch.setattr(cm_module.shutil, "make_archive", tar_then_mutate)


@pytest.mark.asyncio
async def test_a850_race_update_starts_during_tar(cm_instance, base_job_info, mock_cache_service,
                                                  monkeypatch, tmp_path):
    """Mirror of test_a549_race_update_starts_during_tar (choice 2c): the tar is
    discarded in .staging, nothing reaches the upload daemon, storage/ intact,
    and the snapshot this attempt wrote is gone (there was none before)."""
    blob = dict(base_job_info)
    others = {}
    archives_dir = _a850_env(cm_instance, mock_cache_service, monkeypatch, tmp_path, blob, others)
    heavy = _seed_heavy_storage(base_job_info)
    _mutate_during_tar(monkeypatch, lambda: others.update(
        maj_2={"crawl_id": "maj_2", "status": "starting", "previous_crawl_id": "test_id"}))
    with pytest.raises(HTTPException) as exc:
        await cm_instance.archive_crawl(dict(base_job_info))
    _assert_in_use_409(exc, "maj_2")
    _assert_nothing_archived(archives_dir, mock_cache_service, heavy)
    assert not os.path.exists(_snapshot(base_job_info))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"start_time": "2026-12-08T09:41:47"},
    {"status": "running", "start_time": "2026-12-08T09:41:47"},
    {"stashed_at": "2026-12-08T09:41:47"},
], ids=["restarted_back_to_finished", "relaunched_2519", "stashed_meanwhile"])
async def test_a850_race_crawl_restarted_during_tar(cm_instance, base_job_info, mock_cache_service,
                                                    monkeypatch, tmp_path, change):
    """Mirror of test_a549_race_restarted_back_to_terminal_during_tar (Q1): the blob
    read after the tar is no longer the finished, unstashed generation read under
    the archive lock -> 409 CRAWL_RESTARTED, tar discarded, nothing deleted."""
    blob = dict(base_job_info, start_time="2026-12-08T08:00:00")
    archives_dir = _a850_env(cm_instance, mock_cache_service, monkeypatch, tmp_path, blob, {})
    heavy = _seed_heavy_storage(base_job_info)
    _mutate_during_tar(monkeypatch, lambda: blob.update(change))
    with pytest.raises(HTTPException) as exc:
        await cm_instance.archive_crawl(dict(base_job_info, start_time="2026-12-08T08:00:00"))
    _assert_409(exc, "CRAWL_RESTARTED")
    assert exc.value.detail["claimed_start_time"] == "2026-12-08T08:00:00"
    assert exc.value.detail["current_start_time"] == blob["start_time"]
    _assert_nothing_archived(archives_dir, mock_cache_service, heavy)
    assert not os.path.exists(_snapshot(base_job_info))


@pytest.mark.asyncio
async def test_a850_job_vanished_after_tar(cm_instance, base_job_info, mock_cache_service,
                                           monkeypatch, tmp_path):
    """Blob gone at the post-tar re-check: 500 and the tar is discarded, as for the
    stash (A549)."""
    blob = dict(base_job_info)
    archives_dir = _a850_env(cm_instance, mock_cache_service, monkeypatch, tmp_path, blob, {})
    heavy = _seed_heavy_storage(base_job_info)
    mock_cache_service.get_json = AsyncMock(side_effect=[dict(blob), None])
    with pytest.raises(HTTPException) as exc:
        await cm_instance.archive_crawl(dict(base_job_info))
    assert exc.value.status_code == 500
    _assert_nothing_archived(archives_dir, mock_cache_service, heavy)
    assert not os.path.exists(_snapshot(base_job_info))


@pytest.mark.asyncio
async def test_a850_discarded_tar_puts_back_previous_snapshot(cm_instance, base_job_info,
                                                              mock_cache_service, monkeypatch, tmp_path):
    """Choice b: a crawl that already had a status snapshot (a migrated crawl gets
    one from migration.py) gets it back, same bytes and same mtime, when the tar is
    discarded -- archived_status_repair reads that mtime."""
    previous = b'{"crawl_id": "test_id", "domain": "migrated.fr"}'
    path = _snapshot(base_job_info)
    with open(path, "wb") as f:
        f.write(previous)
    os.utime(path, (1_764_547_200, 1_764_547_200))  # 2025-12-01 00:00 UTC
    blob = dict(base_job_info)
    others = {}
    archives_dir = _a850_env(cm_instance, mock_cache_service, monkeypatch, tmp_path, blob, others)
    heavy = _seed_heavy_storage(base_job_info)
    _mutate_during_tar(monkeypatch, lambda: others.update(
        maj_2={"crawl_id": "maj_2", "status": "starting", "previous_crawl_id": "test_id"}))
    with pytest.raises(HTTPException) as exc:
        await cm_instance.archive_crawl(dict(base_job_info))
    _assert_in_use_409(exc, "maj_2")
    _assert_nothing_archived(archives_dir, mock_cache_service, heavy)
    with open(path, "rb") as f:
        assert f.read() == previous
    assert os.stat(path).st_mtime == 1_764_547_200


@pytest.mark.asyncio
async def test_a850_recheck_error_discards_staging(cm_instance, base_job_info, mock_cache_service,
                                                   monkeypatch, tmp_path):
    """Redis fails on the post-tar re-check: 500 as for any archiving error, and the
    staging tar is discarded rather than published unchecked."""
    blob = dict(base_job_info)
    archives_dir = _a850_env(cm_instance, mock_cache_service, monkeypatch, tmp_path, blob, {})
    heavy = _seed_heavy_storage(base_job_info)
    mock_cache_service.scan_keys_by_prefix = AsyncMock(side_effect=[[], RuntimeError("redis down")])
    with pytest.raises(HTTPException) as exc:
        await cm_instance.archive_crawl(dict(base_job_info))
    assert exc.value.status_code == 500
    _assert_nothing_archived(archives_dir, mock_cache_service, heavy)
    assert not os.path.exists(_snapshot(base_job_info))


@pytest.mark.asyncio
async def test_a850_stashed_crawl_not_moved_while_in_use(cm_instance, base_job_info, mock_cache_service,
                                                         monkeypatch, tmp_path):
    """The stash->archive move path is held by the same guard (finished blob): the
    update un-stashes this crawl from stash/ in GCS."""
    blob = dict(base_job_info, stashed_at="2026-12-01T10:00:00")
    others = {"maj_1": {"crawl_id": "maj_1", "status": "running", "previous_crawl_id": "test_id"}}
    _a850_env(cm_instance, mock_cache_service, monkeypatch, tmp_path, blob, others)
    move = AsyncMock()
    monkeypatch.setattr(cm_instance, "_move_stash_to_archive", move)
    with pytest.raises(HTTPException) as exc:
        await cm_instance.archive_crawl(dict(blob))
    _assert_in_use_409(exc, "maj_1")
    move.assert_not_called()
