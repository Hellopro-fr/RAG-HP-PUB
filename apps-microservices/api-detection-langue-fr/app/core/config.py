import os
from pydantic_settings import BaseSettings
from typing import Optional


class Settings(BaseSettings):
    """Configuration de l'application"""
    
    # Server
    APP_NAME: str = "API Détection Langue Française"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    
    # HTTP Client
    HTTP_TIMEOUT: int = 30  # secondes
    HTTP_MAX_RETRIES: int = 3
    HTTP_RETRY_DELAY: float = 1.0  # secondes
    
    # NLP Detection
    NLP_MIN_CONFIDENCE: float = 0.75  # Réduit de 0.85 pour accepter le FR avec termes techniques EN
    NLP_SOFT_MIN_CONFIDENCE: float = 0.5  # Plancher du rattrapage soft-FR (cas 8b) : sous ce seuil, l'argmax `fr` ne vaut pas rattrapage
    NLP_MIN_TEXT_LENGTH: int = 100  # Réduit de 200 pour accepter les pages minimalistes
    
    # Batch Processing
    BATCH_MAX_URLS: int = 100
    BATCH_DEFAULT_CONCURRENCY: int = 10
    BATCH_MAX_CONCURRENCY: int = 50
    
    # Browser
    CAMOUFOX_ENABLED: bool = True  # Use Camoufox (stealth Firefox). False = Playwright Chromium fallback.

    # Invalid page rejection (4XX/5XX, soft-404, redirect-to-home)
    INVALID_PAGE_DETECTION_ENABLED: bool = True
    HOMEPAGE_FALLBACK_ENABLED: bool = True
    SOFT_404_TITLE_THIN_THRESHOLD: int = 2000   # Visible-text char limit when title regex matches
    SOFT_404_H1_THIN_THRESHOLD: int = 1500      # Visible-text char limit when H1 regex matches
    INVALID_PAGE_TTL_HARD_S: int = 604800       # 7 days — http_error + redirected_to_home
    INVALID_PAGE_TTL_SOFT_S: int = 21600        # 6 hours — soft_404 (heuristic, give site time to fix)

    # Stub-page hop : suit une fois la cible d'une page « stub » (meta-refresh
    # ou lien unique même hôte, texte visible < NLP_MIN_TEXT_LENGTH) au lieu
    # de la rejeter en fetch_empty_content. Un seul saut, jamais récursif.
    STUB_PAGE_HOP_ENABLED: bool = True

    # A727 : rejet d'une page interne du crawler (HTML fourni, mode simple) jugée
    # française dans son ensemble mais dont le 1er bloc de texte d'au moins
    # DESCRIPTION_MIN_BLOCK_CHARS caractères après le 1er <h1 est dans une autre
    # langue (fastText >= DESCRIPTION_FOREIGN_MIN_CONF). Méthode suffixée
    # « +description_foreign ». false = kill-switch.
    DESCRIPTION_LANG_CHECK_ENABLED: bool = True
    DESCRIPTION_MIN_BLOCK_CHARS: int = 150
    DESCRIPTION_FOREIGN_MIN_CONF: float = 0.8

    # Rattrapage par variante d'URL sur verdict inexploitable (Check_nok_v2,
    # fetch_empty_content). Budget horloge total des sondes, vérifié AVANT
    # chaque variante ; dépassé, le verdict d'origine est rendu inchangé.
    # 0 désactive le rattrapage (kill-switch).
    # 250 ne débride rien par item : le budget effectif reste le MINIMUM de
    # cette valeur et de la marge restante de l'item (routes.py) — sur un item
    # ordinaire, ça laisse juste le rattrapage utiliser une marge déjà là,
    # jamais inutilisée jusqu'ici. Dimensionné pour que les 3 variantes
    # restent atteignables au plancher _MIN_PROBE_S (80s) : 250 - 2*80 = 90 >=
    # 80 (l'ancien 120 ne le permettait pas : 120-80=40 < 80, la 3e variante
    # n'était jamais atteinte au pire cas). Ce que 250 augmente réellement,
    # c'est l'horloge CUMULÉE par JOB asynchrone face à JOB_MAX_S, dont le
    # dépassement jette tout le lot — le compteur à surveiller après
    # activation est detection_variant_rescue_total (voir CLAUDE.md,
    # "Job-level cost"). Valeur toujours une ESTIMATION, à réviser depuis ce
    # compteur (spec 2026-08-10 §9.4) — le coût réel d'une sonde n'a pas été
    # mesuré sur la VM.
    VARIANT_RESCUE_BUDGET_S: int = 250

    # Observation du signal lexical au Cas 9 : seuil de mots exclusivement
    # français DISTINCTS à partir duquel (compte atteint, `>=`) un diagnostic
    # est écrit dans `error`.
    # OBSERVATION, jamais décision — aucun verdict ne le lit. Volontairement
    # permissif (3) pour faire apparaître les cas limites entre le portugais
    # mesuré (1) et le français mesuré (8) ; table complète et reproductible
    # dans le docstring de _count_french_exclusive_distinct et le CLAUDE.md
    # du service. 0 désactive le diagnostic.
    LEXICAL_OBSERVATION_MIN_DISTINCT: int = 3

    # Redis (shared pool via common_utils.redis.cache_service — initialised in
    # main.py's lifespan; bridged to the process env there because cache_service
    # reads os.environ, not this Settings object). Pool tuning is env-only:
    # REDIS_MAX_CONNECTIONS, REDIS_SOCKET_TIMEOUT_S, REDIS_SOCKET_CONNECT_TIMEOUT_S,
    # REDIS_HEALTH_CHECK_INTERVAL_S, SERVICE_NAME (client name).
    REDIS_URL: Optional[str] = None

    # Proxy (optionnel)
    # APIFY_PROXY env var contains the password, not the full URL
    DEFAULT_PROXY_URL: Optional[str] = None
    APIFY_PROXY: Optional[str] = None

    def model_post_init(self, __context) -> None:
        # APIFY_PROXY env var is the password — build the full proxy URL
        apify_value = self.APIFY_PROXY
        if apify_value and not apify_value.startswith('http'):
            object.__setattr__(
                self, 'APIFY_PROXY',
                f"http://auto:{apify_value}@proxy.apify.com:8000"
            )
    
    # Pemavor API (fallback pour redirections)
    PEMAVOR_API_URL: str = "https://europe-west1-pemavor-free-tools.cloudfunctions.net/HttpStatusCodeChecker"
    PEMAVOR_API_KEY: Optional[str] = None
    
    # User-Agent
    USER_AGENT: str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    
    # Async job API (POST /detect-batch-async + GET poll)
    ASYNC_JOBS_ENABLED: bool = True
    MAX_ACTIVE_JOBS: int = 8
    # Jobs exécutés SIMULTANÉMENT (file FIFO absorbe le reste jusqu'à
    # MAX_ACTIVE_JOBS). 1 = sérialisé : chaque job dispose du pool navigateurs
    # entier au lieu de le partager avec 7 autres (tempêtes de timeouts).
    JOB_WORKER_CONCURRENCY: int = 1
    JOB_TTL_ACTIVE_S: int = 7200          # 2h — pending/running record TTL (refreshed by heartbeat)
    JOB_RESULT_TTL_S: int = 3600          # 1h — terminal record TTL (BO must poll within this)
    STALE_THRESHOLD_S: int = 120          # no heartbeat beyond this -> poll reports 'stale'
    HEARTBEAT_INTERVAL_S: int = 5         # wall-clock heartbeat tick
    ASYNC_SUBMIT_RETRY_AFTER_S: int = 15  # Retry-After on capacity 503, and on the
                                           # Redis-unavailable submit/poll 503s (_JobsUnavailable)
    ASYNC_POLL_HINT_MAX_S: int = 30       # upper bound on server poll_after_seconds hint
    SHUTDOWN_GRACE_S: int = 5             # bound on JobManager.shutdown() task drain
    # Deadline (not attempt-count) budget for the terminal-write retry loop
    # (JobManager._write_terminal). 60 = REDIS_HEALTH_CHECK_INTERVAL_S (the
    # SHARED POOL's own setting, common_utils/redis/cache_service.py) +
    # REDIS_RECONNECT_INTERVAL_S (THIS SERVICE's own lifespan reconnect
    # loop, main.py — not a pool setting) at their 30s defaults each — a
    # fast-fail Redis restart gets at least one full healing cycle of
    # either mechanism before this gives up, and half of STALE_THRESHOLD_S
    # (120) to spare. Clamped per-job to min(this, remaining JOB_MAX_S) —
    # see JobManager._terminal_write_budget. Bounds RETRIES only, never a
    # write attempt already in flight (see that method's docstring for the
    # known residual gap under the shared pool's own per-command Retry).
    TERMINAL_WRITE_BUDGET_S: int = 60

    # Browser-op hardening (scraper teardown/launch/op timeouts)
    TEARDOWN_TIMEOUT_S: int = 10       # bound + abandon on browser/context/page close & playwright.stop
    # Corrigé 2026-08-19 : ce réglage était annoncé « context default timeout
    # (new_page/content/route/add_cookies) ». Faux sur les quatre.
    # `BrowserContext.set_default_timeout` ne régit que « all methods accepting
    # a timeout option », et AUCUNE de ces quatre n'accepte de `timeout`
    # (signatures du playwright installé + doc 1.58.2 : new_context, new_page,
    # add_cookies, route, content → aucun paramètre timeout). Les deux seules
    # méthodes du chemin qui en acceptent — `goto` et `wait_for_load_state` —
    # reçoivent déjà un timeout explicite de scraper.py, donc ce réglage ne
    # bornait RIEN. Il borne désormais ces appels via `scraper._await_or_raise`.
    BROWSER_OP_TIMEOUT_S: int = 30     # bound on new_context/add_cookies/new_page/route/content
    BROWSER_LAUNCH_TIMEOUT_S: int = 45 # wrap Camoufox + Chromium launch
    # Attente d'un permis du pool navigateurs. Cette attente est facturée au
    # budget de l'item (le sémaphore de LOT, lui, est pris hors du wait_for :
    # routes.py:826 vs :828), donc sans borne un item peut épuiser ses 300 s
    # sans avoir lancé un seul navigateur — et rendre `error` sans étape.
    BROWSER_POOL_WAIT_S: int = 60
    JOB_MAX_S: int = 1500  # worker abandons a job exceeding this (< DETECTION_ASYNC_MAX_WAIT_S=1800 caller budget)

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


settings = Settings()
