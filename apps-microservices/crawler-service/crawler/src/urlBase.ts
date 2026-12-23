/**
 * Crawlee-free URL base-key helpers. Single home so facetCap / filterOnSeen /
 * questionMarkTier2 share one canonicalization and stay tsx-testable.
 */
export const PAGINATION_PARAMS = ["page", "p", "paged", "start", "offset"];

/**
 * Query keys whose VALUE names the page itself, not a view of it: WordPress "plain" links
 * (`/?page_id=328`). Dropping one yields the homepage, a different page, so these keys are never
 * a filter (`filterOnSeen`) nor a facet variant (`variantSignature`).
 *
 * Kept apart from PAGINATION_PARAMS because `canonicalBase` gives that list its own meaning.
 */
export const CONTENT_ID_PARAMS: readonly string[] = ["page_id"];

/**
 * List pages 2, 3… under a plugin's own name: WooCommerce shortcode (`product-page`), Search &
 * Filter (`sf_paged`), and `pg`. Same treatment as PAGINATION_PARAMS in the filter and the facet
 * cap. Kept out of PAGINATION_PARAMS so that `canonicalBase` can still merge a page 2 that is
 * identical to page 1.
 *
 * Explicit names, not a `*page*` pattern: `products-per-page` is a view, and paging widgets
 * inside a product page (`iPage`) would add copies of that product.
 */
export const LIST_PAGE_PARAMS: readonly string[] = ["product-page", "pg", "sf_paged"];

/** Params that lead to other content: never a filter, never a facet variant. */
export const NON_FILTER_PARAMS: readonly string[] = [...PAGINATION_PARAMS, ...CONTENT_ID_PARAMS, ...LIST_PAGE_PARAMS];

/**
 * The query keys `DetectionLangueClient.extractLanguageQueryParam` can elect — hence the exact
 * set the `?lang=fr` propagation can inject, and the set the `?`-machinery must never remove:
 * stripping one mid-crawl undoes the propagation on the session-i18n sites it rescues.
 *
 * Single definition, three consumers: `DetectionLangueClient.extractLanguageQueryParam` (which
 * elects them), `questionMarkTier2.candidateParams` (tier-2 sampling) and
 * `questionMarkDecision.readQmPersistedDecision` (OOM-relaunch rehydration).
 *
 * It lives HERE and not next to `extractLanguageQueryParam` for a measured reason:
 * `DetectionLangueClient` imports `p-limit@5`, which is ESM-only, and both `questionMarkTier2`
 * and `questionMarkDecision` are loaded through `createRequire` (CJS) by their siblings — a
 * transitive p-limit import there fails with ERR_INVALID_URL_SCHEME. This module is
 * dependency-free by design, which is what makes it importable from both worlds.
 *
 * NOT the same list as `filterOnSeen.MEANINGFUL_OPTIONAL_PARAMS`: that one serves a different
 * filter, omits `locale`/`language`, and carries `devise`/`currency`/`region`.
 */
export const LANGUAGE_PARAMS: readonly string[] = ["lang", "locale", "language", "hl"];

/** origin + pathname; drops query + fragment. Parse-fail -> original url. */
export const pathBaseKey = (url: string): string => {
    try { const u = new URL(url); return u.origin + u.pathname; } catch { return url; }
};

/** Sorted query string, pagination and content-id params removed. Parse-fail -> "". */
export const variantSignature = (url: string): string => {
    try {
        const u = new URL(url);
        for (const p of NON_FILTER_PARAMS) u.searchParams.delete(p);
        u.searchParams.sort();
        return u.searchParams.toString();
    } catch { return ""; }
};

/** URL with param p removed, remaining params sorted. Parse-fail -> url. */
export const baseKeyWithout = (url: string, p: string): string => {
    try { const u = new URL(url); u.searchParams.delete(p); u.searchParams.sort(); return u.toString(); }
    catch { return url; }
};

/** URL with params sorted (nothing removed). Parse-fail -> url. */
export const baseKeyAbsent = (url: string): string => {
    try { const u = new URL(url); u.searchParams.sort(); return u.toString(); }
    catch { return url; }
};

export const hasParam = (url: string, p: string): boolean => {
    try { return new URL(url).searchParams.has(p); } catch { return false; }
};
