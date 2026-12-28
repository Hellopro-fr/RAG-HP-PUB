# website-processor-service

Extracts and cleans web page content using Trafilatura/Go-Trafilatura/Boilerpy3 with header/footer batch extraction via Redis.

## Tech Stack

- Python 3.13, aio_pika (async), trafilatura, beautifulsoup4, boilerpy3, langdetect, redis, tldextract, pymilvus, psutil, prometheus-client
- Go binary: `go-trafilatura-hp` (built from `libs/common-utils/cleaner/go-trafilatura`)
- Multi-stage Docker: Go 1.25 builder + Python 3.13 slim + JRE (for boilerpy3)
- Shared lib: `libs/common-utils` (TrafilaturaHp, HeaderFooterExtractor, DLQProperties, MilvusWebsiteCrud)

## Build / Run

- **Build**: `docker build -f Dockerfile -t website-processor-service .` (from repo root)
- **Run**: Docker; requires `RABBITMQ_URL`, Redis connection. Prometheus metrics on port 8530. The bypass also reads `ZILLIZ_URI`, `ZILLIZ_PORT`, `ZILLIZ_USER`, `ZILLIZ_PASSWORD` (same values as `website-database-qdrant-service`): without them every page goes to template-llm-service, and the log says `Bypass check échoué (non-bloquant): Zilliz Cloud URI and Port and User and Password must be set` (A941)
- **Tests**: `pytest tests/` (conftest aliases `website_processor_service` -> `app/` to match the Docker copy path). Needs `pytest-asyncio` and `fakeredis[lua]`

## Folder Structure

```
app/
  main.py                # Async entry point + Prometheus
  core/
    processor.py         # process_website_data_for_embedding() - 3-tier extraction fallback
    redis_manager.py     # Header/footer batch buffering + reference pages of each site, in Redis
    exceptions.py        # BatchProcessingError, PiegeAntiRobotError
  messaging/
    consumer.py          # Async consumer with DLQ, retry, batch error resurrection
    publisher.py         # Async publisher, routes to templating or embedding
Dockerfile
requirements.txt
```

## RabbitMQ Topology

| Direction | Exchange | Routing Key | Queue |
|-----------|----------|-------------|-------|
| Consumes  | `data_exchange_siteweb` | `new_data.website` | `website_processing_queue` |
| Publishes | `processed_data_exchange` | `data.ready_for_templating` or `data.ready_for_embedding` | - |
| DLQ       | `dead_letter_exchange` | same | `website_processing_queue_dlq` |

## Conventions

- Hacked-site guard, first step for every message (page, header, footer): a fake anti-robot check (Windows key + X or R, AND Ctrl + V, searched in the HTML without its tags, `_piege_antirobot`) raises `PiegeAntiRobotError` (a ValueError: straight to DLQ, nothing published, nothing buffered in Redis, the previous text stays in siteweb_2). DLQ screen filter: `error_reason:"PiegeAntiRobotError"`; log `Piège anti-robot détecté`. No switch: a false alarm is undone by a revert PR, then "Re-queue All Matching" (A964)
- Extraction cascade: Trafilatura Python -> Go-Trafilatura -> Boilerpy3 (3 retries each)
- First step of the cascade, by page: with `<main>`, its content; without, all of Boilerpy3's text minus the lines repeated across the site (menus, footer), and Trafilatura only if Boilerpy3 gives nothing (A831)
- Repeated line = seen on at least 2 of the site's reference pages. Reference pages: the last complete header/footer batch (3 pages), then the next different pages without `<main>`, 5 at most. Redis key `reference_pages:<domain>`: hashes of the lines only, 7 days. An error there is logged and never loses a page: it just keeps its menus
- Deeply nested DOMs: `main.py` raises `sys.setrecursionlimit(20000)`; residual `RecursionError` is classified PERMANENT in the consumer (straight to DLQ, no retry burn) and `_md_safe` in common-utils degrades markdownify failures to empty extraction
- Headers/footers buffered in Redis, processed as batch via HeaderFooterExtractor
- Bypass: if page already classified in Milvus, skip template-llm-service. Only a type set after `CUTOFF` (2026-12-17T14:30 UTC, after the A831 fix) is reused: the URL's header/footer rows are set aside, then its most recent page row decides by `date_ajout` (UTC). Older, empty or unreadable date: the page goes to template-llm-service, log `type antérieur au correctif, reclassement` or `date_ajout vide ou illisible` (A941)
- Routes dynamically: unclassified pages -> templating; classified -> embedding

## Dependencies on Other Services

- **Upstream**: crawler-service / api-ingestion
- **Downstream**: template-llm-service OR embedding-service
- **Infrastructure**: RabbitMQ, Redis, Milvus/Zilliz (optional bypass)
