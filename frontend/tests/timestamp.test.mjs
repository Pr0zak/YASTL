import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parseTimestamp } from '../src/search.js';

process.env.TZ = 'America/Chicago';

test('reads SQLite timestamps as UTC', () => {
    assert.equal(parseTimestamp('2026-12-22 18:00:00').toISOString(), '2026-12-22T18:00:00.000Z');
});

test('keeps a timezone that is already given', () => {
    assert.equal(parseTimestamp('2026-12-22T18:00:00+02:00').toISOString(), '2026-12-22T16:00:00.000Z');
});
