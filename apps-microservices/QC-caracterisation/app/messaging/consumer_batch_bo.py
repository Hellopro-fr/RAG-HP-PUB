import json
import logging
import asyncio
from typing import Any, Dict, Optional, Set
from urllib.parse import urlparse
import aio_pika
from aio_pika.abc import AbstractIncomingMessage
from aio_pika.exceptions import ChannelInvalidStateError, MessageProcessError

from common_utils.autres.DLQPropertiesAsync import DLQPropertiesAsync as DLQProperties
from app.core.credentials import settings
from app.core.caracterisation_produit_batch import CaracterisationProduitBatch, EchecCreationLot

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

MAX_RETRIES = 3
RETRY_TTL_MS = 30000
# Un message de catégorie reste non acquitté jusqu'à la création de son lot, parfois jusqu'à
# la fin d'un des lots en cours (24 h au plus chez Anthropic) : 25 h avant que RabbitMQ ne
# coupe le canal. Fixé à la création de la file.
CONSUMER_TIMEOUT_MS = 90_000_000
PREFETCH_SUIVI = 2  # lots dont les résultats sont traités en même temps par un pod
PAUSE_REPRISE_S = 1.0


class PoigneeMessage:
    """Message RabbitMQ d'une catégorie, acquitté ou renvoyé par le cœur batch au bon moment."""

    def __init__(self, consumer: "ConsumerBatchBO", message: AbstractIncomingMessage, id_categorie: str):
        self.consumer = consumer
        self.message = message
        self.id_categorie = id_categorie

    async def acquitter(self):
        """Tous les produits de la catégorie sont partis chez Anthropic."""
        try:
            await self.message.ack()
        except (ChannelInvalidStateError, MessageProcessError) as e:
            # Canal fermé depuis la livraison : RabbitMQ a remis le message en file et sa
            # relivraison est rattachée à la même catégorie.
            logger.warning(f"[CAT-{self.id_categorie}] acquittement impossible ({e.__class__.__name__}) : message déjà remis en file")

    async def echouer(self, exc: Exception):
        """Le fichier de la catégorie n'a pas pu être créé : retry puis DLQ."""
        await self.consumer._echec(self.message, exc, self.id_categorie)


class ConsumerBatchBO:
    """Async Consumer de la caractérisation produit BO par lots Claude (étape 15, lancée par le cron BO).

    Troisième consumer du service, indépendant de consumer (step 7) et de consumer_bo :
    - écoute sa propre routing key (qc.caracterisation_batch_bo.start), qu'aucun autre
      code ne consomme,
    - pas de pause pendant les heures pleines DeepSeek : le tarif des lots Claude ne dépend
      pas de l'heure,
    - n'acquitte PAS en fin de traitement : le cœur batch acquitte quand le fichier qui
      contient la catégorie a été créé chez Anthropic (PoigneeMessage),
    - lit aussi la file de suivi des lots (qc.caracterisation_batch_bo.suivi) : chaque
      message y est traité par un seul pod, et revient par la file d'attente tant que le
      lot n'est pas fini. Plusieurs pods peuvent donc tourner ensemble.
    """

    def __init__(self, batch: Optional[CaracterisationProduitBatch] = None):
        self.connection = None
        self.channel = None
        self.canal_suivi = None
        self.queue = None
        self.file_suivi = None
        self.batch = batch or CaracterisationProduitBatch(publier_suivi=self.publier_suivi)
        self.semaphore = asyncio.Semaphore(settings.CLAUDE_BATCH_PREFETCH)
        self.semaphore_suivi = asyncio.Semaphore(PREFETCH_SUIVI)
        self._active_tasks: Set[asyncio.Task] = set()

        self.exchange_name = 'qc_pipeline_exchange'
        self.routing_key = 'qc.caracterisation_batch_bo.start'
        self.queue_name = 'qc_caracterisation_batch_bo_queue'
        self.retry_exchange = 'qc_retry_exchange'
        self.retry_queue_name = f'{self.queue_name}_retry'
        self.dead_letter_exchange = 'qc_dead_letter_exchange'
        self.dead_letter_queue_name = f'{self.queue_name}_dlq'
        self.routing_key_suivi = 'qc.caracterisation_batch_bo.suivi'
        self.queue_suivi_name = 'qc_caracterisation_batch_bo_suivi_queue'
        self.queue_attente_name = 'qc_caracterisation_batch_bo_suivi_attente'

    async def connect(self):
        logger.info(f"Connecting to RabbitMQ at {urlparse(settings.RABBITMQ_URL).hostname}")
        self.connection = await aio_pika.connect_robust(settings.RABBITMQ_URL)
        self.channel = await self.connection.channel()
        await self.channel.set_qos(prefetch_count=settings.CLAUDE_BATCH_PREFETCH)
        self.canal_suivi = await self.connection.channel()
        await self.canal_suivi.set_qos(prefetch_count=PREFETCH_SUIVI)
        await self._setup_infrastructure()
        logger.info("✅ QC-Caracterisation-Batch-BO Consumer initialized (lots Claude)")

    async def _setup_infrastructure(self):
        dlq_exchange = await self.channel.declare_exchange(self.dead_letter_exchange, aio_pika.ExchangeType.TOPIC, durable=True)
        dlq_queue = await self.channel.declare_queue(self.dead_letter_queue_name, durable=True)
        await dlq_queue.bind(dlq_exchange, routing_key=self.routing_key)
        retry_exchange = await self.channel.declare_exchange(self.retry_exchange, aio_pika.ExchangeType.TOPIC, durable=True)
        retry_queue = await self.channel.declare_queue(self.retry_queue_name, durable=True,
            arguments={"x-message-ttl": RETRY_TTL_MS, "x-dead-letter-exchange": self.exchange_name, "x-dead-letter-routing-key": self.routing_key})
        await retry_queue.bind(retry_exchange, routing_key=self.routing_key)
        main_exchange = await self.channel.declare_exchange(self.exchange_name, aio_pika.ExchangeType.TOPIC, durable=True)
        self.queue = await self.channel.declare_queue(self.queue_name, durable=True,
            arguments={"x-dead-letter-exchange": self.retry_exchange, "x-dead-letter-routing-key": self.routing_key, "x-consumer-timeout": CONSUMER_TIMEOUT_MS})
        await self.queue.bind(main_exchange, routing_key=self.routing_key)

        suivi_exchange = await self.canal_suivi.declare_exchange(self.exchange_name, aio_pika.ExchangeType.TOPIC, durable=True)
        self.file_suivi = await self.canal_suivi.declare_queue(self.queue_suivi_name, durable=True)
        await self.file_suivi.bind(suivi_exchange, routing_key=self.routing_key_suivi)
        # File d'attente sans consumer : chaque message y expire après son délai, puis revient
        # dans la file de suivi.
        await self.canal_suivi.declare_queue(self.queue_attente_name, durable=True,
            arguments={"x-dead-letter-exchange": self.exchange_name, "x-dead-letter-routing-key": self.routing_key_suivi})

    async def publier_suivi(self, suivi: Dict[str, Any], delai_s: float):
        """Remet le suivi d'un lot dans la file de suivi après delai_s secondes."""
        await self.canal_suivi.default_exchange.publish(
            aio_pika.Message(body=json.dumps(suivi).encode(), delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                             expiration=delai_s),
            routing_key=self.queue_attente_name
        )

    def _get_retry_count(self, message: AbstractIncomingMessage) -> int:
        headers = message.headers
        if headers and "x-death" in headers:
            for death in headers["x-death"]:
                if death.get("queue") == self.retry_queue_name:
                    return death.get("count", 0)
        return 0

    def _is_transient_error(self, exception: Exception) -> bool:
        if isinstance(exception, (aio_pika.exceptions.AMQPConnectionError, aio_pika.exceptions.AMQPChannelError, aio_pika.exceptions.ChannelClosed, aio_pika.exceptions.ConnectionClosed)):
            return True
        error_msg = str(exception).lower()
        return any(kw in error_msg for kw in ['timeout', 'connection reset', 'connection refused', 'temporarily unavailable', 'service unavailable', 'timed out', 'network unreachable', 'connection aborted', 'broken pipe', 'eof', 'end of file'])

    async def _acquitter_message(self, message: AbstractIncomingMessage):
        try:
            await message.ack()
        except (ChannelInvalidStateError, MessageProcessError) as e:
            logger.warning(f"Acquittement impossible ({e.__class__.__name__}) : message déjà remis en file")

    async def _vers_dlq(self, message: AbstractIncomingMessage, exc: Exception, retry_count: int):
        headers = DLQProperties.create_dlq_headers(exc, "qc-caracterisation-batch-bo", retry_count, message)
        await self.channel.default_exchange.publish(
            aio_pika.Message(body=message.body, headers=headers, delivery_mode=aio_pika.DeliveryMode.PERSISTENT),
            routing_key=self.dead_letter_queue_name
        )
        await self._acquitter_message(message)

    async def _echec(self, message: AbstractIncomingMessage, exc: Exception, id_categorie: str):
        """Échec d'une catégorie (préparation ou création de son lot) : retry, puis DLQ et mail."""
        retry_count = self._get_retry_count(message)
        logger.error(f"[CAT-{id_categorie}] ❌ Exception batch BO: {exc}")
        reessayable = isinstance(exc, EchecCreationLot) or self._is_transient_error(exc)
        if reessayable and retry_count < MAX_RETRIES:
            logger.warning(f"[CAT-{id_categorie}] ⚠️ Nouvel essai batch BO prévu ({retry_count + 1}/{MAX_RETRIES})")
            try:
                await message.nack(requeue=False)
            except (ChannelInvalidStateError, MessageProcessError) as e:
                logger.warning(f"[CAT-{id_categorie}] renvoi impossible ({e.__class__.__name__}) : message déjà remis en file")
            return
        logger.error(f"[CAT-{id_categorie}] ❌ Échec définitif batch BO après {retry_count + 1} tentative(s)")
        await self._vers_dlq(message, exc, retry_count)
        await self.batch.mail_erreur(
            id_categorie, f"catégorie {id_categorie} en DLQ après {retry_count + 1} tentative(s) : {exc}")

    async def process_message(self, message: AbstractIncomingMessage):
        """Transmet la catégorie au cœur batch, sans acquitter le message (voir PoigneeMessage)."""
        try:
            data = json.loads(message.body.decode())
            id_categorie = data.get('id_categorie')
            if not id_categorie:
                raise ValueError("id_categorie manquant dans le message.")
            id_categorie = str(id_categorie)
            is_reset = bool(data.get('is_reset', False))
        except (json.JSONDecodeError, ValueError, AttributeError) as e:
            logger.error(f"❌ Erreur permanente (parsing) batch BO: {e}")
            await self._vers_dlq(message, e, 0)
            return

        logger.info(f"[CAT-{id_categorie}] 📥 Catégorie reçue pour la caractérisation par lots")
        try:
            await self.batch.ajouter_categorie(id_categorie, is_reset, PoigneeMessage(self, message, id_categorie))
        except Exception as e:
            await self._echec(message, e, id_categorie)

    async def process_suivi(self, message: AbstractIncomingMessage):
        """Suivi d'un lot : acquitté une fois traité ou republié ; si la republication échoue, RabbitMQ le relivre."""
        try:
            suivi = json.loads(message.body.decode())
            manifeste = suivi["manifeste"]
            id_lot = manifeste["id_lot"]
        except (json.JSONDecodeError, ValueError, KeyError, TypeError) as e:
            logger.error(f"❌ Message de suivi illisible, ignoré : {e}")
            await self._acquitter_message(message)
            return
        try:
            await self.batch.suivre_lot(suivi)
        except Exception as e:
            logger.exception(f"Lot {id_lot} : erreur pendant le suivi")
            suivi["erreurs_suivi"] = suivi.get("erreurs_suivi", 0) + 1
            if suivi["erreurs_suivi"] < CaracterisationProduitBatch.MAX_ERREURS_SUIVI:
                await self.publier_suivi(suivi, settings.CLAUDE_BATCH_POLL_SECONDS)
            else:
                # await self.batch.mail_erreur(
                #     next(iter(manifeste.get("categories") or {}), ""),
                #     f"lot {id_lot} ({manifeste.get('batch_id')}) : suivi abandonné après {suivi['erreurs_suivi']} erreurs ({e})")  # phase de test
                # Toutes les catégories du lot finissent en erreur (PSI 2), relancées par le cron suivant
                await self.batch.clore_en_echec(
                    suivi, f"suivi abandonné après {suivi['erreurs_suivi']} erreurs ({e})")
        await self._acquitter_message(message)

    async def _traiter(self, message: AbstractIncomingMessage, semaphore: asyncio.Semaphore, traitement):
        task = asyncio.current_task()
        self._active_tasks.add(task)
        try:
            async with semaphore:
                await traitement(message)
        except Exception:
            logger.exception("Lots Claude : erreur pendant le traitement d'un message")
        finally:
            self._active_tasks.discard(task)

    async def _consommer(self, queue, semaphore: asyncio.Semaphore, traitement, nom: str):
        while True:
            async with queue.iterator() as queue_iter:
                async for message in queue_iter:
                    asyncio.create_task(self._traiter(message, semaphore, traitement))
            # L'itérateur robuste s'arrête après une longue coupure : la lecture reprend.
            logger.warning(f"Lecture de {nom} interrompue : reprise")
            await asyncio.sleep(PAUSE_REPRISE_S)

    async def start_consuming(self):
        await self.connect()
        await self.batch.demarrer()
        logger.info(f"👂 QC-Caracterisation-Batch-BO: En attente sur {self.queue_name} et {self.queue_suivi_name} (sans pause DeepSeek)")
        logger.info(f"🚀 Configuration: prefetch={settings.CLAUDE_BATCH_PREFETCH}, suivi={PREFETCH_SUIVI}")
        await asyncio.gather(
            self._consommer(self.queue, self.semaphore, self.process_message, self.queue_name),
            self._consommer(self.file_suivi, self.semaphore_suivi, self.process_suivi, self.queue_suivi_name),
        )

    async def close(self):
        # Une tâche peut attendre une place libre (lots en cours) : on l'annule, son message
        # non acquitté revient en file.
        for task in self._active_tasks:
            task.cancel()
        await asyncio.gather(*self._active_tasks, return_exceptions=True)
        await self.batch.fermer()
        if self.connection:
            await self.connection.close()
