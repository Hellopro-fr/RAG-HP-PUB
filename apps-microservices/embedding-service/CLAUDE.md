# embedding-service

RabbitMQ consumer that vectorizes incoming data via the embedding-model-service and publishes results.

## Tech Stack

- Python 3.10, asyncio
- RabbitMQ (aio-pika) with retry/DLQ pattern
- gRPC client (to embedding-model-service)
- Prometheus metrics on port **8530**
- Shared libs: `grpc-stubs`, `common-utils`

## Build / Run

- **Docker-only build** (context = repo root):
  ```
  docker build -f apps-microservices/embedding-service/Dockerfile .
  ```
- Tests: `pytest tests/` (test_chunking.py, test_embedding.py)
- Link removal tests (no gRPC / RabbitMQ needed): `pytest tests/test_liens_web.py tests/test_processor_siteweb.py`
- Stock cleanup script tests (no Milvus / Redis / gRPC needed): `pytest tests/test_nettoyer_liens_siteweb.py`

## Folder Structure

```
embedding-service/
  app/
    main.py                  # Entrypoint, connects to RabbitMQ (2 separate connections)
    core/processor.py        # embed_input_data() - calls Embedding utility
    core/liens_web.py        # retirer_liens_web() - strips web link targets from siteweb text
    scripts/nettoyer_liens_siteweb.py  # one-off: same stripping on chunks already in siteweb_2, per domain
    messaging/
      consumer.py            # Listens on 'embedding_queue', retry/DLQ logic
      publisher.py           # Publishes embedded results
  tests/
    conftest.py
    test_chunking.py
    test_embedding.py
    test_liens_web.py        # exact output per link form
    test_processor_siteweb.py  # siteweb paths stripped, other collections byte-identical
    test_nettoyer_liens_siteweb.py  # stock script with in-memory Milvus / Redis / Embedding doubles
  requirements.txt
  Dockerfile
```

## RabbitMQ Topology

- **Exchange**: `processed_data_exchange` (topic)
- **Queue**: `embedding_queue` (routing key: `data.ready_for_embedding`)
- **Retry**: `embedding_queue_retry` (30s TTL, max 3 retries)
- **DLQ**: `embedding_queue_dlq`
- Prefetch: env `PREFETCH_COUNT` (default 2), poison message shield (x-death > 10)
- Per-message timeout: env `PROCESS_TIMEOUT` (default 240s); keep > 2x `GRPC_TIMEOUT` so the gRPC deadline fires first (spec 2026-07-02)

## Conventions

- Two separate AMQP connections (consume vs publish) to avoid frame interleaving.
- Permanent errors (ValueError, JSONDecodeError) go directly to DLQ.
- Transient errors are retried up to 3 times with 30s TTL.

## Siteweb Link Removal

- Only for `collection == "siteweb"`: `embed_input_data()` passes `data["text"]` through `retirer_liens_web()`
  before `embed_data_clean()` (chunking + vectors). All other collections are passed unchanged.
- Web link `[text](url)` -> `text`; `mailto:` / `tel:` -> `text (address)` unless the text already holds it;
  image `![alt](src)` -> `alt`; autolink `<https://...>` -> plain URL. A second pass changes nothing.
- The incoming message is not mutated (a copy of `data` is embedded).

## Siteweb Stock Cleanup (one-off script)

- Run in a one-off container built from the embedding-service image, on the RAG VM, attached to the compose
  network, with a VM folder mounted on `/sauvegardes`; one domain at a time:
  `python -m embedding_service.scripts.nettoyer_liens_siteweb --domaine <domaine>` (dry run, writes nothing);
  add `--appliquer` to write. Options: `--pause` (seconds between written pages, default 1),
  `--verrou-ttl` (domain lock, default 1800 s, extended after each page), `--sauvegardes` (backup folder,
  default `/sauvegardes`, must exist).
- Env: `ZILLIZ_URI`, `ZILLIZ_PORT`, `ZILLIZ_USER`, `ZILLIZ_PASSWORD` (Milvus), `REDIS_URL` (domain lock +
  Milvus concurrency guard; required by `--appliquer`), `EMBEDDING_SERVICE_URL`, `GRPC_TIMEOUT`.
- A page is `(url, page_type)`; `header` / `footer` chunks are never touched, even when stored under a page url.
  Chunks are glued back by their overlap; the page must re-chunk (same gRPC `ChunkText`, flow template)
  into the stored chunks byte for byte, otherwise it is skipped. Pages without links are not touched; a page
  that would lose an e-mail address or a phone number is skipped.
- Backup: before its first write, `--appliquer` copies the original chunks of the pages to rewrite (all fields,
  vector included) to `<sauvegardes>/<domaine>_<YYYYMMDD-HHMMSS>.jsonl` (never overwritten), then reads the file
  back; any failure => nothing is written. The dry run reads the same chunks back without writing the file.
- Rollback: `--restaurer <file>` (dry run), then `--restaurer <file> --appliquer`, puts the saved chunks back in
  place of the current chunks of their pages (same text, fields, dates and vector; new ids), with the same
  four-step write, lock and guard. It does not call the model service.
- Writes: same collection and field filter as `MilvusWebsiteCrud.insert_website` (`_INSERT_FIELDS`, then
  `sanitize_record`), but `insert_website` itself is not called (it would stamp a new `date_ajout`): the page
  keeps its oldest `date_ajout`, `date_maj` = cleaning time. Old chunks must all still be there; new chunks are
  inserted, old ones deleted by id; if the page changed meanwhile, the new chunks are removed (the pipeline
  version wins). Each page is written under `MilvusConcurrencyGuardSync` (tier 3).
- `--appliquer` runs the full dry run first: more than 5 % skipped pages => nothing is written.
  Exit codes: 0 done, 1 stopped on error, 2 missing config, domain already locked, backup failed or unusable,
  3 too many skipped pages.

## Dependencies on Other Services

- **embedding-model-service** (gRPC, via `common_utils.embedding.Embedding`)
- **Milvus** `siteweb_2` and **Redis**: stock cleanup script only (`pymilvus` in requirements.txt)
- **RabbitMQ**
