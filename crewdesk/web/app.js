// The CrewDesk page. Plain JavaScript, no build step,
// nothing loaded from the network. Every piece of text that comes from a log, a
// model, a file or the settings is inserted as text (textContent or text
// nodes), never as HTML.
"use strict";

(function () {
  const TEXT = window.CREWDESK_TEXT;
  const L = window.CREWDESK_LOGIC; // logic.js: the page's small decisions
  const TOKEN_KEY = "crewdesk.token";
  const LANG_KEY = "crewdesk.lang";
  const THEME_KEY = "crewdesk.theme";
  const PROJECT_KEY = "crewdesk.lastProject";
  const RUN_KEY = "crewdesk.run";
  const SEEN_KEY = "crewdesk.seenPauses";
  const TAB_KEY = "crewdesk.tab";
  // Per tab (sessionStorage), like the seen pauses: runs marked unread, and
  // what this tab has already taken note of (a pause, an end, a failure).
  const UNREAD_KEY = "crewdesk.unread";
  const NOTED_KEY = "crewdesk.noted";
  // In the browser (localStorage): which desktop notifications are wanted.
  const NOTIFY_KEY = "crewdesk.notify";
  // In the browser (localStorage): which folders and projects of the runs
  // list are collapsed (view state only; the folders themselves, which
  // project is in which and the run names are in the server's groups.json).
  const COLLAPSED_KEY = "crewdesk.collapsed";
  // In the browser (localStorage): the signed-out tools the start page's
  // notice was dismissed for ("got it"); a different list shows it again.
  const LOGIN_NOTICE_KEY = "crewdesk.loginNotice";

  const app = {
    token: null,
    lang: pickLang(),
    theme: pickTheme(),
    banner: null,
    session: null,
    settings: null,
    checks: null,
    loginNotice: null, // the start page's "some members are not signed in" box
    // What "got it" kept, in this page only (undefined: nothing decided here);
    // used when the browser's localStorage cannot be read or written.
    loginNoticeKept: undefined,
    runs: [],
    view: "home", // home | new | run | settings | stopped
    form: { project: "", request: "", dispatcher: "", level: "" },
    formError: null,
    conn: "idle", // the connection line at the top: idle | live | retry | stopped
    stopped: null, // after "stop the server": {interrupted: [run ids] or null}
    timers: [], // the page's intervals, cleared once the server is stopped
    run: null, // the run on screen, see openRun
    sfile: null, // GET /api/settings/file, for the settings view
    modelLists: {}, // adapter -> {state: loading|ok|error|unsaved, entry, error}
    modelSyncs: [], // functions that refill the model and effort selects
    // A model or effort follows its member's adapter, per field
    // ("dispatcher_model", "member:ID:effort", ...): the adapter its value was
    // chosen for, the note of a value the form cleared, and what keeps the
    // preview from starting (see logic.js matchChoice).
    fieldOrigins: {},
    fieldNotes: {},
    matchBlocks: {},
    reviewBtn: null,
    reviewNote: null,
    reviewBusy: false,
    settingsMode: "form", // form | json
    // Attention: unread marks, desktop notifications, list order.
    lastInput: null, // Date.now() of the last real input (pointer, wheel, key)
    noted: false, // the first runs list was read (what was there is not news)
    drivenHere: new Set(), // runs this tab saw driven by this server
    lastShown: {}, // run id -> when its last notification was shown
    shownNotes: new Map(), // run id -> its open notifications
    notifyProblem: null, // why a notification could not be shown
    listHover: false,
    listFocus: false,
    shownOrder: [], // run ids in the order the list shows them
    runItems: new Map(), // run id -> {li, btn}
    // Grouping: the server's projects and its view of groups.json.
    projects: [], // [{key, workdir, workdirs, runs}]
    groups: null, // {ok, file, folders, projects: key -> folder id, run_names, limits, error}
    groupItems: new Map(), // "f:ID" | "p:KEY" | "o" -> the header and body of a group
    revealPending: null, // a run opened before the list was there: open its groups
    lastTree: null, // the grouped list as last shown (logic.js groupRuns)
  };

  // -- small helpers ---------------------------------------------------------

  function pickLang() {
    const saved = localStorage.getItem(LANG_KEY);
    if (saved === "zh" || saved === "en") return saved;
    return (navigator.language || "").toLowerCase().startsWith("zh") ? "zh" : "en";
  }

  function pickTheme() {
    try {
      return L.normalizeTheme(localStorage.getItem(THEME_KEY));
    } catch (e) {
      return "system";
    }
  }

  function applyTheme() {
    const mode = L.normalizeTheme(app.theme);
    app.theme = mode;
    if (mode === "system") delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = mode;
    const btn = document.getElementById("theme");
    if (btn) {
      btn.textContent = t("theme_" + mode);
      btn.title = t("themeSwitchTitle");
    }
  }

  function memberName(id) {
    const s = app.settings;
    if (s && s.ok && Array.isArray(s.members)) {
      const m = s.members.find((x) => x && x.id === id);
      if (m && typeof m.name === "string" && m.name.trim()) return m.name.trim();
    }
    return id;
  }

  function avatar(id, isDispatcher, small) {
    const name = memberName(id);
    const cls = "av av-t" + L.memberTone(id) + (isDispatcher ? " av-ring" : "") + (small ? " av-sm" : "");
    return el("span", { class: cls, title: name === id ? id : name + " (" + id + ")",
      "aria-hidden": "true", text: L.memberInitials(id, name) });
  }

  function userAvatar() {
    return el("span", { class: "av av-user", "aria-hidden": "true", text: L.memberInitials("you", t("youLabel")) });
  }

  function t(key, ...args) {
    let s = (TEXT[app.lang] || TEXT.en)[key];
    if (s === undefined) s = TEXT.en[key];
    if (s === undefined) return key;
    return s.replace(/\{(\d+)\}/g, (m, i) => (args[i] === undefined ? m : String(args[i])));
  }

  function has(key) {
    return (TEXT[app.lang] || TEXT.en)[key] !== undefined;
  }

  // A value of a closed set as the page shows it (L.displayValue): "Read",
  // "XHigh", "API"; with ``glossed``, followed by the page's own words for
  // it when it has them ("Read（只读）"). ``kind``: "level", "billing",
  // "effort", "role", "mode".
  function valueText(kind, value, glossed) {
    const key = glossed ? L.valueGlossKey(kind, value) : null;
    return L.displayValue(value, key && has(key) ? t(key) : null, app.lang);
  }

  // el("div", {class: "x", text: "..."}, child, "text", ...): strings become text nodes.
  function el(tag, props, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "value") node.value = v;
      else if (k === "onclick") node.addEventListener("click", v);
      else if (typeof v === "boolean") node[k] = v;
      else node.setAttribute(k, String(v));
    }
    for (const c of children.flat()) {
      if (c === null || c === undefined || c === false) continue;
      node.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return node;
  }

  function button(label, cls, onclick) {
    return el("button", { type: "button", class: cls || "", text: label, onclick });
  }

  function pre(text, cls) {
    return el("pre", { class: "text " + (cls || ""), text: text || "" });
  }

  // Long text collapsed, with "show all". Opened, the summary says only
  // "show less" (style.css hides the first line and "show all"), so the
  // first line is not shown twice.
  function longText(text, cls) {
    text = text || "";
    const lines = text.split("\n");
    if (text.length <= 600 && lines.length <= 8) return pre(text, cls);
    const first = lines[0].length > 160 ? lines[0].slice(0, 160) + "…" : lines[0];
    return el("details", { class: "long" },
      el("summary", null, el("span", { class: "preview", text: first }), " ",
        el("span", { class: "more", text: t("showAll", lines.length) }),
        el("span", { class: "less", text: t("showLess") })),
      pre(text, cls));
  }

  function tag(text, cls) {
    return el("span", { class: "tag " + (cls || ""), text });
  }

  function metaItem(text, cls) {
    return el("span", { class: cls ? "meta-item " + cls : "meta-item", text });
  }

  function who(kind) {
    return el("span", { class: "who who-" + kind, text: t("who_" + kind) });
  }

  function timeOf(ts) {
    const d = new Date(ts);
    return el("span", { class: "time", title: ts, text: isNaN(d) ? ts : d.toLocaleTimeString() });
  }

  function seconds(s) {
    if (s === null || s === undefined) return "";
    if (s < 60) return app.lang === "zh" ? s.toFixed(1) + " 秒" : s.toFixed(1) + " s";
    const m = Math.floor(s / 60);
    const r = Math.round(s - m * 60);
    return app.lang === "zh" ? `${m} 分 ${r} 秒` : `${m} min ${r} s`;
  }

  function num(x) {
    if (typeof x !== "number") return String(x);
    return Number.isInteger(x) ? String(x) : String(Math.round(x * 10000) / 10000);
  }

  function usd(x) {
    return "$" + num(x);
  }

  function bytesText(n) {
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (Math.round(n / 102.4) / 10) + " KiB";
    return (Math.round(n / (1024 * 102.4)) / 10) + " MiB";
  }

  function changeList(changes) {
    if (!changes || !changes.length) return el("p", { class: "muted small", text: t("noChange") });
    return el("ul", { class: "changes" }, changes.map((c) => el("li", null,
      tag(has("change_" + c.change) ? t("change_" + c.change) : c.change, "change-" + c.change), " ",
      el("span", { class: "path", text: c.change === "renamed" && c.from ? c.from + " → " + c.path : c.path }))));
  }

  // -- the in-page confirmation (never the browser's confirm/alert/prompt) ----
  //
  // askConfirm({title, body: [nodes or strings], confirm: label, danger,
  // check: label}) resolves to true only when the user presses the confirm
  // button. Escape, the cancel button and closing the dialog resolve to false.
  // The cancel button has the focus first, never the destructive one; with
  // ``check`` the confirm button stays disabled until the box is ticked.

  let dialogCount = 0;

  function askConfirm(opts) {
    return new Promise((resolve) => {
      dialogCount += 1;
      const id = "dlg-" + dialogCount;
      const dlg = el("dialog", { class: "confirm", "aria-labelledby": id + "-t", "aria-describedby": id + "-b" });
      const cancel = button(opts.cancel || t("cancel"), "", () => finish(false));
      const ok = button(opts.confirm || t("ok"), opts.danger ? "danger" : "primary", () => finish(true));
      let box = null;
      if (opts.check) {
        box = el("input", { type: "checkbox", id: id + "-c" });
        ok.disabled = true;
        box.addEventListener("change", () => { ok.disabled = !box.checked; });
      }
      dlg.append(el("h2", { id: id + "-t", text: opts.title }),
        el("div", { id: id + "-b", class: "confirm-body" }, opts.body || []));
      if (box) dlg.append(el("label", { class: "check confirm-check", for: id + "-c" }, box, " ", opts.check));
      dlg.append(el("div", { class: "actions" }, cancel, ok));
      let done = false;
      function finish(value) {
        if (done) return;
        done = true;
        if (dlg.open) dlg.close();
        dlg.remove();
        resolve(value);
      }
      // Escape fires "cancel"; any other way of closing counts as no.
      dlg.addEventListener("cancel", (e) => { e.preventDefault(); finish(false); });
      dlg.addEventListener("close", () => finish(false));
      // Enter in the dialog must not confirm by accident: only a click or a
      // key press on the confirm button itself does.
      document.body.append(dlg);
      dlg.showModal();
      cancel.focus();
    });
  }

  // -- the key of this start (token) ----------------------------------------

  function readToken() {
    const tok = L.tokenFromHash(location.hash);
    if (tok) {
      sessionStorage.setItem(TOKEN_KEY, tok);
      // Take the key out of the address bar and of this history entry.
      history.replaceState(null, "", location.pathname + location.search);
    }
    app.token = sessionStorage.getItem(TOKEN_KEY);
    if (!app.token) setBanner("noToken");
    else if (app.banner === "noToken" || app.banner === "badToken") setBanner(null);
    return !!tok;
  }

  function setBanner(key) {
    app.banner = key;
    const box = document.getElementById("banner");
    box.hidden = !key;
    box.textContent = key ? t(key) : "";
  }

  // The state is kept, so that switching the language says it again at once
  // (renderStatic), not only at its next change.
  function setConn(state) {
    if (app.stopped) state = "stopped"; // nothing reconnects after "stop the server"
    app.conn = state;
    const box = document.getElementById("conn");
    box.textContent = state === "live" ? t("connLive") : state === "retry" ? t("connRetry")
      : state === "stopped" ? t("connStopped") : "";
    box.className = "conn conn-" + state;
  }

  // -- talking to the server ------------------------------------------------

  class ApiError extends Error {
    constructor(status, body, fallback) {
      super((body && body.error) || fallback || "HTTP " + status);
      this.status = status;
      this.body = body || {};
    }
  }

  async function api(method, path, body) {
    // After "stop the server" nothing is asked (and no "server gone" banner).
    if (app.stopped) throw new ApiError(0, null, t("serverStoppedTitle"));
    if (!app.token) {
      setBanner("noToken");
      throw new ApiError(401, null, t("noToken"));
    }
    const opts = { method, headers: { "X-Crewdesk-Token": app.token }, cache: "no-store",
      credentials: "omit" };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (e) {
      setBanner("serverGone");
      throw new ApiError(0, null, t("serverGone"));
    }
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (res.status === 401) setBanner("badToken");
    else if (app.banner === "serverGone") {
      setBanner(app.session && app.session.stale ? "serverStale" : null);
    }
    if (!res.ok) throw new ApiError(res.status, data);
    return data;
  }

  // -- runs list ------------------------------------------------------------

  function statusOf(r) {
    const d = r.driver || {};
    if (r.status === "unreadable") return ["statusUnreadable", "bad"];
    if (d.by === "elsewhere") return ["statusElsewhere", "away"];
    if (r.status === "finished") return ["statusFinished", "done"];
    if (r.status === "stopped") return ["statusStopped", "stopped"];
    if (r.status === "waiting") {
      // A run started with "@name" waits for the user's next message (a
      // pause like any other: counted, notified, ordered as waiting).
      const kind = r.pending ? r.pending.kind : r.pending_kind;
      if (d.by !== "here") return ["statusWaitingAway", "away"];
      return [kind === "message" ? "statusWaitingMessage" : "statusWaiting", "waiting"];
    }
    return d.by === "here" ? ["statusRunning", "running"] : ["statusInterrupted", "away"];
  }

  async function loadSession() {
    if (app.stopped || !app.token) return;
    let data;
    try {
      data = await api("GET", "/api/session");
    } catch (e) {
      return;
    }
    app.session = data;
    if (data && data.stale) {
      if (app.banner !== "noToken" && app.banner !== "badToken" && app.banner !== "serverGone") {
        setBanner("serverStale");
      }
    } else if (app.banner === "serverStale") {
      setBanner(null);
    }
  }

  async function loadRuns() {
    try {
      const data = await api("GET", "/api/runs");
      app.runs = data.runs;
      app.projects = data.projects || [];
      app.groups = data.groups || null;
    } catch (e) {
      return;
    }
    for (const r of app.runs) observe(r);
    app.noted = true; // from now on a new pause or end is news
    renderRuns();
  }

  // -- attention: unread marks, desktop notifications ------------------------
  //
  // A run asks for attention when it starts waiting on a new pause this page
  // can answer, when it ends, or when driving it here fails (see
  // L.attentionOf). Each such thing is taken note of once per tab. If the user
  // is not reading that run then, it gets an unread mark first; then a desktop
  // notification may be shown (L.notifyDecision), so a notification that is
  // not shown still leaves the mark. Reading the run clears both.

  function readJson(store, key, fallback) {
    try {
      const v = JSON.parse(store.getItem(key) || "null");
      return v === null ? fallback : v;
    } catch (e) {
      return fallback;
    }
  }

  function unreadMarks() {
    const v = readJson(sessionStorage, UNREAD_KEY, {});
    return v && typeof v === "object" && !Array.isArray(v) ? v : {};
  }

  function setUnread(id, mark) {
    const marks = unreadMarks();
    if (mark) marks[id] = mark;
    else delete marks[id];
    sessionStorage.setItem(UNREAD_KEY, JSON.stringify(L.bounded(marks, 200)));
  }

  function presence() {
    return { visible: !document.hidden, focused: document.hasFocus(),
      openRun: app.view === "run" && app.run ? app.run.id : null,
      lastInput: app.lastInput, now: Date.now() };
  }

  // What the page knows of a run in the shape of a runs-list row (the run on
  // screen is known from its live state, a little sooner than from the list).
  function rowOfState(st) {
    return { run_id: st.run_id, status: st.status, ended: !!st.end, request: st.request,
      pending_id: st.pending ? st.pending.id : null, driver: st.driver || {} };
  }

  function observe(row) {
    const d = row.driver || {};
    if (d.by === "here") app.drivenHere.add(row.run_id);
    const a = L.attentionOf(row);
    if (!a) return;
    const key = row.run_id + "|" + a.key;
    const noted = readJson(sessionStorage, NOTED_KEY, []);
    const list = Array.isArray(noted) ? noted : [];
    if (list.includes(key)) return;
    list.push(key);
    sessionStorage.setItem(NOTED_KEY, JSON.stringify(list.slice(-400)));
    if (!app.noted) return; // there when the page was opened: not news
    // An end or failure counts only for runs this tab saw driven here (a run
    // driven from a terminal says so there).
    if (a.kind !== "waiting" && !app.drivenHere.has(row.run_id)) return;
    if (!L.isReading(row.run_id, presence())) {
      setUnread(row.run_id, { kind: a.kind, at: Date.now() });
    }
    notify(row, a);
    renderRuns();
  }

  // The user reads the run on screen: clear its mark and its notifications.
  function checkRead() {
    const run = app.run;
    if (!run || app.view !== "run" || !L.isReading(run.id, presence())) return;
    closeNotes(run.id);
    if (unreadMarks()[run.id]) {
      setUnread(run.id, null);
      renderRuns();
    }
  }

  function onInput() {
    app.lastInput = Date.now();
    checkRead();
    timelinePresence();
  }

  function notifySupported() {
    return typeof window.Notification === "function";
  }

  function notifyPrefs() {
    const v = readJson(localStorage, NOTIFY_KEY, {});
    return { waiting: v.waiting !== false, ended: v.ended !== false };
  }

  function notify(row, a) {
    const supported = notifySupported();
    const ctx = Object.assign(presence(), { supported,
      permission: supported ? Notification.permission : "unsupported",
      prefs: notifyPrefs(), lastShown: app.lastShown });
    if (L.notifyDecision({ runId: row.run_id, kind: a.kind }, ctx) !== "show") return;
    const id = row.run_id;
    const title = a.kind === "waiting" ? t("notifyWaiting") : a.kind === "failed" ? t("notifyFailed")
      : row.status === "finished" ? t("notifyFinished") : t("notifyStopped");
    // Only the run's name or the first line of its request, cut short: never
    // file contents.
    const body = L.shortLine(runName(id) || row.request || "", 80) || t("runTitle", id);
    let n;
    try {
      n = new Notification(title, { body, tag: "crewdesk-" + id, lang: app.lang === "zh" ? "zh-CN" : "en" });
    } catch (e) {
      app.notifyProblem = e.message || String(e);
      renderNotify();
      return;
    }
    app.lastShown[id] = Date.now();
    const list = app.shownNotes.get(id) || [];
    list.push(n);
    app.shownNotes.set(id, list);
    n.onclick = () => {
      app.lastInput = Date.now(); // the user picked this run
      try { window.focus(); } catch (e) { /* the browser decides */ }
      if (!(app.view === "run" && app.run && app.run.id === id)) openRun(id);
      else checkRead();
      n.close();
    };
    n.onclose = () => {
      const left = (app.shownNotes.get(id) || []).filter((x) => x !== n);
      if (left.length) app.shownNotes.set(id, left);
      else app.shownNotes.delete(id);
    };
  }

  function closeNotes(id) {
    for (const n of app.shownNotes.get(id) || []) {
      try { n.close(); } catch (e) { /* already gone */ }
    }
    app.shownNotes.delete(id);
  }

  // Notification controls live in the top-bar menu: off until the user asks
  // for permission; then the two kinds can be toggled individually.
  function renderNotify() {
    const box = document.getElementById("notify");
    const toggle = document.getElementById("notify-toggle");
    box.replaceChildren(el("h2", { text: t("notifyTitle") }));
    const syncToggle = (state) => {
      if (!toggle) return;
      toggle.textContent = t("notifyShort");
      toggle.className = "ghost-btn" + (state ? " " + state : "");
    };
    if (!notifySupported()) {
      syncToggle("");
      box.append(el("p", { class: "muted small", text: t("notifyUnsupported") }));
      return;
    }
    const perm = Notification.permission;
    if (perm === "denied") {
      syncToggle("notify-warn");
      box.append(el("p", { class: "warn small", text: t("notifyDenied") }));
    } else if (perm !== "granted") {
      syncToggle(app.notifyProblem ? "notify-warn" : "");
      const ask = button(t("notifyAsk"), "", async () => {
        ask.disabled = true;
        try {
          await Notification.requestPermission();
        } catch (e) {
          app.notifyProblem = e.message || String(e);
        }
        renderNotify();
      });
      box.append(el("div", { class: "actions" }, ask), el("p", { class: "muted small", text: t("notifyAbout") }));
    } else {
      const prefs = notifyPrefs();
      const refreshDot = () => {
        const cur = notifyPrefs();
        syncToggle(app.notifyProblem ? "notify-warn" : (cur.waiting || cur.ended ? "notify-on" : ""));
      };
      refreshDot();
      for (const [kind, key] of [["waiting", "notifyKindWaiting"], ["ended", "notifyKindEnded"]]) {
        const box2 = el("input", { type: "checkbox", id: "notify-" + kind, checked: prefs[kind] });
        box2.addEventListener("change", () => {
          const now = notifyPrefs();
          now[kind] = box2.checked;
          localStorage.setItem(NOTIFY_KEY, JSON.stringify(now));
          refreshDot();
        });
        box.append(el("label", { class: "check notify-kind", for: "notify-" + kind }, box2, " ", t(key)));
      }
    }
    if (app.notifyProblem) box.append(el("p", { class: "warn small", text: t("notifyFailedToShow", app.notifyProblem) }));
  }

  // The runs waiting for an answer this page can give (driven here). The
  // run on screen counts by its live state, the others by the runs list.
  function waitingRuns() {
    const ids = new Set(app.runs.filter((r) => statusOf(r)[1] === "waiting").map((r) => r.run_id));
    const run = app.run;
    if (run && run.state) {
      if (statusOf(run.state)[1] === "waiting") ids.add(run.id);
      else ids.delete(run.id);
    }
    return ids;
  }

  function updateTitle() {
    const n = waitingRuns().size;
    document.title = n ? t("titleWaiting", n) : t("title");
  }

  // [[key, args], ...] from logic.js as text; key "" is args[0] itself.
  function partsText(parts, sep) {
    return parts.map(([k, a]) => (k ? t(k, ...a) : a[0])).join(sep);
  }

  function runCost(c) {
    return partsText(L.runCostParts(c, usd), " · ");
  }

  function runCostShort(c) {
    if (!c || !c.api_usd) return "";
    return c.unknown ? usd(c.api_usd) + " ?" : usd(c.api_usd);
  }

  // While the pointer is over the list or keyboard focus is in it, rows do
  // not move (new runs are added at the end); the order is applied when it
  // leaves. Rows are kept and updated in place, so focus stays on them.
  function listHeld() {
    return app.listHover || app.listFocus;
  }

  // Each run is shown under its project, projects outside or in folders.
  // Rows and group headers are kept and updated in place, and
  // moved only when their place changes, so focus stays on them. Taking out a
  // node that holds the focus fires "focusout" on the list, whose handler
  // renders again: that second render waits until this one is done.
  let rendering = false;
  let renderAgain = false;

  function renderRuns() {
    if (rendering) {
      renderAgain = true;
      return;
    }
    rendering = true;
    try {
      do {
        renderAgain = false;
        renderRunsNow();
      } while (renderAgain);
    } finally {
      rendering = false;
    }
  }

  function renderRunsNow() {
    const list = document.getElementById("runs");
    document.getElementById("runs-empty").hidden = app.runs.length > 0;
    const marks = unreadMarks();
    const byId = new Map(app.runs.map((r) => [r.run_id, r]));
    let ids = L.orderRuns(app.runs, marks, Date.now()).map((r) => r.run_id);
    if (listHeld() && app.shownOrder.length) {
      const kept = app.shownOrder.filter((id) => byId.has(id));
      ids = kept.concat(ids.filter((id) => !kept.includes(id)));
    }
    app.shownOrder = ids;
    if (app.revealPending && byId.has(app.revealPending)) {
      revealRun(app.revealPending);
      app.revealPending = null;
    }
    for (const [id, item] of app.runItems) {
      if (!byId.has(id)) {
        item.li.remove();
        app.runItems.delete(id);
      }
    }
    const total = { api_usd: 0, subscription_usd: 0, unknown: 0 };
    for (const r of app.runs) {
      if (r.cost) {
        total.api_usd += r.cost.api_usd;
        total.subscription_usd += r.cost.subscription_usd;
        total.unknown += r.cost.unknown;
      }
    }
    const tree = L.groupRuns(ids.map((id) => byId.get(id)), app.groups);
    app.lastTree = tree;
    const ctx = { marks, waiting: waitingRuns(), collapsed: collapsedMap(),
      labels: L.projectLabels(app.projects), info: new Map((app.projects || []).map((p) => [p.key, p])),
      tree, used: new Set() };
    const top = [];
    for (const f of tree.folders) top.push(folderNode(f, ctx));
    for (const p of tree.top) top.push(projectNode(p, ctx));
    if (tree.other.length) top.push(otherNode(tree.other, ctx));
    place(list, top);
    for (const [k, g] of app.groupItems) {
      if (!ctx.used.has(k)) {
        g.li.remove();
        app.groupItems.delete(k);
      }
    }
    const all = runCost(total);
    const box = document.getElementById("runs-total");
    box.hidden = !all;
    box.textContent = all ? t("costAllRuns", all) : "";
    renderGroupsProblem();
    document.getElementById("open-settings").classList.toggle("selected", app.view === "settings");
    if (app.view === "run" && app.run) {
      renderRunTitle(app.run);
      updateTabBadges(app.run);
    }
    updateTitle();
  }

  // One run's row.
  function runRow(r, marks) {
    const id = r.run_id;
    let item = app.runItems.get(id);
    if (!item) {
      const btn = el("button", { type: "button", class: "run-item", onclick: () => openRun(id) });
      item = { li: el("li", null, btn), btn };
      app.runItems.set(id, item);
    }
    const [key, cls] = statusOf(r);
    const selected = app.view === "run" && app.run && app.run.id === id;
    const name = runName(id);
    const cost = runCost(r.cost);
    const shortCost = runCostShort(r.cost);
    const mark = marks[id];
    item.li.className = selected ? "selected" : "";
    if (selected) item.btn.setAttribute("aria-current", "true");
    else item.btn.removeAttribute("aria-current");
    item.btn.dataset.runId = id;
    const tip = [name && r.request ? r.request : null, cost || null].filter(Boolean).join("\n");
    if (tip) item.btn.title = tip;
    else item.btn.removeAttribute("title");
    item.btn.replaceChildren(
      el("span", { class: "run-line" },
        mark ? el("span", { class: "unread-dot", role: "img", "aria-label": t("unreadLabel"),
          title: t("unread_" + mark.kind) }) : null,
        el("span", { class: "chip chip-" + cls, text: t(key) }),
        shortCost ? el("span", { class: "run-cost", text: shortCost }) : null),
      el("span", { class: "run-request" + (name ? " run-named" : ""), text: name || r.request || r.error || "" }));
    return item.li;
  }

  // Put ``nodes`` into ``parent`` in this order, moving only what is not in
  // its place already; anything else in ``parent`` is taken out.
  function place(parent, nodes) {
    let prev = null;
    for (const node of nodes) {
      const want = prev ? prev.nextSibling : parent.firstChild;
      if (node !== want) parent.insertBefore(node, want);
      prev = node;
    }
    let extra = prev ? prev.nextSibling : parent.firstChild;
    while (extra) {
      const next = extra.nextSibling;
      extra.remove();
      extra = next;
    }
  }

  let groupSeq = 0;

  // The header (a button that opens and closes the group, then its actions)
  // and the body of one folder ("f:ID"), project ("p:KEY") or the other runs ("o").
  function groupItem(gkey, kind) {
    let g = app.groupItems.get(gkey);
    if (g) return g;
    groupSeq += 1;
    const bodyId = "grp-" + groupSeq;
    const toggle = el("button", { type: "button", class: "group-toggle", "aria-controls": bodyId });
    const actions = el("span", { class: "group-actions" });
    const body = el("ul", { class: "group-body", id: bodyId });
    const li = el("li", { class: "group group-" + kind }, el("div", { class: "group-head" }, toggle, actions), body);
    toggle.addEventListener("click", () => {
      setCollapsed(gkey, !collapsedMap()[gkey]);
      renderRuns();
    });
    g = { li, toggle, actions, body, sig: null, actionsSig: null, empty: null };
    app.groupItems.set(gkey, g);
    return g;
  }

  // A closed group still says how many of its runs wait for you and whether
  // one is unread.
  function fillHead(g, gkey, name, title, runs, ctx) {
    ctx.used.add(gkey);
    const collapsed = !!ctx.collapsed[gkey];
    g.toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
    g.body.hidden = collapsed;
    const m = L.groupMarks(runs, ctx.marks, ctx.waiting);
    const sig = JSON.stringify([name, title, runs.length, collapsed, m.unread, m.waiting, app.lang]);
    if (g.sig === sig) return;
    g.sig = sig;
    if (title) g.toggle.title = title;
    else g.toggle.removeAttribute("title");
    g.toggle.replaceChildren(...[
      el("span", { class: "caret", "aria-hidden": "true", text: collapsed ? "▸" : "▾" }),
      el("span", { class: "group-name", text: name }),
      el("span", { class: "group-count", text: String(runs.length), title: t("groupCount", runs.length) }),
      collapsed && m.unread ? el("span", { class: "unread-dot", role: "img", "aria-label": t("groupUnread"),
        title: t("groupUnread") }) : null,
      collapsed && m.waiting ? el("span", { class: "chip chip-waiting", text: t("groupWaiting", m.waiting) }) : null,
    ].filter(Boolean));
  }

  // The buttons after a header, rebuilt only when they change (so a focused
  // one stays).
  function fillActions(g, sig, make) {
    if (g.actionsSig === sig) return;
    g.actionsSig = sig;
    g.actions.replaceChildren(...make());
  }

  function folderNode(f, ctx) {
    const gkey = "f:" + f.id;
    const g = groupItem(gkey, "folder");
    fillHead(g, gkey, f.name, t("folderTitle", f.name), L.folderRuns(f), ctx);
    fillActions(g, JSON.stringify([f.id, f.name, app.lang]), () => {
      const rename = button(t("renameFolder"), "", () => renameFolder(f, rename));
      const del = button(t("deleteFolder"), "", () => deleteFolder(f, del));
      rename.setAttribute("aria-label", t("renameFolderTitle", f.name));
      rename.title = t("renameFolderTitle", f.name);
      del.setAttribute("aria-label", t("deleteFolderLabel", f.name));
      del.title = t("deleteFolderLabel", f.name);
      return [rename, del];
    });
    const kids = f.projects.map((p) => projectNode(p, ctx));
    if (!kids.length) {
      g.empty = g.empty || el("li", { class: "muted small group-empty" });
      g.empty.textContent = t("emptyFolder");
      kids.push(g.empty);
    }
    place(g.body, kids);
    return g.li;
  }

  function projectNode(p, ctx) {
    const gkey = "p:" + p.key;
    const g = groupItem(gkey, "project");
    const label = ctx.labels[p.key] || p.key;
    const info = ctx.info.get(p.key) || {};
    const where = (info.workdirs || []).map((w, i) => (i === 0 ? t("projectPath", w) : t("projectEarlier", w)));
    fillHead(g, gkey, label, where.join("\n"), p.runs, ctx);
    const folders = groupsOk() ? app.groups.folders || [] : [];
    fillActions(g, JSON.stringify([p.key, label, folders.length > 0, app.lang]), () => {
      if (!folders.length) return [];
      const move = button(t("moveProject"), "", () => moveProject(p.key, label, move));
      move.setAttribute("aria-label", t("moveProjectTitle", label));
      move.title = t("moveProjectTitle", label);
      return [move];
    });
    place(g.body, p.runs.map((r) => runRow(r, ctx.marks)));
    return g.li;
  }

  function otherNode(runs, ctx) {
    const g = groupItem("o", "other");
    fillHead(g, "o", t("otherRuns"), "", runs, ctx);
    place(g.body, runs.map((r) => runRow(r, ctx.marks)));
    return g.li;
  }

  // -- folders and names ------------------------------------------------------
  //
  // Folders, which project is in which and the names of runs live in the
  // server's groups.json; every change is one request, and the answer is the
  // file as it is now. Which groups are collapsed is this browser's own.

  function groupsOk() {
    return !!(app.groups && app.groups.ok);
  }

  function runName(id) {
    return groupsOk() && app.groups.run_names ? app.groups.run_names[id] || "" : "";
  }

  // Human-readable label for a run (custom name or first line of request);
  // never falls back to a raw run_id.
  function runDisplayName(id) {
    const custom = runName(id);
    if (custom) return custom;
    const row = app.runs.find((r) => r.run_id === id);
    return row && row.request ? L.shortLine(row.request, 40) : "";
  }

  function limitOf(what, fallback) {
    const v = app.groups && app.groups.limits ? app.groups.limits[what] : undefined;
    return typeof v === "number" ? v : fallback;
  }

  function collapsedMap() {
    const v = readJson(localStorage, COLLAPSED_KEY, {});
    return v && typeof v === "object" && !Array.isArray(v) ? v : {};
  }

  function setCollapsed(gkey, on) {
    const m = collapsedMap();
    if (on) m[gkey] = 1;
    else delete m[gkey];
    const keep = {};
    for (const k of Object.keys(m).slice(-500)) keep[k] = 1;
    localStorage.setItem(COLLAPSED_KEY, JSON.stringify(keep));
  }

  // A run opened from a notification or when the page loads: open the
  // groups it is in.
  function revealRun(id) {
    const r = app.runs.find((x) => x.run_id === id);
    if (!r) return;
    if (!r.project) {
      setCollapsed("o", false);
      return;
    }
    setCollapsed("p:" + r.project, false);
    const fid = groupsOk() && app.groups.projects ? app.groups.projects[r.project] : null;
    if (fid) setCollapsed("f:" + fid, false);
  }

  function renderGroupsProblem() {
    const box = document.getElementById("groups-problem");
    const broken = !!(app.groups && !app.groups.ok);
    box.hidden = !broken;
    box.textContent = broken ? t("groupsBroken", app.groups.file || "", app.groups.error || "") : "";
    document.getElementById("new-folder").hidden = !groupsOk();
  }

  function showGroupsError(text) {
    const box = document.getElementById("groups-error");
    box.hidden = !text;
    box.textContent = text ? t("groupsFailed", text) : "";
  }

  // The words for a refused change: the page's own for the usual reasons,
  // else the server's (English, like the engine's).
  function groupsErrorText(e) {
    const code = e && e.body ? e.body.code : null;
    if (code && has("groupsErr_" + code)) return t("groupsErr_" + code);
    return (e && e.message) || String(e);
  }

  async function groupsOp(path, body) {
    const res = await api("POST", path, body);
    if (res && res.groups) app.groups = res.groups;
    showGroupsError(null);
    renderRuns();
    return res;
  }

  // An in-page dialog with one field, a line of text or a choice (like
  // askConfirm: Escape and "Cancel" change nothing). ``submit(value)`` makes
  // the change and resolves to null (done: the dialog closes) or to why not
  // (the dialog stays open and says so). Enter in the text sends it.
  function askField(opts) {
    return new Promise((resolve) => {
      dialogCount += 1;
      const id = "dlg-" + dialogCount;
      const dlg = el("dialog", { class: "confirm", "aria-labelledby": id + "-t" });
      const field = opts.choices
        ? el("select", { id: id + "-f" }, opts.choices.map((c) => el("option", { value: c.value, text: c.text,
          selected: c.value === opts.value })))
        : el("input", { type: "text", id: id + "-f", value: opts.value || "", autocomplete: "off",
          maxlength: opts.max ? String(opts.max) : undefined, spellcheck: "false" });
      const errorBox = el("div", { class: "error", role: "alert", hidden: true });
      const cancel = button(t("cancel"), "", () => finish(false));
      const ok = button(opts.confirm, "primary", () => send());
      dlg.append(...[el("h2", { id: id + "-t", text: opts.title }),
        el("label", { for: id + "-f" }, opts.label), field,
        opts.hint ? el("p", { class: "muted small", text: opts.hint }) : null,
        errorBox, el("div", { class: "actions" }, cancel, ok)].filter(Boolean));
      let done = false;
      let busy = false;
      async function send() {
        if (busy || done) return;
        busy = true;
        ok.disabled = true;
        let problem = null;
        try {
          problem = await opts.submit(field.value);
        } catch (e) {
          problem = groupsErrorText(e);
        }
        busy = false;
        ok.disabled = false;
        if (done) return;
        if (problem) {
          errorBox.hidden = false;
          errorBox.textContent = problem;
          field.focus();
          return;
        }
        finish(true);
      }
      function finish(value) {
        if (done) return;
        done = true;
        if (dlg.open) dlg.close();
        dlg.remove();
        if (opts.returnFocus && opts.returnFocus.isConnected) opts.returnFocus.focus();
        resolve(value);
      }
      if (!opts.choices) {
        field.addEventListener("keydown", (e) => {
          if (e.key === "Enter" && !e.isComposing) {
            e.preventDefault();
            send();
          }
        });
      }
      dlg.addEventListener("cancel", (e) => { e.preventDefault(); finish(false); });
      dlg.addEventListener("close", () => finish(false));
      document.body.append(dlg);
      dlg.showModal();
      field.focus();
      if (!opts.choices) field.select();
    });
  }

  function folderNameProblem(v, max) {
    const name = v.trim();
    if (!name) return t("folderNameEmpty");
    if (Array.from(name).length > max) return t("nameTooLong", max);
    return null;
  }

  function newFolder(from) {
    const max = limitOf("folder_name", 60);
    return askField({ title: t("newFolderTitle"), label: t("folderNameLabel"), hint: t("folderNameHint", max),
      max, confirm: t("createFolder"), value: "", returnFocus: from,
      submit: async (v) => {
        const problem = folderNameProblem(v, max);
        if (problem) return problem;
        try {
          await groupsOp("/api/folders", { name: v });
          return null;
        } catch (e) {
          return groupsErrorText(e);
        }
      } });
  }

  function renameFolder(f, from) {
    const max = limitOf("folder_name", 60);
    return askField({ title: t("renameFolderTitle", f.name), label: t("folderNameLabel"),
      hint: t("folderNameHint", max), max, confirm: t("saveName"), value: f.name, returnFocus: from,
      submit: async (v) => {
        const problem = folderNameProblem(v, max);
        if (problem) return problem;
        if (v.trim() === f.name) return null;
        try {
          await groupsOp("/api/folders/" + encodeURIComponent(f.id) + "/rename", { name: v });
          return null;
        } catch (e) {
          return groupsErrorText(e);
        }
      } });
  }

  async function deleteFolder(f, from) {
    // How many projects are in it now (the list may have changed since the
    // button was made).
    const shown = app.lastTree ? app.lastTree.folders.find((x) => x.id === f.id) : null;
    const n = (shown || f).projects.length;
    const ok = await askConfirm({ title: t("deleteFolderTitle", f.name),
      body: [el("p", { text: t("deleteFolderText", n) })], confirm: t("deleteFolderConfirm"), danger: true });
    if (!ok) return;
    try {
      await groupsOp("/api/folders/" + encodeURIComponent(f.id) + "/delete", {});
    } catch (e) {
      showGroupsError(groupsErrorText(e));
      if (from && from.isConnected) from.focus();
    }
  }

  function moveProject(key, label, from) {
    const folders = groupsOk() ? app.groups.folders || [] : [];
    const now = groupsOk() && app.groups.projects ? app.groups.projects[key] || "" : "";
    const choices = [{ value: "", text: t("moveOutside") }].concat(folders.map((f) => ({ value: f.id, text: f.name })));
    return askField({ title: t("moveProjectTitle", label), label: t("moveLabel"), choices, value: now,
      confirm: t("moveConfirm"), returnFocus: from,
      submit: async (v) => {
        if (v === now) return null;
        try {
          await groupsOp("/api/projects/move", { project: key, folder: v || null });
          return null;
        } catch (e) {
          return groupsErrorText(e);
        }
      } });
  }

  function renameRun(run, from) {
    const max = limitOf("run_name", 120);
    const now = runName(run.id);
    return askField({ title: t("renameRunTitle"), label: t("runNameLabel"), hint: t("runNameHint", max),
      max, confirm: t("saveName"), value: now, returnFocus: from,
      submit: async (v) => {
        if (Array.from(v.trim()).length > max) return t("nameTooLong", max);
        if (v.trim() === now) return null;
        try {
          await groupsOp("/api/runs/" + encodeURIComponent(run.id) + "/name", { name: v });
          return null;
        } catch (e) {
          return groupsErrorText(e);
        }
      } });
  }

  // The run's header: human-readable name or request; internal run_id lives
  // only in dataset attributes and window.crewdeskDebug().
  function renderRunTitle(run) {
    const dom = run.dom;
    if (!dom) return;
    const name = runName(run.id);
    const row = app.runs.find((r) => r.run_id === run.id);
    const req = (run.state && run.state.request) || (row && row.request) || "";
    const title = name || (req ? L.shortLine(req, 80) : t("runFallbackTitle"));
    if (dom.title.textContent !== title) dom.title.textContent = title;
    dom.title.dataset.runId = run.id;
    const st = run.state;
    const tip = [];
    if (req) tip.push(req);
    if (st && st.workdir) tip.push(t("project", st.workdir));
    if (st && st.started) tip.push(t("startedAt", new Date(st.started).toLocaleString()));
    if (tip.length) dom.title.title = tip.join("\n");
    else dom.title.removeAttribute("title");
    dom.rename.hidden = !groupsOk();
  }

  // -- views ----------------------------------------------------------------

  function view() {
    return document.getElementById("view");
  }

  function closeRun() {
    const run = app.run;
    if (!run) return;
    run.closed = true;
    if (run.abort) run.abort.abort();
    clearTimeout(run.timer);
    app.run = null;
    setConn("idle");
  }

  function renderView() {
    view().classList.toggle("is-run", !app.stopped && app.view === "run" && !!app.run);
    if (app.stopped) renderStopped();
    else if (app.view === "new") renderNew();
    else if (app.view === "run" && app.run) renderRunView(app.run);
    else if (app.view === "settings") renderSettings();
    else renderHome();
    renderRuns();
  }

  async function renderHome() {
    closeRun();
    if (app.stopped) {
      renderStopped();
      return;
    }
    app.view = "home";
    const box = view();
    const notice = el("div", { class: "banner login-notice", role: "status", hidden: true });
    app.loginNotice = notice;
    box.replaceChildren(notice);
    try {
      app.session = app.session || await api("GET", "/api/session");
      app.settings = await api("GET", "/api/settings");
    } catch (e) {
      box.append(el("p", { class: "error", text: e.message }));
      return;
    }
    if (app.view !== "home") return;
    const s = app.settings;
    box.append(el("h2", { text: t("team") }),
      el("div", { class: "home-meta muted small" }, t("dataFolder", app.session.home), " · ",
        t("settingsFile", s.settings_file)));
    const toSettings = el("div", { class: "actions" }, button(t("teamSettings"), "", () => openSettings()));
    if (!s.ok) {
      box.append(el("div", { class: "error" }, t("settingsProblem"), pre(s.error)),
        el("p", { text: t("settingsHint") }), toSettings);
      return;
    }
    box.append(el("p", { text: t("dispatcherIs", s.dispatcher || t("dispatcherNone")) }));
    const rows = s.members.map((m) => el("tr", null,
      el("td", { text: (typeof m.name === "string" && m.name.trim()) ? m.name.trim() : m.id }),
      el("td", { text: valueText("level", m.ceiling) }),
      el("td", { text: m.model || t("toolDefault") }),
      el("td", { text: m.effort ? valueText("effort", m.effort) : t("toolDefault") })));
    box.append(el("table", { class: "grid" },
      el("thead", null, el("tr", null, el("th", { text: t("colMember") }), el("th", { text: t("colCeiling") }),
        el("th", { text: t("colModel") }), el("th", { text: t("colEffort") }))),
      el("tbody", null, rows)));
    const result = el("div", { class: "checks" });
    const check = button(t("checkMembers"), "", () => loadChecks("fresh", result, check));
    box.append(el("div", { class: "actions" }, check, button(t("teamSettings"), "", () => openSettings())), result);
    // The start page checks the members by itself once per server start
    // (the server keeps the answer), not while a run is working.
    loadChecks("auto", result, check);
  }

  // -- member checks and signing in --------------------------------------------
  //
  // GET /api/check?MODE=1 (server.py Service.check): "fresh" checks again
  // (the buttons), "auto" takes the answer the server kept (the start page;
  // nothing is checked while a run is working), "cached" never checks (the
  // team page). The page only shows each tool's sign-in command; it never
  // runs one.
  async function loadChecks(mode, box, btn) {
    if (btn) btn.disabled = true;
    if (mode === "fresh" || (mode === "auto" && !app.checks)) {
      box.replaceChildren(el("p", { class: "muted", text: t("checking") }));
    } else if (app.checks) {
      renderChecks(box);
    }
    try {
      const c = await api("GET", "/api/check?" + mode + "=1");
      if (c.skipped === "busy") {
        // Nothing was checked: an earlier answer of this page stays, with the note under it.
        const note = el("p", { class: "muted", text: t("checkBusy") });
        if (app.checks) {
          renderChecks(box);
          box.append(note);
        } else box.replaceChildren(note);
      } else if (!c.skipped) {
        app.checks = c;
        renderChecks(box);
      } else if (app.checks) renderChecks(box);
      else box.replaceChildren();
    } catch (e) {
      box.replaceChildren(el("p", { class: "error", text: e.message }));
    }
    if (btn) btn.disabled = false;
    renderLoginNotice();
  }

  function renderChecks(box) {
    const c = app.checks;
    if (!c.ok) {
      box.replaceChildren(el("div", { class: "error" }, pre(c.error)));
      return;
    }
    const yn = (v) => (v === true ? t("yes") : v === false ? t("no") : t("unknown"));
    const at = typeof c.checked_at === "string" ? c.checked_at.replace("T", " ").slice(0, 19) : "";
    const parts = [el("table", { class: "grid" },
      el("thead", null, el("tr", null, ["colMember", "colInstalled", "colSignedIn", "colVersion",
        "colLevels", "colDetail"].map((k) => el("th", { text: t(k) })))),
      el("tbody", null, c.members.flatMap((m) => [m.missing
        ? el("tr", { class: "bad" }, el("td", { text: m.member }),
          el("td", { colspan: "5", text: t("noAdapter", m.adapter) }))
        : el("tr", { class: m.usable ? "" : "bad" }, el("td", { text: m.member }),
          el("td", { text: m.kind === "api" ? "—" : yn(m.installed) }),
          el("td", { text: yn(m.signed_in) }),
          el("td", { text: m.version || (m.kind === "api" ? "—" : "?") }),
          el("td", { text: m.levels.map((lv) => valueText("level", lv)).join(", ") || t("none") }),
          el("td", { text: m.detail || "" })), loginRow(m, box)])))];
    if (at) parts.push(el("p", { class: "muted small", text: t(c.cached ? "checkedAtCached" : "checkedAt", at) }));
    box.replaceChildren(...parts);
  }

  // The row under a member that tells how to sign in (signed out), or that
  // its state cannot be told (it can still be used); null for the others.
  function loginRow(m, box) {
    const cell = (...children) => el("tr", { class: "login" }, el("td", { colspan: "6" }, children));
    if (L.loginState(m) === "unknown") return cell(el("p", { class: "muted small", text: t("loginUnknown") }));
    const help = L.loginHelp(m);
    if (!help) return null;
    const again = button(t("checkAgain"), "small-btn", () => loadChecks("fresh", box, again));
    const s = app.session;
    // In WSL the terminal is the distribution's (said by the server, not guessed from the browser).
    const wsl = !!(s && s.wsl);
    const distro = wsl && typeof s.distro === "string" && s.distro ? s.distro : "";
    if (help.kind === "command") {
      const lead = !wsl ? t("loginRun") : distro ? t("loginRunWsl", distro) : t("loginRunWslAny");
      const other = help.note && has("loginNote_" + help.note) ? t("loginNote_" + help.note) : t("loginAlt");
      return cell(el("p", null, lead, " ", codeCopy(help.command), " ", again),
        help.alt ? el("p", { class: "small" }, other, " ", codeCopy(help.alt)) : null,
        el("p", { class: "muted small", text: t(help.verified ? "loginShownOnly" : "loginNotTried") }));
    }
    return cell(el("p", { text: t("loginEnv", help.env) }),
      el("ol", { class: "small" },
        wsl ? el("li", { text: distro ? t("loginEnvOpen", distro) : t("loginEnvOpenAny") }) : null,
        el("li", null, t("loginEnvProfile"), " ", el("code", { text: "export " + help.env + "=…" })),
        el("li", null, t("loginEnvChmod"), " ", codeCopy("chmod 600 ~/.profile")),
        el("li", { text: t("loginEnvRestart", t("stopServer")) })),
      el("p", { class: "small", text: t("loginEnvNoGit") }),
      el("p", { class: "muted small", text: t("loginEnvBashProfile") }),
      el("p", { class: "muted small", text: t("loginEnvTerminal") }),
      el("p", null, again));
  }

  // A command shown as code, with a button that copies it. If the browser
  // does not allow copying, the page says to select it by hand.
  function codeCopy(text) {
    const status = el("span", { class: "muted small", "aria-live": "polite" });
    const copy = button(t("copy"), "small-btn", async () => {
      try {
        await navigator.clipboard.writeText(text);
        status.textContent = t("copied");
      } catch (e) {
        status.textContent = t("copyFailed");
      }
    });
    return el("span", { class: "cmd" }, el("code", { text }), " ", copy, " ", status);
  }

  // The start page's notice: some members are signed out, and "got it" was
  // not clicked for this list of tools (kept in localStorage by adapter
  // name; the notice names the members). A check that finds every tool
  // signed in forgets the list, so a later sign-out shows it again.
  function renderLoginNotice() {
    const box = app.loginNotice;
    if (!box) return;
    const tools = L.signedOutTools(app.checks);
    if (app.checks && app.checks.ok && !tools.length) keepLoginNotice(null);
    if (!L.showLoginNotice(tools, keptLoginNotice())) {
      box.hidden = true;
      box.replaceChildren();
      return;
    }
    box.hidden = false;
    box.replaceChildren(el("span", { text: t("loginNoticeText", L.signedOutNames(app.checks).join(t("listSep"))) }), " ",
      button(t("loginNoticeOk"), "small-btn", () => {
        keepLoginNotice(L.loginNoticeKey(tools));
        renderLoginNotice();
      }));
  }

  // What "got it" was clicked for. A browser that does not let the page
  // read localStorage (it throws) counts as nothing kept; what this page
  // decided itself comes first.
  function keptLoginNotice() {
    if (app.loginNoticeKept !== undefined) return app.loginNoticeKept;
    try {
      return localStorage.getItem(LOGIN_NOTICE_KEY);
    } catch (e) {
      return null;
    }
  }

  // Keep (a string) or forget (null) the list; when localStorage cannot be
  // written, it holds for this page only.
  function keepLoginNotice(value) {
    app.loginNoticeKept = value;
    try {
      if (value === null) localStorage.removeItem(LOGIN_NOTICE_KEY);
      else localStorage.setItem(LOGIN_NOTICE_KEY, value);
    } catch (e) {
      // kept in this page only
    }
  }

  function openNew(project) {
    closeRun();
    app.view = "new";
    app.formError = null;
    if (project !== undefined) {
      app.form = { project, request: "", dispatcher: "", level: "", role: "",
        review: false, reviewer: "" };
    } else if (!app.form.project) {
      app.form.project = localStorage.getItem(PROJECT_KEY) || "";
    }
    renderView();
  }

  async function renderNew() {
    const box = view();
    const project = el("input", { type: "text", id: "f-project", value: app.form.project,
      spellcheck: "false", autocomplete: "off" });
    const dispatcher = el("select", { id: "f-dispatcher" });
    const reviewCheck = el("input", { type: "checkbox", id: "f-review",
      checked: !!app.form.review });
    const reviewer = el("select", { id: "f-reviewer", "aria-label": t("reviewerLabel") });
    const reviewerBox = el("label", { class: "small", hidden: !app.form.review },
      t("reviewerLabel"), " ", reviewer);
    const reviewHint = el("span", { class: "muted small", text: t("reviewHint") });
    const reviewRow = el("div", { class: "composer-row" },
      el("label", { class: "check", for: "f-review" }, reviewCheck, " ", t("reviewLabel")),
      reviewerBox, reviewHint);
    const syncReview = () => {
      const s = app.settings && app.settings.ok ? app.settings : {};
      const hasRole = !!s.has_review_role;
      reviewCheck.disabled = !hasRole && s.ok === true;
      if (!hasRole && s.ok === true) {
        reviewCheck.checked = false;
        reviewHint.textContent = t("reviewNoRoleHint");
      } else {
        reviewHint.textContent = t("reviewHint");
      }
      app.form.review = reviewCheck.checked;
      reviewerBox.hidden = !reviewCheck.checked;
    };
    reviewCheck.addEventListener("change", syncReview);
    reviewer.addEventListener("change", () => { app.form.reviewer = reviewer.value; });
    // The first message: the same box as during a run (DESIGN section 19).
    const settingsInfo = () => {
      const s = app.settings && app.settings.ok ? app.settings : { members: [] };
      const levels = {};
      for (const m of s.members) {
        if (Array.isArray(m.levels)) levels[m.id] = m.levels;
      }
      return { ids: s.members.map((m) => m.id), dispatcher: dispatcher.value || s.dispatcher,
        ceilings: Object.fromEntries(s.members.map((m) => [m.id, m.ceiling])), levels,
        checkRoles: s.check_roles || [] };
    };
    const mb = messageBox({ id: "f-request", rows: 8, value: app.form.request, start: true,
      info: settingsInfo, onSend: () => go.click(), onInput: (v) => { app.form.request = v; } });
    const request = mb.text;
    const errorBox = el("div", { class: "error", hidden: !app.formError, text: app.formError || "" });
    // The run starts at once with the models in the settings (0.1.0:
    // no review page before it); see startRun.
    const go = button(t("start"), "primary", async () => {
      if (go.disabled) return;
      const problem = mb.problem();
      if (problem) {
        errorBox.textContent = problem;
        errorBox.hidden = false;
        return;
      }
      const fields = mb.fields();
      app.form = { project: project.value, request: request.value, dispatcher: dispatcher.value,
        level: fields.level || "", role: fields.role || "",
        review: reviewCheck.checked, reviewer: reviewer.value, fields };
      go.disabled = true;
      go.textContent = t("starting");
      errorBox.hidden = true;
      const body = Object.assign({ project: app.form.project, request: app.form.request }, fields);
      if (app.form.dispatcher) body.dispatcher = app.form.dispatcher;
      if (app.form.review) body.review = app.form.reviewer || true;
      const again = (text) => {
        app.formError = text;
        errorBox.textContent = text;
        errorBox.hidden = !text;
        go.textContent = t("start");
        go.disabled = false;
      };
      let res;
      try {
        res = await startRun(body);
      } catch (e) {
        again(e.message);
        return;
      }
      if (!res) {
        again(t("gitInitDeclined"));
        return;
      }
      localStorage.setItem(PROJECT_KEY, app.form.project);
      app.form.request = "";
      app.form.review = false;
      app.form.reviewer = "";
      app.formError = null;
      openRun(res.run_id);
      loadRuns();
    });
    box.replaceChildren(el("h2", { text: t("newRunTitle") }),
      el("label", { for: "f-project", text: t("projectLabel") }), project,
      el("p", { class: "muted small", text: t("projectHint") }),
      el("label", { for: "f-request", text: t("requestLabel") }), mb.modes, mb.modeBox, request,
      el("div", { class: "composer-row" }, mb.hint, mb.levelBox, mb.roleBox),
      reviewRow,
      el("label", { for: "f-dispatcher", text: t("dispatcherLabel") }), dispatcher,
      errorBox,
      el("div", { class: "actions" }, go, button(t("cancel"), "", () => renderHome())));
    for (const k of ["input", "change"]) {
      project.addEventListener(k, () => { app.form.project = project.value; });
      request.addEventListener(k, () => { app.form.request = request.value; });
    }
    dispatcher.addEventListener("change", () => mb.refresh());
    project.focus();
    try {
      app.settings = await api("GET", "/api/settings");
    } catch (e) {
      return;
    }
    const s = app.settings;
    dispatcher.append(el("option", { value: "", text: s.ok && s.dispatcher
      ? t("dispatcherDefault", s.dispatcher) : t("dispatcherDefaultNone") }));
    reviewer.append(el("option", { value: "", text: t("reviewerAny") }));
    for (const m of (s.ok ? s.members : [])) {
      dispatcher.append(el("option", { value: m.id, text: m.id }));
      reviewer.append(el("option", { value: m.id, text: m.name && m.name !== m.id
        ? m.name + " (" + m.id + ")" : m.id }));
    }
    dispatcher.value = app.form.dispatcher || "";
    reviewer.value = app.form.reviewer || "";
    syncReview();
    mb.refresh();
    if (app.form.level && !mb.levelBox.hidden) mb.level.value = app.form.level;
    if (app.form.role && !mb.roleBox.hidden) mb.role.value = app.form.role;
  }

  // Starting a run (0.1.0): POST /api/runs at once, with the
  // models in the settings. The one question is git init: when the server
  // answers that the folder is not in a git repository (409,
  // "not_a_git_repo"), the page asks, and on yes sends the same request with
  // "init_git": true. Resolves to the server's answer, or null when the
  // user said no (nothing was started); other refusals are thrown.
  async function startRun(body) {
    try {
      return await api("POST", "/api/runs", body);
    } catch (e) {
      if (!L.needsGitInit(e.status, e.body)) throw e;
      const where = (e.body && e.body.project) || body.project;
      const ok = await askConfirm({ title: t("gitInitTitle"),
        body: [el("p", { text: t("gitNotRepo", where) }), el("p", { class: "muted small", text: t("gitInitText") })],
        confirm: t("gitInitConfirm") });
      if (!ok) return null;
      return api("POST", "/api/runs", Object.assign({}, body, { init_git: true }));
    }
  }

  // -- one run --------------------------------------------------------------

  function openRun(id) {
    closeRun();
    if (app.stopped) {
      renderView();
      return;
    }
    const prevRun = sessionStorage.getItem(RUN_KEY);
    app.view = "run";
    sessionStorage.setItem(RUN_KEY, id);
    app.revealPending = id; // open its folder and project in the list
    const tab = prevRun === id ? sessionStorage.getItem(TAB_KEY) : null;
    if (prevRun !== id) sessionStorage.removeItem(TAB_KEY);
    app.run = { id, lastSeq: 0, items: [], state: null, cards: new Map(), ended: false,
      closed: false, retry: 0, pendingKey: null, dom: null, abort: null, timer: null,
      draft: "", sending: false, // the message box
      tab: ["timeline", "changes", "cost", "kept"].includes(tab) ? tab : "timeline",
      history: true, newBelow: 0, changesKey: null, changes: null, ui: newChangesUi(),
      costTimer: null, costSeq: null, keptKey: null, keptOpen: new Map(), keptTotal: null,
      lastDispatch: null,
      // The timeline follows new content while the reader is at the bottom.
      follow: false, prevY: window.scrollY, markerSeq: null, markerDone: true, cardShownAt: 0 };
    renderView();
    startStream(app.run);
    checkRead();
  }

  function newChangesUi() {
    return { diffs: new Map(), notes: new Map() };
  }

  async function stopRun(run) {
    const ok = await askConfirm({ title: t("stopTitle"), body: [el("p", { text: t("stopConfirm") })],
      confirm: t("stop"), danger: true });
    if (ok) act(run, "stop");
  }

  function renderRunView(run) {
    const pendingBarText = el("span", { class: "pending-bar-text" });
    const pendingBarBtn = button(t("pendingBarJump"), "", () => jumpToPending(run));
    const dom = {
      title: el("h2"), status: el("span", { class: "chip" }),
      members: el("span", { class: "b-members" }),
      driver: el("div", { class: "driver", hidden: true }),
      resume: button(t("resume"), "primary small-btn", () => act(run, "resume")),
      stop: button(t("stop"), "danger small-btn", () => stopRun(run)),
      error: el("div", { class: "error", hidden: true }),
      pendingBar: el("div", { class: "pending-bar", role: "status", hidden: true },
        el("span", { class: "pending-bar-dot", "aria-hidden": "true" }), pendingBarText, pendingBarBtn),
      pendingBarText,
      pendingBarBtn,
      pending: el("section", { class: "pending ask", hidden: true, tabindex: "-1",
        "aria-labelledby": "pending-title" }),
      final: el("section", { class: "final", hidden: true }),
      plan: el("details", { class: "plan b-pin", hidden: true }),
      tabs: el("div", { class: "tabs", role: "tablist" }),
      tabBtns: {},
      timeline: el("div", { class: "timeline b-stream" }),
      changes: el("section", { class: "changes-view", role: "tabpanel" }),
      cost: el("section", { class: "cost-view", role: "tabpanel" }),
      kept: el("section", { class: "kept-view", role: "tabpanel" }),
      jump: button("", "jump-latest", () => jumpToLatest(run)),
      composer: buildComposer(run),
    };
    // Clicking "jump to latest" leaves keyboard focus where it was.
    dom.jump.addEventListener("mousedown", (e) => e.preventDefault());
    guardCard(run, dom.pending);
    dom.timelinePane = el("section", { class: "timeline-view", role: "tabpanel" }, dom.timeline, dom.pending, dom.composer.box);
    dom.resume.hidden = true;
    dom.stop.hidden = true;
    dom.jump.hidden = true;
    dom.rename = button(t("renameRun"), "small-btn", () => renameRun(run, dom.rename));
    dom.rename.setAttribute("aria-label", t("renameRun"));
    run.dom = dom;
    run.cards = new Map();
    run.lastGuard = null;
    run.lastDispatch = null;
    run.pendingKey = null;
    run.changesKey = null;
    run.keptKey = null;
    for (const [name, key] of [["timeline", "timeline"], ["changes", "tabChanges"], ["cost", "tabCost"],
      ["kept", "tabKept"]]) {
      const b = el("button", { type: "button", role: "tab", class: "tab", "data-tab": name, text: t(key) });
      b.addEventListener("click", () => showTab(run, name));
      dom.tabs.append(b);
      dom.tabBtns[name] = b;
    }
    const headBar = el("div", { class: "run-head-bar" },
      el("div", { class: "run-head-inner" },
        el("div", { class: "run-head" }, dom.title, dom.status, dom.members,
          el("div", { class: "run-head-actions" }, dom.rename, dom.resume, dom.stop)),
        dom.driver,
        dom.tabs, dom.pendingBar));
    headBar.dataset.runId = run.id;
    const content = el("div", { class: "run-content" },
      dom.error, dom.final, dom.plan,
      dom.timelinePane, dom.changes, dom.cost, dom.kept, dom.jump);
    view().classList.add("is-run");
    view().replaceChildren(headBar, content);
    renderRunTitle(run);
    for (const item of run.items) {
      const before = dom.timeline.childElementCount;
      renderItem(run, item);
      if (item.seq === run.markerSeq && dom.timeline.childElementCount > before) {
        dom.timeline.insertBefore(newMarker(), dom.timeline.children[before]);
      }
    }
    showTab(run, run.tab);
    if (run.state) applyState(run, run.state);
  }

  function jumpToPending(run) {
    if (!run.dom || run.dom.pending.hidden) return;
    if (run.tab !== "timeline") showTab(run, "timeline");
    run.follow = false;
    run.dom.pending.scrollIntoView({ block: "start" });
    run.prevY = window.scrollY;
    run.dom.pending.focus({ preventScroll: true });
    updateJump(run);
  }

  function renderRunMembers(run) {
    const dom = run.dom;
    const st = run.state;
    if (!dom || !dom.members || !st) return;
    const ids = Array.isArray(st.members) ? st.members : [];
    dom.members.replaceChildren(...ids.map((id) => avatar(id, id === st.dispatcher, true)));
  }

  function updateTabBadges(run) {
    const dom = run.dom;
    const st = run.state;
    if (!dom || !dom.tabBtns || !st) return;
    const steps = Array.isArray(st.steps) ? st.steps.length : 0;
    dom.tabBtns.changes.textContent = steps ? t("tabChangesCount", steps) : t("tabChanges");
    const row = app.runs.find((r) => r.run_id === run.id);
    const fullCost = row && row.cost ? runCost(row.cost) : "";
    const shortCost = row && row.cost ? runCostShort(row.cost) : "";
    dom.tabBtns.cost.textContent = shortCost ? t("tabCostAmount", shortCost) : t("tabCost");
    dom.tabBtns.cost.title = fullCost;
    const keptN = typeof run.keptTotal === "number" ? run.keptTotal
      : (typeof st.kept === "number" && st.kept > 0 ? st.kept : 0);
    dom.tabBtns.kept.textContent = keptN ? t("tabKeptCount", keptN) : t("tabKept");
  }

  // -- following the end of the timeline --------------------------------------
  //
  // While the reader is at the bottom (within L.FOLLOW_PX) the page follows
  // new entries; any scroll up by the user stops that; coming back to the
  // bottom resumes it. Away from the bottom, a "jump to latest" button says
  // how many entries came meanwhile, and a line marks where they begin (also
  // when they came while the page was hidden or not focused).

  function bottomDistance() {
    const doc = document.documentElement;
    return Math.max(0, doc.scrollHeight - (window.scrollY + window.innerHeight));
  }

  function attended() {
    return !document.hidden && document.hasFocus();
  }

  function scrollToBottom(run) {
    window.scrollTo(0, document.documentElement.scrollHeight);
    run.prevY = window.scrollY;
  }

  function jumpToLatest(run) {
    run.follow = true;
    run.newBelow = 0;
    scrollToBottom(run);
    if (attended()) run.markerDone = true;
    updateJump(run);
  }

  // Where the reader is, taken again (after the run so far was shown, or
  // after switching back to the timeline): at the bottom means following.
  function syncFollow(run) {
    run.prevY = window.scrollY;
    run.follow = bottomDistance() <= L.FOLLOW_PX;
    if (run.follow) run.newBelow = 0;
    updateJump(run);
  }

  function updateJump(run) {
    if (!run.dom) return;
    const show = run.tab === "timeline" && !run.history && L.showJump(run.follow, bottomDistance());
    run.dom.jump.hidden = !show;
    run.dom.jump.textContent = run.newBelow ? t("jumpLatestNew", run.newBelow) : t("jumpLatest");
    if (show && run.dom.composer && !run.dom.composer.box.hidden &&
        getComputedStyle(run.dom.composer.box).position === "sticky") {
      const rect = run.dom.composer.box.getBoundingClientRect();
      if (rect.height > 0 && rect.top < window.innerHeight && rect.bottom > 0) {
        run.dom.jump.style.bottom = (Math.ceil(window.innerHeight - rect.top) + 12) + "px";
      } else {
        run.dom.jump.style.bottom = "24px";
      }
    } else {
      run.dom.jump.style.bottom = "24px";
    }
  }

  function newMarker() {
    return el("div", { class: "new-marker", role: "separator", "aria-label": t("newMarkerLabel") },
      el("span", { text: t("newMarker") }));
  }

  // Mark where entries that came while the reader was away begin: one line
  // for each time away (the line of an earlier time is taken away).
  function placeMarker(run, node, seq) {
    if (run.markerSeq !== null && !run.markerDone) return;
    run.dom.timeline.querySelectorAll(".new-marker").forEach((m) => m.remove());
    run.dom.timeline.insertBefore(newMarker(), node);
    run.markerSeq = seq;
    run.markerDone = false;
  }

  // Back at the bottom with the page in front: the time away is over.
  function timelinePresence() {
    const run = app.run;
    if (run && run.follow && attended()) run.markerDone = true;
  }

  // -- answer cards (the "waiting for you" panel) ----------------------------
  //
  // A key held down (repeating Enter or Space) and any activation within
  // L.GUARD_MS of the card appearing are ignored, so that keys meant for
  // something else never answer it. Typing in its text fields is not touched.

  function isTextField(node) {
    if (!node || node.nodeType !== 1) return false;
    if (node.isContentEditable || node.tagName === "TEXTAREA" || node.tagName === "SELECT") return true;
    if (node.tagName !== "INPUT") return false;
    return !["checkbox", "radio", "button", "submit", "reset"].includes((node.type || "").toLowerCase());
  }

  function guardCard(run, box) {
    let spaceHeld = false;
    box.addEventListener("keydown", (e) => {
      if ((e.key !== "Enter" && e.key !== " ") || isTextField(e.target)) return;
      if (L.blockActivation(run.cardShownAt, performance.now(), e.repeat)) {
        e.preventDefault();
        e.stopPropagation();
        if (e.key === " ") spaceHeld = true;
      }
    }, true);
    box.addEventListener("keyup", (e) => {
      if (e.key !== " " || isTextField(e.target)) return;
      if (spaceHeld || L.blockActivation(run.cardShownAt, performance.now(), false)) {
        e.preventDefault();
        e.stopPropagation();
      }
      spaceHeld = false;
    }, true);
    box.addEventListener("click", (e) => {
      if (isTextField(e.target)) return;
      if (L.blockActivation(run.cardShownAt, performance.now(), false)) {
        e.preventDefault();
        e.stopPropagation();
      }
    }, true);
  }

  // Focus may move to a new card unless the user is typing or choosing
  // something elsewhere, or a confirmation is open.
  function mayFocusCard(box) {
    if (document.querySelector("dialog[open]")) return false;
    const a = document.activeElement;
    return !(a && a !== document.body && !box.contains(a) && isTextField(a));
  }

  function showTab(run, name) {
    run.tab = name;
    sessionStorage.setItem(TAB_KEY, name);
    const dom = run.dom;
    dom.tabs.querySelectorAll("button").forEach((b) => {
      const on = b.getAttribute("data-tab") === name;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    dom.timelinePane.hidden = name !== "timeline";
    dom.changes.hidden = name !== "changes";
    dom.cost.hidden = name !== "cost";
    dom.kept.hidden = name !== "kept";
    if (!run.history) syncFollow(run);
    if (run.state) refreshTabs(run, true);
  }

  // What the open tab shows is fetched again only when what it depends on
  // changed (``force`` when the tab was just opened).
  function refreshTabs(run, force) {
    const st = run.state;
    if (run.tab === "changes") {
      const d = st.driver || {};
      const key = JSON.stringify([st.steps, st.snapshot_count, st.snapshots_removed, !!st.end,
        d.by, !!d.busy, app.lang]);
      if (force || key !== run.changesKey) {
        run.changesKey = key;
        loadChanges(run);
      }
    } else if (run.tab === "cost") {
      if (force || run.costSeq !== st.last_seq) {
        run.costSeq = st.last_seq;
        clearTimeout(run.costTimer);
        run.costTimer = setTimeout(() => loadCost(run), force ? 0 : 1000);
      }
    } else if (run.tab === "kept") {
      // Fetched again when the dispatcher keeps one in this run; keeping and
      // removing on this page fetch it themselves.
      const key = JSON.stringify([st.kept || 0, !!st.end, app.lang]);
      if (force || key !== run.keptKey) {
        run.keptKey = key;
        loadKept(run);
      }
    }
  }

  async function act(run, what) {
    run.dom.error.hidden = true;
    try {
      await api("POST", `/api/runs/${encodeURIComponent(run.id)}/${what}`, {});
      if (run.ended || what === "resume") restartStream(run);
      loadRuns();
    } catch (e) {
      run.dom.error.textContent = t("errorPrefix") + e.message;
      run.dom.error.hidden = false;
    }
  }

  function restartStream(run) {
    if (run.closed) return;
    if (run.abort) run.abort.abort();
    clearTimeout(run.timer);
    run.ended = false;
    run.retry = 0;
    startStream(run);
  }

  // The event stream, read with fetch so that the key goes in a header.
  async function startStream(run) {
    if (run.closed || app.stopped) return;
    const ctrl = new AbortController();
    run.abort = ctrl;
    run.waitToken = false;
    let res;
    try {
      res = await fetch(`/api/runs/${encodeURIComponent(run.id)}/events?after=${run.lastSeq}`,
        { headers: { "X-Crewdesk-Token": app.token || "" }, cache: "no-store", credentials: "omit",
          signal: ctrl.signal });
    } catch (e) {
      if (!ctrl.signal.aborted) retryLater(run);
      return;
    }
    if (res.status === 401) {
      setBanner(app.token ? "badToken" : "noToken");
      setConn("retry");
      run.waitToken = true; // until a new key arrives (hashchange)
      return;
    }
    if (res.status === 404) {
      run.dom.error.textContent = t("noSuchRun");
      run.dom.error.hidden = false;
      return;
    }
    if (!res.ok || !res.body) {
      retryLater(run);
      return;
    }
    if (app.banner === "serverGone") setBanner(null);
    setConn("live");
    run.retry = 0;
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let i;
        while ((i = buf.indexOf("\n\n")) >= 0) {
          const chunk = buf.slice(0, i);
          buf = buf.slice(i + 2);
          handleEvent(run, chunk);
        }
      }
    } catch (e) {
      // aborted, or the connection broke
    }
    if (run.closed || ctrl.signal.aborted) return;
    if (run.ended) {
      setConn("idle");
      return;
    }
    retryLater(run);
  }

  function retryLater(run) {
    // After "stop the server" the page does not try again (and says so).
    if (run.closed || app.stopped) return;
    setConn("retry");
    const delay = Math.min(10000, 1000 * Math.pow(2, run.retry));
    run.retry += 1;
    clearTimeout(run.timer);
    run.timer = setTimeout(() => startStream(run), delay);
  }

  function handleEvent(run, chunk) {
    let event = "message";
    let data = "";
    for (const line of chunk.split("\n")) {
      if (!line || line.startsWith(":")) continue;
      const k = line.indexOf(":");
      const field = k < 0 ? line : line.slice(0, k);
      let value = k < 0 ? "" : line.slice(k + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (field === "event") event = value;
      else if (field === "data") data += (data ? "\n" : "") + value;
    }
    if (!data || run !== app.run) return;
    let obj;
    try { obj = JSON.parse(data); } catch (e) { return; }
    if (event === "record") addRecord(run, obj);
    else if (event === "state") {
      applyState(run, obj);
      if (run.history) {
        run.history = false; // records before the first state were the run so far
        syncFollow(run);
      }
    }
    else if (event === "end") run.ended = true;
    else if (event === "problem") {
      run.dom.error.textContent = t("errorPrefix") + obj.error;
      run.dom.error.hidden = false;
      run.ended = true;
    }
  }

  function addRecord(run, item) {
    if (item.seq <= run.lastSeq) return; // already shown (after a reconnect)
    run.lastSeq = item.seq;
    run.items.push(item);
    const tl = run.dom.timeline;
    const count = tl.childElementCount;
    renderItem(run, item);
    if (run.history || run.tab !== "timeline") return;
    const added = tl.childElementCount - count;
    if (added > 0) {
      if (!run.follow || !attended()) placeMarker(run, tl.children[count], item.seq);
      if (!run.follow) run.newBelow += added;
    }
    // At the bottom: follow (an entry that grew counts too).
    if (run.follow) scrollToBottom(run);
    updateJump(run);
  }

  function onScroll() {
    const run = app.run;
    if (!run || !run.dom || app.view !== "run") return;
    const y = window.scrollY;
    run.follow = L.followAfterScroll(run.follow, run.prevY, y, bottomDistance());
    run.prevY = y;
    if (run.follow) {
      run.newBelow = 0;
      timelinePresence();
    }
    updateJump(run);
  }

  function entry(kind, ts, metaParts, body) {
    return sysNotice(kind, ts, metaParts, body);
  }

  function sysNotice(kind, ts, metaParts, body) {
    const cls = kind === "guard" ? "sys sys-guard" : kind === "end" ? "sys sys-end" : "sys";
    const hideWho = kind === "engine" || kind === "end";
    if (hideWho && body && (!metaParts || !metaParts.length)) {
      return el("div", { class: cls + " sys-inline" }, el("div", { class: "sys-body" }, body), timeOf(ts));
    }
    const head = el("div", { class: "sys-head" }, hideWho ? null : who(kind), metaParts, timeOf(ts));
    return el("div", { class: cls }, head, body ? el("div", { class: "sys-body" }, body) : null);
  }

  function chatMsg(dir, cls, avatarNode, topParts, bodyNode, footNode) {
    const col = el("div", { class: "msg-col" },
      el("div", { class: "msg-top" }, topParts),
      bodyNode ? el("div", { class: "bubble " + cls }, bodyNode) : null,
      footNode || null);
    return el("div", { class: "msg msg-" + dir }, avatarNode, col);
  }

  function modelText(v) {
    if (v.model_reported === true && v.reported_model) return t("modelReported", v.reported_model);
    if (v.model_reported === false) return t("modelNotReported");
    return t("modelNotRecorded");
  }

  function modelMetaTag(v) {
    if (v.model_reported === true && v.reported_model && L.modelDiffers(v.model, v.reported_model)) {
      return tag(t("modelMismatch", v.reported_model, v.model), "warn");
    }
    return metaItem(modelText(v));
  }

  function endTags(v) {
    const out = [];
    if (v.status !== "ok") out.push(tag(t("failed").replace(/[:：]\s*$/, ""), "bad"));
    if (v.seconds !== null && v.seconds !== undefined) out.push(metaItem(t("duration", seconds(v.seconds))));
    out.push(modelMetaTag(v));
    // A member billed by subscription: only its tool's estimate, not counted.
    if (v.cost_usd !== null && v.cost_usd !== undefined) {
      out.push(metaItem(v.cost_counted === false ? t("costEstimateShort", usd(v.cost_usd)) : t("cost", num(v.cost_usd))));
    }
    return out;
  }

  function renderItem(run, item) {
    const v = item.view;
    if (!v) return;
    const tl = run.dom.timeline;
    const card = run.cards.get(v.assignment);
    switch (v.kind) {
      case "request": {
        run.lastDispatch = null;
        const revTag = v.review ? tag(typeof v.review === "string"
          ? t("reviewRequiredBy", v.review) : t("reviewRequired"), "by-you") : null;
        if (v.mode && v.mode !== "normal") {
          tl.append(chatMsg("out", "bubble-out", userAvatar(),
            [el("strong", { text: t("requestMode", modeWord(v.mode)) }),
              el("span", { class: "tags" }, revTag, tag(v.message, "aid")), timeOf(item.ts)],
            el("div", null, el("div", { class: "muted small", text: modeSummary(v) }), longText(v.text)), null));
          break;
        }
        const tags = v.to || revTag ? el("span", { class: "tags" },
          v.to && v.role ? tag(t("role", valueText("role", v.role))) : null,
          v.to ? tag(t("level", valueText("level", v.level)), "level-" + v.level) : null,
          revTag,
          v.to ? tag(v.message, "aid") : null) : null;
        tl.append(chatMsg("out", "bubble-out", userAvatar(),
          [el("strong", { text: v.to ? t("requestDirect", v.to) : t("request") }), tags, timeOf(item.ts)],
          longText(v.text), null));
        break;
      }
      case "message":
        run.lastDispatch = null;
        if (v.mode && v.mode !== "normal") {
          tl.append(chatMsg("out", "bubble-out", userAvatar(),
            [el("strong", { text: t("messageMode", modeWord(v.mode)) }),
              tag(v.message, "aid"), timeOf(item.ts)],
            el("div", null, el("div", { class: "muted small", text: modeSummary(v) }), longText(v.text)), null));
          break;
        }
        tl.append(chatMsg("out", "bubble-out", userAvatar(),
          [el("strong", { text: v.to ? t("messageDirect", v.to) : t("messagePlain") }),
            el("span", { class: "tags" },
              v.to && v.role ? tag(t("role", valueText("role", v.role))) : null,
              v.to ? tag(t("level", valueText("level", v.level)), "level-" + v.level) : null),
            tag(v.message, "aid"), timeOf(item.ts)],
          longText(v.text), null));
        break;
      case "mode":
        if (v.event === "verdict" || v.event === "split_plan") {
          run.lastDispatch = null;
          const m = modeEntry(item, v);
          tl.append(m);
        } else {
          tl.append(modeEntry(item, v));
        }
        break;
      case "config": {
        run.debugConfig = v;
        const extra = [v.dispatcher_model, v.dispatcher_effort ? valueText("effort", v.dispatcher_effort) : null]
          .filter(Boolean).join(" / ");
        const disp = extra ? v.dispatcher + " (" + extra + ")" : v.dispatcher;
        const others = (v.members || []).filter((id) => id !== v.dispatcher);
        const line = others.length ? t("teamBrief", disp, others.join(t("listSep"))) : t("teamBriefSolo", disp);
        tl.append(sysNotice("engine", item.ts, [], el("span", { class: "small", text: line })));
        break;
      }
      case "project_record": {
        run.debugProjectRecord = v;
        if (v.kept && v.kept.length) {
          const names = v.kept.map((k) => k.name).join(t("listSep"));
          const body = el("span", { class: "small", text: t("keptContextLine", names) });
          if (v.kept_left_out) {
            body.append(" ", el("span", { class: "muted", text: t("recordKeptLeftOut", v.kept_left_out) }));
          }
          tl.append(sysNotice("engine", item.ts, [], body));
        }
        break;
      }
      case "dispatch_start": {
        const status = el("span", { class: "elapsed", "data-since": item.ts });
        const label = el("strong", { text: t("thinking", v.member) });
        const stepBadge = v.step ? stepTag(v) : null;
        const metaRow = el("span", { class: "tags" },
          stepBadge,
          status, tag(t("notRunning"), "stalled"));
        const detailsBody = el("div", { class: "meta-details-body" },
          tag(v.assignment, "aid"),
          tag(t("modelAsked", v.model || t("toolDefault"))));
        const details = el("details", { class: "meta-details" },
          el("summary", { text: t("detailsToggle") }), detailsBody);
        const foot = el("div", { class: "msg-foot" }, metaRow, details);
        const decisionArea = el("div", { class: "decision-area" });
        const body = el("div", null, decisionArea);
        const node = chatMsg("in", "bubble-disp", avatar(v.member, true, false),
          [label, timeOf(item.ts)], body, foot);
        tl.append(node);
        const rec = { label, tags: metaRow, status, body, decisionArea, detailsBody, steps: null,
          assignment: v.assignment, member: v.member, hasDecision: false };
        run.cards.set(v.assignment, rec);
        run.lastDispatch = rec;
        break;
      }
      case "work_start": {
        run.lastDispatch = null;
        const status = el("span", { class: "elapsed", "data-since": item.ts });
        const levelTag = tag(t("level", valueText("level", v.level)), "level-" + v.level);
        const tags = el("span", { class: "tags" },
          levelTag, tag(t("working"), "running"), status, tag(t("notRunning"), "stalled"));
        const detailsBody = el("div", { class: "meta-details-body" },
          tag(v.assignment, "aid"),
          tag(t("modelAsked", v.model || t("toolDefault"))),
          v.effort ? tag(t("effort", valueText("effort", v.effort))) : null);
        const details = el("details", { class: "meta-details" },
          el("summary", { text: t("detailsToggle") }), detailsBody);
        const foot = el("div", { class: "msg-foot" }, tags, details);
        const steps = el("ol", { class: "steps" });
        const stepsBox = el("details", { class: "progress", hidden: true }, el("summary"), steps);
        const last = el("div", { class: "muted small last-step" });
        const briefNode = v.brief && !v.message
          ? el("details", { class: "brief-box" },
            el("summary", { text: t("briefFrom") }), pre(v.brief, "small")) : null;
        const body = el("div", null,
          briefNode,
          v.attach && v.attach.length ? el("div", { class: "muted small", text: t("attached", v.attach.join(", ")) }) : null,
          v.covers && v.covers.length ? el("div", { class: "small", text: t("coversSteps", v.covers.join(t("listSep"))) }) : null,
          last, stepsBox);
        tl.append(chatMsg("in", "bubble-member", avatar(v.member, false, false),
          [el("strong", { text: memberName(v.member) }),
            v.step ? stepTag(v) : v.message ? tag(t("assignedByYou", v.message), "by-you") : null,
            partTag(v.part), !v.step && v.role ? tag(t("role", valueText("role", v.role))) : null,
            timeOf(item.ts)],
          body, foot));
        run.cards.set(v.assignment, { tags, status, body, steps, stepsBox, last, detailsBody, levelTag });
        break;
      }
      case "step":
        if (card && card.steps) {
          card.steps.append(el("li", { text: v.text }));
          card.stepsBox.hidden = false;
          card.stepsBox.firstChild.textContent = t("progress", card.steps.childElementCount);
          card.last.textContent = v.text;
        }
        break;
      case "file":
        if (card) card.body.append(el("div", { class: "small", text: t("changedFile", v.path) }));
        break;
      case "agent_error":
        if (card) card.body.append(el("div", { class: "error small" }, (v.category ? v.category + ": " : ""), v.text || "",
          categoryNote(v.category)));
        break;
      case "dispatch_end":
        if (card) {
          card.status.remove();
          card.label.textContent = t("decided", memberName(v.member));
          card.tags.replaceChildren(...(v.step ? [stepTag(v)] : []), ...endTags(v));
          if (v.error) card.body.append(el("div", { class: "error" }, t("failed"), v.error, categoryNote(v.error_category)));
          if (card.detailsBody) {
            if (v.input_tokens || v.output_tokens) {
              card.detailsBody.append(tag(t("tokens", v.input_tokens, v.output_tokens)));
            }
            if (v.final) {
              card.detailsBody.append(el("details", { class: "long" }, el("summary", { text: t("fullReply") }),
                pre(v.final)));
            }
          } else if (v.final) {
            card.body.append(el("details", { class: "long" }, el("summary", { text: t("fullReply") }),
              pre(v.final)));
          }
        }
        break;
      case "work_end":
        if (card) {
          card.status.remove();
          card.tags.querySelectorAll(".running, .stalled").forEach((node) => node.remove());
          card.tags.append(...endTags(v));
          if (card.detailsBody && (v.input_tokens || v.output_tokens)) {
            card.detailsBody.append(tag(t("tokens", v.input_tokens, v.output_tokens)));
          }
          if (card.last) card.last.textContent = "";
          if (v.error) card.body.append(el("div", { class: "error" }, t("failed"), v.error, categoryNote(v.error_category)));
          if (v.final) {
            card.body.append(el("div", { class: "labelled" }, el("div", { class: "label", text: t("finalReply") }),
              longText(v.final)));
          }
          if (L.canKeep(v)) card.body.append(keepButton(run, v));
        }
        break;
      case "kept":
        tl.append(sysNotice("dispatcher", item.ts, [el("strong", { text: t("keptLine", v.name) }),
          tag(v.assignment, "aid")], el("div", { class: "muted small", text: t("keptLineBody", v.assignment, v.member, v.name) })));
        break;
      case "decision": {
        const dec = v.decision || {};
        const decBody = el("div", { class: "decision-block" });
        let head;
        if (v.action === "assign") {
          head = el("div", { class: "decision-head" },
            el("strong", { text: t("assigns", dec.to) }),
            tag("@" + dec.to, "mention"),
            el("span", { class: "tags" },
              partTag(dec.part), dec.role ? tag(t("role", valueText("role", dec.role))) : null,
              tag(t("level", valueText("level", dec.level)), "level-" + dec.level),
              dec.model ? tag(t("modelAsked", dec.model)) : null, dec.effort ? tag(t("effort", valueText("effort", dec.effort))) : null));
          decBody.append(head);
          if (dec.say) decBody.append(pre(dec.say, "say"));
          if (dec.brief) {
            decBody.append(el("details", { class: "brief-box" },
              el("summary", { text: t("briefFrom") }), pre(dec.brief, "small")));
          }
          if (dec.attach && dec.attach.length) decBody.append(el("div", { class: "muted small", text: t("attached", dec.attach.join(", ")) }));
          if (dec.covers && dec.covers.length) decBody.append(el("div", { class: "small", text: t("coversSteps", dec.covers.join(t("listSep"))) }));
        } else if (v.action === "ask_user") {
          head = el("div", { class: "decision-head" }, el("strong", { text: t("asks", (v.questions || []).length) }));
          decBody.append(head);
          if (dec.say) decBody.append(pre(dec.say, "say"));
          decBody.append(el("ol", { class: "questions" }, (v.questions || []).map((q) => el("li", null,
            el("span", { class: "qid", text: q.id }), " ", q.question,
            q.options.length ? el("div", { class: "muted small", text: q.options.join(" / ") }) : null,
            q.why ? el("div", { class: "muted small" }, t("whyAsked"), q.why) : null))));
        } else {
          head = el("div", { class: "decision-head" }, el("strong", { text: t("wantsFinish") }));
          decBody.append(head);
          if (dec.say) decBody.append(pre(dec.say, "say"));
        }
        if (dec.keep && dec.keep.length) {
          decBody.append(el("div", { class: "small", text: t("decisionKeeps", dec.keep.map((k) =>
            t("keepItem", k.step, k.name)).join(t("listSep"))) }));
        }
        if (L.canMergeDecision(run.lastDispatch, v)) {
          run.lastDispatch.hasDecision = true;
          run.lastDispatch.decisionArea.append(decBody);
        } else {
          tl.append(chatMsg("in", "bubble-disp", avatar(run.state ? run.state.dispatcher || "" : "", true, false),
            [el("strong", { text: t("dispatcherBadge") }), timeOf(item.ts)], decBody, null));
        }
        break;
      }
      case "guard": {
        if (run.lastDispatch && !run.lastDispatch.hasDecision) {
          const ld = run.lastDispatch;
          ld.hasDecision = true;
          ld.label.textContent = t("dispatchEndedNoDecision", memberName(ld.member));
          ld.decisionArea.append(el("div", { class: "muted small", text: t("dispatchNoDecision") }));
        }
        run.lastDispatch = null;
        const why = explained(L.guardExplain(v), v.text);
        const notice = sysNotice("guard", item.ts, [tag(v.rule, "rule"),
          tag(has("guardOutcome_" + v.outcome) ? t("guardOutcome_" + v.outcome) : v.outcome, "outcome-" + v.outcome),
          v.message ? tag(t(v.outcome === "reject" ? "guardRefusedMessage" : "guardAboutMessage", v.message), "by-you") : null,
          v.step ? tag(t("stepOf_" + v.step)) : null],
        why);
        tl.append(notice);
        // Its pause comes next and says the rest (see L.guardPauseFields).
        run.lastGuard = { seq: item.seq, v, why, head: notice.querySelector(".sys-head") };
        break;
      }
      case "paused": {
        run.lastDispatch = null;
        const g = run.lastGuard && run.lastGuard.seq === item.seq - 1 ? run.lastGuard : null;
        const both = g ? L.guardPauseFields(g.v, v) : null;
        if (both && g && g.head) {
          // Fold the pause into the guard notice just above instead of repeating it.
          const why = explained(L.pauseExplain(both), g.v.text);
          g.why.replaceWith(why);
          g.why = why;
          const timeNode = g.head.querySelector(".time");
          const pauseTag = el("strong", { text: t("pausedLine") });
          const aidTag = tag(v.pause, "aid");
          if (timeNode) {
            g.head.insertBefore(pauseTag, timeNode);
            g.head.insertBefore(aidTag, timeNode);
          } else {
            g.head.append(pauseTag, aidTag);
          }
          run.lastGuard = null;
          break;
        }
        if (both) {
          // The guard line just above is explained again, as the card is.
          const why = explained(L.pauseExplain(both), g.v.text);
          g.why.replaceWith(why);
          g.why = why;
        }
        tl.append(sysNotice(kindOf(v.who) === "guard" ? "guard" : "engine", item.ts,
          [el("strong", { text: t("pausedLine") }), tag(v.pause, "aid")],
          explained(L.pauseExplain(both || Object.assign({}, v, { kind: v.pause_kind })), v.text)));
        break;
      }
      case "answer":
        run.lastDispatch = null;
        tl.append(chatMsg("out", "bubble-out", userAvatar(),
          [el("strong", { text: t("answerTo", v.question_id) }), timeOf(item.ts)],
          el("div", null, v.question ? el("div", { class: "muted small", text: v.question }) : null, pre(v.text)), null));
        break;
      case "reply": {
        run.lastDispatch = null;
        const label = (has("choice_" + v.choice) ? t("choice_" + v.choice) : v.choice) +
          (v.value !== null && v.value !== undefined ? " " + num(v.value) : "") +
          (v.pick ? " " + v.pick : "");
        const parts = v.parts ? el("ol", { class: "small" }, v.parts.map((x) => el("li", null, "@" + x.member + ": ", x.text))) : null;
        // The proposed parts the user left empty: the dispatcher
        // and the members are told not to do that work.
        const removed = (v.removed || []).length ? el("div", { class: "small removed-parts" },
          el("div", { class: "muted", text: t("splitRemovedLine") }),
          el("ul", null, v.removed.map((x) => el("li", null, "@" + x.member + ": ", x.text)))) : null;
        tl.append(chatMsg("out", "bubble-out", userAvatar(),
          [el("strong", { text: t("youChose", label) }), timeOf(item.ts)],
          v.text || parts || removed ? el("div", null, parts, removed, v.text ? pre(v.text) : null) : null, null));
        break;
      }
      case "resumed":
        run.lastDispatch = null;
        tl.append(sysNotice("engine", item.ts, [el("strong", { text: t("resumedLine") })], null));
        break;
      case "end": {
        run.lastDispatch = null;
        const facts = checkFacts(v.checks);
        tl.append(sysNotice("end", item.ts,
          [el("strong", { text: v.status === "finished" ? t("endFinished") : t("endStopped") })],
          v.text || facts ? el("div", null, v.text ? longText(v.text) : null, facts) : null));
        break;
      }
      case "note":
        tl.append(sysNotice(kindOf(v.who), item.ts, [], explained(L.noteExplain(v), v.text, "small")));
        break;
      default:
        tl.append(sysNotice(kindOf(v.who), item.ts, [], pre(v.text, "small")));
    }
  }

  // An engine reason with the page's own explanation above it (when the
  // page knows the kind of pause or the guard rule): the engine's English
  // text stays below in a smaller line, so nothing is lost.
  function explained(why, text, cls) {
    if (!why || !has(why[0])) return pre(text, cls);
    // A level is shown in the page's words.
    const args = why[1].map((x, i) => (i === 1 && ["why_write_approval", "why_write_approval_race", "why_level_ceiling", "why_self_assign"].includes(why[0])
      && has("level_" + x) ? t("level_" + x) : x));
    return el("div", { class: "explained" }, el("p", { class: "why", text: t(why[0], ...args) }),
      el("div", { class: "engine-text small muted" }, el("span", { class: "label", text: t("engineText") }),
        pre(text, "small " + (cls || ""))));
  }

  // The reviews and tests the engine recorded from the log when the run
  // finished, one line each under the report: "a9 Review · Codex（codex）·
  // 检查 a5 · 完成"; a step that checked none of the run's changes says so.
  // Null when there were none.
  function checkFacts(facts) {
    if (!facts || !facts.length) return null;
    return el("div", { class: "labelled" }, el("div", { class: "label", text: t("checkFactsTitle") }),
      el("ul", { class: "small" }, facts.map((f) => el("li", { text: [f.step + " " + valueText("role", f.role),
        t("factMember", f.name, f.member)]
        .concat(f.covers && f.covers.length ? [t("factCovers", f.covers.join(t("listSep")))]
          : f.checked_nothing ? [t("factNothing")] : [])
        .concat([f.status === "ok" ? t("factOk") : t("factFailed", f.error || "?")])
        .concat(f.no_tool_activity ? [t("factNoToolActivity")] : []).join(" · ") }))));
  }

  function kindOf(w) {
    return ["user", "dispatcher", "member", "guard", "engine"].includes(w) ? w : "engine";
  }

  // -- debates, races and splits in the timeline -------------------------------

  function stepTag(v) {
    const [key, args] = L.stepLabel(v);
    if (!key) return null;
    const words = key === "step_debate" ? [args[0], args[1] ? t("stance_" + args[1]) : ""] : args;
    return tag(t(key, ...words) + (v.message ? " · " + v.message : ""), "by-you");
  }

  // A debate, race or split in the middle of a sentence: lower case in
  // English ("your split m3"), the button's word at the start of one.
  function modeWord(mode) {
    return has("modeWord_" + mode) ? t("modeWord_" + mode) : t("mode_" + mode);
  }

  // Which part of the approved split an assignment carries out (the
  // dispatcher's "part": n). Null when it names none.
  function partTag(part) {
    return Number.isInteger(part) && part > 0 ? tag(t("splitPartTag", part), "by-you") : null;
  }

  // The page's own words for a kind of member error (L.errorCategoryKey),
  // under the error itself; nothing for a kind it has nothing to add to.
  function categoryNote(category) {
    const key = L.errorCategoryKey(category);
    return key ? el("div", { class: "category-note small", text: t(key) }) : null;
  }

  // One line saying what a debate, race or split is (its members and choices).
  function modeSummary(m) {
    const at = (ids) => (ids || []).map((x) => "@" + x).join(t("listSep"));
    if (m.mode === "debate") {
      return t("summary_debate", (m.members || []).map((x, i) => t("stanceMember", x, t("stance_" + L.stanceOf(i)))).join(t("listSep")));
    }
    if (m.mode === "race") {
      return t("summary_race", at(m.members), t("level_" + (m.level || "edit")),
        m.comparer ? "@" + m.comparer : t("comparerNobodyShort"));
    }
    if (m.mode === "split") {
      if (m.split === "user") return t("summary_split_user", (m.parts || []).map((p) => "@" + p.member).join(t("listSep")));
      return t("summary_split_dispatcher");
    }
    return m.mode || "";
  }

  function modeEntry(item, v) {
    const head = [el("strong", { text: t("modeEvent_" + v.event, t("mode_" + (v.mode || "normal")), v.message) }),
      tag(v.message, "aid")];
    let body = null;
    if (v.event === "verdict") {
      body = el("div", null, longText(v.text, "say"), (v.questions || []).length
        ? el("ol", { class: "questions" }, v.questions.map((q) => el("li", null,
          el("span", { class: "qid", text: q.id }), " ", q.question,
          q.options.length ? el("div", { class: "muted small", text: q.options.join(" / ") }) : null)))
        : null);
    } else if (v.event === "split_plan") {
      body = el("div", null, v.text ? pre(v.text, "say") : null,
        el("ol", null, (v.parts || []).map((x) => el("li", null, el("strong", { text: "@" + x.member }), " ", x.text))));
    } else if (v.event === "pick_refused") {
      body = el("div", null, pre(v.text),
        (v.conflicts || []).length ? el("ul", { class: "small" }, v.conflicts.map((c) => el("li", null, c.path + ": " + c.why))) : null);
    } else if (v.event === "restore_failed") {
      body = el("div", null, el("div", { class: "small", text: t("restoreFailedAfter", v.racer) }), pre(v.text));
    } else if (v.event === "ended") {
      head[0].textContent = t("modeEnded_" + v.outcome, t("mode_" + (v.mode || "normal")), v.message);
      body = el("div", null, v.pick ? el("div", { text: t("modeKept", v.pick) }) : null, v.text ? pre(v.text, "small") : null);
    }
    if (v.event === "verdict" || v.event === "split_plan") {
      return chatMsg("in", "bubble-disp", avatar(runStateDispatcher(), true, false),
        [head[0], tag(v.message, "aid"), timeOf(item.ts)], body, null);
    }
    return sysNotice(kindOf(v.who), item.ts, head, body);
  }

  function runStateDispatcher() {
    return (app.run && app.run.state && app.run.state.dispatcher) || "";
  }

  function applyState(run, st) {
    const before = run.state;
    run.state = st;
    if (!run.dom) return;
    const [key, cls] = statusOf(st);
    run.dom.status.textContent = t(key);
    run.dom.status.className = "chip chip-" + cls;
    renderRunTitle(run);
    // A step without an end is only "running" while this server works on it.
    run.dom.timeline.classList.toggle("idle", !!st.end || !(st.driver && st.driver.by === "here" && st.driver.busy));
    renderRunMembers(run);
    updateTabBadges(run);
    renderDriver(run);
    renderPending(run);
    renderPlan(run);
    renderFinal(run);
    renderComposer(run);
    refreshTabs(run, false);
    updateTitle();
    observe(rowOfState(st));
    if (!before || before.status !== st.status || JSON.stringify(before.driver) !== JSON.stringify(st.driver)) {
      loadRuns();
    }
  }

  function renderDriver(run) {
    const st = run.state;
    const d = st.driver || {};
    const box = run.dom.driver;
    box.replaceChildren();
    box.hidden = true;
    const ended = !!st.end;
    run.dom.resume.hidden = ended || d.by !== "nobody" || !st.dispatch_run;
    run.dom.stop.hidden = ended || d.by === "elsewhere" || !st.dispatch_run;
    run.dom.stop.disabled = !!d.stopping;
    // An ended run says nothing here, even while the server still holds it
    // for a moment after writing its end.
    if (ended) return;
    if (d.by === "here") {
      if (d.stopping) box.append(el("span", { text: t("driverStopping") }));
      else if (d.busy) box.append(el("span", { class: "busy", text: t("driverBusy") }));
    } else if (d.by === "elsewhere") {
      box.append(el("span", { class: "warn", text: t("driverElsewhere", d.pid || "?") }));
    } else if (d.by === "nobody") {
      box.append(el("span", { text: t("driverNobody") }));
      if (d.error) box.append(el("div", { class: "error" }, t("driverError"), " ", d.error));
    }
    box.hidden = !box.childNodes.length;
  }

  function seenPauses() {
    try {
      const v = JSON.parse(sessionStorage.getItem(SEEN_KEY) || "[]");
      return Array.isArray(v) ? v : [];
    } catch (e) {
      return [];
    }
  }

  function pauseKind(p) {
    if (p.kind === "race") return t("kindRace");
    if (p.kind === "split") return t("kindSplit");
    if (p.kind === "mode") return t("kindMode");
    if (p.kind === "question") return t("kindQuestion");
    if (p.kind === "guard") return t("kindGuard", p.rule || "");
    if (p.kind === "dispatcher_error") return t("kindDispatcherError");
    if (p.kind === "snapshot") return t("kindSnapshot");
    if (p.kind === "message") return t("kindMessage");
    return p.kind;
  }

  function helpFor(choice, p) {
    if (choice === "approve" && p.rule && has("help_approve_" + p.rule)) return t("help_approve_" + p.rule);
    if (choice === "retry" && p.kind === "snapshot") return t("help_retry_snapshot");
    if (choice === "back" && p.message && ["race", "split", "mode"].includes(p.kind)) return t("help_back_mode");
    if (choice === "back" && p.message && p.mode) return t("help_back_mode");
    if (choice === "back" && p.message) return t("help_back_message");
    if ((choice === "continue" || choice === "retry") && p.message) return t("help_again_message");
    if (choice === "stop" && p.kind === "message") return t("help_stop_message");
    return has("help_" + choice) ? t("help_" + choice) : "";
  }

  function renderPending(run) {
    const st = run.state;
    const p = st.pending;
    const d = st.driver || {};
    const box = run.dom.pending;
    const key = p ? JSON.stringify([p.id, st.open_questions, d.by, !!d.busy, app.lang]) : "";
    if (key === run.pendingKey) return; // keep what the user is typing
    run.pendingKey = key;
    // Focus inside the card stays in the card when it is built again.
    const hadFocus = box !== document.activeElement && box.contains(document.activeElement);
    if (hadFocus) box.focus({ preventScroll: true });
    box.replaceChildren();
    box.hidden = !p;
    if (run.dom.timelinePane) run.dom.timelinePane.classList.toggle("has-pending", !!p);
    updateJump(run);
    if (run.dom.pendingBar) {
      run.dom.pendingBar.hidden = !p;
      if (p) run.dom.pendingBarText.textContent = t("pendingBarLabel", pauseKind(p));
    }
    if (!p) return;
    run.cardShownAt = performance.now(); // see guardCard
    // A pause not seen before on this tab: bring it into view, once, and give
    // it the keyboard focus (the card itself, never a button that Enter would
    // press), unless the user is typing elsewhere. The timeline stops
    // following: the reader is now at the card.
    const seenKey = run.id + ":" + p.id;
    const seen = seenPauses();
    if (!seen.includes(seenKey)) {
      seen.push(seenKey);
      sessionStorage.setItem(SEEN_KEY, JSON.stringify(seen.slice(-200)));
      setTimeout(() => {
        if (box.hidden || !box.isConnected || run.tab !== "timeline") return;
        run.follow = false;
        box.scrollIntoView({ block: "start" });
        run.prevY = window.scrollY;
        if (mayFocusCard(box)) box.focus({ preventScroll: true });
        updateJump(run);
      }, 0);
    }
    const canAct = d.by === "here" && !d.busy;
    const errorBox = el("div", { class: "error", hidden: true });
    const sentBox = el("div", { class: "ok", hidden: true, text: t("sent") });
    box.append(el("h2", { id: "pending-title" }, t("pendingTitle"), " ", tag(pauseKind(p), "kind")));
    if (!canAct && d.by !== "here") {
      box.append(el("p", { class: "warn" }, t("readOnly"),
        d.by === "elsewhere" ? t("driverElsewhere", d.pid || "?") : t("driverNobody")));
    }
    const note = el("textarea", { rows: "2", class: "note", disabled: !canAct });
    const noteLabel = el("label", { class: "note-label" }, t("noteLabel"), note);

    async function send(path, body) {
      errorBox.hidden = true;
      box.querySelectorAll("button, input, textarea").forEach((x) => { x.disabled = true; });
      try {
        await api("POST", `/api/runs/${encodeURIComponent(run.id)}/${path}`, body);
        sentBox.hidden = false;
        loadRuns();
      } catch (e) {
        errorBox.textContent = t("errorPrefix") + e.message;
        errorBox.hidden = false;
        box.querySelectorAll("button, input, textarea").forEach((x) => { x.disabled = !canAct; });
      }
    }

    async function reply(choice, value) {
      if (choice === "stop" && !(await askConfirm({ title: t("stopTitle"),
        body: [el("p", { text: t("stopConfirm") })], confirm: t("stop"), danger: true }))) return;
      const body = { pause_id: p.id, choice, note: note.value };
      if (value !== undefined) body.value = value;
      send("reply", body);
    }

    // A pause about the user's own direct assignment ("@name ...") shows it;
    // one about a debate, race or split shows what it is.
    const about = p.message ? (st.messages || []).find((m) => m.id === p.message) : null;
    const aboutMode = about && about.mode && about.mode !== "normal";
    if (aboutMode) p.mode = about.mode;
    const aboutBox = about ? el("div", { class: "held" },
      el("div", { class: "label", text: aboutMode ? t("pendingModeAbout", about.id, modeWord(about.mode))
        : t("pendingMessageAbout", about.id, about.to, t("level_" + about.level)) }),
      aboutMode ? el("div", { class: "muted small", text: modeSummary(about) }) : null,
      longText(about.text)) : null;

    if (p.questions.length) {
      if (p.kind === "question") {
        box.append(el("p", { text: p.questions.length > 1 ? t("pendingQuestions", p.questions.length)
          : t("pendingQuestion") }));
      } else {
        box.append(explained(L.pauseExplain(p), p.reason, "reason"), el("p", { text: t("pendingUnanswered") }));
        if (aboutBox) box.append(aboutBox);
      }
      const inputs = [];
      for (const q of p.questions) {
        const name = `q-${p.id}-${q.id}`;
        const radios = q.options.map((opt) => {
          const r = el("input", { type: "radio", name, value: opt, disabled: !canAct });
          return { r, opt, label: el("label", { class: "option" }, r, " ", opt) };
        });
        const other = el("input", { type: "text", class: "other", disabled: !canAct });
        other.addEventListener("input", () => {
          if (other.value.trim()) radios.forEach((x) => { x.r.checked = false; });
        });
        radios.forEach((x) => x.r.addEventListener("change", () => { if (x.r.checked) other.value = ""; }));
        inputs.push({ q, radios, other });
        box.append(el("fieldset", { class: "question" },
          el("legend", null, el("span", { class: "qid", text: q.id }), " ", q.question),
          q.why ? el("p", { class: "why" }, t("whyAsked"), q.why) : null,
          radios.length ? el("div", { class: "options" }, radios.map((x) => x.label)) : null,
          el("label", { class: "other-label" }, t("otherAnswer"), other)));
      }
      box.append(el("p", { class: "muted small", text: t("answerLater") }), noteLabel);
      const answers = () => {
        const out = {};
        for (const { q, radios, other } of inputs) {
          const typed = other.value.trim();
          const picked = radios.find((x) => x.r.checked);
          if (typed) out[q.id] = typed;
          else if (picked) out[q.id] = picked.opt;
        }
        return out;
      };
      const actions = el("div", { class: "actions" },
        button(t("sendAnswers"), "primary", () => send("answer", { pause_id: p.id, answers: answers(),
          note: note.value, continue: true })),
        button(t("saveAnswers"), "", () => send("answer", { pause_id: p.id, answers: answers(),
          continue: false })),
        p.options.includes("back") && p.message
          ? button(t("choice_back"), "", () => reply("back")) : null,
        p.options.includes("stop") ? button(t("choice_stop"), "danger", () => reply("stop")) : null);
      actions.querySelectorAll("button").forEach((b) => { b.disabled = !canAct; });
      box.append(actions, sentBox, errorBox);
      return;
    }

    if (p.kind === "race" && p.race) {
      raceCard(box, p, aboutBox, note, noteLabel, reply, send, canAct, sentBox, errorBox, run);
      return;
    }
    if (p.kind === "split" && p.split) {
      splitCard(box, p, aboutBox, note, noteLabel, reply, send, canAct, sentBox, errorBox, st);
      return;
    }
    if (p.kind === "message") {
      // A run started with "@name": nothing to decide here but stopping;
      // the next message goes in the message box below.
      box.append(el("p", { text: t("pendingWaitMessage") }));
      if (p.last_interrupted) {
        box.append(el("p", { class: "warn small", text: t("pendingWaitInterrupted") }));
      }
    } else {
      box.append(explained(L.pauseExplain(p), p.reason, "reason"));
    }
    if (aboutBox) box.append(aboutBox);
    if (p.held) {
      const h = p.held;
      const what = h.action === "assign"
        ? [t("assigns", h.to), h.role ? t("role", valueText("role", h.role)) : null, t("level", valueText("level", h.level)),
          h.model ? t("modelAsked", h.model) : null].filter(Boolean).join(" · ")
        : h.action === "finish" ? t("wantsFinish") : h.action;
      // A part of an approved split waiting for approval says which part,
      // as the timeline does (partTag).
      box.append(el("div", { class: "held" }, el("div", { class: "label", text: t("heldTitle") }),
        el("div", { class: "held-what" }, h.action === "assign" ? partTag(h.part) : null, el("span", { text: what })),
        h.brief ? longText(h.brief) : null, h.say ? pre(h.say, "say") : null));
    }
    let limitInput = null;
    if (p.limit) box.append(el("p", { text: t("limitNow", num(p.limit.limit), num(p.limit.spent)) }));
    if (p.options.includes("raise")) {
      const spent = p.limit ? p.limit.spent : 0;
      limitInput = el("input", { type: "number", step: "any", disabled: !canAct });
      box.append(el("label", { class: "limit" }, t("newLimit", num(spent)), " ", limitInput));
    }
    // Waiting for the next message (a run started with "@name", a debate or
    // a race): no note box, the next message goes in the message box below.
    if (L.pauseHasNote(p)) box.append(noteLabel);
    const choices = el("div", { class: "choices" });
    for (const opt of p.options) {
      const cls = opt === "stop" ? "danger" : opt === "approve" || opt === "continue" ? "primary" : "";
      const b = button(has("choice_" + opt) ? t("choice_" + opt) : opt, cls, () => {
        if (opt === "raise") {
          const spent = p.limit ? p.limit.spent : 0;
          const value = parseFloat(limitInput.value);
          if (!(value > spent)) {
            errorBox.textContent = t("limitTooLow", num(spent));
            errorBox.hidden = false;
            return;
          }
          reply(opt, value);
        } else {
          reply(opt);
        }
      });
      b.disabled = !canAct;
      choices.append(el("div", { class: "choice" }, b, el("span", { class: "help", text: helpFor(opt, p) })));
    }
    box.append(choices, sentBox, errorBox);
  }

  // The choice at the end of a race: one card per copy (its member, whether
  // it can be kept, the comparer's recommendation, its diff in the Changes
  // tab), then "keep none" and "stop".
  function raceCard(box, p, aboutBox, note, noteLabel, reply, send, canAct, sentBox, errorBox, run) {
    const r = p.race;
    box.append(el("p", { text: r.writes ? t("raceChooseWrite") : t("raceChooseRead") }));
    if (aboutBox) box.append(aboutBox);
    box.append(el("p", { class: "small", text: r.comparer
      ? (r.recommended ? t("raceRecommends", r.comparer, r.recommended) : t("raceRecommendsNone", r.comparer))
      : t("raceNoComparer") }));
    for (const f of r.refusals || []) {
      box.append(el("div", { class: "error small" }, t("racePickRefused", f.pick), pre(f.reason)));
    }
    const list = el("div", { class: "race-copies" });
    for (const c of r.copies) {
      const keep = button(t("raceKeep", c.id), c.id === r.recommended ? "primary" : "", () =>
        send("reply", { pause_id: p.id, choice: "pick", pick: c.id, note: note.value }));
      keep.disabled = !canAct || !c.good;
      list.append(el("div", { class: "step-card race-copy" + (c.good ? "" : " bad-card") },
        el("div", { class: "meta" }, tag(c.id, "aid"), el("strong", { text: "@" + c.member }),
          c.id === r.recommended ? tag(t("recommended"), "ok") : null,
          c.ok ? null : tag(t("raceFailed"), "bad")),
        c.error ? el("div", { class: "error small", text: c.error }) : null,
        c.final ? longText(c.final) : null,
        el("div", { class: "actions" }, keep,
          r.writes ? button(t("raceSeeDiff"), "", () => { showTab(run, "changes"); }) : null)));
    }
    box.append(list, noteLabel);
    const none = button(t("raceKeepNone"), "", () => reply("none"));
    const stop = button(t("choice_stop"), "danger", () => reply("stop"));
    none.disabled = !canAct;
    stop.disabled = !canAct;
    box.append(el("div", { class: "choices" },
      el("div", { class: "choice" }, none, el("span", { class: "help", text: t("help_none") })),
      el("div", { class: "choice" }, stop, el("span", { class: "help", text: t("help_stop") }))),
    sentBox, errorBox);
  }

  // The split the dispatcher proposes: each part's member and text can be
  // changed (one part per member); approve, drop the split, or stop.
  function splitCard(box, p, aboutBox, note, noteLabel, reply, send, canAct, sentBox, errorBox, st) {
    box.append(el("p", { text: t("splitProposed") }));
    if (p.split.say) box.append(pre(p.split.say, "say"));
    if (aboutBox) box.append(aboutBox);
    const ids = L.modeCandidates(st.members || [], st.dispatcher, "split");
    // Which parts the dispatcher gave its own member: approving
    // the split is the approval of those parts, so the card says so, and
    // says it again when the user changes who does a part or its text. The
    // numbers are the ones the parts get once approved: approval drops a row
    // left empty and numbers the rest from 1.
    const own = el("p", { class: "warn small", "aria-live": "polite" });
    // The number before each row and the names of its boxes count the parts
    // approval keeps; a row left empty says "removed" instead.
    const renumber = () => {
      const nums = L.partNumbers(rows.map((x) => ({ member: x.who.value, text: x.text.value })));
      rows.forEach((x, i) => {
        const n = nums[i];
        const mark = n === null ? t("splitRowRemoved") : t("splitRowNumber", n);
        if (x.num.textContent !== mark) x.num.textContent = mark;
        x.node.classList.toggle("removed", n === null);
        const whoName = n === null ? t("splitCardWhoRemoved") : t("splitCardWho", n);
        const textName = n === null ? t("splitCardTextRemoved") : t("splitCardText", n);
        if (x.who.getAttribute("aria-label") !== whoName) x.who.setAttribute("aria-label", whoName);
        if (x.text.getAttribute("aria-label") !== textName) x.text.setAttribute("aria-label", textName);
      });
    };
    const showOwn = () => {
      renumber();
      const nums = L.ownParts(L.approvedParts(rows.map((x) => ({ member: x.who.value, text: x.text.value }))), st.dispatcher);
      own.hidden = !nums.length;
      // Changed only when it says something new, so typing in a row does
      // not make a screen reader read the note again at every key.
      const said = nums.length ? t("splitOwnNote", nums.join(t("listSep")), st.dispatcher) : "";
      if (own.textContent !== said) own.textContent = said;
    };
    // Each box says which part it is, so a screen reader names it.
    const rows = p.split.parts.map((x, i) => {
      const who = el("select", { disabled: !canAct, "aria-label": t("splitCardWho", i + 1) },
        ids.map((m) => el("option", { value: m, text: m === st.dispatcher ? t("dispatcherMember", m) : "@" + m })));
      who.value = x.member;
      who.addEventListener("change", () => showOwn());
      const text = el("textarea", { rows: "3", class: "split-part", value: x.text, disabled: !canAct,
        "aria-label": t("splitCardText", i + 1) });
      text.addEventListener("input", () => showOwn());
      const num = el("span", { class: "part-num", "aria-hidden": "true" });
      return { who, text, num, node: el("li", { class: "split-row" }, num, who, text) };
    });
    showOwn();
    box.append(el("ul", { class: "split-parts" }, rows.map((x) => x.node)), own,
      el("p", { class: "muted small", text: t("splitEditHint") }), noteLabel);
    const approve = button(t("splitApprove"), "primary", () => send("reply", { pause_id: p.id, choice: "approve",
      note: note.value, parts: rows.map((x) => ({ member: x.who.value, text: x.text.value })) }));
    const back = button(t("splitDrop"), "", () => reply("back"));
    const stop = button(t("choice_stop"), "danger", () => reply("stop"));
    for (const b of [approve, back, stop]) b.disabled = !canAct;
    box.append(el("div", { class: "choices" },
      el("div", { class: "choice" }, approve, el("span", { class: "help", text: t("help_approve_split") })),
      el("div", { class: "choice" }, back, el("span", { class: "help", text: t("help_back_split") })),
      el("div", { class: "choice" }, stop, el("span", { class: "help", text: t("help_stop") }))),
    sentBox, errorBox);
  }

  function renderPlan(run) {
    const st = run.state;
    const box = run.dom.plan;
    box.replaceChildren();
    box.hidden = !st.plan.length || !!st.end;
    if (box.hidden) return;
    const first = L.shortLine(st.plan[0] || "", 80);
    box.append(
      el("summary", null,
        el("span", { text: t("planCount", st.plan.length) }),
        el("span", { class: "plan-preview", text: first })),
      el("ol", null, st.plan.map((x) => el("li", { text: x }))));
  }

  function renderFinal(run) {
    const st = run.state;
    const box = run.dom.final;
    box.replaceChildren();
    box.hidden = !st.end;
    if (!st.end) return;
    box.append(el("h2", { text: t("finalTitle") }),
      el("p", { text: st.end.status === "finished" ? t("finalFinished") : t("finalStopped") }));
    if (st.end.say) box.append(longText(st.end.say, "say"));
    const facts = checkFacts(st.end.checks);
    if (facts) box.append(facts);
    if (st.workdir) {
      box.append(el("div", { class: "actions" }, button(t("continueHere"), "primary", () => openNew(st.workdir))),
        el("p", { class: "muted small", text: t("continueHint") }));
    }
  }

  // -- the message box (DESIGN section 19) ------------------------------------
  //
  // One box for the first message of a new run and for messages during a
  // run: a row of modes above it (normal, race, split, debate), a hint saying
  // who the message goes to, and a level choice for "@name". A debate, race
  // or split shows its own choices (member ticks, the race's level and
  // comparer, the split's parts) and a line saying what will happen. Enter
  // sends, never while an input method is composing; Shift+Enter makes a new
  // line. The page reads the message only for the hint; the server reads it
  // again and refuses anything unclear before writing it.

  function messageBox(opts) {
    // opts: {id, rows, value, start, label, info: () => ({ids, dispatcher, ceilings}), onSend, onInput}
    // label names the text box where no visible <label for> points at opts.id.
    const mb = { mode: "normal", levelFor: null, rolesFor: null, parsed: { kind: "empty" },
      ticks: [], raceLevel: null, comparer: "", split: "dispatcher", parts: {}, plan: null };
    mb.modes = el("div", { class: "mode-row", role: "radiogroup", "aria-label": t("modeLabel") });
    mb.modeBox = el("div", { class: "mode-box", hidden: true });
    mb.text = el("textarea", { id: opts.id, rows: String(opts.rows || 3), value: opts.value || "",
      class: "message-text", placeholder: opts.start ? t("startPlaceholder") : t("composerPlaceholder"),
      "aria-label": opts.label });
    mb.hint = el("div", { class: "message-hint small muted", "aria-live": "polite" });
    mb.level = el("select", { class: "message-level" });
    mb.levelBox = el("label", { class: "message-level-label small", hidden: true }, t("levelLabel"), " ", mb.level);
    mb.role = el("select", { class: "message-role" });
    mb.roleBox = el("label", { class: "message-role-label small", hidden: true }, t("directRoleLabel"), " ", mb.role);

    function renderModes() {
      mb.modes.replaceChildren(el("span", { class: "small muted", text: t("modeLabel") }),
        ...L.MESSAGE_MODES.map((mode) => {
          const on = mode === mb.mode;
          const b = button(t("mode_" + mode), "mode" + (on ? " on" : ""), () => {
            mb.mode = mode;
            renderModes();
            renderModeBox();
            mb.update();
          });
          b.setAttribute("role", "radio");
          b.setAttribute("aria-checked", on ? "true" : "false");
          b.title = t("modeHelp_" + mode);
          return b;
        }));
    }

    // The choices of a debate, race or split, built from mb's own state so
    // they survive a new rendering.
    function renderModeBox() {
      const mode = mb.mode;
      mb.modeBox.hidden = mode === "normal";
      if (mode === "normal") {
        mb.modeBox.replaceChildren();
        return;
      }
      const info = opts.info();
      // The dispatcher's member races and gets parts like any member, but
      // never debates; its name says it is the dispatcher's.
      const cands = L.modeCandidates(info.ids, info.dispatcher, mode);
      const nameOf = (id) => (id === info.dispatcher ? t("dispatcherMember", id) : "@" + id);
      mb.ticks = mb.ticks.filter((i) => cands.includes(i));
      const parts = [];
      if (mode === "debate" || mode === "race") {
        const boxes = cands.map((id) => {
          // A name of its own, so a screen reader says who it ticks (not "on").
          const c = el("input", { type: "checkbox", checked: mb.ticks.includes(id), value: id,
            "aria-label": t(mode === "debate" ? "tickDebater" : "tickRacer", id) });
          c.addEventListener("change", () => {
            mb.ticks = cands.filter((x) => (x === id ? c.checked : mb.ticks.includes(x)));
            if (mode === "race") renderModeBox();
            mb.update();
          });
          return el("label", { class: "check tick" }, c, " ", nameOf(id));
        });
        parts.push(el("fieldset", { class: "ticks" },
          el("legend", { class: "small", text: t(mode === "debate" ? "ticksDebate" : "ticksRace") }),
          boxes.length ? boxes : el("span", { class: "muted small", text: t("ticksNone") })));
      }
      if (mode === "race") {
        const choices = L.raceLevels(mb.ticks, info.ceilings, info.levels);
        if (!choices.includes(mb.raceLevel)) mb.raceLevel = L.defaultRaceLevel(choices);
        const level = el("select", { class: "race-level" },
          choices.map((lv) => el("option", { value: lv, text: valueText("level", lv, true) })));
        level.value = mb.raceLevel || "";
        level.addEventListener("change", () => { mb.raceLevel = level.value; mb.update(); });
        const others = L.comparerChoices(info.ids, info.dispatcher, mb.ticks);
        if (mb.comparer && !others.includes(mb.comparer)) mb.comparer = "";
        const first = L.defaultComparer(info.ids, info.dispatcher, mb.ticks);
        const who = nameOf;
        const comparer = el("select", { class: "race-comparer" },
          el("option", { value: "", text: first ? t("comparerDefault", who(first)) : t("comparerDefaultNone") }),
          others.map((i) => el("option", { value: i, text: who(i) })),
          el("option", { value: "-", text: t("comparerNobody") }));
        comparer.value = mb.comparer === null ? "-" : mb.comparer;
        comparer.addEventListener("change", () => {
          mb.comparer = comparer.value === "-" ? null : comparer.value;
          mb.update();
        });
        parts.push(el("div", { class: "composer-row" },
          el("label", { class: "small" }, t("raceLevelLabel"), " ", level),
          el("label", { class: "small" }, t("comparerLabel"), " ", comparer)));
      }
      if (mode === "split") {
        const name = "split-" + (opts.id || "box");
        const radio = (value) => {
          const r = el("input", { type: "radio", name, value, checked: mb.split === value });
          r.addEventListener("change", () => {
            if (r.checked) { mb.split = value; renderModeBox(); mb.update(); }
          });
          return el("label", { class: "option" }, r, " ", t("split_" + value));
        };
        parts.push(el("div", { class: "options" }, radio("dispatcher"), radio("user")));
        if (mb.split === "user") {
          parts.push(el("p", { class: "muted small", text: t("splitPartsHint") }),
            ...cands.map((id) => {
              const area = el("textarea", { rows: "2", class: "split-part", value: mb.parts[id] || "",
                "aria-label": t("splitPartOf", id) });
              area.addEventListener("input", () => { mb.parts[id] = area.value; mb.update(); });
              return el("label", { class: "split-part-label small" }, nameOf(id), area);
            }));
        }
      }
      mb.planLine = el("div", { class: "mode-plan small", "aria-live": "polite" });
      parts.push(mb.planLine);
      mb.modeBox.replaceChildren(...parts);
    }

    // What the mode will do, as a sentence (or why it cannot be sent).
    function modeOptions() {
      const info = opts.info();
      const cands = L.modeCandidates(info.ids, info.dispatcher, mb.mode);
      return { members: mb.ticks.slice(), level: mb.raceLevel, comparer: mb.comparer,
        split: mb.split, parts: cands.map((id) => ({ member: id, text: mb.parts[id] || "" })),
        ids: info.ids, dispatcher: info.dispatcher, ceilings: info.ceilings, levels: info.levels,
        text: mb.text.value };
    }

    // The sentence ends with how many steps it takes (plan.steps).
    function planText(plan) {
      if (!plan.ok) {
        if (plan.code === "too_few_members") return t("planErr_too_few", plan.args[0]);
        if (has("planErr_" + plan.code)) return t("planErr_" + plan.code, ...plan.args);
        return plan.code;
      }
      const what = planWhat(plan);
      return plan.steps ? what + " " + t(plan.steps[0], ...plan.steps[1]) : what;
    }

    function planWhat(plan) {
      const a = plan.args;
      if (plan.key === "plan_debate") {
        const who = a[0].map((m, i) => t("stanceMember", m, t("stance_" + L.stanceOf(i)))).join(t("listSep"));
        // On the start form the run has nothing to go back to.
        return t(opts.start ? "plan_debate_start" : "plan_debate", who, a[1]);
      }
      if (plan.key === "plan_race_write" || plan.key === "plan_race_read") {
        return t(plan.key, a[0], t("level_" + a[1])) + " " + (a[2]
          ? t(a[3] ? "plan_race_compare_dispatcher" : "plan_race_compare", a[2]) : t("plan_race_nobody"));
      }
      if (plan.key === "plan_split_user") {
        return t(plan.key, a[0], a[1]) + (a[2] ? " " + t("plan_split_user_own", a[1]) : "");
      }
      return t(plan.key, ...a);
    }

    function errorText(p, info) {
      // Every member can be named, the dispatcher's member too.
      const names = info.ids.map((i) => (i === info.dispatcher ? t("dispatcherMember", i) : "@" + i))
        .join(t("listSep")) || t("none");
      if (p.code === "unknown_member") return t("msgErr_unknown_member", p.name, names);
      if (p.code === "ambiguous_member") return t("msgErr_ambiguous_member", p.name);
      const others = (p.names || []).map((i) => "@" + i).join(", ");
      if (p.code === "two_members") return t("msgErr_two_members", p.name, others);
      return t("msgErr_mention_inside", others);
    }

    mb.update = () => {
      const info = opts.info();
      const p = L.parseMessage(mb.text.value, info.ids, info.dispatcher);
      mb.parsed = p;
      if (mb.mode !== "normal") {
        // A debate, race or split: its own line says what will happen.
        if (mb.modeBox.hidden || !mb.planLine) renderModeBox();
        mb.plan = L.modePlan(mb.mode, modeOptions());
        mb.hint.textContent = "";
        mb.levelBox.hidden = true;
        mb.levelFor = null;
        mb.roleBox.hidden = true;
        mb.planLine.textContent = planText(mb.plan);
        mb.planLine.className = "mode-plan small " + (mb.plan.ok ? "" : "warn");
        return;
      }
      mb.plan = null;
      let text = "";
      let cls = "muted";
      if (p.kind === "plain") text = p.slash ? t("hintSlash") : t(opts.start ? "hintPlainStart" : "hintPlain");
      else if (p.kind === "direct") {
        // "@<the dispatcher's member>": that member works directly, as a
        // member; a message without @ is what asks the dispatcher to decide.
        text = t(opts.start ? "hintDirectStart" : "hintDirect", p.member)
          + (p.dispatcher ? " " + t("hintDirectDispatcher", p.member) : "");
      }
      else if (p.kind === "error") {
        text = errorText(p, info);
        cls = "warn";
      }
      mb.hint.textContent = text;
      mb.hint.className = "message-hint small " + cls;
      const direct = p.kind === "direct";
      mb.levelBox.hidden = !direct;
      const checkRoles = info.checkRoles || [];
      mb.roleBox.hidden = !direct || !checkRoles.length;
      if (!direct) {
        mb.levelFor = null;
      } else {
        const choices = L.levelChoices((info.ceilings || {})[p.member], (info.levels || {})[p.member]);
        const key = p.member + ":" + choices.join(",");
        if (mb.levelFor !== key) {
          const sameMember = typeof mb.levelFor === "string" && mb.levelFor.startsWith(p.member + ":");
          const prev = sameMember ? mb.level.value : "";
          mb.level.replaceChildren(...choices.map((lv) => el("option", { value: lv, text: valueText("level", lv, true) })));
          mb.level.value = (prev && choices.includes(prev)) ? prev : (L.defaultLevel(choices) || choices[0] || "");
          mb.levelFor = key;
        }
        const roleKey = checkRoles.map((r) => r.id).join(",");
        if (mb.rolesFor !== roleKey) {
          const prevRole = mb.role.value || "";
          mb.role.replaceChildren(
            el("option", { value: "", text: t("noRole") }),
            ...checkRoles.map((r) => el("option", { value: r.id, text: valueText("role", r.id) })));
          mb.role.value = checkRoles.some((r) => r.id === prevRole) ? prevRole : "";
          mb.rolesFor = roleKey;
        }
      }
    };

    // The fields sent with the text: the level and optional [checks] role of
    // a direct assignment, or the choices of a debate, race or split.
    mb.fields = () => {
      if (mb.mode !== "normal") return L.modeFields(mb.mode, modeOptions());
      const out = {};
      if (mb.parsed.kind === "direct") {
        if (mb.level.value) out.level = mb.level.value;
        if (mb.role.value) out.role = mb.role.value;
      }
      return out;
    };

    // The team changed (another dispatcher, the settings arrived): the
    // ticks are built again.
    mb.refresh = () => {
      if (mb.mode !== "normal") renderModeBox();
      mb.update();
    };

    // Why it cannot be sent as it is (null: it can).
    mb.problem = () => {
      mb.update();
      if (mb.parsed.kind === "empty") return "";
      if (mb.mode !== "normal") return mb.plan && !mb.plan.ok ? mb.planLine.textContent : null;
      return mb.parsed.kind === "error" ? mb.hint.textContent : null;
    };

    // After sending: the text is cleared and the mode goes back to normal.
    mb.reset = () => {
      mb.text.value = "";
      mb.role.value = "";
      mb.mode = "normal";
      mb.ticks = [];
      mb.parts = {};
      mb.comparer = "";
      mb.split = "dispatcher";
      renderModes();
      renderModeBox();
      mb.update();
    };

    mb.text.addEventListener("input", () => {
      mb.update();
      if (opts.onInput) opts.onInput(mb.text.value);
    });
    mb.text.addEventListener("keydown", (e) => {
      if (L.messageKey(e) !== "send") return;
      e.preventDefault();
      opts.onSend();
    });
    renderModes();
    mb.update();
    return mb;
  }

  function buildComposer(run) {
    const c = { box: el("section", { class: "composer b-foot", "aria-label": t("composerLabel"), hidden: true }) };
    c.mb = messageBox({ id: "m-text", rows: 3, value: run.draft || "", label: t("composerTextLabel"),
      info: () => {
        const st = run.state || {};
        return { ids: st.members || [], dispatcher: st.dispatcher, ceilings: st.ceilings || {},
          levels: st.levels || {}, checkRoles: st.check_roles || [] };
      },
      onSend: () => sendMessage(run),
      onInput: (v) => { run.draft = v; } });
    c.atRow = el("div", { class: "quick-at", "aria-label": t("quickAtLabel"), hidden: true });
    c.atSig = "";
    c.send = button(t("send"), "primary", () => sendMessage(run));
    c.note = el("p", { class: "muted small composer-note", hidden: true });
    c.sent = el("p", { class: "ok small", hidden: true });
    c.error = el("div", { class: "error", hidden: true, role: "alert" });
    c.queue = el("div", { class: "queue", hidden: true });
    c.input = el("div", { class: "composer-input" }, c.atRow, c.mb.modes, c.mb.modeBox, c.mb.text,
      el("div", { class: "composer-row" }, c.mb.hint, c.mb.levelBox, c.mb.roleBox, c.send));
    c.ended = el("div", { class: "composer-ended", hidden: true });
    c.box.append(c.queue, c.note, c.input, c.sent, c.error, c.ended);
    return c;
  }

  function queueWaits(w) {
    if (w.kind === "mode") return t("queue_mode", w.id, modeWord(w.mode));
    if (w.kind === "assignment") return w.purpose === "dispatch" ? t("queue_dispatch", w.id) : t("queue_assignment", w.id, w.member);
    if (w.kind === "pause") return t("queue_pause", w.id);
    if (w.kind === "message") return t("queue_message", w.id);
    return t("queue_next");
  }

  function renderComposer(run) {
    const st = run.state;
    const c = run.dom.composer;
    if (!st || !c) return;
    const ended = !!st.end;
    // Ended runs already offer "Continue in this project" in the final report card;
    // hide the bottom composer so nothing repeats or floats over the timeline.
    c.box.hidden = !st.dispatch_run || ended;
    if (!st.dispatch_run || ended) {
      updateJump(run);
      return;
    }
    const d = st.driver || {};
    c.input.hidden = false;
    c.queue.hidden = !(st.queue || []).length;
    c.ended.hidden = true;
    const canSend = d.by === "here" && !d.stopping;
    c.mb.text.disabled = !canSend;
    c.mb.level.disabled = !canSend;
    c.mb.role.disabled = !canSend;
    c.send.disabled = !canSend || !!run.sending;
    const members = Array.isArray(st.members) ? st.members : [];
    const atSig = JSON.stringify([members, st.dispatcher, canSend, app.lang]);
    if (c.atSig !== atSig) {
      c.atSig = atSig;
      c.atRow.hidden = !members.length;
      c.atRow.replaceChildren(...members.map((id) => {
        const chip = button("@" + id, "at-chip", () => {
          const cur = c.mb.text.value;
          const rest = cur.replace(/^\s*@\S+\s*/, "");
          c.mb.text.value = "@" + id + " " + rest;
          run.draft = c.mb.text.value;
          if (c.mb.mode !== "normal") {
            c.mb.mode = "normal";
            c.mb.refresh();
          } else {
            c.mb.update();
          }
          c.mb.text.focus();
        });
        chip.disabled = !canSend;
        chip.title = t("quickAtTitle", id);
        return chip;
      }));
    }
    const note = d.by === "elsewhere" ? t("composerElsewhere", d.pid || "?")
      : d.by === "nobody" ? t("composerNotHere") : d.stopping ? t("composerStopping") : "";
    c.note.textContent = note;
    c.note.hidden = !note;
    if (!c.queue.hidden) {
      c.queue.replaceChildren(el("div", { class: "label", text: t("queueTitle") }),
        el("ul", null, st.queue.map((q) => {
          const m = (st.messages || []).find((x) => x.id === q.id) || {};
          const what = q.mode && q.mode !== "normal"
            ? t("queueMode", t("mode_" + q.mode), (q.members || []).map((x) => "@" + x).join(t("listSep")) || "—")
            : t("queueItem", q.to, t("level_" + q.level)) + (q.role ? " · " + t("role", valueText("role", q.role)) : "");
          return el("li", null, tag(q.id, "aid"), " ", what, " · ",
            el("span", { class: "muted", text: queueWaits(q.waits_for || {}) }),
            el("div", { class: "muted small", text: L.shortLine(m.text || "", 120) }));
        })));
    }
    c.mb.update();
    updateJump(run);
  }

  async function sendMessage(run) {
    const c = run.dom && run.dom.composer;
    if (!c || run.sending || c.mb.text.disabled) return;
    const mb = c.mb;
    const problem = mb.problem();
    c.sent.hidden = true;
    c.error.hidden = true;
    if (problem === "") return; // empty
    if (problem) { // the hint says why; the server would refuse it too
      c.error.textContent = problem;
      c.error.hidden = false;
      return;
    }
    run.sending = true;
    c.send.disabled = true;
    try {
      const body = Object.assign({ text: mb.text.value, mode: mb.mode }, mb.fields());
      const res = await api("POST", runPath(run, "message"), body);
      run.draft = "";
      mb.reset();
      c.sent.textContent = res.mode && res.mode !== "normal" ? t("sentMode", res.message_id, modeWord(res.mode))
        : res.to ? t("sentDirect", res.message_id, res.to) : t("sentPlain", res.message_id);
      c.sent.hidden = false;
      loadRuns();
    } catch (e) {
      c.error.textContent = t("errorPrefix") + e.message;
      c.error.hidden = false;
    }
    run.sending = false;
    renderComposer(run);
  }

  // -- changes and undo (crewdesk steps, diff, undo) --------------------------
  //
  // Everything here asks the server, which calls the engine's own functions
  // (step_entries, step_diff, undo, effect); the page decides nothing about
  // what an undo does or whether it may.

  function runPath(run, what) {
    return `/api/runs/${encodeURIComponent(run.id)}/${what}`;
  }

  async function loadChanges(run) {
    const box = run.dom.changes;
    if (!run.changes) box.replaceChildren(el("p", { class: "muted", text: t("loading") }));
    let data;
    try {
      data = await api("GET", runPath(run, "changes"));
    } catch (e) {
      if (run !== app.run || !run.dom || run.dom.changes !== box) return;
      box.replaceChildren(e.body && e.body.code === "not_dispatch"
        ? el("p", { class: "muted", text: t("noSteps") })
        : el("div", { class: "error", text: t("errorPrefix") + e.message }));
      return;
    }
    if (run !== app.run || !run.dom || run.dom.changes !== box) return;
    run.changes = data;
    if (data.snapshots_removed) run.ui.diffs.clear();
    renderChanges(run);
  }

  // Whether this page may undo or remove refs now (the server checks again).
  function canChange(data) {
    const d = data.driver || {};
    if (data.snapshots_removed || data.repo_problem) return false;
    if (d.by === "elsewhere") return false;
    return !(d.by === "here" && d.busy);
  }

  function renderChanges(run) {
    const data = run.changes;
    const box = run.dom.changes;
    if (!data) return;
    const d = data.driver || {};
    const can = canChange(data);
    box.replaceChildren();
    if (data.repo_problem) box.append(el("div", { class: "error" }, t("repoProblem"), pre(data.repo_problem)));
    if (data.snapshots_removed) box.append(el("p", { class: "warn", text: t("snapshotsRemoved") }));
    else if (d.by === "elsewhere") box.append(el("p", { class: "warn", text: t("undoElsewhere", d.pid || "?") }));
    else if (d.by === "here" && d.busy) box.append(el("p", { class: "warn", text: t("undoBusy") }));
    box.append(renderRefs(run, data, can));
    if (!data.entries.length) {
      box.append(el("p", { class: "muted", text: t("noSteps") }));
      return;
    }
    box.append(el("div", { class: "step-list" }, data.entries.map((e) => renderEntry(run, data, e, can))));
  }

  function statusTag(status) {
    if (status === "ok") return tag(t("ok"), "ok");
    if (status === "running") return tag(t("notEnded"));
    return tag(status, "bad");
  }

  function renderEntry(run, data, e, can) {
    if (e.kind === "between") {
      return el("div", { class: "between" },
        el("div", { class: "small", text: t("between", e.after, e.before) }), changeList(e.changes));
    }
    if (e.kind === "unfinished_undo") {
      return el("div", { class: "step-card bad-card" },
        el("div", { class: "meta" }, tag(e.id, "aid"), el("strong", { text: t("unfinishedUndo") })),
        el("p", { class: "small", text: t("unfinishedUndoHint", e.snapshot_before) }));
    }
    const head = el("div", { class: "meta" }, tag(e.id, "aid"));
    if (e.kind === "step") {
      head.append(who("member"), el("strong", { text: e.member }), el("span", { class: "tags" },
        tag(e.role ? t("role", valueText("role", e.role)) : t("noRole")), tag(t("level", valueText("level", e.level)), "level-" + e.level),
        statusTag(e.status)));
    } else if (e.purpose === "race_restore") {
      // The engine took a racer's copy back so the next racer starts from the same state.
      head.append(who("engine"), el("strong", { text: t("raceRestored", e.target, e.message) }));
      if (e.error) head.append(tag(t("undoFailedTag"), "bad"));
    } else if (e.purpose === "race_pick") {
      head.append(who("user"), el("strong", { text: t("racePutBack", e.target, e.message) }));
      if (e.error) head.append(tag(t("undoFailedTag"), "bad"));
    } else {
      head.append(who("user"), el("strong", { text: e.mode === "alone" ? t("undidAlone", e.target)
        : t("undidAndLater", e.target) }));
      if (e.error) head.append(tag(t("undoFailedTag"), "bad"));
    }
    if (e.undone_by) head.append(tag(t("undoneBy", e.undone_by), "undone"));
    const body = el("div", { class: "body" });
    if (e.kind === "undo") {
      if (e.error) body.append(el("div", { class: "error small" }, e.error));
      if (e.undoes.length) body.append(el("div", { class: "small", text: t("itUndid", e.undoes.join(", ")) }));
      if (e.restores.length) body.append(el("div", { class: "small", text: t("itRestored", e.restores.join(", ")) }));
      if (e.overwrote.length) body.append(el("div", { class: "small warn", text: t("itOverwrote", e.overwrote.join(", ")) }));
    }
    if (e.covers && e.covers.length) body.append(el("div", { class: "small", text: t("coversSteps", e.covers.join(t("listSep"))) }));
    if (e.not_a_change) body.append(el("p", { class: "muted small", text: t("noChangeNotCounted") }));
    else if (e.changes) body.append(changeList(e.changes));
    else body.append(el("p", { class: "muted small" }, t("changesUnknown"), " ", e.changes_unknown || ""));
    if (e.kind === "step" && e.git_changes && e.git_changes.length) {
      body.append(el("div", { class: "small warn", text: t("gitAlso", e.git_changes.join("; ")) }));
    }
    const actions = el("div", { class: "actions" });
    const ui = run.ui;
    // A step that changed nothing has no diff to show and nothing to undo.
    if (L.diffOffered(e, data)) {
      actions.append(button(ui.diffs.has(e.id) ? t("hideDiff") : t("showDiff"), "", () => toggleDiff(run, e.id)));
    }
    const which = L.undoButtons(e, can);
    if (which.alone) {
      actions.append(button(e.kind === "undo" ? t("undoUndo", e.id) : t("undoAlone", e.id), "danger",
        () => undoAlone(run, e)));
    }
    if (which.goBack) {
      // Second to undoing the step alone; the same confirmation as after a refusal.
      actions.append(button(t("goBackButton", e.id), "secondary", () => goBack(run, e.id, e.and_later)));
    }
    const card = el("div", { class: "step-card step-" + e.kind + (e.undone_by ? " undone" : "") }, head, body, actions);
    if (ui.notes.has(e.id)) card.append(ui.notes.get(e.id));
    if (ui.diffs.has(e.id)) card.append(ui.diffs.get(e.id));
    return card;
  }

  function effectLines(eff) {
    const out = [];
    if (eff && eff.undoes.length) out.push(el("p", { text: t("willUndo", eff.undoes.length, eff.undoes.join(", ")) }));
    if (eff && eff.restores.length) out.push(el("p", { text: t("willRestore", eff.restores.length, eff.restores.join(", ")) }));
    return out;
  }

  function entryOf(run, id) {
    return ((run.changes && run.changes.entries) || []).find((x) => x.id === id) || null;
  }

  async function undoAlone(run, e) {
    const body = effectLines(e.alone);
    if (e.kind === "step" && e.changes && e.changes.length) body.push(el("p", { text: t("filesBack", e.id) }), changeList(e.changes));
    body.push(el("p", { class: "muted small", text: t("undoSafety") }));
    const ok = await askConfirm({ title: e.kind === "undo" ? t("undoUndoTitle", e.id) : t("undoAloneTitle", e.id),
      body, confirm: e.kind === "undo" ? t("undoUndo", e.id) : t("undoAlone", e.id), danger: true });
    if (ok) sendUndo(run, e.id, { step: e.id });
  }

  // Going back and removing refs: the focus starts on Cancel (askConfirm),
  // the confirm button is red, and the text says plainly what is lost.
  async function goBack(run, id, eff) {
    const body = effectLines(eff);
    body.push(el("p", { text: t("goBackOutside") }),
      el("p", { class: "muted small", text: t("undoSafety") }));
    const ok = await askConfirm({ title: t("goBackTitle", id), body, confirm: t("goBack", id), danger: true });
    if (ok) sendUndo(run, id, { step: id, and_later: true });
  }

  async function goBackOverwrite(run, id, conflicts) {
    const e = entryOf(run, id);
    const body = [el("p", { class: "warn", text: t("overwriteText", id, (conflicts || []).length) }),
      conflictList(conflicts)];
    body.push(...effectLines(e && e.and_later), el("p", { text: t("overwriteKept") }),
      el("p", { class: "muted small", text: t("undoSafety") }));
    const ok = await askConfirm({ title: t("overwriteTitle", id), body, confirm: t("overwriteConfirm"),
      danger: true, check: t("overwriteCheck") });
    if (ok) sendUndo(run, id, { step: id, and_later: true, overwrite_other_changes: true });
  }

  function conflictList(conflicts) {
    return el("ul", { class: "changes" }, (conflicts || []).map((c) => el("li", null,
      el("span", { class: "path", text: c.path }), " — ", c.why)));
  }

  async function sendUndo(run, id, body) {
    run.ui.notes.clear(); // what earlier attempts said is out of date now
    run.ui.notes.set(id, el("p", { class: "muted small", text: t("undoing") }));
    renderChanges(run);
    let res;
    try {
      res = await api("POST", runPath(run, "undo"), body);
    } catch (err) {
      if (run !== app.run) return;
      run.ui.notes.set(id, refusalNote(run, id, err));
      afterChange(run);
      return;
    }
    if (run !== app.run) return;
    run.ui.notes.set(id, el("div", { class: "ok-box" },
      el("div", { text: t("undoDone", res.undo_id, res.undoes.join(", ") || t("none")) }),
      res.restores.length ? el("div", { text: t("itRestored", res.restores.join(", ")) }) : null,
      res.overwrote.length ? el("div", { class: "warn", text: t("itOverwrote", res.overwrote.join(", ")) }) : null,
      changeList(res.changes),
      (res.notes || []).map((n) => el("div", { class: "warn small", text: n })),
      el("div", { class: "muted small", text: t("undoAgain", res.undo_id) })));
    afterChange(run);
  }

  function refusalNote(run, id, err) {
    const b = err.body || {};
    const head = b.code === "undo_failed" ? t("undoFailed") : b.code === "undo_refused" ? t("undoRefused")
      : t("errorPrefix");
    const box = el("div", { class: "refusal" },
      el("div", { class: "error" }, el("div", { text: head }), pre(b.message || err.message)));
    if (b.conflicts && b.conflicts.length) box.append(el("p", { text: t("inTheWay") }), conflictList(b.conflicts));
    if (b.can_go_back && b.go_back) {
      box.append(el("p", { text: t("goBackOffer", id) }),
        el("div", { class: "actions" }, button(t("goBackNamed", id, b.go_back.undoes.join(", ")), "danger",
          () => goBack(run, id, b.go_back))));
    }
    if (b.can_overwrite) {
      box.append(el("p", { text: t("overwriteOffer") }),
        el("div", { class: "actions" }, button(t("overwriteButton", id), "danger",
          () => goBackOverwrite(run, id, b.conflicts))));
    }
    return box;
  }

  // After an undo or a removal: the log grew, so read the steps again, and
  // follow the log again if its stream had ended with the run.
  function afterChange(run) {
    run.changesKey = null;
    loadChanges(run);
    if (run.ended) restartStream(run);
    loadRuns();
  }

  async function toggleDiff(run, id) {
    const ui = run.ui;
    if (ui.diffs.has(id)) {
      ui.diffs.delete(id);
      renderChanges(run);
      return;
    }
    const holder = el("div", { class: "diff" }, el("p", { class: "muted small", text: t("loading") }));
    ui.diffs.set(id, holder);
    renderChanges(run);
    try {
      const data = await api("GET", runPath(run, "diff") + "?step=" + encodeURIComponent(id));
      holder.replaceChildren(...renderDiff(data));
    } catch (e) {
      holder.replaceChildren(el("div", { class: "error", text: t("errorPrefix") + e.message }));
    }
  }

  // -- a diff, as text nodes, in pieces so that a large one cannot freeze the page

  const DIFF_CHUNK = 400; // lines shown at a time in one file
  const DIFF_OPEN_FILES = 8; // more files than this start closed

  function splitPatch(patch) {
    const lines = patch.split("\n");
    if (lines.length && lines[lines.length - 1] === "") lines.pop();
    const files = [];
    let cur = null;
    for (const line of lines) {
      if (line.startsWith("diff --git ") || !cur) {
        cur = { head: line, lines: [], add: 0, del: 0, name: line.replace(/^diff --git /, "") };
        files.push(cur);
        if (!line.startsWith("diff --git ")) cur.lines.push(line);
        continue;
      }
      cur.lines.push(line);
    }
    for (const f of files) {
      let inHunk = false;
      let plus = null;
      let minus = null;
      for (const line of f.lines) {
        if (line.startsWith("@@")) inHunk = true;
        else if (!inHunk) {
          if (line.startsWith("+++ ")) plus = line.slice(4);
          else if (line.startsWith("--- ")) minus = line.slice(4);
        } else if (line.startsWith("+")) f.add += 1;
        else if (line.startsWith("-")) f.del += 1;
      }
      if (plus && plus !== "/dev/null") f.name = plus.replace(/^b\//, "");
      else if (minus && minus !== "/dev/null") f.name = minus.replace(/^a\//, "");
    }
    return files;
  }

  function diffLineClass(line, inHunk) {
    if (line.startsWith("@@")) return "d-hunk";
    if (!inHunk) return "d-meta";
    if (line.startsWith("+")) return "d-add";
    if (line.startsWith("-")) return "d-del";
    if (line.startsWith("\\")) return "d-meta";
    return "d-ctx";
  }

  function fileDiff(f) {
    const body = el("pre", { class: "diff-lines" });
    let shown = 0;
    let inHunk = false;
    const more = button("", "", () => showMore());
    function showMore() {
      const end = Math.min(f.lines.length, shown + DIFF_CHUNK);
      const frag = document.createDocumentFragment();
      for (; shown < end; shown++) {
        const line = f.lines[shown];
        if (line.startsWith("@@")) inHunk = true;
        frag.append(el("span", { class: diffLineClass(line, inHunk), text: line + "\n" }));
      }
      body.append(frag);
      const left = f.lines.length - shown;
      more.hidden = left <= 0;
      more.textContent = t("diffMore", Math.min(DIFF_CHUNK, left), left);
    }
    const details = el("details", { class: "diff-file" },
      el("summary", null, el("span", { class: "path", text: f.name }), " ",
        el("span", { class: "d-add", text: "+" + f.add }), " ", el("span", { class: "d-del", text: "−" + f.del })),
      body, el("div", { class: "actions" }, more));
    more.hidden = true;
    // The lines are made only when the file is opened.
    details.addEventListener("toggle", () => { if (details.open && shown === 0) showMore(); });
    return details;
  }

  function renderDiff(data) {
    const out = [pre(data.header.join("\n"), "diff-header")];
    if (data.truncated) out.push(el("p", { class: "warn small", text: t("diffTruncated", bytesText(data.limit), bytesText(data.bytes)) }));
    const files = splitPatch(data.patch || "");
    if (!files.length) out.push(el("p", { class: "muted small", text: t("diffEmpty") }));
    files.forEach((f, i) => {
      const d = fileDiff(f);
      out.push(d);
      if (files.length <= DIFF_OPEN_FILES && i < DIFF_OPEN_FILES) d.open = true;
    });
    out.push(el("p", { class: "muted small", text: t("diffLimits", bytesText(data.file_limit)) }));
    return out;
  }

  // -- snapshot refs (crewdesk snapshots RUN [--remove]) ---------------------

  function renderRefs(run, data, can) {
    const box = el("div", { class: "refs" });
    box.dataset.runId = run.id;
    const r = data.refs || {};
    if (r.count === null || r.count === undefined) {
      box.append(el("p", { class: "muted small" }, t("refsUnknown"), " ", r.error || ""));
    } else {
      box.append(el("p", { class: "small", text: t("refsCount", r.count) }));
      if (r.count > 0 && !data.ended) box.append(el("p", { class: "muted small", text: t("refsNotEnded") }));
      else if (r.count > 0 && can) {
        box.append(el("div", { class: "actions" }, button(t("refsRemove", r.count), "danger", () => removeRefs(run, data))));
      }
    }
    if (run.ui.notes.has("refs")) box.append(run.ui.notes.get("refs"));
    return box;
  }

  async function removeRefs(run, data) {
    const n = data.refs.count;
    const ok = await askConfirm({ title: t("refsRemoveTitle"),
      body: [el("p", { class: "warn" }, el("strong", { text: t("cannotUndo") })),
        el("p", { text: t("refsRemoveText", n, data.workdir) }),
        el("p", { class: "warn", text: t("refsRemoveAfter") }),
        el("p", { class: "muted small", text: t("refsRemoveSame") })],
      confirm: t("refsRemoveConfirm", n), danger: true });
    if (!ok) return;
    run.ui.notes.clear(); // what earlier undos said is out of date now
    try {
      const res = await api("POST", runPath(run, "snapshots/remove"), { count: n });
      run.ui.notes.set("refs", el("p", { class: "ok", text: t("refsRemoved", res.removed) }));
    } catch (e) {
      run.ui.notes.set("refs", el("div", { class: "error", text: t("errorPrefix") + e.message }));
    }
    afterChange(run);
  }

  // -- cost ------------------------------------------------------------------

  // -- kept replies (DESIGN section 18, step 2) -----------------------------
  //
  // A member's finished reply can be kept under a name ("留下来…" under the
  // reply in the timeline): later runs of the same project are given it.
  // Keeping writes only the data folder's kept.json, never the run's log, so
  // it works for ended runs too. The "kept replies" tab lists the project's
  // kept replies, whoever kept them, and can stop keeping one.

  function keptErrorText(e) {
    const key = L.keptErrorKey(e && e.body ? e.body.code : null);
    return key && has(key) ? t(key) : (e && e.message) || String(e);
  }

  function keepButton(run, v) {
    const note = el("span", { class: "muted small kept-note", role: "status" });
    const b = button(t("keepReply"), "small-btn", () => keepReply(run, v, b, note));
    b.setAttribute("aria-label", t("keepReplyTitle", v.assignment, v.member));
    return el("div", { class: "keep-row" }, b, " ", note);
  }

  async function keepReply(run, v, b, note) {
    const path = `/api/runs/${encodeURIComponent(run.id)}/keep`;
    await askField({ title: t("keepReplyTitle", v.assignment, v.member), label: t("keptNameLabel"), max: 60,
      hint: t("keptNameHint", 60), confirm: t("keepConfirm"), returnFocus: b,
      submit: async (value) => {
        const name = value.trim();
        if (!name) return t("keptErr_bad_name");
        let res;
        try {
          res = await api("POST", path, { step: v.assignment, name });
        } catch (e) {
          if (!(e.body && e.body.code === "name_used")) return keptErrorText(e);
          const old = (e.body.extra && e.body.extra.kept) || (e.body.kept) || {};
          const oldLabel = runDisplayName(old.run_id) || old.step || t("runFallbackTitle");
          const yes = await askConfirm({ title: t("keptReplaceTitle", name),
            body: [el("p", { text: t("keptReplaceBody", name, oldLabel) })],
            confirm: t("keptReplace") });
          if (!yes) return t("keptErr_name_used");
          try {
            res = await api("POST", path, { step: v.assignment, name, replace: true });
          } catch (e2) {
            return keptErrorText(e2);
          }
        }
        note.textContent = res.unchanged ? t("keptAlready", res.kept.name) : t("keptDone", res.kept.name);
        run.keptKey = null;
        if (run === app.run && run.tab === "kept") loadKept(run);
        return null;
      } });
  }

  async function loadKept(run) {
    const box = run.dom.kept;
    if (!box.firstChild) box.append(el("p", { class: "muted", text: t("loading") }));
    let data;
    try {
      data = await api("GET", runPath(run, "kept"));
    } catch (e) {
      if (run !== app.run || !run.dom || run.dom.kept !== box) return;
      box.replaceChildren(el("div", { class: "error", text: t("errorPrefix") + e.message }));
      return;
    }
    if (run !== app.run || !run.dom || run.dom.kept !== box) return;
    renderKept(run, box, data);
  }

  function renderKept(run, box, data) {
    run.debugKept = Array.isArray(data.kept) ? data.kept : null;
    run.keptTotal = Array.isArray(data.kept) ? data.kept.length : 0;
    updateTabBadges(run);
    box.replaceChildren(el("p", { class: "muted small", text: t("keptIntro", data.limit) }));
    if (!data.ok) {
      box.append(el("div", { class: "error", text: t("keptBroken", data.file, data.error) }));
      return;
    }
    if (!data.kept.length) {
      box.append(el("p", { class: "muted", text: t("keptNone") }));
      return;
    }
    const list = el("ol", { class: "kept-list" });
    for (const k of data.kept) list.append(keptItem(run, k, data.limit));
    box.append(list);
  }

  function keptItem(run, k, limit) {
    const marks = L.keptMarks(Object.assign({ limit }, k)).map(([key, args]) =>
      tag(t(key, ...args), key === "keptUnreadable" || key === "keptOverLimit" ? "warn" : key === "keptGiven" ? "ok" : ""));
    const when = new Date(k.at);
    const head = el("div", { class: "kept-head" }, el("strong", { class: "kept-name", text: k.name }),
      el("span", { class: "tags" }, marks));
    const srcRun = runDisplayName(k.run_id);
    const fromText = srcRun ? t("keptFromShort", k.member || "?", srcRun) : t("keptFromMemberOnly", k.member || "?");
    const from = el("div", { class: "muted small" }, fromText, " · ",
      el("span", { title: k.at, text: isNaN(when) ? k.at : when.toLocaleString() }),
      k.chars ? " · " + t("keptChars", k.chars) : "");
    const body = el("div", { class: "kept-body" });
    const item = el("li", { class: "kept-item" }, head, from, body);
    item.dataset.runId = k.run_id;
    item.dataset.step = k.step;
    if (k.problem) {
      body.append(el("div", { class: "error small", text: k.problem }));
    } else {
      const p = L.keptPreview(k.preview, k.chars, 4, 300);
      const full = el("div", { class: "kept-full", hidden: true });
      const open = run.keptOpen.get(k.run_id + "/" + k.step + "/" + k.name);
      body.append(pre(p.text + (p.more ? "\n…" : ""), "kept-preview"), full);
      if (p.more) {
        const toggle = button(t("keptShowAll"), "small-btn", () => toggleKept(run, k, full, toggle, body));
        body.append(toggle);
        if (open) toggleKept(run, k, full, toggle, body);
      }
    }
    const remove = button(t("keptRemove"), "small-btn danger", () => removeKept(run, k, remove));
    item.append(el("div", { class: "kept-actions" }, remove));
    return item;
  }

  async function toggleKept(run, k, full, toggle, body) {
    const id = k.run_id + "/" + k.step + "/" + k.name;
    const preview = body.querySelector(".kept-preview");
    if (!full.hidden) {
      full.hidden = true;
      if (preview) preview.hidden = false;
      toggle.textContent = t("keptShowAll");
      run.keptOpen.delete(id);
      return;
    }
    if (!full.firstChild) {
      toggle.disabled = true;
      try {
        const res = await api("GET", runPath(run, "kept") + "?run=" + encodeURIComponent(k.run_id) +
          "&step=" + encodeURIComponent(k.step));
        full.append(pre(res.text));
      } catch (e) {
        full.append(el("div", { class: "error small", text: t("errorPrefix") + keptErrorText(e) }));
      }
      toggle.disabled = false;
    }
    full.hidden = false;
    if (preview) preview.hidden = true;
    toggle.textContent = t("keptShowLess");
    run.keptOpen.set(id, true);
  }

  async function removeKept(run, k, b) {
    const srcLabel = runDisplayName(k.run_id) || k.member || k.step || t("runFallbackTitle");
    const ok = await askConfirm({ title: t("keptRemoveTitle", k.name),
      body: [el("p", { text: t("keptRemoveBody", k.name, srcLabel) })],
      confirm: t("keptRemove"), danger: true });
    if (!ok) return;
    b.disabled = true;
    try {
      await api("POST", runPath(run, "kept/remove"), { name: k.name, run: k.run_id, step: k.step });
    } catch (e) {
      b.disabled = false;
      const box = run.dom && run.dom.kept;
      if (box) box.prepend(el("div", { class: "error", role: "alert", text: t("errorPrefix") + keptErrorText(e) }));
      return;
    }
    if (run === app.run && run.dom) loadKept(run);
  }

  async function loadCost(run) {
    const box = run.dom.cost;
    if (!box.firstChild) box.append(el("p", { class: "muted", text: t("loading") }));
    let data;
    try {
      data = await api("GET", runPath(run, "cost"));
    } catch (e) {
      if (run !== app.run || !run.dom || run.dom.cost !== box) return;
      box.replaceChildren(e.body && e.body.code === "not_dispatch"
        ? el("p", { class: "muted", text: t("costNone") })
        : el("div", { class: "error", text: t("errorPrefix") + e.message }));
      return;
    }
    if (run !== app.run || !run.dom || run.dom.cost !== box) return;
    renderCost(box, data);
  }

  // An amount in USD; turns whose cost is not known are named, never counted
  // as 0; a member billed by subscription is not counted (logic.js costCell).
  function usdCell(c) {
    return partsText(L.costCell(c, usd), " ");
  }

  function tokenCell(x) {
    return x === null || x === undefined ? t("notReported") : String(x);
  }

  function renderCost(box, c) {
    const tot = c.total;
    box.replaceChildren(
      el("p", null, el("strong", { text: t("costTotal") }), " ", usdCell({ usd: tot.usd, unknown: tot.unknown }),
        tot.subscription_usd ? " · " + t("costSubscriptionApart", usd(tot.subscription_usd)) : "",
        " · ", t("tokensTotal", tot.tokens)));
    const th = (keys) => el("thead", null, el("tr", null, keys.map((k) => el("th", { text: t(k) }))));
    box.append(el("h3", { text: t("costPerMember") }), el("div", { class: "table-scroll" }, el("table", { class: "grid cost" },
      th(["colMember", "colPurpose", "colBilling", "colTurns", "colInput", "colOutput", "colCacheRead",
        "colCacheWrite", "colUsd"]),
      el("tbody", null, c.rows.map((r) => el("tr", null,
        el("td", { text: r.member }), el("td", { text: r.purpose === "dispatch" ? t("purposeDispatch") : t("purposeWork") }),
        el("td", { text: L.costBillingText(r.billing, t("billingSubscription"), t("billingApi"), app.lang) }),
        el("td", { text: String(r.turns) }), el("td", { text: String(r.input_tokens) }),
        el("td", { text: String(r.output_tokens) }), el("td", { text: tokenCell(r.cache_read_tokens) }),
        el("td", { text: tokenCell(r.cache_write_tokens) }),
        el("td", { text: r.turns ? usdCell(r) : "—" })))))));
    if (c.rows.some((r) => r.counted === false)) box.append(el("p", { class: "muted small", text: t("estimateNote") }));
    const unpriced = c.members.filter((m) => m.unknown && !m.price_set).map((m) => m.member);
    if (unpriced.length) box.append(el("p", { class: "muted small", text: t("noPriceNote", unpriced.join(", ")) }));

    const limitRow = (label, used, limit, raised, money, unknown, counted) => el("tr", null,
      el("td", { text: label }), el("td", { text: money ? usdCell({ usd: used, unknown }) : String(used) }),
      el("td", { text: limit === null || limit === undefined ? t("noLimit") : money ? usd(limit) : String(limit) }),
      el("td", { text: [raised ? t("raisedHere") : "", counted === false ? t("limitNotCounted") : ""]
        .filter(Boolean).join("; ") }));
    const lim = c.limits;
    const rows = [
      limitRow(t("limit_max_steps"), lim.max_steps.used, lim.max_steps.limit, lim.max_steps.raised, false),
      limitRow(t("limit_max_dispatcher_turns"), lim.max_dispatcher_turns.used, lim.max_dispatcher_turns.limit,
        lim.max_dispatcher_turns.raised, false),
      limitRow(t("limit_max_total_usd"), lim.max_total_usd.used, lim.max_total_usd.limit, lim.max_total_usd.raised,
        true, lim.max_total_usd.unknown)];
    for (const m of c.members) {
      const b = m.budget || {};
      if (b.usd) rows.push(limitRow(t("limit_member_usd", m.member), b.usd.used, b.usd.limit, b.usd.raised, true,
        b.usd.unknown, b.usd.counted));
      if (b.tokens) rows.push(limitRow(t("limit_member_tokens", m.member), b.tokens.used, b.tokens.limit, b.tokens.raised, false));
    }
    box.append(el("h3", { text: t("costLimits") }), el("table", { class: "grid" },
      th(["colLimit", "colUsed", "colLimitValue", "colNote"]), el("tbody", null, rows)));
  }

  // -- team and settings -----------------------------------------------------

  function openSettings() {
    closeRun();
    app.view = "settings";
    app.sfile = null;
    app.draft = null;
    app.settingsNote = null;
    renderView();
  }

  function clone(x) {
    return JSON.parse(JSON.stringify(x));
  }

  async function renderSettings() {
    const box = view();
    if (!app.sfile) {
      box.replaceChildren(el("h2", { text: t("teamSettings") }), el("p", { class: "muted", text: t("loading") }));
      try {
        app.sfile = await api("GET", "/api/settings/file");
      } catch (e) {
        box.append(el("div", { class: "error", text: t("errorPrefix") + e.message }));
        return;
      }
      if (app.view !== "settings") return;
      app.modelLists = {}; // the file may have changed: ask again (the server answers from what it kept)
    }
    app.modelSyncs = [];
    app.matchBlocks = {};
    app.reviewBtn = null;
    const s = app.sfile;
    if (app.draft === null) {
      newDraftState();
      app.draft = s.ok ? clone(s.raw) : null;
      app.draftText = s.ok ? JSON.stringify(s.raw, null, 2) : (s.text || "");
      app.settingsMode = s.ok ? app.settingsMode : "json";
    }
    const head = el("div", { class: "settings-head" }, el("h2", { text: t("teamSettings") }));
    head.dataset.settingsFile = s.settings_file || "";
    box.replaceChildren(head);
    if (!s.ok) box.append(el("div", { class: "settings-meta muted small", text: t("settingsFile", s.settings_file) }));
    if (s.backups.length) {
      box.append(el("details", { class: "long" }, el("summary", { text: t("backupsList", s.backups.length) }),
        pre(s.backups.join("\n"))));
    }
    if (app.settingsNote) box.append(el("p", { class: "ok", text: app.settingsNote }));
    if (!s.exists) {
      const errorBox = el("div", { class: "error", hidden: true });
      const init = button(t("initButton"), "primary", async () => {
        init.disabled = true;
        try {
          await api("POST", "/api/settings/init", {});
          app.sfile = null;
          app.draft = null;
          app.settingsNote = t("initDone");
          app.settings = null;
          renderSettings();
        } catch (e) {
          errorBox.textContent = t("errorPrefix") + e.message;
          errorBox.hidden = false;
          init.disabled = false;
        }
      });
      box.append(el("p", { text: t("initText") }), el("div", { class: "actions" }, init), errorBox);
      return;
    }
    if (!s.ok) box.append(el("div", { class: "error" }, t("settingsProblem"), pre(s.error)));
    const errorBox = el("div", { class: "error", hidden: true });
    const showError = (msg) => {
      errorBox.textContent = msg;
      errorBox.hidden = false;
    };
    const editor = el("div", { class: "editor" });
    const modeBtn = button(app.settingsMode === "form" ? t("editAsJson") : t("editAsForm"), "", () => {
      if (app.settingsMode === "form") {
        app.draftText = JSON.stringify(cleanDraft(app.draft), null, 2);
        app.settingsMode = "json";
      } else {
        let obj;
        try {
          obj = JSON.parse(app.draftText);
        } catch (e) {
          showError(t("notJson", e.message));
          return;
        }
        if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
          showError(t("notObject"));
          return;
        }
        app.draft = obj;
        newDraftState(); // what was typed as JSON is checked again like an opened file
        app.settingsMode = "form";
      }
      renderSettings();
    });
    if (!s.ok) modeBtn.hidden = true; // fix the file as text first
    if (app.settingsMode === "form" && app.draft) renderSettingsForm(editor, s, app.draft);
    else {
      // A name of its own; the hint above it is read as its description.
      const area = el("textarea", { class: "json", rows: "28", spellcheck: "false", value: app.draftText,
        "aria-label": t("settingsJsonLabel"), "aria-describedby": "settings-json-hint" });
      area.addEventListener("input", () => { app.draftText = area.value; });
      editor.append(el("p", { id: "settings-json-hint", class: "muted small", text: t("jsonHint") }), area);
    }
    const review = button(t("reviewChanges"), "primary", async () => {
      errorBox.hidden = true;
      if (app.settingsMode === "form" && app.draft && formBlock()) return; // updateReview says why
      let obj;
      if (app.settingsMode === "form" && app.draft) obj = cleanDraft(app.draft);
      else {
        try {
          obj = JSON.parse(app.draftText);
        } catch (e) {
          showError(t("notJson", e.message));
          return;
        }
      }
      app.reviewBusy = true;
      updateReview();
      try {
        const plan = await api("POST", "/api/settings/preview", { settings: obj });
        await confirmSave(obj, plan, null, showError);
      } catch (e) {
        showError(e.body && e.body.code === "unchanged" ? t("settingsUnchanged") : e.message);
      }
      app.reviewBusy = false;
      updateReview();
    });
    const reviewNote = el("p", { class: "small review-block", hidden: true });
    app.reviewBtn = review;
    app.reviewNote = reviewNote;
    const discard = button(t("discardEdits"), "", () => {
      app.sfile = null;
      app.draft = null;
      app.settingsMode = "form";
      app.settingsNote = null;
      renderSettings();
    });
    if (s.exists && s.ok) head.append(modeBtn);
    box.append(editor, errorBox,
      el("div", { class: "actions" }, review, discard), reviewNote);
    updateReview();
    if (s.ok) renderTeamInfo(box, s);
  }

  function newDraftState() {
    app.fieldOrigins = {};
    app.fieldNotes = {};
    app.matchBlocks = {};
  }

  // Why the form may not be previewed yet (only the form: the JSON editor
  // stays free text), or null.
  function formBlock() {
    if (app.settingsMode !== "form") return null;
    return L.previewBlock(Object.values(app.matchBlocks));
  }

  function updateReview() {
    const btn = app.reviewBtn;
    const note = app.reviewNote;
    if (!btn || !note) return;
    const why = formBlock();
    btn.disabled = app.reviewBusy || !!why;
    note.textContent = why === "wait" ? t("previewWaits") : why === "decide" ? t("previewDecide") : "";
    note.hidden = !why;
  }

  // The settings as the form left them: empty groups taken out.
  function cleanDraft(d) {
    const out = clone(d);
    for (const m of out.members || []) {
      for (const k of ["budget", "price"]) {
        if (m[k] && typeof m[k] === "object" && !Object.keys(m[k]).length) delete m[k];
      }
    }
    if (out.guards && typeof out.guards === "object" && !Object.keys(out.guards).length) delete out.guards;
    return out;
  }

  function setIn(obj, path, value) {
    let o = obj;
    for (let i = 0; i < path.length - 1; i++) {
      if (!o[path[i]] || typeof o[path[i]] !== "object") o[path[i]] = {};
      o = o[path[i]];
    }
    const k = path[path.length - 1];
    if (value === undefined) delete o[k];
    else o[k] = value;
  }

  function getIn(obj, path) {
    let o = obj;
    for (const k of path) {
      if (!o || typeof o !== "object") return undefined;
      o = o[k];
    }
    return o;
  }

  // The label of a field of the settings form: plain localized label only,
  // with the underlying settings key stored on data-field-key for debugging.
  function fieldLabel(label, path) {
    const key = L.fieldKey(path);
    return el("span", { class: "field-label", "data-field-key": key }, label);
  }

  // One field of the form, bound to a place in the draft. A number that
  // does not read as one is kept as typed, so that the server's check
  // (settings.py) refuses it with its own message. opts.kind (with
  // opts.options): the kind of value offered ("level", "billing", "mode"),
  // shown capitalized (valueText); the options' values stay as they are.
  function field(label, obj, path, opts) {
    opts = opts || {};
    const cur = getIn(obj, path);
    let input;
    if (opts.options) {
      const shown = (v, glossed) => (opts.kind ? valueText(opts.kind, v, glossed) : String(v));
      const blank = opts.blank || (opts.def === undefined || opts.def === null || opts.def === ""
        ? t("notSet") : t("notSetDefault", shown(opts.def, false)));
      input = el("select", null, el("option", { value: "", text: blank }),
        opts.options.map((o) => el("option", { value: o, text: shown(o, true) })));
      input.value = cur === undefined || cur === null ? "" : String(cur);
    } else if (opts.bool) {
      input = el("select", null, el("option", { value: "", text: t("notSetDefault", opts.def ? t("yes") : t("no")) }),
        el("option", { value: "true", text: t("yes") }), el("option", { value: "false", text: t("no") }));
      input.value = cur === true ? "true" : cur === false ? "false" : "";
    } else {
      input = el(opts.long ? "textarea" : "input", { type: opts.long ? undefined : "text", rows: opts.long ? "2" : undefined,
        value: cur === undefined || cur === null ? "" : typeof cur === "object" ? JSON.stringify(cur) : String(cur),
        placeholder: opts.def === undefined || opts.def === null ? "" : String(opts.def),
        list: opts.list, spellcheck: "false", autocomplete: "off" });
    }
    if (opts.disabled) input.disabled = true;
    const store = () => {
      const v = input.value;
      let value;
      if (v === "") value = undefined;
      else if (opts.bool) value = v === "true";
      else if (opts.number) value = /^\s*-?\d+(\.\d+)?([eE][-+]?\d+)?\s*$/.test(v) ? Number(v) : v;
      else value = v;
      setIn(obj, path, value);
    };
    input.addEventListener("change", () => {
      store();
      if (opts.onchange) opts.onchange();
    });
    // opts.oninput: told at every key (the draft follows), for what shows
    // the value elsewhere without drawing the form again (a card's title).
    if (opts.oninput) {
      input.addEventListener("input", () => {
        store();
        opts.oninput();
      });
    }
    return el("label", { class: "field" }, fieldLabel(label, path), input);
  }

  // A value shown in the form that cannot be changed there, with a note
  // saying why (not a control: nothing to type in or tab to).
  function readonlyField(label, path, value, note) {
    return el("div", { class: "field readonly" }, fieldLabel(label, path),
      el("code", { class: "readonly-value", text: value }),
      el("span", { class: "field-note muted small", text: note }));
  }

  // The line of a member's card saying which vendor it is used with and
  // where that comes from (L.memberVendor): the form has no box for it.
  function vendorLine(m, adapters, s) {
    const type = L.adapterType(m.adapter, adapters, s.builtin_adapters || []);
    const v = L.memberVendor(m, type, s.adapter_defaults);
    let said;
    if (v.source === "settings") {
      said = v.adapterVendor && v.adapterVendor.toLowerCase() !== v.vendor.trim().toLowerCase()
        ? t("vendorLine_differs", v.vendor, m.adapter, v.adapterVendor) : t("vendorLine_settings", v.vendor);
    } else if (v.source === "adapter") said = t("vendorLine_adapter", v.vendor, m.adapter);
    else said = t("vendorLine_none", m.adapter);
    return el("p", { class: "muted small vendor-line", text: said + (app.lang === "zh" ? "" : " ") + t("vendorHint") });
  }

  // -- model and effort lists (models are picked from the list each adapter
  // gives, never typed in the form) --------------------------------------------

  // Ask the server for one adapter's lists (it keeps them; ``refresh`` makes
  // it ask the adapter again). Each adapter loads and fails on its own.
  async function loadModelList(name, refresh) {
    if (!name) return;
    const cur = app.modelLists[name];
    if (cur && cur.state === "loading") return;
    if (cur && !refresh) return;
    app.modelLists[name] = { state: "loading" };
    syncModelFields();
    let next;
    try {
      const data = refresh ? await api("POST", "/api/models/refresh", { adapter: name })
        : await api("GET", "/api/models?adapter=" + encodeURIComponent(name));
      const e = data.ok ? data.adapters[name] : null;
      if (!data.ok) next = { state: "error", error: data.error };
      else if (!e || e.error) next = { state: "error", error: e ? e.error : name };
      else next = { state: "ok", entry: e };
    } catch (err) {
      next = err.body && err.body.code === "no_adapter" ? { state: "unsaved" }
        : { state: "error", error: err.message };
    }
    if (app.modelLists[name] && app.modelLists[name].state === "loading") app.modelLists[name] = next;
    syncModelFields();
  }

  function syncModelFields() {
    for (const sync of app.modelSyncs) sync();
    updateReview();
  }

  // What to say under a model or effort select about its list.
  function listNote(adapter, kind, st) {
    if (!adapter) return t("listNoAdapter");
    if (!st || st.state === "loading") return t("listLoading", adapter);
    if (st.state === "unsaved") return t("listUnsaved", adapter);
    if (st.state === "error") return t("listFailed", adapter, st.error);
    if (!(st.entry[kind] || []).length) return t(kind === "models" ? "listNoModels" : "listNoEfforts", adapter);
    return "";
  }

  // A select of the models (or efforts) the adapter lists. A value follows
  // the adapter of the member that uses it: when the dispatcher
  // or a member's adapter changes, a value the new list lacks is cleared and
  // the note says so; while the new list is still asked for, the value waits
  // to be checked (the preview waits too); with no list to check against,
  // the user keeps it or clears it. The decision is L.matchChoice.
  // opts: key (of app.fieldOrigins), adapter() and saved() ({adapter, value}
  // as the saved file has them), kind ("models" | "efforts"), blank.
  function choiceField(label, obj, path, opts) {
    const select = el("select");
    const note = el("span", { class: "field-note muted small" });
    const match = el("span", { class: "field-note match small" });
    const key = opts.key;
    // Efforts are shown capitalized ("High"); model names as they are.
    const show = (v) => (opts.kind === "efforts" ? L.displayValue(v) : String(v));
    const sync = () => {
      const adapter = opts.adapter();
      const saved = opts.saved();
      const st = adapter ? app.modelLists[adapter] : null;
      const listed = st && st.state === "ok" ? st.entry[opts.kind] || [] : [];
      const before = getIn(obj, path);
      if (!(key in app.fieldOrigins)) app.fieldOrigins[key] = L.initialOrigin(before, saved, adapter);
      const r = L.matchChoice({ value: before, adapter, origin: app.fieldOrigins[key], saved,
        list: { state: st ? st.state : undefined, items: listed } });
      if (r.action === "clear") {
        setIn(obj, path, undefined);
        app.fieldNotes[key] = { value: String(before), adapter };
      }
      app.fieldOrigins[key] = r.origin;
      app.matchBlocks[key] = r.block;
      const cur = getIn(obj, path);
      // The saved value stays on offer only for the saved file's own adapter.
      const extra = [];
      if (adapter && adapter === saved.adapter) extra.push({ value: saved.value, kind: "saved" });
      if (r.label) extra.push({ value: cur, kind: r.label });
      const options = L.choiceOptions(listed, extra);
      select.replaceChildren(...options.map((o) => el("option", { value: o.value,
        text: o.kind === "unset" ? opts.blank : o.kind === "listed" ? show(o.value)
          : o.kind === "saved" ? t("notInList", show(o.value))
          : o.kind === "wait" ? t("valueWait", show(o.value), adapter)
          : o.kind === "unchecked" ? t("valueUnchecked", show(o.value), adapter)
          : t("valueOwn", show(o.value)) })));
      select.value = cur === undefined || cur === null ? "" : String(cur);
      note.textContent = listNote(adapter, opts.kind, st);
      note.hidden = !note.textContent;
      const cleared = app.fieldNotes[key];
      if (r.label === "wait") match.replaceChildren(t("matchWait", show(cur), adapter));
      else if (r.label === "unchecked") {
        match.replaceChildren(t("matchUnchecked", show(cur), adapter), button(t("matchKeep", show(cur)), "", () => {
          app.fieldOrigins[key] = adapter; // the user's own choice for this adapter now
          sync();
          updateReview();
        }));
      } else if (cleared) match.replaceChildren(t("matchCleared", show(cleared.value), cleared.adapter, opts.blank));
      else match.replaceChildren();
      match.hidden = !match.childNodes.length;
    };
    select.addEventListener("change", () => {
      setIn(obj, path, select.value === "" ? undefined : select.value);
      app.fieldOrigins[key] = opts.adapter(); // picked for this adapter
      delete app.fieldNotes[key];
      sync();
      updateReview();
    });
    app.modelSyncs.push(sync);
    sync();
    return el("label", { class: "field" }, fieldLabel(label, path), select, note, match);
  }

  function renderSettingsForm(box, s, d) {
    const eff = s.effective || {};
    const members = Array.isArray(d.members) ? d.members : [];
    const ids = members.map((m) => m && m.id).filter(Boolean);
    const adapterNames = [...new Set([...(s.builtin_adapters || []), ...Object.keys(d.adapters || {})])];
    const saved = (s.raw && Array.isArray(s.raw.members)) ? s.raw.members : [];
    const savedMember = (id) => saved.find((x) => x && x.id === id) || {};
    for (const m of members) if (m && m.adapter) loadModelList(m.adapter, false);
    const rerender = () => renderSettings();
    const dispatcherAdapter = () => (members.find((m) => m && m.id === d.dispatcher) || {}).adapter;
    const raw = s.raw || {};
    const savedDispatcher = () => savedMember(raw.dispatcher).adapter;

    box.append(el("h3", { text: t("setDispatcher") }), el("div", { class: "form-grid" },
      field(t("fDispatcher"), d, ["dispatcher"], { options: ids, blank: t("dispatcherNone") , onchange: rerender }),
      field(t("fDispatcherLevel"), d, ["dispatcher_level"], { options: s.levels, kind: "level", def: eff.dispatcher_level }),
      choiceField(t("fDispatcherModel"), d, ["dispatcher_model"], { key: "dispatcher_model",
        adapter: dispatcherAdapter, kind: "models", blank: t("notSetDefault", t("fromMember")),
        saved: () => ({ adapter: savedDispatcher(), value: raw.dispatcher_model }) }),
      choiceField(t("fDispatcherEffort"), d, ["dispatcher_effort"], { key: "dispatcher_effort",
        adapter: dispatcherAdapter, kind: "efforts", blank: t("notSetDefault", t("fromMember")),
        saved: () => ({ adapter: savedDispatcher(), value: raw.dispatcher_effort }) })));

    box.append(el("h3", { text: t("setMembers") }));
    members.forEach((m, i) => {
      if (!m || typeof m !== "object") return;
      const base = ["members", i];
      const remove = button(t("removeMember", m.id), "danger", () => {
        d.members.splice(i, 1);
        if (d.dispatcher === m.id) delete d.dispatcher;
        rerender();
      });
      // The card's title is the member's name (its id when the name is
      // empty) and follows the name box at every key, without drawing the
      // form again (the box keeps the focus). The id cannot be renamed here:
      // nothing would rename it where it is used (the dispatcher, "@id" in
      // messages, the runs' logs), so it is shown, not edited.
      const title = el("strong", { text: L.memberTitle(m) });
      box.append(el("fieldset", { class: "member" }, el("legend", null, title),
        el("div", { class: "form-grid" },
          field(t("fName"), d, base.concat("name"), { def: m.id,
            oninput: () => { title.textContent = L.memberTitle(m); } }),
          field(t("fAdapter"), d, base.concat("adapter"), { options: adapterNames, onchange: rerender }),
          field(t("fCeiling"), d, base.concat("ceiling"), { options: s.levels, kind: "level" }),
          field(t("fBilling"), d, base.concat("billing"), { options: s.billing, kind: "billing", onchange: rerender }),
          readonlyField(t("fId"), base.concat("id"), m.id, t("idReadonlyNote")),
          choiceField(t("fModel"), d, base.concat("model"), { key: "member:" + m.id + ":model",
            adapter: () => m.adapter, kind: "models", blank: t("toolDefault"),
            saved: () => ({ adapter: savedMember(m.id).adapter, value: savedMember(m.id).model }) }),
          choiceField(t("fEffort"), d, base.concat("effort"), { key: "member:" + m.id + ":effort",
            adapter: () => m.adapter, kind: "efforts", blank: t("toolDefault"),
            saved: () => ({ adapter: savedMember(m.id).adapter, value: savedMember(m.id).effort }) }),
          field(t("fBudgetUsd"), d, base.concat("budget", "usd"), { number: true, def: t("noLimit") }),
          field(t("fBudgetTokens"), d, base.concat("budget", "tokens"), { number: true, def: t("noLimit") }),
          field(t("fPriceIn"), d, base.concat("price", "input_per_mtok"), { number: true }),
          field(t("fPriceOut"), d, base.concat("price", "output_per_mtok"), { number: true }),
          field(t("fPriceCached"), d, base.concat("price", "cached_input_per_mtok"), { number: true, def: t("sameAsInput") }),
          field(t("fPriceCacheWrite"), d, base.concat("price", "cache_write_per_mtok"), { number: true, def: t("sameAsInput") })),
        m.billing === "subscription" ? el("p", { class: "muted small", text: t("subscriptionNotCounted") }) : null,
        vendorLine(m, d.adapters, s),
        field(t("fStrengths"), d, base.concat("strengths"), { long: true }),
        el("div", { class: "actions" }, remove)));
    });
    // "New member:" stands before both boxes, so each has a name of its own.
    const newId = el("input", { type: "text", spellcheck: "false", autocomplete: "off", placeholder: t("fId"),
      "aria-label": t("addMemberIdLabel") });
    const newAdapter = el("select", { "aria-label": t("addMemberAdapterLabel") },
      adapterNames.map((a) => el("option", { value: a, text: a })));
    box.append(el("div", { class: "add-member" }, el("span", { text: t("addMember") }), newId, newAdapter,
      button(t("add"), "", () => {
        const id = newId.value.trim();
        if (!id) return;
        if (!Array.isArray(d.members)) d.members = [];
        // The billing comes from the server's defaults for the adapter's
        // type; no vendor is written (the card shows the adapter's).
        const type = L.adapterType(newAdapter.value, d.adapters, s.builtin_adapters || []);
        d.members.push({ id, adapter: newAdapter.value, ceiling: "read",
          billing: L.newMemberBilling(type, s.adapter_defaults) });
        rerender();
      })), el("p", { class: "muted small", text: t("addMemberHint") }));

    const g = eff.guards || {};
    box.append(el("h3", { text: t("setGuards") }), el("div", { class: "form-grid" },
      field(t("fWriteApproval"), d, ["guards", "write_approval"], { options: s.write_approval, kind: "mode",
        def: g.write_approval }),
      field(t("fFinishCheck"), d, ["guards", "finish_check"], { options: s.finish_check, kind: "mode", def: g.finish_check }),
      field(t("fDifferentVendorReview"), d, ["guards", "different_vendor_review"], { bool: true,
        def: g.different_vendor_review }),
      [["max_steps", "fMaxSteps"], ["max_total_usd", "fMaxTotalUsd"], ["max_dispatcher_turns", "fMaxDispatcherTurns"],
        ["max_rejections_in_a_row", "fMaxRejections"], ["identical_assignments", "fIdenticalAssignments"],
        ["max_attach_chars", "fMaxAttachChars"],
        ["dispatcher_timeout_seconds", "fDispatcherTimeout"], ["work_timeout_seconds", "fWorkTimeout"],
        ["max_dispatcher_turn_steps", "fMaxDispatcherTurnSteps"],
        ["max_work_turn_steps", "fMaxWorkTurnSteps"]].map(([k, label]) => field(t(label), d, ["guards", k], { number: true,
        def: g[k] === null || g[k] === undefined ? t("noLimit") : g[k] }))),
    el("h3", { text: t("setOther") }), el("div", { class: "form-grid" },
      field(t("fMaxResultChars"), d, ["max_result_chars"], { number: true, def: eff.max_result_chars }),
      field(t("fProjectRecordRuns"), d, ["project_record_runs"], { number: true, def: eff.project_record_runs }),
      field(t("fProjectRecordKept"), d, ["project_record_kept"], { number: true, def: eff.project_record_kept }),
      field(t("fProjectRecordKeptChars"), d, ["project_record_kept_chars"], { number: true,
        def: eff.project_record_kept_chars })),
    el("p", { class: "muted small", text: t("formJsonOnly") }));
  }

  function valueNode(v) {
    if (v === null || v === undefined) return el("em", { class: "muted", text: t("notSet") });
    if (typeof v === "string") return v.length > 120 || v.includes("\n") ? longText(v) : el("span", { text: v });
    if (typeof v === "object") return longText(JSON.stringify(v, null, 2));
    return el("span", { text: String(v) });
  }

  async function confirmSave(obj, plan, note, showError) {
    const loosening = plan.changes.filter((c) => c.loosens);
    const body = [];
    if (note) body.push(el("p", { class: "warn", text: note }));
    body.push(el("p", { text: t("saveTo", plan.settings_file) }));
    if (plan.old_problem) body.push(el("p", { class: "warn" }, t("oldProblem"), " ", plan.old_problem));
    if (plan.same_in_effect) body.push(el("p", { text: t("sameInEffect") }));
    else {
      body.push(el("table", { class: "grid changes-table" },
        el("thead", null, el("tr", null, ["colField", "colOld", "colNew"].map((k) => el("th", { text: t(k) })))),
        el("tbody", null, plan.changes.map((c) => el("tr", { class: c.loosens ? "loosens" : "" },
          el("td", null, el("span", { class: "path", text: c.path }),
            c.added ? tag(t("added")) : null, c.removed ? tag(t("removed"), "bad") : null,
            c.loosens ? tag(t("loosens"), "loose") : null),
          el("td", null, valueNode(c.old)), el("td", null, valueNode(c.new)))))));
    }
    if (loosening.length) body.push(el("p", { class: "warn", text: t("loosensNote", loosening.length) }));
    body.push(el("p", { class: "muted small", text: t("saveBackupNote", plan.keep_backups) }),
      el("p", { class: "muted small", text: t("runsKeepConfig") }));
    const ok = await askConfirm({ title: t("saveTitle"), body, confirm: t("save"), danger: loosening.length > 0 });
    if (!ok) return;
    try {
      const res = await api("POST", "/api/settings/save", { settings: obj, confirm: plan.confirm });
      app.sfile = null;
      app.draft = null;
      app.settings = null;
      app.settingsNote = res.backup ? t("savedBackup", res.backup) : t("saved");
      renderSettings();
    } catch (e) {
      if (e.status === 409 && e.body && e.body.preview) {
        await confirmSave(obj, e.body.preview, t("changedSinceSave"), showError);
        return;
      }
      showError(e.message);
    }
  }

  function renderTeamInfo(box, s) {
    const yn = (v) => (v ? t("keySet") : t("keyNotSet"));
    box.append(el("h3", { text: t("setAdapters") }), el("table", { class: "grid" },
      el("thead", null, el("tr", null, ["colAdapter", "colType", "colCommand", "colModel", "colKey", "colUsedBy"]
        .map((k) => el("th", { text: t(k) })))),
      el("tbody", null, s.adapters.map((a) => el("tr", null,
        el("td", { text: a.name + (a.defined ? "" : " " + t("builtin")) }), el("td", { text: a.type }),
        el("td", { text: a.base_url || (a.command && a.command.length ? a.command.join(" ") : t("toolDefault")) }),
        el("td", { text: a.model || "" }),
        el("td", { text: a.key_env ? a.key_env + ": " + yn(a.key_set) : "—" }),
        el("td", { text: (a.used_by || []).join(", ") })))) ),
    el("p", { class: "muted small", text: t("keyNote") }));
    const roles = (s.effective.roles || []).map((r) => r.id);
    box.append(el("p", { class: "small", text: t("rolesLine",
      roles.map((r) => valueText("role", r)).join(", ") || t("none")) }));

    // The lists each adapter in use gives (asked when the settings open; the
    // server keeps them; the button asks every adapter in use again).
    const inUse = s.adapters.filter((a) => (a.used_by || []).length).map((a) => a.name);
    for (const name of inUse) loadModelList(name, false);
    // The tools table has nine columns: it scrolls inside its
    // own box on a narrow window instead of widening the whole page.
    const modelsBox = el("div", { class: "table-scroll" });
    const ask = button(t("refreshLists"), "", () => {
      for (const name of inUse) loadModelList(name, true);
    });
    // Each cell has its column's class (col-...): style.css gives the long
    // columns room to wrap and keeps the short ones on one line.
    const listCell = (name, st, kind) => {
      const col = "col-" + kind;
      if (!st || st.state === "loading") return el("td", { class: col + " muted", text: t("checking") });
      if (st.state !== "ok") return el("td", { class: col + " warn", text: listNote(name, kind, st) });
      const items = st.entry[kind] || [];
      // Efforts capitalized ("High"); model names as the adapter gives them.
      const shown = kind === "efforts" ? items.map((x) => valueText("effort", x)) : items;
      return el("td", { class: col, text: shown.length ? shown.join(", ") : t("listEmpty") });
    };
    const drawLists = () => {
      ask.disabled = inUse.some((n) => app.modelLists[n] && app.modelLists[n].state === "loading");
      // Then what each tool may do at its levels (the adapter's "limits"):
      // not verified, not applicable, or unknown on an older server.
      // The four limit columns come before the notes, so a
      // 1024-pixel window shows them without scrolling; the notes are last.
      modelsBox.replaceChildren(inUse.length ? el("table", { class: "grid tools" },
        el("thead", null, el("tr", null, ["colAdapter", "colModels", "colListSource", "colEfforts"]
          .concat(L.LIMITS.map((k) => "colLimit_" + k), ["colListNotes"])
          .map((k) => el("th", { text: t(k), title: has(k + "Help") ? t(k + "Help") : null })))),
        el("tbody", null, inUse.map((name) => {
          const st = app.modelLists[name];
          const e = st && st.state === "ok" ? st.entry : null;
          const lim = e ? L.limitCells(e) : null;
          return el("tr", null, el("th", { class: "col-adapter", text: name }), listCell(name, st, "models"),
            el("td", { class: "col-source small", text: e ? sourceText(e) : "" }), listCell(name, st, "efforts"),
            L.LIMITS.map((k) => el("td", { class: "col-limit small limit-" + (lim ? lim[k] : "none"),
              text: lim ? t("limit_" + lim[k]) : "" })),
            el("td", { class: "col-notes muted small", text: e ? [...(e.notes || []),
              t("listAsked", (e.asked_at || "").replace("T", " ").slice(0, 19))].join(" ") : "" }));
        }))) : el("p", { class: "muted small", text: t("none") }));
    };
    app.modelSyncs.push(drawLists);
    drawLists();
    const result = el("div", { class: "checks" });
    const check = button(t("checkMembers"), "", () => loadChecks("fresh", result, check));
    box.append(el("h3", { text: t("setTools") }),
      el("details", { class: "inline-help" },
        el("summary", { text: t("toolsHelpToggle") }),
        el("p", { class: "muted small", text: t("askModelsHint") })),
      modelsBox, el("div", { class: "actions" }, ask, check), result);
    // The team page never checks by itself: it shows the answer there is
    // (this page's, else the one the server kept) and the button.
    if (app.checks) renderChecks(result);
    else loadChecks("cached", result, check);
  }

  // Where an adapter's model list came from; the reason is the
  // adapter's own words (English, like the engine's).
  function sourceText(entry) {
    const src = L.listSource(entry);
    const at = src.at.slice(11, 16); // HH:MM, the service's local time
    if (src.kind === "live") return t("srcLive", at);
    if (src.kind === "builtin") return t("srcBuiltin", src.reason);
    if (src.kind === "bundled") return t("srcBundled", src.reason);
    if (src.kind === "configured") return t("srcConfigured", src.reason);
    if (src.kind === "none") return t("srcNone", src.reason);
    return t("srcUnknown");
  }

  // -- stopping the server (0.1.0) ---------------------------------------------
  //
  // The side bar's "stop the server": the confirmation has the focus on
  // "Cancel" (askConfirm) and says that running runs are interrupted safely
  // and can be resumed later. POST /api/server/stop answers {stopping,
  // interrupted: [run ids]} and the server then exits; the page says so and
  // stops asking it anything (no endless reconnecting).

  async function stopServer(from) {
    const open = app.runs.filter((r) => (r.driver || {}).by === "here" && !r.ended).length;
    const ok = await askConfirm({ title: t("stopServerTitle"),
      body: [el("p", { text: t("stopServerText") }),
        el("p", { class: "muted small", text: open ? t("stopServerOpen", open) : t("stopServerNoneOpen") })],
      confirm: t("stopServerConfirm"), danger: true });
    if (!ok) {
      if (from.isConnected) from.focus();
      return;
    }
    const errBox = document.getElementById("server-error");
    errBox.hidden = true;
    from.disabled = true;
    let res = null;
    try {
      res = await api("POST", "/api/server/stop", {});
    } catch (e) {
      // No answer at all: the server may have exited before answering.
      if (e.status !== 0) {
        errBox.textContent = t("stopServerFailed", e.message);
        errBox.hidden = false;
        from.disabled = false;
        return;
      }
    }
    serverStopped(L.stopResult(res));
  }

  function serverStopped(info) {
    for (const id of app.timers) clearInterval(id);
    app.timers = [];
    closeRun();
    app.stopped = info;
    app.runs = L.runsAfterStop(app.runs);
    app.view = "stopped";
    setBanner(null);
    setConn("stopped");
    for (const id of ["new-run", "open-settings", "new-folder", "stop-server"]) {
      document.getElementById(id).disabled = true;
    }
    renderRuns();
    updateTitle();
    renderView();
  }

  function renderStopped() {
    const ids = app.stopped.interrupted;
    const text = ids === null ? t("serverStoppedUnconfirmed")
      : ids.length ? t("serverStoppedText", ids.length) : t("serverStoppedNone");
    // The DOM's replaceChildren writes a null child as the text "null", so
    // the list is left out rather than passed as null.
    const list = ids && ids.length
      ? [el("ul", { class: "stopped-runs" }, ids.map((id) => {
        const li = el("li", { text: runDisplayName(id) || t("runFallbackTitle") });
        li.dataset.runId = id;
        return li;
      }))] : [];
    view().replaceChildren(el("h2", { text: t("serverStoppedTitle") }), el("p", { text }), ...list,
      el("p", { class: "muted small", text: t("serverStoppedHint") }));
  }

  function tick() {
    const now = Date.now();
    document.querySelectorAll(".elapsed[data-since]").forEach((node) => {
      const since = Date.parse(node.getAttribute("data-since"));
      if (!isNaN(since)) node.textContent = seconds(Math.max(0, (now - since) / 1000));
    });
  }

  // -- start ----------------------------------------------------------------

  function renderStatic() {
    document.documentElement.lang = app.lang === "zh" ? "zh-CN" : "en";
    document.querySelectorAll("[data-i18n]").forEach((node) => {
      node.textContent = t(node.getAttribute("data-i18n"));
    });
    document.getElementById("lang").textContent = t("langSwitch");
    applyTheme();
    if (app.banner) setBanner(app.banner);
    setConn(app.conn); // in the new language at once
    renderNotify();
  }

  // Real input (not the page scrolling itself) says the user is there; the
  // window being focused, blurred, hidden or shown changes whether a run is
  // being read. Pointer moves count at most once a second.
  function watchPresence() {
    let lastMove = 0;
    const opts = { capture: true, passive: true };
    for (const k of ["pointerdown", "wheel", "keydown", "touchstart"]) window.addEventListener(k, onInput, opts);
    window.addEventListener("pointermove", () => {
      const now = Date.now();
      if (now - lastMove < 1000) return;
      lastMove = now;
      onInput();
    }, opts);
    const changed = () => {
      checkRead();
      timelinePresence();
    };
    window.addEventListener("focus", changed);
    window.addEventListener("blur", changed);
    document.addEventListener("visibilitychange", () => {
      changed();
      renderNotify(); // the permission may have been changed in the browser meanwhile
    });
  }

  // The runs list keeps its order while the pointer is over it or focus is
  // in it, and takes the waiting order when they leave.
  function watchRunsList() {
    const list = document.getElementById("runs");
    const release = () => {
      if (!listHeld()) renderRuns();
    };
    list.addEventListener("pointerenter", () => { app.listHover = true; });
    list.addEventListener("pointerleave", () => {
      app.listHover = false;
      release();
    });
    list.addEventListener("focusin", () => { app.listFocus = true; });
    list.addEventListener("focusout", (e) => {
      if (e.relatedTarget && list.contains(e.relatedTarget)) return;
      app.listFocus = false;
      release();
    });
  }

  function main() {
    window.crewdeskDebug = () => ({
      runId: app.run ? app.run.id : null,
      workdir: app.run && app.run.state ? app.run.state.workdir : null,
      settingsFile: (app.sfile && app.sfile.settings_file) || (app.settings && app.settings.settings_file) || null,
      config: app.run ? app.run.debugConfig || null : null,
      projectRecord: app.run ? app.run.debugProjectRecord || null : null,
      kept: app.run ? app.run.debugKept || null : null,
      snapshotRefs: app.run && app.run.changes ? app.run.changes.refs || null : null,
      runs: app.runs.map((r) => ({
        run_id: r.run_id,
        name: runName(r.run_id) || null,
        project_id: r.project_id || null,
        workdir: r.workdir || null,
        status: r.status,
        cost: r.cost || null,
      })),
      session: app.session ? { home: app.session.home, version: app.session.version } : null,
    });
    readToken();
    renderStatic();
    document.getElementById("theme").addEventListener("click", () => {
      app.theme = L.nextTheme(app.theme);
      try {
        localStorage.setItem(THEME_KEY, app.theme);
      } catch (e) {
        // kept for this page only
      }
      applyTheme();
    });
    document.getElementById("lang").addEventListener("click", () => {
      app.lang = app.lang === "zh" ? "en" : "zh";
      localStorage.setItem(LANG_KEY, app.lang);
      renderStatic();
      if (app.view === "run" && app.run) {
        renderRunView(app.run);
        renderRuns();
      } else {
        renderView();
      }
    });
    document.getElementById("new-run").addEventListener("click", () => openNew());
    const folderBtn = document.getElementById("new-folder");
    folderBtn.addEventListener("click", () => newFolder(folderBtn));
    document.getElementById("open-settings").addEventListener("click", () => openSettings());
    const stopBtn = document.getElementById("stop-server");
    stopBtn.addEventListener("click", () => stopServer(stopBtn));
    const notifyMenu = document.getElementById("notify-menu");
    if (notifyMenu) {
      document.addEventListener("click", (e) => {
        if (notifyMenu.open && !notifyMenu.contains(e.target)) notifyMenu.open = false;
      });
      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && notifyMenu.open) notifyMenu.open = false;
      });
    }
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", () => { if (app.run) updateJump(app.run); }, { passive: true });
    watchPresence();
    watchRunsList();
    window.addEventListener("hashchange", () => {
      const got = readToken();
      if (app.stopped) {
        if (got) location.reload();
        return;
      }
      loadRuns();
      if (app.run && app.run.waitToken) restartStream(app.run);
    });
    // The runs list is read in the background too, so that the tab's title
    // says when a run waits for an answer even while another tab is in front.
    app.timers.push(setInterval(loadRuns, 5000), setInterval(tick, 1000), setInterval(loadSession, 30000));
    const last = sessionStorage.getItem(RUN_KEY);
    if (last && app.token) openRun(last);
    else renderHome();
    loadSession();
    loadRuns();
  }

  main();
})();
