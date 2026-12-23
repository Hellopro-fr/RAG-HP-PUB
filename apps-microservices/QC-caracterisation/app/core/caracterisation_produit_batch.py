"""
Caractérisation produit BO par lots (Message Batches Claude Haiku 5.5) — étape PSI 15.

Reçoit les catégories du 3e consumer (consumer_batch_bo), range leurs produits dans des
fichiers de lot (entre CLAUDE_BATCH_MIN_REQUESTS et CLAUDE_BATCH_MAX_REQUESTS requêtes),
crée chaque fichier chez Anthropic, puis enregistre chaque produit en base
(caracterisation/produit_bo/save : _cpb, _cvpb), comme le chemin DeepSeek
(generate_all_caracterisations_bo) : suivi PSI de l'étape 15, reset, done[], mails de fin,
suivi LLM (process 30). Le PSI est relu puis réécrit à l'envoi d'un lot (lots[],
envoi_termine) et à son retour (done[]) ; deux lots de la même catégorie au même instant
peuvent encore s'écraser (accepté). Les lignes de la phase de test (10 produits figés,
résultats en JSON sur le BO, sans PSI) restent en commentaire.

Fin d'une catégorie : chaque lot écrit d'abord son bilan de la catégorie dans son manifeste,
puis lit les autres lots de la catégorie (process_data["lots"] du PSI). Le dernier lot fini
envoie le mail de succès ou d'erreur ; deux lots finis au même instant peuvent l'envoyer
tous les deux, jamais aucun.

Réutilise le cœur DeepSeek (CaracterisationProduitGenerator) : même prompt
(_construire_prompt), même analyse de réponse (_analyser_reponse), même post-traitement
(_post_traiter) et même chargement du jeu (_charger_jeu).

Plusieurs pods peuvent tourner ensemble (autoscaling GKE) :
- le message d'une catégorie est acquitté par le pod qui a créé le lot contenant ses
  derniers produits ;
- le suivi d'un lot est un message RabbitMQ qui revient toutes les CLAUDE_BATCH_POLL_SECONDS :
  un seul pod le traite à la fois, un autre le reprend si ce pod s'arrête, aucun suivi
  n'est gardé en mémoire ;
- le plafond CLAUDE_BATCH_MAX_IN_FLIGHT se compte sur les manifestes « envoye » du BO :
  il peut être dépassé d'un lot par pod quand plusieurs pods créent au même instant.
"""
import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

import anthropic

from app.core import utils
from app.core.api_client import HelloProAPIClient
from app.core.caracterisation_produit import CaracterisationProduitGenerator
from app.core.credentials import settings


logger = logging.getLogger(__name__)

# Tarif lot Claude Haiku 5.5 en $ par million de tokens : moitié du tarif standard
# (0,10 / 0,50 jusqu'à 100K tokens de prompt, 0,50 / 2,50 au-delà). Écriture du cache :
# x1,25 (5 min) ou x2 (1 h) du prix d'entrée ; lecture du cache : x0,1.
PRIX_LOT = {
    "court": {"entree": 0.05, "sortie": 0.25},
    "long": {"entree": 0.25, "sortie": 1.25},
}
SEUIL_PROMPT_LONG = 100_000
MULT_ECRITURE_5M = 1.25
MULT_ECRITURE_1H = 2.0
MULT_LECTURE = 0.1

MOTIF_CUSTOM_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}")
STATUTS_STOP = {"end_turn": "ok", "stop_sequence": "ok", "max_tokens": "coupee", "refusal": "refus"}
CHAMPS_TOKENS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


@dataclass(frozen=True)
class ReglagesLot:
    """Réglages d'un lot (CLAUDE_BATCH_* de credentials.py)."""
    modele: str
    effort: str
    max_tokens: int
    min_requetes: int
    max_requetes: int
    max_en_cours: int
    inactivite_s: float
    suivi_s: float
    cache_ttl: str

    def __post_init__(self):
        if not 1 <= self.min_requetes <= self.max_requetes:
            raise ValueError(
                f"Réglages de lot incohérents : min {self.min_requetes}, max {self.max_requetes}")

    @classmethod
    def depuis_settings(cls) -> "ReglagesLot":
        return cls(
            modele=settings.CLAUDE_BATCH_MODEL,
            effort=settings.CLAUDE_BATCH_EFFORT,
            max_tokens=settings.CLAUDE_BATCH_MAX_TOKENS,
            min_requetes=settings.CLAUDE_BATCH_MIN_REQUESTS,
            max_requetes=settings.CLAUDE_BATCH_MAX_REQUESTS,
            max_en_cours=settings.CLAUDE_BATCH_MAX_IN_FLIGHT,
            inactivite_s=settings.CLAUDE_BATCH_IDLE_SECONDS,
            suivi_s=settings.CLAUDE_BATCH_POLL_SECONDS,
            cache_ttl=settings.CLAUDE_BATCH_CACHE_TTL,
        )


class EchecCreationLot(Exception):
    """La création d'un fichier de lot chez Anthropic a échoué : ses messages repartent en retry."""


@dataclass
class Element:
    """Une requête (un produit) en attente d'envoi."""
    id_categorie: str
    id_produit: str
    custom_id: str
    requete: Dict[str, Any]


@dataclass
class EtatCategorie:
    """Catégorie dont des produits attendent encore leur lot : messages à acquitter, produits restants."""
    poignees: List[Any] = field(default_factory=list)
    restants: Set[str] = field(default_factory=set)
    process_data: Dict[str, Any] = field(default_factory=dict)  # PSI de l'étape 15 : done[], lots[]

    @property
    def envoyee(self) -> bool:
        return not self.restants


def repartir(
    ouvert: List[Any],
    nouveaux: List[Any],
    minimum: int,
    maximum: int
) -> Tuple[List[List[Any]], List[Any]]:
    """
    Ajoute les produits d'une catégorie (entière) au fichier ouvert.

    Une catégorie qui tient dans `maximum` reste dans un seul lot : si elle ferait déborder
    le fichier ouvert, celui-ci part d'abord. Au-delà de `maximum`, le fichier part à
    `maximum` et le reste ouvre le fichier suivant ; dès que `minimum` est atteint, le
    fichier part. Le fichier encore ouvert part à l'inactivité (vider_si_inactif).

    Returns:
        Tuple (fichiers prêts à envoyer, nouveau fichier ouvert)
    """
    prets = []
    if ouvert and len(ouvert) + len(nouveaux) > maximum and len(nouveaux) <= maximum:
        prets.append(list(ouvert))
        ouvert = []
    courant = list(ouvert) + list(nouveaux)
    while len(courant) >= maximum:
        prets.append(courant[:maximum])
        courant = courant[maximum:]
    if len(courant) >= minimum:
        prets.append(courant)
        courant = []
    return prets, courant


def custom_id_produit(id_categorie: str, id_produit: str) -> str:
    """Identifiant de la requête d'un produit dans un lot (format imposé par l'API)."""
    custom_id = f"c{id_categorie}_p{id_produit}"
    if not MOTIF_CUSTOM_ID.fullmatch(custom_id):
        raise ValueError(f"custom_id invalide pour l'API Anthropic : {custom_id!r}")
    return custom_id


def construire_requete(
    custom_id: str,
    prompt: str,
    texte_produit: str,
    reglages: ReglagesLot
) -> Dict[str, Any]:
    """
    Requête Message Batches d'un produit : le prompt de DeepSeek, sans message système ni
    temperature (refusée par Haiku 5.5) ; la réflexion reste adaptative (défaut du modèle).
    Avec un TTL de cache, la partie commune (tout ce qui précède le texte produit) porte le
    point de cache.
    """
    contenu: Any = prompt
    if (reglages.cache_ttl and texte_produit and prompt.endswith(texte_produit)
            and len(prompt) > len(texte_produit)):
        commun = prompt[:len(prompt) - len(texte_produit)]
        contenu = [
            {"type": "text", "text": commun,
             "cache_control": {"type": "ephemeral", "ttl": reglages.cache_ttl}},
            {"type": "text", "text": texte_produit},
        ]
    return {
        "custom_id": custom_id,
        "params": {
            "model": reglages.modele,
            "max_tokens": reglages.max_tokens,
            "output_config": {"effort": reglages.effort},
            "messages": [{"role": "user", "content": contenu}],
        },
    }


def texte_reponse(message: Any) -> str:
    """Texte d'une réponse : blocs « text » seulement (Haiku 5.5 renvoie aussi un bloc de réflexion)."""
    return "".join(bloc.text for bloc in message.content if getattr(bloc, "type", None) == "text")


def _usage_dict(usage: Any) -> Optional[Dict[str, Any]]:
    if usage is None:
        return None
    resultat = {cle: getattr(usage, cle, 0) or 0 for cle in CHAMPS_TOKENS}
    if getattr(usage, "cache_creation", None) is not None:
        resultat["cache_creation"] = {
            "ephemeral_5m_input_tokens": usage.cache_creation.ephemeral_5m_input_tokens or 0,
            "ephemeral_1h_input_tokens": usage.cache_creation.ephemeral_1h_input_tokens or 0,
        }
    return resultat


def classer_resultat(entree: Any) -> Dict[str, Any]:
    """
    Classe un résultat de lot (MessageBatchIndividualResponse).

    Returns:
        Dict {custom_id, statut, stop_reason, texte, usage, erreur}. Statut : ok, coupee,
        refus ou inattendu pour une requête aboutie ; erreur, expiree ou annulee sinon.
    """
    resultat = entree.result
    classe = {"custom_id": entree.custom_id, "statut": None, "stop_reason": None,
              "texte": "", "usage": None, "erreur": None}
    if resultat.type == "succeeded":
        message = resultat.message
        classe["stop_reason"] = message.stop_reason
        classe["statut"] = STATUTS_STOP.get(message.stop_reason, "inattendu")
        classe["texte"] = texte_reponse(message)
        classe["usage"] = _usage_dict(message.usage)
    elif resultat.type == "errored":
        erreur = resultat.error.error
        classe["statut"] = "erreur"
        classe["erreur"] = f"{erreur.type}: {erreur.message}"
    elif resultat.type == "expired":
        classe["statut"] = "expiree"
    else:
        classe["statut"] = "annulee"
    return classe


def cout_usage(usage: Optional[Dict[str, Any]]) -> float:
    """Coût en $ d'une requête de lot d'après son usage (tarif lot Haiku 5.5)."""
    if not usage:
        return 0.0
    entree = usage.get("input_tokens", 0) or 0
    sortie = usage.get("output_tokens", 0) or 0
    ecriture = usage.get("cache_creation_input_tokens", 0) or 0
    lecture = usage.get("cache_read_input_tokens", 0) or 0
    detail = usage.get("cache_creation") or {}
    ecriture_1h = detail.get("ephemeral_1h_input_tokens", 0) or 0
    ecriture_5m = ecriture - ecriture_1h
    palier = PRIX_LOT["long"] if entree + ecriture + lecture > SEUIL_PROMPT_LONG else PRIX_LOT["court"]
    total = (entree * palier["entree"]
             + ecriture_5m * palier["entree"] * MULT_ECRITURE_5M
             + ecriture_1h * palier["entree"] * MULT_ECRITURE_1H
             + lecture * palier["entree"] * MULT_LECTURE
             + sortie * palier["sortie"])
    return total / 1_000_000


def categories_du_fichier(fichier: List[Element]) -> Dict[str, List[str]]:
    """{id_categorie: [id_produit, ...]} dans l'ordre du fichier."""
    categories: Dict[str, List[str]] = {}
    for element in fichier:
        categories.setdefault(element.id_categorie, []).append(element.id_produit)
    return categories


def totaux(produits: List[Dict[str, Any]]) -> Dict[str, Any]:
    resultat = {
        "nb_produits": len(produits),
        "nb_ok": sum(1 for p in produits if p["statut"] == "ok"),
        "cout_usd": round(sum(p["cout_usd"] for p in produits), 6),
    }
    for cle in CHAMPS_TOKENS:
        resultat[cle] = sum((p["usage"] or {}).get(cle, 0) or 0 for p in produits)
    return resultat


def _maintenant_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _nouvel_id_lot() -> str:
    return f"lot-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"


class CaracterisationProduitBatch:
    """Caractérisation produit BO par lots Claude (étape 15 : _cpb / _cvpb, PSI, mails)."""

    PROMPT_CARACTERISATION_ID = CaracterisationProduitGenerator.PROMPT_CARACTERISATION_ID
    ETAPE_BO = CaracterisationProduitGenerator.ETAPE_BO
    ID_PROCESS = CaracterisationProduitGenerator.ID_PROCESS
    # PREFIXE_MAIL = "[TEST lot Haiku]"  # phase de test
    PREFIXE_MAIL = "[Lot Haiku]"
    # Manifeste d'un lot encore en cours pour ses catégories pas encore enregistrées
    ETATS_EN_COURS = ("preparation", "envoye", "fini")
    PAS_INACTIVITE_S = 5.0
    PAS_PLACE_S = 30.0
    MAX_ESSAIS_ENREGISTREMENT = 10
    MAX_ERREURS_SUIVI = 20
    # Une catégorie partie récemment n'est pas retirée si son message est relivré (canal
    # fermé pendant l'acquittement) ; au-delà, un nouveau message relance un tirage.
    MEMOIRE_ENVOYEES_S = 1800.0

    def __init__(
        self,
        api_client: Optional[HelloProAPIClient] = None,
        client_anthropic: Optional[Any] = None,
        reglages: Optional[ReglagesLot] = None,
        horloge: Callable[[], float] = time.monotonic,
        publier_suivi: Optional[Callable[[Dict[str, Any], float], Awaitable[None]]] = None
    ):
        self.api_client = api_client or HelloProAPIClient()
        self.generateur = CaracterisationProduitGenerator(self.api_client)
        self.client_anthropic = client_anthropic
        self.reglages = reglages or ReglagesLot.depuis_settings()
        self.horloge = horloge
        # Fourni par le consumer : remet le suivi d'un lot dans la file de suivi après un délai.
        self.publier_suivi = publier_suivi
        self._ouvert: List[Element] = []
        self._dernier_ajout = horloge()
        self._categories: Dict[str, EtatCategorie] = {}
        self._envoyees: Dict[str, float] = {}
        self._verrou = asyncio.Lock()
        self._verrou_creation = asyncio.Lock()
        self._taches: List[asyncio.Task] = []

    def _client(self) -> Any:
        if self.client_anthropic is None:
            self.client_anthropic = anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY)
        return self.client_anthropic

    # ---------------------------------------------------------------- démarrage / arrêt

    async def demarrer(self) -> None:
        """Lance l'envoi du fichier ouvert à l'inactivité."""
        self._taches = [asyncio.create_task(self._boucle(self.vider_si_inactif, self.PAS_INACTIVITE_S))]

    async def _boucle(self, action: Callable, pas_s: float) -> None:
        while True:
            await asyncio.sleep(pas_s)
            try:
                await action()
            except Exception:
                logger.exception(f"Lots Claude : erreur dans {action.__name__}")

    async def fermer(self) -> None:
        for tache in self._taches:
            tache.cancel()
        await asyncio.gather(*self._taches, return_exceptions=True)
        self._taches = []
        if self.client_anthropic is not None and hasattr(self.client_anthropic, "close"):
            await self.client_anthropic.close()
        await self.api_client.close()

    # ---------------------------------------------------------------- arrivée d'une catégorie

    async def ajouter_categorie(self, id_categorie: str, is_reset: bool, poignee: Any) -> None:
        """
        Prépare une catégorie et range ses produits dans le fichier ouvert.

        `poignee` porte le message RabbitMQ : `acquitter()` quand tous les produits de la
        catégorie sont partis chez Anthropic, `echouer(exc)` si leur fichier n'a pas pu
        être créé. Lève une exception si la préparation échoue (retry / DLQ au consumer).
        """
        # if is_reset:
        #     logger.info(f"[CAT-{id_categorie}] is_reset ignoré : pas de reset en mode test lot")  # phase de test
        if await self._rattacher_si_connue(id_categorie, poignee):
            return

        elements, process_data = await self._preparer(id_categorie, is_reset)
        if not elements:
            logger.info(f"[CAT-{id_categorie}] aucun produit à caractériser : message acquitté")
            await self._acquitter(poignee, id_categorie)
            return

        async with self._verrou:
            # Un message en double a pu enregistrer la catégorie pendant la préparation.
            if await self._rattacher_si_connue(id_categorie, poignee):
                return
            self._categories[id_categorie] = EtatCategorie(
                poignees=[poignee], restants={e.custom_id for e in elements}, process_data=process_data)
            prets, self._ouvert = repartir(
                self._ouvert, elements, self.reglages.min_requetes, self.reglages.max_requetes)
            self._dernier_ajout = self.horloge()
        logger.info(f"[CAT-{id_categorie}] {len(elements)} produit(s) rangé(s) ; "
                    f"fichier ouvert : {len(self._ouvert)} requête(s)")
        for fichier in prets:
            await self._envoyer(fichier)

    async def _rattacher_si_connue(self, id_categorie: str, poignee: Any) -> bool:
        """Catégorie en attente dans un fichier, ou partie récemment : pas de second tirage."""
        etat = self._categories.get(id_categorie)
        if etat is not None:
            logger.info(f"[CAT-{id_categorie}] déjà en attente dans un fichier : message rattaché")
            etat.poignees.append(poignee)
            return True
        limite = self.horloge() - self.MEMOIRE_ENVOYEES_S
        for id_ancien in [c for c, t in self._envoyees.items() if t < limite]:
            del self._envoyees[id_ancien]
        if id_categorie in self._envoyees:
            logger.info(f"[CAT-{id_categorie}] déjà partie dans un lot : message acquitté sans nouveau tirage")
            await self._acquitter(poignee, id_categorie)
            return True
        return False

    async def _acquitter(self, poignee: Any, id_categorie: str) -> None:
        try:
            await poignee.acquitter()
        except Exception as e:
            # Canal fermé depuis la livraison : RabbitMQ relivre ce message, rattaché à la catégorie.
            logger.warning(f"[CAT-{id_categorie}] acquittement impossible ({e.__class__.__name__}) : message relivré")

    async def _echouer(self, poignee: Any, exc: Exception, id_categorie: str) -> None:
        try:
            await poignee.echouer(exc)
        except Exception as e:
            logger.warning(f"[CAT-{id_categorie}] renvoi du message impossible ({e.__class__.__name__}) : message relivré")

    async def _preparer(self, id_categorie: str, is_reset: bool = False) -> Tuple[List[Element], Dict[str, Any]]:
        """
        Lectures BO et une requête par produit pas encore caractérisé, comme le chemin DeepSeek :
        PSI de l'étape 15 prêt (statut 3) sinon exception (DLQ et mail d'erreur au consumer),
        reset si `is_reset`, produits du done[] écartés. Le PSI passe « en cours » à l'envoi.

        Returns:
            Tuple (requêtes, process_data du PSI avec lots[] remis à vide)
        """
        info = await self.api_client.post("category", "info", "get", {"id_categorie": id_categorie})
        if not info:
            raise ValueError(f"Catégorie {id_categorie} non trouvée")
        prompt = await utils.get_prompt(self.PROMPT_CARACTERISATION_ID)
        if not prompt or not prompt.get("contenu_prompt"):
            raise Exception(f"Impossible de charger le prompt {self.PROMPT_CARACTERISATION_ID}")
        process_data = await self.api_client.post(
            "caracterisation", "process", "get",
            {"id_categorie": id_categorie, "etape": self.ETAPE_BO, "source": "bo"}) or {}
        if not process_data.get("can_start", False):
            raise Exception(f"Processus BO peut pas commencer (statut PSI {process_data.get('status')})")
        if is_reset:
            logger.info(f"[CAT-{id_categorie}] RESET DU PROCESSUS BO")
            await self.api_client.post(
                "caracterisation", "process", "reset",
                {"id_categorie": id_categorie, "etape": self.ETAPE_BO, "source": "bo"})
            process_data = {}
        process_data = {"done": list(process_data.get("done") or []), "lots": []}
        # caracteristiques_for_llm, _ = await self.generateur._charger_jeu(id_categorie, test=True)  # phase de test : demi-jeu
        caracteristiques_for_llm, _ = await self.generateur._charger_jeu(id_categorie)
        # produits = await self.api_client.post(
        #     "caracterisation", "produits_bo", "get",
        #     {"id_categorie": id_categorie, "source": "bo", "test": 1})  # phase de test : 10 produits figés
        produits = await self.api_client.post(
            "caracterisation", "produits_bo", "get",
            {"id_categorie": id_categorie, "source": "bo"})
        if produits is None:
            raise Exception(f"Produits BO indisponibles pour la catégorie {id_categorie}")

        nom_rubrique = info.get("nom_rubrique", "")
        description_categorie = info.get("description", "")
        elements: List[Element] = []
        vus: Set[str] = set(process_data["done"])
        for produit in produits:
            id_produit = str(produit.get("id_produit", ""))
            if not id_produit or id_produit in vus:
                continue
            vus.add(id_produit)
            titre = produit.get("titre", "")
            description = produit.get("description", "")
            prompt_text = self.generateur._construire_prompt(
                prompt["contenu_prompt"], caracteristiques_for_llm, nom_rubrique,
                description_categorie, titre, description)
            custom_id = custom_id_produit(id_categorie, id_produit)
            elements.append(Element(id_categorie, id_produit, custom_id, construire_requete(
                custom_id, prompt_text, f"{titre} {description}", self.reglages)))
        return elements, process_data

    # ---------------------------------------------------------------- envoi d'un fichier

    async def vider_si_inactif(self) -> None:
        """Envoie le fichier ouvert s'il n'a reçu aucune catégorie depuis inactivite_s."""
        async with self._verrou:
            if not self._ouvert or self.horloge() - self._dernier_ajout < self.reglages.inactivite_s:
                return
            fichier, self._ouvert = self._ouvert, []
        logger.info(f"Inactivité : envoi du fichier ouvert ({len(fichier)} requête(s))")
        await self._envoyer(fichier)

    async def _envoyer(self, fichier: List[Element]) -> None:
        """
        Crée le lot d'un fichier (un à la fois par pod), l'inscrit dans le PSI de ses catégories,
        publie son suivi, puis acquitte les catégories complètes. Un suivi lu avant l'inscription
        verrait une catégorie sans ce lot ; un message acquitté avant le suivi ne serait pas
        relivré si le pod s'arrête entre les deux.
        """
        async with self._verrou_creation:
            manifeste = await self._creer_lot(fichier)
        if manifeste:
            a_acquitter = await self._marquer_envoyes(fichier, manifeste["id_lot"])
            await self._publier_premier_suivi(manifeste)
            for poignee, id_categorie in a_acquitter:
                await self._acquitter(poignee, id_categorie)

    async def _creer_lot(self, fichier: List[Element]) -> Optional[Dict[str, Any]]:
        """
        Attend une place sous le plafond, écrit le manifeste sur le BO et crée le lot (jamais
        rejoué par le SDK : max_retries=0). Une erreur de création, même réseau ou 5xx,
        compte comme un échec : un lot créé quand même est payé en double (environ 0,09 $
        pour 50 requêtes), mais aucune catégorie n'est perdue.

        Returns:
            Le manifeste du lot créé, None en cas d'échec
        """
        await self._attendre_place()
        manifeste = {
            "id_lot": _nouvel_id_lot(),
            "etat": "preparation",
            "batch_id": None,
            "date_creation": _maintenant_iso(),
            "nb_requetes": len(fichier),
            "modele": self.reglages.modele,
            "effort": self.reglages.effort,
            "categories": categories_du_fichier(fichier),
        }
        if not await self._sauver_manifeste(manifeste):
            await self._echouer_fichier(fichier, EchecCreationLot("manifeste non enregistré sur le BO"))
            return None
        try:
            lot = await self._client().with_options(max_retries=0).messages.batches.create(
                requests=[element.requete for element in fichier])
        except Exception as e:
            logger.error(f"Lot {manifeste['id_lot']} : création refusée ({e})")
            manifeste.update(etat="echec_creation", erreur=str(e))
            await self._sauver_manifeste(manifeste)
            await self._echouer_fichier(fichier, EchecCreationLot(str(e)))
            return None
        manifeste.update(etat="envoye", batch_id=lot.id, date_envoi=_maintenant_iso())
        await self._sauver_manifeste(manifeste)
        logger.info(f"Lot {manifeste['id_lot']} créé : {lot.id} ({len(fichier)} requête(s))")
        # await self._publier_premier_suivi(manifeste)  # publié par _envoyer après l'inscription du lot dans le PSI
        return manifeste

    async def _attendre_place(self) -> None:
        """Attend que les lots en cours chez Anthropic (manifestes « envoye », tous pods) passent sous le plafond."""
        while True:
            en_cours = await self.api_client.post(
                "caracterisation", "produit_bo_batch", "manifest_list", {"etats": ["envoye"]})
            if isinstance(en_cours, list) and len(en_cours) < self.reglages.max_en_cours:
                return
            nombre = len(en_cours) if isinstance(en_cours, list) else "inconnu"
            logger.info(f"Lots en cours : {nombre} / {self.reglages.max_en_cours} : attente d'une place")
            await asyncio.sleep(self.PAS_PLACE_S)

    async def _publier_premier_suivi(self, manifeste: Dict[str, Any]) -> None:
        suivi = {"manifeste": manifeste, "categories_enregistrees": [], "essais": 0, "erreurs_suivi": 0}
        derniere = None
        for _ in range(3):
            try:
                await self.publier_suivi(suivi, self.reglages.suivi_s)
                return
            except Exception as e:
                derniere = e
                await asyncio.sleep(1)
        logger.error(f"Lot {manifeste['id_lot']} ({manifeste['batch_id']}) : suivi non publié ({derniere})")
        # Resté « envoye », ce lot sans suivi garderait sa place sous le plafond pour toujours.
        # manifeste.update(etat="suivi_non_publie", erreur=f"suivi non publié : {derniere}")
        # await self._sauver_manifeste(manifeste)
        # await self.mail_erreur(
        #     next(iter(manifeste["categories"])),
        #     f"lot {manifeste['id_lot']} ({manifeste['batch_id']}) créé, mais son suivi n'a pas pu être publié : "
        #     f"résultats à récupérer à la main ({derniere})")  # phase de test : 1re catégorie seulement
        await self._clore(suivi, "suivi_non_publie",
                          f"lot créé, mais son suivi n'a pas pu être publié : résultats à récupérer à la main ({derniere})")

    async def _marquer_envoyes(self, fichier: List[Element], id_lot: str) -> List[Tuple[Any, str]]:
        """
        Retire les produits envoyés et inscrit le lot dans le PSI de ses catégories (lots[],
        envoi_termine ; PSI « en cours »).

        Returns:
            Les messages des catégories dont tous les produits sont partis, à acquitter
        """
        a_acquitter = []
        a_inscrire = []
        async with self._verrou:
            for id_categorie in categories_du_fichier(fichier):
                etat = self._categories.get(id_categorie)
                if etat is None:
                    continue
                etat.restants -= {e.custom_id for e in fichier if e.id_categorie == id_categorie}
                etat.process_data["lots"] = list(etat.process_data.get("lots") or []) + [id_lot]
                etat.process_data["envoi_termine"] = etat.envoyee
                a_inscrire.append((id_categorie, {"lots": list(etat.process_data["lots"]),
                                                  "envoi_termine": etat.envoyee}))
                if etat.envoyee:
                    a_acquitter.extend((poignee, id_categorie) for poignee in etat.poignees)
                    del self._categories[id_categorie]
                    self._envoyees[id_categorie] = self.horloge()
        for id_categorie, modifs in a_inscrire:
            await self._maj_psi(id_categorie, modifs)
        return a_acquitter

    async def _maj_psi(
        self,
        id_categorie: str,
        modifs: Optional[Dict[str, Any]] = None,
        ajout_done: Optional[List[str]] = None
    ) -> None:
        """
        PSI de l'étape 15 relu puis réécrit (statut 0) : lots[] / envoi_termine à l'envoi, done[]
        au retour. Deux lots de la même catégorie au même instant peuvent s'écraser (accepté).
        """
        process_data = await self.api_client.post(
            "caracterisation", "process", "get",
            {"id_categorie": id_categorie, "etape": self.ETAPE_BO, "source": "bo"}) or {}
        process_data = {k: v for k, v in process_data.items() if k not in ("can_start", "status")}
        process_data.update(modifs or {})
        done = list(process_data.get("done") or [])
        done += [id_produit for id_produit in (ajout_done or []) if id_produit not in done]
        process_data["done"] = done
        await self.api_client.post(
            "caracterisation", "process", "update",
            {"id_categorie": id_categorie, "etape": self.ETAPE_BO, "source": "bo", "process_data": process_data})

    async def _echouer_fichier(self, fichier: List[Element], exc: Exception) -> None:
        """Fichier non créé : ses catégories sont oubliées et leurs messages repartent (retry puis DLQ)."""
        ids = list(categories_du_fichier(fichier))
        async with self._verrou:
            self._ouvert = [e for e in self._ouvert if e.id_categorie not in ids]
            etats = [(c, self._categories.pop(c)) for c in ids if c in self._categories]
        for id_categorie, etat in etats:
            for poignee in etat.poignees:
                await self._echouer(poignee, exc, id_categorie)

    # ---------------------------------------------------------------- suivi et résultats

    async def suivre_lot(self, suivi: Dict[str, Any]) -> None:
        """
        Traite un message de suivi (n'importe quel pod) : lot pas fini, ou Anthropic injoignable
        → suivi republié pour plus tard ; lot fini → résultats enregistrés sur le BO.
        """
        manifeste = suivi["manifeste"]
        try:
            lot = await self._client().messages.batches.retrieve(manifeste["batch_id"])
        except Exception as e:
            suivi["erreurs_suivi"] = suivi.get("erreurs_suivi", 0) + 1
            logger.warning(f"Lot {manifeste['id_lot']} ({manifeste['batch_id']}) : suivi impossible ({e})")
            if suivi["erreurs_suivi"] >= self.MAX_ERREURS_SUIVI:
                await self._clore(suivi, "echec_suivi", f"suivi impossible après {suivi['erreurs_suivi']} essais : {e}")
                return
            await self.publier_suivi(suivi, self.reglages.suivi_s)
            return
        suivi["erreurs_suivi"] = 0
        if lot.processing_status != "ended":
            await self.publier_suivi(suivi, self.reglages.suivi_s)
            return
        await self._traiter_resultats(suivi)

    async def _traiter_resultats(self, suivi: Dict[str, Any]) -> None:
        manifeste = suivi["manifeste"]
        id_lot, batch_id = manifeste["id_lot"], manifeste["batch_id"]
        if manifeste["etat"] == "envoye":
            manifeste["etat"] = "fini"  # ne compte plus dans les lots en cours chez Anthropic
            await self._sauver_manifeste(manifeste)
        classes: Dict[str, Dict[str, Any]] = {}
        async for entree in await self._client().messages.batches.results(batch_id):
            classes[entree.custom_id] = classer_resultat(entree)

        # Phase de test : résultats de chaque catégorie en JSON sur le BO, un mail par lot en cas d'anomalie.
        # enregistrees = set(suivi.get("categories_enregistrees", []))
        # anomalies: Dict[str, int] = {}
        # nb_traites = 0
        # for id_categorie, ids_produits in manifeste["categories"].items():
        #     if id_categorie in enregistrees:
        #         continue
        #     try:
        #         _, jeu_carac_dict = await self.generateur._charger_jeu(id_categorie, test=True)
        #     except Exception as e:
        #         logger.error(f"Lot {id_lot} : jeu de la catégorie {id_categorie} indisponible ({e})")
        #         continue
        #     produits = []
        #     for id_produit in ids_produits:
        #         custom_id = custom_id_produit(id_categorie, id_produit)
        #         classe = classes.get(custom_id) or {"custom_id": custom_id, "statut": "absent",
        #                                             "stop_reason": None, "texte": "", "usage": None, "erreur": None}
        #         produit = await self._produit_resultat(id_categorie, id_produit, classe, jeu_carac_dict)
        #         if produit["statut"] != "ok":
        #             anomalies[produit["statut"]] = anomalies.get(produit["statut"], 0) + 1
        #         produits.append(produit)
        #     nb_traites += len(produits)
        #     reponse = await self.api_client.post("caracterisation", "produit_bo_batch_test", "save", {
        #         "id_categorie": id_categorie,
        #         "id_lot": id_lot,
        #         "batch_id": batch_id,
        #         "modele": manifeste.get("modele", self.reglages.modele),
        #         "effort": manifeste.get("effort", self.reglages.effort),
        #         "produits": produits,
        #         "totaux": totaux(produits),
        #     })
        #     if isinstance(reponse, dict) and reponse.get("ok"):
        #         enregistrees.add(id_categorie)
        #     else:
        #         logger.error(f"Lot {id_lot} : résultats de la catégorie {id_categorie} non enregistrés sur le BO")
        #
        # suivi["categories_enregistrees"] = [c for c in manifeste["categories"] if c in enregistrees]
        # if anomalies and not manifeste.get("mail_envoye"):
        #     await self.mail_erreur(
        #         next(iter(manifeste["categories"])),
        #         f"lot {id_lot} ({batch_id}) : {sum(anomalies.values())} requête(s) non abouties sur {nb_traites}",
        #         {"statuts": anomalies, "categories": list(manifeste["categories"])})
        #     manifeste["mail_envoye"] = True
        # manquantes = [c for c in manifeste["categories"] if c not in enregistrees]

        # Un produit non abouti n'est pas enregistré : le cron suivant le reprend (absent de _cpb / _cvpb).
        fin = manifeste.setdefault("fin_categories", {})
        for id_categorie, ids_produits in manifeste["categories"].items():
            if id_categorie in fin:
                continue
            try:
                _, jeu_carac_dict = await self.generateur._charger_jeu(id_categorie)
            except Exception as e:
                logger.error(f"Lot {id_lot} : jeu de la catégorie {id_categorie} indisponible ({e})")
                continue
            bilan = {"nb": len(ids_produits), "enregistres": 0, "anomalies": 0, "statuts": {}, "cout_usd": 0.0}
            ids_enregistres = []
            for id_produit in ids_produits:
                custom_id = custom_id_produit(id_categorie, id_produit)
                classe = classes.get(custom_id) or {"custom_id": custom_id, "statut": "absent",
                                                    "stop_reason": None, "texte": "", "usage": None, "erreur": None}
                produit = await self._produit_resultat(id_categorie, id_produit, classe, jeu_carac_dict)
                await self._suivre_cout(produit, manifeste)
                if produit["statut"] == "ok":
                    # Liste vide : produit sans caractéristique (_cvpb), comme le chemin DeepSeek
                    reponse = await self.api_client.post("caracterisation", "produit_bo", "save", {
                        "id_categorie": id_categorie,
                        "id_produit": id_produit,
                        "caracteristiques": produit["caracteristiques"],
                    })
                    if reponse == False:
                        produit["statut"] = "enregistrement_refuse"
                if produit["statut"] == "ok":
                    bilan["enregistres"] += 1
                    ids_enregistres.append(id_produit)
                else:
                    bilan["anomalies"] += 1
                    bilan["statuts"][produit["statut"]] = bilan["statuts"].get(produit["statut"], 0) + 1
                    logger.warning(f"Lot {id_lot} : produit {id_produit} ({id_categorie}) non caractérisé : {produit['statut']}")
                bilan["cout_usd"] += produit["cout_usd"]
            bilan["cout_usd"] = round(bilan["cout_usd"], 6)
            if ids_enregistres:
                await self._maj_psi(id_categorie, ajout_done=ids_enregistres)
            fin[id_categorie] = bilan
            # Bilan écrit sur le BO avant de regarder les autres lots de la catégorie
            await self._sauver_manifeste(manifeste)
            await self._fin_categorie(id_categorie, manifeste)

        manquantes = [c for c in manifeste["categories"] if c not in fin]
        if not manquantes:
            await self._clore(suivi, "termine")
            return
        suivi["essais"] = suivi.get("essais", 0) + 1
        if suivi["essais"] >= self.MAX_ESSAIS_ENREGISTREMENT:
            await self._clore(suivi, "echec_enregistrement",
                              f"catégories non enregistrées après {suivi['essais']} essais : {', '.join(manquantes)}")
            return
        await self.publier_suivi(suivi, self.reglages.suivi_s)

    async def _clore(self, suivi: Dict[str, Any], etat: str, erreur: Optional[str] = None) -> None:
        """Lot clos. En erreur, ses catégories pas encore enregistrées finissent en erreur (PSI 2)."""
        manifeste = suivi["manifeste"]
        manifeste["etat"] = etat
        a_clore = []
        if erreur:
            manifeste["erreur"] = erreur
            # await self.mail_erreur(next(iter(manifeste["categories"])),
            #                        f"lot {manifeste['id_lot']} ({manifeste['batch_id']}) : {erreur}")  # phase de test
            fin = manifeste.setdefault("fin_categories", {})
            a_clore = [c for c in manifeste["categories"] if c not in fin]
            for id_categorie in a_clore:
                nb = len(manifeste["categories"][id_categorie])
                fin[id_categorie] = {"nb": nb, "enregistres": 0, "anomalies": nb, "statuts": {etat: nb}, "erreur": erreur}
        await self._sauver_manifeste(manifeste)
        for id_categorie in a_clore:
            await self._fin_categorie(id_categorie, manifeste)
        logger.info(f"Lot {manifeste['id_lot']} ({manifeste['batch_id']}) : {etat}")

    async def clore_en_echec(self, suivi: Dict[str, Any], raison: str) -> None:
        """Suivi abandonné par le consumer : le lot et ses catégories finissent en erreur."""
        await self._clore(suivi, "echec_suivi", raison)

    async def _fin_categorie(self, id_categorie: str, manifeste: Dict[str, Any]) -> None:
        """
        Mail de fin si plus aucun lot de la catégorie n'est en cours : succès (PSI 1), ou erreur
        (PSI 2) si un produit n'a pas abouti. Lots de la catégorie : lots[] de son PSI, écrit à
        l'envoi, plus le lot courant ; aucune conclusion tant que tous ses produits ne sont pas partis.
        """
        process_data = await self.api_client.post(
            "caracterisation", "process", "get",
            {"id_categorie": id_categorie, "etape": self.ETAPE_BO, "source": "bo"}) or {}
        if not process_data.get("envoi_termine", True):
            return
        ids_lots = list(dict.fromkeys(list(process_data.get("lots") or []) + [manifeste["id_lot"]]))
        bilans = []
        for id_lot in ids_lots:
            lot = manifeste if id_lot == manifeste["id_lot"] else await self.api_client.post(
                "caracterisation", "produit_bo_batch", "manifest_get", {"id_lot": id_lot})
            if not isinstance(lot, dict):
                logger.error(f"[CAT-{id_categorie}] manifeste {id_lot} illisible : fin de catégorie non conclue")
                return
            if id_categorie not in (lot.get("categories") or {}):
                continue
            bilan = (lot.get("fin_categories") or {}).get(id_categorie)
            if bilan is None:
                if lot.get("etat") in self.ETATS_EN_COURS:
                    return
                nb = len(lot["categories"][id_categorie])
                bilan = {"nb": nb, "enregistres": 0, "anomalies": nb, "statuts": {lot.get("etat"): nb}}
            bilans.append((id_lot, bilan))

        enregistres = sum(b["enregistres"] for _, b in bilans)
        anomalies = sum(b["anomalies"] for _, b in bilans)
        if not anomalies:
            await self.mail_succes(id_categorie, enregistres)
            return
        statuts: Dict[str, int] = {}
        for _, b in bilans:
            for statut, n in (b.get("statuts") or {}).items():
                statuts[statut] = statuts.get(statut, 0) + n
        erreurs = [b["erreur"] for _, b in bilans if b.get("erreur")]
        await self.mail_erreur(
            id_categorie,
            f"{anomalies} produit(s) non caractérisé(s) sur {enregistres + anomalies}, repris au prochain lancement"
            + (f" ; {' ; '.join(erreurs)}" if erreurs else ""),
            {"statuts": statuts, "lots": [id_lot for id_lot, _ in bilans]})

    async def _suivre_cout(self, produit: Dict[str, Any], manifeste: Dict[str, Any]) -> None:
        """Suivi LLM d'une requête facturée (process 30, Claude au tarif par lots)."""
        usage = produit.get("usage")
        if not usage:
            return
        ok = produit["statut"] == "ok"
        await self.api_client.log_llm_usage(
            type_ia=4,
            model=manifeste.get("modele", self.reglages.modele),
            input_token=usage.get("input_tokens", 0) or 0,
            output_token=usage.get("output_tokens", 0) or 0,
            id_process=self.ID_PROCESS,
            origine="qc-caracterisation",
            etat=1 if ok else 2,
            retour_erreur="" if ok else (produit.get("erreur") or produit["statut"]),
            cache_hit_token=usage.get("cache_read_input_tokens", 0) or 0,
            is_batch=True,
        )

    async def _produit_resultat(
        self,
        id_categorie: str,
        id_produit: str,
        classe: Dict[str, Any],
        jeu_carac_dict: Dict[Any, Dict]
    ) -> Dict[str, Any]:
        """Résultat d'un produit : réponse analysée et post-traitée si elle est complète."""
        produit = {
            "id_produit": id_produit,
            "custom_id": classe["custom_id"],
            "statut": classe["statut"],
            "stop_reason": classe["stop_reason"],
            "usage": classe["usage"],
            "cout_usd": round(cout_usage(classe["usage"]), 8),
        }
        if classe["statut"] == "ok":
            try:
                liste = self.generateur._analyser_reponse(classe["texte"].strip())
            except Exception as e:
                produit.update(statut="json_illisible", erreur=str(e))
            else:
                if not isinstance(liste, list):
                    produit["statut"] = "reponse_non_liste"
                else:
                    try:
                        produit["caracteristiques"] = await self.generateur._post_traiter(
                            liste, jeu_carac_dict, id_categorie)
                    except Exception as e:
                        produit.update(statut="erreur_post_traitement", erreur=str(e))
        if produit["statut"] == "ok":
            try:
                json.dumps(produit, allow_nan=False)
            except ValueError:
                # NaN / Infinity acceptés par json.loads mais refusés à l'envoi vers le BO.
                produit.pop("caracteristiques", None)
                produit.update(statut="json_illisible", erreur="valeur hors JSON (NaN ou Infinity)")
        if classe["erreur"]:
            produit["erreur"] = classe["erreur"]
        if produit["statut"] != "ok" and classe["texte"]:
            produit["texte_brut"] = classe["texte"]
        return produit

    # ---------------------------------------------------------------- BO, mail

    async def _sauver_manifeste(self, manifeste: Dict[str, Any]) -> bool:
        manifeste["date_maj"] = _maintenant_iso()
        reponse = await self.api_client.post(
            "caracterisation", "produit_bo_batch", "manifest_save",
            {"id_lot": manifeste["id_lot"], "manifest": manifeste})
        ok = isinstance(reponse, dict) and bool(reponse.get("ok"))
        if not ok:
            logger.error(f"Lot {manifeste['id_lot']} : manifeste « {manifeste['etat']} » non enregistré sur le BO")
        return ok

    async def mail_erreur(self, id_categorie: str, message: str, detail: Optional[Dict[str, Any]] = None) -> None:
        """Mail d'erreur de l'étape 15 : statut PSI 2, la catégorie est relancée par le cron suivant."""
        await self.api_client.post("caracterisation", "mail", "error", {
            "id_categorie": id_categorie,
            "etape": self.ETAPE_BO,
            "error_message": f"{self.PREFIXE_MAIL} {message}",
            "error_detail": detail or {},
            "tracking_file": "",
            # "test": 1,  # phase de test : statut PSI inchangé
        })

    async def mail_succes(self, id_categorie: str, total: int) -> None:
        """Mail de succès de l'étape 15 (statut PSI 1), regroupé dans le récap quotidien."""
        await self.api_client.post("caracterisation", "mail", "success", {
            "id_categorie": id_categorie,
            "etape": self.ETAPE_BO,
            "tracking_file": "",
            "total_processed": total,
        })
