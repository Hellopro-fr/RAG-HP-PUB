import asyncio
import json
import logging
import os
import re
import signal
import tempfile
import shutil
import threading
import time
import uuid
import anyio
import tarfile
import hashlib
from datetime import datetime, timezone
from typing import Dict, Optional, Any, List, Tuple

import aiofiles
import httpx
from fastapi import HTTPException, status
from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

from app.core.config import settings
from app.core import archived_status_repair
from app.core.known_urls import prepare_known_urls_file
from common_utils.redis import cache_service
from app.schemas.crawler import CrawlStatus, IncludeInArchive, ReindexResponse

logger = logging.getLogger(__name__)

# A prefix for all crawl-related keys in Redis
CRAWL_JOB_PREFIX = "crawl_job:"
# A549: stash is an allowlist on status, and a crawl that an in-flight job
# reads as its previous_crawl_id is never stashed.
STASHABLE_STATUSES = ("finished", "failed", "stopped")
IN_FLIGHT_STATUSES = ("starting", "running", "restarting_oom", "stopping")
# Distributed lock prefix — separate from state document to avoid stale-key deadlocks.
# Lock keys have a TTL and are refreshed by heartbeat; state keys can persist for observability.
CRAWL_LOCK_PREFIX = "crawl_lock:"
CRAWL_LOCK_TTL_SECONDS = 600  # 10 minutes — refreshed every heartbeat (60s)
# The global counter for running jobs
CRAWL_RUNNING_COUNT_KEY = "crawl_jobs:running_count"
# The dynamic global max crawls key in Redis
CRAWL_MAX_GLOBAL_KEY = "crawl_jobs:max_global_crawls"

CRAWL_UPDATES_CHANNEL = "crawl_updates"
# Stale thresholds now in config.py (settings.STALE_JOB_THRESHOLD_LOCAL / _REMOTE)

# Webhook retry configuration
WEBHOOK_RETRY_DELAYS = [5, 30, 120]  # seconds between attempts (exponential backoff)
FAILED_CALLBACKS_KEY = "crawl_jobs:failed_callbacks"
WEBHOOK_DEADLETTER_DRAIN_PER_TICK = 5  # bounded replay batch per reconcile tick

# Capacity short-circuit + Redis retry (Spec 2026-05-22).
# See docs/superpowers/specs/2026-05-22-start-crawl-capacity-short-circuit-design.md
REPLICA_CAP_RETRY_AFTER_S = 5
GLOBAL_CAP_RETRY_AFTER_S = 15
_REDIS_RETRY_ATTEMPTS = 2  # 2 retries = 3 total attempts
_REDIS_RETRY_BACKOFF_MS = 50

# A780 (E1/E3/E4) : lecture du HTML par run. Forme du run_id = D3 (YYYYMMDDTHHMMSSZ-<8 hex>) ;
# elle borne aussi les noms du tar et du cache (aucun « / » possible).
HTML_RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-fA-F]{8}$")
# Sous DOWNLOAD_RESULTS_PATH, jamais sous CRAWLER_STORAGE_PATH (tout dossier y est pris pour un crawl).
HTML_RUN_CACHE_DIRNAME = "html_runs"
HTML_RUN_CACHE_TTL_SECONDS = 24 * 3600


class HtmlLookupError(Exception):
    """A780 E3 : lecture /html terminée sans contenu, avec son code
    (crawl_inconnu, run_inconnu, donnees_introuvables, url_absente)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# A780 U3c : préfixe que tools/download_daemon.sh (download_error_line) écrit en tête du
# marqueur .error quand l'objet est absent de GCS. Même littéral des deux côtés (test).
GCS_OBJECT_MISSING_PREFIX = "NOT_FOUND:"


class GcsObjectMissingError(HTTPException):
    """A780 U3c : objet absent de GCS (le démon a classé l'échec du cp comme absence).
    Reste un 502 pour tous les appelants existants de _retrieve_from_gcs_daemon() ;
    seule resolve_run_dataset_dir() le traduit en HtmlLookupError("run_inconnu")."""

    def __init__(self, detail: str):
        super().__init__(status_code=status.HTTP_502_BAD_GATEWAY, detail=detail)

# Replica identity for ownership-safe Redis locks. Generated once per process.
# Used by stash/unstash to avoid clobbering a new acquirer's lock after TTL expiry.
import socket as _socket
REPLICA_ID = f"{_socket.gethostname()}-{uuid.uuid4().hex[:8]}"


def _new_run_id(now: datetime) -> str:
    """A780 (D3) : run_id d'un lancement, `YYYYMMDDTHHMMSSZ-<8 hex>` (UTC, 25 caractères).

    `now` est l'heure UTC naïve de start_crawl (datetime.utcnow())."""
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"


def _run_started_epoch(run_id: Optional[str]) -> Optional[float]:
    """A780 Minor 9 : début du run (secondes epoch UTC) lu dans son run_id
    (`YYYYMMDDTHHMMSSZ-<8 hex>`, _new_run_id) ; None si la forme est invalide."""
    if not isinstance(run_id, str) or not HTML_RUN_ID_RE.match(run_id):
        return None
    started = datetime.strptime(run_id[:16], "%Y%m%dT%H%M%SZ")
    return started.replace(tzinfo=timezone.utc).timestamp()


def _resolve_run_id(now: datetime, is_restart: bool, carry_run_id: Optional[str],
                    prior_job_info: Optional[dict], dropdata: Any,
                    prior_run_archive_state: Optional[str] = None) -> str:
    """A780 (D3) : run_id du lancement en cours.

    - relance OOM (is_restart) : le run d'origine, transmis par carry_run_id ;
    - reprise d'un crawl stashé (même prédicat que l'unstash de start_crawl :
      stashed_at présent, pas de dropdata) : le run du blob précédent ;
    - relance sans dropdata d'un crawl `finished` jamais archivé (I1) : le run du blob
      précédent, SEULEMENT sur preuve positive — état `missing` (_previous_run_archive_state)
      et ni run_archive ni run_archive_pending sur le blob ; sinon son tar par run ne
      serait jamais publié sous ce run ;
    - tout autre lancement : un run neuf.
    Un run à conserver absent (blob antérieur à A780) donne un run neuf."""
    if is_restart:
        return carry_run_id or _new_run_id(now)
    if prior_job_info and prior_job_info.get("stashed_at") and not dropdata:
        return prior_job_info.get("run_id") or _new_run_id(now)
    if (prior_job_info and not dropdata and prior_job_info.get("run_id")
            and prior_job_info.get("status") == "finished"
            and prior_run_archive_state == "missing"
            and not prior_job_info.get("run_archive")
            and not prior_job_info.get("run_archive_pending")):
        return prior_job_info["run_id"]
    return _new_run_id(now)


async def _with_retry(callable_coro, *args, **kwargs):
    """Run a Redis call with bounded retry on transient connection errors.

    Wraps `cache_service.*` async helpers. On (RedisConnectionError, RedisTimeoutError,
    OSError) retries up to _REDIS_RETRY_ATTEMPTS times with _REDIS_RETRY_BACKOFF_MS ms
    backoff between attempts. Other exceptions propagate immediately.

    Spec: docs/superpowers/specs/2026-05-22-start-crawl-capacity-short-circuit-design.md
    """
    for attempt in range(_REDIS_RETRY_ATTEMPTS + 1):
        try:
            return await callable_coro(*args, **kwargs)
        except (RedisConnectionError, RedisTimeoutError, OSError) as e:
            if attempt >= _REDIS_RETRY_ATTEMPTS:
                raise
            logger.warning(
                f"Redis transient error on attempt {attempt + 1}/{_REDIS_RETRY_ATTEMPTS + 1}: {e}. Retrying."
            )
            await asyncio.sleep(_REDIS_RETRY_BACKOFF_MS / 1000.0)


def _mtime_or_none(path: str) -> Optional[float]:
    """mtime of `path`, or None when it does not exist.

    Any OTHER OSError propagates on purpose: "unreadable" is not "absent", and a
    caller that conflated the two would treat a permissions problem as evidence.
    """
    try:
        return os.path.getmtime(path)
    except FileNotFoundError:
        return None


def _move_done_is_fresh(done_mtime: Optional[float], stashed_at: Optional[str]) -> bool:
    """True only when a .move-done marker provably belongs to the CURRENT stash.

    The marker is named `{crawl_id}.move-done` and carries no trace of the attempt
    that produced it, so on its own it cannot tell "my attempt, cut a moment ago"
    from "an attempt four months ago". A marker written AFTER the current stash
    began is necessarily this stash's; one written before belongs to an earlier one.

    Both clocks are the same kernel's: the mtime comes from the host daemon's touch
    on a bind-mounted results dir (docker-compose.yml:1361), stashed_at from
    datetime.utcnow() in the container. No drift to compensate.

    Strictly newer, on purpose: a stash and an archive inside the same second read
    as stale, so we delete and re-request, and the daemon replays its idempotent
    already-moved branch (tools/download_daemon.sh:86-91) -- one extra round trip,
    correct outcome. The error leans the safe way.

    Missing or unparseable evidence returns False: absence of proof is not proof.
    """
    if done_mtime is None or not stashed_at:
        return False
    try:
        stashed_epoch = _parse_iso_naive_utc(stashed_at).replace(
            tzinfo=timezone.utc).timestamp()
    except (ValueError, TypeError):
        return False
    return done_mtime > stashed_epoch


def _parse_iso_naive_utc(value: str) -> datetime:
    """Parse an ISO 8601 datetime string and return a NAIVE UTC datetime.

    Handles both naive (``2026-05-20T08:24:01``) and tz-aware
    (``2026-05-20T08:24:01Z``, ``+00:00``, ``+05:00``) inputs. tz-aware values
    are converted to UTC then stripped of tzinfo so they subtract safely
    against ``datetime.utcnow()`` used elsewhere in this module.

    Why: ``datetime.fromisoformat()`` on Python 3.11+ returns tz-aware
    datetimes when the input carries a ``Z`` or offset suffix. Subtracting
    a tz-aware datetime from naive ``utcnow()`` raises
    ``TypeError: can't subtract offset-naive and offset-aware datetimes``.
    External writers (legacy PHP, migration scripts) sometimes emit
    Z-suffixed strings into ``last_heartbeat`` / ``start_time`` Redis fields
    even though this codebase's convention is naive UTC.
    """
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _count_files_in_dir(path: str) -> int:
    """Safely counts files in a directory, excluding Crawlee metadata."""
    if not os.path.isdir(path):
        return 0
    try:
        count = 0
        for name in os.listdir(path):
            # Exclude Crawlee metadata (__metadata__.json) and dedup sidecars
            # (__collapsed_urls.json) — not crawled pages.
            if name.startswith('__'):
                continue
            if os.path.isfile(os.path.join(path, name)):
                count += 1
        return count
    except OSError:
        return 0


def _flatten_params_for_php(params: Any, parent_key: str = "") -> List[Tuple[str, Any]]:
    """Flatten a dict/list payload into a list of (key, value) tuples using
    PHP-style bracket notation, so PHP's $_GET can parse it as a nested array.

    Background:
        httpx's GET ``params=dict`` serializes nested dict values via ``str()``,
        producing e.g. ``metrics={'processed': 100}`` (Python dict-str). PHP
        then sees ``$_GET['metrics']`` as a string instead of an array, and
        subscripting it silently returns ``0`` because
        ``(int)$_GET['metrics']['processed']`` evaluates to ``(int)'{'``.

    Examples:
        {"metrics": {"processed": 100}}     -> [("metrics[processed]", 100)]
        {"jsonl": ["a.jsonl", "b.jsonl"]}   -> [("jsonl[0]", "a.jsonl"),
                                                 ("jsonl[1]", "b.jsonl")]
        {"deep": {"a": {"b": 1}}}           -> [("deep[a][b]", 1)]

    ``None`` values are emitted as empty strings to preserve the previous
    httpx behavior (``None`` -> ``""`` in the query string).
    """
    items: List[Tuple[str, Any]] = []

    if isinstance(params, dict):
        for k, v in params.items():
            new_key = f"{parent_key}[{k}]" if parent_key else str(k)
            items.extend(_flatten_params_for_php(v, new_key))
    elif isinstance(params, list):
        for idx, v in enumerate(params):
            new_key = f"{parent_key}[{idx}]"
            items.extend(_flatten_params_for_php(v, new_key))
    elif params is None:
        items.append((parent_key, ""))
    else:
        items.append((parent_key, params))

    return items


# Thread-safe locks for concurrent archive generation (keyed by archive path)
_archive_locks: Dict[str, threading.Lock] = {}
_archive_locks_guard = threading.Lock()

async def _read_callback_isError(storage_path: str) -> Optional[str]:
    """
    Read isError from _callback_payload.json in the crawl storage dir.
    Returns None if the file is missing, unreadable, or has no isError field.
    Never raises — failures are logged at debug level and treated as 'no error'.
    """
    payload_path = os.path.join(storage_path, '_callback_payload.json')
    if not os.path.exists(payload_path):
        return None
    try:
        async with aiofiles.open(payload_path, 'r') as f:
            content = await f.read()
        data = json.loads(content)
        is_error = data.get('isError', '')
        return is_error if isinstance(is_error, str) and is_error else None
    except Exception as e:
        logger.debug(f"Failed to read isError from {payload_path}: {e}")
        return None

async def _read_queue_stats(storage_path: str) -> Tuple[Optional[int], Optional[int]]:
    """Read {storage_path}/_queue_stats.json written by the Node queue-stats publisher.
    Returns (total, remaining); (None, None) if absent or unreadable."""
    stats_path = os.path.join(storage_path, '_queue_stats.json')
    try:
        async with aiofiles.open(stats_path, 'r') as f:
            data = json.loads(await f.read())
        return data.get('total_request_count'), data.get('pending_request_count')
    except Exception:
        return None, None

class _LockHeartbeat:
    """
    Async context manager that renews a Redis lock TTL while a long-running
    operation holds the lock. Ownership-safe: only refreshes if the lock
    value still matches our expected_value, preventing accidental refresh
    of a lock taken over after our TTL lapsed.

    Bounded by max_duration_seconds: past this cap the heartbeat stops
    renewing, letting TTL expire so a truly hung op cannot indefinitely
    hold the lock.

    Usage:
        lock_value = await self._acquire_ownership_lock(key, ttl)
        try:
            async with _LockHeartbeat(self, key, lock_value, ttl, interval, max_duration):
                await long_running_op()
        finally:
            await self._release_ownership_lock(key, lock_value)
    """

    # Lua script: only EXPIRE if current value still matches expected.
    # Returns 1 on success, 0 on value mismatch (lock taken over).
    _LUA_REFRESH = (
        "if redis.call('get', KEYS[1]) == ARGV[1] then "
        "return redis.call('expire', KEYS[1], ARGV[2]) "
        "else return 0 end"
    )

    def __init__(
        self,
        cm,
        lock_key: str,
        lock_value: str,
        ttl_seconds: int,
        interval_seconds: int,
        max_duration_seconds: int,
    ):
        self._cm = cm
        self._lock_key = lock_key
        self._lock_value = lock_value
        self._ttl = ttl_seconds
        self._interval = interval_seconds
        self._max_duration = max_duration_seconds
        self._task: Optional[asyncio.Task] = None
        self._started_at: float = 0.0

    async def __aenter__(self) -> "_LockHeartbeat":
        self._started_at = time.monotonic()
        self._task = asyncio.create_task(
            self._run(), name=f"lock-heartbeat:{self._lock_key}"
        )
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def _run(self) -> None:
        """Heartbeat loop: renew lock TTL via Lua CAS until stopped or cancelled."""
        try:
            while True:
                await asyncio.sleep(self._interval)
                elapsed = time.monotonic() - self._started_at
                if elapsed > self._max_duration:
                    logger.error(
                        f"Lock heartbeat for '{self._lock_key}' exceeded "
                        f"max_duration_seconds={self._max_duration}; "
                        f"stopping renewals."
                    )
                    return
                try:
                    result = await cache_service.redis_client.eval(
                        self._LUA_REFRESH, 1,
                        self._lock_key, self._lock_value, str(self._ttl),
                    )
                    if result == 0:
                        logger.warning(
                            f"Lock '{self._lock_key}' no longer owned by us "
                            f"(value mismatch). Stopping heartbeat."
                        )
                        return
                except Exception as e:
                    logger.warning(
                        f"Lock heartbeat refresh failed for "
                        f"'{self._lock_key}': {e}"
                    )
        except asyncio.CancelledError:
            return


class CrawlerManager:
    """
    Manages the lifecycle of crawler subprocesses.
    This class is now stateless, using Redis as the source of truth for job status.
    It maintains a small in-memory dict of active process handles for this specific replica.
    """

    # Maps internal error codes to human-readable French messages
    # for storage in the database column `message_erreur_crawling` (VARCHAR 250).
    ERROR_MESSAGE_MAP = {
        "OOM_MAX_RESTARTS": "Out Of Memory",
        "OOM_RELAUNCH": "Out Of Memory",
        "limitQuestionMark": "Arrêt sur paramètre (?)",
        "limitDiez": "Arrêt sur ancre (#)",
        "circuitBreaker": "Circuit breaker déclenché",
        "limitErrors": "Trop d'erreurs HTTP rencontrées",
        "limitCrawl": "Limite de 5000 URLs atteinte",
        "limitQueue": "File d'attente d'URLs trop volumineuse",
        "limitNewUrls": "Trop de nouvelles URLs détectées",
        "stoppedManually": "Arrêté manuellement",
        "insufficientData": "Données insuffisantes",
        "PAYLOAD_READ_ERROR": "Erreur lecture payload",
    }

    @staticmethod
    def _map_error_to_message(is_error: str, exit_code: int = 0) -> str:
        """Maps internal error codes to human-readable French messages for DB storage."""
        if not is_error:
            return ""
        msg = CrawlerManager.ERROR_MESSAGE_MAP.get(is_error, "")
        if not msg:
            msg = f"Erreur inconnue : {is_error}"
        return msg[:250]  # Truncate for VARCHAR(250)

    @staticmethod
    def _classify_exit_code(exit_code: Optional[int]) -> Tuple[Optional[str], Optional[str]]:
        """Returns (error_message, failure_cause) for a subprocess exit code.

        Returns (None, None) for success codes (0, 2) and any other "no-failure" inputs.
        """
        if exit_code == -1:
            return ("Out Of Memory", "oom_max_restarts")
        elif exit_code == 3:
            return ("Out Of Memory", "oom_relaunch")
        elif exit_code == 4:
            return ("Update crawl failed: previous crawl data was empty or unavailable", "update_mode_no_data")
        elif exit_code == 5:
            return ("Connexion Redis perdue (crawl bloqué)", "redis_lost")
        elif exit_code == 6:
            return ("Crawl bloqué — aucune progression URL", "progress_stalled")
        elif exit_code == 7:
            return ("Le domaine a changé : toutes les URLs redirigent vers un autre domaine", "domain_changed")
        elif exit_code == 8:
            return ("Proxy bloqué — mur 403/anti-bot persistant", "proxy_blocked")
        elif exit_code == 9:
            return ("Domaine injoignable (DNS/connexion) — hôte mort", "domain_dead")
        elif exit_code == 10:
            return ("Service de détection de langue indisponible", "detection_unavailable")
        elif exit_code in (137, -9):
            return ("Processus tué (SIGKILL) - OOM Kill ou redémarrage forcé", "killed_oom_system")
        elif exit_code is not None and exit_code < 0:
            return (f"Processus terminé par signal {abs(exit_code)}", "signal_killed")
        elif exit_code is not None and exit_code not in (0, 2, 3, 4, 5, 6, 7, 8, 9, -1, 137):
            return (f"Erreur inattendue (code de sortie: {exit_code})", "unknown")
        else:
            return (None, None)

    def __init__(self):
        # This dictionary ONLY tracks processes running on THIS replica.
        # The global state is in Redis.
        self.local_processes: Dict[str, asyncio.subprocess.Process] = {}
        # crawl_ids with an in-flight auto-stash task on this (leader) replica.
        # Prevents the sweep from re-selecting a crawl whose tar is still running
        # across ticks (slot starvation / log churn). The Redis stash_lock is the
        # real cross-replica guard; this is a same-leader throughput optimization.
        self._auto_stash_inflight: set = set()

    def _kill_process_group(self, pid: int):
        """Kill a process and all its children via the process group."""
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            logger.info(f"Killed process group for PID {pid}")
        except ProcessLookupError:
            logger.debug(f"Process group for PID {pid} already terminated")
        except Exception as e:
            logger.warning(f"Could not kill process group for PID {pid}: {e}")

    async def _publish_update(self, crawl_id: str, status: str):
        """Publie une mise à jour du statut d'un job sur le canal Pub/Sub de Redis."""
        try:
            # Création du message au format JSON
            message = json.dumps({
                "crawl_id": crawl_id,
                "status": status,
                "timestamp": datetime.utcnow().isoformat()
            })
            # Publication sur le canal
            await cache_service.publish(CRAWL_UPDATES_CHANNEL, message)
            logger.info(f"Published update for '{crawl_id}': status changed to '{status}'")
        except Exception as e:
            logger.error(f"Failed to publish update for job '{crawl_id}': {e}", exc_info=True)

    async def start_crawl(self, domain: str, start_url: str, crawl_id: str, callback_url: str, failure_callback_url: Optional[str], params: Dict[str, Any], is_restart: bool = False, oom_restart_count: int = 0, carry_gcs_tar_stale: bool = False, carry_run_id: Optional[str] = None, known_urls_gz: Optional[str] = None, known_urls_count: Optional[int] = None) -> str:
        # Check if a crawl with this ID is already running on this instance
        if crawl_id in self.local_processes:
            proc = self.local_processes[crawl_id]
            if proc.returncode is None:
                logger.warning(f"Crawl job '{crawl_id}' is already running on this instance. Request rejected.")
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"A crawl job with ID '{crawl_id}' is already in progress on this service instance."
                )
            else:
                logger.info(f"Crawl job '{crawl_id}' found in local processes but is finished. Clearing for restart.")
                del self.local_processes[crawl_id]
        
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        lock_key = f"{CRAWL_LOCK_PREFIX}{crawl_id}"
        job_storage_path = os.path.join(settings.CRAWLER_STORAGE_PATH, crawl_id)

        # Capture the prior Redis record BEFORE the fresh job_data write below
        # (the set_json a few lines down overwrites it). Used by the resume-on-start
        # unstash to detect a stashed crawl being relaunched. is_restart (OOM
        # relaunch) never stashes, so skip the read there.
        prior_job_info = None if is_restart else await cache_service.get_json(job_key)

        # A780 (D2b): a dropdata start erases the previous run's dataset (Node,
        # crawler/src/main.ts dropDataset) and, for a stashed crawl, its stash tar
        # (below). Refuse while that run's own tar is neither pending upload nor
        # uploaded. Nothing has been claimed or written at this point.
        if params.get("dropdata") and not is_restart:
            run_archive_state = self._previous_run_archive_state(crawl_id, prior_job_info)
            if run_archive_state in ("dead_letter", "missing"):
                logger.warning(
                    f"PREVIOUS_RUN_NOT_ARCHIVED crawl_id={crawl_id} "
                    f"run_id={prior_job_info.get('run_id')} state={run_archive_state}"
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "error_code": "previous_run_not_archived",
                        "crawl_id": crawl_id,
                        "run_id": prior_job_info.get("run_id"),
                        "run_archive_state": run_archive_state,
                    },
                )

        # Build job data early (pid will be patched after spawn).
        # last_heartbeat is set to now() immediately so concurrent reconciliation
        # on other replicas sees a fresh heartbeat — preventing the 60s blind
        # window between start_crawl and the first monitor-loop tick.
        now = datetime.utcnow()
        # A780 (D3) : run_id du lancement — neuf, ou conservé (relance OOM, reprise de stash, I1 :
        # `finished` en état `missing` sans run_archive ni run_archive_pending).
        # I1 : état du tar du run précédent, lu AVANT l'écriture du blob neuf (comme prior_job_info).
        prior_run_archive_state = None
        if not is_restart and not params.get("dropdata"):
            prior_run_archive_state = self._previous_run_archive_state(crawl_id, prior_job_info)
        run_id = _resolve_run_id(now, is_restart, carry_run_id, prior_job_info, params.get("dropdata"),
                                 prior_run_archive_state=prior_run_archive_state)
        if (prior_run_archive_state in ("dead_letter", "missing")
                and prior_job_info.get("status") == "finished"
                and not prior_job_info.get("stashed_at")
                and run_id != prior_job_info.get("run_id")
                and (prior_run_archive_state == "dead_letter" or prior_job_info.get("run_archive_pending"))):
            # Cas incertain : le tar du run précédent a pu être publié (dead_letter, marqueur
            # posé sans run_archive). Run neuf ; ce tar n'est jamais republié sous l'ancien run.
            logger.warning(
                f"PREVIOUS_RUN_ARCHIVE_UNCERTAIN crawl_id={crawl_id} "
                f"run_id={prior_job_info.get('run_id')} state={prior_run_archive_state} "
                f"pending={bool(prior_job_info.get('run_archive_pending'))}"
            )
        job_data = {
            "crawl_id": crawl_id, "run_id": run_id, "status": "starting", "domain": domain,
            "start_url": start_url, "start_time": now,
            "last_heartbeat": now,
            "storage_path": job_storage_path,
            "callback_url": callback_url,
            "failure_callback_url": failure_callback_url, "pid": None,
            "crawl_mode": params.get("crawlMode", "standard"),
            "previous_crawl_id": params.get("previousCrawlId"),
            "params": params,
            "oom_restart_count": oom_restart_count,
            "replica_id": os.uname().nodename
        }

        # A456 (spec 4.9): a dropData start is a clean restart, so any
        # crawls/<crawl_id>.tar.gz already in GCS belongs to a previous generation
        # (the tar uploaded before the 13 -> 14 switch). Flag the blob so
        # archive_crawl does not take that tar for this crawl's own archive.
        if params.get("dropdata"):
            job_data["gcs_tar_stale"] = True
        elif carry_gcs_tar_stale:
            # A456 (spec 4.9): an OOM relaunch rebuilds the blob with dropdata=False;
            # keep the flag the original dropData start set.
            job_data["gcs_tar_stale"] = True

        # Preserve stashed_at into the fresh record so the write below does not
        # clear it before the resume-on-start unstash runs: unstash_crawl
        # re-validates stashed_at against Redis (TOCTOU) and would 409 NOT_STASHED
        # if it were already gone. unstash_crawl clears it after restoring.
        # F3 (décision 2026-06-12) : la reprise vaut pour TOUT statut gen-1 (continuer un
        # crawl finished est courant — ex. traitement post-webhook cassé). Le danger
        # tar-périmé (incident 06-10, blobs 6430/6690) est fermé par la CONSOMMATION au
        # start : l'unstash restaure les données, efface stashed_at et supprime le tar
        # GCS — rien ne survit jusqu'au blob terminal gen-2. Seule exception : dropData
        # explicite (intention de repartir propre) — unstash-puis-drop gaspillerait un
        # téléchargement GCS.
        if prior_job_info and prior_job_info.get("stashed_at"):
            if not params.get("dropdata"):
                job_data["stashed_at"] = prior_job_info["stashed_at"]
            else:
                logger.warning(
                    f"start_crawl '{crawl_id}': dropping gen-1 stashed_at="
                    f"{prior_job_info['stashed_at']} (explicit dropdata — clean restart); "
                    f"GCS stash tar deletion will be requested once the start claim commits."
                )

        # --- CAPACITY SHORT-CIRCUITS (Spec 2026-05-22) ---
        # A. LOCAL capacity check — in-memory, ZERO Redis ops.
        # Runs BEFORE any Redis op so a saturated replica costs nothing on Redis.
        if not is_restart:
            active_local = sum(1 for p in self.local_processes.values() if p.returncode is None)
            if active_local >= settings.MAX_CONCURRENT_CRAWLS:
                logger.warning(
                    f"Max concurrent crawls for this replica reached. Rejecting job '{crawl_id}'. "
                    f"No Redis ops performed."
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    headers={"Retry-After": str(REPLICA_CAP_RETRY_AFTER_S)},
                    detail={
                        "error_code": "REPLICA_CAPACITY_EXCEEDED",
                        "message": "This service instance is at its maximum capacity.",
                        "replica_capacity": settings.MAX_CONCURRENT_CRAWLS,
                        "rejected_request": {"crawl_id": crawl_id, "domain": domain},
                    },
                )

        # B. GLOBAL capacity READ probe — 2 non-mutating Redis ops.
        # If full, return 503 BEFORE the mutating lock SET / state write / INCR.
        # Probe is best-effort (non-atomic across the 2 reads); the race-safe
        # INCR backstop below (section C) is the final authority on capacity.
        # `current_max_global` initialized here so section C has a value to compare
        # against even on is_restart=True (where the probe + backstop are skipped).
        current_max_global = settings.DEFAULT_MAX_GLOBAL_CRAWLS
        if not is_restart:
            redis_max_global_str = await _with_retry(cache_service.get_key, CRAWL_MAX_GLOBAL_KEY)
            current_max_global = int(redis_max_global_str) if redis_max_global_str else settings.DEFAULT_MAX_GLOBAL_CRAWLS
            current_running_str = await _with_retry(cache_service.get_key, CRAWL_RUNNING_COUNT_KEY)
            current_running = int(current_running_str) if current_running_str else 0
            if current_running >= current_max_global:
                logger.warning(
                    f"Global capacity probe shows full ({current_running}/{current_max_global}). "
                    f"Rejecting '{crawl_id}'. No mutating Redis ops performed."
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    headers={"Retry-After": str(GLOBAL_CAP_RETRY_AFTER_S)},
                    detail={
                        "error_code": "GLOBAL_CAPACITY_EXCEEDED",
                        "message": "The service has reached its global concurrency limit.",
                        "global_limit": current_max_global,
                        "current_running": current_running,
                    },
                )

        # --- DISTRIBUTED LOCK via SET NX (mutating; runs only after capacity probes passed) ---
        # Lock key: crawl_lock:{id} with TTL — prevents duplicate crawl_ids across replicas.
        # State key: crawl_job:{id} — persists for observability, no locking semantics.
        if not is_restart:
            claimed = await _with_retry(
                cache_service.redis_client.set,
                lock_key, crawl_id, nx=True, ex=CRAWL_LOCK_TTL_SECONDS,
            )
            if not claimed:
                logger.warning(f"Crawl job '{crawl_id}' is already running globally (lock NX failed). Request rejected.")
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"A crawl job with ID '{crawl_id}' is already in progress."
                )

        # Write the state document (always, for both normal starts and OOM restarts)
        await _with_retry(cache_service.set_json, job_key, job_data)

        # --- CAPACITY RACE-SAFE BACKSTOP (last line of defense) ---
        # Helper to rollback both lock claim and counter on rejection.
        # INVARIANT: OOM restarts (is_restart=True) bypass both lock claim and capacity checks,
        # so rollback is never needed. If capacity checks are ever added for restarts,
        # this guard must be updated to also handle the restart path.
        async def _rollback_claim(decrement_counter: bool = False):
            if not is_restart:
                await _with_retry(cache_service.delete_key, lock_key)
                await _with_retry(cache_service.delete_key, job_key)
                if decrement_counter:
                    await _with_retry(cache_service.safe_decrement_key, CRAWL_RUNNING_COUNT_KEY)

        # Atomic global INCR with race-safe rollback. Probe (section B) may have been
        # stale by the time we get here (another replica raced ahead); INCR + check
        # is the final authority.
        if not is_restart:
            new_count = await _with_retry(cache_service.increment_key, CRAWL_RUNNING_COUNT_KEY)
            if new_count > current_max_global:
                # Single-source rollback: counter decrement + lock del + state del.
                await _rollback_claim(decrement_counter=True)
                logger.warning(
                    f"Global concurrency limit reached after INCR race ({new_count - 1}/{current_max_global}). "
                    f"Rejecting '{crawl_id}'."
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    headers={"Retry-After": str(GLOBAL_CAP_RETRY_AFTER_S)},
                    detail={
                        "error_code": "GLOBAL_CAPACITY_EXCEEDED",
                        "message": "The service has reached its global concurrency limit.",
                        "global_limit": current_max_global,
                        "current_running": new_count - 1
                    }
                )

        # --- AUTO-STASH: resume-on-start ---
        # If this crawl's own data is stashed in GCS, restore it BEFORE storage
        # setup so the crawl resumes from its request_queue instead of starting
        # fresh (which would orphan the GCS stash + waste local disk). Runs before
        # _cleanup_stale_state_for_relaunch so the restored stale completion marker
        # is stripped. Mirrors the previous_crawl_id restore + /results unstash.
        # F3 : même prédicat que le carry ci-dessus (not params.get("dropdata")) — un
        # carry droppé ne doit PAS unstasher (409 NOT_STASHED → rollback → start échoue).
        if prior_job_info and prior_job_info.get("stashed_at") and not params.get("dropdata"):
            logger.info(f"Crawl '{crawl_id}' is stashed; unstashing from GCS to resume "
                        f"instead of starting fresh.")
            try:
                await self.unstash_crawl(prior_job_info)
                # unstash_crawl cleared stashed_at in Redis, but it operates on a re-fetched
                # blob — NOT this in-memory job_data (which still carries the stashed_at copied
                # in above for the unstash TOCTOU). Pop it here so the pid/status patch below
                # (set_json) and the monitor's later terminal write do not re-persist a phantom
                # stashed_at into the gen-2 blob. Left in place, /results on a sibling replica
                # would re-unstash an already-deleted GCS stash tar and return 502.
                job_data.pop("stashed_at", None)
            except HTTPException:
                await _rollback_claim(decrement_counter=True)
                raise
            except Exception as e:
                await _rollback_claim(decrement_counter=True)
                logger.error(f"Failed to unstash crawl '{crawl_id}' on start: {e}", exc_info=True)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=f"Failed to unstash crawl '{crawl_id}' from GCS: {str(e)}",
                )

        # F3 follow-up (décision 2026-06-12) : dropData explicite sur un gen-1
        # stashé = repartir propre PARTOUT — demander aussi la suppression du tar
        # GCS (fire-and-forget via la primitive 2-phase du daemon). Placé APRÈS
        # les trois rejets PRÉ-écriture (cap locale 503, probe globale 503,
        # lock NX 409) : eux n'ont encore rien écrit, le blob gen-1 reste intact
        # AVEC son stashed_at — supprimer le tar à ce stade casserait un futur
        # resume. ATTENTION : ce placement ne protège PAS le rejet du backstop
        # INCR — celui-ci survient APRÈS le set_json du blob frais et son
        # _rollback_claim SUPPRIME job_key, donc l'état gen-1 est détruit quel
        # que soit l'emplacement de cette demande (sémantique rollback
        # pré-existante ; suivi noté dans la spec).
        # Fail-open : un échec ici ne bloque JAMAIS le start.
        if prior_job_info and prior_job_info.get("stashed_at") and params.get("dropdata"):
            try:
                await self._request_stash_tar_deletion(crawl_id)
            except Exception as e:
                logger.warning(
                    f"start_crawl '{crawl_id}': GCS stash tar deletion request raised "
                    f"unexpectedly (fail-open, start proceeds): {e}"
                )

        # --- STORAGE SETUP ---
        try:
            os.makedirs(job_storage_path, exist_ok=True)
            logger.info(f"Using storage for crawl_id '{crawl_id}' at '{job_storage_path}'")

            # Wipe any persistent state from a prior run of this crawl_id before
            # spawning the new subprocess. Observed bug (crawl 6229 with dropData=true):
            # old _completion_marker.json survives makedirs, reconciler then declares
            # the new running crawl finished and skips its success webhook.
            await self._cleanup_stale_state_for_relaunch(crawl_id, job_storage_path)
            # A312 : <job>/known_urls.json écrit, conservé (relance OOM) ou supprimé ; jamais via `params`
            known_urls_path = prepare_known_urls_file(
                job_storage_path, known_urls_gz, known_urls_count, is_restart)
        except OSError as e:
            await _rollback_claim(decrement_counter=True)
            logger.error(f"Failed to create/access storage directory for crawl '{crawl_id}': {e}")
            raise HTTPException(status_code=500, detail="Could not initialize crawl environment.")

        # --- UPDATE MODE: VALIDATE PREVIOUS CRAWL ---
        previous_crawl_id = params.get("previousCrawlId")
        if params.get("crawlMode") == "update" and previous_crawl_id:
            prev_job_key = f"{CRAWL_JOB_PREFIX}{previous_crawl_id}"
            prev_job_info = await cache_service.get_json(prev_job_key)
            prev_storage = os.path.join(settings.CRAWLER_STORAGE_PATH, previous_crawl_id)

            # The three 400s below are logged, not only returned. Their detail travels in the
            # HTTP body and nowhere else, and there is no global exception handler in this app —
            # so an operator reading the logs saw only the 503 capacity rejections that happen
            # EARLIER in this same function, and never the reason a queued update actually died.
            # Measured 2026-09-01: five updates had been retrying every ~5 min since 2026-08-10,
            # all failing on the third branch, with nothing in the log to say so.
            if not prev_job_info and not os.path.isdir(prev_storage):
                await _rollback_claim(decrement_counter=True)
                logger.warning(
                    f"Update crawl '{crawl_id}' rejected (400): previous crawl "
                    f"'{previous_crawl_id}' not found in Redis or on disk."
                )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Previous crawl '{previous_crawl_id}' not found in Redis or on disk."
                )

            prev_status = prev_job_info.get("status") if prev_job_info else None
            if prev_status == "failed":
                await _rollback_claim(decrement_counter=True)
                logger.warning(
                    f"Update crawl '{crawl_id}' rejected (400): previous crawl "
                    f"'{previous_crawl_id}' is in status 'failed'."
                )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Previous crawl '{previous_crawl_id}' failed and cannot be used for update mode."
                )

            # Check if dataset files exist on disk
            prev_datasets_dir = os.path.join(prev_storage, "storage", "datasets")
            has_local_data = os.path.isdir(prev_datasets_dir) and len(os.listdir(prev_datasets_dir)) > 0

            stashed = bool(prev_job_info.get("stashed_at")) if prev_job_info else False

            # THIRD RECOVERY PATH — the blob is gone (or carries no status) but the tar is
            # GCS-verified. Both existing mechanisms key on in-memory state and neither ever
            # looks at GCS as a last resort: _repair_archived_status only considers blobs with
            # status == "finished" (:3775 builds finished_candidates), and the restore below is
            # gated on "archived" or stashed_at. A lost blob is therefore a DEAD END — the
            # update replays a 400 forever while the tar sits intact in GCS.
            # Measured 2026-09-02 on the 14 reference crawls of the relaunched updates: 2 had
            # lost their blob; one survived on leftover datasets, the other (4688) needed the
            # same manual tar extraction as 7046 the day before.
            # Evaluated ONLY on the not-has_local_data path, so the nominal path pays nothing.
            # Spec: docs/superpowers/specs/2026-09-02-restore-from-verified-allowlist-design.md
            from_allowlist = (
                not has_local_data
                and prev_status != "archived"
                and not stashed
                and self._is_archive_gcs_verified(previous_crawl_id)
            )

            if not has_local_data and (prev_status == "archived" or stashed or from_allowlist):
                try:
                    if from_allowlist:
                        # Says WHY on the allowlist path: a reader of the log would otherwise
                        # assume the blob existed and carried a status.
                        logger.warning(
                            f"Update crawl '{crawl_id}': previous crawl "
                            f"'{previous_crawl_id}' has no usable blob (status={prev_status!r}) "
                            f"and no local data, but its archive is verified in GCS "
                            f"(allowlist) — attempting restore."
                        )
                        # _restore_archived_crawl takes the id alone. _restore_previous_crawl
                        # dispatches on blob fields, which are precisely what is missing here.
                        await self._restore_archived_crawl(previous_crawl_id)
                    else:
                        await self._restore_previous_crawl(prev_job_info, has_local_data)
                except HTTPException:
                    await _rollback_claim(decrement_counter=True)
                    raise
                except Exception as e:
                    await _rollback_claim(decrement_counter=True)
                    logger.error(f"Failed to restore previous crawl '{previous_crawl_id}': {e}", exc_info=True)
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail=f"Failed to restore previous crawl '{previous_crawl_id}' from GCS: {str(e)}"
                    )
            elif not has_local_data:
                await _rollback_claim(decrement_counter=True)
                # The three flags are logged individually because the state is a DEAD END and
                # which flag is missing says why: the GCS restore above is gated on
                # archived-or-stashed, so a `finished` blob whose dataset was cleaned up can
                # never be restored and the update retries forever. That is the state
                # _repair_archived_status exists to flip — and it is inert while its GCS
                # allowlist is absent (591 blobs rejected `not_in_gcs_list`, measured 2026-09-01).
                logger.warning(
                    f"Update crawl '{crawl_id}' rejected (400): previous crawl "
                    f"'{previous_crawl_id}' has no dataset files on disk "
                    f"(status={prev_status!r}, stashed={stashed}, datasets_dir={prev_datasets_dir}). "
                    f"Neither archived nor stashed, and its archive is not GCS-verified "
                    f"either, so no restore path was taken."
                )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Previous crawl '{previous_crawl_id}' has no dataset files on disk "
                           f"and is not archived or stashed. Cannot proceed with update mode."
                )

        # --- BUILD & LOG COMMAND ---
        command = [
            "node", settings.CRAWLER_EXECUTABLE_PATH,
            f"--domain={domain}", f"--site={start_url}", f"--id={crawl_id}",
            f"--storagePath={job_storage_path}", f"--callbackUrl={callback_url}",
        ]
        for key, value in params.items():
            if value is not None:
                command.append(f"--{key}={value}")
        # A312 : entrée d'argv dédiée, le base64 n'entre jamais dans `params` (donc ni Redis ni argv)
        if known_urls_path:
            command.append(f"--knownUrlsFile={known_urls_path}")

        safe_command = []
        for arg in command:
            if arg.startswith('--proxyapify='):
                safe_command.append('--proxyapify=***')
            elif arg.startswith('--callbackUrl='):
                safe_command.append('--callbackUrl=***')
            else:
                safe_command.append(arg)
        logger.info(f"Starting crawl '{crawl_id}' with command: {' '.join(safe_command)}")

        # --- SPAWN PROCESS (with cleanup on failure) ---
        try:
            process = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True
            )
        except Exception as e:
            await _rollback_claim(decrement_counter=True)
            logger.error(f"Failed to spawn crawler process for '{crawl_id}': {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Could not start crawler process.")

        self.local_processes[crawl_id] = process

        # --- PATCH Redis with pid + status: running ---
        job_data["pid"] = process.pid
        job_data["status"] = "running"
        await cache_service.set_json(job_key, job_data)

        await self._publish_update(crawl_id, "running")

        asyncio.create_task(self._monitor_process(crawl_id, process))
        return crawl_id


    async def _relaunch_oom_crawl(self, job_info: dict):
        """
        Relaunches a crawl that was killed due to OOM, preserving the concurrency slot.
        """
        crawl_id = job_info["crawl_id"]
        restart_count = int(job_info.get("oom_restart_count", 0))

        # Fix 3: The coroutine may have been scheduled with a stale job_info snapshot.
        # If another actor (stale detection, force-finish, stop) has transitioned the
        # job to a terminal state in the meantime, abort the relaunch. The counter
        # was already released by whoever transitioned the job.
        current = await cache_service.get_json(f"{CRAWL_JOB_PREFIX}{crawl_id}")
        if not current or current.get("status") != "restarting_oom":
            current_status = current.get("status") if current else "gone"
            logger.info(f"OOM relaunch for '{crawl_id}' aborted: status is '{current_status}', not 'restarting_oom'.")
            return

        if restart_count >= settings.MAX_OOM_RESTARTS:
            logger.error(f"Maximum OOM restarts ({settings.MAX_OOM_RESTARTS}) reached for '{crawl_id}'. Failing job.")

            # Manually clean up since we skipped the normal failure step
            await cache_service.safe_decrement_key(CRAWL_RUNNING_COUNT_KEY)

            job_info["status"] = "failed"
            job_info["isError"] = "OOM_MAX_RESTARTS"
            job_info["failure_cause"] = "oom_max_restarts"

            # Write completion marker before deleting key (for disk recovery)
            marker_path = os.path.join(job_info.get("storage_path", ""), '_completion_marker.json')
            try:
                async with aiofiles.open(marker_path, 'w') as f:
                    await f.write(json.dumps({
                        "final_status": "failed", "exit_code": -1,
                        "end_timestamp": datetime.utcnow().isoformat(),
                        "reason": "OOM_MAX_RESTARTS"
                    }, indent=2))
            except Exception as e:
                logger.warning(f"Could not write completion marker for OOM max-restart '{crawl_id}': {e}")

            # Generate request_id before set_json so the UUID is persisted in the
            # same Redis write. Reconciliation/retries read the same UUID later
            # and PHP dedupes → no duplicate processing.
            request_id = None
            if job_info.get("failure_callback_url"):
                request_id = self._get_or_create_failure_request_id(job_info)

            await cache_service.delete_key(f"{CRAWL_LOCK_PREFIX}{crawl_id}")
            self._stamp_terminal_fields(job_info)
            await cache_service.set_json(f"{CRAWL_JOB_PREFIX}{crawl_id}", job_info)
            await self._publish_update(crawl_id, "failed")

            if request_id:
                asyncio.create_task(self._send_failure_webhook(
                    str(job_info["failure_callback_url"]),
                    crawl_id,
                    job_info["domain"],
                    -1, # Special exit code for max restart fail
                    job_info.get("crawl_mode", "standard"),
                    request_id=request_id,
                    failure_cause="oom_max_restarts",
                    run_id=job_info.get("run_id"),
                ))
            return

        logger.info(f"Relaunching OOM Job '{crawl_id}' (Attempt {restart_count + 1}/{settings.MAX_OOM_RESTARTS + 1})")
        
        # Ensure we don't drop data on restart!
        params = job_info.get("params", {})
        params["dropdata"] = False 
        
        try:
            # Short delay to allow OS to settle
            await asyncio.sleep(2)
            
            await self.start_crawl(
                domain=job_info["domain"],
                start_url=job_info["start_url"],
                crawl_id=crawl_id,
                callback_url=job_info["callback_url"],
                failure_callback_url=job_info.get("failure_callback_url"),
                params=params,
                is_restart=True, # Critical: bypass concurrency check and decrement
                oom_restart_count=restart_count + 1,
                carry_gcs_tar_stale=bool(job_info.get("gcs_tar_stale")),
                carry_run_id=job_info.get("run_id"),
            )
        except Exception as e:
            logger.error(f"Failed to relaunch OOM job '{crawl_id}': {e}", exc_info=True)
            # Release the reserved slot since relaunch failed
            await cache_service.safe_decrement_key(CRAWL_RUNNING_COUNT_KEY)
            # Mark job as failed
            job_info["status"] = "failed"
            job_info["isError"] = "OOM_RELAUNCH_FAILED"
            job_info["failure_cause"] = "oom_relaunch_failed"

            # Write completion marker before deleting key (for disk recovery)
            marker_path = os.path.join(job_info.get("storage_path", ""), '_completion_marker.json')
            try:
                async with aiofiles.open(marker_path, 'w') as f:
                    await f.write(json.dumps({
                        "final_status": "failed", "exit_code": -1,
                        "end_timestamp": datetime.utcnow().isoformat(),
                        "reason": "OOM_RELAUNCH_FAILED"
                    }, indent=2))
            except Exception as marker_err:
                logger.warning(f"Could not write completion marker for OOM relaunch failure '{crawl_id}': {marker_err}")

            # Generate request_id before set_json so the UUID is persisted in the
            # same Redis write. Reconciliation/retries read the same UUID later
            # and PHP dedupes → no duplicate processing.
            request_id = None
            if job_info.get("failure_callback_url"):
                request_id = self._get_or_create_failure_request_id(job_info)

            await cache_service.delete_key(f"{CRAWL_LOCK_PREFIX}{crawl_id}")
            self._stamp_terminal_fields(job_info)
            await cache_service.set_json(f"{CRAWL_JOB_PREFIX}{crawl_id}", job_info)
            await self._publish_update(crawl_id, "failed")
            if request_id:
                asyncio.create_task(self._send_failure_webhook(
                    str(job_info["failure_callback_url"]),
                    crawl_id,
                    job_info["domain"],
                    -1,
                    job_info.get("crawl_mode", "standard"),
                    request_id=request_id,
                    failure_cause="oom_relaunch_failed",
                    run_id=job_info.get("run_id"),
                ))

    def _get_or_create_failure_request_id(self, job_info: dict) -> str:
        """Returns the failure webhook's request_id, generating + persisting one if absent.

        The UUID is stored in job_info so every retry path (shutdown, reconciliation,
        OOM max-restarts, monitor, force-finish) uses the same value. PHP dedupes by
        request_id, guaranteeing single processing regardless of how many times we send.

        NOTE: the caller is responsible for persisting job_info back to Redis via
        cache_service.set_json — this helper only mutates the in-memory dict.
        """
        rid = job_info.get("failure_webhook_request_id")
        if rid:
            return rid
        rid = str(uuid.uuid4())
        job_info["failure_webhook_request_id"] = rid
        return rid

    def _get_or_create_terminal_webhook_request_id(self, job_info: dict) -> str:
        """Returns a stable request_id shared by the SUCCESS and STOP webhooks of a job.

        Stored in job_info under "terminal_webhook_request_id" so every terminal delivery
        for this job — natural success, force-finish stop, reconciliation replay,
        /pending-callbacks replay — carries the SAME id. PHP dedupes on it, so the
        completion pipeline runs exactly once even when a success is followed by a
        force-finish stop(finished) (both reach PHP's success branch).

        Distinct from failure_webhook_request_id so the (already-shipped) failure path is
        untouched. The caller MUST persist job_info back to Redis via cache_service.set_json.
        """
        rid = job_info.get("terminal_webhook_request_id")
        if rid:
            return rid
        rid = str(uuid.uuid4())
        job_info["terminal_webhook_request_id"] = rid
        return rid

    async def _persist_terminal_webhook_request_id(self, crawl_id: str, job_info: dict) -> str:
        """Stable terminal request_id, persisted WITHOUT rewriting the caller's copy.

        job_info is an in-memory copy that can predate a stash_crawl / archive_crawl write
        (stashed_at, run_archive, run_archive_pending): writing it back with set_json would
        erase those keys. So: re-read crawl_job:{crawl_id}, take its terminal_webhook_request_id
        (else the copy's, else a new uuid), put it in job_info for the caller, and write back
        the FRESH blob with that one key only. Blob absent => no write (never recreated).
        A read failure => WARN and the former behaviour minus the write; the webhook still goes.
        (Pattern: _record_downloaded_at in app/router/crawler.py.)
        """
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        try:
            fresh = await cache_service.get_json(job_key)
        except Exception as e:
            logger.warning(f"Could not re-read '{crawl_id}' before persisting "
                           f"terminal_webhook_request_id; sending without persisting: {e}")
            return self._get_or_create_terminal_webhook_request_id(job_info)
        # A780 M-r2-1 : un blob relu d'un AUTRE run (relance du même crawl_id) ne donne ni
        # ne reçoit le request_id de ce run ; run_id égaux (deux absents compris) = même run.
        same_run = fresh is not None and fresh.get("run_id") == job_info.get("run_id")
        if fresh is not None and not same_run:
            logger.warning(
                f"TERMINAL_RID_NOT_PERSISTED crawl_id={crawl_id} "
                f"run_id={job_info.get('run_id')} blob_run_id={fresh.get('run_id')}")
        rid = ((fresh if same_run else {}).get("terminal_webhook_request_id")
               or job_info.get("terminal_webhook_request_id")
               or str(uuid.uuid4()))
        job_info["terminal_webhook_request_id"] = rid
        if same_run:
            fresh["terminal_webhook_request_id"] = rid
            await cache_service.set_json(job_key, fresh)
        return rid

    async def _send_webhook_once(self, url: str, params: dict, crawl_id: str,
                                  webhook_type: str, timeout: float = 5.0) -> bool:
        """Single-attempt webhook send with a custom timeout.

        Used by the shutdown path to bound worst-case time. Does NOT retry; on
        failure it enqueues the callback into FAILED_CALLBACKS_KEY (same
        dead-letter as the retry path's exhaustion) so the reconcile leader's
        bounded auto-drain (_drain_failed_callbacks) replays it — PHP dedupes
        replays via the request_id embedded in params.
        """
        # Flatten nested dicts/lists into PHP bracket notation so $_GET parses them as arrays.
        flat_params = _flatten_params_for_php(params)
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(url, params=flat_params, timeout=timeout)
                if 200 <= response.status_code < 300:
                    logger.info(f"Webhook '{webhook_type}' for '{crawl_id}' sent (shutdown). Status: {response.status_code}")
                    return True
                logger.warning(f"Webhook '{webhook_type}' for '{crawl_id}' got {response.status_code} during shutdown")
                await self._store_failed_callback(url, params, crawl_id, webhook_type, f"HTTP {response.status_code}")
                return False
        except httpx.RequestError as e:
            logger.warning(f"Webhook '{webhook_type}' for '{crawl_id}' failed during shutdown: {e}")
            await self._store_failed_callback(url, params, crawl_id, webhook_type, str(e))
            return False

    async def _send_webhook_with_retry(self, url: str, params: dict, crawl_id: str, webhook_type: str):
        """
        Sends an HTTP GET webhook with exponential backoff retry.
        On exhaustion, stores the failed callback in Redis for manual replay.
        """
        # Flatten nested dicts/lists into PHP bracket notation so $_GET parses them as arrays.
        flat_params = _flatten_params_for_php(params)
        last_error = None
        for attempt, delay in enumerate(WEBHOOK_RETRY_DELAYS):
            try:
                async with httpx.AsyncClient() as client:
                    response = await client.get(url, params=flat_params, timeout=30.0)
                    if 200 <= response.status_code < 300:
                        logger.info(f"Webhook '{webhook_type}' for '{crawl_id}' sent (attempt {attempt + 1}). Status: {response.status_code}")
                        return True
                    last_error = f"HTTP {response.status_code}"
                    logger.warning(f"Webhook '{webhook_type}' for '{crawl_id}' got {response.status_code} (attempt {attempt + 1}/{len(WEBHOOK_RETRY_DELAYS)})")
            except httpx.RequestError as e:
                last_error = str(e)
                logger.warning(f"Webhook '{webhook_type}' for '{crawl_id}' failed (attempt {attempt + 1}/{len(WEBHOOK_RETRY_DELAYS)}): {e}")
            if attempt < len(WEBHOOK_RETRY_DELAYS) - 1:
                await asyncio.sleep(delay)

        # All retries exhausted — store in Redis for manual replay
        logger.error(f"Webhook '{webhook_type}' for '{crawl_id}' failed after {len(WEBHOOK_RETRY_DELAYS)} attempts. Storing for manual replay.")
        await self._store_failed_callback(url, params, crawl_id, webhook_type, last_error)
        return False

    async def _store_failed_callback(self, url: str, params: dict, crawl_id: str, webhook_type: str, error: str):
        """Appends a failed callback entry to the Redis list for later replay."""
        entry = {
            "crawl_id": crawl_id,
            "webhook_type": webhook_type,
            "url": url,
            "params": params,
            "error": error,
            "failed_at": datetime.utcnow().isoformat(),
        }
        try:
            await cache_service.redis_client.rpush(FAILED_CALLBACKS_KEY, json.dumps(entry, default=str))
        except Exception as e:
            logger.error(f"Failed to store failed callback for '{crawl_id}': {e}")

    async def _send_success_webhook(self, job_info: dict):
        callback_url = job_info.get("callback_url")
        crawl_id = job_info["crawl_id"]

        if not callback_url:
            return

        payload_path = os.path.join(job_info["storage_path"], '_callback_payload.json')

        # Retry reading the payload file — the Node.js process writes it via fs.writeFileSync + fsync
        # before exiting, but OS-level delays can still cause a brief window where the file is
        # not yet visible or fully readable by Python after process.wait() returns.
        params = {}
        max_read_attempts = 3
        retry_delays = [0.5, 1.0, 2.0]

        for attempt in range(max_read_attempts):
            if os.path.exists(payload_path):
                try:
                    async with aiofiles.open(payload_path, 'r') as f:
                        content = await f.read()
                        params = json.loads(content)
                    break  # Success
                except Exception as e:
                    if attempt < max_read_attempts - 1:
                        logger.warning(f"Attempt {attempt + 1}/{max_read_attempts}: Failed to read payload for '{crawl_id}'. Retrying in {retry_delays[attempt]}s... Error: {e}")
                        await asyncio.sleep(retry_delays[attempt])
                    else:
                        logger.error(f"All {max_read_attempts} attempts failed to read payload for '{crawl_id}'. Error: {e}", exc_info=True)
                        params = {"id_domaine": crawl_id, "isError": "PAYLOAD_READ_ERROR"}
            else:
                if attempt < max_read_attempts - 1:
                    logger.warning(f"Attempt {attempt + 1}/{max_read_attempts}: Payload file not found for '{crawl_id}'. Retrying in {retry_delays[attempt]}s...")
                    await asyncio.sleep(retry_delays[attempt])
                else:
                    logger.warning(f"Payload file not found for '{crawl_id}' after {max_read_attempts} attempts. Sending minimal callback.")
                    params = {"id_domaine": crawl_id}

        # --- START: Add Disk-Based File Count ---
        try:
            domain = job_info.get("domain")
            if domain:
                dataset_path = os.path.join(job_info["storage_path"], 'storage', 'datasets', domain)
                if not os.path.isdir(dataset_path):
                    dataset_path = os.path.join(job_info["storage_path"], 'storage', 'datasets', domain.replace('.', '-'))
                stored_files_count = _count_files_in_dir(dataset_path)
                params["stored_files_count"] = stored_files_count
                # Optional: Override 'success' if you want the main success field to reflect disk count
                # params["success"] = stored_files_count 
                logger.info(f"Added stored_files_count ({stored_files_count}) to success webhook for '{crawl_id}'.")
        except Exception as e:
            logger.error(f"Failed to count stored files for '{crawl_id}': {e}")
        # --- END: Add Disk-Based File Count ---

        # --- START: Update Mode Report Inclusion ---
        # If this is an update job, check for the update report and include specific fields in the webhook.
        # Retry logic mirrors _callback_payload.json: Node.js writes with fsync but OS delays can still occur.
        if job_info.get("crawl_mode") == "update":
            report_path = os.path.join(job_info["storage_path"], '_update_report.json')
            target_fields = ["mode", "health", "metrics", "rates", "thresholds", "jsonl_files"]
            report_loaded = False

            for attempt in range(max_read_attempts):
                if os.path.exists(report_path):
                    try:
                        async with aiofiles.open(report_path, 'r') as f:
                            report_content = await f.read()
                            report_json = json.loads(report_content)

                            for field in target_fields:
                                if field in report_json:
                                    params[field] = report_json[field]

                            logger.info(f"Included filtered update report data for '{crawl_id}' in webhook.")
                            report_loaded = True
                            break
                    except Exception as e:
                        if attempt < max_read_attempts - 1:
                            logger.warning(f"Attempt {attempt + 1}/{max_read_attempts}: Failed to read update report for '{crawl_id}'. Retrying in {retry_delays[attempt]}s... Error: {e}")
                            await asyncio.sleep(retry_delays[attempt])
                        else:
                            logger.warning(f"Failed to include update report for '{crawl_id}' after {max_read_attempts} attempts: {e}")
                else:
                    if attempt < max_read_attempts - 1:
                        logger.info(f"Attempt {attempt + 1}/{max_read_attempts}: Update report not found for '{crawl_id}'. Retrying in {retry_delays[attempt]}s...")
                        await asyncio.sleep(retry_delays[attempt])
                    else:
                        logger.info(f"Update report not found for '{crawl_id}' after {max_read_attempts} attempts (maybe finished before generation).")
        # --- END: Update Mode Report Inclusion ---

        # --- START: Ensure message_erreur_crawling is present ---
        # The TypeScript crawler writes this field in _callback_payload.json.
        # If absent (e.g., older crawler version), apply Python-side fallback mapping.
        if "message_erreur_crawling" not in params:
            is_error = params.get("isError", "")
            if is_error:
                params["message_erreur_crawling"] = self._map_error_to_message(str(is_error))
        # --- END: Ensure message_erreur_crawling is present ---

        # PW-A: stable request_id shared with the stop webhook; persist so reconciliation
        # / pending-callbacks replays reuse it and PHP dedupes the duplicate delivery.
        # We own this key for terminal webhooks: the _callback_payload.json from the TS
        # crawler carries no request_id, and this assignment is intentionally authoritative.
        params["request_id"] = await self._persist_terminal_webhook_request_id(crawl_id, job_info)

        # A780 (D3) : run du lancement, pour le BO ; absent si le blob n'en porte pas (antérieur à A780).
        if job_info.get("run_id"):
            params["run_id"] = job_info["run_id"]
        await self._send_webhook_with_retry(str(callback_url), params, crawl_id, "success")

    async def _send_failure_webhook(self, url: str, crawl_id: str, domain: str, exit_code: int,
                                    crawl_mode: str = "standard",
                                    request_id: Optional[str] = None,
                                    shutdown: bool = False,
                                    failure_cause: Optional[str] = None,
                                    run_id: Optional[str] = None):
        # We process failures for both standard and update modes now
        # Determine message_erreur_crawling and failure_cause from exit code
        classified_message, classified_cause = self._classify_exit_code(exit_code)
        error_message = classified_message if classified_message is not None else ""
        # Caller override: explicit failure_cause kwarg trumps classifier.
        final_failure_cause = failure_cause if failure_cause is not None else classified_cause

        params = {
            "crawl_id": crawl_id, "domain": domain, "exit_code": exit_code,
            "timestamp": datetime.utcnow().isoformat(),
            "message_erreur_crawling": error_message
        }
        if final_failure_cause is not None:
            params["failure_cause"] = final_failure_cause
        # A780 (D3) : run du lancement ; absent si l'appelant n'en a pas.
        if run_id:
            params["run_id"] = run_id
        if request_id:
            params["request_id"] = request_id

        if shutdown:
            # Bounded shutdown path: 5-second timeout, no retries.
            # Delivery failure is acceptable — reconciliation replays with the same
            # request_id, PHP dedupes, no duplicate processing.
            await self._send_webhook_once(url, params, crawl_id, "failure", timeout=5.0)
        else:
            await self._send_webhook_with_retry(url, params, crawl_id, "failure")

    async def _send_stop_webhook(self, job_info: dict, reason: str = "stopped", shutdown: bool = False):
        """
        Send webhook when a job is stopped or force-finished. (V3 Feature)
        Uses callback_url (not failure_callback_url) to match PHP script's expected format.
        """
        crawl_id = job_info['crawl_id']
        domain = job_info.get('domain', 'unknown')
        storage_path = job_info.get('storage_path', '')
        
        # Use callback_url (the PHP script expects id_domaine + storagePath for this route)
        url = job_info.get("callback_url")
        if not url:
            logger.warning(f"No callback URL for stop notification of '{crawl_id}'.")
            return
        
        # Calculate file counts for the report
        urls_crawled = 0
        error_urls = 0
        try:
            dataset_path = os.path.join(storage_path, 'storage', 'datasets', domain)
            if not os.path.isdir(dataset_path):
                # Try sanitized name fallback
                dataset_path = os.path.join(storage_path, 'storage', 'datasets', domain.replace('.', '-'))
            if os.path.isdir(dataset_path):
                urls_crawled = len([f for f in os.listdir(dataset_path) if os.path.isfile(os.path.join(dataset_path, f))])
            
            error_path = os.path.join(storage_path, 'storage', 'datasets', f'error-{domain}')
            if not os.path.isdir(error_path):
                error_path = os.path.join(storage_path, 'storage', 'datasets', f"error-{domain.replace('.', '-')}")
            if os.path.isdir(error_path):
                error_urls = len([f for f in os.listdir(error_path) if os.path.isfile(os.path.join(error_path, f))])
        except Exception as e:
            logger.warning(f"Could not count files for stop webhook: {e}")
        
        # Map reason to PHP's expected isError values
        is_error_map = {
            "stopped": "stoppedManually",
            "finished": "",  # Empty = success
            "failed": "insufficientData"
        }
        is_error = is_error_map.get(reason, "stoppedManually")
        is_finished = 1 if reason == "finished" else 0
        
        # PHP-compatible parameters
        params = {
            "id_domaine": crawl_id,
            "storagePath": storage_path,
            "isFinished": is_finished,
            "isError": is_error,
            "domain": domain,
            "success": urls_crawled,
            "failed": error_urls,
            "stored_files_count": urls_crawled,
            "timestamp": datetime.utcnow().isoformat(),
            "message_erreur_crawling": self._map_error_to_message(is_error) if is_error else ""
        }

        # A780 (D3) : run du lancement, comme le webhook de succès.
        if job_info.get("run_id"):
            params["run_id"] = job_info["run_id"]

        # PW-A: same shared request_id as the success webhook (a force-finish stop after a
        # natural success must dedupe against it on the PHP side); persist for replays.
        params["request_id"] = await self._persist_terminal_webhook_request_id(crawl_id, job_info)

        if shutdown:
            # Bounded shutdown path: 5s timeout, single attempt. If delivery fails,
            # the completion marker + finished status let the BO recover via /status.
            await self._send_webhook_once(str(url), params, crawl_id, "stop", timeout=5.0)
        else:
            await self._send_webhook_with_retry(str(url), params, crawl_id, "stop")

    async def _monitor_process(self, crawl_id: str, process: asyncio.subprocess.Process):
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        
        job_info_initial = await cache_service.get_json(job_key)
        if not job_info_initial:
            logger.error(f"Cannot monitor process for '{crawl_id}': job info vanished immediately after start.")
            # Clean up: decrement counter, release lock, and remove from local processes
            await cache_service.safe_decrement_key(CRAWL_RUNNING_COUNT_KEY)
            await cache_service.delete_key(f"{CRAWL_LOCK_PREFIX}{crawl_id}")
            if crawl_id in self.local_processes:
                del self.local_processes[crawl_id]
            self._kill_process_group(process.pid)
            return

        log_path = os.path.join(job_info_initial['storage_path'], 'crawler.log')
        log_file_handle = await aiofiles.open(log_path, 'a')

        async def log_stream(stream, prefix):
            try:
                async for line in stream:
                    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
                    await log_file_handle.write(f"[{ts}] [{prefix}] {line.decode('utf-8', errors='ignore')}")
            except Exception as e:
                logger.error(f"Error in log stream for crawl '{crawl_id}': {e}")

        stdout_task = asyncio.create_task(log_stream(process.stdout, "stdout"))
        stderr_task = asyncio.create_task(log_stream(process.stderr, "stderr"))

        try:
            # --- Heartbeat Loop ---
            while process.returncode is None:
                await asyncio.sleep(60)  # Heartbeat interval

                if process.returncode is not None:
                    break

                job_info = await cache_service.get_json(job_key)
                if job_info and job_info.get("status") == "running":
                    lock_key = f"{CRAWL_LOCK_PREFIX}{crawl_id}"
                    for hb_attempt in range(2):
                        try:
                            job_info["last_heartbeat"] = datetime.utcnow()
                            await cache_service.set_json(job_key, job_info)
                            await cache_service.redis_client.expire(lock_key, CRAWL_LOCK_TTL_SECONDS)
                            logger.debug(f"Heartbeat sent for running crawl '{crawl_id}'.")
                            break
                        except Exception as hb_err:
                            if hb_attempt == 0:
                                logger.warning(f"Heartbeat write failed for '{crawl_id}': {hb_err}. Retrying in 5s...")
                                await asyncio.sleep(5)
                            else:
                                logger.error(f"Heartbeat retry also failed for '{crawl_id}': {hb_err}")
                elif not job_info:
                    logger.warning(f"Heartbeat for '{crawl_id}' skipped: job key disappeared from Redis mid-run. It may be recovered later.")

            await process.wait()
            await asyncio.gather(stdout_task, stderr_task)

        finally:
            await log_file_handle.close()

        # --- Finalization Logic (after process has finished) ---
        # Ensure we kill any child processes (Chrome) that Node left behind
        self._kill_process_group(process.pid)

        job_info = await cache_service.get_json(job_key)
        if job_info:
            exit_code = process.returncode
            # Allow exit code 2 (Node.js intentional success/partial success) or 0 (Standard success)
            is_success = (exit_code in (0, 2))
            # Exit code 3 is a specially dedicated code for OOM_RELAUNCH
            is_oom_relaunch = (exit_code == 3)
            if exit_code == 4:
                logger.warning(f"Crawl '{crawl_id}' exited with UPDATE_NO_DATA (code 4): previous crawl data was empty or unavailable.")

            if is_oom_relaunch:
                 # OOM path: preserve BOTH the global counter slot AND the local_processes
                 # entry so no other crawl can steal the reserved slot before relaunch.
                 # The slot will be released by _relaunch_oom_crawl if max restarts is
                 # reached or if the relaunch itself fails.

                 # Fix 4: Before entering the OOM relaunch flow, re-read the current
                 # status from Redis. If stale detection (or force-finish) already
                 # transitioned the job to a terminal state, skip the OOM branch
                 # entirely. Otherwise we'd overwrite the terminal status with
                 # 'restarting_oom' and schedule a ghost relaunch.
                 current = await cache_service.get_json(job_key)
                 current_status = current.get("status") if current else None
                 if current_status in ("failed", "stopped", "finished"):
                    logger.info(f"Skipping OOM relaunch for '{crawl_id}': status is already '{current_status}' (likely stale detection or force-finish ran first).")
                    return

                 logger.warning(f"Crawl '{crawl_id}' exited with OOM_RELAUNCH (code 3). Slot preserved. Auto-relaunching...")

                 job_info["status"] = "restarting_oom"
                 if "last_heartbeat" in job_info:
                    del job_info["last_heartbeat"]
                 await cache_service.set_json(job_key, job_info)
                 await self._publish_update(crawl_id, "restarting_oom")

                 # DO NOT decrement global counter — slot is reserved for relaunch
                 # DO NOT remove from local_processes — prevents slot stealing during relaunch delay
                 asyncio.create_task(self._relaunch_oom_crawl(job_info))

                 return # EXIT FUNCTION EARLY - NO WEBHOOKS

            # Non-OOM path: re-read current status before touching counter or status.
            # Stale detection / force-finish may have already transitioned the job to a
            # terminal state and decremented the counter.  If so, skip the entire
            # finalization block to avoid double-decrement and status clobber.
            current_for_nooom = await cache_service.get_json(job_key)
            current_status_nooom = current_for_nooom.get("status") if current_for_nooom else None
            if current_status_nooom in ("failed", "stopped", "finished"):
                logger.info(
                    f"Skipping non-OOM finalization for '{crawl_id}': status is already "
                    f"'{current_status_nooom}' (stale detection or force-finish ran first)."
                )
                return

            # Non-OOM path: release the global counter slot and distributed lock
            await cache_service.safe_decrement_key(CRAWL_RUNNING_COUNT_KEY)
            await cache_service.delete_key(f"{CRAWL_LOCK_PREFIX}{crawl_id}")

            final_status = "finished" if is_success else "failed"
            job_info["status"] = final_status
            job_info["pid"] = None
            if "last_heartbeat" in job_info:
                del job_info["last_heartbeat"]
            _, failure_cause = self._classify_exit_code(exit_code)
            if failure_cause is not None:
                job_info["failure_cause"] = failure_cause
            self._persist_final_counters(job_info)
            self._stamp_terminal_fields(job_info)
            await cache_service.set_json(job_key, job_info)
            await self._verify_terminal_status_persisted(job_key, job_info, final_status)
            logger.info(f"Crawl '{crawl_id}' finished with exit code {exit_code}. Status: {final_status}. Lock released. Counter decremented.")

            await self._publish_update(crawl_id, final_status)

            # --- Create Completion Marker ---
            marker_path = os.path.join(job_info['storage_path'], '_completion_marker.json')
            marker_data = {
                "final_status": final_status,
                "exit_code": exit_code,
                "end_timestamp": datetime.utcnow().isoformat()
            }
            try:
                async with aiofiles.open(marker_path, 'w') as f:
                    await f.write(json.dumps(marker_data, indent=2))
                logger.info(f"Created completion marker for crawl '{crawl_id}'.")
            except Exception as e:
                logger.error(f"Failed to write completion marker for '{crawl_id}': {e}", exc_info=True)

            # --- WEBHOOK LOGIC ---
            if is_success and job_info.get("callback_url"):
                logger.info(f"Crawl '{crawl_id}' succeeded. Triggering success webhook.")
                asyncio.create_task(self._send_success_webhook(job_info))
            elif not is_success and job_info.get("failure_callback_url"):
                logger.info(f"Crawl '{crawl_id}' failed. Triggering failure webhook.")
                request_id = self._get_or_create_failure_request_id(job_info)
                await cache_service.set_json(job_key, job_info)
                asyncio.create_task(self._send_failure_webhook(
                    str(job_info["failure_callback_url"]),
                    crawl_id,
                    job_info["domain"],
                    exit_code,
                    job_info.get("crawl_mode", "standard"),
                    request_id=request_id,
                    run_id=job_info.get("run_id"),
                ))

            # --- CLEANUP RESTORED PREVIOUS CRAWL DATA ---
            prev_id = job_info.get("previous_crawl_id")
            if prev_id and job_info.get("crawl_mode") == "update":
                try:
                    prev_job = await cache_service.get_json(f"{CRAWL_JOB_PREFIX}{prev_id}")
                    if prev_job and prev_job.get("status") == "archived":
                        prev_datasets = os.path.join(settings.CRAWLER_STORAGE_PATH, prev_id, "storage")
                        if os.path.isdir(prev_datasets):
                            await anyio.to_thread.run_sync(lambda: shutil.rmtree(prev_datasets, ignore_errors=True))
                            logger.info(f"Cleaned up restored data for archived previous crawl '{prev_id}'.")
                except Exception as e:
                    logger.warning(f"Failed to clean up restored data for previous crawl '{prev_id}': {e}")

        if crawl_id in self.local_processes:
            del self.local_processes[crawl_id]

    async def stop_crawl(self, job_info: dict) -> bool:
        crawl_id = job_info['crawl_id']
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        
        if job_info.get("status") != "running":
            logger.warning(f"Attempted to stop crawl '{crawl_id}' which is not in a 'running' state (status: {job_info.get('status')}).")
            return False
        
        stopper_dir = os.path.join(job_info["storage_path"], 'stopper')
        os.makedirs(stopper_dir, exist_ok=True)
        stopper_file = os.path.join(stopper_dir, f"{job_info['domain']}.txt")
        
        async with aiofiles.open(stopper_file, 'w') as f:
            await f.write(f"Stopped by API at {datetime.utcnow().isoformat()}")

        job_info["status"] = "stopping"
        await cache_service.set_json(job_key, job_info)

        await self._publish_update(crawl_id, "stopping")
        
        # Send stop notification callback immediately (V3 Logic)
        asyncio.create_task(self._send_stop_webhook(job_info, "stopped"))

        logger.info(f"Stop signal sent to crawl '{crawl_id}'. Status updated in Redis.")
        return True

    async def force_finish_crawl(self, job_info: dict, target_status: str = "finished") -> dict:
        """
        Force a job to a terminal status (finished/failed).
        Used to clean up stuck 'stopping' or 'running' jobs that have no active process.
        (V3 Feature)
        """
        crawl_id = job_info['crawl_id']
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        
        old_status = job_info.get("status")

        # Kill the actual OS process if running on this replica
        if crawl_id in self.local_processes:
            proc = self.local_processes[crawl_id]
            if proc.returncode is None:
                self._kill_process_group(proc.pid)
                logger.info(f"Force-finish: killed process for '{crawl_id}' (PID {proc.pid}).")

        # Validate target status
        if target_status not in ("finished", "failed"):
            target_status = "finished"

        # Fix 5: Make the decrement idempotent. Another actor (stale detection or
        # a concurrent force-finish) may have already released the slot. Re-read
        # the current status from Redis; only decrement if the job is still
        # holding a slot. old_status is the status we read when this function
        # was called — it can be stale if concurrent activity updated Redis since.
        current = await cache_service.get_json(job_key)
        current_status = current.get("status") if current else None
        if current_status in ("running", "restarting_oom", "stopping"):
            await cache_service.safe_decrement_key(CRAWL_RUNNING_COUNT_KEY)
            logger.info(f"Force-finish: released global slot for '{crawl_id}' (was '{current_status}').")
        else:
            logger.info(f"Force-finish: slot already released for '{crawl_id}' (current status: '{current_status}'). Skipping decrement.")

        # Update status
        job_info["status"] = target_status
        job_info["pid"] = None
        if "last_heartbeat" in job_info:
            del job_info["last_heartbeat"]

        # Write completion marker BEFORE deleting key and firing webhooks,
        # so disk recovery has valid data if the webhook callback queries /status/{id}.
        marker_path = os.path.join(job_info["storage_path"], '_completion_marker.json')
        try:
            async with aiofiles.open(marker_path, 'w') as f:
                await f.write(json.dumps({
                    "final_status": target_status,
                    "forced": True,
                    "forced_at": datetime.utcnow().isoformat()
                }))
        except Exception as e:
            logger.warning(f"Could not write completion marker for force-finish: {e}")

        # Release distributed lock, update state document, and notify
        if target_status == "failed":
            job_info["failure_cause"] = "force_finished"
        await cache_service.delete_key(f"{CRAWL_LOCK_PREFIX}{crawl_id}")
        self._stamp_terminal_fields(job_info)
        await cache_service.set_json(job_key, job_info)
        await self._publish_update(crawl_id, target_status)

        # Use appropriate webhook based on target status
        if target_status == "failed" and job_info.get("failure_callback_url"):
            request_id = self._get_or_create_failure_request_id(job_info)
            await cache_service.set_json(job_key, job_info)
            asyncio.create_task(self._send_failure_webhook(
                str(job_info["failure_callback_url"]),
                crawl_id,
                job_info.get("domain", "unknown"),
                -1,  # Force-finish exit code
                job_info.get("crawl_mode", "standard"),
                request_id=request_id,
                failure_cause="force_finished",
                run_id=job_info.get("run_id"),
            ))
        else:
            asyncio.create_task(self._send_stop_webhook(job_info, target_status))
        
        logger.info(f"Force-finished job '{crawl_id}': {old_status} -> {target_status}")
        return {"crawl_id": crawl_id, "old_status": old_status, "new_status": target_status}

    async def get_all_statuses(self, status_filter: Optional[list] = None) -> Dict[str, CrawlStatus]:
        all_job_keys = await cache_service.scan_keys_by_prefix(CRAWL_JOB_PREFIX)
        if not all_job_keys:
            return {}

        # Batch-fetch all jobs in a single Redis round-trip (pipeline)
        pipe = cache_service.redis_client.pipeline()
        for key in all_job_keys:
            pipe.get(key)
        all_jobs_raw = await pipe.execute()

        statuses = {}
        for i, job_raw in enumerate(all_jobs_raw):
            if not job_raw:
                continue
            try:
                job_info = json.loads(job_raw)
            except (json.JSONDecodeError, TypeError):
                continue
            # Apply filter before computing full status (avoids unnecessary disk I/O)
            if status_filter and job_info.get("status") not in status_filter:
                continue
            crawl_id = all_job_keys[i].replace(CRAWL_JOB_PREFIX, "")
            # Heal-on-read: legacy Redis blobs may lack 'crawl_id' field.
            # Caller already knows the id from the key suffix; inject it so
            # downstream get_status can rely on the field being present.
            job_info.setdefault("crawl_id", crawl_id)
            status_data = await self.get_status(job_info)
            if status_data:
                statuses[crawl_id] = status_data
        return statuses

    async def get_status(self, job_info: dict) -> Optional[CrawlStatus]:
        crawl_id = job_info.get('crawl_id')
        if not crawl_id:
            logger.error(
                f"Skipping malformed job entry (missing 'crawl_id'): keys={list(job_info.keys())}"
            )
            return None
        storage_path = job_info.get("storage_path")
        if not storage_path:
            logger.error(
                f"Skipping malformed job entry '{crawl_id}' (missing 'storage_path')."
            )
            return None

        # --- START: CHECK FOR STATUS SNAPSHOT ---
        # If the job is not running and a status snapshot exists, use it instead of recalculating
        # This is crucial for archived jobs where dataset files have been deleted
        snapshot_path = os.path.join(storage_path, '_status_snapshot.json')
        if job_info["status"] != "running" and os.path.exists(snapshot_path):
            try:
                async with aiofiles.open(snapshot_path, 'r') as f:
                    content = await f.read()
                    snapshot_data = json.loads(content)
                # Override status with current Redis value — snapshot was taken before status transition
                snapshot_data["status"] = job_info["status"]
                # Enrich snapshot with isError from _callback_payload.json (snapshot may predate it,
                # and BO reconciliation needs it to route non-success terminal crawls correctly).
                snapshot_data["is_error"] = await _read_callback_isError(storage_path)
                # Auto-stash metadata lives only in Redis job_data, never in the
                # disk snapshot — inject it so terminal/stashed crawls expose it.
                snapshot_data["stashed_at"] = job_info.get("stashed_at")
                snapshot_data["downloaded_at"] = job_info.get("downloaded_at")
                snapshot_data["finished_at"] = job_info.get("finished_at")
                snapshot_data["size_bytes"] = job_info.get("size_bytes")
                # A780 (D3) : run_id de Redis ; un blob reconstruit depuis le disque (sans
                # run_id) garde celui que le snapshot a figé à l'archivage.
                snapshot_data["run_id"] = job_info.get("run_id") or snapshot_data.get("run_id")
                logger.info(
                    f"Loaded status from snapshot for crawl '{crawl_id}' (status: {job_info['status']}).")
                return CrawlStatus(**snapshot_data)
            except Exception as e:
                logger.error(
                    f"Failed to load status snapshot for '{crawl_id}': {e}", exc_info=True)
                # Fall through to recalculate from disk
        # --- END: CHECK FOR STATUS SNAPSHOT ---

        # --- START: ENHANCED STATS CALCULATION (V3 Logic: Fallback Paths) ---
        domain = job_info["domain"]
        sanitized_name = domain.replace('.', '-')
        crawlee_storage_base = os.path.join(storage_path, 'storage', 'datasets')

        # 1. Main Dataset
        dataset_path = os.path.join(crawlee_storage_base, domain)
        if not os.path.isdir(dataset_path):
            # Try sanitized name
            dataset_path = os.path.join(crawlee_storage_base, sanitized_name)
        
        # 2. Error Dataset
        error_dataset_path = os.path.join(crawlee_storage_base, f"error-{domain}")
        if not os.path.isdir(error_dataset_path):
            error_dataset_path = os.path.join(crawlee_storage_base, f"error-{sanitized_name}")

        # 3. NFR Dataset
        nfr_dataset_path = os.path.join(crawlee_storage_base, f"nfr-{domain}")
        if not os.path.isdir(nfr_dataset_path):
            nfr_dataset_path = os.path.join(crawlee_storage_base, f"nfr-{sanitized_name}")

        urls_crawled = _count_files_in_dir(dataset_path)
        error_urls_crawled = _count_files_in_dir(error_dataset_path)
        nfr_urls_crawled = _count_files_in_dir(nfr_dataset_path)

        # F8 — données locales absentes (stash/archive/cleanup) : servir les compteurs
        # terminaux persistés au finalize plutôt que des zéros de disque vide.
        if urls_crawled == 0 and not os.path.isdir(dataset_path) and job_info.get("final_urls_crawled") is not None:
            urls_crawled = job_info["final_urls_crawled"]
            error_urls_crawled = job_info.get("final_error_urls_crawled", error_urls_crawled)

        last_url_time = None
        if os.path.isdir(dataset_path):
            try:
                files = [os.path.join(dataset_path, f) for f in os.listdir(dataset_path) if os.path.isfile(os.path.join(dataset_path, f))]
                if files:
                    latest_file = max(files, key=os.path.getmtime)
                    last_url_time = datetime.fromtimestamp(os.path.getmtime(latest_file))
            except Exception as e:
                logger.warning(f"Could not read dataset info for '{crawl_id}': {e}")
        
        is_error = await _read_callback_isError(storage_path)

        queue_total = queue_remaining = None
        if job_info["status"] in ("running", "stopping"):
            queue_total, queue_remaining = await _read_queue_stats(storage_path)

        return CrawlStatus(
            crawl_id=crawl_id,
            id_domaine=crawl_id, # Legacy alias
            status=job_info["status"],
            domain=job_info["domain"],
            start_url=job_info["start_url"],
            start_time=job_info["start_time"],
            urls_crawled=urls_crawled,
            error_urls_crawled=error_urls_crawled,
            nfr_urls_crawled=nfr_urls_crawled,
            last_activity=last_url_time,
            last_heartbeat=job_info.get("last_heartbeat"),
            is_error=is_error,
            stashed_at=job_info.get("stashed_at"),
            downloaded_at=job_info.get("downloaded_at"),
            finished_at=job_info.get("finished_at"),
            size_bytes=job_info.get("size_bytes"),
            queue_total=queue_total,
            queue_remaining=queue_remaining,
            run_id=job_info.get("run_id"),
        )
        # --- END: ENHANCED STATS CALCULATION ---
        
    async def get_results_archive(self, job_info: dict, include: List[IncludeInArchive]) -> Tuple[str, bool]:
        """
        Returns (archive_path, is_temporary).
        is_temporary=True means the file should be cleaned up after serving (GCS download).
        is_temporary=False means the file is cached and should NOT be cleaned up.
        """
        crawl_id = job_info['crawl_id']

        if job_info["status"] == "running":
            # F2-B (incident /results 400-running): the blob can read a stale 'running'
            # right after finalize (lost/raced Redis write). The completion marker is
            # written by _monitor_process BEFORE the webhook and is the disk source of
            # truth — a genuinely active crawl never has one. Heal at consumption, to the
            # MARKER's status (a failed crawl must not flip to finished). Persisting is
            # deliberate: the BO replay loop needs /status to report terminal.
            marker = None
            if job_info.get("storage_path"):
                marker = await self._load_completion_marker_or_none(job_info["storage_path"])
            if marker:
                healed_status = marker.get("final_status", "failed")
                logger.warning(
                    f"/results for '{crawl_id}': blob says 'running' but completion marker "
                    f"says '{healed_status}' — healing the blob (F2-B)."
                )
                job_info["status"] = healed_status
                job_info.pop("last_heartbeat", None)
                # F8: the healed blob is terminal — persist final counters +
                # terminal stamps (both fail-open; finished_at only if absent)
                # or a later stash makes /status report urls_crawled=0.
                self._persist_final_counters(job_info)
                self._stamp_terminal_fields(job_info)
                await cache_service.set_json(f"{CRAWL_JOB_PREFIX}{crawl_id}", job_info)
            else:
                raise HTTPException(status_code=400, detail="Cannot get results for a running crawl.")

        # Auto-stash: a stashed crawl's local data is in GCS. Restore it inline,
        # then fall through to the normal serve path. unstash_crawl clears
        # stashed_at + deletes the GCS stash copy (2-phase). On failure it raises
        # 502/504 — do NOT fall through to a corrupt archive.
        if job_info.get("stashed_at"):
            logger.info(f"/results on stashed crawl '{crawl_id}': unstashing inline.")
            await self.unstash_crawl(job_info)
            job_info = await cache_service.get_json(f"{CRAWL_JOB_PREFIX}{crawl_id}")
            if job_info is None:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Job '{crawl_id}' disappeared from Redis after unstash.",
                )

        # For archived crawls: local data is gone, retrieve from GCS via daemon
        if job_info["status"] == "archived":
            # First check if the shared archive still exists locally (daemon hasn't uploaded yet)
            local_shared_archive = os.path.join(settings.ARCHIVES_SHARED_PATH, f"{crawl_id}.tar.gz")
            if os.path.exists(local_shared_archive):
                logger.info(f"Serving locally staged archive for archived crawl '{crawl_id}'.")
                return local_shared_archive, False

            # Otherwise, request download from GCS via daemon
            archive_path = await self._retrieve_from_gcs_daemon(crawl_id)
            return archive_path, True

        # For finished crawls with local data: generate custom archive
        try:
            path = await anyio.to_thread.run_sync(self._generate_archive_sync, job_info, include)
            return path, False
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error in background archive generation for '{crawl_id}': {e}", exc_info=True)
            raise e

    async def _retrieve_from_gcs_daemon(self, crawl_id: str) -> str:
        """
        Triggers a GCS download via the host-side download daemon and waits for the result.
        The daemon watches a shared 'requests' volume and writes downloaded archives
        to a shared 'results' volume.
        Returns the path to the downloaded archive file.
        """
        requests_dir = settings.DOWNLOAD_REQUESTS_PATH
        results_dir = settings.DOWNLOAD_RESULTS_PATH

        request_path = os.path.join(requests_dir, f"{crawl_id}.request")
        download_path = os.path.join(results_dir, f"{crawl_id}.tar.gz")
        done_path = os.path.join(results_dir, f"{crawl_id}.done")
        error_path = os.path.join(results_dir, f"{crawl_id}.error")

        # If already downloaded (from a concurrent or previous request), return immediately
        if os.path.exists(done_path) and os.path.exists(download_path):
            logger.info(f"GCS download already available for '{crawl_id}'.")
            return download_path

        # Submit download request only if not already pending
        if not os.path.exists(request_path) and not os.path.exists(done_path):
            os.makedirs(requests_dir, exist_ok=True)
            async with aiofiles.open(request_path, 'w') as f:
                await f.write(crawl_id)
            logger.info(f"GCS download request submitted for '{crawl_id}'. Waiting for daemon...")
        else:
            logger.info(f"GCS download already pending/complete for '{crawl_id}'. Waiting...")

        # Poll for completion with deadline-based timeout
        deadline = time.monotonic() + settings.GCS_DOWNLOAD_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            # Check for error first
            if os.path.exists(error_path):
                error_msg = "Download failed"
                try:
                    async with aiofiles.open(error_path, 'r') as f:
                        error_msg = (await f.read()).strip()
                except Exception:
                    pass
                # Clean up error marker
                try:
                    os.remove(error_path)
                except OSError:
                    pass
                detail = f"GCS download failed for '{crawl_id}': {error_msg}"
                if error_msg.startswith(GCS_OBJECT_MISSING_PREFIX):
                    # A780 U3c : objet absent (pas une panne) ; toujours 502 hors lecture par run.
                    raise GcsObjectMissingError(detail)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=detail
                )

            # Check for success
            if os.path.exists(done_path) and os.path.exists(download_path):
                logger.info(f"GCS download complete for '{crawl_id}'.")
                return download_path

            await asyncio.sleep(1)

        # Timeout: clean up the request file to avoid daemon processing a stale request
        try:
            if os.path.exists(request_path):
                os.remove(request_path)
        except OSError:
            pass
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=f"GCS download timed out after {settings.GCS_DOWNLOAD_TIMEOUT_SECONDS}s for '{crawl_id}'. Ensure the download daemon is running."
        )

    def _normalize_url_key(self, raw_url: str) -> str:
        """Canonical URL key — MUST match PHP normalize_sfpi_url() and crawler TS
        normalizeUrl() byte-for-byte. Keeps path+query RAW (no percent re-encoding),
        drops scheme/port/userinfo, lowercases host, strips leading www., drops empty
        query and #fragment, strips trailing slash(es). Inputs without an authority
        (no 'scheme://' and no leading '//') are returned verbatim minus trailing
        slash (PHP's no-host branch).
        Note: rstrip('/') strips ALL trailing slashes (matches PHP rtrim); the TS side
        strips one — divergence only on pathological multi-trailing-slash URLs, which
        do not occur in clean crawl URLs."""
        s0 = (raw_url or "").strip()
        s0 = re.sub(r"#.*$", "", s0)                                  # drop fragment
        had_authority = bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", s0)) or s0.startswith("//")
        if not had_authority:
            return s0.rstrip("/")
        s = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", "", s0)
        s = re.sub(r"^//", "", s)
        slash = s.find("/")
        authority = s if slash == -1 else s[:slash]
        rest = "" if slash == -1 else s[slash:]                       # raw path(+query)
        authority = re.sub(r"^[^@]*@", "", authority)                 # drop userinfo
        authority = re.sub(r":\d+$", "", authority)                  # drop port
        host = authority.lower()
        host = re.sub(r"^www\.", "", host)
        qi = rest.find("?")
        path_part = rest if qi == -1 else rest[:qi]
        query_part = "" if qi == -1 else rest[qi + 1:]
        query = ("?" + query_part) if query_part != "" else ""
        return (host + path_part + query).rstrip("/")

    def _dataset_dir_for_job(self, job_info: dict) -> Optional[str]:
        """Resolve the local dataset directory for a crawl, mirroring the path
        construction used by get_status() / _generate_archive_sync():
        {storage_path}/storage/datasets/{domain} with a {domain}->{sanitized} fallback.
        Returns the existing directory, or None if neither variant is present on disk."""
        storage_path = job_info.get("storage_path")
        domain = job_info.get("domain")
        if not storage_path or not domain:
            return None
        crawlee_storage_base = os.path.join(storage_path, 'storage', 'datasets')
        dataset_path = os.path.join(crawlee_storage_base, domain)
        if os.path.isdir(dataset_path):
            return dataset_path
        sanitized_path = os.path.join(crawlee_storage_base, domain.replace('.', '-'))
        if os.path.isdir(sanitized_path):
            return sanitized_path
        return None

    async def get_single_url_html(self, job_info: dict, url: str) -> Optional[str]:
        """Return one URL's HTML from a crawl (hot local / stashed / archived).
        None if the URL is absent from the crawl's dataset.
        A780 : contrat None conservé (tests/test_html_endpoint.py) ; les codes
        d'erreur E3 sont rendus par read_current_url_html()."""
        try:
            return await self.read_current_url_html(job_info, url)
        except HtmlLookupError:
            return None

    async def read_current_url_html(self, job_info: dict, url: str) -> str:
        """A780 E3 : HTML d'une URL du run COURANT ; tout échec lève
        HtmlLookupError(crawl_inconnu | donnees_introuvables | url_absente)."""
        dataset_dir = await self.ensure_current_dataset_dir(job_info)
        content = self._lookup_url_in_dataset(dataset_dir, url)
        if content is None:
            raise HtmlLookupError("url_absente")
        return content

    async def ensure_current_dataset_dir(self, job_info: dict) -> str:
        """Dossier du dataset du run COURANT d'un crawl (A780 : tête de l'ancien
        get_single_url_html) ; lève HtmlLookupError(crawl_inconnu | donnees_introuvables).

        Cold-tier path so PHP (no GCS access) can fetch HTML over REST:
        - stashed crawl  -> inline unstash (mirrors get_results_archive's stashed_at branch)
        - archived crawl with purged local data -> retrieve the GCS archive via the
          download daemon and extract it into the crawl's storage_path so the dataset
          reappears at {storage_path}/storage/datasets/{domain} (same layout the
          archive was written with by _generate_archive_sync).
        Lookup uses the Task-2 html_index.json when present, else scans the dataset."""
        crawl_id = job_info["crawl_id"]

        # Inline-unstash a stashed crawl (mirror get_results_archive's stashed_at branch).
        if job_info.get("stashed_at"):
            await self.unstash_crawl(job_info)
            job_info = await cache_service.get_json(f"{CRAWL_JOB_PREFIX}{crawl_id}")
            if job_info is None:
                raise HtmlLookupError("crawl_inconnu")

        dataset_dir = self._dataset_dir_for_job(job_info)

        # Archived crawl whose local data was purged: pull the archive from GCS and
        # extract it into storage_path (the archive stores 'storage/datasets/...'),
        # then recompute the dataset dir. _retrieve_from_gcs_daemon returns the
        # downloaded .tar.gz path (it does NOT extract), so we extract here, mirroring
        # unstash_crawl's extract-into-{storage_path} step.
        if job_info.get("status") == "archived" and not dataset_dir:
            # Serialize concurrent archived extracts on the SAME ownership lock
            # unstash_crawl uses (key 'unstash_lock:{crawl_id}', TTL
            # UNSTASH_LOCK_TTL_SECONDS). tarfile.extractall is not atomic; two
            # concurrent GET /html for the same archived crawl would extract into
            # the same tree -> truncated/corrupt JSON. Mirrors unstash_crawl
            # (lock ~L2937, preflight ~L3029-3047, extract+cleanup ~L3050-3069).
            unstash_lock_key = f"unstash_lock:{crawl_id}"
            lock_value = await self._acquire_ownership_lock(
                unstash_lock_key, settings.UNSTASH_LOCK_TTL_SECONDS
            )
            if lock_value is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"error_code": "OPERATION_IN_PROGRESS", "operation": "unstash"},
                )
            try:
                # Double-checked locking: another caller may have extracted while
                # we waited on the lock. Re-check; if the dataset now exists, skip.
                dataset_dir = self._dataset_dir_for_job(job_info)
                if not dataset_dir:
                    archive_tar = await self._retrieve_from_gcs_daemon(crawl_id)
                    target_storage = job_info.get("storage_path") or os.path.join(
                        settings.CRAWLER_STORAGE_PATH, crawl_id
                    )

                    # --- Disk pre-flight (size of tar × 2 + 500MB floor) ---
                    try:
                        tar_size = os.path.getsize(archive_tar)
                        required_bytes = max(int(tar_size * 2), 500 * 1024 * 1024)
                        baseline_state = self._get_archives_disk_state(settings.CRAWLER_STORAGE_PATH)
                        if baseline_state.get("free_bytes") is not None and baseline_state["free_bytes"] < required_bytes:
                            raise HTTPException(
                                status_code=503,
                                detail={
                                    "error_code": "INSUFFICIENT_DISK_SPACE",
                                    "required_bytes": required_bytes,
                                    "available_bytes": baseline_state["free_bytes"],
                                    "disk_state": baseline_state,
                                },
                            )
                    except HTTPException:
                        raise
                    except Exception as e:
                        logger.warning(f"Disk pre-flight skipped for archived /html '{crawl_id}': {e}")

                    # --- Extract archive (failure cleans the partial dataset) ---
                    try:
                        def _extract():
                            os.makedirs(target_storage, exist_ok=True)
                            with tarfile.open(archive_tar, 'r:gz') as tar:
                                tar.extractall(path=target_storage, filter="data")
                        await anyio.to_thread.run_sync(_extract)
                        logger.info(f"Extracted archived /html archive for '{crawl_id}' to '{target_storage}'.")
                    except Exception as e:
                        logger.error(f"Extract failed for archived /html '{crawl_id}': {e}", exc_info=True)
                        # Remove the partial dataset so a later call doesn't see it
                        # as "present" and serve incomplete data.
                        shutil.rmtree(target_storage, ignore_errors=True)
                        raise HTTPException(
                            status_code=status.HTTP_502_BAD_GATEWAY,
                            detail={"error_code": "EXTRACT_FAILED", "exception": str(e)},
                        )
                    dataset_dir = self._dataset_dir_for_job(job_info)
            finally:
                await self._release_ownership_lock(unstash_lock_key, lock_value)

        if not dataset_dir or not os.path.isdir(dataset_dir):
            raise HtmlLookupError("donnees_introuvables")
        return dataset_dir

    def _lookup_url_in_dataset(self, dataset_dir: str, url: str) -> Optional[str]:
        """Recherche d'une URL dans un dossier de dataset (index puis balayage) ;
        None si absente. Corps de l'ancien get_single_url_html, inchangé."""
        target = self._normalize_url_key(url)

        # Prefer the html_index.json the crawler now writes (Task 2); fall back to scan.
        index_path = os.path.join(dataset_dir, "html_index.json")
        if os.path.exists(index_path):
            try:
                with open(index_path, encoding="utf-8") as f:
                    idx = json.load(f).get("index", {})
                fname = idx.get(target)
                if fname:
                    with open(os.path.join(dataset_dir, fname), encoding="utf-8") as f:
                        return json.load(f).get("content")
            except Exception:
                pass  # fall through to scan

        for fname in os.listdir(dataset_dir):
            if not fname.endswith(".json") or fname == "html_index.json":
                continue
            try:
                with open(os.path.join(dataset_dir, fname), encoding="utf-8") as f:
                    rec = json.load(f)
                if self._normalize_url_key(rec.get("url", "")) == target:
                    return rec.get("content")
            except Exception:
                continue
        return None

    # --- A780 : HTML par run (POST /html/{crawl_id}/{run_id}, manifeste) ----------------

    def _html_run_cache_dir(self, crawl_id: str, run_id: str) -> str:
        return os.path.join(settings.DOWNLOAD_RESULTS_PATH, HTML_RUN_CACHE_DIRNAME,
                            f"{crawl_id}__run__{run_id}")

    def _sweep_html_run_cache(self, keep: str) -> None:
        """Retire les runs extraits plus vieux que HTML_RUN_CACHE_TTL_SECONDS (au mieux :
        une erreur de disque n'interrompt pas la lecture)."""
        base = os.path.join(settings.DOWNLOAD_RESULTS_PATH, HTML_RUN_CACHE_DIRNAME)
        try:
            names = os.listdir(base)
        except OSError:
            return
        now = time.time()
        for name in names:
            path = os.path.join(base, name)
            if path == keep or not os.path.isdir(path):
                continue
            try:
                if now - os.path.getmtime(path) > HTML_RUN_CACHE_TTL_SECONDS:
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                continue

    async def _extract_run_tar(self, archive_tar: str, cache_dir: str, run_id: str) -> None:
        """Extrait le tar d'un run dans cache_dir.partial puis renomme (jamais un dossier
        à moitié extrait servi) ; même pré-vol disque que la voie archived de GET."""
        try:
            tar_size = os.path.getsize(archive_tar)
            required_bytes = max(int(tar_size * 2), 500 * 1024 * 1024)
            disk = self._get_archives_disk_state(settings.DOWNLOAD_RESULTS_PATH)
            if disk.get("free_bytes") is not None and disk["free_bytes"] < required_bytes:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error_code": "INSUFFICIENT_DISK_SPACE",
                        "required_bytes": required_bytes,
                        "available_bytes": disk["free_bytes"],
                    },
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.warning(f"Disk pre-flight skipped for /html run '{cache_dir}': {e}")
        partial = cache_dir + ".partial"

        def _extract():
            shutil.rmtree(partial, ignore_errors=True)
            os.makedirs(partial, exist_ok=True)
            with tarfile.open(archive_tar, 'r:gz') as tar:
                tar.extractall(path=partial, filter="data")
            with open(os.path.join(partial, ".complete"), "w", encoding="utf-8") as f:
                f.write(run_id)
            shutil.rmtree(cache_dir, ignore_errors=True)
            os.rename(partial, cache_dir)

        try:
            await anyio.to_thread.run_sync(_extract)
        except Exception as e:
            logger.error(f"Extract failed for /html run '{cache_dir}': {e}", exc_info=True)
            shutil.rmtree(partial, ignore_errors=True)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"error_code": "EXTRACT_FAILED", "exception": str(e)},
            )

    async def resolve_run_dataset_dir(self, job_info: dict, run_id: str) -> str:
        """Dossier du dataset d'UN run (A780 E1/E4).
        Run courant (job_info["run_id"]) : ensure_current_dataset_dir().
        Autre run : son tar immuable {crawl_id}__run__{run_id}.tar.gz (D2), lu par
        retrieve_run_archive() (tâche 6 : copie locale de ARCHIVES_SHARED_PATH d'abord,
        sinon GCS par le démon, retiré après usage), extrait UNE fois sous
        DOWNLOAD_RESULTS_PATH/html_runs/ (marqueur .complete).
        Lève HtmlLookupError(run_inconnu | donnees_introuvables | crawl_inconnu) ;
        run_inconnu = forme invalide, run postérieur au courant, ou tar du run absent
        (ni copie locale, ni objet GCS : marqueur NOT_FOUND du démon, A780 U3c), aussi
        quand le blob n'a pas de run_id (Minor 15) ;
        409 si un autre appelant extrait ; 502/503/504 comme la voie GCS existante
        (panne de téléchargement : 502 ; démon arrêté : 504)."""
        crawl_id = job_info["crawl_id"]
        if not run_id or not HTML_RUN_ID_RE.match(run_id):
            raise HtmlLookupError("run_inconnu")
        current = job_info.get("run_id")
        if current and run_id == current:
            return await self.ensure_current_dataset_dir(job_info)
        if current and HTML_RUN_ID_RE.match(current) and run_id > current:
            # le run_id commence par son horodatage UTC : un run postérieur au courant n'existe pas
            raise HtmlLookupError("run_inconnu")
        cache_dir = self._html_run_cache_dir(crawl_id, run_id)
        marker = os.path.join(cache_dir, ".complete")
        if not os.path.isfile(marker):
            lock_key = f"html_run_lock:{crawl_id}:{run_id}"
            lock_value = await self._acquire_ownership_lock(
                lock_key, settings.UNSTASH_LOCK_TTL_SECONDS
            )
            if lock_value is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"error_code": "OPERATION_IN_PROGRESS", "operation": "html_run_extract"},
                )
            tar_name = self.run_archive_name(crawl_id, run_id)
            downloaded = False
            try:
                if not os.path.isfile(marker):
                    # A780 task 6: pending local copy first, else GCS through the daemon.
                    try:
                        archive_tar, downloaded = await self.retrieve_run_archive(crawl_id, run_id)
                    except GcsObjectMissingError:
                        # A780 U3c / Minor 15 : tar du run absent de GCS (blob avec ou sans run_id).
                        raise HtmlLookupError("run_inconnu") from None
                    await self._extract_run_tar(archive_tar, cache_dir, run_id)
                    # Minor 11 : le balayage (rmtree de milliers de fichiers) quitte la boucle d'événements.
                    await anyio.to_thread.run_sync(self._sweep_html_run_cache, cache_dir)
            finally:
                if downloaded:
                    self.cleanup_temp_download(tar_name)
                await self._release_ownership_lock(lock_key, lock_value)
        # Minor 11 : le TTL compte depuis la DERNIÈRE lecture — un balayage déclenché par l'extraction
        # d'un autre run ne retire pas un run en cours de lecture (au mieux : une OSError n'interrompt rien).
        try:
            os.utime(cache_dir, None)
        except OSError:
            pass
        dataset_dir = self._dataset_dir_for_job(
            {"storage_path": cache_dir, "domain": job_info.get("domain")}
        )
        if not dataset_dir:
            raise HtmlLookupError("donnees_introuvables")
        return dataset_dir

    def _load_html_index(self, dataset_dir: str) -> Dict[str, str]:
        try:
            with open(os.path.join(dataset_dir, "html_index.json"), encoding="utf-8") as f:
                idx = json.load(f).get("index", {})
            return idx if isinstance(idx, dict) else {}
        except Exception:
            return {}

    def _read_page_record(self, dataset_dir: str, fname: Optional[str]) -> Optional[dict]:
        """Fiche {url, content} lisible, url et content chaînes ; sinon None."""
        if not fname:
            return None
        try:
            with open(os.path.join(dataset_dir, fname), encoding="utf-8") as f:
                rec = json.load(f)
        except Exception:
            return None
        if not isinstance(rec, dict) or not isinstance(rec.get("url"), str):
            return None
        if not isinstance(rec.get("content"), str):
            return None
        return rec

    def _scan_key_map(self, dataset_dir: str) -> Dict[str, str]:
        """Clé normalisée -> fichier, par balayage (ordre os.listdir, le premier gagne,
        comme le repli de _lookup_url_in_dataset)."""
        keys: Dict[str, str] = {}
        for fname in os.listdir(dataset_dir):
            if not fname.endswith(".json") or fname == "html_index.json":
                continue
            rec = self._read_page_record(dataset_dir, fname)
            if rec is not None:
                keys.setdefault(self._normalize_url_key(rec["url"]), fname)
        return keys

    def _content_encodable(self, rec: dict, dataset_dir: str) -> bool:
        """A780 Minor 12 : content encodable en UTF-8 (aucun substitut isolé). Sinon la fiche
        est absente du manifeste ET du POST (url_absente) : plus de 500 à la sérialisation."""
        try:
            rec["content"].encode("utf-8")
        except UnicodeEncodeError:
            logger.warning(f"HTML_PAGE_NOT_ENCODABLE dataset={os.path.basename(dataset_dir)} "
                           f"url={rec['url']!r}")
            return False
        return True

    def build_run_pages(self, dataset_dir: str, urls: List[str]) -> List[dict]:
        """Une entrée par URL envoyée, dans l'ordre : html_index.json d'abord, sinon le
        balayage (calculé une fois, au premier échec d'index)."""
        idx = self._load_html_index(dataset_dir)
        scan: Optional[Dict[str, str]] = None
        pages = []
        for url in urls:
            cle = self._normalize_url_key(url)
            rec = self._read_page_record(dataset_dir, idx.get(cle))
            if rec is None:
                if scan is None:
                    scan = self._scan_key_map(dataset_dir)
                rec = self._read_page_record(dataset_dir, scan.get(cle))
            if rec is not None and not self._content_encodable(rec, dataset_dir):
                rec = None
            if rec is None:
                pages.append({"url": url, "etat": "introuvable", "code": "url_absente", "html": None})
            else:
                pages.append({"url": url, "etat": "present", "code": None, "html": rec["content"]})
        return pages

    def build_run_manifest(self, dataset_dir: str) -> List[dict]:
        """Une entrée par clé, triée par clé ; fiche choisie comme build_run_pages() ;
        sha256 et taille sur content.encode("utf-8")."""
        idx = self._load_html_index(dataset_dir)
        scan = self._scan_key_map(dataset_dir)
        pages = []
        for cle in sorted(scan):
            rec = self._read_page_record(dataset_dir, idx.get(cle))
            if rec is None:
                rec = self._read_page_record(dataset_dir, scan[cle])
            if rec is None:
                continue
            if not self._content_encodable(rec, dataset_dir):
                continue
            data = rec["content"].encode("utf-8")
            pages.append({"url": rec["url"], "cle": cle,
                          "sha256": hashlib.sha256(data).hexdigest(), "taille": len(data)})
        return pages

    async def read_run_pages(self, job_info: dict, run_id: str, urls: List[str]) -> List[dict]:
        dataset_dir = await self.resolve_run_dataset_dir(job_info, run_id)
        return await anyio.to_thread.run_sync(self.build_run_pages, dataset_dir, urls)

    async def read_run_manifest(self, job_info: dict, run_id: str) -> List[dict]:
        dataset_dir = await self.resolve_run_dataset_dir(job_info, run_id)
        return await anyio.to_thread.run_sync(self.build_run_manifest, dataset_dir)

    def _generate_archive_sync(self, job_info: dict, include: List[IncludeInArchive]) -> str:
        """
        Synchronous helper function to generate the archive.
        Optimized for performance:
        1. Checks for existing cached archive properly hashing the inputs.
        2. Uses direct tarfile writing (no temp dir staging).
        3. Uses reduced compression level for speed.
        V3 Logic: Includes remapping of sanitized names back to original domain.
        """
        crawl_id = job_info['crawl_id']
        job_storage_path = job_info["storage_path"]
        domain = job_info["domain"]
        sanitized_name = domain.replace('.', '-')

        # Sort include list to ensure deterministic hash
        # Include the completion marker timestamp so the cache key changes when the crawl data changes
        # (e.g., after OOM restart or concurrent processes writing to the same storage path)
        sorted_include = sorted([item.value for item in include])
        marker_ts = ""
        marker_path = os.path.join(job_storage_path, '_completion_marker.json')
        if os.path.exists(marker_path):
            try:
                with open(marker_path, 'r') as f:
                    marker_ts = json.loads(f.read()).get("end_timestamp", "")
            except Exception:
                pass  # Fall back to empty string — same as current behavior for running jobs
        hash_input = json.dumps({"include": sorted_include, "end_timestamp": marker_ts})
        include_hash = hashlib.md5(hash_input.encode()).hexdigest()
        
        # Define the centralized archive path with hash to allow caching of different requests
        archive_base_path = os.path.join(settings.CRAWLER_STORAGE_PATH, "archives")
        os.makedirs(archive_base_path, exist_ok=True)
        final_archive_path = os.path.join(archive_base_path, f"{crawl_id}-results-{include_hash}.tar.gz")

        # --- CACHING STRATEGY (with concurrency lock) ---
        # Get or create a lock for this specific archive path
        with _archive_locks_guard:
            if final_archive_path not in _archive_locks:
                _archive_locks[final_archive_path] = threading.Lock()
            lock = _archive_locks[final_archive_path]

        with lock:
            # Re-check cache after acquiring lock (another thread may have created it)
            if os.path.exists(final_archive_path):
                logger.info(f"Returning cached archive for '{crawl_id}' (hash: {include_hash})")
                return final_archive_path

            # Map the user's request to the actual folder names
            # Note: We prioritize original domain, then sanitized
            path_mappings = {
                IncludeInArchive.DATASET: ["datasets/" + domain, "datasets/" + sanitized_name],
                IncludeInArchive.DATASET_NFR: ["datasets/nfr-" + domain, "datasets/nfr-" + sanitized_name],
                IncludeInArchive.DATASET_ERROR: ["datasets/error-" + domain, "datasets/error-" + sanitized_name],
                IncludeInArchive.DATASET_UPDATE: ["datasets/update-" + domain, "datasets/update-" + sanitized_name],
                IncludeInArchive.REQUEST_QUEUES: ["request_queues/" + domain, "request_queues/" + sanitized_name],
                IncludeInArchive.REQUEST_URLS: ["request_urls/" + domain, "request_urls/" + sanitized_name],
                IncludeInArchive.MISCELLANEOUS: ["miscellaneous/" + domain, "miscellaneous/" + sanitized_name],
            }

            crawlee_storage_base = os.path.join(job_storage_path, 'storage')
            copied_anything = False

            # Use a temporary file for writing the partial archive to avoid race conditions
            # or serving incomplete files if the process fails mid-way.
            with tempfile.NamedTemporaryFile(delete=False, suffix=".tar.gz", dir=archive_base_path) as tmp_file:
                try:
                    # Open tarfile with reduced compression level (1 = fastest)
                    with tarfile.open(fileobj=tmp_file, mode='w:gz', compresslevel=1) as tar:
                        for item in set(include):
                            possible_paths = path_mappings.get(item, [])

                            found = False
                            for relative_path in possible_paths:
                                source_path = os.path.join(crawlee_storage_base, relative_path)

                                if os.path.exists(source_path):
                                    # V3 Logic: Remap sanitized names back to original domain in archive
                                    # If we found 'datasets/example-com', we want to store it as 'storage/datasets/example.com'
                                    arcname = os.path.join("storage", relative_path)
                                    if sanitized_name in relative_path and domain != sanitized_name:
                                        arcname = arcname.replace(sanitized_name, domain)

                                    tar.add(source_path, arcname=arcname)
                                    if item == IncludeInArchive.DATASET_UPDATE:
                                        # Ship the health report next to the update JSONLs —
                                        # the BO gate (script_process_update_crawling.php) reads
                                        # it from the extracted update-{domain}/ directory.
                                        report_src = os.path.join(job_storage_path, '_update_report.json')
                                        if os.path.exists(report_src):
                                            tar.add(report_src, arcname=os.path.join(arcname, '_update_report.json'))
                                    copied_anything = True
                                    found = True
                                    break # Stop checking fallbacks for this item type

                    if not copied_anything:
                        # Don't leave the empty temp file
                        tmp_file.close() # Ensure closed before remove
                        os.remove(tmp_file.name)
                        raise HTTPException(
                            status_code=404,
                            detail=f"None of the requested components were found for crawl '{crawl_id}'. "
                            f"The crawl data may have been cleaned up after archiving to GCS."
                        )

                except Exception:
                    # Cleanup on error
                    tmp_file.close()
                    if os.path.exists(tmp_file.name):
                        os.remove(tmp_file.name)
                    raise

                # Atomic move: only put the file in its final place when fully done
                tmp_file.close()
                shutil.move(tmp_file.name, final_archive_path)
            
        logger.info(f"Created new optimized archive for '{crawl_id}' at {final_archive_path}")
        return final_archive_path
        
    async def reindex_storage(self) -> ReindexResponse:
        """Scans storage for orphaned jobs and re-indexes them in Redis."""
        logger.info("Starting storage re-indexing process.")
        
        summary = {"scanned_directories": 0, "reindexed_jobs": 0, "already_indexed": 0, "errors": 0}
        
        try:
            redis_keys = await cache_service.scan_keys_by_prefix(CRAWL_JOB_PREFIX)
            redis_key_set = set(redis_keys)
            
            storage_dirs = [d for d in os.listdir(settings.CRAWLER_STORAGE_PATH) if os.path.isdir(os.path.join(settings.CRAWLER_STORAGE_PATH, d)) and d != "archives"]
            summary["scanned_directories"] = len(storage_dirs)

            for crawl_id in storage_dirs:
                job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
                if job_key in redis_key_set:
                    summary["already_indexed"] += 1
                    continue

                # This is an orphaned job, let's re-index it.
                logger.warning(f"Found orphaned crawl job on disk: '{crawl_id}'. Re-indexing.")
                job_storage_path = os.path.join(settings.CRAWLER_STORAGE_PATH, crawl_id)
                marker_path = os.path.join(job_storage_path, '_completion_marker.json')
                
                final_status = "failed" # Default status for orphans
                
                if os.path.exists(marker_path):
                    try:
                        with open(marker_path, 'r') as f:
                            marker_data = json.load(f)
                        final_status = marker_data.get("final_status", "failed")
                    except Exception:
                        logger.error(f"Could not parse completion marker for '{crawl_id}'. Defaulting to 'failed'.")
                else:
                    # V3 Logic: Grace period heuristic
                    try:
                        storage_mtime = os.path.getmtime(job_storage_path)
                        age_hours = (datetime.utcnow().timestamp() - storage_mtime) / 3600
                        if age_hours < 2:
                            final_status = "running"
                        else:
                            final_status = "failed"
                    except Exception:
                        final_status = "failed"
                
                # Reconstruct metadata by parsing the log file (best effort)
                domain, start_url = "unknown", "http://unknown.com"
                log_path = os.path.join(job_storage_path, 'crawler.log')
                if os.path.exists(log_path):
                    try:
                        with open(log_path, 'r', errors='ignore') as f:
                            for i, line in enumerate(f):
                                if i > 200:
                                    break
                                if '"domain":' in line:
                                    match = re.search(r'"domain":\s*"([^"]+)"', line)
                                    if match: domain = match.group(1)
                                if '"site":' in line:
                                    match = re.search(r'"site":\s*"([^"]+)"', line)
                                    if match: start_url = match.group(1)
                                if domain != "unknown" and start_url != "http://unknown.com":
                                    break
                    except Exception as e:
                        logger.error(f"Error reading log for '{crawl_id}': {e}")
                
                reindexed_data = {
                    "crawl_id": crawl_id, "status": final_status, "domain": domain,
                    "start_url": start_url, "start_time": datetime.fromtimestamp(os.path.getctime(job_storage_path)).isoformat(),
                    "storage_path": job_storage_path,
                    "callback_url": None, "failure_callback_url": None, "pid": None
                }

                if final_status in ("running", "stopping"):
                    logger.warning(f"Recovered job '{crawl_id}' has no callback_url. Webhooks will not fire for this job.")

                await cache_service.set_json(job_key, reindexed_data)
                summary["reindexed_jobs"] += 1
        
        except Exception as e:
            summary["errors"] += 1
            logger.error(f"An error occurred during re-indexing: {e}", exc_info=True)

        logger.info(f"Re-indexing complete: {summary}")
        return ReindexResponse(**summary)

    async def _finalize_completed_job(self, crawl_id: str, job_key: str,
                                      job_info: dict, *, healed_by: str) -> None:
        """Common finished-finalization for a crawl whose Node had already
        COMPLETED (fresh exit-reason sidecar) when the service died — used by
        both the shutdown guard and the reconcile crash-window heal.

        State only — does NOT send the stop webhook. The two callers need
        different delivery semantics (shutdown: bounded single-attempt,
        awaited inline; reconcile: durable retry, must not block the
        reconcile leader lock), so each sends it their own way after calling
        this.
        """
        job_info["status"] = "finished"
        job_info["shutdown_reason"] = healed_by
        job_info.pop("last_heartbeat", None)
        marker_path = os.path.join(job_info["storage_path"], '_completion_marker.json')
        try:
            async with aiofiles.open(marker_path, 'w') as f:
                await f.write(json.dumps({
                    "final_status": "finished",
                    "healed_from_exit_reason": True,
                    "finalized_at": datetime.utcnow().isoformat(),
                }))
        except Exception as e:
            logger.warning(f"Could not write completion marker for '{crawl_id}': {e}")
        self._stamp_terminal_fields(job_info)
        await cache_service.set_json(job_key, job_info)
        await cache_service.delete_key(f"{CRAWL_LOCK_PREFIX}{crawl_id}")
        await cache_service.safe_decrement_key(CRAWL_RUNNING_COUNT_KEY)
        await self._publish_update(crawl_id, "finished")

    async def _cleanup_running_job(self, crawl_id: str, process: asyncio.subprocess.Process):
        """Helper function to handle the cleanup of a single running job during shutdown."""
        logger.info(f"Cleaning up job '{crawl_id}' due to service shutdown.")
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"

        try:
            # 1. Kill the process group (V3 Logic)
            self._kill_process_group(process.pid)
            
            # 2. Update state in Redis
            job_info = await cache_service.get_json(job_key)
            if job_info and job_info.get("status") in ("running", "restarting_oom"):
                # Finalization-window guard (incident 2026-07-03, crawl 4296-362):
                # the Node may have COMPLETED the crawl (exit-reason sidecar written,
                # dataset + callback payload on disk) and only be flushing its last
                # files when the service goes down. Killing it then must not turn a
                # finished crawl into a failed one — finalize as finished instead.
                if await self._exit_reason_completed_and_fresh(
                        job_info.get("storage_path", ""), job_info.get("start_time")):
                    logger.info(f"Job '{crawl_id}' had already COMPLETED (fresh exit-reason "
                                f"sidecar) — finalizing as finished despite service shutdown.")
                    await self._finalize_completed_job(
                        crawl_id, job_key, job_info,
                        healed_by="Service instance terminated after crawl completion")
                    await self._send_stop_webhook(job_info, "finished", shutdown=True)
                    return

                job_info["status"] = "failed"
                job_info["shutdown_reason"] = "Service instance terminated" # V3 Logic
                job_info["failure_cause"] = "service_shutdown"
                if "last_heartbeat" in job_info:
                    del job_info["last_heartbeat"]

                # Generate request_id before set_json so the UUID is persisted in the
                # same Redis write. Reconciliation/retries read the same UUID later
                # and PHP dedupes → no duplicate processing.
                if job_info.get("failure_callback_url"):
                    failure_request_id = self._get_or_create_failure_request_id(job_info)
                else:
                    failure_request_id = None

                await cache_service.set_json(job_key, job_info)
                await cache_service.delete_key(f"{CRAWL_LOCK_PREFIX}{crawl_id}")
                logger.info(f"Marked job '{crawl_id}' as 'failed' in Redis. Lock released.")

                # 3. Decrement the global running counter
                await cache_service.safe_decrement_key(CRAWL_RUNNING_COUNT_KEY)

                await self._publish_update(crawl_id, "failed")

                logger.info(f"Decremented global running counter for job '{crawl_id}'.")

                # 4. Send failure webhook (bounded shutdown path: 5s timeout, single attempt)
                if failure_request_id:
                    logger.info(f"Sending failure webhook for job '{crawl_id}' (shutdown path).")
                    # shutdown=True routes through _send_webhook_once (5s timeout, no retry).
                    # If delivery fails here, reconciliation replays with the same request_id
                    # and PHP dedupes by request_id — no duplicate processing.
                    await self._send_failure_webhook(
                        str(job_info["failure_callback_url"]),
                        crawl_id,
                        job_info["domain"],
                        -1,
                        job_info.get("crawl_mode", "standard"),
                        request_id=failure_request_id,
                        shutdown=True,
                        failure_cause="service_shutdown",
                        run_id=job_info.get("run_id"),
                    )
            else:
                 logger.warning(f"Could not find job '{crawl_id}' in Redis during shutdown or it was not in 'running' state.")

        except Exception as e:
            logger.error(f"Error during graceful shutdown for job '{crawl_id}': {e}", exc_info=True)

    async def shutdown(self):
        """Gracefully shut down all locally running crawlers on this replica."""
        if not self.local_processes:
            return

        logger.info(f"Graceful shutdown initiated. Terminating {len(self.local_processes)} active local crawl(s) on this replica.")
        
        shutdown_tasks = [
            self._cleanup_running_job(crawl_id, process)
            for crawl_id, process in self.local_processes.items()
            if process.returncode is None
        ]

        if shutdown_tasks:
            await asyncio.gather(*shutdown_tasks)

        self.local_processes.clear()
        logger.info("Graceful shutdown complete for this replica.")

    def _estimate_archive_required_bytes(self, job_storage_path: str) -> int:
        """Walk the source directory, sum file sizes, return size * 1.5 (gzip + safety margin).
        Returns 0 on any error — the caller is expected to apply a floor (1 GB).
        Fail-open: never raises."""
        try:
            if not os.path.isdir(job_storage_path):
                logger.warning(f"Source dir not found for size estimation: '{job_storage_path}'")
                return 0
            total = 0
            for root, _dirs, files in os.walk(job_storage_path):
                for name in files:
                    try:
                        total += os.path.getsize(os.path.join(root, name))
                    except OSError:
                        continue  # broken symlink or permission denied; skip
            return int(total * 1.5)
        except Exception as e:
            logger.warning(f"Could not estimate required bytes for '{job_storage_path}': {e}")
            return 0

    def _persist_final_counters(self, job_info: dict) -> None:
        """F8 (incident /results 400-running): /status counters are recomputed
        from the dataset dirs on every call — a stash deletes the local data, so
        post-stash /status reported urls_crawled=0 and BO re-triggers downgraded
        healthy crawls (insufficientData / DSPI=9). Persist the final counts into
        the blob at finalize so get_status can serve them once the dataset dir is
        gone. Same path conventions as _send_success_webhook (domain + dot→dash
        fallback). Fail-open: never blocks finalize."""
        try:
            domain = job_info.get("domain")
            storage_path = job_info.get("storage_path")
            if not domain or not storage_path:
                return
            sanitized_name = domain.replace('.', '-')
            crawlee_storage_base = os.path.join(storage_path, 'storage', 'datasets')

            dataset_path = os.path.join(crawlee_storage_base, domain)
            if not os.path.isdir(dataset_path):
                dataset_path = os.path.join(crawlee_storage_base, sanitized_name)

            error_dataset_path = os.path.join(crawlee_storage_base, f"error-{domain}")
            if not os.path.isdir(error_dataset_path):
                error_dataset_path = os.path.join(crawlee_storage_base, f"error-{sanitized_name}")

            job_info["final_urls_crawled"] = _count_files_in_dir(dataset_path)
            job_info["final_error_urls_crawled"] = _count_files_in_dir(error_dataset_path)
        except Exception as e:
            logger.warning(f"_persist_final_counters failed for "
                           f"'{job_info.get('crawl_id')}': {e}")

    def _stamp_terminal_fields(self, job_info: dict) -> None:
        """Stamp finished_at (once) + size_bytes onto job_info before a terminal
        set_json. Inputs the auto-stash sweep (P2) reads from pure Redis.
        Fail-open: never raises."""
        try:
            if not job_info.get("finished_at"):
                job_info["finished_at"] = datetime.utcnow().isoformat()
            storage_path = job_info.get("storage_path")
            if storage_path:
                job_info["size_bytes"] = self._estimate_archive_required_bytes(storage_path)
        except Exception as e:
            logger.warning(f"_stamp_terminal_fields failed for "
                           f"'{job_info.get('crawl_id')}': {e}")

    async def _verify_terminal_status_persisted(self, job_key: str, job_info: dict, final_status: str):
        """F2-A (incident /results 400-running): set_json is fail-open — a lost terminal
        write leaves the blob 'running' and the BO's immediate GET /results gets a 400.
        Read back once; on mismatch rewrite once and re-check. Never raises."""
        persisted = await cache_service.get_json(job_key)
        if persisted and persisted.get("status") == final_status:
            return
        logger.error(
            f"Finalize write lost for '{job_info.get('crawl_id')}' "
            f"(read-back={persisted.get('status') if persisted else None}); rewriting."
        )
        await cache_service.set_json(job_key, job_info)
        persisted2 = await cache_service.get_json(job_key)
        if not persisted2 or persisted2.get("status") != final_status:
            logger.critical(
                f"Finalize write STILL lost for '{job_info.get('crawl_id')}' after rewrite — "
                f"/results will 400 until reconcile heals the blob."
            )

    def _get_archives_disk_state(self, archives_dir: str) -> dict:
        """Collect diagnostics about the archives volume.
        Returns a dict with free_bytes, total_bytes, used_pct, file_count,
        oldest_file_age_seconds. Fail-open: on any error, returns a degraded dict
        with None values and logs a warning (never raises)."""
        degraded = {
            "free_bytes": None,
            "total_bytes": None,
            "used_pct": None,
            "file_count": None,
            "oldest_file_age_seconds": None,
        }
        try:
            usage = shutil.disk_usage(archives_dir)
            total_bytes = usage.total
            free_bytes = usage.free
            used_pct = round(100.0 * (total_bytes - free_bytes) / total_bytes, 2) if total_bytes else None

            file_count = 0
            oldest_mtime = None
            try:
                for name in os.listdir(archives_dir):
                    if not name.endswith(".tar.gz"):
                        continue
                    path = os.path.join(archives_dir, name)
                    if not os.path.isfile(path):
                        continue  # skip dirs like .staging/
                    file_count += 1
                    try:
                        mtime = os.path.getmtime(path)
                        if oldest_mtime is None or mtime < oldest_mtime:
                            oldest_mtime = mtime
                    except OSError:
                        continue
            except FileNotFoundError:
                pass  # archives_dir doesn't exist yet; count stays 0

            oldest_age = int(time.time() - oldest_mtime) if oldest_mtime is not None else None

            return {
                "free_bytes": free_bytes,
                "total_bytes": total_bytes,
                "used_pct": used_pct,
                "file_count": file_count,
                "oldest_file_age_seconds": oldest_age,
            }
        except Exception as e:
            logger.warning(f"Could not get disk state for '{archives_dir}': {e}")
            return degraded

    async def _move_stash_to_archive(self, job_info: dict) -> None:
        """Drive the GCS-side stash->archive move via the move-flow daemon:
        write .move-request, poll .move-done/.move-error, then mark archived +
        clear stashed_at. Idempotency lives in the daemon (already-moved=done)."""
        crawl_id = job_info["crawl_id"]
        req_dir = settings.MOVE_REQUESTS_PATH
        res_dir = settings.MOVE_RESULTS_PATH
        os.makedirs(req_dir, exist_ok=True)
        os.makedirs(res_dir, exist_ok=True)
        request_path = os.path.join(req_dir, f"{crawl_id}.move-request")
        done_path = os.path.join(res_dir, f"{crawl_id}.move-done")
        error_path = os.path.join(res_dir, f"{crawl_id}.move-error")

        # A pre-existing .move-done is honoured only if it provably belongs to THIS
        # stash (see _move_done_is_fresh). A stale one is DELETED rather than merely
        # ignored: the marker is tested twice -- the skip below and the poll loop --
        # so leaving it on disk would move the bug three lines down instead of
        # closing it. Deleting makes both tests correct without either needing to
        # know about freshness.
        stale_marker = False
        try:
            done_mtime = _mtime_or_none(done_path)
        except OSError as e:
            # Unreadable is not absent: we cannot prove the marker is ours.
            logger.warning(f"STASH_MOVE_STALE_MARKER crawl_id={crawl_id} "
                           f"reason=marker_unreadable detail={e}")
            stale_marker = True
        else:
            if done_mtime is not None and not _move_done_is_fresh(
                    done_mtime, job_info.get("stashed_at")):
                logger.warning(
                    f"STASH_MOVE_STALE_MARKER crawl_id={crawl_id} "
                    f"reason=marker_older_than_stash done_mtime={done_mtime} "
                    f"stashed_at={job_info.get('stashed_at')}")
                stale_marker = True
        if stale_marker:
            try:
                os.remove(done_path)
                logger.info(f"Deleted stale .move-done for '{crawl_id}'; "
                            f"the stash->archive move will be requested again.")
            except FileNotFoundError:
                pass  # gone already (daemon or another replica): normal flow is right
            except OSError as e:
                # Proceeding would mark archived without a move -- the very bug.
                logger.error(f"Cannot delete stale .move-done for '{crawl_id}': {e}")
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                    detail={"error_code": "STASH_MOVE_STALE_MARKER"})

        # Reconcile a prior 504 limbo: if a previous attempt timed out but the
        # daemon completed the move afterwards, a .move-done is already present.
        # Skip a fresh request/poll and go straight to marking archived.
        if not os.path.exists(done_path):
            async with aiofiles.open(request_path, "w") as f:
                await f.write(crawl_id)
            logger.info(f"Wrote .move-request for '{crawl_id}'. Waiting for daemon mv...")

            deadline = time.monotonic() + settings.MOVE_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                if os.path.exists(error_path):
                    # Remove both the error marker and the request so a daemon crash
                    # between writing .move-error and removing the request can't leave
                    # a stale request for another daemon instance to re-process.
                    for p in (error_path, request_path):
                        try:
                            if os.path.exists(p): os.remove(p)
                        except OSError: pass
                    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                        detail={"error_code": "STASH_MOVE_FAILED"})
                if os.path.exists(done_path):
                    break
                await asyncio.sleep(1)
            else:
                try:
                    if os.path.exists(request_path): os.remove(request_path)
                except OSError: pass
                raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                                    detail={"error_code": "STASH_MOVE_TIMEOUT"})
        else:
            logger.info(f"Reconciling pre-existing .move-done for '{crawl_id}' "
                        f"(a prior attempt completed after its 504 timeout).")

        await self._mark_as_archived(crawl_id)
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        fresh = await cache_service.get_json(job_key)
        if fresh and "stashed_at" in fresh:
            fresh.pop("stashed_at", None)
            await cache_service.set_json(job_key, fresh)
        elif fresh is None:
            # Job vanished from Redis between the move and this clear. The GCS
            # object is already in crawls/, but stashed_at could not be cleared.
            # Surface it so an operator can reconcile rather than letting the
            # next /archive silently re-fire the (idempotent) move.
            logger.warning(f"STASH_MOVE_LIMBO crawl_id={crawl_id} "
                           f"reason=job_absent_after_move action=operator_reconcile")
        for p in (request_path, done_path, error_path):
            try:
                if os.path.exists(p): os.remove(p)
            except OSError: pass
        logger.info(f"Stash->archive move complete for '{crawl_id}'.")

    async def archive_crawl(self, job_info: dict) -> dict:
        """
        Archives a finished crawl job to a shared volume for host-side upload to GCS.
        Only 'finished' jobs can be archived. Sets status to 'archived' to prevent double-archiving.
        Returns a dict with crawl_id, archive_status, and archive_size_bytes.
        """
        crawl_id = job_info['crawl_id']
        job_status = job_info.get('status')

        # A850: never archive a finished crawl (stashed or not) that an in-flight
        # job reads as its previous_crawl_id -- the cleanup below would delete the
        # dataset under it (ENOENT). Same check as stash_crawl (A549). Stashed: the
        # update un-stashes it from stash/{id} in GCS, which the stash->archive move
        # below would take away. Archived, failed and stopped crawls keep their
        # answers below: nothing is deleted there.
        if job_status == "finished":
            dependent = await self._find_in_flight_dependent(crawl_id)
            if dependent:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"error_code": "IN_USE_AS_PREVIOUS", "dependent_crawl_id": dependent},
                )

        # Auto-stash: archiving a stashed FINISHED crawl is a GCS-side move
        # stash/->crawls/, not a re-tar. Reuse archive_status='pending_upload' so
        # the BO's 3_archive_eligible_domains.php (exact-string branch) needs no
        # change. Require finished status so a stashed failed/stopped crawl still
        # falls through to the existing finished-only 400 guard below.
        if job_info.get("stashed_at") and job_status == "finished":
            await self._move_stash_to_archive(job_info)
            return {
                "crawl_id": crawl_id,
                "archive_status": "pending_upload",
                "archive_size_bytes": None,
            }

        if job_status == "archived":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Crawl '{crawl_id}' has already been archived."
            )

        if job_status != "finished":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot archive crawl '{crawl_id}' because it is not in 'finished' state (current status: {job_status})."
            )

        job_storage_path = job_info["storage_path"]
        archives_dir = settings.ARCHIVES_SHARED_PATH
        target_archive_path = os.path.join(archives_dir, f"{crawl_id}.tar.gz")

        # Acquire ownership-safe Redis lock (replica-id-tagged value).
        # ARCHIVE_LOCK_TTL_SECONDS=1800; _LockHeartbeat refreshes mid-op so
        # the TTL never expires during a long tar.
        archive_lock_key = f"archive_lock:{crawl_id}"
        lock_value = await self._acquire_ownership_lock(
            archive_lock_key, settings.ARCHIVE_LOCK_TTL_SECONDS
        )
        if lock_value is None:
            # Exact string preserved — 3_archive_eligible_domains.php matches
            # this in its 409 success-signal logic. Do not modify.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Archiving for crawl '{crawl_id}' is already in progress."
            )

        try:
            async with _LockHeartbeat(
                self,
                archive_lock_key,
                lock_value,
                ttl_seconds=settings.ARCHIVE_LOCK_TTL_SECONDS,
                interval_seconds=settings.LOCK_HEARTBEAT_INTERVAL_SECONDS,
                max_duration_seconds=settings.LOCK_HEARTBEAT_MAX_DURATION_SECONDS,
            ):
                # Cleanup orphaned temp file from a previous failed attempt
                tmp_archive_path = os.path.join(archives_dir, f"{crawl_id}.tmp.tar.gz")
                if os.path.exists(tmp_archive_path):
                    os.remove(tmp_archive_path)
                    logger.info(f"Removed orphaned temp archive for '{crawl_id}'.")

                # Idempotency: if archive file already exists (e.g. daemon hasn't picked it up yet), skip re-generation
                if os.path.exists(target_archive_path):
                    archive_size = os.path.getsize(target_archive_path)
                    logger.info(f"Archive already exists for '{crawl_id}' at '{target_archive_path}'. Skipping re-generation.")
                    # A780 (D2): this pending tar stands as the run's archive too.
                    # A780 Minor 9 : seulement s'il n'est pas plus ancien que le début du run
                    # (un tar en attente d'un run antérieur n'est pas le tar de ce run).
                    if job_info.get("run_id"):
                        if self._tar_from_run(target_archive_path, job_info["run_id"]):
                            if await self._publish_run_archive_with_marker(
                                    target_archive_path, crawl_id, job_info["run_id"]):
                                await self._record_run_archive(crawl_id, job_info["run_id"])
                        else:
                            logger.warning(
                                f"RUN_ARCHIVE_NOT_ADOPTED crawl_id={crawl_id} "
                                f"run_id={job_info['run_id']} source=pending_local")
                            # A780 C3 (T51) : tar en attente d'un AUTRE run => crawl NON marqué
                            # archivé ; le BO saute pending_upload et réessaie au cron suivant
                            # (3_archive_eligible_domains.php). Le tar en attente n'est jamais
                            # écrasé : upload_daemon.sh fait cp puis rm du même fichier.
                            return {
                                "crawl_id": crawl_id,
                                "archive_status": "pending_upload",
                                "archive_size_bytes": archive_size,
                            }
                    await self._mark_as_archived(crawl_id)
                    return {
                        "crawl_id": crawl_id,
                        "archive_status": "pending_upload",
                        "archive_size_bytes": archive_size,
                    }

                # A780 C3 (T51) : un crawl à run_id ne prend jamais le repli GCS (son tar de
                # crawl peut venir d'un run antérieur) ; il n'est marqué archivé sans tar frais
                # que si le tar de CE run existe ; données perdues => 410, hors du try ci-dessous
                # (son except avalerait l'erreur et produirait un tar squelette).
                run_route = None
                if job_info.get("run_id"):
                    run_route = self._run_archive_route(crawl_id, job_info, job_storage_path)
                    if run_route == "data_lost":
                        run_state = self._previous_run_archive_state(crawl_id, job_info)
                        logger.warning(
                            f"RUN_DATA_LOST crawl_id={crawl_id} run_id={job_info['run_id']} "
                            f"final_urls_crawled={job_info.get('final_urls_crawled')} "
                            f"run_archive_state={run_state}")
                        raise HTTPException(
                            status_code=status.HTTP_410_GONE,
                            detail={"error_code": "run_data_lost", "crawl_id": crawl_id,
                                    "run_id": job_info["run_id"], "run_archive_state": run_state},
                        )
                    if run_route in ("run_tar_local", "run_tar_uploaded"):
                        await self._mark_as_archived(crawl_id)
                        logger.info(f"Archive for '{crawl_id}': run tar of run {job_info['run_id']} "
                                    f"already {run_route}; status corrected to 'archived'.")
                        return {
                            "crawl_id": crawl_id,
                            "archive_status": "pending_upload" if run_route == "run_tar_local" else "already_in_gcs",
                            "archive_size_bytes": None,
                        }

                # GCS fallback: if local archive is gone, check if it was already uploaded to GCS.
                # This handles legacy crawls stuck at 'finished' due to a previous bug where
                # _mark_as_archived was never called, but the archive was created and uploaded.
                try:
                    if run_route == "fresh":
                        logger.info(f"Archive for '{crawl_id}': run_id crawl, GCS fallback skipped (A780 C3).")
                        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run_id crawl: fresh route")
                    if job_info.get("gcs_tar_stale"):
                        # A456 (spec 4.9): crawls/<id> predates this dropData start; do
                        # not answer already_in_gcs, re-tar (the upload daemon's cp
                        # overwrites the old object).
                        logger.warning(f"Archive for '{crawl_id}': GCS tar is from a previous generation (gcs_tar_stale); forcing a fresh archive.")
                        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="stale GCS tar skipped")
                    download_path = await self._retrieve_from_gcs_daemon(crawl_id)
                    # Archive exists in GCS — this crawl was already archived. Just fix the status.
                    archive_size = os.path.getsize(download_path) if os.path.exists(download_path) else None
                    # A780 Minor 9 : le tar de crawl de GCS n'est JAMAIS adopté comme tar du run
                    # (la date de l'objet n'est pas lisible ici ; s'il vient de ce run, la voie
                    # fraîche a publié le tar du run avant lui). Le tar téléchargé est libéré.
                    if job_info.get("run_id"):
                        logger.warning(
                            f"RUN_ARCHIVE_NOT_ADOPTED crawl_id={crawl_id} "
                            f"run_id={job_info['run_id']} source=gcs")
                    self.cleanup_temp_download(crawl_id)
                    await self._mark_as_archived(crawl_id)
                    logger.info(f"Archive for '{crawl_id}' found in GCS. Status corrected to 'archived'.")
                    return {
                        "crawl_id": crawl_id,
                        "archive_status": "already_in_gcs",
                        "archive_size_bytes": archive_size,
                    }
                except HTTPException:
                    # Archive not in GCS (502/504) — proceed with normal archiving
                    logger.info(f"Archive for '{crawl_id}' not found in GCS. Proceeding with fresh archiving.")

                # --- PRE-FLIGHT DISK SPACE CHECK ---
                # Measure the source directory, check free space on /app/archives/, reject
                # with 503 if insufficient. Fail-open if measurement itself fails.
                baseline_state = self._get_archives_disk_state(archives_dir)
                logger.info(f"Archive disk state for '{crawl_id}': {baseline_state}")

                required_bytes = self._estimate_archive_required_bytes(job_storage_path)
                # A780 (D2): a crawl with a run_id also publishes its run tar, a byte
                # copy of the crawl tar; both sit in the archives dir until uploaded.
                if job_info.get("run_id"):
                    required_bytes *= 2
                required_bytes = max(required_bytes, 1_073_741_824)  # 1 GB floor

                if baseline_state.get("free_bytes") is not None and baseline_state["free_bytes"] < required_bytes:
                    logger.warning(
                        f"Rejecting archive '{crawl_id}': insufficient disk space. "
                        f"Required: {required_bytes} bytes, Available: {baseline_state['free_bytes']} bytes. "
                        f"Disk state: {baseline_state}"
                    )
                    raise HTTPException(
                        status_code=503,
                        detail={
                            "error_code": "INSUFFICIENT_DISK_SPACE",
                            "required_bytes": required_bytes,
                            "available_bytes": baseline_state["free_bytes"],
                            "disk_state": baseline_state,
                        },
                    )

                # A850: the crawl generation this tar is taken from, read under the
                # archive lock (not the router's copy) and compared after the tar.
                # get_json also answers None on a read error: refuse before any write.
                job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
                claimed_job_info = await cache_service.get_json(job_key)
                if not claimed_job_info:
                    raise HTTPException(
                        status_code=500, detail=f"Job '{crawl_id}' vanished from Redis before archiving.")

                # A850: what the snapshot write below replaces (a migrated crawl has one
                # from migration.py), put back if the tar is discarded after the re-check.
                snapshot_path = os.path.join(job_storage_path, '_status_snapshot.json')
                previous_snapshot = await anyio.to_thread.run_sync(self._read_snapshot_state, snapshot_path)

                # Save current status snapshot before archiving (critical: dataset files will be deleted)
                try:
                    current_status = await self.get_status(job_info)
                    snapshot_data = current_status.model_dump(mode='json')

                    async with aiofiles.open(snapshot_path, 'w') as f:
                        await f.write(json.dumps(snapshot_data, indent=2, default=str))

                    logger.info(f"Created status snapshot for crawl '{crawl_id}' before archiving.")
                except Exception as e:
                    logger.error(f"Failed to create status snapshot for '{crawl_id}': {e}", exc_info=True)

                logger.info(f"Starting archiving for crawl '{crawl_id}' to '{target_archive_path}'.")

                try:
                    def _create_archive():
                        """Create tar.gz archive in a staging subdirectory (_publish_archive then
                        atomically moves it to the final location). The upload daemon uses `find -maxdepth 1`,
                        so it never sees the staging dir — preventing the race where the
                        daemon uploads (and deletes) a partial tmp file."""
                        staging_dir = os.path.join(archives_dir, ".staging")
                        os.makedirs(staging_dir, exist_ok=True)
                        os.makedirs(archives_dir, exist_ok=True)

                        staging_base = os.path.join(staging_dir, crawl_id)
                        staging_path = None

                        try:
                            # Create archive in staging dir (hidden from daemon)
                            staging_path = shutil.make_archive(staging_base, 'gztar', root_dir=job_storage_path)
                            archive_size = os.path.getsize(staging_path)
                            if archive_size == 0:
                                raise RuntimeError(f"Archive at '{staging_path}' is empty (0 bytes).")

                            # Verify archive is readable
                            with tarfile.open(staging_path, 'r:gz') as t:
                                t.getnames()  # Force read of the archive index

                            # A850: the rename into the daemon's watch dir is
                            # _publish_archive, after the post-tar re-check.
                            ready, staging_path = staging_path, None  # transferred ownership
                            return ready, archive_size
                        finally:
                            # Clean up staging file on any failure (disk full, corrupt, 0 bytes, etc.)
                            if staging_path and os.path.exists(staging_path):
                                try:
                                    os.remove(staging_path)
                                except OSError:
                                    pass

                    def _discard_staging(path):
                        try:
                            os.remove(path)
                        except OSError:
                            pass

                    def _publish_archive(path):
                        # Atomic rename to final path — same filesystem, always atomic
                        try:
                            os.rename(path, target_archive_path)
                        except BaseException:
                            _discard_staging(path)
                            raise

                    # Step 1: Create archive (in .staging, hidden from the upload daemon)
                    staging_ready, archive_size = await anyio.to_thread.run_sync(_create_archive)

                    # A850: re-check AFTER the tar, BEFORE it reaches the upload daemon:
                    # the crawl may have been relaunched (incident 2519) or picked as
                    # previous_crawl_id by an update crawl while the tar ran. Same contract
                    # as the A549 stash re-validation: nothing is uploaded, nothing deleted,
                    # the snapshot is put back. Not closed: an update starting between this
                    # re-check and the end of the rmtree below (seconds) still gets ENOENT.
                    def _abort_after_tar(path):
                        _discard_staging(path)
                        self._put_back_snapshot_state(snapshot_path, previous_snapshot)

                    try:
                        fresh_job_info = await cache_service.get_json(job_key)
                        conflict = (await self._archive_post_tar_conflict(
                            crawl_id, claimed_job_info, fresh_job_info) if fresh_job_info else None)
                    except BaseException:
                        await anyio.to_thread.run_sync(_abort_after_tar, staging_ready)
                        raise
                    if not fresh_job_info:
                        await anyio.to_thread.run_sync(_abort_after_tar, staging_ready)
                        logger.error(f"ARCHIVE_ABORTED_AFTER_TAR crawl_id={crawl_id} reason=job_absent")
                        raise HTTPException(
                            status_code=500, detail=f"Job '{crawl_id}' vanished from Redis during archiving.")
                    if conflict:
                        await anyio.to_thread.run_sync(_abort_after_tar, staging_ready)
                        logger.warning(f"ARCHIVE_ABORTED_AFTER_TAR crawl_id={crawl_id} detail={conflict}")
                        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict)

                    # A780 (D2): the run's own tar first, then {crawl_id}.tar.gz, so a
                    # published crawl tar always has its run tar beside it. Taken from
                    # the generation re-checked above. A failed copy aborts the archive
                    # (500 below): nothing published, local data kept for a retry.
                    run_id = claimed_job_info.get("run_id")
                    if run_id:
                        try:
                            published = await self._publish_run_archive_with_marker(
                                staging_ready, crawl_id, run_id)
                        except BaseException:
                            await anyio.to_thread.run_sync(_abort_after_tar, staging_ready)
                            raise
                        if published:
                            await self._record_run_archive(crawl_id, run_id)
                    await anyio.to_thread.run_sync(_publish_archive, staging_ready)
                    logger.info(f"Successfully archived crawl '{crawl_id}' ({archive_size} bytes).")

                    # Step 2: Mark as archived (must succeed before cleanup)
                    await self._mark_as_archived(crawl_id)

                    # Step 3: Cleanup (safe to fail — data is in the archive;
                    # a failure here is retried by the reconcile sweep,
                    # _reclean_archived_leftovers)
                    try:
                        await anyio.to_thread.run_sync(self._cleanup_local_data, job_storage_path)
                        logger.info(f"Cleaned up local storage for '{crawl_id}'.")
                    except Exception as e:
                        logger.warning(f"Local cleanup failed for '{crawl_id}' (archive is safe): {e}")

                    return {
                        "crawl_id": crawl_id,
                        "archive_status": "pending_upload",
                        "archive_size_bytes": archive_size,
                    }

                except HTTPException:
                    raise
                except Exception as e:
                    logger.error(f"Failed to archive crawl '{crawl_id}': {e}", exc_info=True)
                    # Log disk state at failure so we can correlate with the baseline log
                    try:
                        post_failure_state = self._get_archives_disk_state(archives_dir)
                        logger.error(f"Archive disk state at failure for '{crawl_id}': {post_failure_state}")
                    except Exception:
                        pass
                    raise HTTPException(
                        status_code=500, detail=f"Archiving failed: {str(e)}")
        finally:
            await self._release_ownership_lock(archive_lock_key, lock_value)

    @staticmethod
    def _cleanup_local_data(storage_path: str):
        """Free the disk-heavy Crawlee tree ({storage_path}/storage/: datasets,
        request_queues, key_value_stores). Everything else in the crawl dir
        (crawler.log, logs/, *.json sidecars) is small and kept for
        investigation — the tar holds a full copy.

        Shared by archive_crawl (post-archive cleanup) and the reconcile
        sweep's _reclean_archived_leftovers. Raises RuntimeError on partial
        removal."""
        heavy = os.path.join(storage_path, 'storage')
        if os.path.isdir(heavy):
            shutil.rmtree(heavy, ignore_errors=True)
            if os.path.exists(heavy):
                raise RuntimeError(
                    f"storage/ tree only partially removed at '{heavy}' — disk space may not have been freed")

    # A780 (D2): second, immutable tar per run, published next to {crawl_id}.tar.gz.
    RUN_ARCHIVE_SEPARATOR = "__run__"
    # Subdirectory of ARCHIVES_SHARED_PATH where tools/upload_daemon.sh moves a tar
    # after MAX_RETRIES failed uploads (UPLOAD_DEAD_LETTER_SUBDIR, default kept).
    RUN_ARCHIVE_DEAD_LETTER_SUBDIR = "dead_letter"

    @staticmethod
    def run_archive_name(crawl_id: str, run_id: str) -> str:
        """Base name (no .tar.gz) of a run's tar: '{crawl_id}__run__{run_id}'.

        The download daemon turns the basename of a .request file into
        gs://{bucket}/crawls/{name}.tar.gz, so _retrieve_from_gcs_daemon(name)
        fetches a run's tar unchanged."""
        return f"{crawl_id}{CrawlerManager.RUN_ARCHIVE_SEPARATOR}{run_id}"

    def _publish_run_archive(self, source_tar: str, crawl_id: str, run_id: str) -> str:
        """Copy source_tar to ARCHIVES_SHARED_PATH/{crawl_id}__run__{run_id}.tar.gz.

        Written under .staging/ (the upload daemon scans with find -maxdepth 1),
        then renamed in place: the daemon never sees a partial file. No other run
        ever writes this name; the same run may replace it (a stashed run resumed
        with its run_id, then archived again). Sync: call through
        anyio.to_thread.run_sync."""
        archives_dir = settings.ARCHIVES_SHARED_PATH
        name = self.run_archive_name(crawl_id, run_id)
        staging_dir = os.path.join(archives_dir, ".staging")
        os.makedirs(staging_dir, exist_ok=True)
        staging_path = os.path.join(staging_dir, f"{name}.tar.gz")
        target = os.path.join(archives_dir, f"{name}.tar.gz")
        try:
            shutil.copyfile(source_tar, staging_path)
            os.replace(staging_path, target)
        except BaseException:
            try:
                os.remove(staging_path)
            except OSError:
                pass
            raise
        logger.info(f"RUN_ARCHIVE_PUBLISHED crawl_id={crawl_id} run_id={run_id} path={target}")
        return target

    def _tar_from_run(self, tar_path: str, run_id: str) -> bool:
        """A780 Minor 9 : le tar n'est pas plus ancien que le début du run (mtime >= heure
        encodée dans run_id, borne incluse). run_id invalide ou fichier illisible => False."""
        started = _run_started_epoch(run_id)
        if started is None:
            return False
        try:
            return os.path.getmtime(tar_path) >= started
        except OSError:
            return False

    async def _publish_run_archive_with_marker(self, source_tar: str, crawl_id: str, run_id: str) -> bool:
        """I1 : publie le tar par run SEULEMENT après avoir posé, puis relu, le marqueur
        run_archive_pending = '{crawl_id}__run__{run_id}' sur le blob (relu frais comme
        _record_run_archive : blob absent ou autre run_id => rien d'écrit, rien de publié).

        Le marqueur relu est la preuve qu'un tar de ce run peut exister ; cache_service.set_json
        avale ses exceptions, donc l'écriture seule ne prouve rien. Sans marqueur confirmé, aucun
        tar de ce run n'est publié : une relance qui garde le run ne republie jamais sous lui un
        tar déjà publié. Rend True si le tar a été publié. Une exception de copie se propage."""
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        fresh_job_info = await cache_service.get_json(job_key)
        if not fresh_job_info or fresh_job_info.get("run_id") != run_id:
            logger.warning(
                f"RUN_ARCHIVE_NOT_RECORDED crawl_id={crawl_id} run_id={run_id} "
                f"reason=job_absent_or_other_run"
            )
            return False
        name = self.run_archive_name(crawl_id, run_id)
        fresh_job_info["run_archive_pending"] = name
        await cache_service.set_json(job_key, fresh_job_info)
        confirmed = await cache_service.get_json(job_key)
        if not confirmed or confirmed.get("run_archive_pending") != name:
            logger.warning(f"RUN_ARCHIVE_PENDING_NOT_RECORDED crawl_id={crawl_id} run_id={run_id}")
            return False
        await anyio.to_thread.run_sync(self._publish_run_archive, source_tar, crawl_id, run_id)
        return True

    async def _record_run_archive(self, crawl_id: str, run_id: str) -> None:
        """Write run_archive = '{crawl_id}__run__{run_id}' on the job blob, re-read
        fresh like _mark_as_archived. Skipped when the blob now carries another
        run_id: a tar belongs to the run it was taken from. start_crawl rebuilds
        the blob without this key, so a new launch never inherits it."""
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        fresh_job_info = await cache_service.get_json(job_key)
        if not fresh_job_info or fresh_job_info.get("run_id") != run_id:
            logger.warning(
                f"RUN_ARCHIVE_NOT_RECORDED crawl_id={crawl_id} run_id={run_id} "
                f"reason=job_absent_or_other_run"
            )
            return
        fresh_job_info["run_archive"] = self.run_archive_name(crawl_id, run_id)
        await cache_service.set_json(job_key, fresh_job_info)

    def _previous_run_archive_state(self, crawl_id: str, prior_job_info: Optional[dict]) -> str:
        """D2b: where the tar of the run a dropdata start would erase stands.

        'no_previous' | 'no_run_id' (blob written before A780) | 'not_archivable'
        (status other than finished/archived: archive_crawl refuses those, so a
        refusal could never be lifted; starting/running keep their own 409) |
        'local' (pending upload) | 'uploaded' (recorded, gone from the watch dir,
        not dead-lettered: the daemon deletes a tar after a successful cp) |
        'dead_letter' | 'missing'. start_crawl refuses the last two."""
        if not prior_job_info:
            return "no_previous"
        run_id = prior_job_info.get("run_id")
        if not run_id:
            return "no_run_id"
        if prior_job_info.get("status") not in ("finished", "archived"):
            return "not_archivable"
        name = self.run_archive_name(crawl_id, run_id)
        archives_dir = settings.ARCHIVES_SHARED_PATH
        if os.path.exists(os.path.join(archives_dir, f"{name}.tar.gz")):
            return "local"
        if os.path.exists(os.path.join(archives_dir, self.RUN_ARCHIVE_DEAD_LETTER_SUBDIR, f"{name}.tar.gz")):
            return "dead_letter"
        if prior_job_info.get("run_archive") == name:
            return "uploaded"
        return "missing"

    async def retrieve_run_archive(self, crawl_id: str, run_id: str) -> Tuple[str, bool]:
        """Path of a run's tar, as get_results_archive does for a crawl tar: the
        pending local copy if the upload daemon has not taken it yet, else the
        download of crawls/{name}.tar.gz through _retrieve_from_gcs_daemon(name).
        Returns (path, downloaded); downloaded=True means the caller frees it with
        cleanup_temp_download(name) once read. 502/504 of the daemon propagate."""
        name = self.run_archive_name(crawl_id, run_id)
        local = os.path.join(settings.ARCHIVES_SHARED_PATH, f"{name}.tar.gz")
        if os.path.exists(local):
            return local, False
        return await self._retrieve_from_gcs_daemon(name), True

    def _run_archive_route(self, crawl_id: str, job_info: dict, job_storage_path: str) -> str:
        """A780 C3 (T51) : voie d'archive d'un crawl `finished` qui porte un run_id.

        'fresh' : données locales dans storage/datasets (même test que start_crawl), ou
        run fini à 0 résultat (final_urls_crawled == 0 : tar squelette) ; le repli GCS est
        sauté, son tar de crawl pouvant venir d'un run antérieur.
        'run_tar_local' / 'run_tar_uploaded' : pas de données locales, mais le tar de CE run
        est en attente ou enregistré (_previous_run_archive_state) : le run est archivé.
        'data_lost' : le run avait des données (final_urls_crawled > 0, ou compteur absent)
        et elles ne sont nulle part ; archive_crawl rend 410 run_data_lost."""
        datasets_dir = os.path.join(job_storage_path, "storage", "datasets")
        if os.path.isdir(datasets_dir) and len(os.listdir(datasets_dir)) > 0:
            return "fresh"
        state = self._previous_run_archive_state(crawl_id, job_info)
        if state == "local":
            return "run_tar_local"
        if state == "uploaded":
            return "run_tar_uploaded"
        if job_info.get("final_urls_crawled") == 0:
            return "fresh"
        return "data_lost"

    async def _mark_as_archived(self, crawl_id: str):
        """Updates job status to 'archived' in Redis to prevent double-archiving.
        Re-reads the job from Redis to avoid overwriting concurrent field updates."""
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        fresh_job_info = await cache_service.get_json(job_key)
        if not fresh_job_info:
            logger.error(f"Cannot mark '{crawl_id}' as archived: job not found in Redis.")
            return
        fresh_job_info["status"] = "archived"
        fresh_job_info["archived_at"] = datetime.utcnow().isoformat()
        fresh_job_info.pop("gcs_tar_stale", None)
        await cache_service.set_json(job_key, fresh_job_info)
        await self._publish_update(crawl_id, "archived")
        logger.info(f"Marked crawl '{crawl_id}' as 'archived' in Redis.")

    async def _restore_previous_crawl(self, prev_job_info: dict, has_local_data: bool) -> None:
        """For update mode: ensure the previous crawl's data is on local disk.
        Routes a stashed previous crawl through unstash_crawl (stash/ prefix +
        2-phase delete); an archived one through _restore_archived_crawl
        (crawls/ prefix). No-op if local data already present."""
        if has_local_data:
            return
        previous_crawl_id = prev_job_info["crawl_id"]
        if prev_job_info.get("stashed_at"):
            logger.info(f"Previous crawl '{previous_crawl_id}' is stashed. "
                        f"Unstashing from GCS before update crawl.")
            await self.unstash_crawl(prev_job_info)
        elif prev_job_info.get("status") == "archived":
            logger.info(f"Previous crawl '{previous_crawl_id}' is archived. "
                        f"Restoring from GCS before update crawl.")
            await self._restore_archived_crawl(previous_crawl_id)

    async def _restore_archived_crawl(self, previous_crawl_id: str):
        """
        Restores an archived crawl's data from GCS for use by an update-mode crawl.
        Uses the existing download daemon and extracts the archive to the storage path.
        """
        lock_key = f"restore_lock:{previous_crawl_id}"
        lock_acquired = await cache_service.redis_client.set(lock_key, "1", nx=True, ex=1800)

        if not lock_acquired:
            # Another request is restoring — wait for it to complete by checking for data
            logger.info(f"Restoration of '{previous_crawl_id}' already in progress. Waiting...")
            deadline = time.monotonic() + settings.GCS_DOWNLOAD_TIMEOUT_SECONDS
            target_dir = os.path.join(settings.CRAWLER_STORAGE_PATH, previous_crawl_id, "storage", "datasets")
            while time.monotonic() < deadline:
                if os.path.isdir(target_dir) and len(os.listdir(target_dir)) > 0:
                    logger.info(f"Restoration of '{previous_crawl_id}' completed by another request.")
                    return
                await asyncio.sleep(2)
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail=f"Timed out waiting for restoration of archived crawl '{previous_crawl_id}'."
            )

        try:
            target_storage = os.path.join(settings.CRAWLER_STORAGE_PATH, previous_crawl_id)

            # Check if already restored (race between lock check and actual data)
            datasets_dir = os.path.join(target_storage, "storage", "datasets")
            if os.path.isdir(datasets_dir) and len(os.listdir(datasets_dir)) > 0:
                logger.info(f"Data for '{previous_crawl_id}' already present. Skipping restoration.")
                return

            # Download from GCS via the existing daemon mechanism
            logger.info(f"Requesting GCS download for archived crawl '{previous_crawl_id}'...")
            download_path = await self._retrieve_from_gcs_daemon(previous_crawl_id)

            # Extract the archive to the storage path
            logger.info(f"Extracting archive for '{previous_crawl_id}' to '{target_storage}'...")
            def _extract_archive():
                os.makedirs(target_storage, exist_ok=True)
                with tarfile.open(download_path, 'r:gz') as tar:
                    tar.extractall(path=target_storage)

            await anyio.to_thread.run_sync(_extract_archive)
            logger.info(f"Successfully restored archived crawl '{previous_crawl_id}' from GCS.")

            # Clean up the downloaded tar.gz and daemon markers
            self.cleanup_temp_download(previous_crawl_id)

        finally:
            await cache_service.redis_client.delete(lock_key)

    def cleanup_temp_download(self, crawl_id: str):
        """Cleans up temporary GCS download files after serving to the client."""
        results_dir = settings.DOWNLOAD_RESULTS_PATH
        for suffix in ('.tar.gz', '.done', '.error'):
            path = os.path.join(results_dir, f"{crawl_id}{suffix}")
            try:
                if os.path.exists(path):
                    os.remove(path)
                    logger.debug(f"Cleaned up temp download file: {path}")
            except OSError as e:
                logger.warning(f"Failed to clean up temp file '{path}': {e}")

    def _verify_bind_mount(self, path: str, label: str) -> None:
        """Raise 503 BIND_MOUNT_MISSING if path is not a real mount point.

        Detects the silent-data-loss case where docker-compose volumes
        were added but the container was not recreated. Without this guard
        Python's os.makedirs creates an ephemeral in-container dir; data
        written there is invisible to host-side daemons and lost on
        container recreate.

        Detection: os.path.ismount(p) returns True only for bind-mounts
        and named volumes — False for ordinary dirs (or non-existent
        paths).
        """
        if not os.path.ismount(path):
            raise HTTPException(
                status_code=503,
                detail={
                    "error_code": "BIND_MOUNT_MISSING",
                    "path": path,
                    "label": label,
                    "ops_action": "docker-compose --profile crawling up -d --force-recreate crawler-service",
                    "hint": "Container was started before compose mount declaration; recreate required.",
                },
            )

    async def _acquire_ownership_lock(self, lock_key: str, ttl_seconds: int) -> Optional[str]:
        """Acquire a Redis lock with TTL, value = REPLICA_ID. Returns the value on
        success, None on failure. Pairs with _release_ownership_lock for atomic
        compare-and-delete (Lua script) to prevent clobbering a new acquirer
        after TTL expiry."""
        acquired = await cache_service.redis_client.set(lock_key, REPLICA_ID, nx=True, ex=ttl_seconds)
        return REPLICA_ID if acquired else None

    async def _release_ownership_lock(self, lock_key: str, expected_value: str) -> bool:
        """Atomic compare-and-delete via Lua script. Returns True if the lock was
        deleted (we owned it), False otherwise. Safe to call even if the lock
        already expired or was acquired by another replica."""
        if expected_value is None:
            return False
        # Atomic CAS via Lua — avoids race between GET and DEL
        lua = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
        try:
            result = await cache_service.redis_client.eval(lua, 1, lock_key, expected_value)
            return bool(result)
        except Exception as e:
            logger.warning(f"Ownership-safe lock release failed for '{lock_key}': {e}")
            return False

    def _void_stale_deletion_intent(self, crawl_id: str) -> None:
        """A new stash voids any old GCS deletion intent (hardening post-6227f433).

        A lingering {id}.unstash-confirmed from a prior dropData start (never
        consumed by the daemon — e.g. the gen-1 tar upload dead-lettered so its
        `gcloud storage rm` kept failing until the age-janitor would sweep it)
        would be consumed AFTER a re-stash of the same crawl_id uploads its
        gen-2 tar to the same gs://.../stash/{id}.tar.gz path: the stale marker
        deletes the brand-new tar, the blob says stashed_at but the tar is gone,
        and the next resume 502s. A stale {id}.unstash-cleanup-done is dropped
        too, so a future deletion request cannot mistake the old daemon ack for
        its own. Best-effort: failures are logged and never block the stash.
        """
        results_dir = settings.STASH_DOWNLOAD_RESULTS_PATH
        for suffix in ("unstash-confirmed", "unstash-cleanup-done"):
            marker_path = os.path.join(results_dir, f"{crawl_id}.{suffix}")
            try:
                if os.path.exists(marker_path):
                    os.remove(marker_path)
                    logger.warning(
                        f"stash_crawl '{crawl_id}': removed stale .{suffix} marker "
                        f"'{marker_path}' — a new stash voids any old GCS deletion intent."
                    )
            except Exception as e:
                logger.warning(
                    f"stash_crawl '{crawl_id}': could not remove stale marker "
                    f"'{marker_path}' (fail-open, stash proceeds): {e}"
                )

    async def stash_crawl(self, job_info: dict) -> dict:
        """
        Stash a terminal crawl's storage dir to GCS (under gs://{bucket}/stash/) to free
        local disk. Only crawls in failed/stopped/finished status WITHOUT an existing
        `stashed_at` or `archived` status can be stashed.

        Sets job_data["stashed_at"] = ISO timestamp BEFORE deleting local data.
        The upload daemon (configured with UPLOAD_GCS_PREFIX=stash) picks up the tar
        from /app/stash/ asynchronously.

        Returns a dict with crawl_id, status='stashing', stash_path, stashed_at.
        """
        crawl_id = job_info['crawl_id']
        job_status = job_info.get('status')

        # --- Pre-condition checks ---
        if job_status == "archived":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "ALREADY_ARCHIVED"}
            )
        if job_status not in STASHABLE_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "CRAWL_IS_ACTIVE", "current_status": job_status}
            )
        if job_info.get("stashed_at"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "ALREADY_STASHED", "stashed_at": job_info["stashed_at"]}
            )

        # --- Acquire ownership-safe lock ---
        stash_lock_key = f"stash_lock:{crawl_id}"
        unstash_lock_key = f"unstash_lock:{crawl_id}"
        if await cache_service.redis_client.exists(unstash_lock_key):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "OPERATION_IN_PROGRESS", "operation": "unstash"}
            )
        lock_value = await self._acquire_ownership_lock(stash_lock_key, settings.STASH_LOCK_TTL_SECONDS)
        if lock_value is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "OPERATION_IN_PROGRESS", "operation": "stash"}
            )

        # --- Post-lock TOCTOU re-validation (spec follow-up §4.2) ---
        # Another replica may have completed the operation between the caller's
        # job_info snapshot and our lock acquire. Re-fetch and re-validate against
        # the same pre-conditions; on mismatch, release the lock and raise the
        # canonical 409.
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        fresh_job_info = await cache_service.get_json(job_key)
        if fresh_job_info is None:
            await self._release_ownership_lock(stash_lock_key, lock_value)
            lock_value = None
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{crawl_id}' vanished from Redis during stash claim."
            )
        fresh_status = fresh_job_info.get("status")
        if fresh_status == "archived":
            await self._release_ownership_lock(stash_lock_key, lock_value)
            lock_value = None
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "ALREADY_ARCHIVED"},
            )
        if fresh_job_info.get("stashed_at"):
            await self._release_ownership_lock(stash_lock_key, lock_value)
            lock_value = None
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "ALREADY_STASHED", "stashed_at": fresh_job_info["stashed_at"]},
            )
        # A549: status allowlist ('starting' is refused) + no in-flight job
        # reading this crawl as its previous_crawl_id.
        try:
            conflict = await self._stash_in_use_conflict(crawl_id, fresh_job_info)
        except BaseException:
            await self._release_ownership_lock(stash_lock_key, lock_value)
            lock_value = None
            raise
        if conflict:
            await self._release_ownership_lock(stash_lock_key, lock_value)
            lock_value = None
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict)
        # Use the fresh blob from here on.
        job_info = fresh_job_info

        try:
            # --- A new stash voids any old GCS deletion intent (post-6227f433) ---
            # Must run under the stash lock, BEFORE the tar work / stashed_at write:
            # a lingering {id}.unstash-confirmed from a prior dropData start would be
            # consumed by the daemon AFTER this re-stash uploads the gen-2 tar to the
            # same gs://.../stash/{id}.tar.gz path, deleting the brand-new tar.
            self._void_stale_deletion_intent(crawl_id)

            async with _LockHeartbeat(
                self,
                stash_lock_key,
                lock_value,
                ttl_seconds=settings.STASH_LOCK_TTL_SECONDS,
                interval_seconds=settings.LOCK_HEARTBEAT_INTERVAL_SECONDS,
                max_duration_seconds=settings.LOCK_HEARTBEAT_MAX_DURATION_SECONDS,
            ):
                # --- Defensive bind-mount check (spec 2026-05-20 §4) ---
                # Rejects with 503 BIND_MOUNT_MISSING if /app/stash is not a real
                # bind-mount. Without this guard os.makedirs would create an
                # ephemeral in-container dir; tar would land in container overlay
                # FS, invisible to the host upload daemon (incident: crawl 1958).
                self._verify_bind_mount(settings.STASH_SHARED_PATH, "stash upload")

                stash_dir = settings.STASH_SHARED_PATH
                target_tar = os.path.join(stash_dir, f"{crawl_id}.tar.gz")
                job_storage_path = job_info["storage_path"]

                # --- Pre-flight disk space check (fail-open per spec §5.1) ---
                try:
                    baseline_state = self._get_archives_disk_state(stash_dir)
                    logger.info(f"Stash disk state for '{crawl_id}': {baseline_state}")
                    required_bytes = self._estimate_archive_required_bytes(job_storage_path)
                    required_bytes = max(required_bytes, 1_073_741_824)  # 1 GB floor

                    if baseline_state.get("free_bytes") is not None and baseline_state["free_bytes"] < required_bytes:
                        logger.warning(
                            f"Rejecting stash '{crawl_id}': insufficient disk space. "
                            f"Required: {required_bytes}, Available: {baseline_state['free_bytes']}"
                        )
                        raise HTTPException(
                            status_code=503,
                            detail={
                                "error_code": "INSUFFICIENT_DISK_SPACE",
                                "required_bytes": required_bytes,
                                "available_bytes": baseline_state["free_bytes"],
                                "disk_state": baseline_state,
                            },
                        )
                except HTTPException:
                    raise
                except Exception as e:
                    logger.warning(
                        f"Stash pre-flight measurement failed for '{crawl_id}': {e}. "
                        f"Proceeding without disk-space check (fail-open)."
                    )

                # --- Tar via staging dir + atomic move (mirror archive flow) ---
                # A549: the move into the daemon's watch dir is split from the
                # tar so the crawl can be re-validated in between.
                def _create_staging_archive():
                    staging_dir = os.path.join(stash_dir, ".staging")
                    os.makedirs(staging_dir, exist_ok=True)
                    os.makedirs(stash_dir, exist_ok=True)
                    staging_base = os.path.join(staging_dir, crawl_id)
                    staging_path = None
                    try:
                        staging_path = shutil.make_archive(staging_base, 'gztar', root_dir=job_storage_path)
                        if os.path.getsize(staging_path) == 0:
                            raise RuntimeError(f"Stash archive at '{staging_path}' is empty (0 bytes).")
                        # Integrity check
                        with tarfile.open(staging_path, 'r:gz') as t:
                            t.getnames()
                        ready, staging_path = staging_path, None  # transferred ownership
                        return ready
                    finally:
                        if staging_path and os.path.exists(staging_path):
                            try:
                                os.remove(staging_path)
                            except OSError:
                                pass

                def _discard_staging(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

                def _publish_staging(path):
                    try:
                        os.rename(path, target_tar)
                    except BaseException:
                        _discard_staging(path)
                        raise
                    return target_tar, os.path.getsize(target_tar)

                try:
                    staging_ready = await anyio.to_thread.run_sync(_create_staging_archive)
                except Exception as e:
                    logger.error(f"Failed to create stash archive for '{crawl_id}': {e}", exc_info=True)
                    try:
                        post_failure_state = self._get_archives_disk_state(stash_dir)
                        logger.error(f"Stash disk state at failure for '{crawl_id}': {post_failure_state}")
                    except Exception:
                        pass
                    raise HTTPException(status_code=500, detail=f"Stash archive creation failed: {str(e)}")

                # --- A549: re-validate AFTER the tar, BEFORE the tar reaches the
                # upload daemon. The crawl may have been relaunched (incident 2519)
                # or picked as previous_crawl_id by an update crawl while the tar
                # ran. The blob read here is also the one stashed_at is written on.
                job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
                try:
                    fresh_job_info = await cache_service.get_json(job_key)
                    conflict = (await self._stash_post_tar_conflict(crawl_id, job_info, fresh_job_info)
                                if fresh_job_info else None)
                except BaseException:
                    await anyio.to_thread.run_sync(_discard_staging, staging_ready)
                    raise
                if not fresh_job_info:
                    await anyio.to_thread.run_sync(_discard_staging, staging_ready)
                    logger.error(f"Cannot mark '{crawl_id}' as stashed: job not found in Redis after stash tar created.")
                    raise HTTPException(status_code=500, detail="Job vanished from Redis during stash.")
                if conflict:
                    await anyio.to_thread.run_sync(_discard_staging, staging_ready)
                    logger.warning(f"STASH_ABORTED_AFTER_TAR crawl_id={crawl_id} detail={conflict}")
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict)

                try:
                    final_path, archive_size = await anyio.to_thread.run_sync(_publish_staging, staging_ready)
                    logger.info(f"Stashed crawl '{crawl_id}' ({archive_size} bytes) -> {final_path}")
                except Exception as e:
                    logger.error(f"Failed to create stash archive for '{crawl_id}': {e}", exc_info=True)
                    try:
                        post_failure_state = self._get_archives_disk_state(stash_dir)
                        logger.error(f"Stash disk state at failure for '{crawl_id}': {post_failure_state}")
                    except Exception:
                        pass
                    raise HTTPException(status_code=500, detail=f"Stash archive creation failed: {str(e)}")

                # A780 (D2): a FINISHED run stashed here is later archived by a GCS move
                # stash/->crawls/ without re-tar (_move_stash_to_archive): publish its
                # run tar now from the stash tar, recorded with stashed_at below. A
                # failed copy is logged; the stash goes on (data safe in the stash
                # tar) and a later dropdata start is refused, visibly.
                # I1: the copy goes through the marker (set then read back on a fresh
                # blob). The helper writes that fresh blob, not fresh_job_info (read
                # earlier): the marker is carried into fresh_job_info so the final
                # set_json below does not erase it.
                stash_run_id = fresh_job_info.get("run_id")
                if stash_run_id and fresh_job_info.get("status") == "finished":
                    stash_run_name = self.run_archive_name(crawl_id, stash_run_id)
                    try:
                        published = await self._publish_run_archive_with_marker(
                            final_path, crawl_id, stash_run_id)
                        if published:
                            fresh_job_info["run_archive_pending"] = stash_run_name
                            fresh_job_info["run_archive"] = stash_run_name
                    except Exception as e:
                        # The marker is confirmed before the copy; a partial tar may exist.
                        fresh_job_info["run_archive_pending"] = stash_run_name
                        logger.warning(
                            f"RUN_ARCHIVE_STASH_COPY_FAILED crawl_id={crawl_id} "
                            f"run_id={stash_run_id}: {e}"
                        )

                # --- Mark as stashed in Redis (BEFORE deleting local data) ---
                # Naive UTC ISO string — matches codebase convention (archived_at,
                # last_heartbeat, etc). Adding a 'Z' suffix would cause
                # fromisoformat() to return a tz-aware datetime on Python 3.11+,
                # breaking subtraction against naive utcnow() in reconcile_jobs.
                stashed_at = datetime.utcnow().isoformat()
                fresh_job_info["stashed_at"] = stashed_at
                await cache_service.set_json(job_key, fresh_job_info)
                logger.info(f"Marked crawl '{crawl_id}' as stashed at {stashed_at} in Redis.")

                # --- Cleanup: remove ONLY the heavy Crawlee storage/ subtree; keep
                # all root sidecars + logs (2026-07-04 change — decision/audit
                # sidecars must survive stash for /admin/sidecar). Mirrors
                # archive_crawl._cleanup_local_data. The tar contains everything;
                # unstash restore is idempotent over kept files.
                try:
                    def _cleanup_data_keep_logs():
                        if not os.path.isdir(job_storage_path):
                            return
                        heavy = os.path.join(job_storage_path, 'storage')
                        if os.path.isdir(heavy):
                            shutil.rmtree(heavy, ignore_errors=True)
                            if os.path.exists(heavy):
                                raise RuntimeError(
                                    f"storage/ tree only partially removed at '{heavy}' — disk space may not have been freed")

                    await anyio.to_thread.run_sync(_cleanup_data_keep_logs)
                    logger.info(f"Removed heavy storage/ tree for stashed crawl '{crawl_id}' (sidecars + logs kept).")
                except Exception as e:
                    logger.warning(f"Data cleanup failed for stashed '{crawl_id}' (tar is safe): {e}")

                return {
                    "crawl_id": crawl_id,
                    "status": "stashing",
                    "stash_path": f"gs://{settings.GCS_BUCKET_NAME}/stash/{crawl_id}.tar.gz",
                    "stashed_at": stashed_at,
                }

        finally:
            await self._release_ownership_lock(stash_lock_key, lock_value)

    async def unstash_crawl(self, job_info: dict) -> dict:
        """
        Restore a stashed crawl from GCS back to local storage.
        Synchronous: writes .request marker, polls .done/.error, extracts archive,
        writes .unstash-confirmed for the daemon to delete the GCS source, polls
        .unstash-cleanup-done within a grace window, then clears stashed_at.

        Returns a dict with crawl_id, status='unstashed', restored_to,
        elapsed_seconds, gcs_cleanup_status ('cleaned' | 'deferred').
        """
        crawl_id = job_info['crawl_id']
        start_time = time.monotonic()

        # --- Pre-condition checks ---
        if not job_info.get("stashed_at"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "NOT_STASHED"}
            )

        unstash_lock_key = f"unstash_lock:{crawl_id}"
        stash_lock_key = f"stash_lock:{crawl_id}"
        if await cache_service.redis_client.exists(stash_lock_key):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "OPERATION_IN_PROGRESS", "operation": "stash"}
            )
        lock_value = await self._acquire_ownership_lock(unstash_lock_key, settings.UNSTASH_LOCK_TTL_SECONDS)
        if lock_value is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "OPERATION_IN_PROGRESS", "operation": "unstash"}
            )

        # --- Post-lock TOCTOU re-validation (spec follow-up §4.2) ---
        # Another replica may have completed unstash between caller's job_info
        # snapshot and our lock acquire. Re-fetch and verify stashed_at is still
        # populated; on mismatch, release the lock and raise 409 NOT_STASHED.
        job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
        fresh_job_info = await cache_service.get_json(job_key)
        if fresh_job_info is None:
            await self._release_ownership_lock(unstash_lock_key, lock_value)
            lock_value = None
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Job '{crawl_id}' vanished from Redis during unstash claim."
            )
        if not fresh_job_info.get("stashed_at"):
            await self._release_ownership_lock(unstash_lock_key, lock_value)
            lock_value = None
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error_code": "NOT_STASHED"},
            )
        # Use the fresh blob from here on.
        job_info = fresh_job_info

        requests_dir = settings.STASH_DOWNLOAD_REQUESTS_PATH
        results_dir = settings.STASH_DOWNLOAD_RESULTS_PATH
        request_path = os.path.join(requests_dir, f"{crawl_id}.request")
        download_path = os.path.join(results_dir, f"{crawl_id}.tar.gz")
        done_path = os.path.join(results_dir, f"{crawl_id}.done")
        error_path = os.path.join(results_dir, f"{crawl_id}.error")
        confirm_path = os.path.join(results_dir, f"{crawl_id}.unstash-confirmed")
        cleanup_done_path = os.path.join(results_dir, f"{crawl_id}.unstash-cleanup-done")

        try:
            # --- Defensive bind-mount check (spec 2026-05-20 §4) ---
            # Rejects with 503 BIND_MOUNT_MISSING if either stash download dir
            # is not a real bind-mount. Without these guards os.makedirs would
            # create ephemeral in-container dirs; .request marker would never
            # reach the host daemon and unstash would hang until UNSTASH_TIMEOUT.
            # Inside try-block so finally releases the unstash_lock on the 503 path.
            self._verify_bind_mount(settings.STASH_DOWNLOAD_REQUESTS_PATH, "unstash requests")
            self._verify_bind_mount(settings.STASH_DOWNLOAD_RESULTS_PATH, "unstash results")

            # --- Submit download request ---
            os.makedirs(requests_dir, exist_ok=True)
            os.makedirs(results_dir, exist_ok=True)
            async with aiofiles.open(request_path, 'w') as f:
                await f.write(crawl_id)
            logger.info(f"Unstash request submitted for '{crawl_id}'. Waiting for daemon...")

            # --- Poll for .done / .error ---
            deadline = time.monotonic() + settings.UNSTASH_TIMEOUT_SECONDS
            done_found = False
            while time.monotonic() < deadline:
                if os.path.exists(error_path):
                    error_msg = "Download failed"
                    try:
                        async with aiofiles.open(error_path, 'r') as f:
                            error_msg = (await f.read()).strip()
                    except Exception:
                        pass
                    try:
                        os.remove(error_path)
                    except OSError:
                        pass
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail={"error_code": "GCS_DOWNLOAD_FAILED", "marker_content": error_msg}
                    )
                if os.path.exists(done_path) and os.path.exists(download_path):
                    done_found = True
                    break
                await asyncio.sleep(1)

            if not done_found:
                # Timeout
                try:
                    if os.path.exists(request_path):
                        os.remove(request_path)
                except OSError:
                    pass
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail={"error_code": "UNSTASH_TIMEOUT", "elapsed_seconds": settings.UNSTASH_TIMEOUT_SECONDS}
                )

            # --- Disk pre-flight for extract (size of tar × 2 + 500MB floor) ---
            try:
                tar_size = os.path.getsize(download_path)
                required_bytes = max(int(tar_size * 2), 500 * 1024 * 1024)
                baseline_state = self._get_archives_disk_state(settings.CRAWLER_STORAGE_PATH)
                if baseline_state.get("free_bytes") is not None and baseline_state["free_bytes"] < required_bytes:
                    raise HTTPException(
                        status_code=503,
                        detail={
                            "error_code": "INSUFFICIENT_DISK_SPACE",
                            "required_bytes": required_bytes,
                            "available_bytes": baseline_state["free_bytes"],
                            "disk_state": baseline_state,
                        },
                    )
            except HTTPException:
                raise
            except Exception as e:
                logger.warning(f"Disk pre-flight skipped for unstash '{crawl_id}': {e}")

            # --- Extract archive (failure preserves stashed_at, no .unstash-confirmed) ---
            target_storage = os.path.join(settings.CRAWLER_STORAGE_PATH, crawl_id)
            try:
                def _extract():
                    os.makedirs(target_storage, exist_ok=True)
                    with tarfile.open(download_path, 'r:gz') as tar:
                        tar.extractall(path=target_storage, filter="data")
                await anyio.to_thread.run_sync(_extract)
                logger.info(f"Extracted unstash archive for '{crawl_id}' to '{target_storage}'.")
            except Exception as e:
                logger.error(f"Extract failed for unstash '{crawl_id}': {e}", exc_info=True)
                # Cleanup partial extract; do NOT write .unstash-confirmed; preserve stashed_at
                try:
                    if os.path.isdir(target_storage):
                        shutil.rmtree(target_storage)
                except Exception:
                    pass
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail={"error_code": "EXTRACT_FAILED", "exception": str(e)}
                )

            # --- Phase 2: write .unstash-confirmed; daemon will delete GCS + write cleanup-done ---
            # Drop a stale daemon ack first (e.g. left by a dropData fire-and-forget
            # tar deletion, which never polls/cleans it): the polling below would
            # otherwise mistake it for OUR ack and the cleanup loop would remove the
            # fresh .unstash-confirmed before the daemon saw it → silent GCS orphan.
            try:
                if os.path.exists(cleanup_done_path):
                    os.remove(cleanup_done_path)
            except OSError:
                pass
            async with aiofiles.open(confirm_path, 'w') as f:
                await f.write(crawl_id)
            logger.info(f"Wrote .unstash-confirmed for '{crawl_id}'. Waiting for daemon GCS cleanup...")

            cleanup_deadline = time.monotonic() + settings.UNSTASH_CLEANUP_GRACE_SECONDS
            gcs_cleanup_status = "deferred"
            while time.monotonic() < cleanup_deadline:
                if os.path.exists(cleanup_done_path):
                    gcs_cleanup_status = "cleaned"
                    break
                await asyncio.sleep(1)

            if gcs_cleanup_status == "deferred":
                logger.warning(
                    f"UNSTASH_GCS_ORPHAN crawl_id={crawl_id} "
                    f"elapsed_seconds={settings.UNSTASH_CLEANUP_GRACE_SECONDS} "
                    f"reason=cleanup_grace_expired "
                    f"gcs_path=gs://{settings.GCS_BUCKET_NAME}/stash/{crawl_id}.tar.gz"
                )

            # --- Clear stashed_at in Redis ---
            job_key = f"{CRAWL_JOB_PREFIX}{crawl_id}"
            fresh_job_info = await cache_service.get_json(job_key)
            if fresh_job_info and "stashed_at" in fresh_job_info:
                fresh_job_info.pop("stashed_at", None)
                await cache_service.set_json(job_key, fresh_job_info)
            logger.info(f"Cleared stashed_at for '{crawl_id}'.")

            # --- Cleanup markers + downloaded tar ---
            for path in (request_path, done_path, error_path, confirm_path, cleanup_done_path, download_path):
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError as e:
                    logger.warning(f"Failed to clean marker '{path}': {e}")

            elapsed = round(time.monotonic() - start_time, 2)
            return {
                "crawl_id": crawl_id,
                "status": "unstashed",
                "restored_to": target_storage,
                "elapsed_seconds": elapsed,
                "gcs_cleanup_status": gcs_cleanup_status,
            }

        finally:
            await self._release_ownership_lock(unstash_lock_key, lock_value)

    async def _request_stash_tar_deletion(self, crawl_id: str) -> bool:
        """
        Fire-and-forget: ask the host daemon to delete the GCS stash tar
        (gs://{bucket}/stash/{crawl_id}.tar.gz) WITHOUT downloading it.

        Reuses the unstash phase-2 primitive: the download daemon
        (DELETE_AFTER_DOWNLOAD=true) scans STASH_DOWNLOAD_RESULTS_PATH for
        {id}.unstash-confirmed independently of any .request, runs
        `gcloud storage rm` on the GCS object and writes
        {id}.unstash-cleanup-done (the rm is retried on every poll until it
        succeeds — which also covers a stash upload still in flight). We do NOT
        poll for the ack: callers (dropData start) must never block on GCS
        cleanup.

        Returns False (skip, tar stays orphan-inert) when a stash/unstash is in
        flight for this crawl_id (stash_lock/unstash_lock held) — deleting under
        an in-flight operation would race the daemon. Fail-open: never raises.
        """
        try:
            for lock_key, op in ((f"stash_lock:{crawl_id}", "stash"),
                                 (f"unstash_lock:{crawl_id}", "unstash")):
                if await cache_service.redis_client.exists(lock_key):
                    logger.warning(
                        f"start_crawl '{crawl_id}': skipping GCS stash tar deletion — "
                        f"{op} in flight ({lock_key}); tar stays orphan-inert."
                    )
                    return False

            # Same guard as unstash_crawl: a non-bind-mounted results dir would
            # swallow the marker (invisible to the host daemon) while we log success.
            self._verify_bind_mount(settings.STASH_DOWNLOAD_RESULTS_PATH, "unstash results")

            results_dir = settings.STASH_DOWNLOAD_RESULTS_PATH
            confirm_path = os.path.join(results_dir, f"{crawl_id}.unstash-confirmed")
            cleanup_done_path = os.path.join(results_dir, f"{crawl_id}.unstash-cleanup-done")
            os.makedirs(results_dir, exist_ok=True)
            # Pre-clean a stale daemon ack: nobody polls/cleans it on this
            # fire-and-forget path, and a leftover would fool the NEXT unstash
            # of this crawl_id into taking it for its own phase-2 ack.
            if os.path.exists(cleanup_done_path):
                os.remove(cleanup_done_path)
            async with aiofiles.open(confirm_path, 'w') as f:
                await f.write(crawl_id)
            logger.warning(
                f"start_crawl '{crawl_id}': requested GCS stash tar deletion "
                f"(wrote .unstash-confirmed; daemon will rm "
                f"gs://{settings.GCS_BUCKET_NAME}/stash/{crawl_id}.tar.gz)."
            )
            return True
        except Exception as e:
            logger.warning(
                f"start_crawl '{crawl_id}': GCS stash tar deletion request failed "
                f"(fail-open, tar stays orphan-inert): {e}"
            )
            return False

    async def get_pending_callbacks(self) -> list:
        """Returns all failed webhook callbacks stored in Redis."""
        raw_entries = await cache_service.redis_client.lrange(FAILED_CALLBACKS_KEY, 0, -1)
        callbacks = []
        for raw in raw_entries:
            try:
                callbacks.append(json.loads(raw))
            except (json.JSONDecodeError, TypeError):
                continue
        return callbacks

    async def clear_pending_callbacks(self) -> int:
        """Clears all failed webhook callbacks from Redis. Returns number of keys deleted."""
        return await cache_service.redis_client.delete(FAILED_CALLBACKS_KEY)

    async def reconcile_jobs(self):
        """
        Public wrapper: leader election + delegate to _reconcile_locked.

        Only one replica runs reconciliation at a time, chosen via a Redis
        SET NX lock. Without this, multiple replicas race on stale jobs and
        each fires duplicate failure webhooks.
        """
        leader_lock_key = "reconcile_leader_lock"
        my_replica_id = os.uname().nodename
        # TTL is 2x the reconciliation interval — enough safety margin to survive
        # a slow scan, and short enough to recover if the leader dies mid-scan.
        lock_ttl = settings.RECONCILIATION_INTERVAL_SECONDS * 2
        acquired = await cache_service.redis_client.set(
            leader_lock_key, my_replica_id, nx=True, ex=lock_ttl
        )
        if not acquired:
            logger.debug("Reconciliation skipped: another replica holds the leader lock.")
            return

        try:
            await self._reconcile_locked()
        finally:
            # Ownership-safe release: only delete the lock if we still own it.
            # This prevents a replica from releasing a lock that TTL-expired and
            # was re-acquired by a different replica during a long-running scan.
            try:
                current_owner = await cache_service.redis_client.get(leader_lock_key)
                if isinstance(current_owner, bytes):
                    current_owner = current_owner.decode()
                if current_owner == my_replica_id:
                    await cache_service.redis_client.delete(leader_lock_key)
            except Exception as release_err:
                logger.warning(f"Could not release reconciliation leader lock: {release_err}")

    async def _exit_reason_completed_and_fresh(self, storage_path: str,
                                               job_start_time: Optional[str]) -> bool:
        """True iff {storage_path}/_exit_reason.json (written by the Node
        crawler's graceful shutdown, fsync'd) says reason == "COMPLETED" AND
        its timestamp is AFTER the current run's start_time.

        The timestamp check matters because a stale sidecar left over from a
        PREVIOUS run of the same crawl_id (any start path that skipped the
        relaunch purge in _cleanup_stale_state_for_relaunch) must never
        qualify a half-done run as finished.

        Fail-closed: missing/unreadable file, missing/unparseable
        timestamps, or a non-COMPLETED reason all return False. Never raises
        — used by both the shutdown guard and the reconcile crash-window
        heal to decide whether a dead process had in fact already completed
        its crawl."""
        path = os.path.join(storage_path or "", '_exit_reason.json')
        try:
            async with aiofiles.open(path, 'r') as f:
                data = json.loads(await f.read())
        except FileNotFoundError:
            return False
        except Exception as e:
            logger.warning(f"_exit_reason_completed_and_fresh: failed to read {path}: {e}")
            return False
        if data.get("reason") != "COMPLETED":
            return False
        ts_raw, start_raw = data.get("timestamp"), job_start_time
        if not ts_raw or not start_raw:
            return False
        try:
            # Node writes ISO-8601 UTC with trailing Z; Python start_time is a
            # naive-UTC str. _parse_iso_naive_utc normalizes both the same way
            # the stale-heartbeat check above does — reuse it instead of
            # duplicating tz handling here.
            exit_ts = _parse_iso_naive_utc(str(ts_raw))
            start_ts = _parse_iso_naive_utc(str(start_raw))
        except ValueError as e:
            logger.warning(f"_exit_reason_completed_and_fresh: bad timestamp ({e})")
            return False
        return exit_ts > start_ts

    async def _load_completion_marker_or_none(self, storage_path: str) -> Optional[dict]:
        """
        Reads {storage_path}/_completion_marker.json and returns parsed dict if
        valid + has a recognized terminal final_status. Returns None otherwise.

        Used by _reconcile_locked to detect Redis state drift: a crawl may have
        completed (marker on disk) but Redis still shows status="running" due to
        a missed write, replica race, or aborted set_json. Trusting the marker
        avoids firing a spurious failure webhook.

        Pattern matches the read in app/router/crawler.py status endpoint.

        Suppresses all IO + JSON errors — failure to read = "no marker", which
        falls through to the existing stale-failure path (safest default).

        Args:
            storage_path: absolute path to the crawl's storage directory.

        Returns:
            Parsed marker dict (with final_status in {"finished","failed","stopped"})
            on success. None if the marker is missing, malformed, or has an
            unrecognized final_status.
        """
        if not storage_path:
            return None
        marker_path = os.path.join(storage_path, '_completion_marker.json')
        if not os.path.isfile(marker_path):
            return None
        try:
            async with aiofiles.open(marker_path, 'r') as f:
                content = await f.read()
            marker = json.loads(content)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(
                f"_load_completion_marker_or_none: failed to read {marker_path}: {e}"
            )
            return None

        final_status = marker.get("final_status")
        if final_status not in ("finished", "failed", "stopped"):
            logger.warning(
                f"_load_completion_marker_or_none: unknown final_status "
                f"'{final_status}' in {marker_path}"
            )
            return None
        return marker

    async def _cleanup_stale_state_for_relaunch(self, crawl_id: str, storage_path: str) -> None:
        """
        Wipes any persistent state from a prior run of this crawl_id that
        would mislead the reconciler or downstream consumers into thinking
        the new run is in a stale terminal state.

        Called at the top of start_crawl (after makedirs) BEFORE the new
        subprocess is spawned and BEFORE the new Redis state is written.

        Currently cleans:
          - {storage_path}/_completion_marker.json (any prior terminal marker:
            success, OOM-failure, OOM-relaunch-failure, force-finish, or
            reconciler-stale write — all 5 writers funnel here)
          - {storage_path}/_exit_reason.json (prior run's Node exit-reason
            sidecar — a stale COMPLETED would make the shutdown guard in
            _cleanup_running_job wrongly finalize a resumed run as finished)

        Future items (deferred — see spec §7):
          - Stale crawl_lock:{crawl_id} Redis key
          - Stale local_processes[crawl_id] entry
          - Audit other persistent files in storage_path

        Fail-open: each cleanup logs and continues on error. A failed cleanup
        leaves the existing observed symptom (false marker reconciliation) —
        no regression. The error is surfaced in logs for triage.

        Args:
            crawl_id: identifier of the crawl being launched.
            storage_path: absolute path to {CRAWLER_STORAGE_PATH}/{crawl_id}/.
        """
        # 1. Completion marker — removes false signal that misleads the
        #    reconciler's marker-check (sub-problem A) into declaring the
        #    new running crawl finished and skipping its success webhook.
        marker_path = os.path.join(storage_path, '_completion_marker.json')
        if os.path.isfile(marker_path):
            try:
                os.unlink(marker_path)
                logger.info(f"Removed stale completion marker for crawl_id '{crawl_id}' (relaunch)")
            except OSError as e:
                logger.warning(f"Could not remove stale completion marker for '{crawl_id}': {e}")

        # 2. Exit-reason sidecar — a stale COMPLETED from the prior run would
        #    make the shutdown guard in _cleanup_running_job finalize a
        #    half-done resumed run as finished if the service shuts down
        #    before the new run writes its own _exit_reason.json.
        exit_reason_path = os.path.join(storage_path, '_exit_reason.json')
        if os.path.isfile(exit_reason_path):
            try:
                os.unlink(exit_reason_path)
                logger.info(f"Removed stale exit-reason sidecar for crawl_id '{crawl_id}' (relaunch)")
            except OSError as e:
                logger.warning(f"Could not remove stale exit-reason sidecar for '{crawl_id}': {e}")

    def _disk_used_pct(self, path: str = None) -> float:
        """Used-% of the crawl storage filesystem. Fail-open -> 0.0 (no pressure)."""
        try:
            target = path or settings.CRAWLER_STORAGE_PATH
            usage = shutil.disk_usage(target)
            return (usage.used / usage.total) * 100 if usage.total else 0.0
        except Exception as e:
            logger.warning(f"_disk_used_pct failed: {e}")
            return 0.0

    async def _find_in_flight_dependent(self, crawl_id: str) -> Optional[str]:
        """crawl_id of an in-flight job whose previous_crawl_id is `crawl_id`,
        or None. Same SCAN as _reconcile_locked, one MGET round-trip."""
        keys = await cache_service.scan_keys_by_prefix(CRAWL_JOB_PREFIX)
        if not keys:
            return None
        for raw in await cache_service.redis_client.mget(keys):
            if not raw:
                continue
            try:
                job = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if job.get("status") in IN_FLIGHT_STATUSES \
                    and job.get("previous_crawl_id") == crawl_id \
                    and job.get("crawl_id") != crawl_id:
                return job.get("crawl_id")
        return None

    async def _stash_in_use_conflict(self, crawl_id: str, blob: dict) -> Optional[dict]:
        """409 detail if `crawl_id` must not be stashed now, else None (A549).
        Allowlist on status, then no in-flight job reading it as previous."""
        blob_status = blob.get("status")
        if blob_status not in STASHABLE_STATUSES:
            return {"error_code": "CRAWL_IS_ACTIVE", "current_status": blob_status}
        dependent = await self._find_in_flight_dependent(crawl_id)
        if dependent:
            return {"error_code": "IN_USE_AS_PREVIOUS", "dependent_crawl_id": dependent}
        return None

    async def _stash_post_tar_conflict(self, crawl_id: str, claimed: dict, fresh: dict) -> Optional[dict]:
        """Re-validation after the tar: the claim-time guards again, plus the
        crawl generation (start_time) the tar was taken from (A549)."""
        if fresh.get("status") == "archived":
            return {"error_code": "ALREADY_ARCHIVED"}
        if fresh.get("stashed_at"):
            return {"error_code": "ALREADY_STASHED", "stashed_at": fresh["stashed_at"]}
        conflict = await self._stash_in_use_conflict(crawl_id, fresh)
        if conflict:
            return conflict
        if fresh.get("start_time") != claimed.get("start_time"):
            return {"error_code": "CRAWL_RESTARTED",
                    "claimed_start_time": claimed.get("start_time"),
                    "current_start_time": fresh.get("start_time")}
        return None

    async def _archive_post_tar_conflict(self, crawl_id: str, claimed: dict, fresh: dict) -> Optional[dict]:
        """Re-validation after the archive tar (A850), in the stash's order (A549):
        the crawl must still be the finished, unstashed generation read under the
        archive lock, and no in-flight job may read it as its previous crawl."""
        restarted = {"error_code": "CRAWL_RESTARTED",
                     "claimed_start_time": claimed.get("start_time"),
                     "current_start_time": fresh.get("start_time"),
                     "current_status": fresh.get("status"),
                     "stashed_at": fresh.get("stashed_at")}
        if fresh.get("status") != "finished" or fresh.get("stashed_at"):
            return restarted
        dependent = await self._find_in_flight_dependent(crawl_id)
        if dependent:
            return {"error_code": "IN_USE_AS_PREVIOUS", "dependent_crawl_id": dependent}
        if fresh.get("start_time") != claimed.get("start_time"):
            return restarted
        return None

    @staticmethod
    def _read_snapshot_state(path: str):
        """What a discarded archive tar must put back at `path` (A850): (bytes,
        atime, mtime), None when there is no file, False when it cannot be read
        (the file is then left as the archive attempt wrote it)."""
        try:
            st = os.stat(path)
            with open(path, 'rb') as f:
                return f.read(), st.st_atime, st.st_mtime
        except FileNotFoundError:
            return None
        except OSError as e:
            logger.warning(f"Cannot read status snapshot '{path}' before archiving: {e}")
            return False

    @staticmethod
    def _put_back_snapshot_state(path: str, state) -> None:
        """Undo the archive attempt's snapshot write (A850): the previous bytes and
        times, or no file when there was none."""
        if state is False:
            return
        try:
            if state is None:
                os.remove(path)
            else:
                data, atime, mtime = state
                with open(path, 'wb') as f:
                    f.write(data)
                os.utime(path, (atime, mtime))
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(f"Cannot put back status snapshot '{path}': {e}")

    def _stash_sweep_available(self, pool: List[dict], active_prev_ids: set) -> List[dict]:
        """Sweep pool minus crawls already being stashed by this leader and
        crawls an in-flight job uses as previous_crawl_id (A549)."""
        return [j for j in pool
                if j.get("crawl_id") not in self._auto_stash_inflight
                and j.get("crawl_id") not in active_prev_ids]

    def _select_stash_candidates(self, jobs: List[dict], now_dt: datetime) -> List[Tuple[dict, str]]:
        """From terminal non-stashed non-archived jobs, pick (job, reason) to stash
        this tick: grace/timeout-eligible, plus largest-by-size under disk pressure.
        Capped at STASH_MAX_PER_SWEEP."""
        eligible = []
        terminal = []
        for j in jobs:
            ok, reason = self._is_stash_eligible(j, now_dt)
            if ok:
                eligible.append((j, reason))
            elif j.get("status") in ("finished", "failed", "stopped") and not j.get("stashed_at"):
                terminal.append(j)

        selected = eligible[: settings.STASH_MAX_PER_SWEEP]

        if len(selected) < settings.STASH_MAX_PER_SWEEP and \
                self._disk_used_pct() >= settings.STASH_DISK_HIGH_WATER_PCT:
            already = {id(j) for j, _ in selected}
            extra = sorted(terminal, key=lambda j: j.get("size_bytes", 0), reverse=True)
            for j in extra:
                if len(selected) >= settings.STASH_MAX_PER_SWEEP:
                    break
                if id(j) not in already:
                    selected.append((j, "disk_pressure"))
        return selected

    async def _auto_stash_one(self, job_data: dict, reason: str) -> None:
        """Stash one crawl on behalf of the sweep. Swallows 409 (already
        stashed / in progress); logs other failures. Never raises."""
        crawl_id = job_data.get("crawl_id")
        try:
            logger.info(f"AUTO_STASH crawl_id={crawl_id} reason={reason}")
            await self.stash_crawl(job_data)
        except HTTPException as e:
            if e.status_code == 409:
                logger.debug(f"AUTO_STASH skip crawl_id={crawl_id}: {e.detail}")
            else:
                logger.warning(f"AUTO_STASH failed crawl_id={crawl_id}: {e.detail}")
        except Exception as e:
            logger.warning(f"AUTO_STASH error crawl_id={crawl_id}: {e}")
        finally:
            # Release the in-flight slot so the next sweep can re-select this
            # crawl if it still needs stashing (e.g. a transient failure).
            self._auto_stash_inflight.discard(crawl_id)

    def _requeue_stash_orphan(self, crawl_id: str) -> bool:
        """If a stashed crawl's tar was dead-lettered (upload failed), move it
        back to the stash watch dir so the upload daemon retries. Returns True
        if a re-queue happened. Fail-open."""
        try:
            dead = os.path.join(settings.STASH_SHARED_PATH, "dead_letter", f"{crawl_id}.tar.gz")
            if not os.path.exists(dead):
                return False
            target = os.path.join(settings.STASH_SHARED_PATH, f"{crawl_id}.tar.gz")
            if os.path.exists(target):
                # A tar already awaits upload at the watch dir — do NOT overwrite
                # it with the dead-lettered copy (would destroy the pending one).
                # Leave the dead-letter copy for operator inspection.
                logger.warning(f"STASH_UPLOAD_ORPHAN crawl_id={crawl_id} "
                               f"reason=target_exists action=skip path={dead}")
                return False
            logger.warning(f"STASH_UPLOAD_ORPHAN crawl_id={crawl_id} "
                           f"reason=dead_letter_found action=requeue path={dead}")
            os.rename(dead, target)
            return True
        except Exception as e:
            logger.warning(f"STASH_UPLOAD_ORPHAN requeue failed crawl_id={crawl_id}: {e}")
            return False

    def _is_stash_eligible(self, job_data: dict, now_dt: datetime) -> Tuple[bool, Optional[str]]:
        """Grace/timeout eligibility for the auto-stash sweep. Pure, fail-open.
        Disk-pressure selection is handled by the caller (sweep)."""
        if job_data.get("status") not in ("finished", "failed", "stopped"):
            return (False, None)
        if job_data.get("stashed_at"):
            return (False, None)

        def _age(field):
            raw = job_data.get(field)
            if not raw:
                return None
            try:
                return (now_dt - datetime.fromisoformat(raw)).total_seconds()
            except (ValueError, TypeError):
                return None

        dl_age = _age("downloaded_at")
        if dl_age is not None:
            # Downloaded: grace governs EXCLUSIVELY. A just-downloaded crawl is
            # protected for STASH_GRACE_SECONDS even if it finished long ago —
            # do NOT fall through to the timeout branch (which would defeat the
            # grace the fresh download just earned).
            return (True, "grace") if dl_age >= settings.STASH_GRACE_SECONDS else (False, None)
        # Never downloaded (or unparseable downloaded_at): safety timeout governs.
        fin_age = _age("finished_at")
        if fin_age is not None and fin_age >= settings.STASH_SAFETY_TIMEOUT_SECONDS:
            return (True, "timeout")
        return (False, None)

    async def _reconcile_locked(self):
        """
        Scans all jobs in Redis, identifies stale 'running' jobs (missing heartbeats),
        marks them as failed, and corrects the global running jobs counter.

        This is the actual reconciliation logic. It is called by the public
        `reconcile_jobs` wrapper only after the leader lock has been acquired —
        so the scan runs on exactly one replica at a time.
        """
        logger.info("Starting job reconciliation...")

        all_job_keys = await cache_service.scan_keys_by_prefix(CRAWL_JOB_PREFIX)
        true_running_count = 0
        stale_jobs_count = 0

        if not all_job_keys:
            logger.info("No jobs found in Redis during reconciliation.")
            await cache_service.set_key(CRAWL_RUNNING_COUNT_KEY, 0)
            return

        # Use a pipeline to fetch all jobs at once for performance
        pipe = cache_service.redis_client.pipeline()
        for key in all_job_keys:
            pipe.get(key)

        all_jobs_raw = await pipe.execute()
        auto_stash_pool = []  # collected during scan; dispatched after the loop (auto-stash P2)
        archived_candidates = []  # status='archived' jobs — leftover storage/ reclean sweep
        finished_candidates = []  # status='finished' jobs — archived-status repair pass
        active_prev_ids = set()  # previous_crawl_id of in-flight jobs (update-restore guard)

        for i, job_raw in enumerate(all_jobs_raw):
            if not job_raw: continue

            try:
                job_data = json.loads(job_raw)
                crawl_id = job_data.get("crawl_id")
                status = job_data.get("status")

                if status in ("starting", "running", "restarting_oom", "stopping") \
                        and job_data.get("previous_crawl_id"):
                    active_prev_ids.add(job_data["previous_crawl_id"])

                if status == "archived":
                    archived_candidates.append(job_data)

                if status == "finished":
                    finished_candidates.append(job_data)

                if settings.AUTO_STASH_ENABLED and \
                        status in ("finished", "failed", "stopped") and not job_data.get("stashed_at"):
                    auto_stash_pool.append(job_data)

                if settings.AUTO_STASH_ENABLED and job_data.get("stashed_at"):
                    self._requeue_stash_orphan(crawl_id)

                if status in ("running", "restarting_oom", "stopping"):
                    # Marker check (NEW): Redis may show non-terminal status
                    # while the on-disk completion marker indicates the crawl
                    # already ended (state drift from missed write or replica
                    # race — observed on crawl 6244 where success path wrote
                    # marker + status='finished' but Redis status remained
                    # 'running' 6 minutes later when reconciler fired).
                    #
                    # Trust marker as ground truth; skip the failure webhook
                    # (already sent at original finalize) and reconcile Redis
                    # state. Counter decrement + lock release still required —
                    # those resources were held by the stale running entry.
                    storage_path = job_data.get("storage_path", "")
                    marker = await self._load_completion_marker_or_none(storage_path)
                    if marker:
                        marker_status = marker["final_status"]
                        logger.info(
                            f"Job '{crawl_id}' has completion marker "
                            f"(final_status='{marker_status}') but Redis status "
                            f"is '{status}'. Reconciling from marker; webhook skipped."
                        )
                        # Release global slot (was held by stale running entry).
                        await cache_service.safe_decrement_key(CRAWL_RUNNING_COUNT_KEY)
                        # Release distributed lock if still held.
                        await cache_service.delete_key(f"{CRAWL_LOCK_PREFIX}{crawl_id}")
                        # Reconcile Redis state from marker.
                        job_data["status"] = marker_status
                        if "last_heartbeat" in job_data:
                            del job_data["last_heartbeat"]
                        # F8: terminal blob — persist final counters + terminal
                        # stamps (fail-open; finished_at only if absent), same
                        # contract as the finalize and F2-B heal paths.
                        self._persist_final_counters(job_data)
                        self._stamp_terminal_fields(job_data)
                        await cache_service.set_json(all_job_keys[i], job_data)
                        await self._publish_update(crawl_id, marker_status)
                        # Skip remaining stale-detection logic for this job.
                        continue

                    # Check for staleness — applies to both running and restarting_oom jobs.
                    # A restarting_oom job holds a concurrency slot but may be orphaned
                    # if the replica that owned it crashed without cleanup.
                    last_heartbeat_str = job_data.get("last_heartbeat")
                    start_time_str = job_data.get("start_time")

                    last_activity_time = None
                    if last_heartbeat_str:
                        last_activity_time = _parse_iso_naive_utc(str(last_heartbeat_str))
                    elif start_time_str:
                        last_activity_time = _parse_iso_naive_utc(str(start_time_str))

                    # --- Ownership-aware stale detection ---
                    job_replica_id = job_data.get("replica_id")
                    my_replica_id = os.uname().nodename
                    is_local_job = (job_replica_id == my_replica_id) if job_replica_id else False

                    # Determine threshold based on ownership
                    if is_local_job:
                        stale_threshold = settings.STALE_JOB_THRESHOLD_LOCAL
                    elif job_replica_id:
                        stale_threshold = settings.STALE_JOB_THRESHOLD_REMOTE
                    else:
                        # Legacy job (no replica_id) — backward compatible
                        stale_threshold = settings.STALE_JOB_THRESHOLD_LOCAL

                    is_stale = False
                    if last_activity_time:
                        time_since_activity = (datetime.utcnow() - last_activity_time).total_seconds()
                        if time_since_activity > stale_threshold:
                            is_stale = True
                    else:
                        is_stale = True

                    # Local process override: if our replica owns the live subprocess,
                    # skip stale detection — regardless of what Redis says about
                    # replica_id. Another replica may have overwritten our state with
                    # stale fields during a write race, but self.local_processes is
                    # the authoritative source for "is this process alive on this replica".
                    if is_stale and status != "stopping" and crawl_id in self.local_processes:
                        proc = self.local_processes[crawl_id]
                        if proc.returncode is None:
                            logger.info(
                                f"Job '{crawl_id}' heartbeat is stale in Redis but local process "
                                f"is alive (PID {proc.pid}, replica_id in Redis: {job_replica_id}). "
                                f"Skipping stale detection."
                            )
                            is_stale = False

                    if is_stale:
                        # Branch based on status: stopping jobs are cleaned up silently,
                        # running/restarting_oom jobs are marked as failed with webhook.
                        is_stopping = (status == "stopping")
                        final_status = "stopped" if is_stopping else "failed"

                        # Crash-window heal (recovery-side twin of the shutdown
                        # guard in _cleanup_running_job): the dead process may
                        # have COMPLETED its crawl before it crashed — the
                        # fsync'd exit-reason sidecar plus a timestamp newer
                        # than this run's start_time proves it. Finalize
                        # finished instead of sending a false failure to the
                        # BO. Scoped to the non-stopping path only: a
                        # "stopping" job's own webhook was already sent by the
                        # stop request that put it in that state.
                        if not is_stopping and await self._exit_reason_completed_and_fresh(
                                job_data.get("storage_path", ""), job_data.get("start_time")):
                            logger.info(f"Stale job '{crawl_id}' had actually COMPLETED "
                                        f"(fresh exit-reason sidecar) — healing as finished.")
                            await self._finalize_completed_job(
                                crawl_id, all_job_keys[i], job_data,
                                healed_by="Stale-detected after crawl completion (service crash)")
                            asyncio.create_task(self._send_stop_webhook(job_data, "finished", shutdown=False))
                            stale_jobs_count += 1
                            continue

                        if is_stopping:
                            logger.info(f"Job '{crawl_id}' (status: stopping) is stale. Cleaning up as 'stopped' (stop webhook already sent).")
                        else:
                            time_info = f"{time_since_activity:.0f}s ago" if last_activity_time else "no time data"
                            ownership_info = f"local" if is_local_job else (f"remote (replica: {job_replica_id})" if job_replica_id else "legacy (no replica_id)")
                            logger.warning(f"Job '{crawl_id}' (status: {status}, {ownership_info}) is stale! Last activity: {time_info}. Marking as failed.")

                        # Fix 1: Release the global slot if this job was holding one.
                        # Without this, the counter drifts: job is marked failed but
                        # the slot stays reserved until the next reconciliation bulk reset.
                        if status in ("running", "restarting_oom", "stopping"):
                            await cache_service.safe_decrement_key(CRAWL_RUNNING_COUNT_KEY)
                            logger.info(f"Stale detection: released global slot for '{crawl_id}' (was '{status}').")

                        # Fix 2: Kill the subprocess if still alive. A stale job whose
                        # subprocess is still running is a zombie — it'll keep consuming
                        # resources and may eventually exit with OOM (code 3), triggering
                        # a ghost relaunch of an already-failed job. Mirrors force_finish_crawl.
                        if crawl_id in self.local_processes:
                            proc = self.local_processes[crawl_id]
                            if proc.returncode is None:
                                self._kill_process_group(proc.pid)
                                logger.info(f"Stale detection: killed process for '{crawl_id}' (PID {proc.pid}).")

                        job_data["status"] = final_status
                        job_data["shutdown_reason"] = "Stop cleanup (stale)" if is_stopping else "Stale job detected (missing heartbeat)"
                        if not is_stopping:
                            job_data["failure_cause"] = "stale_detected"
                        if "last_heartbeat" in job_data:
                            del job_data["last_heartbeat"]

                        # Write completion marker
                        storage_path = job_data.get("storage_path", "")
                        if storage_path and os.path.isdir(storage_path):
                            marker_path = os.path.join(storage_path, '_completion_marker.json')
                            try:
                                async with aiofiles.open(marker_path, 'w') as f:
                                    await f.write(json.dumps({
                                        "final_status": final_status, "exit_code": 0 if is_stopping else -1,
                                        "end_timestamp": datetime.utcnow().isoformat(),
                                        "reason": "stop_cleanup" if is_stopping else "stale_heartbeat"
                                    }, indent=2))
                            except Exception as marker_err:
                                logger.warning(f"Could not write completion marker for stale job '{crawl_id}': {marker_err}")

                        # Release distributed lock and update state document.
                        # Generate request_id before set_json so the UUID is persisted
                        # in the same Redis write. PHP dedupes against any prior attempt
                        # (e.g., from the shutdown path on the dying replica).
                        reconcile_request_id = None
                        if not is_stopping and job_data.get("failure_callback_url"):
                            reconcile_request_id = self._get_or_create_failure_request_id(job_data)

                        await cache_service.delete_key(f"{CRAWL_LOCK_PREFIX}{crawl_id}")
                        self._stamp_terminal_fields(job_data)
                        await cache_service.set_json(all_job_keys[i], job_data)
                        await self._publish_update(crawl_id, final_status)

                        # Only send failure webhook for non-stopping jobs.
                        # Use the persisted request_id so PHP dedupes against any prior
                        # attempt (e.g., from the shutdown path on the dying replica).
                        if reconcile_request_id:
                            asyncio.create_task(self._send_failure_webhook(
                                str(job_data["failure_callback_url"]),
                                crawl_id,
                                job_data.get("domain", "unknown"),
                                -1,
                                job_data.get("crawl_mode", "standard"),
                                request_id=reconcile_request_id,
                                failure_cause="stale_detected",
                                run_id=job_data.get("run_id"),
                            ))

                        stale_jobs_count += 1
                    else:
                        # Truly running
                        true_running_count += 1

                elif status in ("failed", "finished"):
                    # Terminal state keys are safe to keep (lock is separate).
                    # Clean up any orphaned lock keys that may have survived a crash.
                    lock_key = f"{CRAWL_LOCK_PREFIX}{crawl_id}"
                    if await cache_service.redis_client.exists(lock_key):
                        await cache_service.delete_key(lock_key)
                        logger.info(f"Reconciliation: cleaned up orphaned lock for terminal job '{crawl_id}'.")

            except (json.JSONDecodeError, TypeError, ValueError) as e:
                logger.error(f"Error processing job data during reconciliation: {e}")
                continue

        # --- Auto-stash sweep (spec 2026-06-01). Dispatch as background tasks so a
        # multi-GB tar never holds the reconcile leader lock. Each stash_crawl takes
        # its own stash_lock (idempotent; 409 = no-op). ---
        if settings.AUTO_STASH_ENABLED and auto_stash_pool:
            now_dt = datetime.utcnow()
            # Exclude crawls already being stashed by this leader so a slow tar
            # doesn't consume STASH_MAX_PER_SWEEP slots across ticks, and the
            # previous crawl of an in-flight update (A549 — disk_pressure too).
            available = self._stash_sweep_available(auto_stash_pool, active_prev_ids)
            for job_data, reason in self._select_stash_candidates(available, now_dt):
                self._auto_stash_inflight.add(job_data.get("crawl_id"))
                asyncio.create_task(self._auto_stash_one(job_data, reason))

        # --- Archived-leftover reclean. archive_crawl marks 'archived' BEFORE
        # its local cleanup and a cleanup failure is only warned, never retried
        # (/archive itself 409s on archived). Other producers of multi-GB
        # storage/ trees under archived crawls: the idempotent-retry and
        # GCS-fallback branches (mark archived with NO cleanup), GET /html
        # re-extracting the full tar, update-mode _restore_archived_crawl when
        # the update never finalizes. This sweep is the retry. ---
        # One read per tick, shared by the repair pass and the reclean. Skipped
        # when neither consumer will use it, so a tick with nothing to do costs
        # no file I/O and logs no warning.
        verified_ids = (self._load_reclean_allowlist()
                        if ((settings.ARCHIVED_RECLEAN_ENABLED and archived_candidates)
                            or (settings.ARCHIVED_STATUS_REPAIR_ENABLED and finished_candidates))
                        else None)

        # Repair BEFORE the reclean: a crawl whose status is corrected here is
        # appended to archived_candidates and cleaned in this same tick.
        if settings.ARCHIVED_STATUS_REPAIR_ENABLED and finished_candidates:
            await self._repair_archived_status(
                finished_candidates, verified_ids, archived_candidates)

        if settings.ARCHIVED_RECLEAN_ENABLED and archived_candidates:
            await self._reclean_archived_leftovers(
                archived_candidates, active_prev_ids, verified_ids)

        # Correct the global counter
        counter_value_raw = await cache_service.get_key(CRAWL_RUNNING_COUNT_KEY)
        try:
            counter_value = int(counter_value_raw) if counter_value_raw else 0
        except (ValueError, TypeError):
            counter_value = 0

        if true_running_count != counter_value:
            logger.warning(
                f"Running jobs counter drifted. "
                f"Counter value: {counter_value}, Actual running jobs: {true_running_count}. "
                f"Resetting counter."
            )
            await cache_service.set_key(CRAWL_RUNNING_COUNT_KEY, true_running_count)
        else:
            logger.info(f"Reconciliation complete. Running: {true_running_count}, Stale/Fixed: {stale_jobs_count}")

        # --- Webhook dead-letter drain (leader only, bounded per tick) ---
        # Shutdown-path webhooks are single-attempt; failures land in
        # FAILED_CALLBACKS_KEY (Fix A). Replay a bounded batch each tick —
        # request_id in the stored params lets PHP dedupe replays.
        try:
            await self._drain_failed_callbacks()
        except Exception as e:
            logger.warning(f"Dead-letter drain failed this tick: {e}")

    async def _drain_failed_callbacks(self) -> int:
        """Replays a bounded batch of the webhook dead-letter queue (FAILED_CALLBACKS_KEY).

        Called once per reconcile tick, leader-only (inside _reconcile_locked's
        lock), so no multi-replica double-send — request_id dedupe on the PHP
        side is the backstop anyway. Replays fire-and-forget via
        _send_webhook_with_retry, which re-enqueues on exhaustion, so a failed
        replay cycles back instead of being lost.

        Returns the number of entries replayed (scheduled, not necessarily
        delivered) this tick.

        ponytail: LPOP+resend N per tick; dedicated worker only if backlog grows.
        """
        replayed = 0
        for _ in range(WEBHOOK_DEADLETTER_DRAIN_PER_TICK):
            raw = await cache_service.redis_client.lpop(FAILED_CALLBACKS_KEY)
            if raw is None:
                break
            try:
                entry = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                logger.warning(f"Dead-letter drain: dropping unparseable entry: {raw[:200]}")
                continue
            logger.info(f"Dead-letter drain: replaying {entry.get('webhook_type')} webhook "
                        f"for crawl '{entry.get('crawl_id')}'.")
            asyncio.create_task(self._send_webhook_with_retry(
                entry["url"], entry["params"], entry["crawl_id"], entry["webhook_type"]))
            replayed += 1
        return replayed

    async def _archive_lock_held(self, crawl_id: str) -> bool:
        """True when archive_lock:{crawl_id} OR stash_lock:{crawl_id} is held.

        Fail-closed: an unknown lock state returns True. archive_crawl writes
        _status_snapshot.json at :2563 but only marks the blob at :2618, after a
        tar that can run for minutes — during that window conditions 1-5 hold by
        construction, and repairing would strand the crawl as 'archived' if the
        tar then fails (:2635).

        stash_crawl races the same way but under stash_lock: the auto-stash
        sweep dispatches it via asyncio.create_task a few lines before the
        repair pass runs in the same _reconcile_locked tick, it re-validates
        'finished' after taking the lock, and only writes stashed_at AFTER the
        tar — so the repair's own fresh re-read (_repair_archived_status) would
        still see 'finished' during that window too. Redis EXISTS is variadic
        and returns a count, so checking both costs the same one round trip.
        """
        try:
            if cache_service.redis_client is None:
                return True
            return bool(await cache_service.redis_client.exists(
                f"archive_lock:{crawl_id}", f"stash_lock:{crawl_id}"))
        except Exception as e:
            logger.warning(
                f"status-repair: archive_lock/stash_lock probe failed for '{crawl_id}' "
                f"({e}) — treating as held.")
            return True

    async def _repair_archived_status(self, finished_candidates: list,
                                      verified: Optional[set],
                                      archived_candidates: list) -> int:
        """Flips 'finished' blobs whose tar is listed in GCS back to 'archived'.

        Called once per reconcile tick, leader-only, immediately before
        _reclean_archived_leftovers so a repaired crawl is recleanable in the same
        tick. Deletion is not this method's business — it only corrects a status
        the disk cannot express (the completion marker carries
        finished/failed/stopped, never 'archived').

        Requires BOTH the flag and the GCS-verified allowlist. No list => nothing
        (fail-closed), same property as the reclean.

        Never raises (reconcile-loop protection). Returns the count repaired.

        Spec: docs/superpowers/specs/2026-08-07-archived-status-repair-design.md
        """
        if not settings.ARCHIVED_STATUS_REPAIR_ENABLED:
            return 0
        if verified is None:
            return 0
        repaired = 0
        for job_data in finished_candidates:
            if repaired >= settings.ARCHIVED_STATUS_REPAIR_MAX_PER_TICK:
                break
            crawl_id = job_data.get("crawl_id")
            try:
                if not crawl_id:
                    continue
                # Cheap pre-check before the stat block: conditions 1-3 are free
                # (status is already 'finished' by construction of
                # finished_candidates, stashed_at is a dict lookup) and reject
                # nearly all candidates (spec: ~1058/1940 sampled finished blobs
                # are stashed; most of the remainder aren't GCS-verified). Two
                # os.stat calls per candidate is real I/O — skip it for anything
                # classify() would reject on condition 3 alone anyway.
                if str(crawl_id) not in verified:
                    continue
                storage_path = job_data.get("storage_path") or os.path.join(
                    settings.CRAWLER_STORAGE_PATH, str(crawl_id))
                try:
                    snapshot_mtime = _mtime_or_none(
                        os.path.join(storage_path, '_status_snapshot.json'))
                    log_mtime = _mtime_or_none(os.path.join(storage_path, 'crawler.log'))
                except OSError as e:
                    logger.warning(
                        f"status-repair: cannot stat sidecars of '{crawl_id}' "
                        f"({e}) — skipping, not rejecting.")
                    continue
                snapshot_age_seconds = (
                    None if snapshot_mtime is None else time.time() - snapshot_mtime)

                if archived_status_repair.classify(
                    crawl_id=crawl_id,
                    status=job_data.get("status"),
                    stashed_at=job_data.get("stashed_at"),
                    verified_ids=verified,
                    snapshot_mtime=snapshot_mtime,
                    log_mtime=log_mtime,
                    snapshot_age_seconds=snapshot_age_seconds,
                    min_snapshot_age_seconds=settings.ARCHIVED_RECLEAN_MIN_AGE_SECONDS,
                ) is not None:
                    continue

                if await self._archive_lock_held(crawl_id):
                    logger.info(
                        f"status-repair: '{crawl_id}' skipped — archive in progress.")
                    continue

                # The predicate judged a snapshot taken at scan time, possibly
                # thousands of blobs ago; only the mtimes were read live. Re-read
                # the two mutable fields it relied on, so a crawl relaunched since
                # the scan is not flipped out from under its own running process.
                fresh = await cache_service.get_json(f"{CRAWL_JOB_PREFIX}{crawl_id}")
                if not fresh or fresh.get("status") != "finished" or fresh.get("stashed_at"):
                    continue

                await self._mark_as_archived(crawl_id)
                logger.info(
                    f"ARCHIVED_STATUS_REPAIR crawl_id={crawl_id} finished->archived")
                # Mirror the write locally so the reclean, which runs next on this
                # same list, sees an 'archived' job.
                job_data["status"] = "archived"
                archived_candidates.append(job_data)
                # _mark_as_archived's write swallows Redis errors while connected
                # (cache_service.py), so a silently-failed write still lands here
                # as a "repair" — this count is optimistic. Not restructured: the
                # reclean requires status=='archived' AND GCS verification, so a
                # phantom repair self-heals next tick (re-read sees 'finished'
                # again) without ever authorizing a bad deletion.
                repaired += 1
            except Exception as e:
                logger.warning(f"status-repair failed for '{crawl_id}': {e}")
        return repaired

    async def _reclean_archived_leftovers(self, jobs: list, active_prev_ids: set,
                                          verified: Optional[set]) -> int:
        """Re-cleans leftover storage/ subtrees under status='archived' crawls.

        Called once per reconcile tick, leader-only. Deletion requires BOTH
        Redis status='archived' AND presence in the host-generated
        GCS-verified allowlist (ARCHIVED_RECLEAN_VERIFIED_LIST, written by
        tools/verify_archives_in_gcs.sh and loaded once per tick by
        _reconcile_locked, which passes it in). The list is the safety property —
        the tar is proven present in gs://bucket/crawls/ with a plausible
        size. Redis alone is NOT trusted: the upload daemon uploads AFTER the
        status flips, dead-letters exist, and blobs get recreated; the
        container itself has no GCS access. No list => no deletion at all
        (fail-closed).

        Also skips crawls restored by an in-flight update (their id is in
        active_prev_ids — cleaning would yank the previous dataset out from
        under the running crawl) and subtrees younger than
        ARCHIVED_RECLEAN_MIN_AGE_SECONDS (a fresh /html extraction must stay
        browsable). Caps ARCHIVED_RECLEAN_MAX_PER_TICK actioned per tick to
        bound rmtree I/O.

        Deliberately OUT of scope: stashed_at leftovers — an interrupted
        unstash may have already deleted the GCS stash tar, so re-cleaning
        those risks data loss; the remediation is a manual unstash/stash
        round-trip.

        Never raises (reconcile-loop protection). Returns the count actioned.
        """
        if not settings.ARCHIVED_RECLEAN_ENABLED:
            return 0
        if verified is None:
            return 0  # fail-closed: no verified-in-GCS list -> no deletion at all
        recleaned = 0
        skipped_tree_newer = 0
        skipped_no_snapshot = 0
        for job_data in jobs:
            if recleaned >= settings.ARCHIVED_RECLEAN_MAX_PER_TICK:
                break
            try:
                crawl_id = job_data.get("crawl_id")
                storage_path = job_data.get("storage_path") or os.path.join(
                    settings.CRAWLER_STORAGE_PATH, str(crawl_id))
                subtree = os.path.join(storage_path, "storage")
                if not os.path.isdir(subtree):
                    continue
                if str(crawl_id) not in verified:
                    continue  # not GCS-verified — silent skip (candidates may number thousands)
                if crawl_id in active_prev_ids:
                    logger.info(
                        f"Archived-leftover reclean: skipping '{crawl_id}' — an "
                        f"in-flight update crawl restored it as previous_crawl_id.")
                    continue
                # Freshness: the allowlist attests that a tar EXISTS in GCS, not
                # that it is newer than this tree. archive_crawl marks 'archived'
                # without re-tarring in two branches (local-tar reuse :2570-2578,
                # GCS fallback :2583-2594), and a relaunch reuses the same crawl
                # id — so an OLD tar can authorise deleting a NEW dataset that
                # exists nowhere else. _status_snapshot.json is written only on the
                # real archiving path (:2627), which both branches return before
                # reaching, so its mtime is the age of the attested tar. Checked
                # BEFORE the age gate on purpose: we want the summary to count
                # every dangerous case, including those the age gate would save.
                try:
                    snapshot_mtime = _mtime_or_none(
                        os.path.join(storage_path, '_status_snapshot.json'))
                    log_mtime = _mtime_or_none(os.path.join(storage_path, 'crawler.log'))
                except OSError as e:
                    logger.warning(
                        f"reclean: cannot stat sidecars of '{crawl_id}' ({e}) "
                        f"— skipping, not deleting.")
                    continue
                verdict = archived_status_repair.archive_freshness_verdict(
                    log_mtime=log_mtime, snapshot_mtime=snapshot_mtime)
                if verdict is not None:
                    if verdict == archived_status_repair.NO_SNAPSHOT:
                        skipped_no_snapshot += 1
                    else:
                        skipped_tree_newer += 1
                    continue
                try:
                    age_seconds = time.time() - os.stat(subtree).st_mtime
                except OSError:
                    continue
                if age_seconds < settings.ARCHIVED_RECLEAN_MIN_AGE_SECONDS:
                    continue
                logger.info(f"ARCHIVED_LEFTOVER_RECLEAN crawl_id={crawl_id} path={subtree}")
                try:
                    await anyio.to_thread.run_sync(self._cleanup_local_data, storage_path)
                except Exception as e:
                    logger.warning(f"reclean partial for {crawl_id}: {e}")
                recleaned += 1
            except Exception as e:
                logger.warning(
                    f"Archived-leftover reclean failed for '{job_data.get('crawl_id')}': {e}")
        if recleaned or skipped_tree_newer or skipped_no_snapshot:
            logger.info(
                f"ARCHIVED_LEFTOVER_RECLEAN_SUMMARY actioned={recleaned} "
                f"skipped_tree_newer={skipped_tree_newer} "
                f"skipped_no_snapshot={skipped_no_snapshot}")
        return recleaned

    def _is_archive_gcs_verified(self, crawl_id: str) -> bool:
        """Is this crawl's tar listed in the GCS-verified allowlist?

        FAIL-CLOSED, and that is the whole point: a missing allowlist file yields None and
        this returns False, so behaviour stays byte-identical on any install without one.
        Waiting one more update attempt costs minutes; being wrong would launch an update
        against a reference crawl whose data cannot be produced.

        An EMPTY allowlist is NOT the same as a missing one: "the file exists and lists
        nothing" is a valid state that must reject, not raise. Both land on False here, but
        the distinction matters to _load_reclean_allowlist's own contract (Optional[set]).

        Ids are compared as strings: the allowlist is read from a text file, while a
        crawl_id reaching this method may be an int on legacy paths.
        """
        verified = self._load_reclean_allowlist()
        if not verified:
            return False
        return str(crawl_id) in verified

    def _load_reclean_allowlist(self) -> Optional[set]:
        """Reads the host-generated GCS-verified crawl-id allowlist.

        One id per line; blank lines and '#' comments ignored. Returns None
        when the file is missing, unreadable or empty — callers must then
        delete nothing (fail-closed).
        """
        path = settings.ARCHIVED_RECLEAN_VERIFIED_LIST
        try:
            with open(path, "r", encoding="utf-8") as f:
                ids = {line.strip() for line in f
                       if line.strip() and not line.lstrip().startswith("#")}
        except OSError:
            ids = set()
        if not ids:
            logger.warning(
                f"GCS-verified list '{path}' missing/empty — archived-leftover "
                f"reclean AND archived-status repair are both disabled "
                f"(fail-closed). Generate it host-side with "
                f"tools/verify_archives_in_gcs.sh")
            return None
        return ids

    async def cleanup_archives(self, max_age_hours: int, delete_all: bool = False) -> Tuple[int, int, int]:
        """
        Deletes archive files that are older than `max_age_hours`.
        If `delete_all` is True, ignores age and deletes EVERYTHING.
        """
        archives_dir = os.path.join(settings.CRAWLER_STORAGE_PATH, "archives")
        if not os.path.exists(archives_dir):
            return 0, 0, 0

        logger.info(f"Starting archive cleanup. Max age: {max_age_hours}h. Delete all: {delete_all}")
        
        def _cleanup_sync():
            deleted_count = 0
            retained_count = 0
            errors = 0
            now = datetime.now().timestamp()
            
            # If delete_all is True, we set max_age_seconds to -1 so that (age > -1) is always True
            # (since age is always >= 0)
            max_age_seconds = -1 if delete_all else (max_age_hours * 3600)
            
            
            try:
                for filename in os.listdir(archives_dir):
                    file_path = os.path.join(archives_dir, filename)
                    if not os.path.isfile(file_path): continue
                        
                    # Calculate age
                    try:
                        mtime = os.path.getmtime(file_path)
                        age = now - mtime
                        
                        if age > max_age_seconds:
                            os.remove(file_path)
                            deleted_count += 1
                        else:
                            retained_count += 1
                    except Exception as e:
                        logger.warning(f"Failed to process/delete archive '{filename}': {e}")
                        errors += 1
                        
            except Exception as e:
                logger.error(f"Error listing archives directory during cleanup: {e}")
                errors += 1

            # Also clean up stale GCS download artifacts (both archive + stash flows)
            for dir_path, file_suffixes in [
                (settings.DOWNLOAD_RESULTS_PATH, ('.tar.gz', '.done', '.error')),
                (settings.DOWNLOAD_REQUESTS_PATH, ('.request',)),
                # Stash flow markers (2-phase commit) — daemon-owned /app/stash NOT cleaned here
                (settings.STASH_DOWNLOAD_RESULTS_PATH, ('.tar.gz', '.done', '.error', '.unstash-confirmed', '.unstash-cleanup-done')),
                (settings.STASH_DOWNLOAD_REQUESTS_PATH, ('.request',)),
            ]:
                if not os.path.exists(dir_path):
                    continue
                try:
                    for filename in os.listdir(dir_path):
                        file_path = os.path.join(dir_path, filename)
                        if not os.path.isfile(file_path):
                            continue
                        try:
                            mtime = os.path.getmtime(file_path)
                            age = now - mtime
                            if age > max_age_seconds:
                                os.remove(file_path)
                                deleted_count += 1
                        except Exception as e:
                            logger.warning(f"Failed to clean up '{filename}': {e}")
                            errors += 1
                except Exception as e:
                    logger.error(f"Error listing directory '{dir_path}': {e}")
                    errors += 1

            return deleted_count, retained_count, errors

        # Run in thread
        try:
            deleted, retained, errors = await anyio.to_thread.run_sync(_cleanup_sync)
            logger.info(f"Archive cleanup complete. Deleted: {deleted}, Retained: {retained}, Errors: {errors}")
            return deleted, retained, errors
        except Exception as e:
            logger.error(f"Failed to execute archive cleanup: {e}")
            return 0, 0, 1

crawler_manager = CrawlerManager()
