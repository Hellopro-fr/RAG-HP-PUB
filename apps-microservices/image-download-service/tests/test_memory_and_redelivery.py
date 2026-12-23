"""A970 — une image geante ne doit plus tuer le conteneur, ni son message revenir sans fin.

Incident du 2026-12-22 : un produit portant plusieurs JPEG 9449x9449 faisait depasser
la limite de 2 Go des le deuxieme (libvips gardait chaque image decodee dans son cache
d'operations), le conteneur mourait, et RabbitMQ rendait le meme message au suivant.
"""

import asyncio
import importlib
import io
import json
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest
import pyvips
from PIL import Image

from core import image_processor
from core.image_processor import ImageProcessor, estimate_decode_memory


# =============================================================================
# Memoire : cache libvips
# =============================================================================

def _jpeg_bytes(size=(1200, 1200), **save_kwargs):
    buf = io.BytesIO()
    Image.effect_noise(size, 40).convert("RGB").save(buf, "JPEG", **save_kwargs)
    return buf.getvalue()


def test_vips_keeps_no_decoded_image_between_two_images(tmp_path, monkeypatch):
    """Apres traitement, libvips ne garde aucune operation (donc aucune image decodee)."""
    monkeypatch.setattr(image_processor, "LARGE_IMAGE_THRESHOLD", 10)
    processor = ImageProcessor()

    for index in range(3):
        result = processor.process_image_page(
            content=_jpeg_bytes(progressive=True),
            domain="test.com",
            storage_subdir=str(tmp_path),
            filename=f"page-{index:03d}.jpg",
        )
        assert (result["width"], result["height"]) == (800, 800)

    assert pyvips.cache_get_size() == 0


# =============================================================================
# Memoire : estimation avant decodage
# =============================================================================

def _fake_image(fmt, size, mode="RGB", info=None, layer=None):
    return types.SimpleNamespace(format=fmt, size=size, mode=mode, info=info or {}, layer=layer,
                                 getbands=lambda: tuple(mode))


_L444 = [(1, 1, 1, 0), (2, 1, 1, 1), (3, 1, 1, 1)]
_L420 = [(1, 2, 2, 0), (2, 1, 1, 1), (3, 1, 1, 1)]
_LCMYK = [(67, 1, 1, 0), (77, 1, 1, 0), (89, 1, 1, 0), (75, 1, 1, 0)]
_PROG = {"progressive": 1}


@pytest.mark.parametrize("image, measured_mb", [
    # Pics residents mesures le 2026-12-23, depart du processus deduit.
    (_fake_image("JPEG", (9449, 9449), info=_PROG, layer=_L444), 1060),
    (_fake_image("JPEG", (9449, 9449), info=_PROG, layer=_L420), 543),
    (_fake_image("JPEG", (9449, 9449), mode="CMYK", info=_PROG, layer=_LCMYK), 1450),
    (_fake_image("PNG", (8000, 8000), info={"interlace": 1}), 479),
    (_fake_image("GIF", (8000, 8000), mode="P"), 643),
])
def test_estimate_matches_measured_peak(image, measured_mb):
    assert estimate_decode_memory(image) / 2**20 == pytest.approx(measured_mb, rel=0.05)


@pytest.mark.parametrize("image", [
    _fake_image("JPEG", (14400, 14400), layer=_L444),     # mesure : 76 Mo
    _fake_image("PNG", (20000, 20000)),
    _fake_image("PNG", (20000, 20000), info={"interlace": 0}),
    _fake_image("WEBP", (16000, 16000)),                  # mesure 8000x8000 : 42 Mo
])
def test_images_decoded_as_a_stream_are_never_refused(image):
    assert estimate_decode_memory(image) == 0


@pytest.mark.parametrize("size, layer, refused", [
    ((9449, 9449), _L444, False),      # les images de l'incident restent traitees
    ((9449, 9449), _LCMYK, False),
    ((13600, 13600), _L420, False),
    ((13600, 13600), _L444, True),     # mesure : 2 168 Mo, au-dela des 2 Go a elle seule
])
def test_refusal_boundary(size, layer, refused):
    image = _fake_image("JPEG", size, info=_PROG, layer=layer)
    assert (estimate_decode_memory(image) > image_processor.MAX_DECODE_MEMORY) is refused


def test_too_heavy_image_is_refused_before_decoding(tmp_path, monkeypatch):
    """Un vrai JPEG progressif au-dela du budget leve une erreur, sans appel a libvips."""
    monkeypatch.setattr(image_processor, "LARGE_IMAGE_THRESHOLD", 10)
    monkeypatch.setattr(image_processor, "MAX_DECODE_MEMORY", 1_000_000)
    decode = MagicMock()
    monkeypatch.setattr(image_processor.pyvips.Image, "thumbnail_buffer", decode)

    with pytest.raises(ValueError, match="too large to decode"):
        ImageProcessor().process_image_page(
            content=_jpeg_bytes(progressive=True), domain="test.com",
            storage_subdir=str(tmp_path), filename="page-001.jpg",
        )
    decode.assert_not_called()


def test_same_image_not_progressive_is_processed(tmp_path, monkeypatch):
    """Meme budget, meme taille, JPEG simple : traite (la taille seule ne refuse rien)."""
    monkeypatch.setattr(image_processor, "LARGE_IMAGE_THRESHOLD", 10)
    monkeypatch.setattr(image_processor, "MAX_DECODE_MEMORY", 1_000_000)

    result = ImageProcessor().process_image_page(
        content=_jpeg_bytes(), domain="test.com",
        storage_subdir=str(tmp_path), filename="page-001.jpg",
    )
    assert result["width"] == 800


# =============================================================================
# Messages : un message rendu par un conteneur mort compte comme un essai
# =============================================================================

_CONSUMERS = [
    ("consumer", "Consumer", "process_product",
     {"id_produit": "111820", "domaine": "test.com", "nom": "p", "source": "SITEWEB"}),
    ("page_image_consumer", "PageImageConsumer", "process_page_image",
     {"id_image_isi": 1, "domaine": "test.com", "url_image": "https://test.com/a.jpg"}),
    ("logo_consumer", "LogoConsumer", "process_logo_download",
     {"key": "k", "domaine": "test.com", "url_logo": "https://test.com/a.png"}),
]


@pytest.fixture(params=_CONSUMERS, ids=[c[0] for c in _CONSUMERS])
def consumer_case(request, monkeypatch):
    """Un consommateur reel, sans RabbitMQ ni telechargement."""
    module_name, class_name, work_name, body = request.param

    fake_downloader = types.ModuleType("image_download_service.core.downloader")
    fake_downloader.Downloader = MagicMock
    for name in ("image_download_service", "image_download_service.core"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "image_download_service.core.downloader", fake_downloader)
    monkeypatch.delitem(sys.modules, f"messaging.{module_name}", raising=False)

    module = importlib.import_module(f"messaging.{module_name}")
    consumer = getattr(module, class_name)(MagicMock())
    consumer.downloader = MagicMock()
    consumer.downloader.save_error = AsyncMock()
    work = AsyncMock(return_value={"processed_images": [1]})
    setattr(consumer.downloader, work_name, work)
    consumer._send_to_dlq = AsyncMock()
    yield consumer, work, body, module.MAX_RETRIES
    sys.modules.pop(f"messaging.{module_name}", None)


def _message(consumer, body, redelivered, retries=0):
    headers = {"x-death": [{"queue": consumer.retry_queue_name, "count": retries}]} if retries else {}
    return MagicMock(body=json.dumps(body).encode(), headers=headers, redelivered=redelivered,
                     ack=AsyncMock(), nack=AsyncMock())


def test_first_delivery_is_processed(consumer_case):
    consumer, work, body, _ = consumer_case
    message = _message(consumer, body, redelivered=False)
    asyncio.run(consumer._on_message_callback(message))
    work.assert_awaited_once()
    message.ack.assert_awaited_once()
    message.nack.assert_not_awaited()


def test_redelivered_message_goes_through_the_retry_queue(consumer_case):
    """Rendu par un conteneur mort : pas traite sur-le-champ, mais pas perdu non plus."""
    consumer, work, body, max_retries = consumer_case
    message = _message(consumer, body, redelivered=True, retries=max_retries - 1)
    asyncio.run(consumer._on_message_callback(message))
    work.assert_not_awaited()
    message.nack.assert_awaited_once_with(requeue=False)
    message.ack.assert_not_awaited()
    consumer._send_to_dlq.assert_not_awaited()


def test_message_that_keeps_killing_containers_ends_in_the_dlq(consumer_case):
    consumer, work, body, max_retries = consumer_case
    message = _message(consumer, body, redelivered=True, retries=max_retries)
    asyncio.run(consumer._on_message_callback(message))
    work.assert_not_awaited()
    consumer._send_to_dlq.assert_awaited_once()
    message.ack.assert_awaited_once()
    message.nack.assert_not_awaited()


def test_last_retry_is_still_processed(consumer_case):
    """Retour normal de la file d'attente au dernier essai : traite."""
    consumer, work, body, max_retries = consumer_case
    message = _message(consumer, body, redelivered=False, retries=max_retries)
    asyncio.run(consumer._on_message_callback(message))
    work.assert_awaited_once()
    message.ack.assert_awaited_once()


def test_skipped_source_is_acknowledged_even_when_redelivered(consumer_case):
    """Consommateur FP : une source hors perimetre s'acquitte sans passer par les essais."""
    consumer, work, body, _ = consumer_case
    if "source" not in body:
        pytest.skip("filtre de source propre au flux FP")
    message = _message(consumer, dict(body, source="AUTRE"), redelivered=True)
    asyncio.run(consumer._on_message_callback(message))
    work.assert_not_awaited()
    message.ack.assert_awaited_once()
    message.nack.assert_not_awaited()
