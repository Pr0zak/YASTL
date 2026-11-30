/**
 * Turn a stored model description into display blocks.
 *
 * Descriptions arrive from many places: typed by hand, scraped from model
 * sites (sometimes still HTML, often with entities such as &#34;), or lifted
 * from a README. Shown raw in a pre-wrap box they read as broken: encoded
 * quotes, list items run together, "***UPDATE***" markers and runs of empty
 * lines. This returns plain blocks the template renders as text nodes, so
 * nothing from a description is ever inserted as HTML.
 *
 * @param {string} raw
 * @returns {Array<{type: 'p', text: string} | {type: 'ul', items: string[]}>}
 */
export function formatDescription(raw) {
    if (!raw) return [];
    let text = String(raw).replace(/\r\n?/g, '\n');

    // HTML structure becomes line structure before the tags are dropped.
    text = text
        .replace(/<\s*br\s*\/?>/gi, '\n')
        .replace(/<\s*li[^>]*>/gi, '\n- ')
        .replace(/<\s*\/\s*li\s*>/gi, '\n')
        .replace(/<\s*\/\s*(p|div|ul|ol|h[1-6])\s*>/gi, '\n\n')
        .replace(/<[^>]+>/g, '');

    text = decodeEntities(text)
        // Markdown-ish emphasis markers are noise once the bold is gone.
        .replace(/\*{2,}/g, '')
        .replace(/\u00a0/g, ' ');

    const blocks = [];
    for (const chunk of text.split(/\n\s*\n/)) {
        const lines = chunk.split('\n').map((l) => l.trim()).filter(Boolean);
        if (!lines.length) continue;
        const bullet = /^([-*•–]|\d+[.)])\s+/;
        if (lines.every((l) => bullet.test(l))) {
            const items = lines.map((l) => l.replace(bullet, ''));
            if (blocks.at(-1)?.type === 'ul') blocks.at(-1).items.push(...items);
            else blocks.push({ type: 'ul', items });
        } else {
            blocks.push({ type: 'p', text: lines.join('\n') });
        }
    }
    return blocks;
}

const NAMED = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0', ndash: '–', mdash: '—', hellip: '…', rsquo: '’', lsquo: '‘', rdquo: '”', ldquo: '“', deg: '°', times: '×' };

function decodeEntities(text) {
    return text.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (m, code) => {
        if (code[0] === '#') {
            const n = code[1].toLowerCase() === 'x' ? parseInt(code.slice(2), 16) : parseInt(code.slice(1), 10);
            return Number.isFinite(n) && n > 0 && n < 0x110000 ? String.fromCodePoint(n) : m;
        }
        return NAMED[code.toLowerCase()] ?? m;
    });
}
