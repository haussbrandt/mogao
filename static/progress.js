const chapterLengths = window.MOGAO_CONFIG.chapter_lengths || [];
const totalChars = Number(chapterLengths[window.MOGAO_CONFIG.chapterIndex]) || 0;
const previousChaptersChars = chapterLengths
  .slice(0, window.MOGAO_CONFIG.chapterIndex)
  .reduce((sum, current) => sum + current, 0);
const totalBookChars = chapterLengths.reduce(
  (sum, current) => sum + current,
  0,
);
let ignoreNextScroll = false;
let scrollPercentage = 0;
const charProgressDisplay = document.getElementById("char-progress");
const bookContentElement = document.getElementsByClassName("book-content")[0];

function saveProgress(percentage) {
  fetch("/api/save-progress", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Mogao-Request": "1" },
    body: JSON.stringify({
      book_id: window.MOGAO_CONFIG.bookId,
      chapter_index: window.MOGAO_CONFIG.chapterIndex,
      scroll_percentage: percentage,
    }),
    keepalive: true,
  })
    .then((response) => {
      if (!response.ok) throw new Error(`Progress save failed (${response.status})`);
    })
    .catch((error) => console.error("Failed to save progress:", error));
}

const chineseCharsRegex = new RegExp(CHINESE_RE.source, "gu");
const PROGRESS_BLOCK_SELECTOR =
  "p,div,h1,h2,h3,h4,h5,h6,li,blockquote,pre,td,th";

let blockCharIndex = null;
let blockIndexSearchable = false;
let totalIndexedChars = 0;

function countChineseChars(str) {
  const matches = str.match(chineseCharsRegex);
  return matches ? matches.length : 0;
}

function getProgressBlock(node, root) {
  let element = node.parentElement;
  let match = root;
  while (element && element !== root) {
    // Group an entire table as one flow block so rowspan/multi-column cells
    // preserve monotonic vertical order for binary search.
    if (element.tagName === "TABLE") return element;
    if (match === root && element.matches(PROGRESS_BLOCK_SELECTOR)) {
      match = element;
    }
    element = element.parentElement;
  }
  return match;
}

function buildBlockCharIndex() {
  if (!bookContentElement) {
    blockCharIndex = [];
    blockIndexSearchable = true;
    totalIndexedChars = 0;
    return;
  }

  const blocks = [];
  let runningChars = 0;
  let currentBlock = null;

  const walker = document.createTreeWalker(
    bookContentElement,
    NodeFilter.SHOW_TEXT,
    null,
    false,
  );

  let node;
  while ((node = walker.nextNode())) {
    const text = node.textContent;
    if (!text || text.trim().length === 0) continue;

    const chars = countChineseChars(text);
    if (chars === 0) continue;

    const blockEl = getProgressBlock(node, bookContentElement);
    if (!currentBlock || currentBlock.element !== blockEl) {
      currentBlock = {
        element: blockEl,
        chars,
        prefixBefore: runningChars,
      };
      blocks.push(currentBlock);
    } else {
      currentBlock.chars += chars;
    }
    runningChars += chars;
  }

  blockCharIndex = blocks;
  totalIndexedChars = runningChars;
  updateBlockIndexSearchable();
}

function updateBlockIndexSearchable() {
  if (!blockCharIndex || blockCharIndex.length <= 1) {
    blockIndexSearchable = true;
    return;
  }

  // Binary search requires non-overlapping, visible blocks whose bottom edges
  // are non-decreasing in document order (guards nested blocks, floats, and
  // display:none elements).
  blockIndexSearchable = blockCharIndex.every(
    (b) =>
      b.element !== bookContentElement &&
      (b.element.tagName === "TABLE" ||
        !b.element.querySelector(PROGRESS_BLOCK_SELECTOR)),
  );
  if (!blockIndexSearchable) return;

  let prevBottom = -Infinity;
  for (let i = 0; i < blockCharIndex.length; i++) {
    const rect = blockCharIndex[i].element.getBoundingClientRect();
    if (rect.height <= 0 || rect.bottom < prevBottom) {
      blockIndexSearchable = false;
      return;
    }
    prevBottom = rect.bottom;
  }
}

function countCharsInContainer(container, viewportBottom, filterBlockEl) {
  let charCount = 0;
  const walker = document.createTreeWalker(
    container,
    NodeFilter.SHOW_TEXT,
    null,
    false,
  );

  let node;
  while ((node = walker.nextNode())) {
    const text = node.textContent;
    if (!text || text.trim().length === 0) continue;

    const parent = node.parentElement;
    if (!parent) continue;
    if (filterBlockEl && getProgressBlock(node, bookContentElement) !== filterBlockEl) {
      continue;
    }

    const parentRect = parent.getBoundingClientRect();

    // If the entire element is above the viewport bottom, count all its characters
    if (parentRect.bottom <= viewportBottom) {
      charCount += countChineseChars(text);
    }
    // If the element is partially visible, measure up to the last visible glyph
    else if (parentRect.top < viewportBottom) {
      const range = document.createRange();
      range.selectNodeContents(node);

      let left = 0;
      let right = text.length + 1;
      let lastVisible = 0;

      while (left < right) {
        const mid = Math.floor((left + right) / 2);
        range.setStart(node, 0);
        const end = characterStart(text, mid);
        range.setEnd(node, end);

        const rects = range.getClientRects();
        if (rects.length === 0) {
          left = mid + 1;
          continue;
        }

        const lastRect = rects[rects.length - 1];
        if (lastRect.bottom <= viewportBottom) {
          lastVisible = end;
          left = mid + 1;
        } else {
          right = mid;
        }
      }

      const visibleText = text.substring(0, lastVisible);
      charCount += countChineseChars(visibleText);

      // Once we hit a partially visible element, everything after is not visible
      break;
    } else {
      // Element is completely below viewport - stop counting
      break;
    }
  }

  return charCount;
}

function countReadCharacters() {
  if (!bookContentElement) return 0;

  const mainEl = document.getElementById("main");
  if (!mainEl) return 0;

  if (!blockCharIndex) buildBlockCharIndex();
  if (blockCharIndex.length === 0) return 0;

  const viewportBottom = mainEl.getBoundingClientRect().bottom;

  if (!blockIndexSearchable) {
    return countCharsInContainer(bookContentElement, viewportBottom, null);
  }

  // Binary search for the first block whose bottom extends past viewportBottom.
  let lo = 0;
  let hi = blockCharIndex.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (blockCharIndex[mid].element.getBoundingClientRect().bottom <= viewportBottom) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }

  if (lo >= blockCharIndex.length) {
    return totalIndexedChars;
  }

  const block = blockCharIndex[lo];
  let charCount = block.prefixBefore;
  if (block.element.getBoundingClientRect().top < viewportBottom) {
    charCount += countCharsInContainer(
      block.element,
      viewportBottom,
      block.element,
    );
  }

  return charCount;
}

function formatNumber(num) {
  const str = String(num);

  if (str.length <= 4) return str;

  return str.replace(/\B(?=(\d{3})+(?!\d))/g, " ");
}

let lastProgressText = "";
function updateCharProgress() {
  if (!charProgressDisplay || totalChars == 0) return;
  const readChars = countReadCharacters();
  const charsPercentage = ((readChars * 100.0) / totalChars).toFixed(2);
  const readBookChars = readChars + previousChaptersChars;
  const charsBookPercentage =
    totalBookChars > 0
      ? ((readBookChars * 100.0) / totalBookChars).toFixed(2)
      : "0.00";

  const nextText = `${formatNumber(readChars)} / ${formatNumber(totalChars)} (${charsPercentage}%)\n${formatNumber(readBookChars)} / ${formatNumber(totalBookChars)} (${charsBookPercentage}%)`;
  if (nextText !== lastProgressText) {
    lastProgressText = nextText;
    charProgressDisplay.innerText = nextText;
  }
}

let charProgressRaf = 0;
function scheduleCharProgressUpdate() {
  if (charProgressRaf) return;
  charProgressRaf = requestAnimationFrame(() => {
    charProgressRaf = 0;
    updateCharProgress();
  });
}

window.addEventListener("load", function () {
  buildBlockCharIndex();
  updateCharProgress();
  if (window.location.hash.length > 1) {
    let targetId = window.location.hash.slice(1);
    try {
      targetId = decodeURIComponent(targetId);
    } catch {
      // Keep raw fragment if percent-decoding fails.
    }
    const target = document.getElementById(targetId);
    if (target) {
      ignoreNextScroll = true;
      target.scrollIntoView({ behavior: "auto" });
      const maxScroll = mainContent.scrollHeight - mainContent.clientHeight;
      scrollPercentage =
        maxScroll > 0
          ? Math.max(
              0,
              Math.min(100, (mainContent.scrollTop / maxScroll) * 100),
            )
          : 0;
      saveProgress(scrollPercentage);
      setTimeout(() => {
        ignoreNextScroll = false;
        updateCharProgress();
      }, 50);
      return;
    }
  }
  const savedPercentage = window.MOGAO_CONFIG.initialScroll;
  scrollPercentage = savedPercentage;
  saveProgress(savedPercentage);
  if (savedPercentage > 0) {
    const maxScroll = mainContent.scrollHeight - mainContent.clientHeight;
    if (maxScroll <= 0) return;
    const scrollPosition = (parseFloat(savedPercentage) / 100) * maxScroll;

    ignoreNextScroll = true;
    mainContent.scrollTo({
      top: scrollPosition,
      behavior: "auto",
    });

    setTimeout(() => {
      ignoreNextScroll = false;
      updateCharProgress();
    }, 50);
  }
});

let scrollTimeout;
let isResizing = false;
let windowWidth = window.innerWidth;
mainContent.addEventListener("scroll", function () {
  if (isResizing) {
    return;
  }
  if (ignoreNextScroll) {
    ignoreNextScroll = false;
    return;
  }
  clearTimeout(scrollTimeout);
  scrollTimeout = setTimeout(function () {
    const maxScroll = mainContent.scrollHeight - mainContent.clientHeight;
    if (maxScroll <= 0) return;
    scrollPercentage = (mainContent.scrollTop / maxScroll) * 100;
    if (!isFinite(scrollPercentage)) return;

    saveProgress(scrollPercentage);
  }, 100);
}, { passive: true });

let resizeTimeout;
window.addEventListener("resize", function () {
  // When rotating from horizontal to vertical, scroll was getting reset to 0.
  // This function restores the correct position while ignoring resizes caused by hiding or showing the address bar.
  let previousWidth = windowWidth;
  windowWidth = window.innerWidth;
  if (windowWidth == previousWidth) return;
  isResizing = true;
  clearTimeout(scrollTimeout);
  clearTimeout(resizeTimeout);
  resizeTimeout = setTimeout(function () {
    isResizing = false;
  }, 100);

  if (blockCharIndex) updateBlockIndexSearchable();

  const maxScroll = mainContent.scrollHeight - mainContent.clientHeight;
  if (maxScroll <= 0) {
    scheduleCharProgressUpdate();
    return;
  }
  const scrollPosition = (scrollPercentage / 100) * maxScroll;

  ignoreNextScroll = true;
  mainContent.scrollTo({
    top: scrollPosition,
    behavior: "instant",
  });
  scheduleCharProgressUpdate();
});

window.addEventListener("beforeunload", function () {
  clearTimeout(scrollTimeout);
});

mainContent.addEventListener("scroll", scheduleCharProgressUpdate, {
  passive: true,
});
