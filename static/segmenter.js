const MAX_WORD_LEN = 8;
const OOV_PENALTY = Math.log(50_001);
const LENGTH_BONUS = 4;
const NO_FREQ_UNKNOWN = 8000;
// Math.log can differ by one floating-point bit between JS engines and Python.
// Treat numerically equal path costs as ties before comparing segment counts.
const RANK_EPSILON = 1e-10;
const NUMBERS = new Set("零一二三四五六七八九十百千万亿两萬億兩〇");
const BU_IDIOMS = new Set(["不得了", "不要紧", "不要緊", "不得不", "不由得"]);
const ANNOTATION_CHUNK_BUDGET_MS = 8;
let _known = null;

const PUNCT_RE =
  /^[\s\p{P}\p{Z}\p{C}！？。，、；：""''「」『』【】〔〕…—～·×÷]+$/u;
const NUMBER_RE = /^[0-9０-９]+$/u;

function isPunct(s) {
  return s.length > 0 && (PUNCT_RE.test(s) || NUMBER_RE.test(s));
}

function isAllNumbers(word) {
  if (word.length === 0) return false;
  for (const ch of word) {
    if (!NUMBERS.has(ch)) return false;
  }
  return true;
}

function isCompositionallyKnown(word, known) {
  // Pure Chinese numbers: 一百, 三十四, 两千, 零...
  if (isAllNumbers(word)) {
    return true;
  }

  // 们 pluralization: 他→他们, 我→我们, etc.
  if (word.length >= 2 && /[们們]$/u.test(word)) {
    return known.has(word.slice(0, -1));
  }

  // 第X ordinals: 第一, 第二, 第三...
  if (word.length >= 2 && word.startsWith("第")) {
    return isAllNumbers(word.slice(1));
  }

  // 不 + known word negation (skip known idioms)
  if (word.length >= 2 && word.startsWith("不") && !BU_IDIOMS.has(word)) {
    return known.has(word.slice(1));
  }

  return false;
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

// DP Segmentation using typed-array backpointers (no intermediate words array copies)
function segment({ key: sentence, ranges }, dict, longLengths = longWordLengths(dict)) {
  let lastGap = 0;
  const chars = [...sentence];
  const n = chars.length;
  if (n === 0) return [];
  // DP costs use code points. Slices and DOM ranges use UTF-16 offsets.
  const offsets = new Int32Array(n + 1);
  for (let k = 0; k < n; k++) offsets[k + 1] = offsets[k] + chars[k].length;

  const INF = 0x7fffffff;
  const dpOov = new Int32Array(n + 1);
  const dpLogRank = new Float64Array(n + 1);
  const dpSegs = new Int32Array(n + 1);
  const dpPrev = new Int32Array(n + 1);
  dpOov.fill(INF);
  dpOov[0] = 0;
  dpLogRank[0] = 0;
  dpSegs[0] = 0;
  dpPrev[0] = -1;

  for (let i = 1; i <= n; i++) {
    // Only dictionary matches may cross a skipped gap.
    if (i > 1 && ranges[i - 1][0] > ranges[i - 2][1]) lastGap = i - 1;
    const extra = longLengths.get(chars[i - 1]);
    let limit = MAX_WORD_LEN;
    if (extra) {
      for (const len of extra.keys()) {
        if (len > limit) limit = len;
      }
    }
    const jStart = i > limit ? i - limit : 0;
    let bestOov = INF;
    let bestLogRank = 0;
    let bestSegs = 0;
    let bestPrev = -1;

    for (let j = jStart; j < i; j++) {
      if (dpOov[j] === INF) continue;
      const length = i - j;
      if (length > MAX_WORD_LEN && !extra.has(length)) continue;
      const word = sentence.slice(offsets[j], offsets[i]);
      const entry = dict[word];
      if ((j < lastGap || length > MAX_WORD_LEN) && !entry) continue;

      let oovAdd, rankAdd;
      if (isPunct(word)) {
        oovAdd = 0;
        rankAdd = 0;
      } else if (entry) {
        oovAdd = 0;
        const rank = entry.f ?? NO_FREQ_UNKNOWN;
        rankAdd = Math.log(rank + 1) - LENGTH_BONUS * (length - 1);
      } else {
        oovAdd = length;
        rankAdd = OOV_PENALTY * length;
      }

      const candOov = dpOov[j] + oovAdd;
      const candLogRank = dpLogRank[j] + rankAdd;
      const candSegs = dpSegs[j] + 1;

      if (
        bestPrev === -1 ||
        candOov < bestOov ||
        (candOov === bestOov && candLogRank < bestLogRank - RANK_EPSILON) ||
        (candOov === bestOov &&
          Math.abs(candLogRank - bestLogRank) <= RANK_EPSILON &&
          candSegs < bestSegs)
      ) {
        bestOov = candOov;
        bestLogRank = candLogRank;
        bestSegs = candSegs;
        bestPrev = j;
      }
    }

    if (bestPrev !== -1) {
      dpOov[i] = bestOov;
      dpLogRank[i] = bestLogRank;
      dpSegs[i] = bestSegs;
      dpPrev[i] = bestPrev;
    }
  }

  if (dpOov[n] === INF) return [...sentence];

  const words = [];
  let cur = n;
  while (cur > 0) {
    const prev = dpPrev[cur];
    words.push(sentence.slice(offsets[prev], offsets[cur]));
    cur = prev;
  }
  words.reverse();
  return words;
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

function classifyCachedToken(tok, known) {
  if (tok.isPunct) return "punct";
  if (known.has(tok.word)) return "known";
  if (!tok.inDict) return "oov";
  if (tok.alwaysKnown) return "known";
  if (tok.compBase !== null && known.has(tok.compBase)) return "known";
  return "unknown";
}

function classifySentenceTokens(tokens, known) {
  let hasOov = false;
  let uniqueUnknown = null;
  let multipleUnknowns = false;

  for (let i = 0; i < tokens.length; i++) {
    const tok = tokens[i];
    const status = classifyCachedToken(tok, known);
    tok.nextStatus = status;
    if (status === "oov") {
      hasOov = true;
    } else if (status === "unknown") {
      if (uniqueUnknown === null) uniqueUnknown = tok.word;
      else if (uniqueUnknown !== tok.word) multipleUnknowns = true;
    }
  }

  if (uniqueUnknown !== null && !multipleUnknowns && !hasOov) {
    for (let i = 0; i < tokens.length; i++) {
      if (tokens[i].nextStatus === "unknown") {
        tokens[i].nextStatus = "i1";
      }
    }
  }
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

// Cached segmented sentences, span references, and live coverage counts for the
// active book content root. Allows in-place className updates when known words
// change and O(1) chapter stats without full-DOM querySelectorAll scans.
let cachedRoot = null;
let cachedSentences = [];
let cachedStats = { known: 0, i1: 0, unknown: 0, oov: 0 };
let annotationRunId = 0;
let annotationInProgress = false;
let activeAnnotationPromise = Promise.resolve();

function resetCache(root) {
  cachedRoot = root;
  cachedSentences = [];
  cachedStats = { known: 0, i1: 0, unknown: 0, oov: 0 };
  annotationInProgress = false;
}

function analyzeText(text, dict, known, nextTokenId, longLengths, cacheTokens) {
  const tokens = [];
  let sentenceStart = 0;

  for (const sentence of splitSentences(text)) {
    const source = comparisonText(sentence);
    const ranges = source.ranges;
    let cursor = 0;
    const segWords = segment(source, dict, longLengths);
    const sentenceTokens = new Array(segWords.length);

    for (let i = 0; i < segWords.length; i++) {
      const word = segWords[i];
      const punct = isPunct(word);
      const inDict = !punct && Boolean(dict[word]);
      const { alwaysKnown, compBase } = inDict
        ? compositionalMetadata(word)
        : { alwaysKnown: false, compBase: null };
      const tokenStart = sentenceStart + ranges[cursor][0];
      cursor += [...word].length;
      const end = sentenceStart + ranges[cursor - 1][1];
      const highlight = !punct && CHINESE_RE.test(word);

      sentenceTokens[i] = {
        word,
        isPunct: punct,
        inDict,
        alwaysKnown,
        compBase,
        start: tokenStart,
        end,
        highlight,
        status: null,
        nextStatus: null,
        id: String(nextTokenId.value++),
        spans: highlight ? [] : null,
      };
    }

    classifySentenceTokens(sentenceTokens, known);

    for (let i = 0; i < sentenceTokens.length; i++) {
      const tok = sentenceTokens[i];
      tok.status = tok.nextStatus;
      tokens.push(tok);
      if (cacheTokens && tok.highlight) {
        cachedStats[tok.status]++;
      }
    }

    if (cacheTokens) {
      cachedSentences.push(sentenceTokens);
    }
    sentenceStart += sentence.length;
  }

  return tokens;
}

function annotateTextNodes(
  nodes,
  dict,
  known,
  nextTokenId,
  longLengths,
  cacheTokens = false,
) {
  const raw = nodes.map((node) => node.textContent).join("");
  const text = nodes[0].parentElement.closest("pre")
    ? raw
    : raw.replace(/[\r\n]/g, " ");
  if (!CHINESE_RE.test(text)) return;

  const tokens = analyzeText(
    text,
    dict,
    known,
    nextTokenId,
    longLengths,
    cacheTokens,
  );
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
        if (cacheTokens && token.spans) {
          token.spans.push(span);
        }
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

function collectNodeGroups(root) {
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
      currentGroup = { block, nodes: [], hasHan: false };
      nodeGroups.push(currentGroup);
    }
    if (!currentGroup.hasHan && CHINESE_RE.test(node.textContent)) {
      currentGroup.hasHan = true;
    }
    currentGroup.nodes.push(node);
  }

  return nodeGroups.filter((group) => group.hasHan);
}

function findVisibleGroupRange(nodeGroups, root) {
  if (nodeGroups.length === 0) return [0, 0];
  const mainEl = document.getElementById("main");
  if (!mainEl) return [0, Math.min(nodeGroups.length, 20)];

  const containerRect = mainEl.getBoundingClientRect();
  const buffer = containerRect.height * 0.5;
  const topBound = containerRect.top - buffer;
  const bottomBound = containerRect.bottom + buffer;

  function linearVisibleRange() {
    let start = -1;
    let end = 0;
    for (let i = 0; i < nodeGroups.length; i++) {
      const rect = nodeGroups[i].block.getBoundingClientRect();
      if (rect.height <= 0 && rect.width <= 0) continue;
      if (rect.bottom >= topBound && rect.top <= bottomBound) {
        if (start === -1) start = i;
        end = i + 1;
      }
    }
    return start === -1 ? [0, Math.min(nodeGroups.length, 20)] : [start, end];
  }

  // Binary search requires monotonic, visible block rects. Fall back to a
  // linear scan for root-level text, tables (which may have rowspan), or
  // hidden elements.
  const canBinarySearch = !nodeGroups.some(
    (g) => g.block === root || g.block.closest("table"),
  );
  if (!canBinarySearch) return linearVisibleRange();

  let lo = 0;
  let hi = nodeGroups.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    const rect = nodeGroups[mid].block.getBoundingClientRect();
    if (rect.height <= 0 && rect.width <= 0) return linearVisibleRange();
    if (rect.bottom < topBound) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }

  const start = lo;
  let end = start;
  while (end < nodeGroups.length) {
    const rect = nodeGroups[end].block.getBoundingClientRect();
    if (rect.height <= 0 && rect.width <= 0) {
      end++;
      continue;
    }
    if (rect.top > bottomBound) break;
    end++;
  }
  return [start, end];
}

function annotateNode(root, dict, known) {
  const runId = ++annotationRunId;
  resetCache(root);

  const nodeGroups = collectNodeGroups(root);
  const longLengths = longWordLengths(dict);
  const nextTokenId = { value: 0 };

  const [visStart, visEnd] = findVisibleGroupRange(nodeGroups, root);

  // Annotate visible (plus buffer) blocks synchronously so highlights appear immediately.
  for (let i = visStart; i < visEnd; i++) {
    annotateTextNodes(
      nodeGroups[i].nodes,
      dict,
      known,
      nextTokenId,
      longLengths,
      true,
    );
  }

  // Queue remaining blocks expanding outward from the viewport (below first, then above).
  const remaining = [];
  for (let i = visEnd; i < nodeGroups.length; i++) remaining.push(nodeGroups[i]);
  for (let i = visStart - 1; i >= 0; i--) remaining.push(nodeGroups[i]);

  if (remaining.length === 0) {
    if (typeof refreshStatsPopup === "function") {
      refreshStatsPopup(root);
    }
    activeAnnotationPromise = Promise.resolve();
    return activeAnnotationPromise;
  }

  let idx = 0;
  annotationInProgress = true;
  activeAnnotationPromise = new Promise((resolve) => {
    function processChunk() {
      if (runId !== annotationRunId) {
        resolve();
        return;
      }
      const liveKnown = _known || known;
      const chunkStart = performance.now();
      while (idx < remaining.length) {
        annotateTextNodes(
          remaining[idx].nodes,
          dict,
          liveKnown,
          nextTokenId,
          longLengths,
          true,
        );
        idx++;
        if (performance.now() - chunkStart >= ANNOTATION_CHUNK_BUDGET_MS) break;
      }

      if (idx < remaining.length) {
        setTimeout(processChunk, 0);
      } else {
        annotationInProgress = false;
        if (typeof refreshStatsPopup === "function") {
          refreshStatsPopup(root);
        }
        resolve();
      }
    }

    setTimeout(processChunk, 0);
  });

  return activeAnnotationPromise;
}

function reclassifyCachedAnnotations() {
  if (!cachedRoot || !_known) return;

  for (let s = 0; s < cachedSentences.length; s++) {
    const tokens = cachedSentences[s];
    classifySentenceTokens(tokens, _known);
    for (let i = 0; i < tokens.length; i++) {
      const tok = tokens[i];
      if (tok.status !== tok.nextStatus) {
        if (tok.highlight) {
          cachedStats[tok.status]--;
          cachedStats[tok.nextStatus]++;
          const cls = STATUS_CLASS[tok.nextStatus];
          for (let j = 0; j < tok.spans.length; j++) {
            tok.spans[j].className = cls;
          }
        }
        tok.status = tok.nextStatus;
      }
    }
  }

  if (typeof refreshStatsPopup === "function") {
    refreshStatsPopup(cachedRoot);
  }
}

function stripAnnotations(root) {
  if (root === cachedRoot) {
    annotationRunId++;
    resetCache(null);
  }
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

  // Visible blocks annotate synchronously; off-screen blocks continue in chunks.
  annotateNode(bookContent, dict, known);
  buildUI(bookContent);
}

window.getCachedSegmentStats = function (root) {
  if (!cachedRoot || (root && root !== cachedRoot)) return null;
  return { ...cachedStats };
};

window.isSegmentAnnotationInProgress = function (root) {
  return annotationInProgress && (!root || root === cachedRoot);
};

window.reannotateWithNewDict = function (newDict) {
  if (!newDict || !_known) return;
  const bookContent = document.querySelector(".book-content");
  if (!bookContent) return;

  annotationRunId++;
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
  if (cachedRoot) {
    reclassifyCachedAnnotations();
  } else {
    window.reannotateWithNewDict(segmentationDict);
  }
};

window.addEventListener("mogao:known-words-changed", () => {
  if (!_known) return;
  _known = buildKnownSet();
  if (cachedRoot) {
    reclassifyCachedAnnotations();
  } else {
    window.reannotateWithNewDict(segmentationDict);
  }
});
