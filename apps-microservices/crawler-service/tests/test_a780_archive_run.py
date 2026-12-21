"""A780 (decisions D2, D2b; plan task 6): a second, immutable tar per run,
{crawl_id}__run__{run_id}.tar.gz, published next to {crawl_id}.tar.gz; read
back through _retrieve_from_gcs_daemon(<name>); a dropdata start refused with
409 previous_run_not_archived while the previous run's tar is neither pending
upload nor uploaded. Manager-level tests: no Redis, no GCS, no network.
"""
import os as _os
from collections import namedtuple
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.core import crawler_manager
from app.core.crawler_manager import CrawlerManager
from app.core.config import settings

RUN_ID = "20261214T150000Z-0a1b2c3d"
OTHER_RUN_ID = "20261215T090000Z-ffff0000"
RUN_NAME = f"900__run__{RUN_ID}"


class _Sentinel(Exception):
    """Raised by a stubbed step to stop a flow right after the point under test."""


class _NoHeartbeat:
    """Stand-in for _LockHeartbeat: no background task, no Redis."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _archives(monkeypatch, tmp_path):
    archives = tmp_path / "archives"
    archives.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, "ARCHIVES_SHARED_PATH", str(archives))
    return archives


def _files(directory):
    return sorted(p.name for p in directory.iterdir() if p.is_file())


def _finished_job(tmp_path, **extra):
    storage = tmp_path / "storage"
    dataset = storage / "storage" / "datasets" / "x.fr"
    dataset.mkdir(parents=True, exist_ok=True)
    (dataset / "000000001.json").write_text(
        '{"url": "https://x.fr/p/a", "content": "<html>a</html>"}', encoding="utf-8")
    job = {"crawl_id": "900", "status": "finished", "domain": "x.fr",
           "storage_path": str(storage)}
    job.update(extra)
    return job


def _archive_manager(monkeypatch, tmp_path, job):
    """From tests/test_gcs_tar_stale_a456.py:_archive_manager; the cache answers
    `job` (claimed and fresh generation identical), the GCS fallback answers
    502 (not in GCS) so archive_crawl reaches the fresh tar."""
    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=job)
    cache.set_json = AsyncMock()
    cache.redis_client = AsyncMock()
    cache.scan_keys_by_prefix = AsyncMock(return_value=[])
    monkeypatch.setattr(crawler_manager, "cache_service", cache)
    monkeypatch.setattr(crawler_manager, "_LockHeartbeat", _NoHeartbeat)
    archives = _archives(monkeypatch, tmp_path)
    m = CrawlerManager()
    m._acquire_ownership_lock = AsyncMock(return_value="replica")
    m._release_ownership_lock = AsyncMock(return_value=True)
    m._mark_as_archived = AsyncMock()
    m._record_run_archive = AsyncMock()
    m.cleanup_temp_download = MagicMock()
    m._retrieve_from_gcs_daemon = AsyncMock(
        side_effect=HTTPException(status_code=502, detail="not in GCS (test)"))
    m._get_archives_disk_state = MagicMock(return_value={"free_bytes": None})
    m._estimate_archive_required_bytes = MagicMock(return_value=0)
    m.get_status = AsyncMock(side_effect=RuntimeError("no status in this test"))
    m._read_snapshot_state = MagicMock(return_value=None)
    m._put_back_snapshot_state = MagicMock()
    m._archive_post_tar_conflict = AsyncMock(return_value=None)
    return m, archives


def _start_manager(monkeypatch, tmp_path, prior):
    """From tests/test_gcs_tar_stale_a456.py:_setup: start_crawl passes capacity
    and lock, then stops at _cleanup_stale_state_for_relaunch (the sentinel).
    `prior` is the blob start_crawl reads before writing its own."""
    _UnameStub = namedtuple("uname_result", ["sysname", "nodename", "release", "version", "machine"])
    monkeypatch.setattr(_os, "uname",
                        lambda: _UnameStub("Linux", "test-replica", "5.0", "#1", "x86_64"),
                        raising=False)
    monkeypatch.setattr(settings, "CRAWLER_STORAGE_PATH", str(tmp_path))
    archives = _archives(monkeypatch, tmp_path)
    cache_mocks = {
        "get_key": AsyncMock(),
        "set_json": AsyncMock(),
        "increment_key": AsyncMock(),
        "safe_decrement_key": AsyncMock(),
        "delete_key": AsyncMock(),
        "get_json": AsyncMock(return_value=prior),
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
    return manager, cache_mocks, redis_mock, archives


async def _start(manager, dropdata):
    return await manager.start_crawl(
        domain="x.fr", start_url="https://x.fr/", crawl_id="900",
        callback_url="https://cb", failure_callback_url=None,
        params={"dropdata": dropdata}, is_restart=False,
    )


def test_run_archive_name_format():
    assert CrawlerManager.RUN_ARCHIVE_SEPARATOR == "__run__"
    assert CrawlerManager.run_archive_name("900", RUN_ID) == "900__run__20261214T150000Z-0a1b2c3d"


def test_publish_run_archive_copies_bytes_through_staging(monkeypatch, tmp_path):
    archives = _archives(monkeypatch, tmp_path)
    src = tmp_path / "src.tar.gz"
    src.write_bytes(b"run-bytes")
    m = CrawlerManager.__new__(CrawlerManager)
    path = m._publish_run_archive(str(src), "900", RUN_ID)
    assert path == str(archives / f"{RUN_NAME}.tar.gz")
    assert (archives / f"{RUN_NAME}.tar.gz").read_bytes() == b"run-bytes"
    assert _files(archives / ".staging") == []
    assert src.read_bytes() == b"run-bytes"


def test_publish_run_archive_same_run_replaces_other_run_untouched(monkeypatch, tmp_path):
    archives = _archives(monkeypatch, tmp_path)
    m = CrawlerManager.__new__(CrawlerManager)
    first, other, second = (tmp_path / "a.tar.gz", tmp_path / "b.tar.gz", tmp_path / "c.tar.gz")
    first.write_bytes(b"first")
    other.write_bytes(b"other")
    second.write_bytes(b"second")
    m._publish_run_archive(str(first), "900", RUN_ID)
    m._publish_run_archive(str(other), "900", OTHER_RUN_ID)
    m._publish_run_archive(str(second), "900", RUN_ID)
    assert (archives / f"{RUN_NAME}.tar.gz").read_bytes() == b"second"
    assert (archives / f"900__run__{OTHER_RUN_ID}.tar.gz").read_bytes() == b"other"


@pytest.mark.asyncio
async def test_archive_fresh_publishes_run_tar_beside_crawl_tar(monkeypatch, tmp_path):
    job = _finished_job(tmp_path, run_id=RUN_ID)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    result = await m.archive_crawl(job)
    assert result["archive_status"] == "pending_upload"
    assert (archives / "900.tar.gz").read_bytes() == (archives / f"{RUN_NAME}.tar.gz").read_bytes()
    m._record_run_archive.assert_awaited_once_with("900", RUN_ID)
    m._mark_as_archived.assert_awaited_once_with("900")
    assert _files(archives / ".staging") == []


@pytest.mark.asyncio
async def test_archive_fresh_without_run_id_publishes_crawl_tar_only(monkeypatch, tmp_path):
    job = _finished_job(tmp_path)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    result = await m.archive_crawl(job)
    assert result["archive_status"] == "pending_upload"
    assert _files(archives) == ["900.tar.gz"]
    m._record_run_archive.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_fresh_run_copy_failure_publishes_nothing(monkeypatch, tmp_path):
    job = _finished_job(tmp_path, run_id=RUN_ID)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    m._publish_run_archive = MagicMock(side_effect=OSError("disk full (test)"))
    with pytest.raises(HTTPException) as exc:
        await m.archive_crawl(job)
    assert exc.value.status_code == 500
    assert _files(archives) == []
    assert _files(archives / ".staging") == []
    m._mark_as_archived.assert_not_awaited()
    assert (tmp_path / "storage" / "storage" / "datasets" / "x.fr" / "000000001.json").exists()


@pytest.mark.asyncio
async def test_archive_pending_local_tar_stands_as_run_tar(monkeypatch, tmp_path):
    job = _finished_job(tmp_path, run_id=RUN_ID)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    (archives / "900.tar.gz").write_bytes(b"pending-crawl-tar")
    result = await m.archive_crawl(job)
    assert result["archive_status"] == "pending_upload"
    assert (archives / f"{RUN_NAME}.tar.gz").read_bytes() == b"pending-crawl-tar"
    m._record_run_archive.assert_awaited_once_with("900", RUN_ID)
    m._mark_as_archived.assert_awaited_once_with("900")


@pytest.mark.asyncio
async def test_archive_run_id_with_local_data_skips_gcs_fallback(monkeypatch, tmp_path):
    # A780 C3 (T51) : données locales du run => voie fraîche, GCS jamais consulté (son tar
    # de crawl vient d'un run antérieur).
    job = _finished_job(tmp_path, run_id=RUN_ID)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    downloaded = tmp_path / "dl.tar.gz"
    downloaded.write_bytes(b"gcs-crawl-tar")
    m._retrieve_from_gcs_daemon = AsyncMock(return_value=str(downloaded))
    result = await m.archive_crawl(job)
    assert result["archive_status"] == "pending_upload"
    m._retrieve_from_gcs_daemon.assert_not_awaited()
    assert (archives / "900.tar.gz").exists()


# I1 : le marqueur run_archive_pending est posé, puis relu, AVANT toute copie d'un tar par run.

def _redis_store(job):
    """Blob Redis simulé : get_json rend une copie, set_json remplace le contenu."""
    store = dict(job)

    async def _set(key, value, *args, **kwargs):
        store.clear()
        store.update(value)

    cache = crawler_manager.cache_service
    cache.get_json = AsyncMock(side_effect=lambda key: dict(store))
    cache.set_json = AsyncMock(side_effect=_set)
    return store


def _arm_route(monkeypatch, tmp_path, route, job):
    """Les trois voies d'archive_crawl qui publient un tar par run."""
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    if route == "pending_local":
        (archives / "900.tar.gz").write_bytes(b"pending-crawl-tar")
    elif route == "gcs":
        downloaded = tmp_path / "dl.tar.gz"
        downloaded.write_bytes(b"gcs-crawl-tar")
        m._retrieve_from_gcs_daemon = AsyncMock(return_value=str(downloaded))
    return m, archives


# A780 Minor 9 (tâche 10) : la voie gcs ne publie plus de tar par run (test_a780_html_corrections.py).
ROUTES = ["fresh", "pending_local"]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_marker_is_recorded_before_the_run_tar_copy(monkeypatch, tmp_path, route):
    job = _finished_job(tmp_path, run_id=RUN_ID)
    m, archives = _arm_route(monkeypatch, tmp_path, route, job)
    store = _redis_store(job)
    seen = []
    real_publish = m._publish_run_archive

    def _spy(source, crawl_id, run_id):
        seen.append(store.get("run_archive_pending"))
        return real_publish(source, crawl_id, run_id)

    m._publish_run_archive = _spy
    await m.archive_crawl(job)
    assert seen == [RUN_NAME]
    assert (archives / f"{RUN_NAME}.tar.gz").exists()
    m._record_run_archive.assert_awaited_once_with("900", RUN_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_marker_not_read_back_publishes_no_run_tar_and_archives_on(
        monkeypatch, tmp_path, route, caplog):
    job = _finished_job(tmp_path, run_id=RUN_ID)
    m, archives = _arm_route(monkeypatch, tmp_path, route, job)
    cache = crawler_manager.cache_service
    cache.get_json = AsyncMock(side_effect=lambda key: dict(job))
    cache.set_json = AsyncMock()  # écriture « faite » mais avalée : la relecture ne la voit pas
    result = await m.archive_crawl(job)
    assert result["archive_status"] in ("pending_upload", "already_in_gcs")
    assert not (archives / f"{RUN_NAME}.tar.gz").exists()
    m._record_run_archive.assert_not_awaited()
    m._mark_as_archived.assert_awaited_once_with("900")
    assert f"RUN_ARCHIVE_PENDING_NOT_RECORDED crawl_id=900 run_id={RUN_ID}" in caplog.text


@pytest.mark.asyncio
async def test_marker_skipped_when_blob_carries_another_run(monkeypatch, tmp_path, caplog):
    job = _finished_job(tmp_path, run_id=OTHER_RUN_ID)  # le blob a été repris par un autre lancement
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    store = _redis_store(job)
    src = tmp_path / "src.tar.gz"
    src.write_bytes(b"x")
    assert await m._publish_run_archive_with_marker(str(src), "900", RUN_ID) is False
    assert not (archives / f"{RUN_NAME}.tar.gz").exists()
    assert "run_archive_pending" not in store
    assert "RUN_ARCHIVE_NOT_RECORDED" in caplog.text


@pytest.mark.asyncio
async def test_marker_skipped_when_blob_absent(monkeypatch, tmp_path):
    m, archives = _archive_manager(monkeypatch, tmp_path, _finished_job(tmp_path, run_id=RUN_ID))
    crawler_manager.cache_service.get_json = AsyncMock(return_value=None)
    src = tmp_path / "src.tar.gz"
    src.write_bytes(b"x")
    assert await m._publish_run_archive_with_marker(str(src), "900", RUN_ID) is False
    assert not (archives / f"{RUN_NAME}.tar.gz").exists()


@pytest.mark.asyncio
async def test_gcs_fallback_never_publishes_and_frees_the_downloaded_tar(monkeypatch, tmp_path):
    """Minor 10, A780 Minor 9, puis C3 (T51) : seul un job sans run_id prend le repli GCS ;
    il ne publie aucun tar par run, libère le tar téléchargé et marque le crawl archivé."""
    job = _finished_job(tmp_path)
    m, archives = _arm_route(monkeypatch, tmp_path, "gcs", job)
    m._publish_run_archive = MagicMock(side_effect=OSError("disk full (test)"))
    result = await m.archive_crawl(job)
    assert result["archive_status"] == "already_in_gcs"
    m._publish_run_archive.assert_not_called()
    m.cleanup_temp_download.assert_called_once_with("900")
    m._mark_as_archived.assert_awaited_once_with("900")


# A780 C3 (T51) : crawl à run_id SANS données locales (stash ou nettoyage passés).

def _job_without_data(tmp_path, datasets_dir=False, **extra):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    (storage / "crawler.log").write_text("log", encoding="utf-8")
    if datasets_dir:
        (storage / "storage" / "datasets").mkdir(parents=True, exist_ok=True)
    job = {"crawl_id": "900", "status": "finished", "domain": "x.fr",
           "storage_path": str(storage), "run_id": RUN_ID}
    job.update(extra)
    return job


def _gcs_present(m, tmp_path):
    downloaded = tmp_path / "dl.tar.gz"
    downloaded.write_bytes(b"gcs-crawl-tar-of-an-older-run")
    m._retrieve_from_gcs_daemon = AsyncMock(return_value=str(downloaded))


@pytest.mark.asyncio
@pytest.mark.parametrize("datasets_dir,final_count", [
    (False, 3), (True, 3), (False, None),
], ids=["datasets_absent", "datasets_empty", "counter_missing"])
async def test_archive_run_id_data_lost_answers_410(monkeypatch, tmp_path, datasets_dir, final_count):
    extra = {} if final_count is None else {"final_urls_crawled": final_count}
    job = _job_without_data(tmp_path, datasets_dir=datasets_dir, **extra)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    _gcs_present(m, tmp_path)
    with pytest.raises(HTTPException) as exc_info:
        await m.archive_crawl(job)
    assert exc_info.value.status_code == 410
    assert exc_info.value.detail == {"error_code": "run_data_lost", "crawl_id": "900",
                                     "run_id": RUN_ID, "run_archive_state": "missing"}
    m._mark_as_archived.assert_not_awaited()
    m._retrieve_from_gcs_daemon.assert_not_awaited()
    assert _files(archives) == []


@pytest.mark.asyncio
async def test_archive_run_id_dead_letter_answers_410_with_state(monkeypatch, tmp_path):
    job = _job_without_data(tmp_path, final_urls_crawled=3)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    _gcs_present(m, tmp_path)
    (archives / "dead_letter").mkdir()
    (archives / "dead_letter" / f"{RUN_NAME}.tar.gz").write_bytes(b"run-tar")
    with pytest.raises(HTTPException) as exc_info:
        await m.archive_crawl(job)
    assert exc_info.value.status_code == 410
    assert exc_info.value.detail["run_archive_state"] == "dead_letter"
    m._mark_as_archived.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_run_id_zero_results_takes_fresh_route(monkeypatch, tmp_path):
    job = _job_without_data(tmp_path, final_urls_crawled=0)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    _gcs_present(m, tmp_path)
    result = await m.archive_crawl(job)
    assert result["archive_status"] == "pending_upload"
    m._retrieve_from_gcs_daemon.assert_not_awaited()
    assert (archives / "900.tar.gz").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("where,status", [
    ("uploaded", "already_in_gcs"), ("local", "pending_upload"),
], ids=["run_tar_uploaded", "run_tar_local"])
async def test_archive_run_id_run_tar_marks_archived_without_gcs(monkeypatch, tmp_path, where, status):
    extra = {"final_urls_crawled": 3}
    if where == "uploaded":
        extra["run_archive"] = RUN_NAME
    job = _job_without_data(tmp_path, **extra)
    m, archives = _archive_manager(monkeypatch, tmp_path, job)
    _gcs_present(m, tmp_path)
    if where == "local":
        (archives / f"{RUN_NAME}.tar.gz").write_bytes(b"run-tar")
    result = await m.archive_crawl(job)
    assert result["archive_status"] == status
    m._mark_as_archived.assert_awaited_once_with("900")
    m._retrieve_from_gcs_daemon.assert_not_awaited()
    assert not (archives / "900.tar.gz").exists()


@pytest.mark.asyncio
async def test_dropdata_refused_when_previous_run_tar_missing(monkeypatch, tmp_path):
    prior = {"crawl_id": "900", "status": "archived", "run_id": RUN_ID}
    manager, cache_mocks, redis_mock, _ = _start_manager(monkeypatch, tmp_path, prior)
    with pytest.raises(HTTPException) as exc:
        await _start(manager, dropdata=True)
    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "previous_run_not_archived"
    assert exc.value.detail["crawl_id"] == "900"
    assert exc.value.detail["run_id"] == RUN_ID
    assert exc.value.detail["run_archive_state"] == "missing"
    redis_mock.set.assert_not_awaited()
    cache_mocks["set_json"].assert_not_awaited()
    cache_mocks["increment_key"].assert_not_awaited()
    manager._cleanup_stale_state_for_relaunch.assert_not_awaited()


@pytest.mark.asyncio
async def test_dropdata_refused_when_run_tar_dead_lettered(monkeypatch, tmp_path):
    prior = {"crawl_id": "900", "status": "archived", "run_id": RUN_ID, "run_archive": RUN_NAME}
    manager, cache_mocks, redis_mock, archives = _start_manager(monkeypatch, tmp_path, prior)
    (archives / "dead_letter").mkdir()
    (archives / "dead_letter" / f"{RUN_NAME}.tar.gz").write_bytes(b"x")
    with pytest.raises(HTTPException) as exc:
        await _start(manager, dropdata=True)
    assert exc.value.status_code == 409
    assert exc.value.detail["run_archive_state"] == "dead_letter"
    redis_mock.set.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("prior, local_run_tar", [
    (None, False),
    ({"crawl_id": "900", "status": "archived"}, False),
    ({"crawl_id": "900", "status": "failed", "run_id": RUN_ID}, False),
    ({"crawl_id": "900", "status": "finished", "run_id": RUN_ID}, True),
    ({"crawl_id": "900", "status": "archived", "run_id": RUN_ID, "run_archive": RUN_NAME}, False),
], ids=["no_previous", "no_run_id", "not_archivable", "local", "uploaded"])
async def test_dropdata_allowed(monkeypatch, tmp_path, prior, local_run_tar):
    manager, _, redis_mock, archives = _start_manager(monkeypatch, tmp_path, prior)
    if local_run_tar:
        (archives / f"{RUN_NAME}.tar.gz").write_bytes(b"x")
    with pytest.raises(_Sentinel):
        await _start(manager, dropdata=True)
    redis_mock.set.assert_awaited()


@pytest.mark.asyncio
async def test_start_without_dropdata_never_checks_run_tar(monkeypatch, tmp_path):
    prior = {"crawl_id": "900", "status": "archived", "run_id": RUN_ID}
    manager, _, redis_mock, _ = _start_manager(monkeypatch, tmp_path, prior)
    with pytest.raises(_Sentinel):
        await _start(manager, dropdata=False)
    redis_mock.set.assert_awaited()


@pytest.mark.asyncio
async def test_retrieve_run_archive_serves_pending_local_copy(monkeypatch, tmp_path):
    archives = _archives(monkeypatch, tmp_path)
    (archives / f"{RUN_NAME}.tar.gz").write_bytes(b"x")
    m = CrawlerManager.__new__(CrawlerManager)
    m._retrieve_from_gcs_daemon = AsyncMock()
    path, downloaded = await m.retrieve_run_archive("900", RUN_ID)
    assert path == str(archives / f"{RUN_NAME}.tar.gz")
    assert downloaded is False
    m._retrieve_from_gcs_daemon.assert_not_awaited()


@pytest.mark.asyncio
async def test_retrieve_run_archive_downloads_by_run_name(monkeypatch, tmp_path):
    _archives(monkeypatch, tmp_path)
    m = CrawlerManager.__new__(CrawlerManager)
    m._retrieve_from_gcs_daemon = AsyncMock(return_value="/app/download_results/x.tar.gz")
    path, downloaded = await m.retrieve_run_archive("900", RUN_ID)
    assert (path, downloaded) == ("/app/download_results/x.tar.gz", True)
    m._retrieve_from_gcs_daemon.assert_awaited_once_with(RUN_NAME)


# I-1 (revue de vague) : la copie du tar par run au stash passe aussi par le marqueur,
# et le set_json final du stash (qui pose stashed_at) ne l'efface pas.

def _stash_manager(monkeypatch, tmp_path, job, swallow_final_set=False):
    """stash_crawl sur un `finished` ; Redis simulé par _redis_store. swallow_final_set :
    le set_json qui pose stashed_at est avalé (cache_service.set_json avale ses erreurs),
    ceux du helper de marqueur persistent."""
    import os
    monkeypatch.setattr(os.path, "ismount", lambda p: True)
    stash_dir = tmp_path / "stash"
    stash_dir.mkdir()
    monkeypatch.setattr(settings, "STASH_SHARED_PATH", str(stash_dir))
    archives = _archives(monkeypatch, tmp_path)
    monkeypatch.setattr(crawler_manager, "_LockHeartbeat", _NoHeartbeat)
    cache = MagicMock()
    monkeypatch.setattr(crawler_manager, "cache_service", cache)
    store = _redis_store(job)
    real_set = cache.set_json.side_effect

    async def _set(key, value, *args, **kwargs):
        if swallow_final_set and "stashed_at" in value:
            return
        await real_set(key, value, *args, **kwargs)

    cache.set_json = AsyncMock(side_effect=_set)
    cache.redis_client = AsyncMock()
    cache.redis_client.exists = AsyncMock(return_value=0)
    cache.scan_keys_by_prefix = AsyncMock(return_value=[])
    m = CrawlerManager()
    m._acquire_ownership_lock = AsyncMock(return_value="replica")
    m._release_ownership_lock = AsyncMock(return_value=True)
    m._get_archives_disk_state = MagicMock(
        return_value={"free_bytes": 10**12, "total_bytes": 10**12, "used_pct": 0.0,
                      "file_count": 0, "oldest_file_age_seconds": None})
    m._estimate_archive_required_bytes = MagicMock(return_value=0)
    return m, store, archives


@pytest.mark.asyncio
async def test_stash_marker_is_recorded_before_the_run_tar_copy(monkeypatch, tmp_path):
    job = _finished_job(tmp_path, run_id=RUN_ID)
    m, store, archives = _stash_manager(monkeypatch, tmp_path, job)
    seen = []
    real_publish = m._publish_run_archive

    def _spy(source, crawl_id, run_id):
        seen.append(store.get("run_archive_pending"))
        return real_publish(source, crawl_id, run_id)

    m._publish_run_archive = _spy
    await m.stash_crawl(dict(job))
    assert seen == [RUN_NAME]
    assert (archives / f"{RUN_NAME}.tar.gz").exists()


@pytest.mark.asyncio
async def test_stash_final_write_keeps_marker_and_records_run_archive(monkeypatch, tmp_path):
    job = _finished_job(tmp_path, run_id=RUN_ID)
    m, store, archives = _stash_manager(monkeypatch, tmp_path, job)
    await m.stash_crawl(dict(job))
    assert store.get("stashed_at")
    assert store.get("run_archive") == RUN_NAME
    assert store.get("run_archive_pending") == RUN_NAME


@pytest.mark.asyncio
async def test_stash_copy_failure_keeps_marker_and_stashes_on(monkeypatch, tmp_path, caplog):
    job = _finished_job(tmp_path, run_id=RUN_ID)
    m, store, archives = _stash_manager(monkeypatch, tmp_path, job)
    m._publish_run_archive = MagicMock(side_effect=OSError("disk full (test)"))
    await m.stash_crawl(dict(job))
    assert store.get("stashed_at")
    assert store.get("run_archive_pending") == RUN_NAME
    assert "run_archive" not in store
    assert "RUN_ARCHIVE_STASH_COPY_FAILED" in caplog.text


@pytest.mark.asyncio
async def test_stash_with_swallowed_final_write_does_not_republish_under_old_run(
        monkeypatch, tmp_path, caplog):
    """Scénario de la revue : le set_json final du stash est avalé ; le tar par run
    est envoyé en GCS (disparu du dossier local) ; relance sans dropdata => run neuf."""
    job = _finished_job(tmp_path, run_id=RUN_ID)
    m, store, archives = _stash_manager(monkeypatch, tmp_path, job, swallow_final_set=True)
    await m.stash_crawl(dict(job))
    assert "stashed_at" not in store and store.get("status") == "finished"
    assert store.get("run_archive_pending") == RUN_NAME
    (archives / f"{RUN_NAME}.tar.gz").unlink()  # le démon l'a envoyé en GCS
    assert m._previous_run_archive_state("900", dict(store)) == "missing"
    prior = dict(store)
    manager, cache_mocks, redis_mock, _ = _start_manager(monkeypatch, tmp_path, prior)
    with pytest.raises(_Sentinel):
        await _start(manager, dropdata=False)
    written = [c.args[1].get("run_id") for c in cache_mocks["set_json"].await_args_list
               if len(c.args) > 1]
    assert written[0] != RUN_ID
    assert f"PREVIOUS_RUN_ARCHIVE_UNCERTAIN crawl_id=900 run_id={RUN_ID}" in caplog.text
