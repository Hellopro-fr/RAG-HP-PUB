// A727 — a dataset page whose product description is foreign is deleted with reason
// `not_eligible` (the only 2xx reason the BO deletion filter keeps: 404, 410, not_eligible)
// plus `detail: 'description_foreign'` (ignored by the BO), and with NO breaker counter:
// `errors` feeds the health verdict (combined) and `not_eligible` the not-eligible breaker
// (0.5), whose trip locks the domain out of future updates BO-side.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { UpdateChecker } from '../class/UpdateChecker.js';
import { PushedSet } from '../class/PushedSet.js';

function makeMockRedisClient() {
    const seen = new Set<string>();
    return {
        isOpen: true,
        async sAdd(_key: string, member: string) {
            if (seen.has(member)) return 0;
            seen.add(member);
            return 1;
        },
        async sRem(_key: string, member: string) { seen.delete(member); return 1; },
        async expire(_key: string, _ttl: number) { return 1; },
        async del(_key: string) { return 1; },
    };
}

function makeChecker(inDataset: boolean) {
    const pushedSet = new PushedSet(makeMockRedisClient() as any, 'crawl-update');
    const calls: string[] = [];
    const stats = { async increment(counter: string) { calls.push(counter); }, _calls: calls };
    const writes: Array<[string, any]> = [];
    const writer = { async writeLine(filename: string, data: any) { writes.push([filename, data]); }, _calls: writes };
    const consolidator = { async isInDataset(_url: string) { return inDataset; }, async cleanup() {} };
    const checker = new UpdateChecker(consolidator as any, stats as any, writer as any, pushedSet);
    return { checker, stats, writer };
}

const URL = 'https://www.toa.fr/produits/a-3548d-1ce/';

// The line as JsonlWriter really writes it: JSON.stringify drops a key whose value is undefined.
const written = (line: any) => JSON.parse(JSON.stringify(line));

test('dataset 200, foreign description: deleted as not_eligible with detail description_foreign, only accounted counted', async () => {
    const { checker, stats, writer } = makeChecker(true);
    const r = await checker.checkUrl(URL, URL, 'dataset', 200, false, true);
    assert.equal(r.action, 'deleted');
    assert.equal(r.reason, 'not_eligible');
    assert.equal(r.detail, 'description_foreign');
    assert.equal(writer._calls.length, 1);
    assert.equal(writer._calls[0][0], UpdateChecker.DELETED_FILE);
    const line = written(writer._calls[0][1]);
    assert.equal(line.reason, 'not_eligible');
    assert.equal(line.detail, 'description_foreign');
    assert.deepEqual(stats._calls, ['accounted'], 'neither errors nor not_eligible');
});

test('non-dataset 200, foreign description: ignored, nothing written, no counter', async () => {
    const { checker, stats, writer } = makeChecker(false);
    const r = await checker.checkUrl(URL, URL, 'discovered', 200, false, true);
    assert.equal(r.action, 'ignored');
    assert.equal(writer._calls.length, 0);
    assert.deepEqual(stats._calls, []);
});

test('descriptionForeign=false keeps the not_eligible path byte for byte, no detail key written', async () => {
    const { checker, stats, writer } = makeChecker(true);
    const r = await checker.checkUrl(URL, URL, 'dataset', 200, false, false);
    assert.equal(r.reason, 'not_eligible');
    assert.deepEqual(stats._calls, ['errors', 'not_eligible', 'accounted']);
    assert.equal(writer._calls.length, 1);
    // writeJsonl hands the writer a `detail` key set to undefined: only the written JSON counts.
    assert.equal('detail' in written(writer._calls[0][1]), false);
});
