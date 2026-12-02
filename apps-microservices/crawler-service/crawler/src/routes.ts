import { createPlaywrightRouter, Dataset } from "crawlee";
// Removed circular imports from main.js (domain, skipquestionmark etc)
import {
    domain, // Keep basic exports if needed, but prefer context for config
    requestQueue,
    robots,
    site,
    storagePath,
} from "./main.js";
import {
    manageFrenchDetectionMethod,
    maskProxyUrl,
    processPage,
    processUrl,
    rightTrimSlash,
    routerDefaultHandler,
    stopCrawler,
    detectChallengePage,
    waitForChallengeResolution,
} from "./functions.js";
import { DetectionLangueClient } from "./class/DetectionLangueClient.js";
import { context } from "./context.js";
import { recordClassification, maybeCommitDecision, commitSkipDiez, commitBypassDiez } from "./diezDecision.js";
import { fragmentAwareUniqueKey, stripEmptyFragment } from "./diezKeepFragment.js";
import { matchesMainSite } from "./isMainSite.js";
import { applyPerClassStrip, perClassEnabled, stripActionAnchor, actionAnchorStripEnabled } from "./diezClassify.js";
import { qmConsumptionStrip, shouldSkipDequeued, recordQmCollapsed, skipnavCollapseTarget } from "./qmConsumptionSkip.js";
import { recordVariant, isOverCap, QM_FACET_ENABLED, QM_FACET_CAP_K } from "./facetCap.js";
import { filterParamCollapseTarget } from "./filterOnSeen.js";
import { baseKeyAbsent } from "./urlBase.js";
import { recordTier2Sample, maybeCommitTier2, tier2Evidence, maybeDefaultAtCeiling as maybeDefaultDiezAtCeiling } from "./diezTier2.js";
import { routeDiezOutcome } from "./diezHookGate.js";
import { shouldTripExternalRedirectBreaker } from "./externalRedirectBreaker.js";
import { shouldTripErrorRateBreaker } from "./errorRateBreaker.js";
import { recordQuestionMarkObservation } from "./questionMarkDecision.js";
import { recordQmTier2Sample, maybeCommitParam, commitToRemoveParam, maybeDefaultAtCeiling, QM_TIER2_TRIGGER } from "./questionMarkTier2.js";
import { trackQmHashStatsForUrl } from "./qmHashTracker.js";
import { classifyHttpStatus, pdfDatasetName, isPageClosedError } from "./httpStatusPolicy.js";
import { shouldTripProxyWall, proxyWallConfig, terminalFailureDetectEnabled } from "./terminalFailure.js";
import { recordUnjudgedUrls } from "./unjudgedUrls.js";
import { isExcludedHost } from "./excludedHosts.js";
import { BO_KNOWN_SOURCE } from "./boKnownSeed.js";
import type { PageTimingEntry } from "./timing/types.js";

export const router = createPlaywrightRouter();

/**
 * Per-request timing markers. `handlerStartAt` is captured at handler entry;
 * the rest are populated lazily by Crawlee preNav/postNav hooks (T3) and
 * inline detect-call wrappers below. Missing markers fall back to nearby
 * markers in `buildTimingEntry` so every page produces a well-formed entry,
 * even on abnormal exits before navigation completes.
 */
interface RequestTiming {
    handlerStartAt: number;
    dequeueAt?: number;     // populated by preNavigationHook (T3)
    postNavAt?: number;     // populated by postNavigationHook (T3)
    detectStartAt?: number; // populated inline before detect()
    detectEndAt?: number;   // populated inline after detect()
}

/**
 * Build a PageTimingEntry from accumulated markers. Tolerates missing markers
 * (abnormal exits before postNav, or pages that never called detect) by
 * folding the missing phase into zero — total_ms still reflects real
 * handler wall-clock time.
 */
function buildTimingEntry(
    timing: RequestTiming,
    url: string,
    detectMethod: string | undefined,
    detectOk: boolean | undefined,
): PageTimingEntry {
    const handlerEndAt = Date.now();
    const dequeueAt = timing.dequeueAt ?? timing.handlerStartAt;
    const postNavAt = timing.postNavAt ?? dequeueAt;
    const detectStartAt = timing.detectStartAt ?? postNavAt;
    const detectEndAt = timing.detectEndAt ?? detectStartAt;
    return {
        url,
        t: dequeueAt,
        wait_ms: Math.max(0, dequeueAt - timing.handlerStartAt),
        nav_ms: Math.max(0, postNavAt - dequeueAt),
        pre_detect_ms: Math.max(0, detectStartAt - postNavAt),
        detect_ms: Math.max(0, detectEndAt - detectStartAt),
        post_ms: Math.max(0, handlerEndAt - detectEndAt),
        total_ms: Math.max(0, handlerEndAt - dequeueAt),
        detect_method: detectMethod,
        detect_ok: detectOk,
    };
}

// --- Blocked URL Log Deduplication ---
// Logs each blocked URL only ONCE per crawl launch to reduce log pollution.
// Uses Redis (via DedupManager) to track blocked URLs across all instances.
// Local buffering ensures async Redis calls don't block synchronous transformRequestFunction.
// --- END Blocked URL Log Deduplication ---

const ignoredExtensions = [
    // archives
    "7z", "7zip", "bz2", "rar", "tar", "tar.gz", "xz", "zip",
    // images
    "mng", "pct", "bmp", "gif", "jpg", "jpeg", "png", "pst", "psp", "tif", "tiff",
    "ai", "drw", "dxf", "eps", "ps", "svg", "cdr", "ico", "webp",
    // audio
    "mp3", "wma", "ogg", "wav", "ra", "aac", "mid", "au", "aiff",
    // video
    "3gp", "asf", "asx", "avi", "mov", "mp4", "mpg", "qt", "rm", "swf", "wmv", "m4a", "m4v", "flv", "webm",
    // office suites
    "xls", "xlsx", "ppt", "pptx", "pps", "doc", "docx", "odt", "ods", "odg", "odp",
    // other
    "css", "pdf", "exe", "bin", "rss", "dmg", "iso", "apk", "xml",
].join("|");

// FORBIDDEN_PARAMS: If ANY of these params are present, the entire URL is REJECTED (not crawled).
// Use only for params that indicate a page variant with NO unique content (filters, sorts, pagination).
// Params that are just noise (tracking, session) belong in alwaysRemove instead (strip param, keep URL).
// NOTE: Uses startsWith matching — 'size_' blocks 'size_42', 'size_xl', etc.
const FORBIDDEN_PARAMS = [
    // === SORTING & ORDERING ===
    'sort', 'sort_by', 'order', 'dir',

    // === PAGINATION ===
    'limit', 'resultsPerPage', 'per_page', 'items',
    'offset', 'start',

    // === DISPLAY / VIEW MODE ===
    'view', 'mode', 'display', 'productListView',

    // === SEARCH (user-initiated, infinite variations) ===
    'search', 'query',

    // === PRICE & FILTER FACETS ===
    'filter', 'price', 'price_min', 'price_max',

    // === DATE FILTERS ===
    'year', 'month', 'day', 'date', 'from', 'to',

    // === FACET PREFIXES (startsWith match) ===
    'size_', 'taille_', 'color_', 'couleur_',
    'price_', 'prix_', 'brand_', 'marque_', 'type_', 'vendor_',
];

// alwaysRemove: These params are STRIPPED from the URL, but the URL is still crawled.
// Use for noise params (tracking, session, actions) that don't change page content.
// Hoisted to module-level to avoid re-instantiation on every discovered link.
const ALWAYS_REMOVE_PARAMS = [
    // === CART, WISHLIST & USER ACTIONS ===
    "add-to-cart", "add_to_cart", "addtocart",
    "add-to-compare", "add_to_compare",
    "add-to-wishlist", "add_to_wishlist", "addtowishlist",
    "remove_from_wishlist", "remove_wishlist",
    "remove_compare", "remove_item",
    "quantity", "qty",

    // === UTM (Marketing) ===
    "utm_source", "utm_medium", "utm_campaign",
    "utm_content", "utm_term", "utm_id",
    "utm_referrer", "utm_name",

    // === FACEBOOK & META ===
    "fbclid", "fb_action_ids", "fb_action_types",
    "fb_source", "fb_ref",

    // === GOOGLE ADS & ANALYTICS ===
    "gclid", "gclsrc", "dclid",
    "srsltid", "utmcct", "utmcsr", "utmcmd", "utmccn",
    "_ga", "_gid", "_gat", "_gl",

    // === HUBSPOT ===
    "hsa_acc", "hsa_cam", "hsa_grp",
    "hsa_ad", "hsa_src", "hsa_mt",
    "hsa_kw", "hsa_tgt", "hsa_ver", "hsa_net",
    "hsCtaTracking", "hsCta",

    // === MAILCHIMP ===
    "mc_cid", "mc_eid",

    // === SOCIAL MEDIA TRACKING ===
    "twclid", "li_fat_id", "msclkid",
    "igshid", "tt_medium", "tt_content",

    // === OTHER TRACKING ===
    "_openstat", "yclid", "wickedid", "_kx", "epik", "pp",
    "click_id", "transaction_id",
    "ref", "referrer", "source", "medium", "campaign",

    // === SESSION ===
    "sessionid", "session_id", "PHPSESSID",
    "sid", "s_id", "SID",

    // === AFFILIATE & MARKETING ===
    "aff_id", "affiliate", "partner",
    "coupon", "discount", "promo", "voucher",

    // === CMS INTERNALS (noise, not navigation) ===
    // WordPress
    "_wpnonce", "preview", "preview_id", "preview_nonce", "et_blog",
    // PrestaShop (non-routing params only)
    "id_product_attribute", "isolang", "id_lang",
    // Shopify (recommendation tracking only)
    "pr_prod_strat", "pr_rec_id", "pr_rec_pid", "pr_ref_pid", "pr_seq",
    "selling_plan",
    // Magento
    "___store", "___from_store",

    // === DEDUP HELPERS (same content, different presentation) ===
    // NOTE: "view", "mode", "display", "order", "sort", "resultsPerPage", "productListView"
    // are intentionally NOT listed here — they belong in FORBIDDEN_PARAMS (reject the URL entirely).
    "timestamp", "random", "nocache",
];

const DIEZ_TIER2_ENABLED = (process.env.DIEZ_TIER2_ENABLED ?? "false").toLowerCase() === "true";
const QM_TIER2_ENABLED = (process.env.QM_TIER2_ENABLED ?? "false").toLowerCase() === "true";

router.addDefaultHandler(
    async ({ request, page, enqueueLinks, log, proxyInfo, crawler, response, session }) => {
        // Shared detect client (Part B). Constructed once in main.ts so the
        // timing sampler observes the SAME p-limit queue (live pendingCount /
        // activeCount). Fail fast if main.ts has not initialised it — a silent
        // fallback would re-introduce the dual-client p-limit split that T4 fixes.
        const detectionClient = context.detectionClient;
        if (!detectionClient) {
            throw new Error("context.detectionClient not initialised — main.ts must construct it before the router runs");
        }

        // Per-request timing markers. dequeueAt and postNavAt may already be
        // present on request.userData when TIMING_ENABLED=true (written by the
        // Crawlee pre/postNavigationHooks installed in functions.ts). Read from
        // the SAME location the hooks write to (`request.userData._timing`),
        // not `crawlingContext.userData._timing`.
        const _timing: RequestTiming = {
            handlerStartAt: Date.now(),
            dequeueAt: (request.userData as any)?._timing?.dequeueAt,
            postNavAt: (request.userData as any)?._timing?.postNavAt,
        };
        let _detectMethod: string | undefined;
        let _detectOk: boolean | undefined;

        const proxyUrl = proxyInfo?.url || null;

        // Queue-purge (D1): a request flagged skipNavigation on disk had its
        // page.goto skipped by Crawlee; loadedUrl is undefined. Count it and return
        // before the loadedUrl use below. Clean handled path (no error machinery).
        if (request.skipNavigation) {
            if (context.statsManager) await context.statsManager.increment("purged_skipnav");
            const _skipnav = skipnavCollapseTarget(request.url, context.seenBases);
            // via === 'none' : aucun décideur n'a tranché, le target est l'URL elle-même.
            // Rien à enregistrer — recordQmCollapsed le refuserait de toute façon, mais
            // l'écrire ici dit POURQUOI il n'y a rien à dire.
            if (_skipnav.via !== 'none') {
                recordQmCollapsed(request.url, _skipnav.target, _skipnav.via, 'dequeue');
            }
            return;
        }

        // loadedUrl is the stored + counted identity; drop a cosmetic empty '#'
        // (JS/browser may keep a bare hash) so it can't inflate diez or pollute the dataset.
        let url = request.loadedUrl;
        // Per-class: strip cosmetic anchors from the stored+counted identity; keep spa
        // routes. Flag off -> unchanged empty-'#' strip only (stripEmptyFragment).
        if (url) url = perClassEnabled() ? applyPerClassStrip(url) : stripEmptyFragment(url);
        const diezStripped = !!url && url !== request.loadedUrl; // a '#' was per-class-stripped from the loaded URL
        try {

        // Part C (C2, spec 2026-06-29): re-apply the LIVE query/diez strip to this dequeued
        // page. If it collapses onto an already-seen base, this queued variant is a duplicate
        // that the commit-time queue rewrite didn't catch — skip processing (no store, no link
        // enqueue). The page was fetched once (bounded); Crawlee marks it handled on this return.
        // Placed INSIDE the try so the early return still runs the L1087 finally (timing
        // record + per-attempt marker cleanup that must run for EVERY request path).
        const qmStripped = qmConsumptionStrip(url);
        if (qmStripped !== url && context.dedupManager) {
            const known = (await context.dedupManager.isKnownBatch([qmStripped])).has(qmStripped);
            if (shouldSkipDequeued(url, qmStripped, known)) {
                recordQmCollapsed(url, qmStripped, 'qm_strip', 'dequeue');
                return;
            }
        }

        // Resource Blocking (Images, Fonts, Media, Binaries, etc.)
        // Uses ignoredExtensions as single source of truth for blocked file types
        const blockedExtensionsRegex = new RegExp(`\\.(${ignoredExtensions})$`, 'i');
        await page.route('**/*', (route) => {
            const req = route.request();
            const resourceType = req.resourceType();
            const reqUrl = req.url().toLowerCase();

            // Block heavy media and fonts
            if (['image', 'media', 'font', 'stylesheet'].includes(resourceType)) {
                return route.abort();
            }
            // Block download scripts and binary files (uses ignoredExtensions list)
            if (
                reqUrl.includes('download.php') ||
                reqUrl.includes('imp=1') ||
                blockedExtensionsRegex.test(reqUrl)
            ) {
                return route.abort();
            }
            return route.continue();
        });

        // If we don't check this, the crawler might start crawling the external site.
        const urlObj = new URL(url);
        const targetDomain = context.config.domain;
        const siteHostname = context.config.siteHostname;

        // Local buffer for blocked URLs to handle async Redis logging
        const blockedBuffer: { reason: string, url: string }[] = [];
        const logBlocked = (reason: string, url: string) => {
            blockedBuffer.push({ reason, url });
        };

        // Check if hostname belongs to either the target domain or the site hostname.
        // This handles cases where domain and site have different hosts
        // (e.g. domain="pmd-materiel.com", site="https://www.pmd-location.com/")
        const hostname = urlObj.hostname;
        const isInternal = (targetDomain && hostname.includes(targetDomain))
            || (siteHostname && hostname.includes(siteHostname));
        // A545 (b) : page chargée (hôte de loadedUrl, donc après redirection) sur un hôte exclu par
        // le BO ⇒ ni stockée ni jugée. Ni external_redirects, ni disjoncteur, ni domainChanged : le
        // site n'a pas changé de domaine, c'est le BO qui écarte cet hôte.
        if (isExcludedHost(hostname, context.config.excludeHosts)) {
            log.info(`Excluded host: ${url} (excludeHosts)`);
            if (request.userData.source === BO_KNOWN_SOURCE) {
                // Convention A312 : une requête connue du BO ne laisse aucune trace native.
                if (context.updateChecker) await context.updateChecker.recordBoKnownUnjudged();
            } else {
                if (context.statsManager) await context.statsManager.increment("excluded_host");
                if (matchesMainSite(request.url, site)) {
                    context.crawlErrorMessage = "La page d'accueil est sur un hôte exclu";
                }
            }
            return;
        }
        if (!isInternal) {
            log.warning(`Blocked external redirect: ${url} (Target: ${targetDomain})`);
            const isHomepageRedirect = matchesMainSite(request.url, site);
            // Set structured error message for "1 seul URL crawlé" case: domain change
            if (isHomepageRedirect && request.userData.source !== BO_KNOWN_SOURCE) {
                context.crawlErrorMessage = "L'URL après la page d'accueil change de domaine";
            }
            // A312 (spec D2): a bo_known redirect leaves no native trace (no external_redirects, no breaker).
            if (request.userData.source === BO_KNOWN_SOURCE) {
                if (context.updateChecker) await context.updateChecker.recordBoKnownUnjudged();
            }

            // --- External-Redirect Breaker (update mode only) ---
            // Off-domain redirects return here BEFORE the circuit-breaker block and
            // before UpdateChecker, so this guard is the only place that can detect a
            // relocated domain. Abort + fail (exit 7) instead of wasting a full
            // re-crawl and reporting a misleading success. See spec 2026-06-09.
            const cb = context.config?.circuitBreaker;
            if (context.updateChecker && context.statsManager && cb?.externalRedirectBreakerEnabled && request.userData.source !== BO_KNOWN_SOURCE) {
                const external = await context.statsManager.increment("external_redirects");

                // Homepage fast-path: homepage off-domain ⇒ whole site moved.
                // Abort BEFORE Phase 2 seeds the previous dataset (saves the re-crawl).
                if (isHomepageRedirect) {
                    context.stopReason = "domainChanged";
                    context.fatalExitCode = 7;
                    await stopCrawler(crawler, "Domain changed: homepage redirects off-domain");
                    return;
                }

                // Ratio breaker: most seeded URLs redirect off-domain.
                const processed = await context.statsManager.getValue("processed");
                const decision = shouldTripExternalRedirectBreaker(external, processed, cb);
                if (decision.trip) {
                    log.warning(`🛑 External-redirect breaker: ${decision.reason}`);
                    context.stopReason = "domainChanged";
                    context.crawlErrorMessage = "Toutes les URLs redirigent vers un autre domaine (domaine changé)";
                    context.fatalExitCode = 7;
                    await stopCrawler(crawler, `Domain changed: ${decision.reason}`);
                    return;
                }
            }
            return;
        }

        let enqueueLinksExcludePath: Array<string> = [
            `**/*.@(${ignoredExtensions}){,\?*}{,\#*}`,
        ];

        // Content-Type guard: skip non-HTML responses (PDF, binary downloads, etc.)
        // This prevents Playwright from crashing on binary content served from extension-less URLs
        if (response) {
            const contentType = (response.headers()['content-type'] || '').toLowerCase();
            if (contentType && !contentType.includes('text/html') && !contentType.includes('text/plain') && !contentType.includes('application/xhtml')) {
                // Unified PDF/download accounting (mirrors functions.ts failedRequestHandler):
                // count under filtered_pdf + record in the pdf-{domain} dataset so inline
                // (rendered) PDFs are tracked the same as download-triggering ones. This guard
                // already skips inline non-HTML today, so accounting is independent of SKIP_DOWNLOADS.
                // A312 (spec D2): a bo_known non-HTML response leaves no native trace (no filtered_pdf,
                // no pdf- row, no prefix learning).
                if (request.userData.source === BO_KNOWN_SOURCE) {
                    if (context.updateChecker) await context.updateChecker.recordBoKnownUnjudged();
                }
                if (request.userData.source !== BO_KNOWN_SOURCE) {
                    if (context.statsManager) {
                        await context.statsManager.increment("filtered_pdf");
                    }
                    const pdfDataset = await Dataset.open(
                        pdfDatasetName(context.config.crawleeStorageName, targetDomain),
                    );
                    await pdfDataset.pushData({
                        url,
                        source: request.userData.source ?? "",
                        status: response.status(),
                        content_type: contentType,
                        timestamp: new Date().toISOString(),
                    });
                    context.nonHtmlPrefix?.onNonHtml(request.url);
                }
                log.warning(`Skipping non-HTML response: ${url} (Content-Type: ${contentType})`);
                return;
            }
        }

        // HTTP Status Policy — single source of truth.
        // Reachable for every non-ok status because blockedStatusCodes is now empty
        // (Crawlee no longer pre-throws) and navigation resolves on 'domcontentloaded'
        // so response.status() is available even on heavy/slow pages.
        // Spec: docs/superpowers/specs/2026-06-09-crawler-http-status-retry-policy-design.md
        if (response) {
            const status = response.status();
            const statusClass = classifyHttpStatus(status);
            if (statusClass !== "ok") {
                // Preserve existing bookkeeping: homepage error message + error tracking.
                if (matchesMainSite(request.url, site)) {
                    context.crawlErrorMessage = `Erreur HTTP ${status}`;
                }
                // Update-mode classification ONLY for permanent failures here. Transient/
                // block statuses used to classify (and PushedSet-claim) the URL on the
                // FIRST failed attempt — a later successful retry then hit 'already_pushed'
                // and its redirect/confirmed evidence was lost forever (incident 1079-327:
                // 503 → retry → 301 never recorded). Exhausted transients are classified
                // once in failedRequestHandler instead.
                const source = request.userData.source || '';
                if (statusClass === "permanent") {
                    if (context.updateChecker && source) {
                        await context.updateChecker.checkUrl(request.url, request.loadedUrl, source, status, false);
                    } else if (context.statsManager && request.userData.is_existing) {
                        await context.statsManager.increment("errors");
                    }
                }

                if (statusClass === "permanent") {
                    request.noRetry = true;
                    log.error(`⛔ PERMANENT HTTP ${status} on ${url} — no retry`);
                } else if (statusClass === "block") {
                    session?.retire();
                    log.warning(`🚫 BLOCKED HTTP ${status} on ${url} — retire session, retry`);
                    // A312 (spec D2): a bo_known block stays out of the proxy-wall ratio (processed excludes
                    // bo_known). No recordBoKnownUnjudged() here: the request is retried, and its verdict comes
                    // from failedRequestHandler's final checkUrl once retries are exhausted.
                    if (request.userData.source !== BO_KNOWN_SOURCE) {
                        context.blockedCount = (context.blockedCount ?? 0) + 1;
                        if (terminalFailureDetectEnabled() && context.statsManager) {
                            const processedOk = await context.statsManager.getValue("processed");
                            // processed counts only requests that passed the status check (blocked ones
                            // throw before increment("processed") at ~L431), so the ratio denominator is
                            // total attempts = blocked + processed-ok, matching shouldTripProxyWall's contract.
                            const wall = shouldTripProxyWall(context.blockedCount, context.blockedCount + processedOk, proxyWallConfig());
                            if (wall.trip) {
                                context.stopReason = "proxyBlocked";
                                context.fatalExitCode = 8;
                                log.error(`⛔ PROXY WALL — ${wall.reason} — terminating (exit 8)`);
                                await stopCrawler(crawler, `Proxy wall: ${wall.reason}`);
                            }
                        }
                    }
                } else {
                    log.warning(`↻ TRANSIENT HTTP ${status} on ${url} — retry`);
                }
                // Hand off to failedRequestHandler (records the rich error row).
                throw new Error(`HTTP ${status}`);
            }
        }

        // R23 (2): learn HTML. Reached by an `ok`-class response AND by a missing response
        // (response is optional): the guard keeps "no response" from vetoing a prefix.
        if (response) context.nonHtmlPrefix?.onHtml(request.url);

        // --- Circuit Breaker Check (Dual-Mode) ---
        if (context.statsManager) {
            // Track total processed for percentages (Increment for every handled page)
            // Note: This metric is cumulative across restarts via StatsManager
            if (request.userData.source !== BO_KNOWN_SOURCE) {
                await context.statsManager.increment("processed");
            }
            
            const cb = context.config.circuitBreaker;
            
            if (cb && cb.enabled) {
                const errors = await context.statsManager.getValue("errors");
                const redirects = await context.statsManager.getValue("redirects");
                const newUrls = await context.statsManager.getValue("new_urls");
                const processed = await context.statsManager.getValue("processed");
                const errorsUnprocessed = await context.statsManager.getValue("errors_unprocessed");
                const notEligible = await context.statsManager.getValue("not_eligible");

                let abortReason = "";

                if (cb.isMicroMode) {
                    // --- MICRO MODE (Absolute Limits) ---
                    if (cb.maxAbsErrors > 0 && errors >= cb.maxAbsErrors) abortReason = `Too many errors for small site (${errors} >= ${cb.maxAbsErrors})`;
                    else if (cb.maxAbsRedirects > 0 && redirects >= cb.maxAbsRedirects) abortReason = `Too many redirects for small site (${redirects} >= ${cb.maxAbsRedirects})`;
                    else if (cb.maxAbsNew > 0 && newUrls >= cb.maxAbsNew) abortReason = `Too many new URLs for small site (${newUrls} >= ${cb.maxAbsNew})`;
                } else {
                    // --- STANDARD MODE (Rate Limits) ---
                    // Keep this wrapper: it is the ONLY minSample gate for the redirect and
                    // growth branches below — neither re-checks it. shouldTripErrorRateBreaker
                    // re-checks the gate for itself only, so deleting this as "redundant" would
                    // let those two branches fire below the sample size, i.e. ADD stops.
                    if (processed >= cb.minSample) {
                        // The error rate lives in a pure, tested module because its
                        // denominator is not `processed`: an HTTP error never reaches
                        // that counter. See errorRateBreaker.ts — 12 of 69 stopped runs
                        // in the 2026-08-10 batch reported a rate above 100%.
                        const errorBreaker = shouldTripErrorRateBreaker(
                            { errors, processed, errorsUnprocessed, notEligible },
                            cb,
                        );
                        // Left inline on purpose: this branch is disabled in production
                        // (the BO launcher sends max_redirect_rate = 0) and the spec puts
                        // it out of scope. Do not "harmonise" it with the line above.
                        const redirectRate = redirects / processed;

                        if (errorBreaker.trip) abortReason = errorBreaker.reason;
                        else if (cb.maxRedirectRate > 0 && redirectRate > cb.maxRedirectRate) abortReason = `Redirect rate too high (${(redirectRate*100).toFixed(1)}% > ${(cb.maxRedirectRate*100)}%)`;

                        // Check growth relative to previous total
                        if (cb.maxGrowthRate > 0 && cb.previousTotal > 0 && (newUrls / cb.previousTotal) > cb.maxGrowthRate) {
                            abortReason = `Site growth too fast (> ${(cb.maxGrowthRate*100)}% of previous size)`;
                        }
                    }
                }

                if (abortReason) {
                    log.warning(`🛑 Circuit breaker triggered: ${abortReason}`);
                    context.stopReason = "circuitBreaker";
                    if (context.statsManager) {
                        await context.statsManager.increment("dropped_cb");
                    }
                    await stopCrawler(crawler, `Circuit breaker: ${abortReason}`);
                    return;
                }
            } else {
                // Fallback to legacy global config checks if V1 breaker is disabled
                // (Preserves backward compatibility with legacy args like --maxErrors=100)
                let breached = false;
                if (context.config.maxErrors && await context.statsManager.checkThreshold("errors", context.config.maxErrors)) breached = true;
                if (context.config.maxRedirects && await context.statsManager.checkThreshold("redirects", context.config.maxRedirects)) breached = true;
                if (context.config.maxNewUrls && await context.statsManager.checkThreshold("new_urls", context.config.maxNewUrls)) breached = true;

                if (breached) {
                    log.warning("🛑 Legacy Circuit breaker triggered! Stopping crawler.");
                    context.stopReason = "limitErrors"; 
                    await stopCrawler(crawler, "Legacy Circuit breaker triggered");
                    return;
                }
            }
        }

        log.info(`Processing ${url} ( ${request.url} ) ... (HTTP Status: ${response?.status()})`);

        // --- Deduplication & "Double Check" (Redis) ---
        let isDoublon = false;
        const source = request.userData.source || '';
        const isExisting = request.userData.is_existing || (source === 'dataset') || (source === BO_KNOWN_SOURCE);

        // Skip Redis check for "Existing" URLs to allow re-verification in Update Mode
        if (context.dedupManager && !isExisting) {
            const isNew = await context.dedupManager.addUrl(url);
            isDoublon = !isNew;
        }

        // Phase-2 audit: a per-class-stripped fragment page that collapsed onto an
        // already-seen base — a route-loss candidate (its content is never crawled).
        if (isDoublon && diezStripped && perClassEnabled() && context.diezCollapsed.length < 200) {
            context.diezCollapsed.push({ collapsed: request.loadedUrl as string, base: url });
        }

        // Removed early increment of "new_urls" here.
        // It is now handled inside the success block (isEnqueuingLinks) to ensure validity.

        // Option A retry-bypass: if Crawlee is retrying this request, run the
        // full extraction logic again regardless of dedup state. DedupManager
        // marked the URL as seen on the first (failed) attempt; without this
        // bypass the retry would short-circuit via the doublon guard and the
        // seed page would yield zero discovered URLs. PushedSet prevents
        // duplicate dataset rows across the retry.
        if (!isDoublon || request.retryCount > 0) {
            // Redis update handled in dedupManager
            // Local file update is heavy, skipped in V3 logic, keeping minimal or periodic in main.ts

            // Cookie consent is now injected pre-navigation in preNavigationHooks (functions.ts)

            // --- REDIRECT LOOP CLOSURE (Important Fix) ---
            // If we ended up at a different URL than requested (redirect), make sure the
            // final URL is also marked as known in Redis to prevent future re-crawling.
            if (context.dedupManager && request.url !== request.loadedUrl && source !== BO_KNOWN_SOURCE) {
                await context.dedupManager.addUrl(request.loadedUrl);
            }

            // --- UPDATE MODE: Redirect tracking via UpdateChecker (no inline stats) ---
            // Legacy redirect tracking is kept for backward compatibility when UpdateChecker is not active
            if (!context.updateChecker && isExisting && context.statsManager) {
                const finalUrl = rightTrimSlash(request.loadedUrl);
                const originalUrl = rightTrimSlash(request.url);
                
                if (finalUrl !== originalUrl) {
                    log.info(`Redirect detected: ${request.url} -> ${request.loadedUrl}`);
                    await context.statsManager.increment("redirects");
                }
            }

            const isMainSite = matchesMainSite(request.url, site);
            let frenchDetectionMethod: string | Error;
            let isEnqueuingLinks = false;
            // A727 : page rejetée seulement pour sa description étrangère — liens suivis,
            // pas de stockage, suppression en MAJ hors disjoncteur.
            let descriptionForeign = false;
            // No technical failure may increment `filtered_nonfr`, write to `nfr-{domain}`,
            // or call `updateChecker.checkUrl`.
            //
            // That is the invariant this flag exists to enforce. "The detection did not
            // answer" — API error, unresolved anti-bot challenge, page with no readable
            // content — is the ABSENCE of a verdict, a third state distinct from both
            // "French" (`isEnqueuingLinks`) and "not French" (the terminal `else`). Left
            // to converge on the "not French" branch it becomes a business verdict: the
            // BO reads `filtered_nonfr` as `isError='not_french'`, and in update mode
            // `checkUrl(..., false)` answers `isEligible=false`, which claims
            // `action:'deleted'` on a live French fiche.
            let verdictUnavailable = false;
            let content = "";
            let title = "";

            try {
                title = await page.title();
            } catch (e) {}

            if (isMainSite) {
                // Process normally and store the method
                try {
                    content = await processPage(page, request.loadedUrl, log);
                } catch (e: any) {
                    log.error(`Failed to extract homepage content: ${e.message}`);
                    context.crawlErrorMessage = `Erreur lors de l'extraction du contenu de la page d'accueil`;
                    throw e;
                }

                // Challenge page detection: check if the content is a bot protection page
                // If detected, wait for the challenge to resolve before proceeding
                const challengeService = detectChallengePage(content);
                if (challengeService) {
                    const resolvedContent = await waitForChallengeResolution(
                        page, url, log, challengeService
                    );
                    if (resolvedContent) {
                        content = resolvedContent;
                    } else {
                        // Challenge not resolved — store in error dataset and stop
                        log.error(`Challenge ${challengeService} not resolved for main site ${url}. Aborting crawl.`);
                        let datasetName = context.config.crawleeStorageName ? `error-${context.config.crawleeStorageName}` : `error-${targetDomain}`;
                        let errorDataset = await Dataset.open(datasetName);
                        // PushedSet guard (fail-open). Truth-table equivalent to functions.ts:1635 inverted form.
                        if (!context.pushedSet || (await context.pushedSet.tryClaim(request.url))) {
                            await errorDataset.pushData({
                                id: request.id,
                                url: request.url,
                                errors: [`Challenge page ${challengeService} not resolved after 45s`],
                                proxy_used: maskProxyUrl(proxyUrl ?? undefined),
                                status_code: response?.status() || 0,
                                captcha: challengeService,
                                // Anti-bot challenge = retryable (fresh session/proxy may pass),
                                // consistent with the non-permanent-challenge "will retry" path in
                                // functions.ts. Explicit so a same-id restart re-attempts the homepage
                                // instead of falling into the legacy missing-class default.
                                failure_class: "transient",
                                timestamp: new Date().toISOString()
                            });
                        }
                        context.crawlErrorMessage = `Site protégé par ${challengeService} (challenge non résolu)`;
                        await stopCrawler(crawler, `Challenge ${challengeService} not resolved for main site`);
                        return;
                    }
                }

                try {
                    _timing.detectStartAt = Date.now();
                    const detectResult = await detectionClient.detect(url, content, {
                        mode: "complete",
                        proxyUrl: proxyUrl ?? undefined,
                        validateAlternatives: false,
                    });
                    _timing.detectEndAt = Date.now();
                    _detectMethod = detectResult.method;
                    _detectOk = detectResult.ok;

                    if (detectResult.ok) {
                        const primaryMethod = DetectionLangueClient.extractPrimaryMethod(detectResult.method);
                        if (!primaryMethod) {
                            log.error(`API returned ok=true but empty method for ${url}. Cannot store detection method.`);
                            // ok=true is a FRENCH verdict; an empty method just makes it
                            // unusable (nothing to store as forced_method). Falling through
                            // with both flags false would send a page the service called
                            // French into the "not French" branch — the laundering above,
                            // with the verdict inverted.
                            verdictUnavailable = true;
                        } else {
                            frenchDetectionMethod = manageFrenchDetectionMethod(targetDomain as string, primaryMethod);
                            if (frenchDetectionMethod instanceof Error) {
                                log.error(`Failed to store French detection method: ${frenchDetectionMethod.message}`);
                                await stopCrawler(crawler, "Failed to store French detection method");
                                return;
                            }
                            // For session-based i18n: extract ?lang=fr from start URL
                            // so we can propagate it to discovered internal URLs.
                            // Unconditional on purpose: gating this on
                            // `primaryMethod === "pattern_match_query"` was dead code, because
                            // extractPrimaryMethod prefers any HTML method found ANYWHERE in
                            // the `+`-split, so `pattern_match_query+langHtml+nlp_confirmed`
                            // reduces to `langHtml` and the test was never true. The helper
                            // self-guards: it returns null unless the seed carries a
                            // lang|locale|language|hl whose value matches /^fr/i.
                            const languageQueryParam = DetectionLangueClient.extractLanguageQueryParam(site);
                            if (languageQueryParam) {
                                context.languageQueryParam = languageQueryParam;
                                log.info(`Stored language query param: ${languageQueryParam.key}=${languageQueryParam.value} (will propagate to discovered URLs)`);
                            }
                            isEnqueuingLinks = true;

                            // Regional path exclusion: extract alternative paths to exclude
                            if (detectResult.alternative_urls && detectResult.alternative_urls.length > 0) {
                                // Belt-and-braces gate inside computeExcludedRegionalPaths: only
                                // accept locale-shaped prefixes (e.g. /fr-FR, /en, /de-DE). Rejects
                                // content paths like /nos-realisations that a malformed hreflang
                                // could surface, which would otherwise blanket-block a content
                                // section. Complements the API-side gate in alternative_urls
                                // assembly.
                                const winnerPrefix = DetectionLangueClient.extractPathPrefix(detectResult.url || url);
                                const seedPrefix = DetectionLangueClient.extractPathPrefix(site);
                                const { excluded, rejected } = DetectionLangueClient.computeExcludedRegionalPaths(
                                    detectResult.alternative_urls,
                                    winnerPrefix,
                                    seedPrefix,
                                );

                                for (const r of rejected) {
                                    log.info(`[REGIONAL_EXCLUSION] Rejected non-locale alt prefix: ${r.prefix} (from ${r.sourceUrl})`);
                                }

                                if (excluded.length > 0) {
                                    context.excludedRegionalPaths = excluded;
                                    log.info(`[REGIONAL_EXCLUSION] Excluded ${excluded.length} regional paths: ${excluded.join(", ")}`);
                                    // Persist to disk (re-write {domain}.json with excludedPaths)
                                    // so filtering survives crash/OOM restart
                                    manageFrenchDetectionMethod(targetDomain as string, frenchDetectionMethod as string);
                                }
                            }
                        }
                    } else {
                        // The API returns alternatives sorted by reliability (high > medium > low).
                        // We only use the best one (first element).
                        if (detectResult.alternative_urls && detectResult.alternative_urls.length > 0) {
                            const best = detectResult.alternative_urls[0];
                            log.error(`[ALTERNATIVE_URL] Homepage ${url} is NOT French, but a French alternative was found: ${best.url} (method: ${best.method}, reliability: ${best.reliability}, validated: ${best.validated})`);
                            context.crawlErrorMessage = `Homepage non détectée en Français mais une alternative en Français a été trouvée : ${best.url} (fiabilité: ${best.reliability})`;
                        }

                        // ok=false can also mean "the service could not judge this page"
                        // (challenge interstitial, internal error, no visible text). That is
                        // not a linguistic verdict, and it must not reach the URL-only
                        // fallback below: checkUrl accepts ANY .fr host with zero network
                        // work, so a technical failure on a .fr domain would be resurrected
                        // as a French verdict on no evidence at all. Decided BEFORE the
                        // default message below, which now branches on it.
                        if (DetectionLangueClient.isTechnicalFailureMethod(detectResult.method)) {
                            verdictUnavailable = true;
                            log.warning(`[VERDICT_UNAVAILABLE] Detection returned no linguistic verdict for ${url} (method: ${detectResult.method}). Skipping the URL fallback.`);
                        }

                        // Default error message when no alternative found.
                        // Cleared below if the URL-only fallback (checkUrl) succeeds.
                        if (!context.crawlErrorMessage) {
                            if (verdictUnavailable) {
                                // The second laundering channel, and the one the BO acts on:
                                // `not_french_signal.php` believes "Page non détectée en
                                // Français" unconditionally, before any counter test. On a
                                // technical failure that string is a permanent business
                                // verdict about a page nobody managed to read, so name the
                                // cause instead — same shape as `Erreur HTTP …` (:394) and
                                // `Site protégé par … (challenge non résolu)` (:618).
                                context.crawlErrorMessage = `Détection indisponible : aucun verdict linguistique (méthode : ${detectResult.method})`;
                            } else {
                                log.error(`[NOT_FRENCH] Homepage ${url} is NOT French and no French alternative was found.`);
                                context.crawlErrorMessage = "Page non détectée en Français";
                            }
                        }

                        // Only fall back to URL check if NLP didn't explicitly reject.
                        // When NLP analyzed the content and said "not French", a URL pattern
                        // like .fr TLD should not override that verdict.
                        const nlpRejected = detectResult.method.includes("nlp_not_confirmed")
                            || detectResult.method.includes("nlp_override");

                        if (!verdictUnavailable && !nlpRejected) {
                            const checkUrlResult = await detectionClient.checkUrl(url);
                            if (checkUrlResult.ok) {
                                frenchDetectionMethod = manageFrenchDetectionMethod(targetDomain as string, checkUrlResult.method);
                                if (frenchDetectionMethod instanceof Error) {
                                    log.error(`Failed to store French detection method: ${frenchDetectionMethod.message}`);
                                    await stopCrawler(crawler, "Failed to store French detection method");
                                    return;
                                }
                                // For session-based i18n: extract ?lang=fr from start URL
                                if (checkUrlResult.method === "pattern_match_query") {
                                    context.languageQueryParam = DetectionLangueClient.extractLanguageQueryParam(site);
                                    if (context.languageQueryParam) {
                                        log.info(`Stored language query param: ${context.languageQueryParam.key}=${context.languageQueryParam.value} (will propagate to discovered URLs)`);
                                    }
                                }
                                isEnqueuingLinks = true;
                                // Clear alternative_urls error since crawl is proceeding via URL check
                                context.crawlErrorMessage = "";
                            }
                        }
                    }
                } catch (apiError: any) {
                    log.error(`Detection API error for main site ${url}: ${apiError.message}`);
                    context.crawlErrorMessage = `Erreur API de détection pour le site principal ${url}: ${apiError.message}`;
                    verdictUnavailable = true;
                }

                // An unjudged homepage is a detection OUTAGE, not a result: `isEnqueuingLinks`
                // stays false, so an initial crawl enqueues nothing and stores nothing. Shipping
                // the default exit 2 for that made `_classify_exit_code(2)` answer (None, None)
                // and the run report `finished` — a SUCCESS webhook for a run that produced no
                // data. Exit 10 is the honest verdict.
                //
                // Placed after the try/catch so it converges the THREE homepage sites (:645 empty
                // method, :715 technical method, :768 API error) without touching what each of
                // them already writes — notably the reserved-string-avoiding `crawlErrorMessage`
                // of :730. Being inside `if (isMainSite)` is also what makes exit 10 unreachable
                // from the seven internal-page sites in the `else` below: killing a crawl because
                // one internal page out of hundreds got no verdict would destroy the successful
                // ones, so those keep counting-not-tuning.
                //
                // UPDATE MODE IS EXEMPT, deliberately. `context.homepageReady` is non-null only in
                // update mode (main.ts:937, inside `if (crawlMode === 'update')`) and is exactly
                // the guard on Phase-2 seeding (main.ts:1517), which seeds the previous crawl's
                // URLs on a 120s timeout whether or not the homepage was judged — and those
                // internal pages run their own detection (the `else` branch below). Stopping here
                // would discard that work to punish a failure we cannot even scope: nothing in
                // `DetectionLangueClient` tracks consecutive failures or service health, so the
                // crawler cannot tell a GLOBAL outage from one bad URL. Initial-only is the half
                // that the code we have can justify.
                if (verdictUnavailable && !context.homepageReady) {
                    context.stopReason = "detectionUnavailable";
                    context.fatalExitCode = 10;
                    log.error(`⛔ DETECTION UNAVAILABLE on homepage ${url} — no linguistic verdict, nothing to crawl — terminating (exit 10)`);
                    await stopCrawler(crawler, "Detection unavailable: no linguistic verdict for the homepage");
                    // No `return` — unlike :621/:651/:750, and like the proxy-wall breaker at
                    // :426-430 (the other `fatalExitCode` setter in this handler). The
                    // fall-through is what still reaches `recordUnjudgedUrls` (:1260), which the
                    // previous chantier added for the homepage case on purpose; returning would
                    // silently undo it.
                }

            } else {
                // INTERNAL PAGE LOGIC WITH FALLBACK
                let methodOrError = manageFrenchDetectionMethod(targetDomain as string);

                if (methodOrError instanceof Error) {
                    log.warning(`French detection method not found in storage. Attempting auto-detection on current page.`);

                    // Fallback: Detect on current content via API
                    if (!content) content = await processPage(page, request.loadedUrl, log);

                    // Challenge check on internal page content
                    const internalChallenge1 = content ? detectChallengePage(content) : null;
                    if (internalChallenge1) {
                        const resolved = await waitForChallengeResolution(page, url, log, internalChallenge1);
                        if (resolved) {
                            content = resolved;
                        } else {
                            log.warning(`Challenge ${internalChallenge1} not resolved for internal page ${url}. Skipping.`);
                            isEnqueuingLinks = false;
                            verdictUnavailable = true;
                        }
                    }

                    try {
                        _timing.detectStartAt = Date.now();
                        const autoCheck = await detectionClient.detect(url, content, {
                            mode: "simple",
                            proxyUrl: proxyUrl ?? undefined,
                        });
                        _timing.detectEndAt = Date.now();
                        _detectMethod = autoCheck.method;
                        _detectOk = autoCheck.ok;

                        // A727 : une description étrangère est un verdict sur la PAGE, pas sur le
                        // site — la méthode du domaine se mémorise comme pour ok=true ; la page est
                        // rejugée juste après avec cette méthode et prend la branche dédiée.
                        if (autoCheck.ok || DetectionLangueClient.isDescriptionForeignMethod(autoCheck.method)) {
                            const primaryMethod = DetectionLangueClient.extractPrimaryMethod(autoCheck.method);
                            if (primaryMethod) {
                                methodOrError = manageFrenchDetectionMethod(targetDomain as string, primaryMethod);
                                log.info(`Auto-detected and saved method: ${primaryMethod}`);
                            }
                            if (methodOrError instanceof Error) {
                                // ok=true is a FRENCH verdict; we merely failed to make it
                                // usable (empty method, or the storage write failed). Without
                                // this the page falls to the `Could not determine` branch
                                // below and is filtered as non-French.
                                verdictUnavailable = true;
                            }
                        } else if (DetectionLangueClient.isTechnicalFailureMethod(autoCheck.method)) {
                            // Same invariant as the homepage gate, and the same reason not to
                            // run the URL fallback below: checkUrl accepts any .fr host with
                            // zero network work, so it would resurrect a technical failure as
                            // a stored domain-wide method.
                            verdictUnavailable = true;
                            log.warning(`[VERDICT_UNAVAILABLE] Auto-detection returned no linguistic verdict for ${url} (method: ${autoCheck.method}). Skipping the URL fallback.`);
                        } else {
                            // Try URL check fallback
                            const checkUrlResult = await detectionClient.checkUrl(url);
                            if (checkUrlResult.ok) {
                                methodOrError = manageFrenchDetectionMethod(targetDomain as string, checkUrlResult.method);
                                log.info(`Auto-detected (URL) and saved method: ${checkUrlResult.method}`);
                            }
                        }
                    } catch (apiError: any) {
                        log.error(`Detection API error during auto-detection for ${url}: ${apiError.message}`);
                        verdictUnavailable = true;
                    }
                }

                if (methodOrError instanceof Error) {
                    log.error(`Could not determine French detection method for ${url}. Skipping links.`);
                    isEnqueuingLinks = false;
                } else {
                    frenchDetectionMethod = methodOrError as string;

                    if (!content) content = await processPage(page, request.loadedUrl, log);

                    // Challenge check on internal page content
                    const internalChallenge2 = content ? detectChallengePage(content) : null;
                    if (internalChallenge2) {
                        const resolved = await waitForChallengeResolution(page, url, log, internalChallenge2);
                        if (resolved) {
                            content = resolved;
                        } else {
                            log.warning(`Challenge ${internalChallenge2} not resolved for internal page ${url}. Skipping.`);
                            isEnqueuingLinks = false;
                            verdictUnavailable = true;
                        }
                    }

                    // Nothing readable to judge (unresolved challenge above, or a failed
                    // auto-detection further up) ⇒ do not ask detection. Sending the
                    // interstitial markup anyway is how `isEnqueuingLinks` was flipped back
                    // to true on an ok=true answer about the challenge page itself.
                    if (verdictUnavailable) {
                        log.warning(`[VERDICT_UNAVAILABLE] Skipping detection for internal page ${url}: no verdict is obtainable from an unresolved challenge.`);
                    } else {
                        try {
                            const needsNlp = DetectionLangueClient.requiresNlpValidation(frenchDetectionMethod);

                            // When stored method is URL-based or NLP-only, forced_method cannot
                            // validate HTML tags → use NLP to verify actual content instead.
                            // When stored method is HTML-based, use forced_method for fast validation.
                            _timing.detectStartAt = Date.now();
                            const detectResult = await detectionClient.detect(url, content, {
                                forcedMethod: needsNlp ? undefined : frenchDetectionMethod,
                                mode: "simple",
                                useNlpDetection: needsNlp,
                                proxyUrl: proxyUrl ?? undefined,
                            });
                            _timing.detectEndAt = Date.now();
                            _detectMethod = detectResult.method;
                            _detectOk = detectResult.ok;

                            if (detectResult.ok) {
                                isEnqueuingLinks = true;
                            } else if (DetectionLangueClient.isDescriptionForeignMethod(detectResult.method)) {
                                // A727 : décision user 2026-11-27 — la page ouvre encore ses liens
                                // (une page de série anglaise mène à des fiches) mais n'est pas stockée.
                                descriptionForeign = true;
                                isEnqueuingLinks = true;
                            } else if (DetectionLangueClient.isTechnicalFailureMethod(detectResult.method)) {
                                // Same invariant as the homepage gate: an internal page whose
                                // detect failed technically has no verdict either. Internal
                                // pages are the volume, and in update mode each one laundered
                                // here is an `action:'deleted'` claim.
                                verdictUnavailable = true;
                                log.warning(`[VERDICT_UNAVAILABLE] Detection returned no linguistic verdict for internal page ${url} (method: ${detectResult.method}).`);
                            }
                            // No URL fallback after a clean rejection. The forced HTML detect
                            // already analyzed the lang attribute; URL TLD/path signals cannot
                            // override that verdict (aera-sa.fr/de/... leak case). API technical
                            // failures are handled by the surrounding try/catch.
                        } catch (apiError: any) {
                            log.error(`Detection API error for internal page ${url}: ${apiError.message}`);
                            verdictUnavailable = true;
                        }
                    }
                }
            }

            if (isEnqueuingLinks) {
                // === VALIDATED CONTENT BLOCK ===
                if (descriptionForeign && context.statsManager && source !== BO_KNOWN_SOURCE) {
                    await context.statsManager.increment("description_foreign");
                }
                
                // --- UPDATE MODE: Delegate to UpdateChecker ---
                if (context.updateChecker && source) {
                    const httpStatus = response?.status() || 200;
                    const result = await context.updateChecker.checkUrl(
                        request.url,
                        request.loadedUrl,
                        source,
                        httpStatus,
                        !descriptionForeign, // French unless only the description is foreign (A727)
                        descriptionForeign
                    );
                    log.info(`[UpdateChecker] ${result.action}: ${result.url} (${result.reason || ''})`);
                    // A312 D7 : une page bo_known n'est vérifiée que pour son verdict — ni facettes,
                    // ni écriture dataset (routerDefaultHandler), ni enqueueLinks.
                    if (source === BO_KNOWN_SOURCE) {
                        return;
                    }
                } else if (context.dedupManager && !isExisting && !descriptionForeign) {
                    // Legacy: Count as NEW URL only if not existing AND passed validation
                    if (context.statsManager) {
                        await context.statsManager.increment("new_urls");
                        
                        // Fail Fast Check for New URLs
                        if (context.config.maxNewUrls && await context.statsManager.checkThreshold("new_urls", context.config.maxNewUrls)) {
                            log.warning("🛑 Max new URLs limit reached during processing. Stopping.");
                            context.stopReason = "limitNewUrls";
                            await stopCrawler(crawler, "Max new URLs limit reached.");
                            return;
                        }
                    }
                }

                // The facet-relevant view of this URL: the same URL minus the language
                // query param WE injected (transformRequestFunction, :1116). Every
                // consumer below measures parameter-space explosion — a facet trap the
                // SITE generates — so letting them see our own injection is a category
                // error: they would be counting the crawler's behaviour as the site's.
                // Not cosmetic — `shouldStopForQuestionMark` (functions.ts:907) ends the
                // crawl with isError=limitQuestionMark at 100, and `bypassQuestionMark`
                // AND `skipQuestionMark` both default to false (context.ts:41-43,
                // main.ts:104-106), so that stop is live in the default configuration:
                // on a session-i18n site the injection would stop the very crawl it was
                // added to rescue. Derived once; the rest of the handler keeps `url`,
                // which stays the stored + counted page identity.
                const facetUrl = DetectionLangueClient.stripInjectedLanguageParam(url, context.languageQueryParam);

                // Mirror `?` / `#` counters into StatsManager so they appear in the
                // webhook payload (`filtered_qm` / `filtered_hash`). See qmHashTracker.ts.
                trackQmHashStatsForUrl(facetUrl, context.statsManager);

                // Track URLs with '?' and '#' for postNavigationHook limit checks
                if (facetUrl.includes('?')) {
                    context.countQuestionMark++;
                    if (QM_FACET_ENABLED) recordVariant(context.facetVariantCount, facetUrl);
                    // Tier-1 observer (spec 2026-04-17). No-op when observation disabled.
                    recordQuestionMarkObservation(facetUrl);

                    // Phase-2 tier-2 per-param engine (spec 2026-06-16). Off unless QM_TIER2_ENABLED.
                    if (QM_TIER2_ENABLED && context.questionMarkObservationEnabled && storagePath) {
                        if (!context.qmTier2.active && context.questionMarkObservations.domainSpecificCount >= QM_TIER2_TRIGGER) {
                            context.qmTier2.active = true;
                            console.log(`[questionmark] Tier 2 activated at ${context.questionMarkObservations.domainSpecificCount} domain-specific ? URLs.`);
                        }
                        if (context.qmTier2.active && content) {
                            await recordQmTier2Sample(facetUrl, content, context.contentExtractorClient);
                            for (const p of Array.from(context.qmTier2.tally.keys())) {
                                if (!context.qmTier2.decided.has(p) && maybeCommitParam(p)) {
                                    commitToRemoveParam(p, storagePath);
                                }
                            }
                        }
                        maybeDefaultAtCeiling(storagePath);
                    }
                }
                if (url.includes('#')) {
                    context.countDiez++;
                    // Tier-1 auto-decision (spec 2026-04-17). No-op once committed.
                    recordClassification(url);
                    const outcome = maybeCommitDecision();
                    const route = routeDiezOutcome(outcome, DIEZ_TIER2_ENABLED);

                    if (route.action === "commit" && storagePath) {
                        const meta = { source: route.source } as const;
                        if (route.decision === "skipDiez") commitSkipDiez(storagePath, meta);
                        else commitBypassDiez(storagePath, meta);
                    } else if (route.action === "activate") {
                        if (!context.diezTier2.active) {
                            context.diezTier2.active = true;
                            console.log(`[diez] Tier 2 engine activated (tier-1 outcome=${outcome}).`);
                        }
                    }

                    // Tier-2 verification (engine active, not yet committed).
                    if (DIEZ_TIER2_ENABLED && context.diezTier2.active && !context.diezDecisionCommitted && content) {
                        await recordTier2Sample(url, content, context.contentExtractorClient);
                        const t2 = maybeCommitTier2();
                        if (t2 && storagePath) {
                            const meta = { tier: 2 as const, source: "tier2" as const, evidence: tier2Evidence() };
                            if (t2 === "skipDiez") commitSkipDiez(storagePath, meta);
                            else commitBypassDiez(storagePath, meta);
                        }
                    }

                    // Zero-touch floor (mirrors questionMark maybeDefaultAtCeiling): near the
                    // ceiling with no decision yet, default to bypassDiez + arm the 5000-item
                    // backstop so the crawl never dies at limitDiez. Runs in BOTH flag modes,
                    // whatever blocked a decision (tier-2 no comparable pairs, ambiguous-heavy…).
                    if (storagePath) maybeDefaultDiezAtCeiling(storagePath);
                }

                // A727 : description étrangère ⇒ pas d'écriture dataset (la page n'est pas une fiche).
                if (!descriptionForeign) await routerDefaultHandler(
                    request,
                    requestQueue,
                    url,
                    content,
                    targetDomain,
                    title
                );

                // Queue-purge #2: live-add this page's normalized base to the seen oracle —
                // `url` is the final stored+counted identity for every page pushed to the
                // dataset (just above), so the very next discovered link naming the same
                // base with an extra param is caught even within the same crawl.
                // A727 : une page non stockée n'est pas une base « vue » — ses variantes ?param
                // seront visitées et jugées elles-mêmes, jamais déclarées doublons d'une non-fiche.
                if (QM_FACET_ENABLED && !descriptionForeign) context.seenBases.add(baseKeyAbsent(url));

                // --- PRE-BATCH DEDUP: Extract links, batch-check Redis, build local Set ---
                // CRITICAL: transformRequestFunction MUST be synchronous (Crawlee API contract).
                // An async version causes minimatch to receive a Promise instead of a Request,
                // crashing with "Cannot read properties of undefined (reading 'split')".
                let knownUrlsOnPage = new Set<string>();

                if (context.dedupManager && !page.isClosed()) {
                    try {
                        // 1. Extract all <a href> links from the page
                        const rawLinks = await page.$$eval('a[href]', (anchors: HTMLAnchorElement[]) =>
                            anchors.map(a => a.href).filter(href => href && href.startsWith('http'))
                        );

                        if (rawLinks.length > 0) {
                            // 2. Batch-check against Redis in a single round-trip
                            knownUrlsOnPage = await context.dedupManager.isKnownBatch(rawLinks);
                        }
                    } catch (e) {
                        // Non-fatal: proceed without pre-filtering; the handler-level dedup
                        // (line ~176) still catches duplicates. A torn-down page (a concurrent
                        // /stop or shutdown closed the pool mid-handler) is benign — log it
                        // quietly, not as a warning that surfaces in Python as "Erreur crawling".
                        if (isPageClosedError(String(e))) {
                            log.debug(`Pre-batch link extraction skipped (page closed): ${e}`);
                        } else {
                            console.warn(`Pre-batch link extraction failed: ${e}`);
                        }
                    }
                }

                await enqueueLinks({
                    strategy: "same-domain",
                    exclude: enqueueLinksExcludePath,
                    transformRequestFunction: (request) => {
                        // 1. Robots Check
                        if (robots && !robots.isAllowed(request.url, "Googlebot")) {
                            logBlocked('robots.txt', request.url);
                            return false;
                        }

                        // Action-anchor strip (root fix for the #elementor-action
                        // duplicate-fetch overload). Runs before skip/remove so the
                        // '#' is gone and fragmentAwareUniqueKey collapses variants.
                        if (actionAnchorStripEnabled()) {
                            const strippedAa = stripActionAnchor(request.url);
                            if (strippedAa !== request.url) {
                                request.url = strippedAa;
                                context.actionAnchorsStripped++;
                            }
                        }

                        // 2. Initial CLEANING of the URL (Moved to TOP)
                        // This ensures we strip parameters BEFORE checking forbidden list
                        const { skipQuestionMark, skipDiez, toKeep, toRemove } = context.config;
                        
                        // ALWAYS_REMOVE_PARAMS is defined at module level to avoid
                        // re-instantiation on every discovered link.

                        // Strip empty fragment (#) — "page#" and "page" are identical content
                        request.url = stripEmptyFragment(request.url);

                        // Always strip the "Always Remove" list first (skipQuestionMark=false: only remove alwaysRemove params)
                        request.url = processUrl(request.url, false, false, { toRemove: ALWAYS_REMOVE_PARAMS });

                        // Per-domain toRemove (tier-2 commits + human --toremove) must apply to EVERY
                        // discovered link, not only under the skip sledgehammers. Without this a tier-2
                        // commit ('q' -> toRemove) never strips newly-discovered ?q= links (gate bug,
                        // spec 2026-06-29 Part A). Mirrors the unconditional ALWAYS_REMOVE_PARAMS call above.
                        if (toRemove && toRemove.length > 0) {
                            request.url = processUrl(request.url, false, false, { toRemove });
                        }

                        // Now apply the dynamic config (skipQuestionMark, etc)
                        if (skipQuestionMark || skipDiez) {
                            let parameters = {};
                            if (toKeep && toKeep.length > 0) parameters = { toKeep };
                            if (toRemove && toRemove.length > 0) parameters = { ...parameters, toRemove };
                            
                            request.url = processUrl(
                                request.url,
                                skipQuestionMark,
                                skipDiez,
                                parameters
                            );
                        }

                        // 2b. Session-based i18n: propagate language query param
                        // When the homepage was detected via ?lang=fr (pattern_match_query),
                        // internal URLs often don't carry that param. Append it so the server
                        // serves French content instead of the default language.
                        if (context.languageQueryParam) {
                            try {
                                const reqUrl = new URL(request.url);
                                if (!reqUrl.searchParams.has(context.languageQueryParam.key)) {
                                    reqUrl.searchParams.set(
                                        context.languageQueryParam.key,
                                        context.languageQueryParam.value
                                    );
                                    request.url = reqUrl.toString();
                                }
                            } catch {
                                // Invalid URL — skip param injection
                            }
                        }

                        // 3. Security Checks & Forbidden Params
                        // Now that URL is clean, we check if it still contains forbidden stuff
                        try {
                            const reqUrlObj = new URL(request.url);

                            // Forbidden Params Check
                            for (const param of FORBIDDEN_PARAMS) {
                                if (reqUrlObj.searchParams.has(param) ||
                                    Array.from(reqUrlObj.searchParams.keys()).some(key => key.startsWith(param))) {
                                    logBlocked('forbidden-param', `"${param}": ${request.url}`);
                                    return false;
                                }
                            }

                            // Spider Trap Checks
                            if (request.url.includes('/quotation/cart/') ||
                                request.url.includes('/cart/cart/') ||
                                request.url.includes('/catalog/product_compare/')) {
                                logBlocked('spider-trap', request.url);
                                return false;
                            }

                            // Download Route Checks (extension-less URLs that serve binary content)
                            if (/\/(download|export|print|telecharger|telechargement)\//i.test(request.url)) {
                                logBlocked('download-route', request.url);
                                return false;
                            }

                            if (/\/url\/[a-zA-Z0-9]{20,}/.test(request.url)) {
                                logBlocked('base64-url', request.url);
                                return false;
                            }

                            // External Domain Check: allow URLs matching either domain or site hostname
                            const reqHost = reqUrlObj.hostname;
                            const isReqInternal = (targetDomain && reqHost.includes(targetDomain))
                                || (siteHostname && reqHost.includes(siteHostname));
                            if (!isReqInternal) {
                                logBlocked('external-domain', request.url);
                                return false;
                            }

                            // A545 (a) : hôte exclu par le BO (sous-domaine qui est un autre domaine de
                            // la base). S'ajoute au contrôle 'external-domain' ci-dessus, sans le remplacer.
                            if (isExcludedHost(reqHost, context.config.excludeHosts)) {
                                logBlocked('excluded-host', request.url);
                                return false;
                            }

                        } catch (e) {
                            console.error(`Invalid URL in transformRequestFunction: ${request.url}`);
                            return false;
                        }

                        // Regional variant exclusion: block links to excluded regional paths
                        if (context.excludedRegionalPaths.length > 0 &&
                            DetectionLangueClient.isExcludedRegionalPath(request.url, context.excludedRegionalPaths)) {
                            logBlocked('regional-variant', request.url);
                            return false;
                        }

                        // Queue-purge #1: facet cap — drop discovered variants once the base is saturated.
                        if (QM_FACET_ENABLED && isOverCap(context.facetVariantCount, request.url, QM_FACET_CAP_K)) {
                            logBlocked('facet-cap', request.url);
                            return false;
                        }

                        // R23 (2): non-HTML prefix gate (b1). Synchronous on purpose: the counter
                        // is fire-and-forget (void … .catch) so transformRequestFunction stays sync.
                        if (context.nonHtmlPrefix && !context.nonHtmlPrefix.check(request.url, "enqueue")) {
                            logBlocked('nonhtml-prefix', request.url);
                            if (context.statsManager) void context.statsManager.increment("filtered_nonhtml").catch(() => {});
                            return false;
                        }

                        // Queue-purge #2: filter-on-seen-base — drop a discovered variant whose
                        // param removal yields a base already crawled (structural, no content
                        // comparison; R1 allowlist protects lang/currency/etc.).
                        // The target is RECORDED, not just logged: a queue rejection that leaves
                        // a fiche active in the BO must be a declared event, not a log line.
                        // recordQmCollapsed is synchronous (an array push), so the Crawlee
                        // contract at :1063-1065 — transformRequestFunction MUST be synchronous
                        // — is not in play here.
                        if (QM_FACET_ENABLED) {
                            const _fosTarget = filterParamCollapseTarget(request.url, context.seenBases);
                            if (_fosTarget !== null) {
                                recordQmCollapsed(request.url, _fosTarget, 'filter_on_seen', 'enqueue');
                                logBlocked('filter-on-seen', request.url);
                                return false;
                            }
                        }

                        // 4. Pre-Crawl Deduplication (SYNCHRONOUS via pre-built Set)
                        // The Set was populated before enqueueLinks by batch-checking Redis.
                        // This avoids the async trap while still leveraging Redis dedup.
                        if (knownUrlsOnPage.has(request.url)) {
                            return false;
                        }

                        request.userData = { source: 'discovered' };
                        // Phase-2: pin the dedup identity to the fragment-bearing URL so
                        // base#a / base#b do not collapse to base. No-op once skipDiez
                        // has stripped '#' from request.url.
                        request.uniqueKey = fragmentAwareUniqueKey(request.url);
                        return request;
                    },
                });

                // Post-process blocked URLs for logging (Async Dedup)
                if (context.dedupManager && blockedBuffer.length > 0) {
                     try {
                         const allUrls = blockedBuffer.map(b => b.url);
                         const newUrls = await context.dedupManager.filterNewBlockedBatch(allUrls);
                         const newUrlsSet = new Set(newUrls);
                         
                         const loggedLocal = new Set<string>();
                         // A545 : liens distincts refusés pour hôte exclu (un lien de menu vu sur 280 pages compte 1).
                         let excludedHostLinks = 0;
                         for(const item of blockedBuffer) {
                             if(newUrlsSet.has(item.url) && !loggedLocal.has(item.url)) {
                                 console.log(`🚫 [${item.reason}] ${item.url}`);
                                 loggedLocal.add(item.url);
                                 if (item.reason === 'excluded-host') excludedHostLinks++;
                             }
                         }
                         if (excludedHostLinks > 0 && context.statsManager) {
                             await context.statsManager.increment("excluded_host_link", excludedHostLinks);
                         }
                     } catch (e) {
                         console.warn("Failed to log blocked URLs via Redis:", e);
                     }
                }
            } else if (verdictUnavailable) {
                // No verdict was obtained, so there is nothing to CONCLUDE — but the
                // occurrence itself must be counted. Still forbidden here: `filtered_nonfr`
                // (the BO reads it as isError='not_french'), the `nfr-{domain}` write, and
                // `updateChecker.checkUrl` (it would answer isEligible=false and claim
                // action:'deleted' on a page we never managed to read).
                log.warning(`[VERDICT_UNAVAILABLE] No linguistic verdict for ${url} — not counted as non-French, not stored in nfr-, no eligibility claim.`);

                // The PARTIAL outage is the dangerous band: enough pages judged that the
                // dataset is non-empty and coverage stays above the BO's thresholds, the rest
                // silently protected, on a run labelled healthy. Before this counter the only
                // trace was the log line above — no counter, no message, no field — so nobody
                // could count the class, which is how it survived. One increment here covers
                // ALL TEN `verdictUnavailable` sites (:645 :715 :768 homepage, :825 :850 :857
                // :869 :890 :925 :934 internal), because they all converge on this branch:
                // every one of them leaves `isEnqueuingLinks` false, and the homepage exit-10
                // guard at :794 deliberately falls through instead of returning.
                //
                // NOT `errors`: that counter fed the BO health guard and the two deletion
                // caps, so incrementing it here would re-arm brakes that block ALL destructive
                // processing — a different decision, out of scope (spec §7).
                //
                // No `crawlErrorMessage` either: it is ONE per-crawl slot (context.ts:88)
                // that wins over everything at main.ts:1229 and is truncated to 250 chars, and
                // most writers are unconditional — a per-page write from here would let the
                // last unjudged internal page overwrite a graver, actionable cause (`Erreur
                // HTTP …`, `Site protégé par … (challenge non résolu)`, or the homepage's own
                // `Détection indisponible : …`). A per-crawl count is the right shape for a
                // per-crawl field; the message stays owned by the homepage sites.
                if (context.statsManager && source !== BO_KNOWN_SOURCE) await context.statsManager.increment("verdict_unavailable");
                // A312 D2 : une URL bo_known sans verdict ne compte que dans bo_known_errors, ni verdict_unavailable ni sidecar.
                if (source === BO_KNOWN_SOURCE && context.updateChecker) await context.updateChecker.recordBoKnownUnjudged();
                // ...but writing nothing is not enough: the BO's second pass subtracts
                // "URLs Milvus holds" minus "URLs in the new dataset" and deactivates the
                // remainder, so a page with no verdict is an orphan BY CONSTRUCTION.
                // Record it so the BO can put it back on the recrawled side, exactly as
                // it already does with `__collapsed_urls.json`.
                //
                // BOTH identities, because they can be two different rows in Milvus and
                // only coincide when there was no redirect: `request.url` is the seeded
                // identity Milvus holds (what UpdateChecker calls `originalUrl` when it
                // emits deleted/redirected), `url` is the loaded identity a dataset row
                // would have carried — and :540 marks the loaded URL as known, so the
                // redirect destination may never be crawled on its own either. The
                // sidecar dedupes, so the common case stores one entry.
                //
                // All ten `verdictUnavailable` sites converge here, homepage included: an
                // unjudged homepage enqueues no links, so the crawl stores nothing and the
                // BO stops at `insufficientData` (`stored_files_count <= 1`) long before
                // the orphan pass — this sidecar is `__`-prefixed precisely so it cannot
                // disturb that count.
                if (source !== BO_KNOWN_SOURCE) recordUnjudgedUrls(targetDomain, [request.url, url]);
            } else {
                log.warning(`Le site ${url} n'est pas en Français.`);
                // Revive the (previously dead) filtered_nonfr counter → the terminal webhook
                // carries a machine-readable non-French signal that the BO turns into isError='not_french'.
                if (context.statsManager && source !== BO_KNOWN_SOURCE) await context.statsManager.increment("filtered_nonfr");

                // --- UPDATE MODE: Non-French page = not eligible ---
                if (context.updateChecker && source) {
                    const httpStatus = response?.status() || 200;
                    const result = await context.updateChecker.checkUrl(
                        request.url,
                        request.loadedUrl,
                        source,
                        httpStatus,
                        false // NOT French
                    );
                    log.info(`[UpdateChecker] ${result.action}: ${result.url} (not_french)`);
                    // A312 D7 : ni écriture nfr-, ni tryClaim(url) brut sur pushedSet (pushed:), qui priverait
                    // la copie native de la même URL de sa ligne nfr- (son verdict passe par checked:).
                    if (source === BO_KNOWN_SOURCE) {
                        return;
                    }
                }

                if (!content) content = await processPage(page, request.loadedUrl, log);
                let dataset = await Dataset.open("nfr-" + targetDomain);
                // PushedSet guard (fail-open). Truth-table equivalent to functions.ts:1635 inverted form.
                if (!context.pushedSet || (await context.pushedSet.tryClaim(url))) {
                    await dataset.pushData({ url, content });
                }
            }
        } else {
            console.log(`Doublon url : ${url}`);
        }

        // Signal that homepage detection is complete (for update mode two-phase seeding).
        // Must be OUTSIDE the isDoublon check — homepage may be marked as Doublon
        // in update mode (pre-added to DedupManager during Phase 1 seeding).
        if (matchesMainSite(request.url, site) && context.homepageReady) {
            context.homepageReady.resolve();
        }
        } finally {
            // Single exit hook for ALL paths (return, throw, early break). When
            // TIMING_ENABLED=false, context.timingRecorder is undefined and the
            // optional chain is a no-op — zero overhead.
            context.timingRecorder?.recordPage(
                buildTimingEntry(_timing, url, _detectMethod, _detectOk),
            );
            // Drop the per-attempt marker so a Crawlee retry on the same Request
            // does not reuse stale dequeueAt/postNavAt from the previous attempt
            // (T3 review note N-4). preNavigationHook will repopulate.
            try { delete (request.userData as any)._timing; } catch { /* best-effort */ }
        }
    }
);
