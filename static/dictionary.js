const DICTIONARY_URL = document.currentScript.dataset.dictionaryUrl;
let localDict = null;
// DOM Range offsets and result lengths both use UTF-16 code units.
let maxHeadwordLength = 0;
// Only spellings that differ from their key need a separate lookup.
const aliases = new Map();
let segmentationDict = null;
let updateLongWords = null;
const generatedWords = new Set();
// Extra meanings are for lookup only. The base entry still drives segmentation.
const generatedAlternatives = new Map();
const LOOKUP_SCROLL_DISMISS_GRACE_MS = 60;
const LOOKUP_DRAG_SLOP_PX = 6;
const LOOKUP_FLING_WINDOW_MS = 80;
const DICTIONARY_LOOKUP_START_EVENT = "dictionary:lookup-start";

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll("#def-popup, #coverage-lookup").forEach((popup) => {
    const header = popup.querySelector(".popup-header");
    const body = popup.querySelector(".popup-body");
    const closeButton = header?.querySelector(".close-btn");
    if (!closeButton || !body) return;

    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    const viewport = window.visualViewport;
    const isZoomed = () => (viewport?.scale ?? 1) > 1;
    let drag = null;
    let settling = null;
    let scrollFrame = 0;
    let scrollStopPointerId = null;
    const stopDrag = () => {
      const current = drag;
      drag = null;
      if (current?.target.hasPointerCapture(current.pointerId)) {
        current.target.releasePointerCapture(current.pointerId);
      }
    };
    const stopScroll = () => {
      if (!scrollFrame) return;
      cancelAnimationFrame(scrollFrame);
      scrollFrame = 0;
    };
    const stopSettling = () => {
      settling?.animation.cancel();
      settling = null;
    };
    const resetPopupPosition = () => {
      stopSettling();
      if (!popup.classList.contains("popup-dragging")) return;
      popup.style.removeProperty("transform");
      // Apply the closed position before restoring the popup's transition.
      popup.getBoundingClientRect();
      popup.classList.remove("popup-dragging");
    };
    const reset = () => {
      stopDrag();
      stopScroll();
      resetPopupPosition();
    };
    const updateZoom = () => {
      const zoomed = isZoomed();
      popup.classList.toggle("popup-zoomed", zoomed);
      if (!zoomed) return;
      scrollStopPointerId = null;
      if (drag) reset();
      else stopScroll();
    };
    viewport?.addEventListener("resize", updateZoom);
    updateZoom();
    body.addEventListener(DICTIONARY_LOOKUP_START_EVENT, reset);
    // Results can replace the content during a gesture without starting a new lookup.
    new MutationObserver(() => {
      if (drag?.target === body) reset();
      else stopScroll();
    }).observe(body, { childList: true });

    const dismissalDistance = (height) => Math.min(80, height * 0.18);
    const movePopup = (distance) => {
      drag.distance = distance;
      popup.classList.add("popup-dragging");
      popup.style.transform = `translateY(${distance}px)`;
    };
    const updateBodyDrag = (event, delta) => {
      if (delta === 0) return;

      // Share the movement at the boundary between the list and the popup.
      const popupDisplaced = drag.distance > 0;
      const popupTravel = drag.distance + delta;
      const scrollDelta = popupDisplaced ? Math.min(0, popupTravel) : delta;
      const distance = Math.max(0, popupDisplaced ? popupTravel : delta - drag.scrollTop);
      const scrollTop = Math.max(0, Math.min(
        body.scrollHeight - body.clientHeight, drag.scrollTop - scrollDelta,
      ));
      if (drag.scrollTop > 0 && scrollTop === 0) {
        drag.reachedTopAt = event.timeStamp;
        drag.lowestPostGraceDistance = null;
      }
      body.scrollTop = scrollTop;
      drag.scrollTop = scrollTop;
      drag.lastY = event.clientY;
      drag.lastMoveAt = event.timeStamp;
      if (distance !== drag.distance) {
        drag.dismissDistance ??= dismissalDistance(popup.getBoundingClientRect().height);
        if (drag.lowestInterruptedDistance !== null) {
          drag.lowestInterruptedDistance = Math.min(drag.lowestInterruptedDistance, distance);
        }
        if (drag.reachedTopAt !== null &&
            event.timeStamp - drag.reachedTopAt >= LOOKUP_SCROLL_DISMISS_GRACE_MS) {
          drag.lowestPostGraceDistance = Math.min(drag.lowestPostGraceDistance ?? drag.distance, distance);
        }
        movePopup(distance);
      }
    };
    const recordScrollSample = (time) => {
      const samples = drag.scrollSamples;
      samples.push({ time, scrollTop: drag.scrollTop });
      // Keep the sample immediately before the window so we can interpolate its start.
      while (samples.length > 2 && samples[1].time <= time - LOOKUP_FLING_WINDOW_MS) {
        samples.shift();
      }
    };
    const estimateScrollVelocity = (samples) => {
      const [first, second] = samples;
      if (!second) return 0;
      const last = samples.at(-1);
      const start = Math.max(first.time, last.time - LOOKUP_FLING_WINDOW_MS);
      const startScrollTop = first.scrollTop + (second.scrollTop - first.scrollTop) *
        (start - first.time) / Math.max(1, second.time - first.time);
      return (last.scrollTop - startScrollTop) / Math.max(1, last.time - start);
    };
    const coast = (velocity) => {
      const limit = body.scrollHeight - body.clientHeight;
      let position = body.scrollTop;
      let lastTime = performance.now();
      const step = (time) => {
        scrollFrame = 0;
        if (!popup.matches(".visible, [open]")) return;
        const elapsed = Math.min(32, Math.max(0, time - lastTime));
        lastTime = time;
        position += velocity * elapsed;
        body.scrollTop = position;
        velocity *= Math.exp(-elapsed / 140);
        if (position > 0 && position < limit && Math.abs(velocity) > 0.02) {
          scrollFrame = requestAnimationFrame(step);
        }
      };
      scrollFrame = requestAnimationFrame(step);
    };

    header.addEventListener("pointerdown", (event) => {
      if (!event.isPrimary || event.button !== 0 || drag || settling ||
          (event.pointerType !== "mouse" && isZoomed()) ||
          event.target.closest("button")) return;
      stopScroll();
      drag = { target: header, pointerId: event.pointerId, startY: event.clientY, distance: 0 };
      popup.classList.add("popup-dragging");
      header.setPointerCapture(event.pointerId);
    });
    body.addEventListener("pointerdown", (event) => {
      if (!event.isPrimary || event.button !== 0) return;
      const zoomed = isZoomed();
      const touchOrPen = event.pointerType === "touch" || event.pointerType === "pen";
      scrollStopPointerId = scrollFrame && touchOrPen && !zoomed ? event.pointerId : null;
      stopScroll();
      if (zoomed || event.pointerType === "mouse" || drag || settling?.dismiss) return;
      const scrollTop = Math.max(0, body.scrollTop);
      drag = {
        target: body, pointerId: event.pointerId, startX: event.clientX,
        lastY: event.clientY, lastMoveAt: event.timeStamp, distance: 0,
        scrollTop, reachedTopAt: null, lowestPostGraceDistance: null,
        lowestInterruptedDistance: null, captured: false,
        scrollSamples: [{ time: event.timeStamp, scrollTop }],
      };
    });
    body.addEventListener("click", (event) => {
      if (scrollStopPointerId === null || event.detail === 0 ||
          (event.pointerId > 0 && event.pointerId !== scrollStopPointerId)) return;
      scrollStopPointerId = null;
      event.preventDefault();
      event.stopImmediatePropagation();
    }, { capture: true });
    body.addEventListener("wheel", stopScroll, { passive: true });
    popup.addEventListener("focusin", stopScroll);
    popup.addEventListener("keydown", (event) => {
      if (["Tab", "ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(event.key)) {
        stopScroll();
      }
    });
    popup.addEventListener("pointermove", (event) => {
      if (event.pointerId !== drag?.pointerId) return;
      if (drag.target === header) {
        movePopup(Math.max(0, event.clientY - drag.startY));
        return;
      }

      const delta = event.clientY - drag.lastY;
      if (!drag.captured) {
        if (Math.abs(delta) < Math.max(LOOKUP_DRAG_SLOP_PX, Math.abs(event.clientX - drag.startX))) return;
        drag.captured = true;
        body.setPointerCapture(event.pointerId);
        if (settling) {
          const transform = getComputedStyle(popup).transform;
          const distance = transform === "none" ? 0 : new DOMMatrixReadOnly(transform).m42;
          stopSettling();
          drag.lowestInterruptedDistance = distance;
          movePopup(distance);
        }
      }
      updateBodyDrag(event, delta);
      recordScrollSample(event.timeStamp);
    });
    const finish = (event) => {
      if (event.type === "pointercancel" && event.pointerId === scrollStopPointerId) {
        scrollStopPointerId = null;
      }
      if (event.pointerId !== drag?.pointerId) return;
      // Taking capture on the body can release a descendant's implicit capture.
      if (event.type === "lostpointercapture" && event.target !== drag.target) return;
      const released = event.type === "pointerup";
      const fromBody = drag.target === body;
      const lastMoveAt = drag.lastMoveAt;
      if (released && fromBody && drag.captured) {
        updateBodyDrag(event, event.clientY - drag.lastY);
      }
      const distance = released && !fromBody
        ? Math.max(0, event.clientY - drag.startY) : drag.distance;
      if (fromBody && distance === 0) {
        let velocity = 0;
        if (released && drag.captured && event.timeStamp - lastMoveAt < LOOKUP_FLING_WINDOW_MS &&
            !reducedMotion.matches) {
          recordScrollSample(event.timeStamp);
          velocity = estimateScrollVelocity(drag.scrollSamples);
        }
        stopDrag();
        if (!settling) resetPopupPosition();
        if (Math.abs(velocity) > 0.1) coast(Math.max(-3, Math.min(3, velocity)));
        return;
      }
      const height = popup.getBoundingClientRect().height;
      const continuedPull = !fromBody || drag.reachedTopAt === null ||
        (drag.lowestPostGraceDistance !== null &&
          distance >= drag.lowestPostGraceDistance + LOOKUP_DRAG_SLOP_PX);
      const pulledAfterInterrupt = !fromBody || drag.lowestInterruptedDistance === null ||
        distance >= drag.lowestInterruptedDistance + LOOKUP_DRAG_SLOP_PX;
      const threshold = drag.dismissDistance ?? dismissalDistance(height);
      const dismiss = released && continuedPull && pulledAfterInterrupt && distance >= threshold;
      stopDrag();
      const animation = popup.animate([
        { transform: `translateY(${distance}px)` },
        { transform: `translateY(${dismiss ? height + 24 : 0}px)` },
      ], { duration: reducedMotion.matches ? 0 : 180, easing: "ease-out", fill: "forwards" });
      settling = { animation, dismiss };
      animation.onfinish = () => {
        if (settling?.animation !== animation) return;
        if (dismiss) closeButton.click();
        resetPopupPosition();
      };
    };
    popup.addEventListener("pointerup", finish);
    popup.addEventListener("pointercancel", finish);
    popup.addEventListener("lostpointercapture", finish);
    closeButton.addEventListener("click", () => queueMicrotask(reset));
    popup.addEventListener("close", reset);
  });

  const dialog = document.getElementById("coverage-lookup");
  if (!dialog) return;
  let startedOutside = false;
  const outside = (event) => {
    const rect = dialog.getBoundingClientRect();
    return event.target === dialog &&
      (event.clientX < rect.left || event.clientX > rect.right ||
       event.clientY < rect.top || event.clientY > rect.bottom);
  };
  dialog.addEventListener("pointerdown", (event) => { startedOutside = outside(event); });
  dialog.addEventListener("pointercancel", () => { startedOutside = false; });
  dialog.addEventListener("click", (event) => {
    if (startedOutside && outside(event)) dialog.close();
    startedOutside = false;
  });
  dialog.addEventListener("close", () => { startedOutside = false; });
});

const GENERATED_DICTIONARY_POLL_INTERVAL_MS = 30_000;

const CEDICT_REFERENCE_PATTERN =
  /([^\s()[\]{}"'“”‘’<>《》〈〉「」『』【】,;:]+)\[([^\]]+)\]/gu;

function spellings(key) {
  const forms = [...(aliases.get(key) || [])];
  if (localDict[key]) forms.push(key);
  return forms;
}

function hasSpelling(word) {
  const key = comparisonKey(word);
  return !!localDict?.[key] || aliases.has(key);
}

// Generated words participate only when no base spelling exists.
function segmentationRank(entry) {
  return entry.llm ? Infinity : (entry.f ?? 8000);
}

function indexSpelling(word, delta = 1) {
  const key = comparisonKey(word);
  maxHeadwordLength = Math.max(maxHeadwordLength, key.length);
  // Count each spelling once, even if several share a key.
  if (delta) updateLongWords?.(key, delta);
  if (key !== word) {
    const forms = aliases.get(key) || new Set();
    if (delta < 0) forms.delete(word);
    else forms.add(word);
    if (forms.size) aliases.set(key, forms);
    else aliases.delete(key);
  }
  if (!segmentationDict) return;
  if (!aliases.has(key)) {
    if (delta < 0) delete segmentationDict[key];
    return;
  }

  // Match coverage.py. Prefer base entries over generated spellings.
  let best = localDict[key];
  for (const form of aliases.get(key)) {
    const entry = localDict[form];
    if (!best || segmentationRank(entry) < segmentationRank(best)) best = entry;
  }
  segmentationDict[key] = best;
}

// MGO1 layout: scripts/browser_dictionary.py. All offsets are little-endian.
// Keep the original buffer alive and decode only the senses requested by the UI.
function openDictionary(buffer) {
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let cursor = 0;
  function take(Type, count) {
    const view = new Type(buffer, cursor, count);
    cursor += view.byteLength;
    return view;
  }

  if (decoder.decode(take(Uint8Array, 4)) !== "MGO1") {
    throw new Error("Unsupported dictionary format.");
  }
  const [metadataSize, count, suffixUnits] = take(Uint32Array, 3);
  const { maxLength, special } = JSON.parse(decoder.decode(take(Uint8Array, metadataSize)));
  cursor = Math.ceil(cursor / 4) * 4;
  const starts = take(Uint32Array, 65537);
  const positions = take(Uint32Array, count + 1);
  const ranks = take(Uint32Array, count);
  const offsets = take(Uint32Array, count + 1);
  const suffixes = take(Uint16Array, suffixUnits);
  const senses = new Uint8Array(buffer, cursor);

  // Convert the two length tables to offsets in place (UTF-16 units and bytes).
  for (let i = 1; i <= count; i++) {
    positions[i] += positions[i - 1];
    offsets[i] += offsets[i - 1];
  }
  if (starts[65536] !== count || positions[count] !== suffixUnits ||
      offsets[count] !== senses.length || !Array.isArray(special) ||
      !Number.isSafeInteger(maxLength)) {
    throw new Error("Invalid dictionary index.");
  }

  function compareSuffix(index, word) {
    const start = positions[index];
    const length = positions[index + 1] - start;
    const common = Math.min(length, word.length - 1);
    for (let i = 0; i < common; i++) {
      const diff = suffixes[start + i] - word.charCodeAt(i + 1);
      if (diff) return diff;
    }
    return length - (word.length - 1);
  }

  function find(word) {
    const first = word.charCodeAt(0);
    let lo = starts[first];
    let hi = starts[first + 1];
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      const diff = compareSuffix(mid, word);
      if (diff === 0) return mid;
      if (diff < 0) lo = mid + 1;
      else hi = mid;
    }
    return -1;
  }

  // Existing consumers read dict[word] synchronously. Only materialize hits.
  // Generated entries and saved overrides are ordinary writable properties,
  // even for "__proto__". Enumerating this object only sees materialized words.
  const entries = new Proxy(Object.create(null), {
    get(cache, word) {
      if (Object.hasOwn(cache, word)) return cache[word];
      if (typeof word !== "string" || !word) return undefined;
      const index = find(word);
      if (index < 0) return undefined;
      const entry = {
        f: ranks[index] || null,
        get e() {
          const bytes = senses.subarray(offsets[index], offsets[index + 1]);
          const value = JSON.parse(decoder.decode(bytes));
          Object.defineProperty(entry, "e", { value, enumerable: true });
          return value;
        },
      };
      cache[word] = entry;
      return entry;
    },
  });
  return { entries, maxLength, special };
}

async function fetchBaseDictionary() {
  const response = await fetch(DICTIONARY_URL);
  if (!response.ok) throw new Error("Could not load dictionary.");
  return openDictionary(await response.arrayBuffer());
}

async function initializeDictionary() {
  const base = fetchBaseDictionary();
  const url = window.MOGAO_CONFIG?.generatedDictionaryUrl;
  let initialWords;
  let initialGenerated = null;
  let initialGeneratedDone = false;
  let annotated = false;
  if (url) {
    initialGenerated = loadGeneratedDictionary(url, words => {
      if (!localDict) initialWords = words;
      else if (replaceGeneratedDictionaryWords(words) && annotated) {
        window.reannotateWithNewDict?.(segmentationDict);
      }
    })
      .catch(error => console.warn("[dictionary] book dictionary unavailable", error))
      .finally(() => {
        initialGeneratedDone = true;
      });
  }

  const { entries, maxLength, special } = await base;
  localDict = window.localDict = entries;
  maxHeadwordLength = maxLength;
  const content = document.querySelector(".book-content");
  if (content && window.MOGAO_CONFIG?.ankiEnabled) {
    segmentationDict = Object.create(localDict);
    updateLongWords = createLongWordIndex(segmentationDict);
  }
  for (const word of special) indexSpelling(word);
  if (initialWords) replaceGeneratedDictionaryWords(initialWords);
  if (segmentationDict) {
    // Wait briefly for the generated dictionary before the first annotation
    // pass so we avoid double-segmenting without delaying base lookups.
    if (initialGenerated && !initialGeneratedDone) {
      let timer;
      try {
        await Promise.race([
          initialGenerated,
          new Promise(resolve => {
            timer = setTimeout(resolve, 150);
          }),
        ]);
      } finally {
        clearTimeout(timer);
      }
    }
    annotated = true;
    await annotateBookContent(segmentationDict, buildKnownSet());
    initStatsButton(content);
  }
}

function loadDictionary() {
  if (!window.dictionaryReady) {
    window.dictionaryReady = initializeDictionary().catch(error => {
      window.dictionaryReady = null;
      throw error;
    });
  }
  return window.dictionaryReady;
}

function toGeneratedDictionaryEntry(raw) {
  if (!Array.isArray(raw?.e)) return null;
  const senses = [];
  for (const sense of raw.e) {
    const { p = "", d, t, s } = sense ?? {};
    if (typeof p !== "string" || !Array.isArray(d) || !d.length) continue;
    if (!d.every(definition => typeof definition === "string")) continue;
    senses.push({
      p, d,
      t: typeof t === "string" ? t : undefined,
      s: typeof s === "string" ? s : undefined,
    });
  }
  return senses.length ? { f: 100, e: senses, llm: true } : null;
}

function replaceGeneratedDictionaryWords(words = {}, { fallbackOnly = false } = {}) {
  if (!localDict || !words || typeof words !== "object" || Array.isArray(words)) return false;
  generatedAlternatives.clear();
  const incoming = new Map();
  for (const [key, raw] of Object.entries(words)) {
    const word = normalizeRadicals(key);
    if (!word || (key !== word && Object.hasOwn(words, word))) continue;
    const entry = toGeneratedDictionaryEntry(raw);
    if (!entry) continue;
    if (!generatedWords.has(word) && localDict[word]) {
      if (!fallbackOnly) generatedAlternatives.set(word, entry.e.map(lookupEntry));
      continue;
    }
    incoming.set(word, entry);
  }

  let changed = false;
  for (const word of generatedWords) {
    if (incoming.has(word)) continue;
    delete localDict[word];
    indexSpelling(word, -1);
    generatedWords.delete(word);
    changed = true;
  }
  for (const [word, entry] of incoming) {
    if (JSON.stringify(localDict[word]?.e) === JSON.stringify(entry.e)) continue;
    localDict[word] = entry;
    indexSpelling(word, generatedWords.has(word) ? 0 : 1);
    generatedWords.add(word);
    changed = true;
  }
  return changed;
}

// Each caller owns its entries. A video can be polling two scripts at once.
async function loadGeneratedDictionary(url, applyWords) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`Dictionary fetch failed: ${response.status}`);
  const data = await response.json();
  applyWords(data.words || {});
  if (data.status === "processing") {
    setTimeout(() => {
      loadGeneratedDictionary(url, applyWords).catch(error =>
        console.warn("[dictionary] generated dictionary refresh failed", error));
    }, GENERATED_DICTIONARY_POLL_INTERVAL_MS);
  }
}

if (document.querySelector(".book-content") || window.MOGAO_CONFIG?.generatedDictionaryUrl) {
  loadDictionary().catch(error => console.warn("[dictionary] loading failed", error));
}

function formatDictionaryFrequency(frequency) {
  if (!frequency) return null;
  if (frequency < 10000) return String(frequency);
  return frequency.toLocaleString("en-US").replace(/,/g, " ");
}

function normalizeReferencePinyin(pinyin) {
  return pinyin.normalize("NFC").replace(/\s+/g, "").toLowerCase();
}

function lookupEntry({ p = "", d = [], t, s }) {
  return { pinyin: p, definitions: d, t, s };
}

function dictionaryResultForWord(word, pinyin = "", pair = {}) {
  word = normalizeRadicals(word);
  if (!localDict) return null;
  if (!localDict[word]) word = spellings(comparisonKey(word))[0];
  if (!word) return null;
  const rawEntry = localDict[word];

  const allEntries = rawEntry.e.map(lookupEntry);
  let entries = allEntries;
  const normalizedPinyin = normalizeReferencePinyin(pinyin);
  if (normalizedPinyin) {
    const matchingEntries = entries.filter(
      (entry) => normalizeReferencePinyin(entry.pinyin) === normalizedPinyin,
    );
    if (matchingEntries.length > 0) entries = matchingEntries;
  }

  // A reading can still match multiple senses. Some references use a spelling
  // absent from the index, so only narrow the results when the pair matches.
  if (pair.t || pair.s) {
    const paired = entries.filter((entry) =>
      (pair.t && entry.t === pair.t) || (pair.s && entry.s === pair.s));
    if (paired.length) entries = paired;
  }

  return {
    word,
    entries,
    allEntries,
    frequency: formatDictionaryFrequency(rawEntry.f),
    length: word.length,
    llm: !!rawEntry.llm,
  };
}

function withGeneratedAlternative(result) {
  const entries = generatedAlternatives.get(result.word);
  if (!entries) return [result];
  return [result, {
    ...result,
    llm: true,
    frequency: null,
    isAlternative: true,
    entries,
    // Only the generated entry's Anki button includes both sources.
    allEntries: [...entries, ...result.allEntries],
  }];
}

function dictionaryResults(word, key = comparisonKey(word)) {
  word = normalizeRadicals(word);
  const forms = spellings(key);
  forms.sort((a, b) => Number(b === word) - Number(a === word));
  return forms.flatMap(form => withGeneratedAlternative(dictionaryResultForWord(form)));
}

function performLookup(text) {
  if (!localDict) return [];
  const results = [];
  let source = "";
  for (const char of text) {
    if (/[\r\n\v\f\x85\u2028\u2029]/u.test(char)) break;
    source += char;
    if (/\s/u.test(char)) continue;
    const key = comparisonKey(source);
    if (localDict[key] || aliases.has(key)) {
      results.unshift(...dictionaryResults(source, key).map(result =>
        ({ ...result, sourceLength: source.length })));
    }
    // A trailing dot and its preceding space may disappear before the next Han.
    if (key.replace(/ ?[·•・･]$/u, "").length >= maxHeadwordLength) break;
  }
  return results;
}

// A "t" field gives the Traditional counterpart of a Simplified headword.
function wordLanguage(entries, fallback = "zh") {
  if (entries?.length && entries.every(entry => entry.t && !entry.s)) return "zh-Hans";
  if (entries?.length && entries.every(entry => entry.s && !entry.t)) return "zh-Hant";
  return fallback;
}

function counterpartLabel(word, entry) {
  const label = document.createElement("div");
  label.className = "entry-counterpart";
  for (const [prefix, text, lang] of [
    ["T", entry.t, "zh-Hant"],
    ["S", entry.s, "zh-Hans"],
  ]) {
    if (!text || text === word) continue;
    if (label.hasChildNodes()) label.append(" · ");
    const form = document.createElement("span");
    form.lang = lang;
    form.textContent = text;
    label.append(prefix + ": ", form);
  }
  return label.hasChildNodes() ? label : null;
}

function referenceTargets(traditional, simplified, entry, currentWord) {
  if (traditional === simplified) return [{ word: traditional }];

  const targets = [
    { word: traditional, s: simplified },
    { word: simplified, t: traditional },
  ];
  if (entry.t && entry.s) return targets;
  const preferred = entry.t ? targets[1] : entry.s ? targets[0] : null;
  // Keep the original pair visible for shared senses, self-references and
  // missing headwords. The other spelling can still be a usable link.
  if (!preferred || preferred.word === currentWord || !hasSpelling(preferred.word)) {
    return targets;
  }
  return [preferred];
}

function parseCedictReferences(definition, entry, currentWord, language) {
  const entryLanguage = wordLanguage([entry], language);
  const references = [];
  for (const match of definition.matchAll(CEDICT_REFERENCE_PATTERN)) {
    const [traditional, simplified = traditional] = normalizeRadicals(match[1]).split("|");
    references.push({
      start: match.index,
      end: match.index + match[0].length,
      targets: referenceTargets(traditional, simplified, entry, currentWord).map(
        (target) => ({ ...target, language: wordLanguage([target], entryLanguage) }),
      ),
      pinyin: match[2],
    });
  }
  return references;
}

function substitutableReference(definition, references) {
  if (references.length !== 1) return null;
  const reference = references[0];
  if (definition.slice(reference.end).trim()) return null;

  const prefix = definition.slice(0, reference.start).trim();
  return /(?:^|\s)(?:see|variant of)$/i.test(prefix) ? reference : null;
}

function appendReferenceAwareText(parent, definition, currentWord, entry, language, interactive = true) {
  const references = parseCedictReferences(definition, entry, currentWord, language);
  let cursor = 0;

  for (const reference of references) {
    parent.append(definition.slice(cursor, reference.start));
    reference.targets.forEach(({ word: target, language: lang }, index) => {
      if (index) parent.append("|");
      if (!interactive || target === currentWord || !hasSpelling(target)) {
        const text = document.createElement("span");
        text.lang = lang;
        text.textContent = target;
        parent.append(text);
        return;
      }
      const button = document.createElement("button");
      button.type = "button";
      button.className = "dictionary-reference";
      button.lang = lang;
      button.dataset.dictionaryReference = target;
      button.textContent = target;
      button.setAttribute("aria-label", `Look up ${target}`);
      parent.appendChild(button);
    });
    parent.append(`[${reference.pinyin}]`);
    cursor = reference.end;
  }

  parent.append(definition.slice(cursor));
  return references;
}

function referencePreview(definition, references, currentWord, language) {
  const reference = substitutableReference(definition, references);
  if (!reference) return null;

  // Match the reading script used by chinese-fonts.css. Both links stay clickable.
  const preferred = /^zh-(Hant|TW|HK|MO)(-|$)/i.test(language) ? "zh-Hant" : "zh-Hans";
  let fallback = null;
  for (const target of reference.targets) {
    if (target.word === currentWord) continue;
    const result = dictionaryResultForWord(target.word, reference.pinyin, target);
    if (!result || result.llm) continue;
    result.language = target.language;
    if (target.language === preferred) return result;
    fallback ??= result;
  }
  return fallback;
}

function appendReferencePreview(parent, result) {
  const preview = document.createElement("div");
  preview.className = "reference-preview";

  const heading = document.createElement("div");
  heading.className = "reference-preview-heading";
  const word = document.createElement("span");
  word.className = "reference-preview-word";
  word.lang = result.language;
  word.textContent = result.word;
  heading.appendChild(word);
  preview.appendChild(heading);

  for (const entry of result.entries) {
    const pinyin = document.createElement("div");
    pinyin.className = "reference-preview-pinyin";
    pinyin.textContent = entry.pinyin;
    preview.appendChild(pinyin);
    const label = counterpartLabel(result.word, entry);
    if (label) preview.appendChild(label);

    const definitions = document.createElement("ul");
    definitions.className = "reference-preview-defs";
    for (const definition of entry.definitions) {
      const item = document.createElement("li");
      appendReferenceAwareText(item, String(definition), result.word, entry, result.language);
      definitions.appendChild(item);
    }
    preview.appendChild(definitions);
  }
  parent.appendChild(preview);
}

function createDefinitionList(definitions, currentWord, entry, language) {
  const list = document.createElement("ul");
  list.className = "entry-defs";

  for (const definitionValue of definitions) {
    const definition = String(definitionValue);
    const item = document.createElement("li");
    const references = appendReferenceAwareText(item, definition, currentWord, entry, language);
    const preview = referencePreview(definition, references, currentWord, language);
    if (preview) appendReferencePreview(item, preview);
    list.appendChild(item);
  }
  return list;
}

function buildEntryDefinitionsHtml(word, entry, language, expand = true) {
  const label = counterpartLabel(word, entry);
  const list = document.createElement("ul");

  for (const definitionValue of entry.definitions) {
    const definition = String(definitionValue);
    const item = document.createElement("li");
    const references = appendReferenceAwareText(item, definition, word, entry, language, false);
    const preview = expand && referencePreview(definition, references, word, language);
    if (preview) {
      for (const resolvedEntry of preview.entries) {
        const heading = document.createElement("div");
        const spelling = document.createElement("span");
        spelling.lang = preview.language;
        spelling.textContent = preview.word;
        heading.append(spelling, ` [${resolvedEntry.pinyin}]`);
        item.appendChild(heading);
        item.insertAdjacentHTML(
          "beforeend",
          buildEntryDefinitionsHtml(preview.word, resolvedEntry, preview.language, false),
        );
      }
    }
    list.appendChild(item);
  }
  return (label?.outerHTML || "") + list.outerHTML;
}

function buildAnkiDefinitionsHtml(word, entry, allEntries, language) {
  const primaryDefinitions = buildEntryDefinitionsHtml(word, entry, language);
  const otherEntries = allEntries.filter((otherEntry) => otherEntry !== entry);
  if (otherEntries.length === 0) return primaryDefinitions;

  const also = document.createElement("div");
  const label = document.createElement("strong");
  label.textContent = "Also:";
  also.appendChild(label);

  for (const otherEntry of otherEntries) {
    const pinyin = document.createElement("div");
    pinyin.textContent = otherEntry.pinyin;
    also.appendChild(pinyin);
    also.insertAdjacentHTML(
      "beforeend",
      buildEntryDefinitionsHtml(word, otherEntry, language),
    );
  }

  return primaryDefinitions + also.outerHTML;
}

function encodeBase64Utf8(value) {
  const bytes = new TextEncoder().encode(value);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

function createDictionaryPopupRenderer(container, options = {}) {
  let currentResults = [];
  let sourceLanguage;
  let history = [];

  function start(message = "Loading…") {
    container.dispatchEvent(new Event(DICTIONARY_LOOKUP_START_EVENT));
    const loading = document.createElement("div");
    loading.className = "dictionary-message";
    loading.textContent = message;
    container.replaceChildren(loading);
    return loading;
  }

  function navigate(results) {
    container.dispatchEvent(new Event(DICTIONARY_LOOKUP_START_EVENT));
    currentResults = results;
    render();
  }

  function render() {
    container.replaceChildren();
    container.scrollTop = 0;

    if (history.length > 0) {
      const navigation = document.createElement("div");
      navigation.className = "dictionary-navigation";
      const back = document.createElement("button");
      back.type = "button";
      back.className = "dictionary-back";
      back.textContent = "← Back";
      back.addEventListener("click", (event) => {
        event.preventDefault();
        event.stopPropagation();
        navigate(history.pop());
      });
      navigation.appendChild(back);
      container.appendChild(navigation);
    }

    if (currentResults.length === 0) {
      const empty = document.createElement("div");
      empty.className = "dictionary-message";
      empty.textContent = "No definition found.";
      container.appendChild(empty);
      return;
    }

    for (const item of currentResults) {
      const resultItem = document.createElement("div");
      resultItem.className = "result-item";

      for (const [index, entry] of item.entries.entries()) {
        const head = document.createElement("div");
        head.className = "result-head";

        const word = document.createElement("span");
        word.className = "word-main";
        word.lang = item.language || sourceLanguage || wordLanguage(item.entries);
        word.textContent = item.word;
        head.appendChild(word);

        if (item.llm) {
          const badge = document.createElement("span");
          badge.className = "freq-badge llm-badge";
          badge.textContent = "LLM";
          head.appendChild(badge);
        } else if (item.frequency) {
          const badge = document.createElement("span");
          badge.className = "freq-badge";
          badge.textContent = `#${item.frequency}`;
          head.appendChild(badge);
        }

        if (index === 0 && !item.isAlternative) {
          const knownButton = window.LocalVocabulary?.createButton(item.word);
          if (knownButton) head.appendChild(knownButton);
        }

        const action = history.length === 0 && options.createEntryAction?.({
          item,
          entry,
          language: word.lang,
          definitionsHTML: buildAnkiDefinitionsHtml(
            item.word,
            entry,
            item.allEntries || item.entries,
            word.lang,
          ),
        });
        if (action) head.appendChild(action);
        resultItem.appendChild(head);

        const entryBlock = document.createElement("div");
        entryBlock.className = "entry-block";
        const pinyin = document.createElement("div");
        pinyin.className = "entry-pinyin";
        pinyin.textContent = entry.pinyin;
        entryBlock.appendChild(pinyin);
        const label = counterpartLabel(item.word, entry);
        if (label) entryBlock.appendChild(label);
        entryBlock.appendChild(createDefinitionList(entry.definitions, item.word, entry, word.lang));
        resultItem.appendChild(entryBlock);
      }
      container.appendChild(resultItem);
    }
  }

  function show(results, language) {
    sourceLanguage = language;
    history = [];
    currentResults = results || [];
    render();
  }

  function reset() {
    history = [];
    currentResults = [];
  }

  container.addEventListener("click", (event) => {
    const button = event.target.closest(".dictionary-reference");
    if (!button || !container.contains(button)) return;

    const results = dictionaryResults(button.dataset.dictionaryReference);
    if (!results.length) return;

    event.preventDefault();
    event.stopPropagation();
    history.push(currentResults);
    navigate(results.map(result => ({ ...result, language: button.lang })));
  });

  return { start, show, reset };
}
