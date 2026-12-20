(() => {
  const enabled = window.MOGAO_CONFIG?.ankiEnabled ?? (document.body.dataset.ankiEnabled === "true");
  if (!enabled) return;
  let words = new Set(Object.keys(window.MOGAO_CONFIG?.localKnownWords || {}));
  let localKeys = new Set([...words].map(comparisonKey));
  const ankiKeys = new Set((window.MOGAO_CONFIG?.knownWords || []).map(comparisonKey));
  let revision = window.MOGAO_CONFIG?.localKnownRevision ?? -1;
  const channel =
    typeof BroadcastChannel === "function"
      ? new BroadcastChannel("mogao-known-words")
      : null;

  function setWords(values, nextRevision, notify = false) {
    if (!Number.isSafeInteger(nextRevision) || nextRevision < revision) return false;
    if (nextRevision === revision) return true;
    revision = nextRevision;
    words = new Set(Object.keys(values));
    localKeys = new Set([...words].map(comparisonKey));
    if (window.MOGAO_CONFIG) {
      window.MOGAO_CONFIG.localKnownWords = values;
      window.MOGAO_CONFIG.localKnownRevision = revision;
    }
    document.querySelectorAll("[data-local-known-word]").forEach(updateButton);
    if (notify) {
      window.dispatchEvent(new CustomEvent("mogao:known-words-changed"));
    }
    return true;
  }

  function updateButton(button) {
    const key = comparisonKey(button.dataset.localKnownWord);
    const known = localKeys.has(key);
    button.hidden = !known && ankiKeys.has(key);
    button.textContent = known ? "Known" : "Unknown";
    button.title = known ? "Unmark as known" : "Mark as known";
    button.setAttribute("aria-label", `${button.title}: ${button.dataset.localKnownWord}`);
    button.setAttribute("aria-pressed", String(known));
  }

  function notice(parent, text) {
    document
      .querySelectorAll(".local-known-notice")
      .forEach((node) => node.remove());
    const box = document.createElement("div");
    box.className = "local-known-notice";
    box.setAttribute("role", "status");
    box.append(document.createTextNode(text + " "));
    const close = document.createElement("button");
    close.type = "button";
    close.className = "local-known-action";
    close.textContent = "×";
    close.setAttribute("aria-label", "Dismiss");
    close.addEventListener("click", () => box.remove());
    box.appendChild(close);
    parent.appendChild(box);
  }

  async function changeWord(word, known, button, parent) {
    button.disabled = true;
    document.querySelectorAll(".local-known-notice").forEach((node) => node.remove());
    try {
      const raw = known ? window.localDict?.[word] : null;
      const definition = raw?.e?.length ? {
        e: raw.e.map(({ p, d, t, s }) => ({ p: p || "", d: d || [], t, s })),
        llm: !!raw.llm,
      } : undefined;
      const response = await fetch("/api/known-words", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Mogao-Request": "1" },
        body: JSON.stringify({ word, known, definition }),
      });
      if (!response.ok) throw new Error("Could not save this word. Try again.");
      const result = await response.json();
      if (!setWords(result.words, result.revision, true)) return;
      channel?.postMessage(result);
    } catch (error) {
      notice(parent, error.message);
    } finally {
      button.disabled = false;
    }
  }

  function createButton(word) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "local-known-toggle";
    button.dataset.localKnownWord = word;
    updateButton(button);
    button.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      const parent = button.closest("dialog, #def-popup") || document.body;
      const key = comparisonKey(word);
      const saved = [...words].filter(w => comparisonKey(w) === key);
      if (saved.length > 1) {
        notice(parent, "Multiple spellings are saved. Forget individual entries on the Known Words page.");
        return;
      }
      if (saved.length && saved[0] !== word && !window.confirm(`Forget the saved spelling ${saved[0]}?`)) return;
      void changeWord(saved[0] || word, !saved.length, button, parent);
    });
    return button;
  }

  if (channel)
    channel.onmessage = (event) =>
      setWords(event.data.words, event.data.revision, true);
  window.LocalVocabulary = {
    createButton,
    setWords,
    has: (word) => localKeys.has(comparisonKey(word)),
    markAnki(word) {
      ankiKeys.add(comparisonKey(word));
      document.querySelectorAll("[data-local-known-word]").forEach(updateButton);
    },
    list: () => [...words],
    setKnown: changeWord,
  };
})();
