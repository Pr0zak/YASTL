import { test } from 'node:test';
import assert from 'node:assert/strict';
import { formatDescription } from '../src/description.js';

test('decodes entities and drops emphasis markers', () => {
    const b = formatDescription('***UPDATE NOTES*** Say &#34;hi&#34; &amp; bye');
    assert.deepEqual(b, [{ type: 'p', text: 'UPDATE NOTES Say "hi" & bye' }]);
});

test('collapses runs of blank and nbsp-only lines into paragraph breaks', () => {
    const b = formatDescription('One\r\n\r\n \r\n\r\nTwo\r\n\r\n \r\n\r\nThree');
    assert.deepEqual(b.map((x) => x.text), ['One', 'Two', 'Three']);
});

test('turns HTML lists and paragraphs into blocks', () => {
    const b = formatDescription('<p>Intro</p><ul><li>First</li><li>Second</li></ul>');
    assert.deepEqual(b, [
        { type: 'p', text: 'Intro' },
        { type: 'ul', items: ['First', 'Second'] },
    ]);
});

test('keeps plain dash lists as lists', () => {
    const b = formatDescription('Features\n\n- a\n- b');
    assert.deepEqual(b[1], { type: 'ul', items: ['a', 'b'] });
});

test('never passes markup through', () => {
    const b = formatDescription('<script>alert(1)</script><img src=x onerror=y>ok');
    assert.equal(b.length, 1);
    assert.ok(!b[0].text.includes('<'));
});

test('empty input gives no blocks', () => {
    assert.deepEqual(formatDescription(''), []);
    assert.deepEqual(formatDescription(null), []);
});
