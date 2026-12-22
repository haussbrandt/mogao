const MAX_WORD_LEN = 8;
const OOV_PENALTY = Math.log(50_001);
const LENGTH_BONUS = 4;
const NO_FREQ_UNKNOWN = 8000;
// Math.log can differ by one floating-point bit between JS engines and Python.
// Treat numerically equal path costs as ties before comparing segment counts.
const RANK_EPSILON = 1e-10;
const NUMBERS = new Set("零一二三四五六七八九十百千万亿两萬億兩〇");
let _known = null;

const PUNCT_RE =
  /^[\s\p{P}\p{Z}\p{C}！？。，、；：""''「」『』【】〔〕…—～·×÷]+$/u;
const NUMBER_RE = /^[0-9０-９]+$/u;

function isPunct(s) {
  return s.length > 0 && (PUNCT_RE.test(s) || NUMBER_RE.test(s));
}

function isCompositionallyKnown(word, known) {
  // Pure Chinese numbers: 一百, 三十四, 两千, 零...
  if (word.length > 0 && [...word].every((ch) => NUMBERS.has(ch))) {
    return true;
  }

  // 们 pluralization: 他→他们, 我→我们, etc.
  if (word.length >= 2 && /[们們]$/u.test(word)) {
    return known.has(word.slice(0, -1));
  }

  // 第X ordinals: 第一, 第二, 第三...
  if (word.length >= 2 && word.startsWith("第")) {
    return [...word.slice(1)].every((ch) => NUMBERS.has(ch));
  }

  // 不 + known word negation (skip known idioms)
  const BU_IDIOMS = new Set(["不得了", "不要紧", "不要緊", "不得不", "不由得"]);
  if (word.length >= 2 && word.startsWith("不") && !BU_IDIOMS.has(word)) {
    return known.has(word.slice(1));
  }

  return false;
}

function buildKnownSet() {
  return new Set([
    ...window.MOGAO_CONFIG.knownWords,
    ...Object.keys(window.MOGAO_CONFIG.localKnownWords || {}),
  ].map(comparisonKey));
}

// The reader populates this during dictionary loading. Standalone callers
// can still segment a dictionary that hasn't been indexed.
const longWordIndexes = new WeakMap();

function createLongWordIndex(dict) {
  const lengths = new Map();
  longWordIndexes.set(dict, lengths);
  return (word, delta = 1) => updateLongWord(lengths, word, delta);
}

function updateLongWord(lengths, word, delta) {
  if (word.length <= MAX_WORD_LEN) return;
  const chars = [...word];
  if (chars.length <= MAX_WORD_LEN) return;
  const last = chars.at(-1);
  // Several entries can share a length and ending. Removing generated words
  // must leave any matching base entries indexed.
  const counts = lengths.get(last) ?? new Map();
  const count = (counts.get(chars.length) ?? 0) + delta;
  if (count) counts.set(chars.length, count);
  else counts.delete(chars.length);
  if (counts.size) lengths.set(last, counts);
  else lengths.delete(last);
}

function longWordLengths(dict) {
  const cached = longWordIndexes.get(dict);
  if (cached) return cached;
  const lengths = new Map();
  for (const word of Object.keys(dict)) updateLongWord(lengths, word, 1);
  return lengths;
}

// DP Segmentation
function segment({key: sentence, ranges}, dict, longLengths = longWordLengths(dict)) {
  let lastGap = 0;
  const chars = [...sentence];
  const n = chars.length;
  // DP costs use code points. Slices and DOM ranges use UTF-16 offsets.
  const offsets = [0];
  for (const ch of chars) offsets.push(offsets.at(-1) + ch.length);
  if (n === 0) return [];

  const dp = new Array(n + 1).fill(null);
  dp[0] = { oov: 0, logRank: 0, segs: 0, words: [] };

  for (let i = 1; i <= n; i++) {
    // Only dictionary matches may cross a skipped gap.
    if (i > 1 && ranges[i - 1][0] > ranges[i - 2][1]) lastGap = i - 1;
    const extra = longLengths.get(chars[i - 1]);
    const limit = extra ? Math.max(...extra.keys()) : MAX_WORD_LEN;
    for (let j = Math.max(0, i - limit); j < i; j++) {
      const length = i - j;
      if (length > MAX_WORD_LEN && !extra.has(length)) continue;
      const word = sentence.slice(offsets[j], offsets[i]);
      if ((j < lastGap || length > MAX_WORD_LEN) && !dict[word]) continue;

      let oovAdd, rankAdd;
      if (isPunct(word)) {
        oovAdd = 0;
        rankAdd = 0;
      } else if (dict[word]) {
        oovAdd = 0;
        const rank = dict[word].f ?? NO_FREQ_UNKNOWN;
        rankAdd = Math.log(rank + 1) - LENGTH_BONUS * (length - 1);
      } else {
        oovAdd = length;
        rankAdd = OOV_PENALTY * length;
      }

      const c = {
        oov: dp[j].oov + oovAdd,
        logRank: dp[j].logRank + rankAdd,
        segs: dp[j].segs + 1,
        words: [...dp[j].words, word],
      };

      if (
        !dp[i] ||
        c.oov < dp[i].oov ||
        (c.oov === dp[i].oov && c.logRank < dp[i].logRank - RANK_EPSILON) ||
        (c.oov === dp[i].oov &&
          Math.abs(c.logRank - dp[i].logRank) <= RANK_EPSILON &&
          c.segs < dp[i].segs)
      ) {
        dp[i] = c;
      }
    }
  }

  return dp[n]?.words ?? [...sentence];
}

// Classification

const SENTENCE_END_RE = /(?<=[。！？…\r\n\v\f\x85\u2028\u2029])/u;
const TEXT_BLOCK_SELECTOR = "p,div,h1,h2,h3,h4,h5,h6,li,blockquote,pre,td,th";
const ANNOTATION_SELECTOR = ".seg-known,.seg-unknown,.seg-i1,.seg-oov";
const NON_READING_SELECTOR = "rt,rp,script,style," + ANNOTATION_SELECTOR;

function classifyWord(word, dict, known) {
  if (isPunct(word)) return "punct";
  if (known.has(word)) return "known";
  if (!dict[word]) return "oov";
  if (isCompositionallyKnown(word, known)) return "known";
  return "unknown";
}

/**
 * Analyze a single sentence. If there is exactly one unique unknown word and no
 * OOV segments, promote its occurrences to "i1" — a true i+1 target.
 */
function analyzeSentence(sentence, dict, known, longLengths) {
  const words = segment(sentence, dict, longLengths).map((w) => ({
    word: w,
    status: classifyWord(w, dict, known),
  }));

  const unknowns = words.filter((w) => w.status === "unknown");
  const hasOov = words.some((w) => w.status === "oov");

  if (
    unknowns.length > 0 &&
    unknowns.every((w) => w.word === unknowns[0].word) &&
    !hasOov
  ) {
    for (const w of unknowns) w.status = "i1";
  }

  return words;
}

function splitSentences(text) {
  return text.split(SENTENCE_END_RE).filter((s) => s.length > 0);
}

const STATUS_CLASS = {
  known: "seg-known",
  unknown: "seg-unknown",
  i1: "seg-i1",
  oov: "seg-oov",
};

function getTextBlock(node, root) {
  let element = node.parentElement;
  while (element && element !== root) {
    if (element.matches(TEXT_BLOCK_SELECTOR)) return element;
    element = element.parentElement;
  }
  return root;
}

function analyzeText(text, dict, known, nextTokenId, longLengths) {
  const tokens = [];
  let sentenceStart = 0;

  for (const sentence of splitSentences(text)) {
    const source = comparisonText(sentence);
    const ranges = source.ranges;
    let cursor = 0;
    for (const { word, status } of analyzeSentence(source, dict, known, longLengths)) {
      const tokenStart = sentenceStart + ranges[cursor][0];
      cursor += [...word].length;
      const end = sentenceStart + ranges[cursor - 1][1];
      tokens.push({
        start: tokenStart,
        end,
        highlight: status !== "punct" && CHINESE_RE.test(word),
        status,
        id: String(nextTokenId.value++),
      });
    }
    sentenceStart += sentence.length;
  }

  return tokens;
}

function annotateTextNodes(nodes, dict, known, nextTokenId, longLengths) {
  const raw = nodes.map((node) => node.textContent).join("");
  const text = nodes[0].parentElement.closest("pre") ? raw : raw.replace(/[\r\n]/g, " ");
  if (!CHINESE_RE.test(text)) return;

  const tokens = analyzeText(text, dict, known, nextTokenId, longLengths);
  let nodeStart = 0;
  let tokenIndex = 0;

  for (const textNode of nodes) {
    const originalText = textNode.textContent;
    const nodeEnd = nodeStart + originalText.length;
    const frag = document.createDocumentFragment();
    let localOffset = 0;

    while (tokenIndex < tokens.length && tokens[tokenIndex].end <= nodeStart) {
      tokenIndex++;
    }

    let currentTokenIndex = tokenIndex;
    while (
      currentTokenIndex < tokens.length &&
      tokens[currentTokenIndex].start < nodeEnd
    ) {
      const token = tokens[currentTokenIndex];
      const overlapStart = Math.max(token.start, nodeStart) - nodeStart;
      const overlapEnd = Math.min(token.end, nodeEnd) - nodeStart;

      if (overlapStart > localOffset) {
        frag.appendChild(
          document.createTextNode(
            originalText.slice(localOffset, overlapStart),
          ),
        );
      }

      const fragmentText = originalText.slice(overlapStart, overlapEnd);
      if (!token.highlight) {
        frag.appendChild(document.createTextNode(fragmentText));
      } else {
        const span = document.createElement("span");
        span.className = STATUS_CLASS[token.status];
        span.dataset.segToken = token.id;
        span.textContent = fragmentText;
        frag.appendChild(span);
      }

      localOffset = overlapEnd;
      currentTokenIndex++;
    }

    if (localOffset < originalText.length) {
      frag.appendChild(
        document.createTextNode(originalText.slice(localOffset)),
      );
    }

    textNode.parentNode.replaceChild(frag, textNode);
    nodeStart = nodeEnd;
  }
}

function annotateNode(root, dict, known) {
  const walker = document.createTreeWalker(
    root,
    NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT,
    {
      acceptNode(node) {
        if (node.nodeType === Node.ELEMENT_NODE) {
          if (node.matches(NON_READING_SELECTOR)) {
            return NodeFilter.FILTER_REJECT;
          }
          return node.matches("br,hr," + TEXT_BLOCK_SELECTOR)
            ? NodeFilter.FILTER_ACCEPT
            : NodeFilter.FILTER_SKIP;
        }
        return node.textContent.length > 0
          ? NodeFilter.FILTER_ACCEPT
          : NodeFilter.FILTER_SKIP;
      },
    },
  );

  const nodeGroups = [];
  let currentGroup = null;
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (node.nodeType === Node.ELEMENT_NODE) {
      // Block elements and explicit breaks end the run.
      currentGroup = null;
      continue;
    }
    const block = getTextBlock(node, root);
    if (!currentGroup || currentGroup.block !== block) {
      currentGroup = { block, nodes: [] };
      nodeGroups.push(currentGroup);
    }
    currentGroup.nodes.push(node);
  }

  const longLengths = longWordLengths(dict);
  const nextTokenId = { value: 0 };
  for (const { nodes } of nodeGroups) {
    annotateTextNodes(nodes, dict, known, nextTokenId, longLengths);
  }
}

function stripAnnotations(root) {
  for (const span of root.querySelectorAll(ANNOTATION_SELECTOR)) {
    const p = span.parentNode;
    while (span.firstChild) p.insertBefore(span.firstChild, span);
    p.removeChild(span);
  }
  root.normalize();
}

const SEG_MODES = ["i1", "all", "off"];
let segModeSave = Promise.resolve();

function saveSegMode(mode) {
  // Save in click order so a slower request cannot overwrite the latest choice.
  segModeSave = segModeSave
    .then(async () => {
      const response = await fetch("/api/save-seg-mode", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Mogao-Request": "1",
        },
        body: JSON.stringify({ seg_mode: mode }),
        keepalive: true,
      });
      if (!response.ok) {
        throw new Error(`${response.status} ${response.statusText}`);
      }
    })
    .catch((error) =>
      console.error("Could not save segmentation mode", error),
    );
}

function buildUI(bookContent) {
  const toggleBtn = document.getElementById("seg-toggle");

  if (toggleBtn && !toggleBtn.dataset.segInitialized) {
    toggleBtn.addEventListener("click", () => {
      const rawMode = bookContent.getAttribute("data-seg-mode");
      const currentMode = SEG_MODES.includes(rawMode) ? rawMode : "i1";
      const nextMode =
        SEG_MODES[(SEG_MODES.indexOf(currentMode) + 1) % SEG_MODES.length];

      bookContent.setAttribute("data-seg-mode", nextMode);
      saveSegMode(nextMode);
      refreshStatsPopup(bookContent);
    });
    toggleBtn.dataset.segInitialized = "true";
  }
}

// Public entry point — call from dictionary.js after localDict is set
async function annotateBookContent(dict, known) {
  const bookContent = document.querySelector(".book-content");
  if (!bookContent) return;

  _known = known;

  // Initialize the mode to 'i1' by default if not set or invalid
  if (!SEG_MODES.includes(bookContent.getAttribute("data-seg-mode"))) {
    bookContent.setAttribute("data-seg-mode", "i1");
  }

  // Parse text only once; TreeWalker ignores elements already wrapped in '.seg-'
  annotateNode(bookContent, dict, known);
  buildUI(bookContent);
}

window.reannotateWithNewDict = function (newDict) {
  if (!newDict || !_known) return;
  const bookContent = document.querySelector(".book-content");
  if (!bookContent) return;

  stripAnnotations(bookContent);
  annotateNode(bookContent, newDict, _known);
  if (typeof refreshStatsPopup === "function") {
    refreshStatsPopup(bookContent);
  }
};

window.markWordKnown = function (word) {
  if (!word || !_known) return;

  window.MOGAO_CONFIG.knownWords.push(word);
  _known.add(comparisonKey(word));
  window.reannotateWithNewDict(segmentationDict);
};

window.addEventListener("mogao:known-words-changed", () => {
  if (!_known) return;
  _known = buildKnownSet();
  window.reannotateWithNewDict(segmentationDict);
});
