"""Routes de synchronisation incrementale Milvus -> Typesense."""
from typing import List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Header
from pydantic import BaseModel, Field

from app.services.purge_service import PurgeRefusee, purge_scrapes
from app.services.sync_service import sync_incremental


router = APIRouter(prefix="/sync", tags=["Sync"])


# Token jetable pour authentifier les appels du cron Ecritel.
# À changer en prod via env var SYNC_TOKEN.
import os
SYNC_TOKEN = os.getenv("SYNC_TOKEN", "hp_sync_2026_04_30_xZ7q")


class SyncRequest(BaseModel):
    since: Optional[str] = Field(
        None,
        description="ISO datetime : produits BO ajoutes ou mis a jour depuis since "
                    "(date_ajout, moins SYNC_SINCE_MARGIN_HOURS). Default = 24h ago.",
        example="2026-05-04T00:00:00",
    )
    ts_collection: Optional[str] = Field(
        None,
        description="Collection Typesense cible. Default = settings.TYPESENSE_COLLECTION.",
    )
    delete_orphans: bool = Field(
        True,
        description="Si True, supprime de Typesense les produits plus en Milvus.",
    )
    batch_size: int = Field(1000, ge=100, le=10000)
    max_orphan_delete: Optional[int] = Field(
        None,
        ge=0,
        description="Plafond de suppression des orphelins ; au-dela, rien n'est supprime. "
                    "0 = compter sans supprimer. Default = settings.SYNC_MAX_ORPHAN_DELETE.",
    )


class SyncResponse(BaseModel):
    ts_collection: str
    since_iso: str
    since_effective_iso: str
    milvus_recent_rows: int
    ts_upserted: int
    ts_upsert_errors: int
    ts_orphans_found: int
    ts_orphans_deleted: int
    ts_orphans_skipped: int
    duration_s: float
    ts_docs_before: int
    ts_docs_after: int


@router.post(
    "/incremental",
    response_model=SyncResponse,
    summary="Sync incremental Milvus -> Typesense (cron quotidien Ecritel)",
)
def sync_incremental_endpoint(
    req: SyncRequest,
    x_sync_token: Optional[str] = Header(None, description="Token de securite (header)"),
):
    """
    Endpoint appele par le cron PHP Ecritel quotidiennement.

    `def` et non `async def` (2026-11-30) : FastAPI execute alors ce travail
    long et bloquant (Milvus, Typesense) dans son pool de threads. En
    `async def`, il bloquait la boucle du pod pendant toute la synchro :
    plus aucune recherche ni sonde de sante servie par ce pod.

    Effet :
      1. Upsert les produits BO de Milvus ajoutes ou mis a jour depuis `since`
         (= NEW + UPDATED, via date_ajout ; les fiches scrapees SITEWEB sont exclues)
      2. Supprime les orphelins Typesense (= DELETED en Milvus), sauf s'ils
         depassent `max_orphan_delete` (alors : aucune suppression, signale dans
         `ts_orphans_skipped`)

    Securite : header `X-Sync-Token` requis.
    Duree typique : 5-30 minutes selon le volume de modifs.
    """
    if x_sync_token != SYNC_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid or missing X-Sync-Token header")

    try:
        result = sync_incremental(
            since_iso=req.since,
            ts_collection=req.ts_collection,
            delete_orphans=req.delete_orphans,
            batch_size=req.batch_size,
            max_orphan_delete=req.max_orphan_delete,
        )
        return SyncResponse(**result)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Sync failed: {str(e)}")


class PurgeScrapesRequest(BaseModel):
    etape: Literal["compter", "supprimer", "reecrire", "rattraper"] = Field(
        "compter",
        description="compter : rien n'est modifie. supprimer : documents des fiches scrapees "
                    "(id absent du BO). reecrire : version BO des documents en collision. "
                    "rattraper : version BO des produits absents de Typesense (voir perimetre).",
    )
    ts_collection: Optional[str] = Field(
        None, description="Collection Typesense. Default = settings.TYPESENSE_COLLECTION.",
    )
    lot: int = Field(
        100000, ge=1, le=1000000,
        description="Au plus : documents supprimes (supprimer), produits ecrits (reecrire, rattraper).",
    )
    plafond: Optional[int] = Field(
        None, ge=0,
        description="supprimer : obligatoire ; refus si plus de documents sont a supprimer.",
    )
    apres_id: Optional[str] = Field(
        None, description="reecrire, rattraper : curseur (id_produit) renvoye par l'appel precedent.",
    )
    perimetre: Literal["absents", "tous"] = Field(
        "absents",
        description="rattraper : absents = produits BO dont un document manque dans Typesense ; "
                    "tous = tous les produits BO (remet aussi a jour les documents perimes).",
    )
    echantillon: int = Field(
        0, ge=0, le=1000,
        description="Nombre d'id_produit BO absents de Typesense, tires au hasard, "
                    "renvoyes dans exemples_bo_absents.",
    )


class PurgeScrapesResponse(BaseModel):
    etape: str
    ts_collection: str
    ts_docs_before: int
    ts_docs_after: int
    ts_docs: int
    milvus_bo_docs: int
    milvus_bo_lignes: int
    milvus_bo_compte: Optional[int]
    milvus_bo_complet: bool
    milvus_scrapes_lignes: int
    ts_scrapes_seuls: int
    ts_collisions_docs: int
    ts_collisions_produits: int
    ts_autres_orphelins: int
    bo_absents_ts: int
    bo_absents_produits: int
    exemples_bo_absents: List[str]
    perimetre: Optional[str]
    supprimes: int
    ids_ignores: int
    restants_a_supprimer: int
    reecrits_produits: int
    reecrits_docs: int
    reecriture_erreurs: int
    reecriture_lignes_milvus: int
    prochain_apres_id: Optional[str]
    restants_a_reecrire: int
    duree_s: float


@router.post(
    "/purge-scrapes",
    response_model=PurgeScrapesResponse,
    summary="Retire de Typesense les fiches scrapees (SITEWEB) et rattrape les produits BO absents, par lots",
)
def purge_scrapes_endpoint(
    req: PurgeScrapesRequest,
    x_sync_token: Optional[str] = Header(None, description="Token de securite (header)"),
):
    """
    Appele par le script Ecritel de purge (en ligne de commande), lot par lot.

    Chaque appel recalcule le classement des documents (aucun etat entre deux
    appels) et traite au plus `lot` elements. Duree : quelques minutes par appel.
    409 = garde-fou declenche, rien n'a ete modifie.
    """
    if x_sync_token != SYNC_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid or missing X-Sync-Token header")
    try:
        return PurgeScrapesResponse(**purge_scrapes(
            etape=req.etape,
            ts_collection=req.ts_collection,
            lot=req.lot,
            plafond=req.plafond,
            apres_id=req.apres_id,
            perimetre=req.perimetre,
            echantillon=req.echantillon,
        ))
    except PurgeRefusee as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Purge failed: {str(e)}")


@router.get(
    "/health",
    summary="Healthcheck du sync (verifie Milvus + Typesense)",
)
async def sync_health():
    """Verifie que Milvus et Typesense sont accessibles."""
    from app.core.milvus_connector import milvus
    from app.core.typesense_client import typesense_client
    from app.core.credentials import settings

    health = {"status": "ok", "milvus": "?", "typesense": "?"}

    try:
        col = milvus.get_collection(settings.MILVUS_COLLECTION)
        n = col.num_entities
        health["milvus"] = f"ok ({n} entities, collection={settings.MILVUS_COLLECTION})"
    except Exception as e:
        health["milvus"] = f"error: {e}"
        health["status"] = "degraded"

    try:
        info = typesense_client.collection_stats(settings.TYPESENSE_COLLECTION)
        health["typesense"] = f"ok ({info.get('num_documents', 0)} docs, collection={settings.TYPESENSE_COLLECTION})"
    except Exception as e:
        health["typesense"] = f"error: {e}"
        health["status"] = "degraded"

    return health
