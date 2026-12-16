"""
Caractérisation produit BO par lots (Message Batches Claude) — phase de test.

Reçoit les catégories du 3e consumer (consumer_batch_bo), range leurs produits dans des
fichiers de lot (entre CLAUDE_BATCH_MIN_REQUESTS et CLAUDE_BATCH_MAX_REQUESTS requêtes),
crée chaque fichier chez Anthropic, puis enregistre les résultats en JSON sur le BO
(caracterisation/produit_bo_batch_test). Rien n'est écrit dans _cpb, _cvpb, _hcpb ni
process_status_ia ; aucun reset.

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

    Au-delà de `maximum`, le fichier part à `maximum` et le reste ouvre le fichier suivant ;
    dès que `minimum` est atteint, le fichier part. Le fichier encore ouvert part à
    l'inactivité (vider_si_inactif).

    Returns:
        Tuple (fichiers prêts à envoyer, nouveau fichier ouvert)
    """
    courant = list(ouvert) + list(nouveaux)
    prets = []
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
    """Caractérisation produit BO par lots Claude (test : résultats en JSON sur le BO)."""

    PROMPT_CARACTERISATION_ID = CaracterisationProduitGenerator.PROMPT_CARACTERISATION_ID
    ETAPE_BO = CaracterisationProduitGenerator.ETAPE_BO
    PREFIXE_MAIL = "[TEST lot Haiku]"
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
        if is_reset:
            logger.info(f"[CAT-{id_categorie}] is_reset ignoré : pas de reset en mode test lot")
        if await self._rattacher_si_connue(id_categorie, poignee):
            return

        elements = await self._preparer(id_categorie)
        if not elements:
            logger.info(f"[CAT-{id_categorie}] aucun produit déjà caractérisé : message acquitté")
            await self._acquitter(poignee, id_categorie)
            return

        async with self._verrou:
            # Un message en double a pu enregistrer la catégorie pendant la préparation.
            if await self._rattacher_si_connue(id_categorie, poignee):
                return
            self._categories[id_categorie] = EtatCategorie(
                poignees=[poignee], restants={e.custom_id for e in elements})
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

    async def _preparer(self, id_categorie: str) -> List[Element]:
        """Lectures BO (aucune écriture) et une requête par produit tiré (get forcé `test`)."""
        info = await self.api_client.post("category", "info", "get", {"id_categorie": id_categorie})
        if not info:
            raise ValueError(f"Catégorie {id_categorie} non trouvée")
        prompt = await utils.get_prompt(self.PROMPT_CARACTERISATION_ID)
        if not prompt or not prompt.get("contenu_prompt"):
            raise Exception(f"Impossible de charger le prompt {self.PROMPT_CARACTERISATION_ID}")
        caracteristiques_for_llm, _ = await self.generateur._charger_jeu(id_categorie, test=True)
        produits = await self.api_client.post(
            "caracterisation", "produits_bo", "get",
            {"id_categorie": id_categorie, "source": "bo", "test": 1})
        if produits is None:
            raise Exception(f"Produits BO indisponibles pour la catégorie {id_categorie}")

        nom_rubrique = info.get("nom_rubrique", "")
        description_categorie = info.get("description", "")
        elements: List[Element] = []
        vus: Set[str] = set()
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
        return elements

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
        """Crée le lot d'un fichier (un à la fois par pod), puis acquitte les catégories complètes."""
        async with self._verrou_creation:
            cree = await self._creer_lot(fichier)
        if cree:
            await self._marquer_envoyes(fichier)

    async def _creer_lot(self, fichier: List[Element]) -> bool:
        """
        Attend une place sous le plafond, écrit le manifeste sur le BO, crée le lot (jamais
        rejoué par le SDK : max_retries=0), puis publie son suivi. Une erreur de création,
        même réseau ou 5xx, compte comme un échec : un lot créé quand même est payé en double
        (environ 0,09 $ pour 50 requêtes), mais aucune catégorie n'est perdue.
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
            return False
        try:
            lot = await self._client().with_options(max_retries=0).messages.batches.create(
                requests=[element.requete for element in fichier])
        except Exception as e:
            logger.error(f"Lot {manifeste['id_lot']} : création refusée ({e})")
            manifeste.update(etat="echec_creation", erreur=str(e))
            await self._sauver_manifeste(manifeste)
            await self._echouer_fichier(fichier, EchecCreationLot(str(e)))
            return False
        manifeste.update(etat="envoye", batch_id=lot.id, date_envoi=_maintenant_iso())
        await self._sauver_manifeste(manifeste)
        logger.info(f"Lot {manifeste['id_lot']} créé : {lot.id} ({len(fichier)} requête(s))")
        await self._publier_premier_suivi(manifeste)
        return True

    async def _attendre_place(self) -> None:
        """Attend que les lots en cours chez Anthropic (manifestes « envoye », tous pods) passent sous le plafond."""
        while True:
            en_cours = await self.api_client.post(
                "caracterisation", "produit_bo_batch_test", "manifest_list", {"etats": ["envoye"]})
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
        manifeste.update(etat="suivi_non_publie", erreur=f"suivi non publié : {derniere}")
        await self._sauver_manifeste(manifeste)
        await self.mail_erreur(
            next(iter(manifeste["categories"])),
            f"lot {manifeste['id_lot']} ({manifeste['batch_id']}) créé, mais son suivi n'a pas pu être publié : "
            f"résultats à récupérer à la main ({derniere})")

    async def _marquer_envoyes(self, fichier: List[Element]) -> None:
        """Retire les produits envoyés ; acquitte chaque catégorie dont tous les produits sont partis."""
        a_acquitter = []
        async with self._verrou:
            for id_categorie in categories_du_fichier(fichier):
                etat = self._categories.get(id_categorie)
                if etat is None:
                    continue
                etat.restants -= {e.custom_id for e in fichier if e.id_categorie == id_categorie}
                if etat.envoyee:
                    a_acquitter.extend((poignee, id_categorie) for poignee in etat.poignees)
                    del self._categories[id_categorie]
                    self._envoyees[id_categorie] = self.horloge()
        for poignee, id_categorie in a_acquitter:
            await self._acquitter(poignee, id_categorie)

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

        enregistrees = set(suivi.get("categories_enregistrees", []))
        anomalies: Dict[str, int] = {}
        nb_traites = 0
        for id_categorie, ids_produits in manifeste["categories"].items():
            if id_categorie in enregistrees:
                continue
            try:
                _, jeu_carac_dict = await self.generateur._charger_jeu(id_categorie, test=True)
            except Exception as e:
                logger.error(f"Lot {id_lot} : jeu de la catégorie {id_categorie} indisponible ({e})")
                continue
            produits = []
            for id_produit in ids_produits:
                custom_id = custom_id_produit(id_categorie, id_produit)
                classe = classes.get(custom_id) or {"custom_id": custom_id, "statut": "absent",
                                                    "stop_reason": None, "texte": "", "usage": None, "erreur": None}
                produit = await self._produit_resultat(id_categorie, id_produit, classe, jeu_carac_dict)
                if produit["statut"] != "ok":
                    anomalies[produit["statut"]] = anomalies.get(produit["statut"], 0) + 1
                produits.append(produit)
            nb_traites += len(produits)
            reponse = await self.api_client.post("caracterisation", "produit_bo_batch_test", "save", {
                "id_categorie": id_categorie,
                "id_lot": id_lot,
                "batch_id": batch_id,
                "modele": manifeste.get("modele", self.reglages.modele),
                "effort": manifeste.get("effort", self.reglages.effort),
                "produits": produits,
                "totaux": totaux(produits),
            })
            if isinstance(reponse, dict) and reponse.get("ok"):
                enregistrees.add(id_categorie)
            else:
                logger.error(f"Lot {id_lot} : résultats de la catégorie {id_categorie} non enregistrés sur le BO")

        suivi["categories_enregistrees"] = [c for c in manifeste["categories"] if c in enregistrees]
        if anomalies and not manifeste.get("mail_envoye"):
            await self.mail_erreur(
                next(iter(manifeste["categories"])),
                f"lot {id_lot} ({batch_id}) : {sum(anomalies.values())} requête(s) non abouties sur {nb_traites}",
                {"statuts": anomalies, "categories": list(manifeste["categories"])})
            manifeste["mail_envoye"] = True
        manquantes = [c for c in manifeste["categories"] if c not in enregistrees]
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
        manifeste = suivi["manifeste"]
        manifeste["etat"] = etat
        if erreur:
            manifeste["erreur"] = erreur
            await self.mail_erreur(next(iter(manifeste["categories"])),
                                   f"lot {manifeste['id_lot']} ({manifeste['batch_id']}) : {erreur}")
        await self._sauver_manifeste(manifeste)
        logger.info(f"Lot {manifeste['id_lot']} ({manifeste['batch_id']}) : {etat}")

    async def _produit_resultat(
        self,
        id_categorie: str,
        id_produit: str,
        classe: Dict[str, Any],
        jeu_carac_dict: Dict[Any, Dict]
    ) -> Dict[str, Any]:
        """Résultat d'un produit pour le JSON : réponse analysée et post-traitée si elle est complète."""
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
            "caracterisation", "produit_bo_batch_test", "manifest_save",
            {"id_lot": manifeste["id_lot"], "manifest": manifeste})
        ok = isinstance(reponse, dict) and bool(reponse.get("ok"))
        if not ok:
            logger.error(f"Lot {manifeste['id_lot']} : manifeste « {manifeste['etat']} » non enregistré sur le BO")
        return ok

    async def mail_erreur(self, id_categorie: str, message: str, detail: Optional[Dict[str, Any]] = None) -> None:
        """Mail d'erreur de l'étape 15, sans mise à jour du statut PSI (paramètre `test`)."""
        await self.api_client.post("caracterisation", "mail", "error", {
            "id_categorie": id_categorie,
            "etape": self.ETAPE_BO,
            "error_message": f"{self.PREFIXE_MAIL} {message}",
            "error_detail": detail or {},
            "tracking_file": "",
            "test": 1,
        })
