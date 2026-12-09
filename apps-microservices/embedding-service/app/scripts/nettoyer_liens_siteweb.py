"""Retire les adresses des liens web du texte déjà indexé dans siteweb_2, un domaine à la fois.

processor.py indexe désormais les pages qui arrivent sans les adresses de leurs liens ; ce script traite les pages
déjà indexées. Il tourne dans un conteneur ponctuel construit avec l'image d'embedding-service, sur le réseau de la
compose de la VM du RAG, avec un dossier de la VM monté sur /sauvegardes :

    python -m embedding_service.scripts.nettoyer_liens_siteweb --domaine <domaine>               # simulation
    python -m embedding_service.scripts.nettoyer_liens_siteweb --domaine <domaine> --appliquer   # écriture
    python -m embedding_service.scripts.nettoyer_liens_siteweb --domaine <domaine> --restaurer <fichier> [--appliquer]

Variables d'environnement : ZILLIZ_URI, ZILLIZ_PORT, ZILLIZ_USER, ZILLIZ_PASSWORD (Milvus) ; REDIS_URL (verrou du
domaine, garde de concurrence Milvus) ; EMBEDDING_SERVICE_URL, GRPC_TIMEOUT (découpage et vecteurs).

Une page est un couple (url, page_type). Les morceaux d'en-tête et de pied de page (page_type header, footer) ne
sont jamais touchés, même rangés sous l'adresse d'une page : ils sont mis à part, et toute suppression se fait par id.
 1. Verrou du domaine dans Redis (SET NX EX), rendu à la fin. Verrou déjà pris : arrêt.
 2. Lecture des morceaux du domaine, regroupés par page et rangés par chunk_number.
 3. Page recollée par le recouvrement de ses morceaux. Contrôle : redécoupée par le même service, avec le gabarit
    du flux, elle doit redonner les mêmes morceaux à l'octet ; sinon elle est sautée.
 4. retirer_liens_web(). Une page sans lien n'est pas touchée ; une page qui perdrait une adresse e-mail ou un
    numéro de téléphone est sautée.
 5. Sauvegarde : les morceaux d'origine des pages à réécrire sont relus en entier, vecteur compris. La simulation
    s'arrête à cette relecture ; --appliquer les copie dans un fichier JSONL du dossier --sauvegardes, puis relit et
    contrôle ce fichier. Un échec arrête tout avant la première écriture.
 6. Vecteurs par le chemin du flux (Embedding.embed_data_clean).
 7. Écriture de la page en quatre temps : ses anciens morceaux doivent tous être là, sinon elle est sautée ;
    insertion des nouveaux (champs d'origine, date_ajout d'origine, date_maj = heure du nettoyage, champs filtrés
    par _INSERT_FIELDS et assainis comme dans insert_website) ; suppression des anciens par id ; si la page a bougé
    entre-temps (anciens déjà partis, morceaux en plus), les nouveaux sont retirés : la version de la chaîne gagne.
 8. Écritures sous la garde de concurrence Milvus partagée, avec une pause entre les pages (--pause).
 9. Rapport sur la sortie standard.
Les étapes 6 à 8 n'ont lieu qu'avec --appliquer, qui passe d'abord la simulation complète : si plus de 5 % des
pages lues sont sautées, rien n'est écrit.

Retour arrière : --restaurer <fichier> remet les morceaux d'une sauvegarde à la place des morceaux actuels de leurs
pages, tels qu'ils ont été lus (texte, champs, dates, vecteur ; seuls les id changent), avec la même écriture en
quatre temps, le même verrou et la même garde. Sans --appliquer, c'est une simulation. Le service du modèle n'est
pas appelé.

Codes de sortie : 0 terminé ; 1 arrêt sur erreur ; 2 configuration absente, verrou déjà pris, sauvegarde impossible
ou inutilisable ; 3 plus de 5 % de pages sautées, rien n'est écrit.
"""
import argparse
import array
import asyncio
import json
import logging
import os
import re
import socket
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Iterator, List, Optional, Tuple

from common_utils.database.MilvusWebsiteCrud import _INSERT_FIELDS
from common_utils.database.Utils import Utils
from embedding_service.core.liens_web import retirer_liens_web

logger = logging.getLogger("nettoyer_liens_siteweb")

NOM_SERVICE = "nettoyer-liens-siteweb"
MOTIFS = ("](http", "](/", "](#", "](javascript:")
TYPES_LAISSES = frozenset({"header", "footer"})
SEUIL_PAGES_SAUTEES = 0.05
# Le message du flux ne porte pas de « type_page » : embed_data_clean() découpe avec le gabarit « autre » (500/100).
GABARIT = "autre"
CHAMPS_LUS = ["id"] + sorted(_INSERT_FIELDS - {"embedding"})
# Champs propres à chaque morceau ; les autres champs d'une page sont recopiés sur ses nouveaux morceaux.
CHAMPS_DU_MORCEAU = frozenset(
    {"id", "embedding", "text", "chunk_id", "chunk_number", "total_chunks", "date_ajout", "date_maj"}
)
# Sauvegarde : l'id et tous les champs du schéma fixe de siteweb_2 (sans champ dynamique), vecteur compris.
CHAMPS_SAUVEGARDE = ["id"] + sorted(_INSERT_FIELDS)
CHAMPS_EXIGES = ("id", "url", "page_type", "domaine", "text", "embedding", "chunk_number", "total_chunks")
DOSSIER_SAUVEGARDES = "/sauvegardes"
LOT_LECTURE = 1000
LOT_SAUVEGARDE = 100
LOT_SUPPRESSION = 500

# Raisons pour lesquelles une page est sautée (laissée telle quelle).
MORCEAUX_MANQUANTS = "morceaux_manquants"
MORCEAUX_EN_DOUBLE = "morceaux_en_double"
REDECOUPAGE_DIFFERENT = "redecoupage_different"
TEXTE_VIDE = "texte_vide_apres_nettoyage"
COORDONNEES_PERDUES = "coordonnees_perdues"
VECTORISATION_REFUSEE = "vectorisation_refusee"
VECTORISATION_INCOMPLETE = "vectorisation_incomplete"
PAGE_BOUGEE = "page_bougee"

# Coordonnées perdues : même mesure que le banc de test des liens (e-mails ; numéros des liens tel:, 9 derniers
# chiffres, cherchés dans les chiffres du texte d'après). Un nom de fichier d'image (« logo@2x.png ») n'est pas
# compté comme une adresse : sinon toute page montrant une image « @2x » serait sautée.
_RE_MAIL = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+[.](?!(?i:png|jpe?g|gif|webp|svg|avif|bmp|ico|tiff?)\b)[A-Za-z]{2,}"
)
_RE_TEL = re.compile(r"[(]tel:([^)]*)[)]")


def _motif(e: BaseException) -> str:
    """Exception lisible dans un message : son repr, sauf quand ses args sont vides. Une MilvusException garde son
    code et son message hors des args : son repr est « MilvusException() », son str donne le motif."""
    return repr(e) if e.args else (str(e) or repr(e))


class EcritureInterrompue(Exception):
    """Erreur pendant l'écriture d'une page : le script s'arrête et donne les ids à vérifier."""

    def __init__(self, page, anciens, nouveaux, cause):
        super().__init__("%s (%s) : %s" % (page.url, page.page_type, _motif(cause)))
        self.anciens = sorted(anciens)
        self.nouveaux = sorted(nouveaux)


@dataclass
class Page:
    url: str
    page_type: str
    morceaux: List[dict]
    etat: str = "a_examiner"  # sautee, sans_lien, a_reecrire, reecrite, erreur ; --restaurer : a_restaurer, restauree
    raison: Optional[str] = None
    avec_liens: bool = False
    texte: str = ""
    texte_net: str = ""
    nb_nouveaux: int = 0
    nb_actuels: int = 0  # retour arrière : morceaux présents avant la restauration
    date_ajout_gardee: Optional[bool] = None

    def sauter(self, raison: str) -> None:
        self.etat, self.raison = "sautee", raison


# --- Expressions Milvus ------------------------------------------------------------------------------------------

def _litteral(valeur: str) -> str:
    """Chaîne entre guillemets pour une expression Milvus (barre oblique inverse et guillemet échappés)."""
    return '"' + valeur.replace("\\", "\\\\").replace('"', '\\"') + '"'


def expr_domaine(domaine: str) -> str:
    return "domaine == " + _litteral(domaine)


def expr_url(url: str) -> str:
    return "url == " + _litteral(url)


def expr_ids(ids) -> str:
    return "id in [" + ", ".join(str(int(i)) for i in ids) + "]"


class StockSiteweb:
    """Lectures et écritures du script dans siteweb_2, par la collection de MilvusWebsiteCrud (celle d'insert_website).

    Lectures en cohérence forte : chaque contrôle voit les écritures qui le précèdent, sans flush.
    """

    def __init__(self, collection):
        self.collection = collection

    def lire_domaine(self, domaine: str) -> List[dict]:
        iterateur = self.collection.query_iterator(
            batch_size=LOT_LECTURE, expr=expr_domaine(domaine), output_fields=CHAMPS_LUS, consistency_level="Strong"
        )
        lignes = []
        try:
            while True:
                try:
                    lot = iterateur.next()
                except StopIteration:
                    break
                if not lot:
                    break
                lignes.extend(dict(ligne) for ligne in lot)
        finally:
            iterateur.close()
        return lignes

    def lire_complets(self, ids) -> Iterator[List[dict]]:
        """Morceaux entiers, vecteur compris, par lots de LOT_SAUVEGARDE ids : un seul lot en mémoire à la fois."""
        ids = sorted(ids)
        for debut in range(0, len(ids), LOT_SAUVEGARDE):
            yield [dict(ligne) for ligne in self.collection.query(
                expr=expr_ids(ids[debut:debut + LOT_SAUVEGARDE]), output_fields=CHAMPS_SAUVEGARDE,
                consistency_level="Strong", timeout=30,
            )]

    def morceaux_page(self, url: str, page_type: str) -> Dict[int, dict]:
        """Morceaux actuels de la page (url, page_type), par id."""
        lignes = self.collection.query(
            expr=expr_url(url), output_fields=["id", "page_type", "date_ajout"], consistency_level="Strong", timeout=30
        )
        return {int(ligne["id"]): ligne for ligne in lignes if ligne.get("page_type") == page_type}

    def inserer(self, lignes: List[dict]) -> List[int]:
        return [int(i) for i in self.collection.insert(lignes, timeout=30).primary_keys]

    def supprimer(self, ids) -> None:
        ids = sorted(ids)
        for debut in range(0, len(ids), LOT_SUPPRESSION):
            self.collection.delete(expr_ids(ids[debut:debut + LOT_SUPPRESSION]), timeout=30)


class VerrouDomaine:
    """Verrou d'un domaine dans Redis : clé posée par SET NX EX, prolongée et rendue seulement par son détenteur."""

    _PROLONGER = (
        "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('EXPIRE', KEYS[1], ARGV[2]) end return 0"
    )
    _RENDRE = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"

    def __init__(self, client, domaine: str, duree: int):
        self.client = client
        self.duree = duree
        self.cle = "%s:verrou:%s" % (NOM_SERVICE, domaine)
        self.jeton = "%s:%d:%s" % (socket.gethostname(), os.getpid(), uuid.uuid4().hex[:12])

    def prendre(self) -> bool:
        return bool(self.client.set(self.cle, self.jeton, nx=True, ex=self.duree))

    def prolonger(self) -> bool:
        return bool(self.client.eval(self._PROLONGER, 1, self.cle, self.jeton, self.duree))

    def rendre(self) -> None:
        self.client.eval(self._RENDRE, 1, self.cle, self.jeton)


# --- Mesures -----------------------------------------------------------------------------------------------------

def _chiffres(texte: str) -> str:
    return "".join(c for c in texte if c.isdigit())


def coordonnees_perdues(avant: str, apres: str):
    """(e-mails, téléphones) du texte d'avant absents du texte d'après."""
    mails = {m.lower() for m in _RE_MAIL.findall(avant)} - {m.lower() for m in _RE_MAIL.findall(apres)}
    chiffres_apres = _chiffres(apres)
    tels = {c[-9:] for c in map(_chiffres, _RE_TEL.findall(avant)) if len(c) >= 9 and c[-9:] not in chiffres_apres}
    return mails, tels


def compter_motifs(texte: str) -> Counter:
    return Counter({motif: texte.count(motif) for motif in MOTIFS})


# --- Étapes 2 à 4 : regroupement, recollage, contrôle ------------------------------------------------------------

def regrouper(lignes: List[dict]):
    """Rend (pages à examiner, morceaux d'en-tête et de pied de page laissés tels quels)."""
    par_page, laisses = defaultdict(list), []
    for ligne in lignes:
        if ligne.get("page_type") in TYPES_LAISSES:
            laisses.append(ligne)
        else:
            par_page[(ligne.get("url") or "", ligne.get("page_type") or "")].append(ligne)
    pages = [
        Page(url, page_type, sorted(morceaux, key=lambda m: int(m.get("chunk_number") or 0)))
        for (url, page_type), morceaux in sorted(par_page.items())
    ]
    return pages, laisses


def verifier_structure(morceaux: List[dict]) -> Optional[str]:
    """Numéros 1 à total_chunks, chacun une fois ; sinon la raison du saut."""
    numeros = [int(m.get("chunk_number") or 0) for m in morceaux]
    if len(set(numeros)) != len(numeros):
        return MORCEAUX_EN_DOUBLE
    totaux = {int(m.get("total_chunks") or 0) for m in morceaux}
    if len(totaux) != 1 or numeros != list(range(1, max(totaux) + 1)):
        return MORCEAUX_MANQUANTS  # un morceau sans vecteur n'a pas été indexé : la page a un trou
    return None


def _recouvrement(page: str, suivant: str) -> int:
    """Longueur du plus long début de `suivant`, coupé entre deux mots, qui termine `page` sur un début de mot."""
    coupes = [i for i, c in enumerate(suivant) if c == " "] + [len(suivant)]
    for k in reversed(coupes):
        if 0 < k <= len(page) and page.endswith(suivant[:k]) and (k == len(page) or page[-k - 1] == " "):
            return k
    return 0


def recoller(textes: List[str]) -> str:
    """Recolle les morceaux consécutifs d'une page : la fin d'un morceau est reprise au début du suivant."""
    page = textes[0]
    for suivant in textes[1:]:
        k = _recouvrement(page, suivant)
        page = page + suivant[k:] if k else page + " " + suivant
    return page


async def examiner(page: Page, emb) -> None:
    """Étapes 3 et 4 pour une page : recollage contrôlé, puis texte sans liens (rien n'est écrit)."""
    raison = verifier_structure(page.morceaux)
    if raison:
        return page.sauter(raison)
    textes = [m.get("text") or "" for m in page.morceaux]
    texte = recoller(textes)
    if emb._clean_text(texte) != texte or await emb._create_chunks(texte, GABARIT) != textes:
        return page.sauter(REDECOUPAGE_DIFFERENT)
    page.texte = texte
    net = emb._clean_text(retirer_liens_web(texte))
    if net == texte:
        page.etat = "sans_lien"
        return None
    page.avec_liens = True
    if not net:
        return page.sauter(TEXTE_VIDE)
    if any(coordonnees_perdues(texte, net)):
        return page.sauter(COORDONNEES_PERDUES)
    page.etat, page.texte_net = "a_reecrire", net
    page.nb_nouveaux = len(await emb._create_chunks(net, GABARIT))  # estimation, refaite à l'écriture
    return None


# --- Étape 5 et retour arrière : sauvegarde, restauration ---------------------------------------------------------

def _dimension(ligne: dict) -> int:
    vecteur = ligne.get("embedding")
    return 0 if vecteur is None or isinstance(vecteur, str) else len(vecteur)


def _valeur_json(valeur):
    """Valeurs que pymilvus peut rendre hors des types JSON (tableau ou scalaire numpy, liste protobuf d'un vecteur) :
    converties sans perte (float32 -> float)."""
    if hasattr(valeur, "tolist"):
        return valeur.tolist()
    if hasattr(valeur, "__iter__") and not isinstance(valeur, (str, bytes, dict)):
        return list(valeur)
    raise TypeError("valeur non sérialisable : %s" % type(valeur).__name__)


def relire_morceaux_d_origine(stock: StockSiteweb, pages: List[Page], copier=None) -> Tuple[int, int]:
    """Relit en entier, vecteur compris, les morceaux d'origine des pages, un lot à la fois, et passe chacun à
    `copier` s'il est donné. Rend (morceaux, dimension des vecteurs) ; erreur s'il manque un morceau ou un vecteur."""
    attendus = sorted(int(m["id"]) for p in pages for m in p.morceaux)
    relus, dimension = [], 0
    for lot in stock.lire_complets(attendus):
        for ligne in lot:
            d = _dimension(ligne)
            if not d or (dimension and d != dimension):
                raise RuntimeError("morceau %s : vecteur absent ou de dimension différente" % ligne.get("id"))
            dimension = d
            relus.append(int(ligne["id"]))
            if copier is not None:
                copier(ligne)
    if sorted(relus) != attendus:
        raise RuntimeError("%d morceaux relus sur %d attendus" % (len(relus), len(attendus)))
    return len(relus), dimension


class Sauvegarde:
    """Copie des morceaux d'origine des pages à réécrire, faite par --appliquer avant sa première écriture.

    Fichier JSONL (un morceau par ligne, tous ses champs, vecteur compris), créé sans jamais en écraser un autre, dans
    un dossier qui doit exister : dans le conteneur, /sauvegardes n'existe que monté depuis la VM (-v).
    """

    def __init__(self, dossier: str, domaine: str, horodatage: Optional[str] = None):
        self.domaine = domaine
        self.chemin = os.path.join(dossier, "%s_%s.jsonl" % (
            re.sub(r"[^A-Za-z0-9._-]", "_", domaine), horodatage or datetime.now().strftime("%Y%m%d-%H%M%S")))
        self.nb_morceaux = self.nb_pages = 0

    def ecrire(self, stock: StockSiteweb, pages: List[Page]) -> None:
        """Copie, synchronise sur disque, puis relit le fichier comme --restaurer le lira ; erreur au moindre défaut."""
        fichier = open(self.chemin, "x", encoding="utf-8")  # FileExistsError : une sauvegarde n'est jamais écrasée
        try:
            with fichier:
                nb, _ = relire_morceaux_d_origine(stock, pages, lambda ligne: fichier.write(
                    json.dumps(ligne, ensure_ascii=False, default=_valeur_json) + "\n"))
                fichier.flush()
                os.fsync(fichier.fileno())
            relues = lire_sauvegarde(self.chemin, self.domaine)
            if len(relues) != nb:
                raise RuntimeError("%s relu : %d morceaux sur %d" % (self.chemin, len(relues), nb))
        except Exception:
            os.remove(self.chemin)  # rien n'est encore écrit dans siteweb_2 : une copie incomplète ne servirait pas
            raise
        self.nb_morceaux, self.nb_pages = nb, len(pages)


def lire_sauvegarde(chemin: str, domaine: str) -> List[dict]:
    """Relit une sauvegarde et la contrôle : champs exigés, domaine attendu, ids uniques, vecteurs d'une seule
    dimension, pages entières, ni en-tête ni pied de page. ValueError au premier défaut. Les vecteurs sont gardés en
    float32 (array « f »), la précision de siteweb_2, pour tenir peu de place en mémoire."""
    lignes = []
    with open(chemin, encoding="utf-8") as fichier:
        for n, texte in enumerate(fichier, 1):
            if not texte.strip():
                continue
            ligne = json.loads(texte)
            if not isinstance(ligne, dict) or any(champ not in ligne for champ in CHAMPS_EXIGES):
                raise ValueError("ligne %d : champs absents" % n)
            if ligne["domaine"] != domaine:
                raise ValueError("ligne %d : domaine %r au lieu de %r" % (n, ligne["domaine"], domaine))
            try:
                ligne["embedding"] = array.array("f", ligne["embedding"])
            except (TypeError, OverflowError):
                raise ValueError("ligne %d : vecteur illisible" % n) from None
            lignes.append(ligne)
    if not lignes:
        raise ValueError("aucun morceau")
    if len({int(ligne["id"]) for ligne in lignes}) != len(lignes):
        raise ValueError("ids en double")
    dimensions = {len(ligne["embedding"]) for ligne in lignes}
    if len(dimensions) != 1 or 0 in dimensions:
        raise ValueError("vecteurs absents ou de dimensions différentes : %s" % sorted(dimensions))
    pages, laisses = regrouper(lignes)
    if laisses:
        raise ValueError("morceaux d'en-tête ou de pied de page")
    for page in pages:
        raison = verifier_structure(page.morceaux)
        if raison:
            raise ValueError("page incomplète %s (%s) : %s" % (page.url, page.page_type, raison))
    return lignes


def remettre(page: Page, stock: StockSiteweb, garde) -> None:
    """Restaure une page en quatre temps, comme reecrire() : morceaux sauvegardés insérés tels qu'ils ont été lus
    (déjà acceptés par siteweb_2 ; seul l'id est laissé à Milvus), morceaux actuels supprimés par id ; si la page
    bouge pendant l'écriture, les morceaux remis sont retirés et la page est sautée."""
    lignes = [{**{k: v for k, v in m.items() if k in _INSERT_FIELDS}, "embedding": list(m["embedding"])}
              for m in page.morceaux]
    actuels, nouveaux = set(), []
    with garde.slot():
        try:
            actuels = set(stock.morceaux_page(page.url, page.page_type))
            nouveaux = stock.inserer(lignes)
            try:
                stock.supprimer(actuels)
            except Exception:
                stock.supprimer(nouveaux)  # la page revient à ses morceaux actuels
                nouveaux = []
                raise
            apres = stock.morceaux_page(page.url, page.page_type)
            if set(apres) != set(nouveaux):
                restes = [i for i in nouveaux if i in apres]
                if restes:
                    stock.supprimer(restes)
                return page.sauter(PAGE_BOUGEE)
        except Exception as e:
            raise EcritureInterrompue(page, actuels, nouveaux, e) from e
    page.etat, page.nb_actuels, page.nb_nouveaux = "restauree", len(actuels), len(nouveaux)
    return None


# --- Étapes 6 et 7 : vecteurs et écriture d'une page -------------------------------------------------------------

async def reecrire(page: Page, emb, stock: StockSiteweb, garde) -> None:
    """Réécrit une page examinée « a_reecrire » ; met à jour son état (reecrite ou sautee)."""
    anciens = {int(m["id"]) for m in page.morceaux}
    champs = {k: v for k, v in page.morceaux[0].items() if k not in CHAMPS_DU_MORCEAU}
    try:
        enregistrements = await emb.embed_data_clean({**champs, "text": page.texte_net})
    except ValueError:  # erreur permanente du flux (ex. plafond de morceaux) ; les autres erreurs arrêtent le script
        return page.sauter(VECTORISATION_REFUSEE)
    if not enregistrements:
        return page.sauter(TEXTE_VIDE)
    if len(enregistrements) != int(enregistrements[0].get("total_chunks") or 0):
        return page.sauter(VECTORISATION_INCOMPLETE)  # un morceau sans vecteur : la page aurait un trou
    date_ajout = min((m["date_ajout"] for m in page.morceaux if m.get("date_ajout")), default="")
    date_maj = datetime.now().isoformat()
    lignes = [
        Utils.sanitize_record(
            {k: v for k, v in {**e, "date_ajout": date_ajout, "date_maj": date_maj}.items() if k in _INSERT_FIELDS}
        )
        for e in enregistrements
    ]
    nouveaux = []
    with garde.slot():
        try:
            if set(stock.morceaux_page(page.url, page.page_type)) != anciens:
                return page.sauter(PAGE_BOUGEE)
            nouveaux = stock.inserer(lignes)
            try:
                stock.supprimer(anciens)
            except Exception:
                stock.supprimer(nouveaux)  # la page revient à ses anciens morceaux
                nouveaux = []
                raise
            apres = stock.morceaux_page(page.url, page.page_type)
            if set(apres) != set(nouveaux):
                restes = [i for i in nouveaux if i in apres]
                if restes:
                    stock.supprimer(restes)
                return page.sauter(PAGE_BOUGEE)
        except Exception as e:
            raise EcritureInterrompue(page, anciens, nouveaux, e) from e
    page.etat, page.nb_nouveaux = "reecrite", len(nouveaux)
    page.date_ajout_gardee = all(apres[i].get("date_ajout") == date_ajout for i in nouveaux)
    return None


# --- Déroulé et rapport ------------------------------------------------------------------------------------------

async def _sous_verrou(domaine, verrou, travail):
    """Étape 1 : prend le verrou du domaine, fait le travail, rend le verrou ; verrou déjà pris : (rapport, 2)."""
    if verrou is not None and not verrou.prendre():
        return "Arrêt : le domaine %s est déjà en cours de nettoyage (verrou %s)." % (domaine, verrou.cle), 2
    try:
        return await travail()
    finally:
        if verrou is not None:
            try:
                verrou.rendre()
            except Exception as e:
                logger.warning("verrou %s non rendu (%s) : il expirera seul", verrou.cle, _motif(e))


def _verrou_tenu(verrou) -> bool:
    """Prolonge le verrou après une page écrite ; False s'il est perdu (le script s'arrête alors)."""
    if verrou is None:
        return True
    try:
        return bool(verrou.prolonger())
    except Exception as e:
        logger.warning("prolongation du verrou impossible : %s", _motif(e))
        return False


async def nettoyer(domaine, appliquer, stock, emb, garde=None, verrou=None, pause=1.0,
                   dormir=asyncio.sleep, horloge=time.monotonic, sauvegarde=None):
    """Étapes 1 à 9 ; rend (rapport, code de sortie). --appliquer n'écrit rien sans `sauvegarde` (Sauvegarde)."""
    return await _sous_verrou(domaine, verrou, lambda: _nettoyer(
        domaine, appliquer, stock, emb, garde, verrou, pause, dormir, horloge, sauvegarde))


async def _nettoyer(domaine, appliquer, stock, emb, garde, verrou, pause, dormir, horloge, sauvegarde):
    debut = horloge()
    lignes = stock.lire_domaine(domaine)
    pages, laisses = regrouper(lignes)
    logger.info("%s : %d morceaux lus, %d pages à examiner", domaine, len(lignes), len(pages))
    for n, page in enumerate(pages, 1):
        await examiner(page, emb)
        if n % 100 == 0:
            logger.info("examen : %d/%d pages", n, len(pages))
    nb_sautees = sum(p.etat == "sautee" for p in pages)
    a_reecrire = [p for p in pages if p.etat == "a_reecrire"]
    code, erreur, note, duree_ecriture, apres = 0, None, None, 0.0, lignes
    if appliquer and nb_sautees > SEUIL_PAGES_SAUTEES * len(pages):
        code = 3
    elif a_reecrire:  # étape 5
        try:
            if not appliquer:
                nb, dimension = relire_morceaux_d_origine(stock, a_reecrire)
                note = ("Sauvegarde vérifiée en lecture : %d morceaux, vecteurs de dimension %d ; --appliquer les "
                        "copiera avant d'écrire" % (nb, dimension))
            elif sauvegarde is None:
                raise ValueError("--appliquer sans sauvegarde")
            else:
                sauvegarde.ecrire(stock, a_reecrire)
                note = "Sauvegarde avant écriture (pour --restaurer) : %s ; morceaux : %d ; pages : %d" % (
                    sauvegarde.chemin, sauvegarde.nb_morceaux, sauvegarde.nb_pages)
        except Exception as e:
            code = 2
            erreur = ("sauvegarde impossible (%s) : rien n'est écrit" if appliquer
                      else "relecture des morceaux d'origine impossible (%s) : --appliquer n'écrira rien") % _motif(e)
    if appliquer and code == 0 and a_reecrire:
        debut_ecriture = horloge()
        for n, page in enumerate(a_reecrire, 1):
            try:
                await reecrire(page, emb, stock, garde)
            except EcritureInterrompue as e:
                page.etat, code, erreur = "erreur", 1, e
                break
            except Exception as e:
                page.etat, code = "erreur", 1
                erreur = "%s (%s) : %s ; rien n'est écrit pour cette page" % (page.url, page.page_type, _motif(e))
                break
            logger.info("page %d/%d %s%s | %s | %s", n, len(a_reecrire), page.etat,
                        " (%s)" % page.raison if page.raison else "", page.page_type, page.url)
            if not _verrou_tenu(verrou):
                code, erreur = 1, "verrou %s perdu" % verrou.cle
                break
            if n < len(a_reecrire):
                await dormir(pause)
        duree_ecriture = horloge() - debut_ecriture
        try:
            apres = stock.lire_domaine(domaine)
        except Exception as e:
            logger.warning("relecture du domaine impossible : %s", _motif(e))
            apres = None
    rapport = rediger_rapport(domaine, appliquer, pages, lignes, laisses, apres, horloge() - debut, duree_ecriture,
                              code, erreur, note)
    return rapport, code


async def restaurer(domaine, appliquer, stock, sauvees, fichier, garde=None, verrou=None, pause=1.0,
                    dormir=asyncio.sleep, horloge=time.monotonic):
    """Retour arrière : remet les morceaux sauvegardés (lus par lire_sauvegarde) à la place des morceaux actuels de
    leurs pages ; rend (rapport, code de sortie)."""
    return await _sous_verrou(domaine, verrou, lambda: _restaurer(
        domaine, appliquer, stock, sauvees, fichier, garde, verrou, pause, dormir, horloge))


async def _restaurer(domaine, appliquer, stock, sauvees, fichier, garde, verrou, pause, dormir, horloge):
    debut = horloge()
    pages, _ = regrouper(sauvees)
    code, erreur = 0, None
    for n, page in enumerate(pages, 1):
        if not appliquer:
            page.etat, page.nb_actuels = "a_restaurer", len(stock.morceaux_page(page.url, page.page_type))
            continue
        try:
            remettre(page, stock, garde)
        except EcritureInterrompue as e:
            page.etat, code, erreur = "erreur", 1, e
            break
        except Exception as e:
            page.etat, code = "erreur", 1
            erreur = "%s (%s) : %s ; rien n'est écrit pour cette page" % (page.url, page.page_type, _motif(e))
            break
        logger.info("page %d/%d %s%s | %s | %s", n, len(pages), page.etat,
                    " (%s)" % page.raison if page.raison else "", page.page_type, page.url)
        if not _verrou_tenu(verrou):
            code, erreur = 1, "verrou %s perdu" % verrou.cle
            break
        if n < len(pages):
            await dormir(pause)
    return rediger_rapport_restauration(domaine, appliquer, fichier, pages, horloge() - debut, erreur), code


def _pourcent(n: int, total: int) -> str:
    return ("%.1f" % (100.0 * n / total)).replace(".", ",") if total else "0"


def _liste_motifs(compte: Counter) -> str:
    return ", ".join("%s %d" % (m, compte[m]) for m in MOTIFS) + " (total %d)" % sum(compte[m] for m in MOTIFS)


def _ligne_sautees(sautees: List[Page], total: int) -> str:
    raisons = sorted(Counter(p.raison for p in sautees).items())
    return "  sautées : %d (%s %%)" % (len(sautees), _pourcent(len(sautees), total)) + (
        " : " + ", ".join("%s %d" % (raison, n) for raison, n in raisons) if raisons else "")


def _lignes_fin(erreur, sautees: List[Page]) -> List[str]:
    """Erreur d'arrêt (avec les ids à vérifier si une page a été interrompue), puis la liste des pages sautées."""
    r = []
    if isinstance(erreur, EcritureInterrompue):
        r.append("Arrêt sur erreur : %s" % erreur)
        r.append("  anciens ids : %s" % (erreur.anciens or "aucun"))
        r.append("  nouveaux ids encore présents : %s" % (erreur.nouveaux or "aucun"))
    elif erreur:
        r.append("Arrêt sur erreur : %s" % erreur)
    if sautees:
        r.append("Pages sautées :")
        r.extend("  %s | %s | %d morceaux | %s" % (p.raison, p.page_type, len(p.morceaux), p.url) for p in sautees)
    return r


def rediger_rapport(domaine, appliquer, pages, lignes, laisses, apres, duree, duree_ecriture, code, erreur,
                    note=None) -> str:
    etats = Counter(p.etat for p in pages)
    sautees = [p for p in pages if p.etat == "sautee"]
    traitees = [p for p in pages if p.etat == ("reecrite" if appliquer else "a_reecrire")]
    mot = "réécrites" if appliquer else "à réécrire"
    r = [
        "=== Liens web retirés de siteweb_2 : domaine %s, %s"
        % (domaine, "écriture (--appliquer)" if appliquer else "simulation, rien n'est écrit"),
        "Morceaux lus : %d, dont %d d'en-tête ou de pied de page (laissés tels quels)" % (len(lignes), len(laisses)),
        "Pages lues (url + page_type) : %d" % len(pages),
        "  sans lien (non touchées) : %d" % etats["sans_lien"],
        "  avec liens : %d ; %s : %d" % (sum(p.avec_liens for p in pages), mot, len(traitees)),
        _ligne_sautees(sautees, len(pages)),
    ]
    if etats["erreur"]:
        r.append("  en erreur : %d" % etats["erreur"])
    if appliquer and etats["a_reecrire"]:
        r.append("  non traitées (arrêt) : %d" % etats["a_reecrire"])
    r.append("Morceaux des pages %s : %d -> %d%s" % (
        mot, sum(len(p.morceaux) for p in traitees), sum(p.nb_nouveaux for p in traitees),
        "" if appliquer else " (estimation)"))
    if apres is None:
        r.append("Morceaux du domaine : %d -> relecture impossible" % len(lignes))
    else:
        r.append("Morceaux du domaine : %d -> %d" % (len(lignes), len(apres)))
        r.append("URL distinctes du domaine : %d -> %d" % (
            len({ligne.get("url") for ligne in lignes}), len({ligne.get("url") for ligne in apres})))
    if note:
        r.append(note)
    ids_traites = {m["id"] for p in traitees for m in p.morceaux}
    autres = [ligne for ligne in lignes if ligne.get("id") not in ids_traites]
    r.append("Motifs restants, pages %s : %s" % (mot, _liste_motifs(
        sum((compter_motifs(p.texte_net) for p in traitees), Counter()))))
    r.append("Motifs restants, autres morceaux du domaine (recouvrements compris) : %s" % _liste_motifs(
        sum((compter_motifs(ligne.get("text") or "") for ligne in autres), Counter())))
    mails = tels = 0
    for p in traitees:
        perdus = coordonnees_perdues(p.texte, p.texte_net)
        mails, tels = mails + len(perdus[0]), tels + len(perdus[1])
    r.append("Coordonnées perdues (pages %s) : %d e-mail, %d téléphone" % (mot, mails, tels))
    if appliquer:
        r.append("date_ajout d'origine gardée : %d/%d pages réécrites" % (
            sum(1 for p in traitees if p.date_ajout_gardee), len(traitees)))
        ecrits = sum(p.nb_nouveaux for p in traitees)
        r.append("Durée : %.0f s, dont écriture %.0f s ; débit : %d morceaux écrits par heure d'écriture" % (
            duree, duree_ecriture, round(ecrits * 3600 / duree_ecriture) if duree_ecriture > 0 else 0))
    else:
        r.append("Durée : %.0f s ; débit : %d morceaux lus et contrôlés par heure" % (
            duree, round(len(lignes) * 3600 / duree) if duree > 0 else 0))
    if code == 3:
        r.append("Arrêt : plus de 5 % des pages lues sont sautées ; rien n'a été écrit.")
    elif not appliquer and len(sautees) > SEUIL_PAGES_SAUTEES * len(pages):
        r.append("Plus de 5 % des pages lues sont sautées : --appliquer n'écrira rien.")
    r.extend(_lignes_fin(erreur, sautees))
    return "\n".join(r)


def rediger_rapport_restauration(domaine, appliquer, fichier, pages, duree, erreur) -> str:
    etats = Counter(p.etat for p in pages)
    sautees = [p for p in pages if p.etat == "sautee"]
    faites = [p for p in pages if p.etat == ("restauree" if appliquer else "a_restaurer")]
    r = [
        "=== Retour arrière dans siteweb_2 : domaine %s, sauvegarde %s, %s"
        % (domaine, fichier, "écriture (--appliquer)" if appliquer else "simulation, rien n'est écrit"),
        "Pages de la sauvegarde : %d ; morceaux : %d" % (len(pages), sum(len(p.morceaux) for p in pages)),
        "  %s : %d" % ("restaurées" if appliquer else "à restaurer", len(faites)),
        _ligne_sautees(sautees, len(pages)),
    ]
    if etats["erreur"]:
        r.append("  en erreur : %d" % etats["erreur"])
    if appliquer and etats["a_examiner"]:
        r.append("  non traitées (arrêt) : %d" % etats["a_examiner"])
    r.append("Morceaux de ces pages : %d actuels -> %d sauvegardés%s" % (
        sum(p.nb_actuels for p in faites), sum(len(p.morceaux) for p in faites), "" if appliquer else " (à remettre)"))
    r.append("Motifs des morceaux sauvegardés (recouvrements compris) : %s" % _liste_motifs(
        sum((compter_motifs(m.get("text") or "") for p in faites for m in p.morceaux), Counter())))
    r.append("Durée : %.0f s" % duree)
    r.extend(_lignes_fin(erreur, sautees))
    return "\n".join(r)


# --- Branchement (conteneur ponctuel sur la VM du RAG) -----------------------------------------------------------

def _connecter_redis():
    url = os.environ.get("REDIS_URL")
    if not url:
        logger.warning("REDIS_URL absente")
        return None
    import redis

    try:
        client = redis.from_url(url, decode_responses=True)
        client.ping()
        return client
    except Exception as e:
        logger.warning("Redis injoignable : %s", _motif(e))
        return None


def _brancher(client_redis, appliquer: bool, vecteurs: bool = True):
    from common_utils.database.MilvusWebsiteCrud import MilvusWebsiteCrud

    crud = MilvusWebsiteCrud()  # ValueError sans les variables Milvus
    if vecteurs:  # la restauration remet les vecteurs sauvegardés : elle n'appelle pas le service du modèle
        from common_utils.embedding.Embedding import Embedding  # crée /logs, comme au démarrage du service

    crud._ensure_connected()  # même connexion et même collection qu'insert_website
    garde = None
    if appliquer:
        from common_utils.concurrency.config import GuardConfig
        from common_utils.concurrency.milvus_concurrency_guard_sync import MilvusConcurrencyGuardSync

        # Palier 3, celui des écritures de website-database-qdrant-service.
        garde = MilvusConcurrencyGuardSync(client_redis, GuardConfig(service_name=NOM_SERVICE, tier=3))
    return StockSiteweb(crud.collection), (Embedding() if vecteurs else None), garde


def dossier_inscriptible(chemin: str) -> bool:
    return os.path.isdir(chemin) and os.access(chemin, os.W_OK)


async def _executer(args) -> int:
    sauvees = None
    if args.restaurer:
        try:
            sauvees = lire_sauvegarde(args.restaurer, args.domaine)
        except Exception as e:
            print("Arrêt : sauvegarde %s inutilisable (%s) ; rien n'est écrit." % (args.restaurer, e))
            return 2
    elif args.appliquer and not dossier_inscriptible(args.sauvegardes):
        print("Arrêt : dossier de sauvegarde %s absent ou en lecture seule (à monter depuis la VM avec -v) ; "
              "--appliquer n'écrit rien." % args.sauvegardes)
        return 2
    client_redis = _connecter_redis()
    if args.appliquer and client_redis is None:
        print("Arrêt : sans Redis (REDIS_URL), ni verrou du domaine ni garde Milvus ; --appliquer n'écrit rien.")
        return 2
    try:
        stock, emb, garde = _brancher(client_redis, args.appliquer, vecteurs=sauvees is None)
    except Exception as e:
        print("Arrêt : %s" % _motif(e))
        return 2
    verrou = None
    if client_redis is None:
        logger.warning("simulation sans verrou de domaine (pas de Redis)")
    else:
        verrou = VerrouDomaine(client_redis, args.domaine, args.verrou_ttl)
    try:
        if sauvees is not None:
            rapport, code = await restaurer(args.domaine, args.appliquer, stock, sauvees, args.restaurer, garde,
                                            verrou, args.pause)
        else:
            sauvegarde = Sauvegarde(args.sauvegardes, args.domaine) if args.appliquer else None
            rapport, code = await nettoyer(args.domaine, args.appliquer, stock, emb, garde, verrou, args.pause,
                                           sauvegarde=sauvegarde)
    except Exception as e:
        logger.exception("arrêt sur erreur")
        print("Arrêt sur erreur : %s" % _motif(e))
        return 1
    print(rapport)
    return code


def _lire_arguments(argv=None):
    parseur = argparse.ArgumentParser(
        prog="python -m embedding_service.scripts.nettoyer_liens_siteweb",
        description="Retire les adresses des liens web du texte d'un domaine déjà indexé dans siteweb_2.",
    )
    parseur.add_argument("--domaine", required=True, help="valeur exacte du champ domaine de siteweb_2")
    parseur.add_argument("--appliquer", action="store_true", help="écrit dans siteweb_2 (sans : simulation)")
    parseur.add_argument("--pause", type=float, default=1.0, help="secondes entre deux pages écrites (défaut : 1)")
    parseur.add_argument("--verrou-ttl", type=int, default=1800,
                         help="durée du verrou du domaine en secondes, prolongée après chaque page (défaut : 1800)")
    parseur.add_argument("--sauvegardes", default=DOSSIER_SAUVEGARDES,
                         help="dossier où --appliquer copie les morceaux d'origine avant d'écrire ; il doit exister "
                              "(dans le conteneur : monté depuis la VM avec -v) (défaut : %(default)s)")
    parseur.add_argument("--restaurer", metavar="FICHIER",
                         help="retour arrière : remet les morceaux de cette sauvegarde à la place des morceaux "
                              "actuels de leurs pages (sans --appliquer : simulation)")
    args = parseur.parse_args(argv)
    if not args.domaine.strip():
        parseur.error("--domaine vide")
    return args


def main(argv=None) -> int:
    args = _lire_arguments(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s : %(message)s")
    return asyncio.run(_executer(args))


if __name__ == "__main__":
    sys.exit(main())
