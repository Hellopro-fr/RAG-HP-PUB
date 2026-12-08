"""Routeur produits du BO — A679 3.3 : l'image est téléchargée avant l'amélioration et le RAG.

Endpoints (appelés par l'émetteur BO, jamais par le chemin du RAG) :
    POST /products/enqueue   # demande le téléchargement des images de produits, sans écrire au RAG
    POST /products/images    # lit au manifeste les chemins des images d'une liste de produits

Garde-fous (fiche A679 3.3, section 2, V2 point B2, V3 points B3 et 8, addendum conditions 6 et 7) :
    - drapeau ENABLE_PRODUCTS_ROUTES : tant qu'il ne vaut pas exactement "true" (insensible à
      la casse), les deux routes répondent 404 ;
    - jeton : en-tête X-Products-Token comparé à temps constant à PRODUCTS_ROUTES_TOKEN (.env de
      la VM). Jeton serveur absent ou vide ⇒ 503 ; en-tête absent ou faux ⇒ 401. Rien n'est
      publié ni lu dans ces cas ;
    - aucune suppression : process_product efface les fichiers des URL absentes de la liste reçue
      (downloader.py, nettoyage des orphelins). L'enfilage refuse donc tout produit dont un
      fichier `main` existe sur le disque : il revient dans `ignores`, aucun message n'est publié
      pour lui ;
    - lecture : ni errors.json ni statut « error » ; `fichier_present` vaut vrai seulement si le
      fichier `main` ET la vignette `thumb` existent (même exigence que la réutilisation de
      process_product) ;
    - id_produit traité en chaîne dans les deux routes (le manifeste compare par ==).

Les messages partent sur l'exchange interne du service (`image_download_internal_exchange`,
clé `image_download.demande_bo`), lié à `image_download_tasks_queue` par le consumer : seul ce
service le lit, rien n'entre dans Milvus par ce chemin.
"""

import asyncio
import hmac
import json
import logging
import os
import re
from typing import Optional, Union
from urllib.parse import urlparse

import aio_pika
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field, StrictInt, StrictStr, field_validator

logger = logging.getLogger(__name__)

# Bornes et noms RabbitMQ (fiche A679 3.3, V1 « Fichiers touchés »)
MAX_PRODUITS_PAR_APPEL = 500
INTERNAL_EXCHANGE = "image_download_internal_exchange"
ROUTING_KEY_DEMANDE_BO = "image_download.demande_bo"

_DOMAIN_RE = re.compile(r"^[A-Za-z0-9._-]+$")


# =============================================================================
# GARDE : DRAPEAU + JETON (dépendance exécutée avant la lecture du corps)
# =============================================================================

def _routes_actives() -> bool:
    """Lu à chaque appel, comme ENABLE_LOGO_DERIVE : seule la valeur "true" allume les routes."""
    return os.environ.get("ENABLE_PRODUCTS_ROUTES", "false").strip().lower() == "true"


def _garde_produits(x_products_token: Optional[str] = Header(default=None)) -> None:
    if not _routes_actives():
        # Même réponse qu'une route inexistante
        raise HTTPException(status_code=404, detail="Not Found")
    attendu = os.environ.get("PRODUCTS_ROUTES_TOKEN", "").strip()
    if not attendu:
        # hmac.compare_digest("", "") vaut vrai : un jeton serveur vide ouvrirait la route
        raise HTTPException(status_code=503, detail="jeton serveur absent")
    recu = (x_products_token or "").strip()
    if not recu or not hmac.compare_digest(recu.encode("utf-8"), attendu.encode("utf-8")):
        raise HTTPException(status_code=401, detail="jeton invalide")


router = APIRouter(prefix="/products", tags=["Products"], dependencies=[Depends(_garde_produits)])


# =============================================================================
# HELPERS
# =============================================================================

def _storage_base() -> str:
    """Lu à chaque appel — cohérent avec core.downloader et routers.pages."""
    return os.environ.get("STORAGE_BASE", "/app/storage")


def _recupere_domaine(input_domain: str) -> str:
    """Copie de Downloader._recupere_domaine (core/downloader.py) : même dossier que process_product.

    Un test vérifie que les deux fonctions rendent la même valeur.
    """
    if not input_domain:
        return ""
    parsed = urlparse(input_domain)
    domain = parsed.hostname if parsed.hostname else input_domain.split('/')[0]
    domain = re.sub(r'^www\.', '', domain, flags=re.IGNORECASE)
    return domain.lower()


def _dossier_domaine(domaine_brut: str) -> str:
    """Nom du dossier du domaine sous images/, validé contre le path-traversal (400 sinon)."""
    domaine = _recupere_domaine(domaine_brut or "")
    if not domaine or not _DOMAIN_RE.fullmatch(domaine) or domaine in (".", ".."):
        raise HTTPException(status_code=400, detail="domaine invalide")
    return domaine


def _id_en_chaine(valeur: Union[StrictInt, StrictStr]) -> str:
    texte = str(valeur).strip()
    if not texte:
        raise ValueError("id_produit vide")
    return texte


def _lire_manifeste_produits(domaine: str) -> dict:
    """Index {id_produit en chaîne: entrée} du manifest.json du domaine ; vide si absent ou illisible.

    Le manifeste est écrit par remplacement atomique (os.replace) : une lecture sans verrou voit
    l'ancienne ou la nouvelle version, jamais un fichier à moitié écrit. En cas de doublon d'id,
    la première entrée gagne, comme _load_manifest_entry.
    """
    chemin = os.path.join(_storage_base(), "images", domaine, "manifest.json")
    if not os.path.isfile(chemin):
        return {}
    try:
        with open(chemin, "r", encoding="utf-8") as f:
            contenu = f.read()
        manifeste = json.loads(contenu) if contenu.strip() else {}
    except (json.JSONDecodeError, ValueError, OSError):
        logger.exception("Lecture impossible de manifest.json pour %s", domaine)
        return {}
    index: dict = {}
    for entree in (manifeste.get("products") or []) if isinstance(manifeste, dict) else []:
        if not isinstance(entree, dict) or entree.get("id_produit") is None:
            continue
        index.setdefault(str(entree["id_produit"]).strip(), entree)
    return index


def _fichier_existe(domaine: str, relatif: Optional[str]) -> bool:
    if not relatif:
        return False
    return os.path.exists(os.path.join(_storage_base(), "images", domaine, relatif))


def _un_main_existe(domaine: str, entree: dict) -> bool:
    """Vrai si au moins une image de l'entrée a son fichier `main` sur le disque (règle B2)."""
    return any(
        _fichier_existe(domaine, img.get("main"))
        for img in (entree.get("images") or [])
        if isinstance(img, dict)
    )


# =============================================================================
# MODÈLES
# =============================================================================

class ProduitDemande(BaseModel):
    id_produit: Union[StrictInt, StrictStr]
    domaine: StrictStr = Field(..., min_length=1)
    domaine_dspi: StrictStr = Field(..., min_length=1)
    nom_produit: StrictStr = ""
    url_images: StrictStr = Field(..., min_length=1)

    @field_validator("id_produit")
    @classmethod
    def _id_str(cls, v):
        return _id_en_chaine(v)


class DemandeImages(BaseModel):
    produits: list[ProduitDemande] = Field(..., min_length=1, max_length=MAX_PRODUITS_PAR_APPEL)


class LectureImages(BaseModel):
    domaine: StrictStr = Field(..., min_length=1)
    ids: list[Union[StrictInt, StrictStr]] = Field(..., min_length=1, max_length=MAX_PRODUITS_PAR_APPEL)

    @field_validator("ids")
    @classmethod
    def _ids_str(cls, v):
        return [_id_en_chaine(x) for x in v]


# =============================================================================
# POST /products/enqueue
# =============================================================================

@router.post("/enqueue", status_code=202)
async def enqueue_products(payload: DemandeImages, request: Request):
    """Publie une demande de téléchargement par produit, sauf pour ceux déjà présents sur le disque.

    Réponse 202 : `enfilees` (ids publiés) et `ignores` (ids dont un fichier `main` existe :
    aucun message, aucun fichier touché).
    """
    # Domaines validés avant toute publication : un domaine invalide refuse tout l'appel
    dossiers = [_dossier_domaine(p.domaine_dspi or p.domaine) for p in payload.produits]

    connection = getattr(request.app.state, "rabbitmq_connection", None)
    if not connection or connection.is_closed:
        raise HTTPException(status_code=503, detail="RabbitMQ unavailable")

    def _tri() -> tuple[list, list]:
        index_par_domaine: dict = {}
        a_publier, ignores = [], []
        for produit, dossier in zip(payload.produits, dossiers):
            if dossier not in index_par_domaine:
                index_par_domaine[dossier] = _lire_manifeste_produits(dossier)
            entree = index_par_domaine[dossier].get(produit.id_produit)
            if entree is not None and _un_main_existe(dossier, entree):
                ignores.append(produit.id_produit)
            else:
                a_publier.append(produit)
        return a_publier, ignores

    a_publier, ignores = await asyncio.to_thread(_tri)

    enfilees = []
    try:
        async with connection.channel() as channel:
            exchange = await channel.declare_exchange(
                INTERNAL_EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
            )
            for produit in a_publier:
                corps = {
                    "id_produit": produit.id_produit,
                    "domaine": produit.domaine,
                    "domaine_dspi": produit.domaine_dspi,
                    "nom_produit": produit.nom_produit,
                    "url_images": produit.url_images,
                    # Seule source admise par le consumer, posée ici et non par l'appelant
                    "source": "SITEWEB",
                }
                await exchange.publish(
                    aio_pika.Message(
                        body=json.dumps(corps, ensure_ascii=False).encode("utf-8"),
                        content_type="application/json",
                        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    ),
                    routing_key=ROUTING_KEY_DEMANDE_BO,
                )
                enfilees.append(produit.id_produit)
    except Exception as exc:
        logger.exception(
            "Erreur publish RabbitMQ /products/enqueue (%d publiés sur %d) : %s",
            len(enfilees), len(a_publier), exc,
        )
        raise HTTPException(status_code=503, detail="RabbitMQ publish failed")

    logger.info(
        "📥 /products/enqueue : %d enfilés, %d ignorés (fichier main présent)",
        len(enfilees), len(ignores),
    )
    return {"status": "accepted", "enfilees": enfilees, "ignores": ignores}


# =============================================================================
# POST /products/images
# =============================================================================

@router.post("/images")
async def read_products_images(payload: LectureImages):
    """Rend, pour chaque id demandé, ses images au manifeste et la présence de leurs fichiers.

    - `produits` : {id: {"images": [{url_source, main, thumb, fichier_present}]}} ; une entrée
      v1 (sans url_source) est rendue avec url_source vide ;
    - `absents` : ids sans entrée au manifeste (pas encore traités, ou échec total).
    """
    dossier = _dossier_domaine(payload.domaine)

    def _lire() -> dict:
        index = _lire_manifeste_produits(dossier)
        produits, absents = {}, []
        for id_produit in payload.ids:
            if id_produit in produits:
                continue
            entree = index.get(id_produit)
            if entree is None:
                if id_produit not in absents:
                    absents.append(id_produit)
                continue
            images = []
            for img in entree.get("images") or []:
                if not isinstance(img, dict):
                    continue
                images.append({
                    "url_source": img.get("url_source") or "",
                    "main": img.get("main") or "",
                    "thumb": img.get("thumb") or "",
                    "fichier_present": (
                        _fichier_existe(dossier, img.get("main"))
                        and _fichier_existe(dossier, img.get("thumb"))
                    ),
                })
            produits[id_produit] = {"images": images}
        return {"domaine": dossier, "produits": produits, "absents": absents}

    return await asyncio.to_thread(_lire)
