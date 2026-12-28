document.addEventListener("DOMContentLoaded", () => {
  const grid = document.querySelector("[data-sort-grid]");
  const selector = document.querySelector("[data-sort-selector]");
  if (!grid || !selector) return;

  const cards = Array.from(grid.querySelectorAll("[data-sort-card]"));
  const saveUrl = grid.dataset.sortSaveUrl;
  const progressUrl = grid.dataset.progressUrl;
  const progressTimeField = grid.dataset.progressTimeField;

  const sortCards = () => {
    const option = selector.selectedOptions[0];
    if (!option) return;

    const { field, fallbackField, kind, direction } = option.dataset;
    if (!field) return;
    const directionMultiplier = direction === "desc" ? -1 : 1;

    const coverageRank = (card) => {
      const primary = card.dataset[field] ?? "";
      if (primary !== "") return { tier: 0, value: Number(primary) };
      const fallback = fallbackField ? (card.dataset[fallbackField] ?? "") : "";
      if (fallback !== "") return { tier: 1, value: Number(fallback) };
      return { tier: 2, value: 0 };
    };

    cards.sort((leftCard, rightCard) => {
      if (field.startsWith("coverage")) {
        const leftRank = coverageRank(leftCard);
        const rightRank = coverageRank(rightCard);
        if (leftRank.tier !== rightRank.tier) {
          return leftRank.tier - rightRank.tier;
        }
        if (leftRank.tier === 2) return 0;
        return (leftRank.value - rightRank.value) * directionMultiplier;
      }

      const left = leftCard.dataset[field] ?? "";
      const right = rightCard.dataset[field] ?? "";

      if (kind === "number") {
        return (Number(left) - Number(right)) * directionMultiplier;
      }

      return left.localeCompare(right) * directionMultiplier;
    });

    if (cards.some((card, index) => card !== grid.children[index])) {
      cards.forEach((card) => grid.appendChild(card));
    }
  };

  sortCards();
  grid.addEventListener("coverage:updated", sortCards);
  grid.classList.remove("sort-pending");

  const refreshProgress = async () => {
    if (!progressUrl) return;
    try {
      const response = await fetch(progressUrl, { cache: "no-store" });
      if (!response.ok) return;
      const progressById = await response.json();
      if (!progressById || typeof progressById !== "object") return;

      let shouldResort = false;
      cards.forEach((card) => {
        const itemId = card.dataset.itemId;
        const entry = itemId ? progressById[itemId] : null;
        if (!entry || typeof entry !== "object") return;

        card.dataset.coveragePosition = JSON.stringify(entry.coverage_position ?? null);
        const percentage = Number(entry.progress_percentage);
        if (Number.isFinite(percentage)) {
          const clamped = Math.max(0, Math.min(100, Math.round(percentage)));
          const progressEl = card.querySelector(".item-progress");
          const fillEl = card.querySelector(".item-progress-fill");
          const labelEl = card.querySelector(".item-progress-label");
          if (progressEl) progressEl.setAttribute("aria-valuenow", String(clamped));
          if (fillEl) fillEl.style.width = `${clamped}%`;
          if (labelEl) labelEl.textContent = `${clamped}%`;
        }

        if (progressTimeField && entry.last_time != null) {
          const nextTime = String(entry.last_time);
          if (card.dataset[progressTimeField] !== nextTime) {
            card.dataset[progressTimeField] = nextTime;
            shouldResort = true;
          }
        }
      });

      if (shouldResort) {
        sortCards();
      }
    } catch (error) {
      console.error("Could not refresh progress", error);
    }
  };

  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      refreshProgress();
    }
  });

  selector.addEventListener("change", async () => {
    sortCards();
    if (!saveUrl) return;

    try {
      const response = await fetch(saveUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Mogao-Request": "1",
        },
        body: JSON.stringify({ sort_order: selector.value }),
      });
      if (!response.ok) {
        throw new Error(`${response.status} ${response.statusText}`);
      }
    } catch (error) {
      console.error("Could not save sort order", error);
    }
  });
});

document.addEventListener("submit", async (event) => {
  const form = event.target.closest("form[data-mogao-form]");
  if (!form || event.defaultPrevented) return;

  event.preventDefault();
  const submitter = event.submitter;
  if (submitter) submitter.disabled = true;

  try {
    const response = await fetch(form.action, {
      method: form.method,
      headers: { "X-Mogao-Request": "1" },
      body: new FormData(form),
    });
    if (!response.ok) {
      let detail = `Request failed (${response.status})`;
      try {
        const payload = await response.json();
        if (typeof payload?.detail === "string" && payload.detail) {
          detail = payload.detail;
        }
      } catch {
        // Ignore non-JSON error responses.
      }
      throw new Error(detail);
    }
    window.location.reload();
  } catch (error) {
    alert(error.message);
    if (form.querySelector('input[type="file"]')) form.reset();
    if (submitter) submitter.disabled = false;
  }
});

document.querySelectorAll("[data-library-switcher]").forEach((switcher) => {
  const trigger = switcher.querySelector("[data-library-switcher-trigger]");
  const menu = switcher.querySelector("[data-library-switcher-menu]");

  if (!trigger || !menu) return;

  const setOpen = (open) => {
    trigger.setAttribute("aria-expanded", String(open));
    menu.hidden = !open;
  };

  trigger.addEventListener("click", () => {
    setOpen(trigger.getAttribute("aria-expanded") !== "true");
  });

  trigger.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowDown") return;

    event.preventDefault();
    setOpen(true);
    menu.querySelector("a")?.focus();
  });

  switcher.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;

    setOpen(false);
    trigger.focus();
  });

  document.addEventListener("click", (event) => {
    if (!switcher.contains(event.target)) setOpen(false);
  });
});
