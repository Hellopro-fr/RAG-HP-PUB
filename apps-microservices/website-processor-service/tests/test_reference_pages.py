"""Pages sans <main> : pages témoins du site, lignes retirées, et erreurs qui ne doivent perdre aucune page (A831).

Redis est remplacé par fakeredis, scripts Lua compris : pip install pytest pytest-asyncio "fakeredis[lua]"
"""

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
import redis

from website_processor_service.core import processor, redis_manager as redis_manager_module
from website_processor_service.core.redis_manager import RedisManager
from website_processor_service.messaging.consumer import Consumer

MENU = "<header><ul><li><a href='/'>Accueil</a></li><li><a href='/silos'>Nos silos</a></li></ul></header>"
FOOTER = "<footer><p>Mentions légales</p></footer>"


@pytest.fixture
def store(monkeypatch):
    """Service branché sur un Redis vide, sans recherche dans Milvus."""
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis_manager_module.redis, "from_url", lambda *args, **kwargs: client)
    monkeypatch.setattr(processor, "redis_manager", RedisManager())
    monkeypatch.setattr(processor, "_check_existing_classification", lambda url, domaine: None)
    return client


def page(*lines, menu=MENU, footer=FOOTER):
    body = "".join(f"<p>{line}</p>" for line in lines)
    return f"<html><body>{menu}<div>{body}</div>{footer}</body></html>"


def message(url, html, page_type=None):
    return {"url": f"https://ex.com{url}", "text": html, "page_type": page_type, "domaine": "ex.com"}


def process(url, html, page_type=None):
    return processor.process_website_data_for_embedding(message(url, html, page_type))


def cleaned(url, html):
    return process(url, html)["data"]["text"]


def send_batch(page_type, *pages):
    """Envoie les pages d'en-tête ou de pied comme l'export : une par une. Rend le résultat de la dernière."""
    return [process(url, html, page_type) for url, html in pages][-1]


def reference_urls(client):
    (key,) = client.keys("reference_pages:*")
    return [reference["url"].removeprefix("https://ex.com") for reference in json.loads(client.get(key))]


BATCH = [("/t1", page("Témoin un")), ("/t2", page("Témoin deux")), ("/t3", page("Témoin trois"))]


def test_header_batch_becomes_the_reference_pages(store):
    assert send_batch("header", *BATCH)["data"]["page_type"] == "header"

    assert reference_urls(store) == ["/t1", "/t2", "/t3"]
    assert cleaned("/silo", page("Silo 500 L")) == "Silo 500 L"


def test_two_site_pages_complete_the_batch(store):
    send_batch("header", *BATCH)
    for i in range(1, 5):
        cleaned(f"/p{i}", page(f"Page {i}"))

    assert reference_urls(store) == ["/t1", "/t2", "/t3", "/p1", "/p2"]


def test_line_seen_on_two_references_goes_line_seen_on_one_stays(store):
    send_batch("header", ("/t1", page("Garantie", "Livraison")), ("/t2", page("Garantie")), ("/t3", page("Témoin trois")))
    cleaned("/p1", page("Page 1"))
    cleaned("/p2", page("Page 2"))  # les cinq places sont prises : /silo n'est pas un témoin

    assert cleaned("/silo", page("Silo", "Garantie", "Livraison")) == "Silo Livraison"


def test_references_are_set_even_when_no_header_is_found(store):
    with pytest.raises(processor.BatchProcessingError):
        send_batch("header", *[(f"/t{i}", page(f"Témoin {i}", menu="", footer="")) for i in "123"])

    assert reference_urls(store) == ["/t1", "/t2", "/t3"]


def test_new_batch_replaces_the_reference_pages(store):
    send_batch("header", *BATCH)
    cleaned("/p1", page("Page 1"))
    new_menu, new_footer = "<header><p>Nouveau menu</p></header>", "<footer><p>Nouveau pied</p></footer>"
    send_batch("footer", *[(f"/n{i}", page(f"Neuf {i}", menu=new_menu, footer=new_footer)) for i in "123"])

    assert reference_urls(store) == ["/n1", "/n2", "/n3"]
    assert cleaned("/silo", page("Silo", menu=new_menu)) == "Silo Mentions légales"


def test_without_batch_the_first_five_pages_are_the_references(store):
    for i in range(1, 8):
        cleaned(f"/p{i}", page(f"Page {i}"))

    assert reference_urls(store) == ["/p1", "/p2", "/p3", "/p4", "/p5"]


def test_one_page_site_loses_nothing(store):
    whole = "* [Accueil](/) * [Nos silos](/silos) Silo 500 L Mentions légales"

    assert cleaned("/", page("Silo 500 L")) == whole
    assert cleaned("/", page("Silo 500 L")) == whole  # même adresse, reçue deux fois : une seule page


def test_page_sent_again_with_a_changed_text_counts_once(store):
    """Comptée à part de son ancienne version, elle perdrait tout ce que les deux ont en commun."""
    cleaned("/", page("Silo 500 L", "Promotion de novembre"))

    assert cleaned("/", page("Silo 500 L", "Promotion de décembre")) == (
        "* [Accueil](/) * [Nos silos](/silos) Silo 500 L Promotion de décembre Mentions légales")
    assert reference_urls(store) == ["/"]


def test_two_page_site(store):
    """La première page passe avant d'avoir un témoin : elle garde ses menus. La seconde les perd."""
    assert cleaned("/", page("Bienvenue")) == "* [Accueil](/) * [Nos silos](/silos) Bienvenue Mentions légales"
    assert cleaned("/silos", page("Silo 500 L")) == "Silo 500 L"


def test_two_identical_pages_are_not_emptied(store):
    """kolys.fr : « / » et « /index.php » ont le même contenu. Elles comptent pour une."""
    whole = "* [Accueil](/) * [Nos silos](/silos) Silo 500 L Mentions légales"

    assert cleaned("/", page("Silo 500 L")) == whole
    assert cleaned("/index.php", page("Silo 500 L")) == whole
    assert reference_urls(store) == ["/"]


def test_two_identical_pages_of_a_batch_count_once(store):
    send_batch("header", ("/", page("Bienvenue")), ("/index.php", page("Bienvenue")), ("/t3", page("Témoin trois")))

    assert len(reference_urls(store)) == 2
    assert cleaned("/accueil", page("Bienvenue")) == "Bienvenue"


def test_multilingual_site(store):
    """Le menu d'une langue part dès que deux témoins sont dans cette langue ; avant, il reste, sans perte de contenu."""
    english = {"menu": "<header><p>Home</p><p>Our silos</p></header>", "footer": "<footer><p>Legal notice</p></footer>"}
    german = {"menu": "<header><p>Startseite</p></header>", "footer": ""}
    send_batch("header", ("/fr/1", page("Un")), ("/fr/2", page("Deux")), ("/en/1", page("One", **english)))

    assert cleaned("/fr/silo", page("Silo 500 L")) == "Silo 500 L"
    # /fr/silo puis /en/silo complètent les témoins : à partir de là, deux témoins sont en anglais.
    assert cleaned("/en/silo", page("500 L silo", **english)) == "500 L silo"
    assert cleaned("/en/tank", page("Water tank", **english)) == "Water tank"
    assert cleaned("/de/tank", page("Wassertank", **german)) == "Startseite Wassertank"


def test_page_with_main_is_neither_compared_nor_kept_as_reference(store):
    html = f"<html><body>{MENU}<main><p>Silo 500 L</p></main>{FOOTER}</body></html>"

    assert cleaned("/silo", html) == "Silo 500 L"
    assert store.keys("*") == []


def test_references_last_seven_days_pushed_back_by_each_page(store):
    send_batch("header", *BATCH)
    (key,) = store.keys("reference_pages:*")
    assert store.ttl(key) == 7 * 86400

    store.expire(key, 60)
    cleaned("/silo", page("Silo 500 L"))
    assert store.ttl(key) == 7 * 86400


def test_redis_only_holds_fingerprints(store):
    cleaned("/p1", page("Silo 500 L"))
    (key,) = store.keys("reference_pages:*")

    assert "silo" not in store.get(key).lower()


# --- Une erreur sur les témoins ne fait perdre aucune page (condition 1 de la revue) ---

def _fail(*args, **kwargs):
    raise redis.ConnectionError("connection refused")


def test_redis_down_page_goes_through_whole(store, monkeypatch, caplog):
    send_batch("header", *BATCH)
    monkeypatch.setattr(processor.redis_manager, "reference_page_script", _fail)

    with caplog.at_level(logging.ERROR):
        assert cleaned("/silo", page("Silo 500 L")) == "* [Accueil](/) * [Nos silos](/silos) Silo 500 L Mentions légales"
    assert "connection refused" in caplog.text and "https://ex.com/silo" in caplog.text


def test_unreadable_references_page_goes_through_whole(store, caplog):
    send_batch("header", *BATCH)
    (key,) = store.keys("reference_pages:*")
    store.set(key, "not JSON")

    with caplog.at_level(logging.ERROR):
        assert "Silo 500 L" in cleaned("/silo", page("Silo 500 L"))
    assert "https://ex.com/silo" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("target, name", [
    (processor.TrafilaturaHp, "line_keys"),    # calcul des lignes
    (RedisManager, "set_reference_pages"),     # écriture dans Redis
])
async def test_error_once_the_batch_left_redis_loses_no_page(store, monkeypatch, caplog, target, name):
    """Les témoins sont calculés alors que le lot est déjà sorti de Redis et ses 2 premières pages acquittées :
    une erreur à ce moment ne doit ni les faire disparaître, ni envoyer le lot en DLQ."""
    monkeypatch.setattr(target, name, _fail)
    publisher = MagicMock(publish_message=AsyncMock())
    consumer = Consumer(connection=MagicMock(), publisher=publisher)
    consumer._send_to_dlq = AsyncMock()
    received = []
    for url, html in BATCH:
        body = json.dumps({"data": message(url, html, "header")}).encode()
        received.append(MagicMock(body=body, headers={}, ack=AsyncMock(), nack=AsyncMock()))
        with caplog.at_level(logging.ERROR):
            await consumer._process_message_task(received[-1])

    publisher.publish_message.assert_awaited_once()
    sent = publisher.publish_message.await_args.args[0]
    assert sent["data"]["page_type"] == "header" and "Accueil" in sent["data"]["text"]
    assert all(msg.ack.await_count == 1 and msg.nack.await_count == 0 for msg in received)
    consumer._send_to_dlq.assert_not_awaited()
    assert "connection refused" in caplog.text
