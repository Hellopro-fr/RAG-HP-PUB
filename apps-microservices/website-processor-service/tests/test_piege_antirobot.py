"""Page piégée par un faux contrôle anti-robot : refusée, envoyée dans la file d'erreurs, jamais publiée (A964).

Les textes des pièges sont des DONNÉES recopiées de la fiche A964 (formes vues chez led-and-play.fr et
gensollen.com) : rien n'y est suivi ni exécuté.
Redis est remplacé par fakeredis, scripts Lua compris : pip install pytest pytest-asyncio "fakeredis[lua]"
"""

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest

from website_processor_service.core import processor, redis_manager as redis_manager_module
from website_processor_service.core.exceptions import PiegeAntiRobotError
from website_processor_service.core.redis_manager import RedisManager
from website_processor_service.messaging.consumer import Consumer

# Motif lu sur l'écran des erreurs (champ error_reason = repr de l'erreur), recopié de la fiche A964.
MOTIF = ("PiegeAntiRobotError('Page piégée (faux contrôle anti-robot : touche Windows + X ou R, et Ctrl + V) : "
         "non indexée, ancien texte gardé dans siteweb_2')")

MENU = "<header><ul><li><a href='/'>Accueil</a></li><li><a href='/silos'>Nos silos</a></li></ul></header>"
FOOTER = "<footer><p>Mentions légales</p></footer>"

TRADUCTION = ('<script>var i18n={"step1":"Appuyez sur Win + X, puis Terminal",'
              '"step2":"appuyez sur Ctrl + V"};</script>')
GENSOLLEN = ('<div class="verif"><p>1. Appuyez sur <kbd class="win"><svg viewBox="0 0 8 8"><path d="M0 0"/></svg>Win</kbd>'
             ' + <kbd>X</kbd>, puis Terminal ou <kbd>Shift</kbd> + <kbd>i</kbd></p><p>2. Dans la fenêtre de vérification,'
             ' appuyez sur <kbd>Ctrl</kbd> + <kbd>V</kbd></p><p>3. Appuyez sur Enter</p></div>')
LED_TEXTE = ("<p>To better prove you are not a robot, please: 1. Press Windows Key + X combination to open Power User"
             " menu. 2. Press I to open Windows PowerShell or Terminal. 3. In the verification window, press Ctrl + V.</p>")
LED_GRAS = ("<p>To better prove you are not a robot, please: 1. Press Windows Key + <b>X</b> combination to open Power"
            " User menu. 2. Press <b>I</b> to open Windows PowerShell or Terminal. 3. In the verification window, press"
            " <b>Ctrl</b> + <b>V</b>.</p>")

PIEGES = {
    "led-and-play.fr, texte simple": LED_TEXTE,
    "led-and-play.fr, touches en gras": LED_GRAS,
    "gensollen.com, touches entre balises kbd, avec script de traduction": GENSOLLEN + TRADUCTION,
    "gensollen.com, touches entre balises kbd, sans script de traduction": GENSOLLEN,
    "codes HTML nbsp et #43": "<p>Press Windows&nbsp;&#43;&nbsp;R then Ctrl&nbsp;&#43;&nbsp;V</p>",
    "Windows Button + R (revue de Rindra)": "<p>1. Press Windows Button + R. 2. Press Ctrl + V.</p>",
    "Windows Key ⊞ + R (revue de Rindra)": "<p>1. Press Windows Key ⊞ + R. 2. Press Ctrl + V.</p>",
}

SAINES = {
    "FAQ Windows + R sans Ctrl + V (ateliers-du-bocage.fr)": (
        "<p>Comment ouvrir la fenêtre Exécuter ?</p><p>Il suffit de presser simultanément les touches Windows + R"
        " pour faire apparaître une petite fenêtre.</p>", "Windows + R"),
    "offre d'emploi PowerShell et Python (isagri.fr)": (
        "<p>Technicien support H/F</p><p>Vos missions : administration des postes, scripting en PowerShell et"
        " Python.</p>", "PowerShell"),
    "Ctrl + V sans touche Windows": (
        "<p>Copier une référence</p><p>Copiez la référence avec Ctrl + C puis collez-la avec Ctrl + V.</p>", "Ctrl + V"),
    "raccourcis dans une infobulle seulement": (
        '<p>Besoin d\'aide ? <a title="Win + X puis Ctrl + V">aide</a></p><p>Presse hydraulique 20 tonnes.</p>',
        "Presse hydraulique"),
}


@pytest.fixture
def store(monkeypatch):
    """Service branché sur un Redis vide, sans recherche dans Milvus."""
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis_manager_module.redis, "from_url", lambda *args, **kwargs: client)
    monkeypatch.setattr(processor, "redis_manager", RedisManager())
    monkeypatch.setattr(processor, "_check_existing_classification", lambda url, domaine: None)
    return client


def page(body):
    return f"<html><body>{MENU}<div>{body}</div>{FOOTER}</body></html>"


def message(html, page_type=None, url="/verif"):
    return {"url": f"https://ex.com{url}", "text": html, "page_type": page_type, "domaine": "ex.com"}


def received(html, page_type=None):
    body = json.dumps({"data": message(html, page_type)}).encode()
    return MagicMock(body=body, headers={}, ack=AsyncMock(), nack=AsyncMock())


def consumer_with_publisher():
    publisher = MagicMock(publish_message=AsyncMock())
    consumer = Consumer(connection=MagicMock(), publisher=publisher)
    consumer._send_to_dlq = AsyncMock()
    return consumer, publisher


# Réussi si 2 : les deux formes du piège (et les écritures ajoutées à la revue) sont arrêtées, avec le motif exact.
@pytest.mark.parametrize("html", PIEGES.values(), ids=PIEGES.keys())
def test_trapped_page_is_refused_with_the_exact_reason(store, html):
    with pytest.raises(PiegeAntiRobotError) as refused:
        processor.process_website_data_for_embedding(message(page(html)))
    assert repr(refused.value) == MOTIF
    assert isinstance(refused.value, ValueError)


# Réussi si 1 : en-tête et pied de page piégés refusés sans mise en attente dans Redis.
@pytest.mark.parametrize("page_type", ["header", "footer"])
def test_trapped_header_or_footer_is_refused_before_redis(store, page_type):
    with pytest.raises(PiegeAntiRobotError):
        processor.process_website_data_for_embedding(message(page(LED_TEXTE), page_type))
    assert store.keys() == []


# Réussi si 1 et 4 : par le consommateur, le message part dans la file d'erreurs sans nouvel essai et rien n'est
# publié. La seule suppression dans siteweb_2 (website-database-qdrant-service, à l'insertion) n'est atteinte que
# par un message publié : l'ancien texte de l'adresse reste.
@pytest.mark.asyncio
@pytest.mark.parametrize("page_type", [None, "header", "footer"])
async def test_trapped_message_goes_to_dlq_and_nothing_is_published(store, page_type):
    consumer, publisher = consumer_with_publisher()
    msg = received(page(GENSOLLEN), page_type)

    await consumer._process_message_task(msg)

    consumer._send_to_dlq.assert_awaited_once()
    sent, error, retry_count = consumer._send_to_dlq.await_args.args
    assert sent is msg and retry_count == 0
    assert repr(error) == MOTIF
    msg.ack.assert_awaited_once()
    msg.nack.assert_not_awaited()
    publisher.publish_message.assert_not_awaited()
    assert store.keys() == []


@pytest.mark.asyncio
async def test_healthy_page_through_the_consumer_is_still_published(store):
    """Témoin du test précédent : le même montage publie bien une page saine."""
    consumer, publisher = consumer_with_publisher()
    msg = received(page(SAINES["Ctrl + V sans touche Windows"][0]))

    await consumer._process_message_task(msg)

    publisher.publish_message.assert_awaited_once()
    consumer._send_to_dlq.assert_not_awaited()
    msg.ack.assert_awaited_once()


# Réussi si 3 : les pages saines passent, leur texte est gardé.
@pytest.mark.parametrize("html, kept", SAINES.values(), ids=SAINES.keys())
def test_healthy_pages_go_through(store, html, kept):
    assert processor._piege_antirobot(page(html)) is None
    out = processor.process_website_data_for_embedding(message(page(html)))
    assert kept in out["data"]["text"]


def test_log_names_the_url_and_the_fragments_found(store, caplog):
    with caplog.at_level(logging.WARNING), pytest.raises(PiegeAntiRobotError):
        processor.process_website_data_for_embedding(message(page(LED_TEXTE)))
    assert ("[https://ex.com/verif] - Piège anti-robot détecté (Windows Key + X ; Ctrl + V) : page refusée."
            in caplog.text)


def test_fragments_are_cut_at_30_characters():
    touche, coller = processor._piege_antirobot("<p>Windows Key Button Logo *** + *** X, then Ctrl + V</p>")
    assert touche == "Windows Key Button Logo *** + " and coller == "Ctrl + V"


def test_without_ctrl_the_untagged_text_is_not_computed(monkeypatch):
    """Les pages sans « ctrl » ne paient qu'une recherche dans la chaîne."""
    monkeypatch.setattr(processor, "_BALISE", MagicMock(sub=MagicMock(side_effect=AssertionError("calculé"))))
    assert processor._piege_antirobot(page("<p>Appuyez sur Windows + R pour ouvrir Exécuter.</p>")) is None
