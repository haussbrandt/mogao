// Map only Unicode radicals. Each replacement remains one code point, but
// some replacements occupy two UTF-16 positions instead of one.
const HAS_RADICAL = /[\u2e80-\u2fd5]/u;

function normalizeRadicals(text) {
  if (!HAS_RADICAL.test(text)) return text;
  return text.replace(/[\u2e80-\u2fd5]/gu, ch => radicalEquivalents[ch] ?? ch);
}
