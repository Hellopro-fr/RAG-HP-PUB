"""
Sync incremental Milvus -> Typesense.

Pour chaque appel :
  1. Upsert (insert/update) les produits BO de Milvus ajoutes ou mis a jour
     depuis `since` (champ date_ajout, cf app/utils/milvus_filters.py :
     date_maj est toujours vide). Couvre les NOUVEAUX et les MAJ.
  2. Supprime de Typesense les produits qui ne sont plus en Milvus
     (= orphelins, comparaison full ids), dans la limite de
     SYNC_MAX_ORPHAN_DELETE.

Seuls les produits `settings.MILVUS_SOURCE_FILTER` (BO) sont lus : les fiches
scrapees (SITEWEB) partagent les memes id_produit et ecraseraient les produits
BO dans Typesense.

Retourne stats pour monitoring.
"""
import json
import logging
import shutil
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any

import requests
from app.core.credentials import settings
from app.core.milvus_connector import milvus
from app.core.typesense_client import typesense_client
from app.services.ingestion_service import _row_to_doc, MILVUS_OUTPUT_FIELDS
from app.utils.milvus_filters import and_expr, recent_expr, shift_since

logger = logging.getLogger(__name__)


def _ts_url(path: str) -> str:
    proto = settings.TYPESENSE_PROTOCOL or "http"
    host = settings.TYPESENSE_HOST
    port = settings.TYPESENSE_PORT
    return f"{proto}://{host}:{port}{path}"


def _ts_headers() -> Dict[str, str]:
    return {
        "X-TYPESENSE-API-KEY": settings.TYPESENSE_API_KEY,
        "Content-Type": "application/json",
    }


def _ts_doc_count(collection: str) -> int:
    try:
        r = requests.get(_ts_url(f"/collections/{collection}"), headers=_ts_headers(), timeout=10)
        return r.json().get("num_documents", 0)
    except Exception:
        return 0


def _ts_flush_upsert(collection: str, jsonl_batch: List[str]) -> tuple[int, int]:
    if not jsonl_batch:
        return 0, 0
    body = "\n".join(jsonl_batch).encode("utf-8")
    url = _ts_url(f"/collections/{collection}/documents/import?action=upsert")
    try:
        r = requests.post(
            url,
            headers={
                "X-TYPESENSE-API-KEY": settings.TYPESENSE_API_KEY,
                "Content-Type": "text/plain; charset=utf-8",
            },
            data=body,
            timeout=300,
        )
        r.raise_for_status()
        text = r.text
    except Exception as e:
        logger.error(f"ts_flush_upsert error: {e}")
        return 0, len(jsonl_batch)
    ok = text.count('"success":true')
    err = text.count('"success":false')
    return ok, err


def _ts_export_ids(collection: str) -> set:
    """Export tous les `id` actuels dans Typesense."""
    url = _ts_url(f"/collections/{collection}/documents/export?include_fields=id")
    r = requests.get(
        url,
        headers={"X-TYPESENSE-API-KEY": settings.TYPESENSE_API_KEY},
        stream=True,
        timeout=600,
    )
    r.raise_for_status()
    ids = set()
    for line in r.iter_lines():
        if not line:
            continue
        try:
            d = json.loads(line.decode("utf-8"))
            if "id" in d:
                ids.add(d["id"])
        except Exception:
            continue
    return ids


def _ts_delete_ids(collection: str, doc_ids: List[str]) -> int:
    """Supprime ces documents Typesense par lots de 100 ; renvoie le nombre supprime."""
    deleted = 0
    url = _ts_url(f"/collections/{collection}/documents")
    for i in range(0, len(doc_ids), 100):
        batch = doc_ids[i:i + 100]
        filter_expr = f"id:= [{','.join(batch)}]"
        try:
            r = requests.delete(
                url,
                headers={"X-TYPESENSE-API-KEY": settings.TYPESENSE_API_KEY},
                params={"filter_by": filter_expr, "batch_size": "100"},
                timeout=60,
            )
            r.raise_for_status()
            deleted += r.json().get("num_deleted", 0)
        except Exception as e:
            logger.warning(f"delete batch err: {e}")
    return deleted


def _milvus_iter_doc_ids(expr: Optional[str]):
    """Parcourt Milvus et produit l'id document Typesense (id_produit_chunk) de chaque ligne."""
    col = milvus.get_collection(settings.MILVUS_COLLECTION)
    iterator = col.query_iterator(
        expr=expr,
        output_fields=["id_produit", "chunk_number"],
        batch_size=2000,
    )
    try:
        while True:
            try:
                batch = iterator.next()
            except StopIteration:
                break
            if not batch:
                break
            for row in batch:
                pid = row.get("id_produit")
                if pid:
                    yield f"{pid}_{int(row.get('chunk_number', 0) or 0)}"
    finally:
        iterator.close()


def _milvus_doc_ids(expr: Optional[str]) -> tuple[set, int]:
    """Ids documents Milvus pour ce filtre, et nombre de lignes lues (doublons compris)."""
    ids = set()
    lignes = 0
    for doc_id in _milvus_iter_doc_ids(expr):
        ids.add(doc_id)
        lignes += 1
    return ids, lignes


def _milvus_get_ids() -> set:
    """Retourne le set des ids actuels en Milvus (id_produit_chunk), BO seulement.

    Le filtre source compte aussi ici : sans lui, une fiche scrapee de meme
    id_produit masquerait un produit BO supprime, qui resterait dans Typesense.
    """
    return _milvus_doc_ids(and_expr(settings.MILVUS_SOURCE_FILTER))[0]


def _milvus_get_recent(since_iso: str, limit: int = 0) -> List[Dict[str, Any]]:
    """Retourne les rows Milvus BO ajoutees ou mises a jour depuis since_iso."""
    col = milvus.get_collection(settings.MILVUS_COLLECTION)
    expr = and_expr(settings.MILVUS_SOURCE_FILTER, recent_expr(since_iso))
    iterator = col.query_iterator(
        expr=expr,
        output_fields=MILVUS_OUTPUT_FIELDS,
        batch_size=500,
    )
    rows = []
    while True:
        try:
            batch = iterator.next()
        except StopIteration:
            break
        if not batch:
            break
        for row in batch:
            rows.append(row)
        if limit and len(rows) >= limit:
            break
    iterator.close()
    return rows


def sync_incremental(
    since_iso: Optional[str] = None,
    ts_collection: Optional[str] = None,
    delete_orphans: bool = True,
    batch_size: int = 1000,
    max_orphan_delete: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Sync incremental Milvus -> Typesense.

    Args:
      since_iso : "2026-05-04T00:00:00" : produits ajoutes ou mis a jour depuis
                  cette date (date_ajout), moins SYNC_SINCE_MARGIN_HOURS.
                  Default : 24h ago.
      ts_collection : default = settings.TYPESENSE_COLLECTION (produits_prod)
      delete_orphans : True pour supprimer les produits plus en Milvus
      batch_size : upsert batch size
      max_orphan_delete : plafond de suppression ; au-dela rien n'est supprime.
                  Default : settings.SYNC_MAX_ORPHAN_DELETE.

    Returns:
      {
        "ts_collection": "produits_prod",
        "since_iso": "2026-05-04T00:00:00",
        "since_effective_iso": "2026-05-03T12:00:00",
        "milvus_recent_rows": 1234,
        "ts_upserted": 1230,
        "ts_upsert_errors": 4,
        "ts_orphans_found": 56,
        "ts_orphans_deleted": 56,
        "ts_orphans_skipped": 0,
        "duration_s": 123.45,
        "ts_docs_before": 2271240,
        "ts_docs_after": 2271184,
      }
    """
    if since_iso is None:
        since_iso = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
    since_effective = shift_since(since_iso, settings.SYNC_SINCE_MARGIN_HOURS)
    if max_orphan_delete is None:
        max_orphan_delete = settings.SYNC_MAX_ORPHAN_DELETE

    coll = ts_collection or settings.TYPESENSE_COLLECTION
    start = time.time()

    docs_before = _ts_doc_count(coll)
    logger.info(f"sync_incremental start | coll={coll} since={since_iso} "
                f"since_effective={since_effective} docs={docs_before}")

    # Etape 1 : upsert les ajouts / modifs recentes (BO seulement)
    rows = _milvus_get_recent(since_effective)
    logger.info(f"  Milvus recent rows : {len(rows)}")

    ts_upserted = 0
    ts_errors = 0
    if rows:
        buffer = []
        for row in rows:
            try:
                doc = _row_to_doc(row)
                buffer.append(json.dumps(doc, ensure_ascii=False))
            except Exception as e:
                logger.warning(f"row_to_doc error: {e}")
                ts_errors += 1
                continue
            if len(buffer) >= batch_size:
                ok, err = _ts_flush_upsert(coll, buffer)
                ts_upserted += ok
                ts_errors += err
                buffer = []
        if buffer:
            ok, err = _ts_flush_upsert(coll, buffer)
            ts_upserted += ok
            ts_errors += err

    upsert_elapsed = time.time() - start
    logger.info(f"  Upsert done : {ts_upserted} ok, {ts_errors} err in {upsert_elapsed:.1f}s")

    # Etape 2 : supprimer les orphelins (en Typesense mais plus en Milvus)
    deleted = 0
    orphans_found = 0
    orphans_skipped = 0
    if delete_orphans:
        logger.info("  Computing orphans...")
        ts_ids = _ts_export_ids(coll)
        milvus_ids = _milvus_get_ids()
        orphans = ts_ids - milvus_ids
        orphans_found = len(orphans)
        logger.info(f"  TS ids: {len(ts_ids)}, Milvus ids: {len(milvus_ids)}, orphans: {len(orphans)}")

        if orphans_found > max_orphan_delete:
            # Ex. : premier passage sur une collection qui contient encore les
            # fiches scrapees (~1 M docs). Purge a faire volontairement (appel
            # avec max_orphan_delete eleve, ou vm/delete_orphans.py), pas par
            # le cron. max_orphan_delete=0 : compter sans rien supprimer.
            orphans_skipped = orphans_found
            logger.warning(f"  {orphans_found} orphans > max_orphan_delete={max_orphan_delete} : "
                           f"aucune suppression")
            orphans = set()

        if orphans:
            deleted = _ts_delete_ids(coll, list(orphans))

    docs_after = _ts_doc_count(coll)
    elapsed = time.time() - start
    logger.info(f"sync_incremental DONE in {elapsed:.1f}s | "
                f"upserted={ts_upserted} deleted={deleted} "
                f"docs={docs_before}->{docs_after}")

    return {
        "ts_collection": coll,
        "since_iso": since_iso,
        "since_effective_iso": since_effective,
        "milvus_recent_rows": len(rows),
        "ts_upserted": ts_upserted,
        "ts_upsert_errors": ts_errors,
        "ts_orphans_found": orphans_found,
        "ts_orphans_deleted": deleted,
        "ts_orphans_skipped": orphans_skipped,
        "duration_s": round(elapsed, 2),
        "ts_docs_before": docs_before,
        "ts_docs_after": docs_after,
    }
