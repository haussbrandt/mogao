// Shared by the reader, video player and coverage dialog. Match core/coverage.py.
const NUMBERS = new Set("零一二三四五六七八九十百千万亿两萬億兩〇");
const BU_IDIOMS = new Set(["不得了", "不要紧", "不要緊", "不得不", "不由得"]);

function isAllNumbers(word) {
  if (word.length === 0) return false;
  for (const ch of word) {
    if (!NUMBERS.has(ch)) return false;
  }
  return true;
}

function compositionalMetadata(word) {
  if (isAllNumbers(word)) {
    return { alwaysKnown: true, compBase: null };
  }
  if (word.length >= 2 && /[们們]$/u.test(word)) {
    return { alwaysKnown: false, compBase: word.slice(0, -1) };
  }
  if (word.length >= 2 && word.startsWith("第")) {
    return { alwaysKnown: isAllNumbers(word.slice(1)), compBase: null };
  }
  if (word.length >= 2 && word.startsWith("不") && !BU_IDIOMS.has(word)) {
    return { alwaysKnown: false, compBase: word.slice(1) };
  }
  return { alwaysKnown: false, compBase: null };
}

function isCompositionallyKnown(word, known) {
  const { alwaysKnown, compBase } = compositionalMetadata(word);
  return alwaysKnown || (compBase !== null && known.has(compBase));
}
