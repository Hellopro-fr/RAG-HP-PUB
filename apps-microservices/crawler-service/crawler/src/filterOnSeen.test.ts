import { test } from "node:test";
import assert from "node:assert/strict";
import { isFilterParam, filterParamCollapseTarget } from "./filterOnSeen.js";
import { baseKeyAbsent } from "./urlBase.js";

const seen = new Set<string>([ baseKeyAbsent("https://x.fr/c/?idRubrique=5") ]);

test("filtered view of a seen base is detected", () => {
    assert.equal(isFilterParam("https://x.fr/c/?idRubrique=5&filtrage=1", seen), true);
});
test("the seen base itself is not a filtered view", () => {
    assert.equal(isFilterParam("https://x.fr/c/?idRubrique=5", seen), false);
});
test("R1 allowlist params never trigger", () => {
    const s = new Set<string>([ baseKeyAbsent("https://x.fr/c/") ]);
    assert.equal(isFilterParam("https://x.fr/c/?lang=en", s), false);
});
test("no seen base -> not a filter", () => {
    assert.equal(isFilterParam("https://x.fr/c/?filtrage=1", new Set()), false);
});
test("pagination params never trigger (page 2 must not collapse onto seen page 1)", () => {
    const s = new Set<string>([ baseKeyAbsent("https://x.fr/c/") ]);
    assert.equal(isFilterParam("https://x.fr/c/?page=2", s), false);
    assert.equal(isFilterParam("https://x.fr/c/?paged=3", s), false);
});
test("filterParamCollapseTarget returns the seen base (baseKeyWithout the filter param)", () => {
    assert.equal(
        filterParamCollapseTarget("https://x.fr/c/?idRubrique=5&filtrage=1", seen),
        baseKeyAbsent("https://x.fr/c/?idRubrique=5"),
    );
});
test("filterParamCollapseTarget: single-param filtered view collapses onto the bare base", () => {
    const s = new Set<string>([ baseKeyAbsent("https://x.fr/c/") ]);
    assert.equal(filterParamCollapseTarget("https://x.fr/c/?f_place=47", s), baseKeyAbsent("https://x.fr/c/"));
});
test("filterParamCollapseTarget: null for pagination/meaningful params", () => {
    const s = new Set<string>([ baseKeyAbsent("https://x.fr/c/") ]);
    assert.equal(filterParamCollapseTarget("https://x.fr/c/?page=2", s), null);
    assert.equal(filterParamCollapseTarget("https://x.fr/c/?lang=en", s), null);
});
test("filterParamCollapseTarget: null when nothing matches", () => {
    assert.equal(filterParamCollapseTarget("https://x.fr/c/?filtrage=1", new Set()), null);
    assert.equal(filterParamCollapseTarget("https://x.fr/other?filtrage=1", seen), null);
});
test("isFilterParam agrees with filterParamCollapseTarget", () => {
    for (const u of ["https://x.fr/c/?idRubrique=5&filtrage=1", "https://x.fr/c/?idRubrique=5", "https://x.fr/c/?page=2"]) {
        assert.equal(isFilterParam(u, seen), filterParamCollapseTarget(u, seen) !== null);
    }
});
test("filterParamCollapseTarget: a WordPress ?page_id=N link is a page, not a filter", () => {
    const s = new Set<string>([ baseKeyAbsent("https://x.fr/"), baseKeyAbsent("https://x.fr/?page_id=5") ]);
    assert.equal(filterParamCollapseTarget("https://x.fr/?page_id=328", s), null);
    assert.equal(filterParamCollapseTarget("https://x.fr/?PAGE_ID=328", s), null);
    // A real filter on top of a page_id still collapses onto that page, never onto the homepage.
    assert.equal(
        filterParamCollapseTarget("https://x.fr/?page_id=5&orderby=price", s),
        baseKeyAbsent("https://x.fr/?page_id=5"),
    );
});
test("filterParamCollapseTarget: plugin-named list pages (product-page, pg, sf_paged) are pagination", () => {
    const s = new Set<string>([ baseKeyAbsent("https://x.fr/c/"), baseKeyAbsent("https://x.fr/c/?pg=2") ]);
    for (const q of ["product-page=2", "pg=124", "sf_paged=7", "PG=3"]) {
        assert.equal(filterParamCollapseTarget(`https://x.fr/c/?${q}`, s), null, q);
    }
    // Still filters: a page size, a sort on top of a list page.
    assert.equal(filterParamCollapseTarget("https://x.fr/c/?products-per-page=12", s), baseKeyAbsent("https://x.fr/c/"));
    assert.equal(filterParamCollapseTarget("https://x.fr/c/?pg=2&orderby=price", s), baseKeyAbsent("https://x.fr/c/?pg=2"));
});
