const activeAnkiKeys = new Set(window.MOGAO_CONFIG.activeWords.map(comparisonKey));
const suspendedAnkiWords = new Set(window.MOGAO_CONFIG.suspendedWords ?? []);
const suspendedAnkiKeys = new Set([...suspendedAnkiWords].map(comparisonKey));
const pending = new Set();

window.configureAnkiButton = function (button, word) {
  const key = comparisonKey(word);
  const active = activeAnkiKeys.has(key);
  const suspended = !active && suspendedAnkiWords.has(word);
  button.disabled = pending.has(key) || active || (suspendedAnkiKeys.has(key) && !suspended);
  button.classList.toggle("anki-btn-suspended", suspended);
  if (suspended) {
    button.innerHTML = `<svg width="17" height="17" viewBox="0 0 24 24"
      fill="none" stroke="currentColor" stroke-width="2.8"
      stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M20.1 9a8.5 8.5 0 1 0 .4 5" />
      <path d="M21 3v6h-6" />
    </svg>`;
  } else {
    button.textContent = button.disabled ? "✓" : "+";
  }
  const label = suspended
    ? `Replace suspended card for ${word} with this sentence`
    : `Add ${word} to Anki`;
  button.setAttribute("aria-label", label);
  button.title = label;
};

async function submitCard(btn, url, fields) {
  const { word, language, pinyin, defs } = btn.dataset;
  const key = comparisonKey(word);
  if (btn.disabled || pending.has(key)) return;
  pending.add(key);
  btn.disabled = true;
  try {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Mogao-Request": "1" },
      body: JSON.stringify({
        ...fields, word, language, pinyin,
        definitions: decodeURIComponent(escape(atob(defs))),
        replace_suspended: suspendedAnkiWords.has(word),
      }),
    });
    if (!response.ok) throw new Error("Anki request failed");
    activeAnkiKeys.add(key);
    window.LocalVocabulary?.markAnki(word);
    window.markWordKnown?.(word);
  } catch (error) {
    console.error("Failed to send to Anki:", error);
    window.alert("Could not confirm the card was saved. Check Anki before retrying.");
  } finally {
    pending.delete(key);
    for (const button of document.querySelectorAll(".anki-btn")) {
      if (comparisonKey(button.dataset.word) === key) window.configureAnkiButton(button, button.dataset.word);
    }
  }
}

window.addToAnki = (btn, id) =>
  submitCard(btn, "/api/new-card", { book_id: id, sentence: currentSentence });

window.addToAnkiFromVideo = function (btn, id) {
  const { text, start, end } = JSON.parse(btn.dataset.segmentedsubs);
  return submitCard(btn, window.MOGAO_CONFIG.videoBasePath + "/api/new-card-from-video", {
    book_id: id, sentence: text.trim(), start, end,
  });
};
