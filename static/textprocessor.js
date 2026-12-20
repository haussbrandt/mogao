const CHINESE_RE = /\p{Script=Han}/u;

function getLookupRoot(startNode) {
  return startNode.parentElement?.closest("[data-lookup-root]") || bookContent;
}

const LOOKUP_NON_READING_SELECTOR = "rt,rp,script,style";

function isReadingTextNode(node) {
  return !node.parentElement?.closest(LOOKUP_NON_READING_SELECTOR);
}

const READING_BLOCKS = "p, div, h1, h2, h3, h4, h5, h6, li, blockquote, pre, td, th";

function getTreeWalker(startNode) {
  const root = getLookupRoot(startNode);
  const block = getBlockParent(startNode);
  // Stay within the current block and cue. Expose breaks and nested blocks
  // to the walker so they end the prefix instead of joining unrelated text.
  const walker = document.createTreeWalker(
    block && root.contains(block) ? block : root,
    NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT,
    {
      acceptNode(node) {
        if (node.nodeType === Node.TEXT_NODE) return NodeFilter.FILTER_ACCEPT;
        if (node.matches(LOOKUP_NON_READING_SELECTOR)) return NodeFilter.FILTER_REJECT;
        return node.matches("br, hr, " + READING_BLOCKS)
          ? NodeFilter.FILTER_ACCEPT
          : NodeFilter.FILTER_SKIP;
      },
    },
  );
  walker.currentNode = startNode;
  return walker;
}

function* readingCharacters(startNode, startOffset) {
  const walker = getTreeWalker(startNode);
  const preformatted = startNode.parentElement.closest("pre");
  let node = startNode;
  let offset = startOffset;
  while (node?.nodeType === Node.TEXT_NODE) {
    for (const char of node.data.slice(offset)) {
      if (preformatted && (char === "\n" || char === "\r")) return;
      yield /[\r\n]/.test(char) ? " " : char;
    }
    node = walker.nextNode();
    offset = 0;
  }
}

function characterStart(text, offset) {
  // A supplementary code point starting one unit back straddles the caret.
  return text.codePointAt(offset - 1) > 0xffff ? offset - 1 : offset;
}

function lookupAtPoint(root, x, y) {
  const range = document.caretRangeFromPoint?.(x, y);
  const position = range ? null : document.caretPositionFromPoint?.(x, y);
  const node = range?.startContainer ?? position?.offsetNode;
  if (node?.nodeType !== Node.TEXT_NODE || !root.contains(node) ||
      !isReadingTextNode(node)) return null;

  let offset = characterStart(node.data, range?.startOffset ?? position.offset);
  // A tap on the trailing half of a glyph puts the caret after it.
  if (offset > 0) {
    const previous = characterStart(node.data, offset - 1);
    const glyph = document.createRange();
    glyph.setStart(node, previous);
    glyph.setEnd(node, offset);
    for (const rect of glyph.getClientRects()) {
      if (x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom) {
        offset = previous;
        break;
      }
    }
  }

  if (offset === node.length || /\s/.test(node.data[offset])) return null;
  const results = performLookup(readingCharacters(node, offset));
  if (!results.length) {
    const character = String.fromCodePoint(node.data.codePointAt(offset));
    if (!CHINESE_RE.test(character)) return null;
  }
  return { startNode: node, startOffset: offset, results };
}

function getBlockParent(node) {
  if (!node || !node.parentElement) return null;
  return node.parentElement.closest(READING_BLOCKS);
}

// Include closing punctuation with the preceding sentence. A straight quote
// closes only when there is an unmatched opening quote earlier in the text.
function afterSentence(text, offset) {
  while (offset < text.length) {
    const char = text[offset];
    if (char === '"' || char === "'") {
      const count = text.slice(0, offset).split(char).length - 1;
      if (count % 2 === 0) break;
    } else if (!/[”’»」』)）】\]\s]/.test(char)) {
      break;
    }
    offset++;
  }
  return offset;
}

function getSentence(startNode, startOffset, sourceLength = 0) {
  if (!isReadingTextNode(startNode)) return "";

  // Collect nearby inline text using the same break and ruby rules as lookup.
  // Walking backwards can enter the last child of a nested block first.
  const walker = getTreeWalker(startNode);
  const block = getBlockParent(startNode);
  const inBlock = node => node?.nodeType === Node.TEXT_NODE && getBlockParent(node) === block;
  let left = startNode.data.slice(0, startOffset);
  let right = startNode.data.slice(startOffset);
  while (left.length <= 200) {
    const node = walker.previousNode();
    if (!inBlock(node)) break;
    left = node.data + left;
  }
  walker.currentNode = startNode;
  while (right.length <= 500 || right.length < sourceLength) {
    const node = walker.nextNode();
    if (!inBlock(node)) break;
    right += node.data;
  }

  // Ordinary EPUB line wrapping is whitespace. Preformatted lines are separate.
  if (!startNode.parentElement.closest("pre")) {
    left = left.replace(/[\r\n]/g, " ");
    right = right.replace(/[\r\n]/g, " ");
  }
  const breaks = /[\r\n\v\f\x85\u2028\u2029]/;
  left = left.split(breaks).at(-1);
  right = right.split(breaks, 1)[0];

  const text = left + right;
  const terminators = /[。！？.!?]/g;
  let start = 0;
  for (const match of left.matchAll(terminators)) start = match.index + 1;
  if (start) start = afterSentence(left, start);

  // Ignore punctuation inside the selected headword. Merge very short sentences.
  terminators.lastIndex = left.length + sourceLength;
  let end = text.length;
  for (const match of text.matchAll(terminators)) {
    const next = afterSentence(text, match.index + 1);
    if (text.slice(start, next).trim().length >= 5) {
      end = next;
      break;
    }
  }
  return text.slice(start, end).replace(/\s+/g, " ").trim();
}

function highlightRange(startNode, startOffset, length) {
	const nodesToWrap = [];
	let charsNeeded = length;
	const walker = getTreeWalker(startNode);
	let currentNode = startNode;
	let currentOffset = startOffset;
	while (charsNeeded > 0 && currentNode) {
	  const text = currentNode.textContent;
	  const endOffset = Math.min(text.length, currentOffset + charsNeeded);
	  charsNeeded -= endOffset - currentOffset;
	  if (endOffset > currentOffset) {
		nodesToWrap.push({
		  node: currentNode,
		  start: currentOffset,
		  end: endOffset,
		});
	  }
	  if (charsNeeded > 0) {
		currentNode = walker.nextNode();
		currentOffset = 0;
	  }
	}
	nodesToWrap.forEach((item) => {
	  const range = document.createRange();
	  range.setStart(item.node, item.start);
	  range.setEnd(item.node, item.end);
	  const span = document.createElement("span");
	  span.className = "lookup-highlight";
	  try {
		range.surroundContents(span);
		currentHighlightSpans.push(span);
	  } catch (e) {
		console.log("Highlight error", e);
	  }
	});
}
