const video = document.getElementById("video");
const playback = window.createVideoPlayback(video, window.MOGAO_CONFIG);
const overlay = document.getElementById("subtitle-overlay");
const popup = document.getElementById("def-popup");
const popBody = document.getElementById("pop-body");
const modeToggle = document.getElementById("subtitle-mode-toggle");
const transcriptPanel = document.getElementById("transcript-panel");
const transcriptLines = document.getElementById("transcript-lines");
const progressSaveInterval = 5000;
let lastProgressSave = 0;

const controlsLayoutToggle = document.getElementById("controls-layout-toggle");
let controlsLayoutSave = Promise.resolve();
controlsLayoutToggle?.addEventListener("click", () => {
  const below = document.getElementById("player-container").classList.toggle("controls-below");
  controlsLayoutToggle.textContent = below ? "Controls: Below" : "Controls: Overlay";
  controlsLayoutToggle.setAttribute("aria-pressed", String(below));
  controlsLayoutToggle.title = below
    ? "Overlay controls on the video for a larger picture"
    : "Place controls below the picture so they never cover the video";
  const body = JSON.stringify({ controls_layout: below ? "below" : "overlay" });
  // Save in click order so rapid toggles preserve the final selection.
  controlsLayoutSave = controlsLayoutSave.then(async () => {
    const response = await fetch(`${window.MOGAO_CONFIG.videoBasePath}/api/save-controls-layout`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Mogao-Request": "1" },
      body,
      keepalive: true,
    });
    if (!response.ok) throw new Error(`${response.status} ${response.statusText}`);
  }).catch(error => console.error("Could not save controls layout", error));
});

const speedIndicator = document.getElementById("hold-speed-indicator");
const holdDelay = 250;
let speedHold = null;
let completedHoldClick = null;

for (const eventName of ["pointerdown", "touchstart"]) {
  window.addEventListener(eventName, (event) => {
    completedHoldClick = null;
    if (event.touches?.length > 1) finishSpeedHold();
  }, { capture: true, passive: true });
}

function finishSpeedHold() {
  const hold = speedHold;
  if (!hold) return;
  speedHold = null;
  clearTimeout(hold.timer);
  if (hold.active) {
    if (playback.playbackRate !== hold.previousRate) {
      playback.playbackRate = hold.previousRate;
    }
    speedIndicator.hidden = true;
  }
  if (hold.pointerId != null && video.hasPointerCapture(hold.pointerId)) {
    video.releasePointerCapture(hold.pointerId);
  }
}

function isSpeedHoldArea(clientY) {
  // Leave the bottom of the video available for the browser's native controls.
  return clientY < video.getBoundingClientRect().bottom - 64;
}

function startSpeedHold(position, identifiers) {
  const hold = {
    ...identifiers,
    x: position.clientX,
    y: position.clientY,
    active: false,
    timer: null,
  };
  speedHold = hold;
  hold.timer = setTimeout(() => {
    if (speedHold !== hold || video.paused || video.ended) return;
    subtitlePlayback.restoreRate();
    hold.previousRate = playback.playbackRate;
    hold.active = true;
    if (playback.playbackRate !== 2) playback.playbackRate = 2;
    speedIndicator.hidden = false;
  }, holdDelay);
}

function moveSpeedHold(position) {
  if (speedHold.active) return;
  if (Math.hypot(position.clientX - speedHold.x, position.clientY - speedHold.y) > 12) {
    finishSpeedHold();
  }
}

video.addEventListener("pointerdown", (event) => {
  if (event.pointerType === "touch") return;
  if (speedHold) {
    finishSpeedHold();
    return;
  }
  if (!event.isPrimary || event.button !== 0 || video.paused || video.ended) return;
  if (!isSpeedHoldArea(event.clientY)) return;

  event.preventDefault();
  video.setPointerCapture(event.pointerId);
  startSpeedHold(event, { pointerId: event.pointerId });
});

window.addEventListener("pointermove", (event) => {
  if (!speedHold || event.pointerId !== speedHold.pointerId) return;
  moveSpeedHold(event);
});

for (const eventName of ["pointerup", "pointercancel", "lostpointercapture"]) {
  window.addEventListener(eventName, (event) => {
    if (event.pointerId !== speedHold?.pointerId) return;
    if (eventName === "pointerup" && speedHold.active) {
      completedHoldClick = {
        pointerId: event.pointerId,
        x: event.clientX,
        y: event.clientY,
      };
    }
    finishSpeedHold();
  });
}

video.addEventListener("touchstart", (event) => {
  if (event.touches.length !== 1) {
    finishSpeedHold();
    return;
  }
  if (video.paused || video.ended) return;
  const touch = event.touches[0];
  if (!isSpeedHoldArea(touch.clientY)) return;

  finishSpeedHold();
  startSpeedHold(touch, { touchId: touch.identifier });
}, { passive: true });

window.addEventListener("touchmove", (event) => {
  if (speedHold?.touchId == null) return;
  if (event.touches.length !== 1) {
    finishSpeedHold();
    return;
  }
  const touch = Array.from(event.touches).find(
    (touch) => touch.identifier === speedHold.touchId,
  );
  if (!touch) return;
  moveSpeedHold(touch);
}, { passive: true });

window.addEventListener("touchend", (event) => {
  if (speedHold?.touchId == null) return;
  const released = Array.from(event.changedTouches).find(
    (touch) => touch.identifier === speedHold.touchId,
  );
  if (!released) return;
  if (speedHold.active) {
    if (event.cancelable) {
      event.preventDefault();
    } else {
      completedHoldClick = { x: released.clientX, y: released.clientY };
    }
  }
  finishSpeedHold();
}, { passive: false });

window.addEventListener("touchcancel", (event) => {
  if (speedHold?.touchId == null) return;
  if (Array.from(event.changedTouches).some(
    (touch) => touch.identifier === speedHold.touchId,
  )) finishSpeedHold();
});

video.addEventListener("click", (event) => {
  const hold = completedHoldClick;
  completedHoldClick = null;
  if (
    hold && event.detail > 0 &&
    (hold.pointerId == null || event.pointerId == null || event.pointerId === hold.pointerId) &&
    Math.hypot(event.clientX - hold.x, event.clientY - hold.y) <= 12
  ) {
    event.preventDefault();
    event.stopImmediatePropagation();
  }
}, true);
video.addEventListener("contextmenu", (event) => {
  if (speedHold) {
    event.preventDefault();
  }
});
video.addEventListener("selectstart", (event) => event.preventDefault());
for (const eventName of ["pause", "ended", "emptied"]) {
  video.addEventListener(eventName, () => {
    if (eventName === "pause" && playback.wanted) return;
    finishSpeedHold();
  });
}
window.addEventListener("blur", finishSpeedHold);
window.addEventListener("pagehide", finishSpeedHold);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) finishSpeedHold();
});
document.addEventListener("fullscreenchange", finishSpeedHold);
video.addEventListener("webkitbeginfullscreen", finishSpeedHold);
video.addEventListener("webkitendfullscreen", finishSpeedHold);

function saveVideoProgress(keepalive = false) {
  if (!playback.initialized) return;
  const secondsSinceStart = playback.currentTime;
  if (!Number.isFinite(secondsSinceStart)) return;

  lastProgressSave = Date.now();
  return fetch(`${window.MOGAO_CONFIG.videoBasePath}/api/save-progress`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Mogao-Request": "1" },
    body: JSON.stringify({
      video_id: window.MOGAO_CONFIG.videoId,
      seconds_since_start: secondsSinceStart,
    }),
    keepalive,
  }).catch((error) => console.error("Failed to save video progress:", error));
}

// Save progress only after the controller restores the initial position.
playback.ready.then(() => saveVideoProgress()).catch(() => {});

video.addEventListener("timeupdate", () => {
  if (Date.now() - lastProgressSave >= progressSaveInterval) {
    saveVideoProgress();
  }
});
video.addEventListener("pause", () => saveVideoProgress());
video.addEventListener("seeked", () => saveVideoProgress());
window.addEventListener("pagehide", () => saveVideoProgress(true));

let segmentedSubs = [];
let currentHighlightSpans = [];
let currentSentence = "";
let selectedSubIndex = -1;
let activeLookupRoot = overlay;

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
    button.dataset.segmentedsubs = JSON.stringify(
      segmentedSubs[selectedSubIndex] ?? {
        text: currentSentence,
        start: playback.currentTime,
        end: playback.currentTime,
      },
    );
    window.configureAnkiButton(button, item.word);
    button.addEventListener("click", () => {
      window.addToAnkiFromVideo(button, window.MOGAO_CONFIG.videoId);
    });
    return button;
  },
});

function timeToSeconds(t) {
  const [h, m, s] = t.replace(",", ".").split(":");
  return +h * 3600 + +m * 60 + +s;
}

function parseSRT(text) {
  return text
    .replace(/\r\n?/g, "\n")
    .trim()
    .split(/\n\s*\n/)
    .map((block) => {
      const lines = block.split("\n");
      if (lines.length < 3 || !lines[1].includes(" --> ")) return null;
      const [start, end] = lines[1].split(" --> ").map(timeToSeconds);
      const text = lines
        .slice(2)
        .join("\n")
        .replace(/<[^>]+>/g, "");
      return { start, end, text };
    })
    .filter((cue) => cue && Number.isFinite(cue.start) && Number.isFinite(cue.end) &&
      cue.start >= 0 && cue.end > cue.start)
    .sort((a, b) => a.start - b.start);
}

function renderSubtitle(sub) {
  overlay.innerHTML = "";
  const span = document.createElement("span");
  span.className = "subtitle-text";
  // Setting innerText renders cue newlines as <br> lookup boundaries.
  span.innerText = sub.text;
  overlay.appendChild(span);
}

function formatTimestamp(seconds) {
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const secs = Math.floor(seconds % 60);
  return hours > 0
    ? `${hours}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`
    : `${minutes}:${String(secs).padStart(2, "0")}`;
}

function renderTranscript() {
  if (!transcriptLines) return;
  transcriptLines.innerHTML = "";
  segmentedSubs.forEach((sub, index) => {
    const line = document.createElement("div");
    line.className = "transcript-line";
    line.dataset.subIndex = index;

    const time = document.createElement("button");
    time.type = "button";
    time.className = "transcript-time";
    time.textContent = formatTimestamp(sub.start);
    time.setAttribute("aria-label", `Seek to ${time.textContent}`);

    const text = document.createElement("span");
    text.className = "transcript-text";
    text.dataset.lookupRoot = "";
    text.innerText = sub.text;

    line.append(time, text);
    transcriptLines.appendChild(line);
  });
}

function scrollTranscriptLineIntoPosition(
  line,
  behavior = "smooth",
  visibleBottomOverride,
) {
  if (!line || !transcriptLines || transcriptPanel.hidden) return;

  const linesRect = transcriptLines.getBoundingClientRect();
  const visibleBottom =
    visibleBottomOverride ??
    (popup.classList.contains("visible")
      ? window.innerHeight - popup.offsetHeight
      : linesRect.bottom);
  const visibleHeight = Math.max(0, visibleBottom - linesRect.top);
  const targetTop = linesRect.top + visibleHeight * 0.45;
  const lineTop = line.getBoundingClientRect().top;
  const scrollDistance = lineTop - targetTop;

  if (behavior === "instant") {
    transcriptLines.scrollTop += scrollDistance;
  } else {
    transcriptLines.scrollBy({ top: scrollDistance, behavior });
  }
}

function updateActiveTranscriptLine(idx) {
  if (!transcriptLines) return;
  const previousLine = transcriptLines.querySelector(".transcript-line.active");
  previousLine?.classList.remove("active");
  previousLine?.removeAttribute("aria-current");
  if (idx === -1) return;
  const activeLine = transcriptLines.querySelector(`[data-sub-index="${idx}"]`);
  activeLine?.classList.add("active");
  activeLine?.setAttribute("aria-current", "true");
  scrollTranscriptLineIntoPosition(activeLine);
}

let lastSubIndex = -1;
const subtitlePlayback = window.createSubtitlePlayback(playback, video, () => speedHold?.active);
const gapButton = document.getElementById("subtitle-gap-mode");
const gapMenu = document.getElementById("subtitle-gap-menu");
const gapContainer = document.getElementById("subtitle-gap-container");

function closeGapMenu() {
  if (!gapMenu) return;
  gapMenu.hidden = true;
  gapButton.setAttribute("aria-expanded", "false");
}

gapButton?.addEventListener("click", () => {
  gapMenu.hidden = !gapMenu.hidden;
  gapButton.setAttribute("aria-expanded", String(!gapMenu.hidden));
  if (!gapMenu.hidden) gapMenu.querySelector('[aria-pressed="true"]').focus();
});
gapMenu?.addEventListener("click", (event) => {
  const choice = event.target.closest("[data-gap-mode]");
  if (!choice) return;
  gapButton.value = choice.dataset.gapMode;
  gapButton.textContent = `Gaps: ${{ normal: "Normal", fast: "3×", skip: "Skip" }[gapButton.value]}`;
  gapMenu.querySelectorAll("button").forEach((button) => {
    button.setAttribute("aria-pressed", String(button === choice));
  });
  gapButton.dispatchEvent(new Event("change"));
  closeGapMenu();
  gapButton.focus();
});
document.addEventListener("click", (event) => {
  if (!gapContainer?.contains(event.target)) closeGapMenu();
});
gapContainer?.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    closeGapMenu();
    gapButton.focus();
  }
});
let pinnedSubtitleIndex = -1;

function updateSubtitle() {
  const t = playback.currentTime;
  const idx = pinnedSubtitleIndex !== -1 ? pinnedSubtitleIndex :
    segmentedSubs.findIndex((s) => t >= s.start && t <= s.end);
  if (idx === lastSubIndex) return;
  lastSubIndex = idx;
  idx === -1 ? (overlay.innerHTML = "") : renderSubtitle(segmentedSubs[idx]);
  updateActiveTranscriptLine(idx);
}

function tick() {
  pinnedSubtitleIndex = subtitlePlayback.tick();
  updateSubtitle();
  requestAnimationFrame(tick);
}
requestAnimationFrame(tick);
video.addEventListener("seeking", updateSubtitle);
video.addEventListener("seeked", updateSubtitle);
video.addEventListener("play", updateSubtitle);

const scriptToggle = document.getElementById("subtitle-script-toggle");
const { tracks, videoBasePath } = window.MOGAO_CONFIG;
let activeScript = window.MOGAO_CONFIG.activeScript;
const scriptNames = { simplified: "Simplified", traditional: "Traditional" };
const otherScript = () => activeScript === "simplified" ? "traditional" : "simplified";

function setSwitch(button, current, other) {
  button.textContent = current;
  button.disabled = !other;
  button.setAttribute("aria-label", other ? `${current}. Switch to ${other}` : current);
}

function showScript() {
  setSwitch(scriptToggle, scriptNames[activeScript],
    tracks[otherScript()] && scriptNames[otherScript()]);
}

const trackLoads = new Map();
let activeTrack = null;

async function preloadTrack(script) {
  const key = tracks[script];
  const track = { words: {} };
  loadGeneratedDictionary(`${videoBasePath}/api/video-dict/${key}`, words => {
    track.words = words;
    // A late response or refresh must never change the other script's lookup.
    if (track === activeTrack) replaceGeneratedDictionaryWords(words);
  }).catch(error => console.warn(`Could not load ${script} dictionary`, error));

  const response = await fetch(`${videoBasePath}/${key}/subtitles`);
  if (!response.ok) throw new Error(`Subtitle fetch failed: ${response.status}`);
  track.cues = parseSRT(await response.text());
  return track;
}

function getTrack(script) {
  if (!trackLoads.has(script)) {
    const pending = preloadTrack(script).catch(error => {
      trackLoads.delete(script); // Retry a failed preload on the next selection.
      console.error(`Could not load ${script} track`, error);
      return null;
    });
    trackLoads.set(script, pending);
  }
  return trackLoads.get(script);
}

async function loadTrack(script) {
  scriptToggle.disabled = true;
  const track = await getTrack(script);
  if (!track) {
    showScript();
    alert(`Could not load ${scriptNames[script]} subtitles.`);
    return;
  }

  // Commit cues and lookup together, without yielding between them.
  closePopup();
  activeLookupRoot = overlay;
  activeTrack = track;
  const language = window.MOGAO_CONFIG.trackLanguages[script];
  overlay.lang = language;
  transcriptLines.lang = language;
  replaceGeneratedDictionaryWords(track.words);
  segmentedSubs = track.cues;
  pinnedSubtitleIndex = -1;
  selectedSubIndex = -1;
  subtitlePlayback.setCues(segmentedSubs);
  renderTranscript();
  lastSubIndex = null;
  updateSubtitle();
  if (script !== activeScript) {
    activeScript = script;
    saveSubtitleSetting("script", script);
  }
  showScript();
}

if (activeScript) {
  // Don't hold up subtitle display while the large base dictionary loads.
  loadDictionary().then(() => {
    if (activeTrack) replaceGeneratedDictionaryWords(activeTrack.words);
  }).catch(() => {});
  setTranscriptMode(!transcriptPanel.hidden);
  showScript();
  void loadTrack(activeScript);
  if (tracks[otherScript()]) void getTrack(otherScript());
  scriptToggle.addEventListener("click", () => void loadTrack(otherScript()));
}

function closePopup() {
  dictionaryPopupRenderer.reset();
  resetUI({ keepSpacer: false });
  overlay.classList.remove("popup-open");
  const transcriptWasPopupOpen =
    transcriptPanel?.classList.contains("popup-open");
  transcriptPanel?.classList.remove("popup-open");
  const activeLine = transcriptLines?.querySelector(".transcript-line.active");
  if (transcriptWasPopupOpen) {
    scrollTranscriptLineIntoPosition(activeLine, "instant", window.innerHeight);
  }
}

function resetUI({ keepSpacer } = {}) {
  if (!keepSpacer) {
    popup.classList.remove("visible");
  }
  currentHighlightSpans.forEach((span) => {
    const parent = span.parentNode;
    if (parent) {
      while (span.firstChild) parent.insertBefore(span.firstChild, span);
      parent.removeChild(span);
    }
  });
  currentHighlightSpans = [];
  if (!keepSpacer) activeLookupRoot.normalize();
}

document.getElementById("close-popup").addEventListener("click", closePopup);

function setTranscriptMode(enabled) {
  if (!transcriptPanel || !modeToggle) return;
  closePopup();
  transcriptPanel.hidden = !enabled;
  overlay.hidden = enabled;
  setSwitch(modeToggle, enabled ? "Transcript" : "Subtitles", enabled ? "Subtitles" : "Transcript");
  if (enabled) updateActiveTranscriptLine(lastSubIndex);
}

let subtitleSettingSave = Promise.resolve();
modeToggle?.addEventListener("click", () => {
  const enabled = transcriptPanel.hidden;
  setTranscriptMode(enabled);
  saveSubtitleSetting("mode", enabled ? "transcript" : "subtitles");
});

function saveSubtitleSetting(setting, value) {
  // Save in click order so a slower request cannot overwrite the latest choice.
  subtitleSettingSave = subtitleSettingSave.then(async () => {
    const response = await fetch(
      `${window.MOGAO_CONFIG.videoBasePath}/api/save-subtitle-${setting}`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Mogao-Request": "1",
        },
        body: JSON.stringify({ [`subtitle_${setting}`]: value }),
        keepalive: true,
      },
    );
    if (!response.ok) {
      throw new Error(`${response.status} ${response.statusText}`);
    }
  }).catch((error) => console.error("Could not save subtitle setting", error));
}

const subtitleMenu = document.getElementById("subtitle-menu-container");
const subtitleActions = document.querySelectorAll("[data-upload], [data-remove]");
const retrySubtitles = document.getElementById("retry-subtitles");
const dismissSubtitleRetry = document.getElementById("dismiss-subtitle-retry");
const subInput = document.getElementById("sub-input");

function setSubtitleActionsDisabled(disabled) {
  for (const control of [subInput, retrySubtitles, dismissSubtitleRetry, ...subtitleActions]) {
    if (control) control.disabled = disabled;
  }
}

async function submitSubtitleRequest(path, body) {
  const response = await fetch(
    `${videoBasePath}/${path}`,
    { method: "POST", headers: { "X-Mogao-Request": "1" }, body },
  );
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    throw new Error(
      typeof data?.detail === "string"
        ? data.detail
        : `Server error: ${response.status}`,
    );
  }
}

function submitSubtitleChange(action, script, body) {
  const query = script ? `?script=${script}` : "";
  return submitSubtitleRequest(`${action}-subtitles/${window.MOGAO_CONFIG.videoId}${query}`, body);
}

retrySubtitles?.addEventListener("click", async () => {
  const label = retrySubtitles.textContent;
  setSubtitleActionsDisabled(true);
  retrySubtitles.textContent = "Retrying…";
  try {
    await submitSubtitleChange("retry");
    if (playback.initialized) {
      playback.pause();
      await saveVideoProgress();
    }
    location.reload();
  } catch (error) {
    document.getElementById("subtitle-warning").textContent = error.message;
    retrySubtitles.textContent = label;
    setSubtitleActionsDisabled(false);
  }
});

dismissSubtitleRetry?.addEventListener("click", async () => {
  setSubtitleActionsDisabled(true);
  try {
    await submitSubtitleRequest(`dismiss-subtitle-retry/${window.MOGAO_CONFIG.videoId}`);
    document.getElementById("subtitle-recovery")?.remove();
    const toggle = document.getElementById("subtitle-menu-toggle");
    toggle?.classList.remove("has-warning");
    toggle?.setAttribute("aria-label", "Subtitle options");
  } catch (error) {
    document.getElementById("subtitle-warning").textContent = error.message;
  } finally {
    setSubtitleActionsDisabled(false);
  }
});

document.addEventListener("click", (event) => {
  if (subtitleMenu && !subtitleMenu.contains(event.target)) {
    subtitleMenu.open = false;
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && subtitleMenu?.open) {
    subtitleMenu.open = false;
    document.getElementById("subtitle-menu-toggle").focus();
  }
});

for (const action of subtitleActions) {
  action.addEventListener("click", async () => {
    subtitleMenu.open = false;
    if (action.dataset.upload) {
      subInput.dataset.script = action.dataset.upload;
      subInput.click();
      return;
    }
    const script = action.dataset.remove;
    if (!confirm(`Remove ${scriptNames[script]} subtitles from this video?`)) return;
    setSubtitleActionsDisabled(true);
    try {
      await submitSubtitleChange("remove", script);
      location.reload();
    } catch (error) {
      setSubtitleActionsDisabled(false);
      alert(`Could not remove subtitles: ${error.message}`);
    }
  });
}

transcriptLines?.addEventListener("click", (e) => {
  const time = e.target.closest(".transcript-time");
  if (!time) return;
  const line = time.closest(".transcript-line");
  playback.currentTime = segmentedSubs[Number(line.dataset.subIndex)].start;
  playback.play();
});

function lookupSubtitle(e) {
  const subtitleText = e.target.closest(".subtitle-text, .transcript-text");
  if (!subtitleText || !localDict) return;
  playback.pause();
  const transcriptLine = subtitleText.closest(".transcript-line");
  selectedSubIndex = transcriptLine
    ? Number(transcriptLine.dataset.subIndex)
    : lastSubIndex;
  activeLookupRoot = subtitleText.closest("[data-lookup-root]") || overlay;

  const lookup = lookupAtPoint(activeLookupRoot, e.clientX, e.clientY);
  if (!lookup) {
    closePopup();
    return;
  }

  const { startNode, startOffset, results } = lookup;
  currentSentence = getSentence(startNode, startOffset, results[0]?.sourceLength);
  resetUI({ keepSpacer: true });
  dictionaryPopupRenderer.start("Searching...");
  popup.classList.add("visible");
  overlay.classList.add("popup-open");
  transcriptPanel?.classList.add("popup-open");
  scrollTranscriptLineIntoPosition(transcriptLine, "auto");

  if (results.length > 0) {
    highlightRange(startNode, startOffset, results[0].sourceLength);
  }
  dictionaryPopupRenderer.show(results, overlay.lang);
}

overlay.addEventListener("click", lookupSubtitle);
transcriptLines?.addEventListener("click", lookupSubtitle);

document.addEventListener("click", (e) => {
  // A second tap can remove the original highlight span before bubbling here.
  const path = e.composedPath();
  if (!path.includes(popup) && !path.includes(overlay) && !path.includes(transcriptLines)) {
    closePopup();
  }
});

subInput.addEventListener("change", async () => {
  const file = subInput.files[0];
  if (!file) return;
  setSubtitleActionsDisabled(true);
  const form = new FormData();
  form.append("file", file);
  try {
    await submitSubtitleChange("upload", subInput.dataset.script, form);
    location.reload();
  } catch (error) {
    setSubtitleActionsDisabled(false);
    alert(`Could not upload subtitles: ${error.message}`);
  } finally {
    subInput.value = "";
  }
});
