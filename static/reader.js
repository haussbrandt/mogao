const popup = document.getElementById("def-popup");
const popBody = document.getElementById("pop-body");
const contentContainer = document.querySelector(".content-container");
const bookContent = document.querySelector(".book-content");

// Resolve bare EPUB language tags before font selection and card lookup.
// Keep Chinese marked as Chinese even inside a foreign-language passage.
for (const element of bookContent.querySelectorAll('[lang="zh" i]')) {
  const source = element.parentElement.closest('[lang|="zh" i]');
  element.lang = source?.lang || bookContent.lang;
}

let currentHighlightSpans = [];
let currentSentence = "";
let isAutoScrolling = false;

const dictionaryPopupRenderer = createDictionaryPopupRenderer(popBody, {
  createEntryAction({ item, entry, language, definitionsHTML }) {
    if (!window.MOGAO_CONFIG.ankiEnabled) return null;

    const button = document.createElement("button");
    button.type = "button";
    button.className = "anki-btn";
    button.dataset.word = item.word;
    button.dataset.language = language;
    button.dataset.pinyin = entry.pinyin;
    button.dataset.defs = encodeBase64Utf8(definitionsHTML);
    window.configureAnkiButton(button, item.word);
    button.addEventListener("click", () => {
      window.addToAnki(button, window.MOGAO_CONFIG.bookId);
    });
    return button;
  },
});

function closePopup() {
  dictionaryPopupRenderer.reset();
  popup.classList.remove("visible");
  contentContainer.classList.remove("has-popup");
  clearHighlights();
}

function clearHighlights() {
  for (const span of currentHighlightSpans) {
    const parent = span.parentNode;
    if (!parent) continue;
    span.replaceWith(...span.childNodes);
    parent.normalize();
  }
  currentHighlightSpans = [];
}

function adjustScroll() {
  if (currentHighlightSpans.length === 0) return;
  const lastSpan = currentHighlightSpans[currentHighlightSpans.length - 1];
  const rect = lastSpan.getBoundingClientRect();
  const viewHeight = window.innerHeight;
  const popupTop = viewHeight * 0.45;
  const safeLimit = popupTop - 40;
  if (rect.bottom > safeLimit) {
    const diff = rect.bottom - safeLimit;

    isAutoScrolling = true;
    const mainEl = document.getElementById("main");
    mainEl.style.scrollBehavior = "auto";
    mainEl.scrollBy({ top: diff, behavior: "auto" });
  }
  setTimeout(() => {
    const mainEl = document.getElementById("main");
    isAutoScrolling = false;
    mainEl.style.scrollBehavior = "smooth";
  }, 50);
}

// Main click handler
bookContent.addEventListener("click", async function (e) {
  if (!localDict) {
    return;
  }
  // Rejoin text split by the previous highlight before resolving the new caret.
  clearHighlights();
  const lookup = lookupAtPoint(bookContent, e.clientX, e.clientY);
  if (!lookup) {
    closePopup();
    return;
  }

  const { startNode, startOffset, results } = lookup;
  const language = startNode.parentElement.closest("[lang]").lang;
  currentSentence = getSentence(startNode, startOffset, results[0]?.sourceLength);
  contentContainer.classList.add("has-popup");
  dictionaryPopupRenderer.start("Searching...");
  popup.classList.add("visible");

  if (results.length > 0) {
    const longest = results[0];
    highlightRange(startNode, startOffset, longest.sourceLength);
    adjustScroll();
  }
  dictionaryPopupRenderer.show(results, language);
});
