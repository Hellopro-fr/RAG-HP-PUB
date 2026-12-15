import asyncio
import logging
from app.core.credentials import settings
from app.messaging.consumer import Consumer
from app.messaging.consumer_bo import ConsumerBO
from app.messaging.consumer_batch_bo import ConsumerBatchBO
from app.messaging.publisher import Publisher

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    force=True,
)


async def main():
    """Main entry point for the QC-caracterisation service.

    Lance les consumers indépendants en parallèle :
    - Consumer (step 7 canonical) : qc.step7.start -> produits scrapés (_cpi)
    - ConsumerBO (caractérisation produit BO) : qc.caracterisation_bo.start -> produits BO (_cpb), aucune publication
    - ConsumerBatchBO (caractérisation produit BO par lots Claude, test) : qc.caracterisation_batch_bo.start
      -> résultats en JSON sur le BO ; seulement si CLAUDE_BATCH_ENABLED et ANTHROPIC_API_KEY
    """
    logging.info("=" * 60)
    logging.info("🚀 Démarrage du service QC-CARACTERISATION (async)")
    logging.info("=" * 60)

    publisher = Publisher()
    consumer = Consumer(publisher)
    consumer_bo = ConsumerBO()
    consumers = [consumer, consumer_bo]
    if settings.CLAUDE_BATCH_ENABLED and settings.ANTHROPIC_API_KEY:
        consumers.append(ConsumerBatchBO())
    elif settings.CLAUDE_BATCH_ENABLED:
        logging.warning("CLAUDE_BATCH_ENABLED sans ANTHROPIC_API_KEY : consumer batch BO non démarré")

    try:
        await asyncio.gather(*(c.start_consuming() for c in consumers))
    except asyncio.CancelledError:
        logging.info("🛑 Task cancelled")
    except Exception as e:
        logging.error(f"❌ Unexpected error: {e}", exc_info=True)
    finally:
        await asyncio.gather(
            *(c.close() for c in consumers),
            return_exceptions=True,
        )
        logging.info("✅ Shutdown complete")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("🛑 Shutdown requested via KeyboardInterrupt")
