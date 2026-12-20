// Map only Unicode radicals. Each replacement remains one code point, but
// some replacements occupy two UTF-16 positions instead of one.
const HAS_RADICAL = /[\u2e80-\u2fd5]/u;

function normalizeRadicals(text) {
  if (!HAS_RADICAL.test(text)) return text;
  return text.replace(/[\u2e80-\u2fd5]/gu, ch => radicalEquivalents[ch] ?? ch);
}

// Match core/characters.py. Only horizontal gaps between Han characters
// can disappear. Preserve word boundaries in other scripts.
const space = /[\t\p{Zs}\ufeff]/u.source;
const wordGap = new RegExp(
  `(?<=\\p{Script=Han})(?:${space}*[·•・･]${space}*|${space}+)(?=\\p{Script=Han})|(${space}+)`, "gu",
);

function comparisonKey(text) {
  text = normalizeRadicals(text);
  if (!/[\t\p{Zs}\ufeff·•・･]/u.test(text)) return text;
  return text.replace(wordGap, (_, gap) => gap ? " " : "");
}

// DOM ranges are in UTF-16. Keep both edges so a gap between separate
// words is left unhighlighted, while an internal gap stays in the word.
const sourceUnit = new RegExp(wordGap.source + "|(.)", "gsu");
function comparisonText(text) {
  const ranges = [];
  let key = "";
  for (const match of text.matchAll(sourceUnit)) {
    if (!match[1] && !match[2]) continue;
    key += match[1] ? " " : match[2];
    ranges.push([match.index, match.index + match[0].length]);
  }
  return { key: normalizeRadicals(key), ranges };
}
