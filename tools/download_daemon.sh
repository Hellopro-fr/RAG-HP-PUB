#!/bin/bash

# Download Daemon — Downloads archived crawl data from Google Cloud Storage
# Mirrors the upload_daemon.sh pattern: polls a shared volume for .request files,
# downloads the corresponding archive from GCS, and signals completion.
#
# Usage:
#   ./tools/download_daemon.sh
#
# Environment variables:
#   GCS_BUCKET_NAME          (required)  Source bucket.
#   DOWNLOAD_REQUESTS_PATH   (optional)  Host dir polled for .request markers
#                                        (default: apps-microservices/crawler-service/crawler_download_requests).
#                                        Must match the crawler-service host bind source for
#                                        compose target /app/download_requests; same env var name
#                                        as Python (app/core/config.py) for cross-layer parity.
#   DOWNLOAD_RESULTS_PATH    (optional)  Host dir where downloaded archives + .done/.error
#                                        markers are written (default:
#                                        apps-microservices/crawler-service/crawler_download_results).
#                                        Same parity rules as DOWNLOAD_REQUESTS_PATH.
#   DOWNLOAD_GCS_PREFIX      (optional)  GCS path prefix under the bucket (default: crawls).
#                                        Set to "stash" for the stash/unstash flow.
#   DELETE_AFTER_DOWNLOAD    (optional)  Enable 2-phase commit GCS cleanup (default: false).
#                                        When true, daemon scans for {id}.unstash-confirmed,
#                                        deletes the GCS source, and writes {id}.unstash-cleanup-done.
#
# Flow (archive download, DELETE_AFTER_DOWNLOAD=false):
#   1. Service writes {crawl_id}.request to the requests directory
#   2. This daemon picks it up, downloads gs://{bucket}/{prefix}/{crawl_id}.tar.gz
#   3. Places the archive in the results directory + writes {crawl_id}.done
#   4. Service detects .done, streams the file to the client, then cleans up
#
# Flow (stash unstash, DELETE_AFTER_DOWNLOAD=true):
#   Steps 1-4 above, then:
#   5. Service extracts tar successfully, writes {crawl_id}.unstash-confirmed
#   6. Daemon detects .unstash-confirmed, deletes GCS source, writes .unstash-cleanup-done
#   7. Service polls .unstash-cleanup-done to clear Redis stash flag

# Configuration
DEFAULT_REQUESTS_DIR="$(dirname "$0")/../apps-microservices/crawler-service/crawler_download_requests"
REQUESTS_DIR="${DOWNLOAD_REQUESTS_PATH:-$DEFAULT_REQUESTS_DIR}"

DEFAULT_RESULTS_DIR="$(dirname "$0")/../apps-microservices/crawler-service/crawler_download_results"
RESULTS_DIR="${DOWNLOAD_RESULTS_PATH:-$DEFAULT_RESULTS_DIR}"
DOWNLOAD_GCS_PREFIX="${DOWNLOAD_GCS_PREFIX:-crawls}"
DELETE_AFTER_DOWNLOAD="${DELETE_AFTER_DOWNLOAD:-false}"

# Load .env from parent directory
ENV_FILE="$(dirname "$0")/../.env"
if [ -f "$ENV_FILE" ]; then
    set -a
    source "$ENV_FILE"
    set +a
fi

if [ -z "$GCS_BUCKET_NAME" ]; then
    echo "ERROR: GCS_BUCKET_NAME is not set. Please check your .env file."
    exit 1
fi

BUCKET_NAME="$GCS_BUCKET_NAME"
CHECK_INTERVAL=5 # Seconds (faster than upload daemon since the user is waiting)

# Ensure directories exist
mkdir -p "$REQUESTS_DIR" "$RESULTS_DIR"

# Move-flow configuration (Phase 3: GCS-side stash -> crawls move)
MOVE_REQUESTS_PATH="${MOVE_REQUESTS_PATH:-$(dirname "$0")/../apps-microservices/crawler-service/crawler_move_requests}"
MOVE_RESULTS_PATH="${MOVE_RESULTS_PATH:-$(dirname "$0")/../apps-microservices/crawler-service/crawler_move_results}"
MOVE_SOURCE_PREFIX="${MOVE_SOURCE_PREFIX:-stash}"
MOVE_TARGET_PREFIX="${MOVE_TARGET_PREFIX:-crawls}"
ENABLE_MOVE="${ENABLE_MOVE:-false}"
mkdir -p "$MOVE_REQUESTS_PATH" "$MOVE_RESULTS_PATH" 2>/dev/null || true

process_move_requests() {
    # Scan MOVE_REQUESTS_PATH for {id}.move-request; gcloud storage mv stash/->crawls/.
    find "$MOVE_REQUESTS_PATH" -maxdepth 1 -name "*.move-request" -print0 | while IFS= read -r -d '' move_file; do
        crawl_id=$(basename "$move_file" .move-request)
        src="gs://$GCS_BUCKET_NAME/$MOVE_SOURCE_PREFIX/$crawl_id.tar.gz"
        dst="gs://$GCS_BUCKET_NAME/$MOVE_TARGET_PREFIX/$crawl_id.tar.gz"
        done_marker="$MOVE_RESULTS_PATH/$crawl_id.move-done"
        error_marker="$MOVE_RESULTS_PATH/$crawl_id.move-error"
        echo "[$(date)] Move request: $crawl_id ($src -> $dst)"
        if gcloud storage mv "$src" "$dst"; then
            touch "$done_marker"; rm -f "$move_file"
        elif gcloud storage ls "$dst" >/dev/null 2>&1; then
            # Idempotent: target already present = move effectively done. (A failed
            # mv that left a copy at the source is harmless leaked junk the audit
            # cleans; target-present is the authoritative success signal.)
            echo "Already moved (target present): $crawl_id"
            touch "$done_marker"; rm -f "$move_file"
        elif ! gcloud storage ls "$src" >/dev/null 2>&1; then
            # mv failed, target absent, AND source absent: the stash tar is most
            # likely still being uploaded by the upload daemon (auto-stash sets
            # stashed_at optimistically before the upload lands). Treat as
            # TRANSIENT — leave the request so the next poll retries; do NOT write
            # .move-error (which would surface a spurious failure to the caller).
            echo "Source not yet in GCS for $crawl_id (upload in flight?); leaving request for retry"
        else
            # Genuine failure (source present, move still failed). Write the error
            # marker FIRST and only consume the request once it's durably written —
            # if the results volume is unwritable, leave the request so the next
            # poll retries instead of losing the failure signal.
            if echo "ERROR: move failed for $crawl_id at $(date)" > "$error_marker" 2>/dev/null && [ -s "$error_marker" ]; then
                rm -f "$move_file"
            else
                echo "WARNING: could not write move-error marker for $crawl_id; leaving request for retry"
            fi
        fi
    done
}

# A780 U3c, puis C2 (T51) : ligne du marqueur .error après un `gcloud storage cp` en échec,
# classée sur le stderr de CE cp, sans autre appel gcloud. « matched no objects » (texte du
# SDK, capturé sur la VM par T50) => préfixe NOT_FOUND:, lu par crawler_manager.py
# (GCS_OBJECT_MISSING_PREFIX) : un tar de run absent rend 404 run_inconnu au lieu de 502.
# Tout autre échec (droits, réseau, stderr vide) : ligne d'avant, inchangée.
download_error_line() {
    local source_url="$1"
    local cp_stderr="$2"
    case "$cp_stderr" in
        *"matched no objects"*)
            echo "NOT_FOUND: $source_url is absent from GCS at $(date)"
            ;;
        *)
            echo "Download failed from $source_url at $(date)"
            ;;
    esac
}

# A780 C1 (T51) : traite UNE requête de téléchargement. Le marqueur .error n'existe jamais
# vide : sa ligne est calculée d'abord, écrite dans .error.tmp, puis renommée (le service lit
# le chemin exact {crawl_id}.error ; .error.tmp ne lui correspond pas). Le stderr du cp est
# recopié sur le stderr du démon (log de la session screen).
process_download_request() {
    local request_file="$1"
    local crawl_id source_url target_path done_marker error_marker cp_err_file line
    crawl_id=$(basename "$request_file" .request)
    echo "[$(date)] Download request received: $crawl_id"

    source_url="gs://$BUCKET_NAME/$DOWNLOAD_GCS_PREFIX/$crawl_id.tar.gz"
    target_path="$RESULTS_DIR/$crawl_id.tar.gz"
    done_marker="$RESULTS_DIR/$crawl_id.done"
    error_marker="$RESULTS_DIR/$crawl_id.error"
    cp_err_file=$(mktemp)

    echo "Downloading $source_url ..."
    if gcloud storage cp "$source_url" "$target_path" 2>"$cp_err_file"; then
        cat "$cp_err_file" >&2
        echo "Download successful: $target_path"

        # Signal completion
        touch "$done_marker"
        rm "$request_file"
        echo "Ready for pickup: $crawl_id"
    else
        cat "$cp_err_file" >&2
        echo "ERROR: Download failed for $crawl_id."

        # Write error marker so the service doesn't wait forever
        line=$(download_error_line "$source_url" "$(cat "$cp_err_file")")
        printf '%s\n' "$line" > "$error_marker.tmp" && mv -f "$error_marker.tmp" "$error_marker"
        rm "$request_file"
    fi
    rm -f "$cp_err_file"
}

# Test hook: source the script with --source-functions-only to import functions
# without entering the daemon loop.
if [ "${1:-}" = "--source-functions-only" ]; then
    return 0 2>/dev/null || exit 0
fi

# inotify fast path (optional). When inotify-tools is installed, the wait between
# scan cycles wakes early on filesystem activity in the watched dir(s) — a
# .request / .unstash-confirmed / .move-request is handled in well under a second
# instead of up to CHECK_INTERVAL later (this latency sits inside the gateway's
# 180s budget on /results and /archive). The periodic full scan is KEPT as the
# safety net (events missed during a restart or mid-scan emit no signal). Without
# inotifywait the behavior is byte-identical to before (plain sleep).
# NOTE: duplicated in upload_daemon.sh — keep in sync.
INOTIFY_AVAILABLE=false
if command -v inotifywait >/dev/null 2>&1; then
    INOTIFY_AVAILABLE=true
fi

# wait_next_cycle <timeout_seconds> <dir> [dir...] — sleep-with-early-wake.
wait_next_cycle() {
    local timeout="$1"; shift
    if [ "$INOTIFY_AVAILABLE" = "true" ]; then
        # Exit codes: 0 = event, 2 = timeout — the only healthy exits; both
        # proceed to the next scan. ANY other code (1 = missing dir / watch
        # limit exhausted, 127 = binary gone, ...) falls back to a plain sleep
        # for this cycle so a broken watch can never busy-loop the daemon.
        inotifywait -qq -t "$timeout" -e close_write -e moved_to -e create "$@" >/dev/null 2>&1
        local rc=$?
        if [ "$rc" -ne 0 ] && [ "$rc" -ne 2 ]; then
            sleep "$timeout"
        fi
    else
        sleep "$timeout"
    fi
}

echo "Starting Download Daemon..."
echo "Watching requests: $REQUESTS_DIR"
echo "Writing results:   $RESULTS_DIR"
echo "Source Bucket:      gs://$BUCKET_NAME/$DOWNLOAD_GCS_PREFIX/"
echo "Delete after dl:   $DELETE_AFTER_DOWNLOAD"
echo "Move enabled:       $ENABLE_MOVE"
echo "Poll interval:      ${CHECK_INTERVAL}s"

while true; do
    # Liveness signal read by crawler-service GET /admin/daemon-state.
    date -u +"%Y-%m-%dT%H:%M:%SZ" > "$REQUESTS_DIR/.daemon-heartbeat" 2>/dev/null || true

    find "$REQUESTS_DIR" -maxdepth 1 -name "*.request" -print0 | while IFS= read -r -d '' request_file; do
        process_download_request "$request_file"
    done

    # Phase 2 (2-phase commit): scan for service-written .unstash-confirmed markers
    # and delete the GCS source. Only active when DELETE_AFTER_DOWNLOAD=true.
    # Service writes {id}.unstash-confirmed after successful extract; daemon
    # responds by deleting the GCS object and writing {id}.unstash-cleanup-done.
    if [ "$DELETE_AFTER_DOWNLOAD" = "true" ]; then
        find "$RESULTS_DIR" -maxdepth 1 -name "*.unstash-confirmed" -print0 | while IFS= read -r -d '' confirm_file; do
            crawl_id=$(basename "$confirm_file" .unstash-confirmed)
            source_url="gs://$BUCKET_NAME/$DOWNLOAD_GCS_PREFIX/$crawl_id.tar.gz"
            cleanup_done="$RESULTS_DIR/$crawl_id.unstash-cleanup-done"

            echo "[$(date)] Extract confirmed for $crawl_id, deleting GCS source..."
            if gcloud storage rm "$source_url"; then
                echo "GCS source deleted: $source_url"
                touch "$cleanup_done"
                rm "$confirm_file"
            else
                echo "WARNING: gcloud storage rm failed for $source_url. Leaving .unstash-confirmed for retry on next poll."
                # Intentionally do NOT touch cleanup_done and do NOT remove confirm_file:
                # the service will time out and operator can investigate. Next daemon
                # poll cycle will retry the gcloud rm.
            fi
        done
    fi

    if [ "$ENABLE_MOVE" = "true" ]; then
        process_move_requests
    fi

    # Wait for next cycle. Early wake on: new .request (REQUESTS_DIR), service-written
    # .unstash-confirmed (RESULTS_DIR), new .move-request (MOVE_REQUESTS_PATH — dir is
    # mkdir -p'd at startup, watching it while ENABLE_MOVE=false is harmless).
    wait_next_cycle "$CHECK_INTERVAL" "$REQUESTS_DIR" "$RESULTS_DIR" "$MOVE_REQUESTS_PATH"
done
