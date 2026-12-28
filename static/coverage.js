// Complete, revisioned datasets use the browser's private HTTP cache across visits.
// Keep word lists compact in memory too; only the displayed words need objects.
class CoverageData {
  constructor(kind) {
    this.kind = kind;
    this.revisions = new Map();
    this.details = new Map();
    this.pending = new Map();
  }

  setRevisions(items) {
    for (const [id, item] of Object.entries(items)) {
      this.revisions.set(id, item.revision);
    }
    for (const id of this.details.keys()) {
      if (!(id in items)) this.details.delete(id);
    }
  }

  peek(id) {
    const data = this.details.get(id);
    return data?.revision === this.revisions.get(id) ? data : null;
  }

  async load(id, priority = "auto") {
    const cached = this.peek(id);
    if (cached) return cached;
    const revision = this.revisions.get(id);
    const key = `${id}:${revision || ""}`;
    if (this.pending.has(key)) return this.pending.get(key);
    const request = (async () => {
      const query = revision ? `?revision=${encodeURIComponent(revision)}` : "";
      const response = await fetch(`/api/coverage/${this.kind}/${id}${query}`, { priority });
      if (!response.ok) throw new Error("Could not load vocabulary coverage.");
      const result = await response.json();
      // A vocabulary update during the download must not restore old results.
      if (this.revisions.get(id) !== revision) return this.load(id, priority);
      if (result.status === "ready" || result.status === "empty") {
        this.revisions.set(id, result.revision);
        this.details.set(id, result);
      }
      return result;
    })();
    this.pending.set(key, request);
    try {
      return await request;
    } finally {
      this.pending.delete(key);
    }
  }

  async preload(ids) {
    const queue = [...ids];
    const worker = async () => {
      while (queue.length) {
        const id = queue.shift();
        try {
          await this.load(id, "low");
        } catch {} // A click or the next refresh retries failed downloads.
      }
    };
    await Promise.all([worker(), worker()]);
  }

  savedOffset(data, saved) {
    if (!saved) return 0;
    if (this.kind === "books") {
      const chapter = data.markers[saved.marker];
      if (!chapter) return data.total;
      const { start, end } = chapter;
      // At the bottom of a chapter, stay on its last word.
      if (saved.percent === 100 && end < data.total) return end - 1;
      return start + (end - start) * saved.percent / 100;
    }
    // Subtitle markers are labelled with their SRT start times.
    const cue = data.markers.findLast(({ label }) => {
      const [h, m, s] = label.replace(",", ".").split(":").map(Number);
      return h * 3600 + m * 60 + s <= saved;
    });
    return cue?.start ?? 0;
  }

  // The download excludes Anki words only. Keep its IDs and pairs unchanged
  // so forgetting a word can restore it even after a page reload.
  applyLocal(base, local) {
    if (!local.size || base.status !== "ready") return base;
    const hidden = new Uint8Array(base.vocabulary.length);
    for (let id = 0; id < base.vocabulary.length; id++) {
      const [word, unrecognized] = base.vocabulary[id];
      const key = comparisonKey(word);
      if (local.has(key) || (!unrecognized && isCompositionallyKnown(key, local))) {
        hidden[id] = 1;
      }
    }
    if (!hidden.includes(1)) return base;

    function adjust(entry) {
      let { unfamiliar, unknown_words } = entry;
      const pairs = entry.words;
      for (let i = 0; i < pairs.length; i += 2) {
        if (hidden[pairs[i]]) {
          unfamiliar -= pairs[i + 1];
          unknown_words--;
        }
      }
      if (unfamiliar === entry.unfamiliar) return entry;
      return {
        ...entry, unfamiliar, unknown_words,
        coverage: 100 * (entry.total - unfamiliar) / entry.total,
      };
    }
    return { ...adjust(base), hidden, windows: base.windows.map(adjust) };
  }

  words(data, entry, all) {
    const pairs = entry.words;
    const words = [];
    for (let index = 0; index < pairs.length; index += 2) {
      if (data.hidden?.[pairs[index]]) continue;
      const [word, unrecognized] = data.vocabulary[pairs[index]];
      words.push({ word, count: pairs[index + 1], unrecognized: !!unrecognized });
      if (!all && words.length === 10) break;
    }
    return words;
  }
}

function initializeCoverage() {
  const grid = document.querySelector("[data-coverage-kind]");
  const dialog = document.getElementById("coverage-dialog");
  if (!grid || !dialog || !window.LocalVocabulary) return;
  let scrollLock = null;
  function lockLibraryScroll() {
    if (scrollLock) return;
    const body = document.body;
    scrollLock = {
      x: window.scrollX, y: window.scrollY,
      top: body.style.top, left: body.style.left, right: body.style.right,
    };
    const scrollbarWidth = window.innerWidth - document.documentElement.clientWidth;
    body.style.top = `${-scrollLock.y}px`;
    body.style.left = `${-scrollLock.x}px`;
    body.style.right = `${scrollbarWidth}px`;
    document.documentElement.classList.add("coverage-scroll-locked");
  }
  function unlockLibraryScroll() {
    if (!scrollLock) return;
    const saved = scrollLock;
    scrollLock = null;
    document.documentElement.classList.remove("coverage-scroll-locked");
    for (const property of ["top", "left", "right"]) {
      document.body.style[property] = saved[property];
    }
    window.scrollTo({ left: saved.x, top: saved.y, behavior: "instant" });
  }
  // Disable backdrop dismissal in compact viewports.
  const backdropDismissal = window.matchMedia("(min-width: 768px) and (min-height: 600px)");
  const outsideDialog = (event) => {
    const rect = dialog.getBoundingClientRect();
    return event.target === dialog && (
      event.clientX < rect.left || event.clientX > rect.right ||
      event.clientY < rect.top || event.clientY > rect.bottom
    );
  };
  let backdropPress = null;
  let backdropClick = false;
  dialog.addEventListener("pointerdown", (event) => {
    if (event.pointerType === "touch") return;
    backdropClick = false;
    backdropPress = backdropDismissal.matches && event.isPrimary && event.button === 0 && outsideDialog(event)
      ? { id: event.pointerId, x: event.clientX, y: event.clientY } : null;
  });
  dialog.addEventListener("pointerup", (event) => {
    if (event.pointerType === "touch") return;
    backdropClick = backdropPress?.id === event.pointerId && outsideDialog(event) &&
      Math.hypot(event.clientX - backdropPress.x, event.clientY - backdropPress.y) <= 10;
    backdropPress = null;
  });
  dialog.addEventListener("pointercancel", () => {
    backdropPress = null;
    backdropClick = false;
  });
  dialog.addEventListener("click", (event) => {
    if (backdropClick && backdropDismissal.matches && outsideDialog(event)) dialog.close();
    backdropClick = false;
  });
  // Touch dismissal does not depend on synthesized mouse events.
  let backdropTouch = null;
  document.addEventListener("touchstart", (event) => {
    backdropTouch = null;
    backdropPress = null;
    backdropClick = false;
    if (!dialog.open || !backdropDismissal.matches || event.touches.length !== 1) return;
    const touch = event.touches[0];
    if (outsideDialog({ target: event.target, clientX: touch.clientX, clientY: touch.clientY })) {
      backdropTouch = { id: touch.identifier, x: touch.clientX, y: touch.clientY };
    }
  }, { capture: true, passive: true });
  document.addEventListener("touchmove", (event) => {
    if (!backdropTouch) return;
    const touch = [...event.touches].find((item) => item.identifier === backdropTouch.id);
    if (!touch || event.touches.length !== 1 ||
        Math.hypot(touch.clientX - backdropTouch.x, touch.clientY - backdropTouch.y) > 10) {
      backdropTouch = null;
    }
  }, { capture: true, passive: true });
  document.addEventListener("touchend", (event) => {
    const start = backdropTouch;
    backdropTouch = null;
    if (!start || !dialog.open || !backdropDismissal.matches || event.touches.length) return;
    const touch = [...event.changedTouches].find((item) => item.identifier === start.id);
    if (!touch || Math.hypot(touch.clientX - start.x, touch.clientY - start.y) > 10 ||
        !outsideDialog({ target: event.target, clientX: touch.clientX, clientY: touch.clientY })) return;
    // Suppress the compatibility click so it cannot activate the library below.
    if (!event.cancelable) return;
    event.preventDefault();
    dialog.close();
  }, { capture: true, passive: false });
  document.addEventListener("touchcancel", () => {
    backdropTouch = null;
  }, { capture: true, passive: true });
  const kind = grid.dataset.coverageKind;
  const buttons = [...grid.querySelectorAll("[data-coverage-id]")];
  const message = document.getElementById("coverage-message");
  const localWarning = document.getElementById("coverage-local-warning");
  const results = document.getElementById("coverage-results");
  const chart = document.getElementById("coverage-chart");
  const position = document.getElementById("coverage-position");
  const lookup = document.getElementById("coverage-lookup");
  const lookupBody = document.getElementById("coverage-lookup-body");
  let lookupRenderer = null;
  let lookupRequest = 0;
  let itemDictionary = null;
  const statuses = {
    analysing: "Analysing vocabulary…",
    pending: "Waiting for dictionary processing. Reload the page when it finishes.",
    dictionary_error: "Dictionary processing needs a retry on the Status page.",
    no_subtitles: "Add subtitles to calculate vocabulary coverage.",
    empty: "No Chinese words found to analyse.",
    missing: "This item is no longer available.",
    error: "Vocabulary analysis failed. Try reloading the page.",
  };
  let selectedButton = null;
  let baseDetail = null;
  let data = null;
  let requestNumber = 0;
  let selectionLine = null;
  let savedOffset = 0;
  let chartWidth = 640;
  const coverageData = new CoverageData(kind);
  let preloading = null;
  let libraryRequest = 0;
  let olderRevisions = 0;
  let analysisPoll = null;
  let showAll = false;
  let wholeItem = false;
  const showAllButton = document.getElementById("coverage-show-all");
  const sectionWordsButton = document.getElementById("coverage-section-words");
  const wholeItemWordsButton = document.getElementById("coverage-entire-words");
  wholeItemWordsButton.textContent = kind === "books" ? "Entire book" : "Entire video";
  const percentageFormatter = new Intl.NumberFormat("en-US", {
    minimumFractionDigits: 1,
    maximumFractionDigits: 1,
    roundingMode: "halfEven",
    useGrouping: false,
  });
  const percent = (value) => percentageFormatter.format(value);
  const number = (value) =>
    value.toLocaleString(undefined, { maximumFractionDigits: 1 });

  async function fetchJson(url) {
    const response = await fetch(url, { cache: "no-store" });
    const body = await response.json();
    if (!response.ok) {
      throw new Error(body.detail || "Could not load vocabulary coverage.");
    }
    return body;
  }

  function updateButton(button, score) {
    const card = button.closest("[data-sort-card]");
    const field = button.dataset.script
      ? `coverage${button.dataset.script}`
      : "coverage";
    card.dataset[field] = score.status === "ready" ? score.coverage : "";
    button.textContent =
      score.status === "ready"
        ? `${percent(score.coverage)}% known`
        : {
            pending: "Analysing…",
            analysing: "Analysing…",
            dictionary_error: "Dictionary incomplete",
            no_subtitles: "No subtitles",
            empty: "No Chinese text",
          }[score.status] || "Coverage unavailable";
    if (button.dataset.script) button.textContent += ` (${button.dataset.script[0]})`;
    button.title = "Vocabulary coverage";
    button.setAttribute("aria-label", `${button.textContent} · Open vocabulary coverage`);
  }

  function showScores(items) {
    for (const button of buttons) {
      const score = items[button.dataset.coverageId];
      updateButton(button, score || { status: "analysing" });
    }
    grid.dispatchEvent(new Event("coverage:updated"));
  }

  function loadItemDictionary() {
    if (!itemDictionary) {
      const pending = fetchJson(selectedButton.dataset.dictionaryUrl);
      itemDictionary = pending;
      // A failed preload can be retried on lookup. An old item's failure must
      // not discard the dictionary of a newly opened item.
      void pending.catch(() => {
        if (itemDictionary === pending) itemDictionary = null;
      });
    }
    return itemDictionary;
  }

  async function openLookup(word) {
    const request = ++lookupRequest;
    if (!lookup.open) lookup.showModal();
    lookupRenderer ||= createDictionaryPopupRenderer(lookupBody);
    const loading = lookupRenderer.start();
    try {
      const [, generated] = await Promise.all([loadDictionary(), loadItemDictionary()]);
      if (request !== lookupRequest) return;
      replaceGeneratedDictionaryWords(generated.words);
      const results = dictionaryResults(word);
      // Keep the known-word action available even for dictionary misses.
      lookupRenderer.show(results.length ? results : [{
        word, entries: [{ pinyin: "", definitions: ["No definition found."] }],
      }], selectedButton.dataset.language);
    } catch (error) {
      if (request !== lookupRequest) return;
      loading.textContent = "Could not load dictionary. Close and try again.";
    }
  }

  const coverageTab = document.getElementById("coverage-tab");
  const dictionaryTab = document.getElementById("custom-dictionary-tab");
  const dictionarySearch = document.getElementById("custom-dictionary-search");
  const dictionaryMessage = document.getElementById("custom-dictionary-message");
  const dictionaryEntries = document.getElementById("custom-dictionary-entries");
  const findDictionaryWords = createVocabularySearch();
  let generatedDictionary = null;
  let dictionaryRequest = 0;

  function renderDictionary() {
    dictionaryEntries.replaceChildren();
    if (!generatedDictionary) return;
    const words = generatedDictionary.words || {};
    const entries = Object.keys(words);
    const matches = findDictionaryWords(entries, dictionarySearch.value, words);
    dictionaryMessage.textContent = entries.length
      ? `${number(matches.length)} / ${number(entries.length)} generated entries`
      : "No custom dictionary entries have been generated for this item.";
    if (generatedDictionary.status === "processing") {
      dictionaryMessage.textContent += " Dictionary generation is still in progress.";
    } else if (generatedDictionary.status === "error") {
      dictionaryMessage.textContent += " Dictionary generation is incomplete. Retry on the Status page.";
    }
    const fragment = document.createDocumentFragment();
    for (const word of matches) {
      const raw = words[word];
      const article = document.createElement("article");
      article.className = "custom-dictionary-entry";
      const heading = document.createElement("h3");
      const wordButton = document.createElement("button");
      wordButton.type = "button";
      wordButton.className = "custom-dictionary-word";
      wordButton.lang = selectedButton.dataset.language;
      wordButton.textContent = word;
      wordButton.setAttribute("aria-label", `Look up ${word}`);
      wordButton.addEventListener("click", () => void openLookup(word));
      heading.appendChild(wordButton);
      article.appendChild(heading);
      for (const entry of raw.e || []) {
        const label = counterpartLabel(word, entry);
        if (label) article.appendChild(label);
        const pronunciation = document.createElement("p");
        pronunciation.className = "custom-dictionary-pinyin";
        pronunciation.textContent = entry.p || "";
        article.appendChild(pronunciation);
        article.appendChild(createDefinitionList(entry.d || [], word, entry, wordButton.lang));
      }
      fragment.appendChild(article);
    }
    dictionaryEntries.appendChild(fragment);
  }

  async function showDictionary() {
    const request = ++dictionaryRequest;
    dictionaryMessage.textContent = "Loading custom dictionary…";
    try {
      const [, generated] = await Promise.all([loadDictionary(), loadItemDictionary()]);
      if (request !== dictionaryRequest || !dialog.open) return;
      generatedDictionary = generated;
      replaceGeneratedDictionaryWords(generated.words);
      renderDictionary();
    } catch {
      if (request === dictionaryRequest) {
        dictionaryMessage.textContent = "Could not load custom dictionary. Switch tabs to try again.";
      }
    }
  }

  function selectTab(dictionary) {
    coverageTab.setAttribute("aria-selected", String(!dictionary));
    dictionaryTab.setAttribute("aria-selected", String(dictionary));
    coverageTab.tabIndex = dictionary ? -1 : 0;
    dictionaryTab.tabIndex = dictionary ? 0 : -1;
    document.getElementById("coverage-panel").hidden = dictionary;
    document.getElementById("custom-dictionary-panel").hidden = !dictionary;
    if (dictionary) void showDictionary();
    else if (data) {
      render();
      selectWindow(Number(position.value));
    }
  }

  for (const tab of [coverageTab, dictionaryTab]) {
    tab.addEventListener("click", () => selectTab(tab === dictionaryTab));
    tab.addEventListener("keydown", event => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === "Home" ? coverageTab : event.key === "End" ? dictionaryTab
        : tab === coverageTab ? dictionaryTab : coverageTab;
      selectTab(next === dictionaryTab);
      next.focus();
    });
  }
  dictionarySearch.addEventListener("input", renderDictionary);
  dictionaryEntries.addEventListener("click", event => {
    const reference = event.target.closest(".dictionary-reference");
    if (!reference || !dictionaryEntries.contains(reference)) return;
    event.preventDefault();
    void openLookup(reference.dataset.dictionaryReference);
  });

  function svg(tag, attributes, text) {
    const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attributes))
      element.setAttribute(key, value);
    if (text !== undefined) element.textContent = text;
    chart.appendChild(element);
    return element;
  }

  const x = (offset) => 48 + ((chartWidth - 66) * offset) / data.total;

  const words = document.getElementById("coverage-words");
  let renderedPairs = null;
  const chips = new Map();

  function showWords(pairs, shownWords) {
    // Local edits preserve the order of the other words. Reuse their buttons,
    // especially when "Show all" displays thousands of words.
    if (renderedPairs !== pairs || !chips.size || !shownWords.length) {
      words.replaceChildren();
      renderedPairs = pairs;
      chips.clear();
    } else {
      const visible = new Set(shownWords.map(item => item.word));
      for (const [word, chip] of chips) {
        if (visible.has(word)) continue;
        chip.remove();
        chips.delete(word);
      }
    }
    if (!shownWords.length) words.textContent = "All words known";
    let next = words.firstChild;
    for (const item of shownWords) {
      const existing = chips.get(item.word);
      if (existing) {
        next = existing.nextSibling;
        continue;
      }
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "coverage-word";
      chip.lang = selectedButton.dataset.language;
      chip.textContent = `${item.word} × ${item.count}`;
      chip.title = item.unrecognized ? "Look up · Unrecognized word" : "Look up";
      chip.addEventListener("click", () => void openLookup(item.word));
      words.insertBefore(chip, next);
      chips.set(item.word, chip);
    }
  }

  function selectWindow(index) {
    const last = data.windows.length - 1;
    const savedIndex = Math.min(last, Math.floor(savedOffset / data.window_size));
    index = Math.max(0, Math.min(last, index ?? savedIndex));
    position.value = index;
    const entry = data.windows[index];
    const markers = data.markers.filter(
      (marker) => marker.start < entry.end && marker.end > entry.start,
    );
    const label =
      markers.length > 1
        ? `${markers[0].label} – ${markers[markers.length - 1].label}`
        : markers[0]?.label || "Text";
    document.getElementById("coverage-section-title").textContent = label;
    document.getElementById("coverage-section").textContent =
      `${percent(entry.coverage)}% known · ${number(entry.unfamiliar)} / ${number(entry.total)} unfamiliar occurrences`;
    const saved = index === savedIndex;
    position.setAttribute("aria-valuetext",
      `${label}, words ${entry.start + 1}–${entry.end}${saved ? ", current position" : ""}`);
    selectionLine.setAttribute("visibility", saved ? "hidden" : "visible");
    const coordinate = x((entry.start + entry.end) / 2);
    selectionLine.setAttribute("x1", coordinate);
    selectionLine.setAttribute("x2", coordinate);
    const wordEntry = wholeItem ? data : entry;
    const shownWords = coverageData.words(data, wordEntry, showAll);
    const shownOccurrences = shownWords.reduce(
      (sum, item) => sum + item.count,
      0,
    );
    document.getElementById("coverage-words-shown").textContent =
      `${number(shownWords.length)} / ${number(wordEntry.unknown_words)}`;
    document.getElementById("coverage-occurrences-shown").textContent =
      `${number(shownOccurrences)} / ${number(wordEntry.unfamiliar)}`;
    showAllButton.hidden = wordEntry.unknown_words <= 10;
    showAllButton.textContent = showAll ? "Show top 10" : "Show all";
    sectionWordsButton.setAttribute("aria-pressed", String(!wholeItem));
    wholeItemWordsButton.setAttribute("aria-pressed", String(wholeItem));
    showWords(wordEntry.words, shownWords);
  }

  function render() {
    chart.replaceChildren();
    chartWidth = Math.max(280, chart.clientWidth);
    chart.setAttribute("viewBox", `0 0 ${chartWidth} 250`);
    const y = (density) => 210 - (190 * density) / 100;
    for (const density of [0, 25, 50, 75, 100]) {
      svg("line", {
        x1: 48,
        x2: chartWidth - 18,
        y1: y(density),
        y2: y(density),
        stroke: "currentColor",
        opacity: 0.15,
      });
      svg(
        "text",
        { x: 40, y: y(density) + 4, "text-anchor": "end" },
        `${number(density)}%`,
      );
    }
    for (const percent of [0, 25, 50, 75, 100]) {
      svg(
        "text",
        { x: x((data.total * percent) / 100), y: 236, "text-anchor": "middle" },
        `${percent}%`,
      );
    }
    if (kind === "books" && data.markers.length <= 100) {
      for (const marker of data.markers.slice(1)) {
        svg("line", {
          x1: x(marker.start),
          x2: x(marker.start),
          y1: 20,
          y2: 210,
          stroke: "currentColor",
          opacity: 0.12,
          "stroke-dasharray": "3 4",
        });
      }
    }
    const points = data.windows.flatMap(
      (w) => [`${x(w.start)},${y(w.coverage)}`, `${x(w.end)},${y(w.coverage)}`],
    );
    svg("polyline", {
      points: points.join(" "),
      fill: "none",
      stroke: "var(--accent-interactive)",
      "stroke-width": 2.5,
    });
    selectionLine = svg("line", {
      x1: 48,
      x2: 48,
      y1: 20,
      y2: 210,
      stroke: "var(--accent-primary)",
      "stroke-width": 2,
    });
    const savedX = x(savedOffset);
    svg("line", {
      x1: savedX, x2: savedX, y1: 20, y2: 210,
      stroke: "currentColor", "stroke-width": 2, "stroke-dasharray": "5 4",
    });
    svg("text", {
      x: Math.max(52, Math.min(savedX, chartWidth - 52)), y: 13, "text-anchor": "middle",
    }, "Current position");
    position.max = data.windows.length - 1;
    position.disabled = data.windows.length === 1;
    document.getElementById("coverage-summary").textContent =
      `${percent(data.coverage)}% known · ${number(data.unknown_words)} unfamiliar words`;
  }

  function warmDetails() {
    if (preloading) return;
    // Follow the visible sort order, keeping two background downloads active.
    const ids = [...grid.querySelectorAll("[data-coverage-id]")]
      .map((button) => button.dataset.coverageId)
      .filter((id) => coverageData.revisions.get(id) && !coverageData.peek(id));
    if (!ids.length) return;
    preloading = coverageData.preload(ids).finally(() => { preloading = null; });
  }

  async function loadLibrary() {
    const request = ++libraryRequest;
    clearTimeout(analysisPoll);
    try {
      const result = await fetchJson(`/api/coverage/${kind}`);
      if (request !== libraryRequest) return;
      const previousRevision = window.MOGAO_CONFIG.localKnownRevision;
      localWarning.hidden = result.local_revision !== null;
      if (result.local_revision === null) {
        // Keep a valid snapshot through a failed read. A new tab can still
        // display the Anki-only summaries it received with the page.
        if (previousRevision !== null) throw new Error(localWarning.textContent);
      } else if (!window.LocalVocabulary.setWords(result.local_words, result.local_revision)) {
        if (!Number.isSafeInteger(result.local_revision) || result.local_revision < 0) {
          throw new Error("Invalid local vocabulary revision.");
        }
        // A save can race a poll. If the revision stays lower, reload the
        // page to pick up a deleted or restored vocabulary file.
        if (++olderRevisions >= 3) window.location.reload();
        else analysisPoll = setTimeout(() => void loadLibrary(), 500);
        return;
      }
      olderRevisions = 0;
      showScores(result.items);
      coverageData.setRevisions(result.items);
      const selectedId = selectedButton?.dataset.coverageId;
      if (dialog.open && (!data || data.revision !== result.items[selectedId]?.revision)) {
        void loadDetail(true);
      } else if (dialog.open && result.local_revision !== previousRevision) {
        renderDetail(Number(position.value));
      }
      warmDetails();
      analysisPoll = setTimeout(() => void loadLibrary(), result.refreshing ? 500 : 5000);
    } catch (error) {
      if (request !== libraryRequest) return;
      olderRevisions = 0;
      for (const button of buttons) button.title = error.message;
      analysisPoll = setTimeout(() => void loadLibrary(), 5000);
    }
  }

  function renderDetail(selected) {
    const local = new Set(window.LocalVocabulary.list().map(comparisonKey));
    data = coverageData.applyLocal(baseDetail, local);
    updateButton(selectedButton, data);
    grid.dispatchEvent(new Event("coverage:updated"));
    render();
    selectWindow(selected);
  }

  async function loadDetail(preservePosition = false) {
    const currentRequest = ++requestNumber;
    const button = selectedButton;
    if (preservePosition && data) {
      message.textContent = "";
    } else {
      results.hidden = true;
      baseDetail = null;
      data = null;
      message.textContent = "Loading vocabulary coverage…";
    }
    try {
      const id = button.dataset.coverageId;
      const score = coverageData.peek(id) || await coverageData.load(id, "high");
      if (currentRequest !== requestNumber) return;
      if (score.status !== "ready") {
        updateButton(button, score);
        grid.dispatchEvent(new Event("coverage:updated"));
        results.hidden = true;
        baseDetail = null;
        data = null;
        message.textContent = statuses[score.status] || statuses.error;
        return;
      }
      baseDetail = score;
      message.textContent = "";
      results.hidden = false;
      const card = button.closest("[data-sort-card]");
      const saved = JSON.parse(card.dataset.coveragePosition ?? "null");
      savedOffset = coverageData.savedOffset(score, saved);
      renderDetail(preservePosition && data ? Number(position.value) : null);
    } catch (error) {
      if (currentRequest === requestNumber) message.textContent = error.message;
    }
  }

  const scripts = document.getElementById("coverage-scripts");

  function selectTrack(button, dictionary) {
    selectedButton = button;
    itemDictionary = null;
    dictionaryRequest++;
    generatedDictionary = null;
    dictionarySearch.value = "";
    dictionaryEntries.replaceChildren();
    data = null;
    showAll = false;
    wholeItem = false;
    for (const tab of scripts?.children || []) {
      tab.setAttribute("aria-pressed", String(tab.textContent === button.dataset.script));
    }
    selectTab(dictionary);
    document.getElementById("coverage-panel").scrollTop = 0;
    document.getElementById("custom-dictionary-panel").scrollTop = 0;
    void loadDetail();
    void loadItemDictionary().catch(() => {});
  }

  for (const button of buttons) {
    const preload = () => void coverageData.load(button.dataset.coverageId, "high").catch(() => {});
    button.addEventListener("pointerenter", preload);
    button.addEventListener("focus", preload);
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      if (scripts) {
        scripts.replaceChildren();
        const card = button.closest("[data-sort-card]");
        for (const track of card.querySelectorAll("[data-coverage-id]")) {
          const tab = document.createElement("button");
          tab.type = "button";
          tab.className = "coverage-scope-button";
          tab.textContent = track.dataset.script;
          tab.addEventListener("click", () => {
            if (track !== selectedButton) selectTrack(track, dictionaryTab.tabIndex === 0);
          });
          scripts.append(tab);
        }
      }
      const title = document.getElementById("coverage-item-title");
      title.lang = button.closest("[data-sort-card]").querySelector(".book-title, .video-title").lang;
      title.textContent = button.dataset.coverageTitle;
      // Cached coverage renders synchronously and needs the visible chart width.
      dialog.showModal();
      lockLibraryScroll();
      selectTrack(button, false);
    });
  }
  document
    .getElementById("coverage-close")
    .addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    unlockLibraryScroll();
    backdropTouch = null;
    backdropPress = null;
    backdropClick = false;
    requestNumber++;
    dictionaryRequest++;
    // Avoid laying out a previous item's entire word list on the next open.
    results.hidden = true;
    baseDetail = data = renderedPairs = null;
    words.replaceChildren();
    chips.clear();
    lookup.close();
  });
  document.getElementById("coverage-lookup-close")
    .addEventListener("click", () => lookup.close());
  lookup.addEventListener("close", () => {
    lookupRequest++;
    lookupRenderer?.reset();
  });
  window.addEventListener("mogao:known-words-changed", () => {
    if (dialog.open && baseDetail) renderDetail(Number(position.value));
    void loadLibrary();
  });
  showAllButton.addEventListener("click", () => {
    showAll = !showAll;
    if (data) selectWindow(Number(position.value));
  });
  for (const [button, entire] of [[sectionWordsButton, false], [wholeItemWordsButton, true]]) {
    button.addEventListener("click", () => {
      wholeItem = entire;
      showAll = false;
      if (data) selectWindow(Number(position.value));
    });
  }
  position.addEventListener("input", () => {
    if (!wholeItem) showAll = false;
    if (data) selectWindow(Number(position.value));
  });
  chart.addEventListener("click", (event) => {
    if (!data) return;
    const point = chart.createSVGPoint();
    point.x = event.clientX;
    point.y = event.clientY;
    const coordinate = point.matrixTransform(chart.getScreenCTM().inverse()).x;
    const offset = Math.max(
      0,
      Math.min(
        data.total - 1,
        ((coordinate - 48) / (chartWidth - 66)) * data.total,
      ),
    );
    selectWindow(Math.floor(offset / data.window_size));
  });
  window.addEventListener("resize", () => {
    if (!data || !dialog.open) return;
    const selected = Number(position.value);
    render();
    selectWindow(selected);
  });

  if (buttons.length) {
    coverageData.setRevisions(Object.fromEntries(buttons.map((button) => [
      button.dataset.coverageId,
      { revision: button.dataset.coverageRevision ?? button.closest("[data-sort-card]").dataset.coverageRevision },
    ])));
    // Give an immediate click first use of the connection and JSON parser.
    requestAnimationFrame(async () => {
      if (dialog.open && !data) {
        await coverageData.load(selectedButton.dataset.coverageId, "high").catch(() => {});
      }
      void loadDictionary().catch(() => {});
      warmDetails();
      void loadLibrary();
    });
  }
}

if (typeof document !== "undefined") document.addEventListener("DOMContentLoaded", initializeCoverage);
if (typeof module !== "undefined") module.exports = CoverageData;
