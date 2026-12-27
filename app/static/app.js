"use strict";

const BAR_FADE_MS = 300; // matches the bars' transition-opacity duration-300
const SEARCH_BAR_HOLD_MS = 2000; // no tally to read, results table is right below
const DL_BAR_HOLD_MS = 6000; // long enough to read the done/skipped/failed tally
const FINISH_RETRY_MS = 3000; // retry fetching a finished search's result after a network blip

const state = {
  results: new Map(), // work_id -> Work
  order: [], // work_ids in server-returned order
  selected: new Set(), // checked work_ids
  statuses: new Map(), // work_id -> {status, message} (survives re-sorts)
  downloaded: new Map(), // work_id -> formats already in the library
  sort: { key: null, dir: "desc" }, // local results sort
  resultsFilter: "", // free-text filter over the current search results
  searchType: "author",
  lastQuery: "",
  category: "", // download folder name; differs from lastQuery for pasted links
  openPanel: null, // "filters" | "guide" | null
  library: { categories: [], loaded: false },
  activeTab: "search",
  queue: new Map(), // item_id -> story in the download queue, as the server describes it
  run: { total: 0, done: 0, skipped: 0, error: 0 }, // tally since the queue was last empty
  pause: null, // {until, give_up_at} while AO3 isn't answering
  boot: null, // the server's id for this start, to notice a restart
  openBatches: new Set(), // batches unfolded in the queue tab
  downloading: false, // whether the download bar considers the queue busy
  dlBarDismissed: false, // closed by the user; stays so until the queue has been empty
  enqueuing: false, // a download request is on its way
  lastLogTs: "", // newest server log line shown, so a reconnect doesn't repeat any
  searchId: null, // id of this tab's running search job, echoed on its SSE events
  searchMax: 0, // that search's max_results, for the bar's final fraction
  staleSearches: new Set(), // ids this tab abandoned — their late events are dropped
  // Tag picker: the AO3 lookup it shows (and the one in flight), and the user's picks.
  picker: {
    lookupId: null, lookup: null, term: "", error: null, note: null, startedAt: 0,
    selected: new Set(), type: "all", keywordQuery: null,
  },
  lastStop: null, // how the last stopped tag search opened the picker, to reopen it
};

const $ = (id) => document.getElementById(id);

// ---------------------------------------------------------------- Tabs

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

function switchTab(name) {
  state.activeTab = name;
  $("tab-search").classList.toggle("hidden", name !== "search");
  $("tab-queue").classList.toggle("hidden", name !== "queue");
  $("tab-library").classList.toggle("hidden", name !== "library");
  document.querySelectorAll(".tab-btn").forEach((b) => {
    const active = b.dataset.tab === name;
    b.classList.toggle("border-indigo-500", active);
    b.classList.toggle("text-white", active);
    b.classList.toggle("border-transparent", !active);
    b.classList.toggle("text-slate-400", !active);
  });
  if (name === "library") loadLibrary();
  if (name === "queue") refreshQueue();
}

// ---------------------------------------------------------------- User menu

(() => {
  const btn = $("user-menu-btn");
  const menu = $("user-menu");
  if (!btn || !menu) return;
  const close = () => {
    menu.classList.add("hidden");
    btn.setAttribute("aria-expanded", "false");
  };
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = !menu.classList.toggle("hidden");
    btn.setAttribute("aria-expanded", String(open));
  });
  document.addEventListener("click", (e) => {
    if (!menu.contains(e.target) && !btn.contains(e.target)) close();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") close();
  });
})();

// ---------------------------------------------------------------- SSE

const es = new EventSource("/api/events");

es.addEventListener("snapshot", (e) => {
  hideBanner();
  const snap = JSON.parse(e.data);
  for (const entry of snap.log || []) if (entry.ts > state.lastLogTs) showServerLog(entry);
  applyQueueSnapshot(snap);
  // A reconnect may have swallowed our jobs' search_done — ask directly.
  if (state.searchId) finishSearch(state.searchId);
  if (state.picker.lookupId) finishTagLookup(state.picker.lookupId);
});

es.addEventListener("log", (e) => showServerLog(JSON.parse(e.data)));

function showServerLog(d) {
  if (d.ts > state.lastLogTs) state.lastLogTs = d.ts;
  if (d.search_id && state.staleSearches.has(d.search_id)) return;
  appendLog(d);
  // AO3 retry warnings of the picker's lookup show in the picker too — the log is behind it.
  if (d.search_id && d.search_id === state.picker.lookupId && d.level === "warning") {
    state.picker.note = d.message;
    renderPicker();
  }
}

es.addEventListener("queue", (e) => applyQueueChange(JSON.parse(e.data)));

es.addEventListener("search_progress", (e) => {
  const d = JSON.parse(e.data);
  // Only this tab's current search drives the bar — not another tab's, nor an abandoned one.
  if (d.search_id === state.searchId) updateSearchProgress(d);
});

es.addEventListener("search_done", (e) => {
  const d = JSON.parse(e.data);
  if (d.search_id === state.searchId) finishSearch(d.search_id);
  else if (d.search_id === state.picker.lookupId) finishTagLookup(d.search_id);
});

es.onerror = () => {
  // A 401 closes the stream permanently rather than retrying, so a signed-out
  // session would otherwise sit behind the reconnect banner forever.
  if (es.readyState === EventSource.CLOSED) {
    window.location = "/login?ok=session_expired";
    return;
  }
  showBanner();
};
es.onopen = () => hideBanner();

function showBanner() {
  $("connection-banner").classList.remove("hidden");
}
function hideBanner() {
  $("connection-banner").classList.add("hidden");
}

// ---------------------------------------------------------------- Log window

const MAX_LOG_ENTRIES = 500;
const LOG_COLORS = { info: "text-slate-400", warning: "text-amber-400", error: "text-red-400" };

function appendLog({ level, message, ts }) {
  const log = $("log");
  const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
  const line = document.createElement("div");
  line.className = LOG_COLORS[level] || "text-slate-400";
  const time = ts ? new Date(ts).toLocaleTimeString() : new Date().toLocaleTimeString();
  line.textContent = `[${time}] ${message}`;
  log.appendChild(line);
  while (log.children.length > MAX_LOG_ENTRIES) log.removeChild(log.firstChild);
  if (atBottom) log.scrollTop = log.scrollHeight;
}

$("clear-log").addEventListener("click", () => ($("log").innerHTML = ""));

// ---------------------------------------------------------------- Search

document.querySelectorAll(".type-btn").forEach((btn) => {
  btn.addEventListener("click", () => setSearchType(btn.dataset.type));
});

function setSearchType(type) {
  state.searchType = type;
  document.querySelectorAll(".type-btn").forEach((b) => {
    const active = b.dataset.type === type;
    b.classList.toggle("bg-indigo-600", active);
    b.classList.toggle("text-white", active);
    b.classList.toggle("bg-slate-800", !active);
    b.classList.toggle("text-slate-300", !active);
  });
  updateQueryHint();
}

// Fill in a query and search — used by the tag picker and a stopped tag search.
function searchFor(query, type) {
  $("query").value = query;
  setSearchType(type);
  startSearch();
}

// Keywords syntax typed in Tag mode: OR/AND/NOT, quotes, a leading minus, a wildcard.
const KEYWORD_SYNTAX = /(^|\s)(OR|AND|NOT)(\s|$)|"|(^|\s)-\S|\*/;

// Tag mode reads commas as "all of these" and has no operators; say which,
// as you type, so a comma isn't mistaken for "or".
function updateQueryHint() {
  const hint = $("query-hint");
  const query = $("query").value.trim();
  hint.innerHTML = "";
  if (state.searchType === "tag" && !isWorkLink(query)) {
    if (KEYWORD_SYNTAX.test(query)) {
      hint.append("Operators like OR and AND only work in Keywords — in Tag / Fandom, commas separate tags and works must have all of them. ");
      hint.appendChild(textButton("Switch to Keywords", () => setSearchType("keyword")));
    } else {
      const tags = splitTags(query);
      if (tags.length > 1) hint.textContent = `Works tagged with all of: ${tags.join(" + ")}`;
    }
  }
  hint.classList.toggle("hidden", !hint.textContent);
}

$("query").addEventListener("input", updateQueryHint);

// ---------------------------------------------------------------- Filters & guide panels

const WORK_LINK = /(?:archiveofourown\.org|ao3\.org)?\/?works\/(\d+)/i;

function isWorkLink(query) {
  const q = query.trim();
  return WORK_LINK.test(q) || (/^\d+$/.test(q) && q.length >= 5);
}

function togglePanel(name) {
  state.openPanel = state.openPanel === name ? null : name;
  for (const [panel, btn] of [
    ["filters", "toggle-filters"],
    ["guide", "toggle-guide"],
  ]) {
    const open = state.openPanel === panel;
    $(panel === "filters" ? "filters-panel" : "guide-panel").classList.toggle("hidden", !open);
    $(btn).setAttribute("aria-expanded", String(open));
  }
  paintFilterChip();
}

$("toggle-filters").addEventListener("click", () => togglePanel("filters"));
$("toggle-guide").addEventListener("click", () => togglePanel("guide"));

function readFilters() {
  const wordsMin = parseInt($("filter-words-min").value, 10);
  const wordsMax = parseInt($("filter-words-max").value, 10);
  const excludeTags = $("filter-exclude").value
    .split(",")
    .map((t) => t.trim())
    .filter(Boolean);
  return {
    complete_only: $("filter-complete").checked,
    words_from: Number.isFinite(wordsMin) ? wordsMin : null,
    words_to: Number.isFinite(wordsMax) ? wordsMax : null,
    exclude_tags: excludeTags,
  };
}

function activeFilterCount() {
  const f = readFilters();
  return (
    (f.complete_only ? 1 : 0) +
    (f.words_from !== null ? 1 : 0) +
    (f.words_to !== null ? 1 : 0) +
    (f.exclude_tags.length ? 1 : 0)
  );
}

const CHIP_IDLE = ["bg-slate-800/60", "border-slate-700/50", "text-slate-300"];
const CHIP_ACTIVE = ["bg-indigo-600/20", "border-indigo-500/40", "text-indigo-300"];

function paintFilterChip() {
  const count = activeFilterCount();
  const chip = $("toggle-filters");
  chip.classList.remove(...CHIP_IDLE, ...CHIP_ACTIVE);
  chip.classList.add(...(count ? CHIP_ACTIVE : CHIP_IDLE));
  const badge = $("filters-count");
  badge.textContent = count;
  badge.classList.toggle("hidden", count === 0);
}

["filter-complete", "filter-words-min", "filter-words-max", "filter-exclude"].forEach((id) => {
  $(id).addEventListener("input", paintFilterChip);
  $(id).addEventListener("change", paintFilterChip);
});

$("clear-filters").addEventListener("click", () => {
  $("filter-complete").checked = false;
  $("filter-words-min").value = "";
  $("filter-words-max").value = "";
  $("filter-exclude").value = "";
  paintFilterChip();
});

$("search-form").addEventListener("submit", (e) => {
  e.preventDefault();
  startSearch();
});

// While a search runs the button is a Cancel button (type=button), which
// leaves the form without a submit button — so Enter would do nothing. Keep
// Enter starting a new search, superseding the running one.
$("search-form").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && state.searchId && e.target.matches("input:not([type=checkbox])")) {
    e.preventDefault();
    startSearch();
  }
});

$("search-btn").addEventListener("click", (e) => {
  if (!state.searchId) return; // idle: an ordinary submit
  // abandonSearch() flips the button back to type=submit before the browser
  // runs its default action, which would then submit a fresh search.
  e.preventDefault();
  appendLog({ level: "warning", message: "Search cancelled." });
  abandonSearch(state.searchId);
});

// A closed tab can't receive the result, so stop its search rather than let it
// hold AO3's rate limit (and any queued downloads) until it finishes.
window.addEventListener("pagehide", () => {
  for (const id of [state.searchId, state.picker.lookupId]) {
    if (id) navigator.sendBeacon(`/api/search/${id}/cancel`);
  }
});
// ...and if the page comes back from the back/forward cache, settle that search.
window.addEventListener("pageshow", (e) => {
  if (e.persisted && state.searchId) finishSearch(state.searchId);
});

// Searches run as server-side jobs: the POST returns at once, progress streams
// over SSE, and search_done triggers finishSearch() to fetch the result. No
// request stays open, so a slow AO3 can't trip a browser or proxy timeout.
async function startSearch() {
  const query = $("query").value.trim();
  if (!query) return;

  const maxResults = parseInt($("max-results").value, 10) || 100;
  if (state.searchId) abandonSearch(state.searchId); // a new search supersedes
  const searchId = newJobId();
  state.searchId = searchId;
  state.searchMax = maxResults;
  setSearching(true);
  showSearchBar(maxResults);
  try {
    const resp = await fetch("/api/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        search_id: searchId,
        query,
        search_type: state.searchType,
        max_results: maxResults,
        sort_by: $("sort-by").value,
        ...readFilters(),
      }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      // A proxy's error page has no JSON detail, and over HTTP/2 no statusText.
      appendLog({ level: "error", message: `Search failed: ${err.detail || resp.statusText || `HTTP ${resp.status}`}` });
      abandonSearch(searchId);
    }
  } catch (err) {
    appendLog({ level: "error", message: `Search request failed: ${err.message}` });
    abandonSearch(searchId); // the job may have started even though the reply was lost
  }
}

async function finishSearch(id, attempt = 0) {
  let job;
  try {
    const resp = await fetch(`/api/search/${id}`);
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || resp.statusText || `HTTP ${resp.status}`);
    }
    job = await resp.json();
  } catch (err) {
    if (state.searchId !== id) return;
    // fetch() rejects with a TypeError only for network failures. The result
    // waits on the server for minutes, so keep trying until the link is back.
    if (err instanceof TypeError) {
      if (attempt === 0) {
        appendLog({ level: "warning", message: `Couldn't fetch search results (${err.message}) — retrying…` });
      }
      setTimeout(() => state.searchId === id && finishSearch(id, attempt + 1), FINISH_RETRY_MS);
      return;
    }
    appendLog({ level: "error", message: `Could not fetch search results: ${err.message}` });
    endSearch();
    return;
  }
  // Superseded while fetching, or still running (a reconnect check).
  if (state.searchId !== id || job.status === "running") return;
  if (job.status === "done") {
    state.lastQuery = job.query;
    renderResults(job.result);
    $("search-progress-text").textContent = job.result.tag_unavailable ? "Tag not available" : "Search complete";
    $("search-progress-fraction").textContent = `${job.result.works.length} / ${state.searchMax}`;
    $("search-progress-bar").style.width = "100%";
  }
  // error/cancelled: the server's own log line already says why.
  endSearch();
}

function newJobId() {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
}

// Stop following a job (search or tag lookup): drop its late events and tell
// the server to stop it.
function dropJob(id) {
  state.staleSearches.add(id);
  fetch(`/api/search/${id}/cancel`, { method: "POST" }).catch(() => {});
}

function abandonSearch(id) {
  dropJob(id);
  if (state.searchId === id) endSearch();
}

function endSearch() {
  state.searchId = null;
  setSearching(false);
  hideSearchBar();
}

function setSearching(on) {
  // Running, the button cancels; type=button stops it from submitting the form.
  $("search-btn").type = on ? "button" : "submit";
  $("search-spinner").classList.toggle("hidden", !on);
  $("search-btn-label").textContent = on ? "Cancel" : "Search";
}

// Sticky search progress bar — mirrors the download bar's show/hide/update
// idiom; shown by startSearch() and retracted by endSearch().
function showSearchBar(total) {
  $("search-progress-text").textContent = "Searching…";
  $("search-progress-fraction").textContent = `0 / ${total}`;
  $("search-progress-bar").style.width = "0%";
  showBar($("search-bar"), "searchHideTimer", "searchFadeTimer");
}

function hideSearchBar() {
  scheduleBarHide($("search-bar"), SEARCH_BAR_HOLD_MS, "searchHideTimer", "searchFadeTimer");
}

function updateSearchProgress({ current, total }) {
  $("search-progress-fraction").textContent = `${current} / ${total}`;
  $("search-progress-bar").style.width = `${Math.round((current / total) * 100)}%`;
}

$("search-bar-close").addEventListener("click", () => {
  clearTimeout(state.searchHideTimer);
  startBarFade($("search-bar"), "searchFadeTimer");
});

// ---------------------------------------------------------------- Results table

function renderResults({ works, message, truncated, downloaded, tag_unavailable, tag_lookup }) {
  state.downloaded = new Map(Object.entries(downloaded || {}));
  // A pasted link would make a useless folder name — file it under the author.
  state.category = isWorkLink(state.lastQuery) && works.length ? works[0].authors[0] : state.lastQuery;

  state.results = new Map(works.map((w) => [w.work_id, w]));
  state.order = works.map((w) => w.work_id);
  state.selected = new Set(); // nothing pre-selected — downloading is opt-in
  state.statuses = new Map();
  for (const item of state.queue.values()) {
    if (isActive(item)) state.statuses.set(item.work_id, { status: item.status, message: item.message });
  }
  state.sort = { key: null, dir: "desc" };

  state.resultsLabel = tag_unavailable
    ? "" // the message says why there is nothing to list
    : works.length === 0
      ? "No works found."
      : `${works.length} works found${truncated ? " (limit reached)" : ""}`;
  state.resultsFilter = "";
  $("results-filter").value = "";
  $("results-filter-clear").classList.add("hidden");
  $("results-message").textContent = message || "";
  renderStoppedSearch(tag_unavailable ? { message, lookup: tag_lookup } : null);
  $("results-card").classList.remove("hidden");
  $("select-all").checked = false;

  renderResultRows();
}

// A stopped tag search opens the tag picker on AO3's matching tags, and keeps a
// way back to it — and to a keyword search for the same text — in the results
// card. null hides the row.
function renderStoppedSearch(stop) {
  const row = $("results-suggestions");
  row.innerHTML = "";
  row.classList.toggle("hidden", !stop);
  state.lastStop = null;
  if (!stop) return;

  const query = state.lastQuery;
  const tags = splitTags(query);
  // Without a lookup (the search's single attempt hit an AO3 hiccup) the picker
  // asks again itself, as a job with the usual retries.
  state.lastStop = {
    term: tags[0],
    preselected: tags.slice(1), // the other tags of a combined search stay picked
    lookup: stop.lookup,
    reason: stop.message,
    keywordQuery: query,
  };
  row.appendChild(chip("Pick a similar tag…", "bg-indigo-600 hover:bg-indigo-500 text-white", () => openTagPicker(state.lastStop)));
  row.appendChild(
    chip(`Search all works for “${query}” instead`, "border border-slate-700 hover:bg-slate-800 text-slate-300", () =>
      searchFor(query, "keyword"),
    ),
  );
  openTagPicker(state.lastStop);
}

function chip(text, colors, onClick) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = `rounded-md px-2 py-1 ${colors}`;
  btn.textContent = text;
  btn.addEventListener("click", onClick);
  return btn;
}

// ---------------------------------------------------------------- Tag picker

// Lists canonical AO3 tags matching a term — exactly the tags that have a works
// list — and runs a Tag search for the picked ones (works must have all). AO3 is
// asked once per term, as a background job like a search; typing then filters
// the loaded list locally, since every AO3 request waits its turn in the rate
// limiter. Tag names come from AO3, so they only ever go in as textContent.
const TAG_TYPE_COLORS = {
  Fandom: "text-indigo-300",
  Character: "text-sky-300",
  Relationship: "text-rose-300",
  Freeform: "text-emerald-300",
};

// Comma-separated tags (AO3 tag names can't contain commas) — the server reads
// the query the same way: works must have all of them.
function splitTags(query) {
  return query
    .split(",")
    .map((t) => t.trim())
    .filter(Boolean);
}

$("open-tag-picker").addEventListener("click", () => {
  const query = $("query").value;
  const tags = state.searchType === "author" || isWorkLink(query) ? [] : splitTags(query);
  // The last tag is the one to look up; any before it stay picked.
  const term = tags.pop() || "";
  openTagPicker({ term, preselected: state.searchType === "tag" ? tags : [] });
});

function openTagPicker({ term = "", preselected = [], lookup = null, error = null, reason = "", keywordQuery = null } = {}) {
  Object.assign(state.picker, { term, lookup, error, keywordQuery, selected: new Set(preselected), type: "all" });
  $("tp-reason").textContent = reason;
  $("tp-reason").classList.toggle("hidden", !reason);
  $("tp-filter").value = lookup || error ? "" : term;
  $("tag-picker").classList.remove("hidden");
  document.body.classList.add("overflow-hidden");
  $("tp-filter").focus();
  if (!lookup && !error && term) lookupTags(term);
  else renderPicker();
}

function closeTagPicker() {
  $("tag-picker").classList.add("hidden");
  document.body.classList.remove("overflow-hidden");
  if (state.picker.lookupId) {
    dropJob(state.picker.lookupId);
    state.picker.lookupId = null;
  }
  $("query").focus();
}

async function lookupTags(term) {
  const p = state.picker;
  if (p.lookupId) dropJob(p.lookupId);
  const id = newJobId();
  Object.assign(p, { lookupId: id, term, lookup: null, error: null, note: null, startedAt: Date.now(), type: "all" });
  renderPicker();
  try {
    const resp = await fetch("/api/tag-search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ search_id: id, query: term }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || resp.statusText || `HTTP ${resp.status}`);
    }
  } catch (err) {
    if (p.lookupId !== id) return;
    Object.assign(p, { lookupId: null, error: `Couldn't start the tag lookup: ${err.message}` });
    renderPicker();
  }
}

async function finishTagLookup(id) {
  const p = state.picker;
  let job;
  try {
    const resp = await fetch(`/api/search/${id}`);
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || resp.statusText || `HTTP ${resp.status}`);
    }
    job = await resp.json();
  } catch (err) {
    if (p.lookupId !== id) return;
    Object.assign(p, { lookupId: null, error: `Couldn't fetch the tag list: ${err.message}` });
    renderPicker();
    return;
  }
  if (p.lookupId !== id || job.status === "running") return;
  p.lookupId = null;
  if (job.status === "done") {
    p.lookup = job.result;
    // Reopening the stopped search's picker shouldn't ask AO3 again.
    if (state.lastStop?.term === job.query) state.lastStop.lookup = job.result;
  } else if (job.status === "error") {
    p.error = `AO3 didn't answer the tag lookup (${job.error}).`;
  }
  renderPicker();
}

function renderPicker() {
  const p = state.picker;
  const tags = p.lookup?.tags || [];
  const needle = $("tp-filter").value.trim().toLowerCase();
  // The text the list was fetched for is no filter on it: AO3 matches words,
  // not substrings, so filtering by it could hide real matches.
  const filter = p.lookup && needle === p.lookup.query.toLowerCase() ? "" : needle;
  const shown = tags.filter(
    (t) => (p.type === "all" || t.type === p.type) && (!filter || t.name.toLowerCase().includes(filter)),
  );

  const status = $("tp-status");
  status.innerHTML = "";
  if (p.lookupId) {
    status.textContent = lookupStatus(p);
  } else if (p.error) {
    status.textContent = `${p.error} `;
    if (p.term) status.appendChild(textButton("Try again", () => lookupTags(p.term)));
  } else if (!p.lookup) {
    status.textContent = "Type a tag name and press Enter to search AO3.";
  } else if (!tags.length) {
    status.textContent = `AO3 has no common tags matching “${p.lookup.query}”.`;
  } else if (!shown.length) {
    status.textContent = `None of the loaded tags match “${needle}”. `;
    if (filter) status.appendChild(textButton(`Search AO3 for “${$("tp-filter").value.trim()}”`, () => lookupTags($("tp-filter").value.trim())));
  } else {
    const narrowed = shown.length < tags.length ? `, ${shown.length} after filtering` : "";
    status.textContent =
      p.lookup.total > tags.length
        ? `${p.lookup.total.toLocaleString()} AO3 tags match “${p.lookup.query}” — showing the ${tags.length} most used${narrowed}.`
        : `${tags.length} AO3 tags match “${p.lookup.query}”${narrowed}.`;
  }

  const types = $("tp-types");
  types.innerHTML = "";
  if (tags.length) {
    const counts = new Map();
    for (const t of tags) counts.set(t.type, (counts.get(t.type) || 0) + 1);
    for (const [type, n] of [["all", tags.length], ...counts]) {
      const colors = type === p.type ? "bg-indigo-600 text-white" : "bg-slate-800 hover:bg-slate-700 text-slate-300";
      types.appendChild(
        chip(`${type === "all" ? "All" : type} ${n}`, colors, () => {
          p.type = type;
          renderPicker();
        }),
      );
    }
  }

  const list = $("tp-list");
  list.innerHTML = "";
  for (const t of shown) {
    const label = document.createElement("label");
    label.className = "flex items-center gap-3 px-3 py-2 rounded-lg hover:bg-slate-800/60 cursor-pointer";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.className = "rounded accent-indigo-500 shrink-0";
    box.checked = p.selected.has(t.name);
    box.addEventListener("change", () => {
      if (box.checked) p.selected.add(t.name);
      else p.selected.delete(t.name);
      renderPickerSelection();
    });
    const name = document.createElement("span");
    name.className = "flex-1 min-w-0 truncate text-slate-200";
    name.textContent = name.title = t.name;
    const type = document.createElement("span");
    type.className = `shrink-0 text-[11px] ${TAG_TYPE_COLORS[t.type] || "text-slate-400"}`;
    type.textContent = t.type;
    const uses = document.createElement("span");
    uses.className = "shrink-0 w-16 text-right text-xs text-slate-500 tabular-nums";
    uses.textContent = t.uses.toLocaleString();
    uses.title = "Uses on AO3 (works and bookmarks)";
    label.append(box, name, type, uses);
    const li = document.createElement("li");
    li.appendChild(label);
    list.appendChild(li);
  }

  $("tp-keyword").classList.toggle("hidden", !p.keywordQuery);
  $("tp-keyword").textContent = p.keywordQuery ? `Search all works for “${p.keywordQuery}” instead` : "";
  renderPickerSelection();
}

// AO3 can take minutes to answer (slow pages, retries after errors), so the
// wait shows its age and AO3's latest answer — otherwise it looks stuck.
function lookupStatus(p) {
  const waited = Math.round((Date.now() - p.startedAt) / 1000);
  return `Asking AO3 for tags matching “${p.term}”… ${waited} s` + (p.note ? ` — last answer: ${p.note}` : " (AO3 can be slow)");
}

setInterval(() => {
  if (state.picker.lookupId && !$("tag-picker").classList.contains("hidden")) {
    $("tp-status").textContent = lookupStatus(state.picker);
  }
}, 1000);

function renderPickerSelection() {
  const p = state.picker;
  const row = $("tp-selected");
  row.innerHTML = "";
  row.classList.toggle("hidden", p.selected.size === 0);
  if (p.selected.size) {
    const label = document.createElement("span");
    label.className = "text-slate-400";
    label.textContent = p.selected.size > 1 ? "Works with all of:" : "Selected:";
    row.appendChild(label);
    for (const name of p.selected) {
      row.appendChild(
        chip(`${name} ×`, "bg-indigo-500/20 hover:bg-indigo-500/30 text-indigo-200", () => {
          p.selected.delete(name);
          renderPicker();
        }),
      );
    }
  }
  const n = p.selected.size;
  $("tp-apply").disabled = n === 0;
  $("tp-apply").textContent = n > 1 ? `Search ${n} tags` : "Search";
}

function textButton(text, onClick) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "text-indigo-300 hover:text-indigo-200 underline underline-offset-2";
  btn.textContent = text;
  btn.addEventListener("click", onClick);
  return btn;
}

$("tp-filter").addEventListener("input", renderPicker);
$("tp-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const term = $("tp-filter").value.trim();
  if (term) lookupTags(term);
});
$("tp-apply").addEventListener("click", () => {
  const query = [...state.picker.selected].join(", ");
  closeTagPicker();
  searchFor(query, "tag");
});
$("tp-keyword").addEventListener("click", () => {
  const query = state.picker.keywordQuery;
  closeTagPicker();
  searchFor(query, "keyword");
});
$("tp-cancel").addEventListener("click", closeTagPicker);
$("tp-close").addEventListener("click", closeTagPicker);
$("tag-picker").addEventListener("click", (e) => {
  if (e.target === $("tag-picker")) closeTagPicker(); // backdrop
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("tag-picker").classList.contains("hidden")) closeTagPicker();
});

const RATING_COLORS = {
  "General Audiences": "bg-emerald-900/60 text-emerald-300",
  "Teen And Up Audiences": "bg-amber-900/60 text-amber-300",
  "Mature": "bg-orange-900/60 text-orange-300",
  "Explicit": "bg-red-900/60 text-red-300",
};

function sortedWorkIds() {
  const ids = [...state.order];
  const { key, dir } = state.sort;
  if (!key) return ids;
  const sign = dir === "asc" ? 1 : -1;
  ids.sort((a, b) => {
    const va = state.results.get(a)?.[key];
    const vb = state.results.get(b)?.[key];
    if (va == null && vb == null) return 0;
    if (va == null) return 1; // nulls always last
    if (vb == null) return -1;
    return (va - vb) * sign;
  });
  return ids;
}

function renderResultRows() {
  const body = $("results-body");
  body.innerHTML = "";

  document.querySelectorAll("th.sortable").forEach((th) => {
    const arrow = th.querySelector(".sort-arrow");
    arrow.textContent = th.dataset.sortKey === state.sort.key ? (state.sort.dir === "asc" ? "↑" : "↓") : "";
  });

  const needle = state.resultsFilter.trim().toLowerCase();
  const ids = sortedWorkIds().filter((id) => matchesResultFilter(state.results.get(id), needle));

  $("results-count").textContent = needle
    ? `${ids.length} of ${state.order.length} shown`
    : state.resultsLabel || "";

  if (needle && ids.length === 0) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 6;
    td.className = "px-5 py-8 text-center text-sm text-slate-500";
    td.textContent = "No results match your filter.";
    tr.appendChild(td);
    body.appendChild(tr);
  }

  for (const id of ids) {
    const w = state.results.get(id);
    const tr = document.createElement("tr");
    tr.dataset.workId = w.work_id;

    const tdCheck = document.createElement("td");
    tdCheck.className = "px-5 py-3 align-top";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = state.selected.has(w.work_id);
    cb.className = "row-check rounded accent-indigo-500";
    cb.addEventListener("change", () => {
      if (cb.checked) state.selected.add(w.work_id);
      else state.selected.delete(w.work_id);
      updateSelectedCount();
    });
    tdCheck.appendChild(cb);

    const tdWork = document.createElement("td");
    tdWork.className = "px-2 py-3";
    const link = document.createElement("a");
    link.href = `https://archiveofourown.org/works/${w.work_id}`;
    link.target = "_blank";
    link.rel = "noopener";
    link.className = "text-indigo-400 hover:text-indigo-300 font-medium";
    link.textContent = w.title;
    const author = document.createElement("span");
    author.className = "text-slate-400";
    author.textContent = ` by ${w.authors.join(", ")}`;
    const head = document.createElement("div");
    head.className = "flex flex-wrap items-center gap-1.5";
    head.append(link, author);
    for (const badge of workBadges(w)) head.appendChild(badge);

    const tags = document.createElement("div");
    tags.className = "mt-1 flex flex-wrap gap-1";
    for (const t of w.tags.slice(0, 5)) {
      const chip = document.createElement("span");
      chip.className = "bg-slate-800 text-slate-400 text-[11px] rounded px-1.5 py-0.5";
      chip.textContent = t;
      tags.appendChild(chip);
    }
    if (w.tags.length > 5) {
      const more = document.createElement("span");
      more.className = "text-slate-500 text-[11px] py-0.5";
      more.textContent = `+${w.tags.length - 5} more`;
      tags.appendChild(more);
    }

    tdWork.append(head, tags);
    if (w.summary) {
      const sum = document.createElement("p");
      sum.className = "mt-1 text-slate-500 text-xs line-clamp-2 max-w-2xl";
      sum.textContent = w.summary;
      tdWork.appendChild(sum);
    }

    const tdWords = numberCell(w.word_count);
    const tdKudos = numberCell(w.kudos);
    const tdHits = numberCell(w.hits);

    const tdStatus = document.createElement("td");
    tdStatus.className = "px-5 py-3 align-top status-cell";

    tr.append(tdCheck, tdWork, tdWords, tdKudos, tdHits, tdStatus);
    body.appendChild(tr);

    paintStatus(tr, w.work_id);
  }
  syncSelectAll(ids);
  updateSelectedCount();
}

function matchesResultFilter(w, needle) {
  if (!needle) return true;
  const hay = [w.title, ...(w.authors || []), ...(w.tags || []), ...(w.fandoms || [])]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
  // Every space-separated term must appear somewhere (AND across fields).
  return needle.split(/\s+/).filter(Boolean).every((term) => hay.includes(term));
}

function syncSelectAll(visibleIds) {
  $("select-all").checked = visibleIds.length > 0 && visibleIds.every((id) => state.selected.has(id));
}

function numberCell(value) {
  const td = document.createElement("td");
  td.className = "px-2 py-3 align-top text-slate-400 whitespace-nowrap";
  td.textContent = value != null ? value.toLocaleString("en-US") : "—";
  return td;
}

function workBadges(w) {
  const badges = [];
  if (w.rating) {
    const b = document.createElement("span");
    b.className = `text-[11px] rounded px-1.5 py-0.5 ${RATING_COLORS[w.rating] || "bg-slate-800 text-slate-400"}`;
    b.textContent = w.rating;
    badges.push(b);
  }
  if (w.complete === true) {
    const b = document.createElement("span");
    b.className = "text-[11px] rounded px-1.5 py-0.5 border border-emerald-700 text-emerald-400";
    b.textContent = w.chapters ? `Complete · ${w.chapters}` : "Complete";
    badges.push(b);
  } else if (w.complete === false) {
    const b = document.createElement("span");
    b.className = "text-[11px] rounded px-1.5 py-0.5 border border-sky-700 text-sky-400";
    b.textContent = w.chapters ? `WIP · ${w.chapters}` : "WIP";
    badges.push(b);
  }
  return badges;
}

document.querySelectorAll("th.sortable").forEach((th) => {
  th.addEventListener("click", () => {
    const key = th.dataset.sortKey;
    if (state.sort.key === key) {
      state.sort.dir = state.sort.dir === "desc" ? "asc" : "desc";
    } else {
      state.sort = { key, dir: "desc" };
    }
    renderResultRows(); // purely local — no AO3 requests
  });
});

$("select-all").addEventListener("change", (e) => {
  // Operate on the currently-visible (filtered) rows; selections outside the
  // filter are preserved so you can filter and select in passes.
  const needle = state.resultsFilter.trim().toLowerCase();
  const visible = state.order.filter((id) => matchesResultFilter(state.results.get(id), needle));
  if (e.target.checked) visible.forEach((id) => state.selected.add(id));
  else visible.forEach((id) => state.selected.delete(id));
  document.querySelectorAll(".row-check").forEach((cb) => (cb.checked = e.target.checked));
  updateSelectedCount();
});

$("results-filter").addEventListener("input", () => {
  state.resultsFilter = $("results-filter").value;
  $("results-filter-clear").classList.toggle("hidden", !state.resultsFilter.trim());
  renderResultRows();
});

$("results-filter-clear").addEventListener("click", () => {
  state.resultsFilter = "";
  $("results-filter").value = "";
  $("results-filter-clear").classList.add("hidden");
  renderResultRows();
  $("results-filter").focus();
});

function updateSelectedCount() {
  const n = state.selected.size;
  $("selected-count").textContent = n;
  $("download-btn").disabled = n === 0 || state.enqueuing;
}

const STATUS_BADGES = {
  done: ["✓ Done", "bg-emerald-900/60 text-emerald-300"],
  skipped: ["Skipped", "bg-slate-800 text-slate-400"],
  error: ["Error", "bg-red-900/60 text-red-300"],
  queued: ["Queued", "bg-slate-800 text-slate-400"],
  downloading: ["Downloading", "bg-indigo-900/60 text-indigo-300"],
};

function markRow(workId, status, message) {
  state.statuses.set(workId, { status, message });
  repaintRow(workId);
}

// Forget a story's queue status, e.g. when it is taken off the queue.
function unmarkRow(workId) {
  if (state.statuses.delete(workId)) repaintRow(workId);
}

function repaintRow(workId) {
  const tr = document.querySelector(`tr[data-work-id="${workId}"]`);
  if (tr) paintStatus(tr, workId);
}

// The queue's status wins; otherwise fall back to what the library already holds.
function paintStatus(tr, workId) {
  const st = state.statuses.get(workId);
  if (st) {
    applyStatusBadge(tr, st.status, st.message);
  } else if (state.downloaded.has(workId)) {
    const formats = state.downloaded.get(workId);
    applyBadge(
      tr,
      "In library",
      "bg-slate-800 text-slate-400 border border-slate-700",
      `Already downloaded as ${formats.join(", ").toUpperCase()} — it will be skipped if selected.`
    );
  } else {
    tr.querySelector(".status-cell").innerHTML = "";
  }
}

function applyStatusBadge(tr, status, message) {
  const [label, classes] = STATUS_BADGES[status] || [status, "bg-slate-800 text-slate-400"];
  applyBadge(tr, label, classes, message);
}

function applyBadge(tr, label, classes, title) {
  const cell = tr.querySelector(".status-cell");
  cell.innerHTML = "";
  const badge = document.createElement("span");
  badge.className = `inline-block text-[11px] rounded px-2 py-0.5 ${classes}`;
  badge.textContent = label;
  if (title) badge.title = title;
  cell.appendChild(badge);
}

// ---------------------------------------------------------------- Download

$("download-btn").addEventListener("click", async () => {
  const selected = [...state.selected].map((id) => state.results.get(id)).filter(Boolean);
  if (selected.length === 0) return;

  state.enqueuing = true;
  updateSelectedCount();
  try {
    const resp = await fetch("/api/download", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        works: selected,
        format: $("format").value,
        category: state.category || state.lastQuery,
      }),
    });
    if (!resp.ok) throw new Error(await errorText(resp));
    // The queue has them now (its events badge the rows), so free the selection
    // for the next pick.
    for (const w of selected) {
      state.selected.delete(w.work_id);
      const box = document.querySelector(`tr[data-work-id="${w.work_id}"] .row-check`);
      if (box) box.checked = false;
    }
    $("select-all").checked = false;
  } catch (err) {
    appendLog({ level: "error", message: `Could not add to the queue: ${err.message}` });
  } finally {
    state.enqueuing = false;
    updateSelectedCount();
  }
});

async function errorText(resp) {
  const { detail } = await resp.json().catch(() => ({}));
  // FastAPI's validation errors are a list of objects, not a string.
  const text = Array.isArray(detail) ? detail.map((d) => d.msg).join("; ") : detail;
  return text || resp.statusText || `HTTP ${resp.status}`;
}

// ---------------------------------------------------------------- Download queue

// The server owns the queue. A snapshot replaces what we know — on connecting,
// so nothing missed while disconnected matters — and "queue" events change it.
function applyQueueSnapshot({ boot, items, run, pause }) {
  const before = [...state.queue.values()].filter(isActive);
  state.queue = new Map(items.map((i) => [i.item_id, i]));
  if (state.boot && state.boot !== boot && before.length) {
    // It lives in the server's memory.
    appendLog({
      level: "warning",
      message: `The server restarted, and ${before.length === 1 ? "a story in the queue was" : `${before.length} stories in the queue were`} lost. Add again what you still want.`,
    });
  }
  state.boot = boot;
  const known = new Set(items.map((i) => i.work_id));
  for (const item of before) if (!known.has(item.work_id)) unmarkRow(item.work_id);
  queueChanged({ items, run, pause });
}

function applyQueueChange({ items, removed, run, pause }) {
  for (const id of removed) {
    const item = state.queue.get(id);
    state.queue.delete(id);
    if (item) unmarkRow(item.work_id);
  }
  for (const item of items) state.queue.set(item.item_id, item);
  queueChanged({ items, run, pause });
}

function queueChanged({ items, run, pause }) {
  Object.assign(state, { run, pause });
  for (const item of items) {
    if (state.results.has(item.work_id)) markRow(item.work_id, item.status, item.message);
    if (item.status === "done") state.library.loaded = false; // stale now — refetch on next visit
  }
  updateDlBar();
  scheduleQueueRender();
}

// Whether Calibre has imported a file is only known by looking again.
async function refreshQueue() {
  renderQueue();
  try {
    const resp = await fetch("/api/queue");
    if (resp.ok) applyQueueSnapshot(await resp.json());
  } catch {
    // The events keep it current; this was only for the finer details.
  }
}

const isActive = (item) => item.status === "queued" || item.status === "downloading";

function canChange(item) {
  const { userId, admin } = $("dl-cancel").dataset;
  return admin === "true" || String(item.user_id) === userId;
}

async function queueAction(path, btn) {
  btn.disabled = true;
  try {
    const resp = await fetch(`/api/queue/${path}`, { method: "POST" });
    if (!resp.ok) throw new Error(await errorText(resp));
  } catch (err) {
    appendLog({ level: "error", message: `That didn't work: ${err.message}` });
  }
  btn.disabled = false; // the row itself changes with the event that follows
}

function clockTime(iso) {
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

// "14:35", or with the weekday when it isn't today.
function whenText(iso) {
  const sameDay = new Date(iso).toDateString() === new Date().toDateString();
  return sameDay ? clockTime(iso) : `${new Date(iso).toLocaleDateString([], { weekday: "long" })} ${clockTime(iso)}`;
}

// ---------------- Progress bar

function updateDlBar() {
  const items = [...state.queue.values()];
  const current = items.find((i) => i.status === "downloading");
  const { total, done, skipped, error } = state.run;
  const handled = done + skipped + error;
  const busy = items.some(isActive);

  if (busy) {
    if (!state.downloading) state.dlBarDismissed = false;
    state.downloading = true;
    $("progress-text").textContent = state.pause
      ? `Paused — AO3 isn't answering. Next try ${whenText(state.pause.until)}`
      : current
        ? `Downloading: ${current.title}`
        : "Queued…";
    $("progress-fraction").textContent = total > 1 ? `${handled} / ${total}` : "";
    // Half a step for the one under way, so a single story shows some progress too.
    $("progress-bar").style.width = `${Math.round(((handled + (current ? 0.5 : 0)) / Math.max(total, 1)) * 100)}%`;
    renderDlCounts(state.run);
    $("dl-cancel").dataset.item = current ? current.item_id : "";
    $("dl-cancel").classList.toggle("hidden", !current || !canChange(current));
    if (!state.dlBarDismissed) showDlBar();
  } else if (state.downloading) {
    state.downloading = false;
    if (handled === 0) return hideDlBar(); // everything was taken off the queue
    $("progress-text").textContent = error ? "Finished, but not everything could be downloaded" : "Download complete";
    $("progress-fraction").textContent = total > 1 ? `${handled} / ${total}` : "";
    $("progress-bar").style.width = "100%";
    renderDlCounts(state.run);
    $("dl-cancel").classList.add("hidden");
    // Leave the tally up briefly, then retract (the queue tab has the details).
    scheduleBarHide($("dl-bar"), DL_BAR_HOLD_MS, "dlHideTimer", "dlFadeTimer");
  }
}

$("progress-text").addEventListener("click", () => switchTab("queue"));
$("dl-cancel").addEventListener("click", (e) => {
  const id = e.currentTarget.dataset.item;
  if (id) queueAction(`${id}/remove`, e.currentTarget);
});

// ---------------- Queue tab

function scheduleQueueRender() {
  const count = [...state.queue.values()].filter(isActive).length;
  $("queue-count").textContent = count;
  $("queue-count").classList.toggle("hidden", count === 0);
  if (state.activeTab !== "queue" || state.queueRender) return;
  state.queueRender = requestAnimationFrame(renderQueue); // many events, one redraw
}

function renderQueue() {
  cancelAnimationFrame(state.queueRender);
  state.queueRender = null;
  const items = [...state.queue.values()];
  const by = (...statuses) => items.filter((i) => statuses.includes(i.status));
  const newestFirst = (a, b) => (b.ended_at || "").localeCompare(a.ended_at || "");
  // The same order as the server's: single stories before the rest of a batch.
  const waiting = by("queued").sort((a, b) => b.priority - a.priority || a.item_id - b.item_id);
  const failed = by("error").sort(newestFirst);
  const done = by("done", "skipped").sort(newestFirst);

  $("queue-pause").classList.toggle("hidden", !state.pause || !waiting.length);
  if (state.pause) {
    $("queue-pause-text").textContent =
      `Next try ${whenText(state.pause.until)}. Stories that get no answer stay in the queue for up to 24 hours, the first until ${whenText(state.pause.give_up_at)}.`;
  }
  $("queue-empty").classList.toggle("hidden", items.length > 0);

  fillQueueList("now", by("downloading").map((item) => storyEntry(item, nowLine(item, waiting), { big: true })));
  fillQueueList("waiting", waitingEntries(waiting));
  fillQueueList("failed", failed.map((item) => storyEntry(item, { text: item.message, color: "text-red-300" })));
  fillQueueList("done", done.map((item) => storyEntry(item, doneLine(item))));
  $("queue-waiting-note").textContent = `· ${countStories(waiting.length)}`;
  $("queue-failed-note").textContent = `· ${countStories(failed.length)}`;
  $("queue-retry-all").classList.toggle("hidden", failed.filter(canChange).length < 2);
  $("queue-clear").classList.toggle("hidden", !done.some(canChange));
}

const countStories = (n) => `${n} ${n === 1 ? "story" : "stories"}`;

function waitingEntries(waiting) {
  const batches = new Map();
  for (const item of waiting) {
    // One of a batch that was failed and retried on its own stands on its own.
    const key = item.priority ? `item-${item.item_id}` : item.batch_id;
    batches.set(key, [...(batches.get(key) || []), item]);
  }
  return [...batches.values()].map((group, i) =>
    group.length === 1
      ? storyEntry(group[0], waitingLine(group[0]), { position: i + 1 })
      : batchEntry(group, i + 1),
  );
}

function nowLine(item, waiting) {
  const left = waiting.filter((i) => i.batch_id === item.batch_id && !i.priority).length;
  const batch = item.batch_total > 1 && !item.priority;
  return { text: batch ? `Downloading from AO3 · ${item.batch_total - left} of ${item.batch_total} from “${item.batch_label}”` : "Downloading from AO3" };
}

function waitingLine(item) {
  if (item.tried_at) return { text: `No answer ${whenText(item.tried_at)}: ${item.message}`, color: "text-amber-300" };
  return { text: `Added ${whenText(item.added_at)}${byWhom(item)}` };
}

function doneLine(item) {
  if (item.status === "skipped") return { text: `Skipped ${whenText(item.ended_at)}: ${item.message}` };
  return { text: `Done ${whenText(item.ended_at)}, ${formatBytes(item.size)}${item.present ? "" : " · imported"}` };
}

// Only worth saying when it was someone else.
function byWhom(item) {
  return item.username && String(item.user_id) !== $("dl-cancel").dataset.userId ? ` by ${item.username}` : "";
}

// Rows are kept between redraws and rebuilt only when they change, so a button
// never disappears from under the pointer. An entry is {key, sig, build}.
function fillQueueList(name, entries) {
  $(`queue-${name}-section`).classList.toggle("hidden", entries.length === 0);
  const list = $(`queue-${name}`);
  const old = list.rows || new Map();
  list.rows = new Map(
    entries.map(({ key, sig, build }) => {
      const kept = old.get(key);
      return [key, kept?.sig === sig ? kept : { sig, el: build() }];
    }),
  );
  const elements = [...list.rows.values()].map((row) => row.el);
  if (elements.length === list.children.length && elements.every((el, i) => el === list.children[i])) return;
  const scrolled = [...old].map(([key, row]) => [key, row.el.querySelector(".q-scroll")?.scrollTop]);
  list.replaceChildren(...elements);
  for (const [key, top] of scrolled) {
    const box = top && list.rows.get(key)?.el.querySelector(".q-scroll");
    if (box) box.scrollTop = top;
  }
}

function storyEntry(item, line, { position = null, big = false } = {}) {
  return {
    key: item.item_id,
    sig: JSON.stringify([item, line, position]),
    build: () => queueRow({ position, title: item.title, authors: item.authors, format: item.format, line, big, buttons: storyButtons(item) }),
  };
}

function queueRow({ position, title, authors, format, line, big, buttons }) {
  const li = document.createElement("li");
  const row = document.createElement("div");
  row.className = `flex flex-wrap items-center gap-x-4 gap-y-2 px-5 ${big ? "py-4" : "py-3"}`;
  if (position) row.appendChild(textSpan(position, "w-5 shrink-0 text-sm text-slate-400"));

  const text = document.createElement("div");
  text.className = "flex-1 basis-64 min-w-0";
  const head = document.createElement("div");
  head.className = "flex flex-wrap items-center gap-x-2 gap-y-0.5";
  head.appendChild(textSpan(title, `${big ? "text-lg" : "text-sm"} font-semibold text-white break-words min-w-0`));
  if (authors?.length) head.appendChild(textSpan(`by ${authors.join(", ")}`, "text-sm text-slate-400"));
  head.appendChild(textSpan(format, "bg-slate-800 text-slate-300 text-[11px] uppercase rounded px-1.5 py-0.5"));
  const sub = document.createElement("div");
  sub.className = `text-xs mt-0.5 break-words ${line.color || "text-slate-400"}`;
  sub.textContent = line.text;
  text.append(head, sub);

  const actions = document.createElement("div");
  actions.className = "flex flex-wrap gap-2";
  actions.append(...buttons);
  row.append(text, actions);
  li.appendChild(row);
  return li;
}

function textSpan(text, className) {
  const span = document.createElement("span");
  span.className = className;
  span.textContent = text;
  return span;
}

const QUEUE_BUTTONS = {
  plain: "border border-slate-700 hover:bg-slate-800 text-slate-300",
  primary: "border border-indigo-600 bg-indigo-600 hover:bg-indigo-500 text-white",
  quiet: "border border-transparent text-slate-400 hover:text-slate-200",
};

function queueButton(label, look, onClick) {
  const btn = chip(label, "", () => onClick(btn));
  btn.className = `rounded-lg px-3 py-1.5 text-sm disabled:opacity-50 ${QUEUE_BUTTONS[look]}`;
  return btn;
}

function storyButtons(item) {
  const buttons = [];
  if (item.status === "done" && item.present) {
    const link = document.createElement("a");
    link.href = `/api/downloads/${encodeURIComponent(item.category)}/${encodeURIComponent(item.filename)}`;
    link.setAttribute("download", "");
    link.className = `rounded-lg px-3 py-1.5 text-sm ${QUEUE_BUTTONS.plain}`;
    link.textContent = "Save file";
    buttons.push(link);
  }
  if (!canChange(item)) return buttons;
  const act = (path) => (btn) => queueAction(`${item.item_id}/${path}`, btn);
  if (item.status === "downloading") buttons.push(queueButton("Cancel", "plain", act("remove")));
  if (item.status === "queued") buttons.push(queueButton("Remove", "plain", act("remove")));
  if (item.status === "error") {
    buttons.push(queueButton("Try again", "primary", act("retry")), queueButton("Dismiss", "quiet", act("remove")));
  }
  return buttons;
}

// What waits of a batch, as one row that unfolds.
function batchEntry(group, position) {
  const { batch_id: id, batch_label: label, batch_total: total, format } = group[0];
  const open = state.openBatches.has(id);
  return {
    key: id,
    sig: JSON.stringify([group, position, open]),
    build: () => {
      const toggle = queueButton(open ? "Hide" : "Show", "quiet", () => {
        if (open) state.openBatches.delete(id);
        else state.openBatches.add(id);
        renderQueue();
        $("queue-waiting").rows.get(id)?.el.querySelector("[aria-expanded]").focus(); // it was rebuilt
      });
      toggle.setAttribute("aria-expanded", String(open));
      const buttons = [toggle];
      if (canChange(group[0])) {
        buttons.push(
          queueButton("Remove all", "plain", (btn) => {
            if (confirm(`Take ${countStories(group.length)} off the queue?`)) queueAction(`batch/${id}/remove`, btn);
          }),
        );
      }
      const li = queueRow({
        position,
        title: `${countStories(group.length)} from “${label}”`,
        format,
        line: { text: `Added ${whenText(group[0].added_at)}${byWhom(group[0])}, ${total} in all` },
        buttons,
      });
      if (open) {
        const list = document.createElement("ul");
        list.className = "q-scroll max-h-80 overflow-y-auto border-t border-slate-800 divide-y divide-slate-800/60 pl-8";
        list.append(...group.map((item) => queueRow({ title: item.title, authors: item.authors, format: item.format, line: waitingLine(item), buttons: storyButtons(item) })));
        li.appendChild(list);
      }
      return li;
    },
  };
}

$("queue-retry-all").addEventListener("click", (e) => queueAction("retry-failed", e.currentTarget));
$("queue-clear").addEventListener("click", (e) => queueAction("clear", e.currentTarget));

// The sticky bars shift the page down while visible so they never cover the
// header — mirrors the #connection-banner fixed idiom. #search-bar and
// #dl-bar are both plain-flow children of #sticky-bars, so its own
// offsetHeight already accounts for however many of them are shown.
//
// Hiding is two-phase since Tailwind's `hidden` (display:none) can't be
// transitioned: fade opacity to 0 first, then apply `hidden` once the
// transition has actually finished, so content below never jumps while the
// bar is still occupying space but fading.
function showBar(el, holdTimerKey, fadeTimerKey) {
  clearTimeout(state[holdTimerKey]);
  clearTimeout(state[fadeTimerKey]);
  el.classList.remove("hidden", "opacity-0");
  el.classList.add("opacity-100");
  syncBarPadding();
}

function startBarFade(el, fadeTimerKey) {
  el.classList.remove("opacity-100");
  el.classList.add("opacity-0");
  clearTimeout(state[fadeTimerKey]);
  state[fadeTimerKey] = setTimeout(() => {
    el.classList.add("hidden");
    el.classList.remove("opacity-0");
    el.classList.add("opacity-100"); // reset so the next show is instantly fully visible
    syncBarPadding();
  }, BAR_FADE_MS);
}

function scheduleBarHide(el, holdMs, holdTimerKey, fadeTimerKey) {
  clearTimeout(state[holdTimerKey]);
  state[holdTimerKey] = setTimeout(() => startBarFade(el, fadeTimerKey), holdMs);
}

function showDlBar() {
  showBar($("dl-bar"), "dlHideTimer", "dlFadeTimer");
}

function hideDlBar() {
  clearTimeout(state.dlHideTimer);
  startBarFade($("dl-bar"), "dlFadeTimer");
}

function syncBarPadding() {
  const h = $("sticky-bars").offsetHeight;
  document.body.style.paddingTop = h ? `${h}px` : "";
}

function renderDlCounts({ done = 0, skipped = 0, error = 0 }) {
  $("progress-counts").innerHTML =
    `<span class="text-emerald-400">${done} done</span>` +
    `<span class="text-slate-400">${skipped} skipped</span>` +
    `<span class="text-red-400">${error} failed</span>`;
}

$("dl-bar-close").addEventListener("click", () => {
  state.dlBarDismissed = true;
  clearTimeout(state.dlHideTimer);
  startBarFade($("dl-bar"), "dlFadeTimer");
});

// ---------------------------------------------------------------- Library

$("lib-refresh").addEventListener("click", () => loadLibrary(true));
$("lib-filter").addEventListener("input", renderLibrary);
$("lib-sort").addEventListener("change", renderLibrary);

async function loadLibrary(force = false) {
  if (state.library.loaded && !force) {
    renderLibrary();
    return;
  }
  try {
    const resp = await fetch("/api/downloads");
    if (!resp.ok) throw new Error(resp.statusText);
    const data = await resp.json();
    state.library.categories = data.categories;
    state.library.loaded = true;
    renderLibrary();
  } catch (err) {
    appendLog({ level: "error", message: `Failed to load library: ${err.message}` });
  }
}

function libSortValue(file, key) {
  const e = file.entry;
  switch (key) {
    case "title": return (e?.title || file.filename).toLowerCase();
    case "author": return (e?.authors?.[0] || "￿").toLowerCase();
    case "words": return e?.word_count ?? -1;
    case "downloaded": return e?.downloaded_at || "";
    case "size": return file.size ?? -1;
    default: return file.filename;
  }
}

function matchesLibFilter(file, needle) {
  if (!needle) return true;
  const e = file.entry;
  const haystack = [file.filename, e?.title, ...(e?.authors || []), ...(e?.tags || []), ...(e?.fandoms || [])]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
  return haystack.includes(needle);
}

function formatBytes(n) {
  if (n == null) return "—";
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(n / 1024))} KB`;
}

function renderLibrary() {
  const needle = $("lib-filter").value.trim().toLowerCase();
  const sortKey = $("lib-sort").value;
  const numeric = sortKey === "words" || sortKey === "size";
  const desc = numeric || sortKey === "downloaded"; // biggest/newest first

  const container = $("lib-categories");
  container.innerHTML = "";
  let shown = 0;

  for (const cat of state.library.categories) {
    const files = cat.files.filter((f) => matchesLibFilter(f, needle));
    if (files.length === 0) continue; // nothing matched the text filter
    files.sort((a, b) => {
      const va = libSortValue(a, sortKey);
      const vb = libSortValue(b, sortKey);
      const cmp = numeric ? va - vb : String(va).localeCompare(String(vb));
      return desc ? -cmp : cmp;
    });
    shown += files.length;

    const section = document.createElement("div");
    section.className = "px-5 py-4";
    const header = document.createElement("h3");
    header.className = "text-sm font-medium text-slate-300 mb-3";
    const onDisk = files.filter((f) => f.present);
    const totalSize = onDisk.reduce((s, f) => s + f.size, 0);
    const displayName = cat.name === "_root" ? "Downloads" : cat.name;
    const parts = [displayName, `${files.length} ${files.length === 1 ? "book" : "books"}`];
    parts.push(onDisk.length ? `${onDisk.length} on disk · ${formatBytes(totalSize)}` : "all imported");
    header.textContent = parts.join(" · ");
    section.appendChild(header);

    const table = document.createElement("table");
    table.className = "w-full text-sm";
    const tbody = document.createElement("tbody");
    tbody.className = "divide-y divide-slate-800/60";

    for (const f of files) {
      tbody.appendChild(libraryRow(cat.name, f));
    }
    table.appendChild(tbody);
    const wrap = document.createElement("div");
    wrap.className = "overflow-x-auto";
    wrap.appendChild(table);
    section.appendChild(wrap);
    container.appendChild(section);
  }

  $("lib-empty").classList.toggle("hidden", shown > 0);
}

function libraryRow(category, file) {
  const e = file.entry;
  const tr = document.createElement("tr");

  const tdTitle = document.createElement("td");
  tdTitle.className = "py-2.5 pr-3";
  const head = document.createElement("div");
  head.className = "flex flex-wrap items-center gap-1.5";
  if (e?.url) {
    const link = document.createElement("a");
    link.href = e.url;
    link.target = "_blank";
    link.rel = "noopener";
    link.className = "text-indigo-400 hover:text-indigo-300 font-medium";
    link.textContent = e.title || file.filename;
    head.appendChild(link);
  } else {
    const span = document.createElement("span");
    span.className = "text-slate-200 font-medium";
    span.textContent = e?.title || file.filename;
    head.appendChild(span);
  }
  if (e?.authors?.length) {
    const author = document.createElement("span");
    author.className = "text-slate-400";
    author.textContent = `by ${e.authors.join(", ")}`;
    head.appendChild(author);
  }
  for (const badge of workBadges(e || {})) head.appendChild(badge);
  if (!file.present) {
    const imported = document.createElement("span");
    imported.className = "text-[11px] rounded px-1.5 py-0.5 border border-slate-700 text-slate-400";
    imported.textContent = "Imported";
    imported.title = "No longer in the downloads folder — Calibre has picked it up.";
    head.appendChild(imported);
  }
  tdTitle.appendChild(head);

  const tdWords = document.createElement("td");
  tdWords.className = "py-2.5 px-3 text-slate-400 whitespace-nowrap";
  tdWords.textContent = e?.word_count != null ? `${e.word_count.toLocaleString("en-US")} words` : "—";

  const tdFormat = document.createElement("td");
  tdFormat.className = "py-2.5 px-3 whitespace-nowrap";
  const fmt = document.createElement("span");
  fmt.className = "bg-slate-800 text-slate-300 text-[11px] uppercase rounded px-1.5 py-0.5";
  fmt.textContent = e?.format || file.filename.split(".").pop();
  tdFormat.appendChild(fmt);

  const tdSize = document.createElement("td");
  tdSize.className = "py-2.5 px-3 text-slate-400 whitespace-nowrap";
  tdSize.textContent = formatBytes(file.size);

  const tdDate = document.createElement("td");
  tdDate.className = "py-2.5 px-3 text-slate-500 whitespace-nowrap";
  tdDate.textContent = e?.downloaded_at ? new Date(e.downloaded_at).toLocaleDateString() : "—";

  const tdActions = document.createElement("td");
  tdActions.className = "py-2.5 pl-3 whitespace-nowrap text-right";
  if (file.present) {
    const dl = document.createElement("a");
    dl.href = `/api/downloads/${encodeURIComponent(category)}/${encodeURIComponent(file.filename)}`;
    dl.setAttribute("download", "");
    dl.className = "text-sm text-indigo-400 hover:text-indigo-300 mr-4";
    dl.textContent = "Download";
    tdActions.appendChild(dl);
  }
  const del = document.createElement("button");
  del.className = "text-sm text-red-400 hover:text-red-300";
  del.textContent = file.present ? "Delete" : "Forget";
  del.addEventListener("click", () => deleteLibraryFile(category, file));
  tdActions.appendChild(del);

  tr.append(tdTitle, tdWords, tdFormat, tdSize, tdDate, tdActions);
  return tr;
}

async function deleteLibraryFile(category, file) {
  const title = file.entry?.title || file.filename;
  const prompt = file.present
    ? `Delete "${title}"? This removes the file and its library entry.`
    : `Forget "${title}"? The file is already gone; this only drops the record, so the work will be downloaded again next time you select it.`;
  if (!confirm(prompt)) return;
  try {
    const resp = await fetch(`/api/downloads/${encodeURIComponent(category)}/${encodeURIComponent(file.filename)}`, {
      method: "DELETE",
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      appendLog({ level: "error", message: `Delete failed: ${err.detail || resp.statusText}` });
      return;
    }
    const cat = state.library.categories.find((c) => c.name === category);
    if (cat) cat.files = cat.files.filter((f) => f.filename !== file.filename);
    renderLibrary();
  } catch (err) {
    appendLog({ level: "error", message: `Delete request failed: ${err.message}` });
  }
}
