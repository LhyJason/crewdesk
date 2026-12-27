// Small decisions of the page, kept apart from the DOM: no
// document, no storage, no clock of their own; app.js passes everything in.
// The real judgement (what a run may do) stays in the server and the engine;
// these only decide what the page shows and when it speaks up.
"use strict";

(function (root) {
  const FOLLOW_PX = 4; // this close to the bottom counts as at the bottom
  const JUMP_PX = 48; // further from the bottom than this: offer "jump to latest"
  const READ_INPUT_MS = 180 * 1000; // real input this recently: the user is there
  const MERGE_MS = 5000; // notifications for one run this close together: one
  const FRESH_END_MS = 30 * 60 * 1000; // an end older than this is no longer news
  const GUARD_MS = 400; // an answer card ignores activation this soon after it appears

  // Following the end of the timeline. ``prevY`` and ``y`` are the scroll
  // position before and now, ``dist`` how far the bottom is now. At the bottom
  // the page follows; moving up (wheel, keys, scrollbar, touch) away from it
  // stops following; content growing below changes nothing by itself.
  function followAfterScroll(follow, prevY, y, dist) {
    if (dist <= FOLLOW_PX) return true;
    if (y < prevY) return false;
    return follow;
  }

  function showJump(follow, dist) {
    return !follow && dist > JUMP_PX;
  }

  // Whether the user is reading run ``runId`` now: it is the run on screen,
  // the page is visible and focused, and there was real input (pointer,
  // wheel, key) in the last 180 seconds.
  function isReading(runId, ctx) {
    return !!runId && ctx.openRun === runId && !!ctx.visible && !!ctx.focused &&
      typeof ctx.lastInput === "number" && ctx.now - ctx.lastInput <= READ_INPUT_MS;
  }

  // What in a run's summary asks for the user's attention: a pause this page
  // can answer ("waiting", keyed by the pause), an end ("ended"), or driving
  // it here failed ("failed", keyed by the reason). Null: nothing.
  function attentionOf(s) {
    const d = s.driver || {};
    if (s.ended) return { kind: "ended", key: "end" };
    if (s.status === "waiting" && d.by === "here" && s.pending_id) {
      return { kind: "waiting", key: "w:" + s.pending_id };
    }
    if (d.by === "nobody" && d.error) return { kind: "failed", key: "f:" + d.error };
    return null;
  }

  // Whether to show a desktop notification for ``event`` ({runId, kind});
  // "show", or why not. Not while the page is visible, focused and showing
  // that run; one per run in any 5 seconds.
  function notifyDecision(event, ctx) {
    if (!ctx.supported) return "unsupported";
    if (ctx.permission !== "granted") return "no_permission";
    const on = event.kind === "waiting" ? ctx.prefs.waiting : ctx.prefs.ended;
    if (!on) return "off";
    if (ctx.visible && ctx.focused && ctx.openRun === event.runId) return "in_view";
    const last = ctx.lastShown[event.runId];
    if (typeof last === "number" && ctx.now - last < MERGE_MS) return "merged";
    return "show";
  }

  function time(ts) {
    const v = Date.parse(ts || "");
    return isNaN(v) ? 0 : v;
  }

  // The order of the runs list: runs waiting for you (the newest pause
  // first); then runs that ended or failed while you were not reading them,
  // for 30 minutes after (the newest first); then runs working here; then the
  // rest in the order given (the server's: newest run first).
  function orderRuns(runs, unread, now) {
    const ranked = runs.map((r, i) => {
      const by = (r.driver || {}).by;
      const mark = unread[r.run_id];
      let group = 3;
      let at = 0;
      if (r.status === "waiting" && by === "here") {
        group = 0;
        at = time(r.pending_since);
      } else if (mark && ((mark.kind === "ended" && r.ended) || (mark.kind === "failed" && !r.ended))) {
        const when = mark.kind === "ended" ? (time(r.ended_at) || mark.at) : mark.at;
        if (now - when <= FRESH_END_MS) {
          group = 1;
          at = when;
        }
      }
      if (group === 3 && r.status === "running" && by === "here") group = 2;
      return { r, i, group, at };
    });
    ranked.sort((a, b) => a.group - b.group || b.at - a.at || a.i - b.i);
    return ranked.map((x) => x.r);
  }

  // The runs list grouped by project and folder. ``runs`` are in
  // the order the list shows them (orderRuns, or the order held while the
  // pointer or focus is in the list); each has ``project``, the server's key
  // (null for a run without a readable folder). ``groups`` is the server's
  // view of groups.json: when it is not ok, there are no folders.
  // Returns {folders: [{id, name, projects}], top: [projects], other: [runs]},
  // a project being {key, runs}. Folders keep their order (as made); among
  // the projects of one folder, or outside, a project comes where its first
  // run comes in ``runs``, so the one holding the most urgent run is first.
  // A placement naming a folder that is not there is ignored (outside).
  function groupRuns(runs, groups) {
    const ok = !!(groups && groups.ok);
    const folders = ok && Array.isArray(groups.folders) ? groups.folders : [];
    const placed = ok && groups.projects ? groups.projects : {};
    const byKey = new Map();
    const order = [];
    const other = [];
    for (const r of runs || []) {
      if (!r) continue;
      const key = r.project;
      if (!key) {
        other.push(r);
        continue;
      }
      let p = byKey.get(key);
      if (!p) {
        p = { key, runs: [] };
        byKey.set(key, p);
        order.push(p);
      }
      p.runs.push(r);
    }
    const out = { folders: folders.map((f) => ({ id: f.id, name: f.name, projects: [] })), top: [], other };
    const byId = new Map(out.folders.map((f) => [f.id, f]));
    for (const p of order) {
      const fid = Object.prototype.hasOwnProperty.call(placed, p.key) ? placed[p.key] : null;
      const f = fid ? byId.get(fid) : undefined;
      if (f) f.projects.push(p);
      else out.top.push(p);
    }
    return out;
  }

  // What a group header shows of the runs under it: how many wait for an
  // answer this page can give (``waiting``: a Set of run ids, the same as the
  // tab title counts) and whether any is marked unread.
  function groupMarks(runs, unread, waiting) {
    let n = 0;
    let marked = false;
    for (const r of runs || []) {
      if (waiting && waiting.has(r.run_id)) n += 1;
      if (unread && unread[r.run_id]) marked = true;
    }
    return { waiting: n, unread: marked };
  }

  // The runs under a folder: those of all its projects.
  function folderRuns(folder) {
    const out = [];
    for (const p of (folder && folder.projects) || []) out.push(...p.runs);
    return out;
  }

  function pathParts(path) {
    return String(path || "").split(/[\\/]/).filter(Boolean);
  }

  // The label of each project header: its folder's name; where two projects
  // have the same, as many parent folders as tell them apart; where even the
  // whole paths are the same (one folder cloned again, say), a short part of
  // the project key. ``projects``: [{key, workdir}]. Returns key -> label.
  function projectLabels(projects) {
    const list = (projects || []).filter((p) => p && p.key);
    const depth = new Map(list.map((p) => [p.key, 1]));
    const label = (p) => {
      const parts = pathParts(p.workdir);
      return parts.length ? parts.slice(-depth.get(p.key)).join("/") : "?";
    };
    for (let round = 0; round < 64; round++) {
      const seen = new Map();
      for (const p of list) {
        const l = label(p);
        if (!seen.has(l)) seen.set(l, []);
        seen.get(l).push(p);
      }
      let grew = false;
      for (const same of seen.values()) {
        if (same.length < 2) continue;
        for (const p of same) {
          if (depth.get(p.key) < pathParts(p.workdir).length) {
            depth.set(p.key, depth.get(p.key) + 1);
            grew = true;
          }
        }
      }
      if (!grew) break;
    }
    const counts = new Map();
    for (const p of list) counts.set(label(p), (counts.get(label(p)) || 0) + 1);
    const out = {};
    for (const p of list) {
      const l = label(p);
      out[p.key] = counts.get(l) > 1 ? l + " · " + String(p.key).replace(/^id:/, "").slice(0, 8) : l;
    }
    return out;
  }

  // The choices of a model or effort select: "not set" first, then what the
  // adapter listed, then each of ``extra`` ({value, kind}) that the list
  // lacks, with its kind ("saved", "own", "wait", "unchecked"; see
  // matchChoice), so that opening and saving never changes a value unseen.
  function choiceOptions(listed, extra) {
    const out = [{ value: "", kind: "unset" }];
    const seen = new Set([""]);
    for (const v of listed || []) {
      if (typeof v === "string" && !seen.has(v)) {
        seen.add(v);
        out.push({ value: v, kind: "listed" });
      }
    }
    for (const x of extra || []) {
      if (!x || x.value === undefined || x.value === null) continue;
      const s = String(x.value);
      if (!seen.has(s)) {
        seen.add(s);
        out.push({ value: s, kind: x.kind || "own" });
      }
    }
    return out;
  }

  function isSet(v) {
    return v !== undefined && v !== null && v !== "";
  }

  // A model or effort follows the adapter of the member that uses it.
  // ``origin`` is the adapter a value was chosen for.
  // When the form opens (or a JSON edit comes back to the form) a value equal
  // to the saved one belongs to the saved file's adapter for that field;
  // any other value was written for the field's adapter as it is now.
  function initialOrigin(value, saved, adapter) {
    if (isSet(value) && saved && saved.adapter && String(value) === String(saved.value)) {
      return saved.adapter;
    }
    return adapter;
  }

  // One model or effort field against the list of its adapter now.
  // f: {value, adapter, origin, saved: {adapter, value}, list: {state, items}}
  // (list.state: "ok", "loading", "error", "unsaved" or undefined = not asked yet).
  // Returns {action, value, origin, label, block}:
  //   action "keep": nothing to change; "adopt": the value came from another
  //     adapter and the new list has it, so it now belongs to the new one;
  //     "clear": the new list lacks it, so it is cleared (value undefined);
  //     "wait": the new list is not there yet; "unchecked": there is no list
  //     to check it against (asking failed, adapter not saved, empty list).
  //   label: how the select shows a value the list lacks: "saved" (the
  //     file's own value for this same adapter: "current value, not in the
  //     tool's list"), "own" (written for this adapter outside the list),
  //     "wait", "unchecked"; null when listed or not set.
  //   block: "wait" (preview waits for the list) or "decide" (the user keeps
  //     it or clears it first), else null.
  function matchChoice(f) {
    const adapter = f.adapter;
    const saved = f.saved || {};
    const list = f.list || {};
    const items = list.state === "ok" ? (list.items || []).map(String) : [];
    if (!isSet(f.value)) return { action: "keep", value: undefined, origin: adapter, label: null, block: null };
    const v = String(f.value);
    const listed = items.includes(v);
    if (!adapter || f.origin === adapter) {
      const savedHere = !!adapter && adapter === saved.adapter && v === String(saved.value);
      return { action: "keep", value: v, origin: f.origin, block: null,
        label: listed ? null : savedHere ? "saved" : "own" };
    }
    if (!list.state || list.state === "loading") {
      return { action: "wait", value: v, origin: f.origin, label: "wait", block: "wait" };
    }
    if (listed) return { action: "adopt", value: v, origin: adapter, label: null, block: null };
    if (items.length) return { action: "clear", value: undefined, origin: adapter, label: null, block: null };
    return { action: "unchecked", value: v, origin: f.origin, label: "unchecked", block: "decide" };
  }

  // Why the settings preview may not start yet: "decide" (a carried-over
  // value could not be checked and waits for the user), "wait" (a list the
  // form needs is still being asked for), or null.
  function previewBlock(blocks) {
    const all = blocks || [];
    if (all.includes("decide")) return "decide";
    if (all.includes("wait")) return "wait";
    return null;
  }

  // Where an adapter's model list came from (the server's ``models_source``):
  // live, builtin, bundled (the tool's own offline list, not checked against
  // the account), configured, none, or unknown for anything else.
  function listSource(entry) {
    const kinds = ["live", "builtin", "bundled", "configured", "none"];
    const kind = entry && kinds.includes(entry.models_source) ? entry.models_source : "unknown";
    return { kind, reason: (entry && entry.models_reason) || "", at: (entry && entry.asked_at) || "" };
  }

  function sameOps(a, b) {
    const x = (a || []).slice().sort();
    const y = (b || []).slice().sort();
    return x.length === y.length && x.every((v, i) => v === y[i]);
  }

  // The undo buttons of one step or undo in the Changes tab:
  // "undo X" while X is in place; "go back to before X" wherever the
  // engine's effect of going back undoes something, except where it would
  // undo exactly what undoing X alone does (the last step), so one button.
  // ``can``: this page may undo now (the server checks again).
  // A step whose snapshots before and after are the same ("no changes, not
  // counted as a change") offers no undo of either kind: it has
  // nothing of its own to undo, and going back from the next step does the rest.
  function undoButtons(e, can) {
    if (!can || !e || (e.kind !== "step" && e.kind !== "undo")) return { alone: false, goBack: false };
    if (e.not_a_change) return { alone: false, goBack: false };
    const alone = !e.undone_by;
    const later = e.and_later || { undoes: [], restores: [] };
    const now = e.alone || { undoes: [], restores: [] };
    const same = alone && sameOps(now.undoes, later.undoes) && sameOps(now.restores, later.restores);
    return { alone, goBack: (later.undoes || []).length > 0 && !same };
  }

  // Whether the Changes tab offers "show diff" for an entry: not when the
  // snapshots are gone or the repository is broken, nor for a step that
  // changed nothing (its diff is empty).
  function diffOffered(e, data) {
    return !!e && !e.not_a_change && !(data && (data.snapshots_removed || data.repo_problem));
  }

  // Whether an answer card ignores an activation: a held key repeating, or
  // anything within 400 ms of the card appearing.
  function blockActivation(shownAt, now, repeat) {
    return !!repeat || now - shownAt < GUARD_MS;
  }

  // The first line of a text, cut to ``max`` characters.
  function shortLine(text, max) {
    const line = String(text || "").trim().split("\n")[0].trim();
    const chars = Array.from(line);
    return chars.length > max ? chars.slice(0, max - 1).join("") + "…" : line;
  }

  // Keep at most ``max`` entries of an object of {at: ...} marks, the newest.
  function bounded(marks, max) {
    const keys = Object.keys(marks);
    if (keys.length <= max) return marks;
    keys.sort((a, b) => (marks[b].at || 0) - (marks[a].at || 0));
    const out = {};
    for (const k of keys.slice(0, max)) out[k] = marks[k];
    return out;
  }

  // -- the message box (DESIGN section 19) ------------------------------------
  //
  // The page reads a message only to show a hint and offer a level; the
  // server reads it again with the same rules (crewdesk/engine/messages.py)
  // and refuses anything unclear before writing it.

  const MESSAGE_MODES = ["normal", "race", "split", "debate"];
  const LEVELS = ["chat", "read", "edit", "run"];
  const ID_CHARS = "A-Za-z0-9_.\\-";
  const LEADING = new RegExp("^\\s*@([A-Za-z0-9][" + ID_CHARS + "]*)");
  const MENTION = new RegExp("(^|[^" + ID_CHARS + "@])@([A-Za-z0-9][" + ID_CHARS + "]*)", "g");

  function trimName(raw) {
    return raw.replace(/[._-]+$/, "") || raw;
  }

  function findId(name, ids) {
    const low = name.toLowerCase();
    return ids.filter((i) => i.toLowerCase() === low);
  }

  // Who a message is for: {kind: "empty"}, {kind: "plain", slash},
  // {kind: "direct", member} or {kind: "error", code, name, names}
  // (codes as the server's: unknown_member, ambiguous_member, two_members,
  // mention_inside). The dispatcher's member may be named like any member:
  // {kind: "direct", member, dispatcher: true}. Without @ the
  // message is for the dispatcher to decide.
  function parseMessage(text, ids, dispatcher) {
    text = String(text || "");
    if (!text.trim()) return { kind: "empty" };
    let target = null;
    let skip = 0;
    const lead = LEADING.exec(text);
    if (lead) {
      const name = trimName(lead[1]);
      const found = findId(name, ids);
      if (found.length > 1) return { kind: "error", code: "ambiguous_member", name };
      if (!found.length) return { kind: "error", code: "unknown_member", name };
      target = found[0];
      skip = lead[0].length;
    }
    const others = [];
    MENTION.lastIndex = 0;
    let m;
    while ((m = MENTION.exec(text)) !== null) {
      const at = m.index + m[1].length;
      const found = findId(trimName(m[2]), ids);
      if (at >= skip && found.length === 1 && found[0] !== target && !others.includes(found[0])) {
        others.push(found[0]);
      }
    }
    if (others.length) {
      return { kind: "error", code: target ? "two_members" : "mention_inside", name: target,
        names: others };
    }
    if (target) return { kind: "direct", member: target, dispatcher: !!dispatcher && target === dispatcher };
    return { kind: "plain", slash: /^\s*\//.test(text) };
  }

  // The levels a direct assignment may ask for: when the server gave the
  // member's actual usable levels on this machine (``usable``, an array),
  // only those (in LEVELS order, still bounded by ``ceiling`` if given);
  // otherwise up to the member's ceiling. The server checks again.
  function levelChoices(ceiling, usable) {
    const i = LEVELS.indexOf(ceiling);
    const upTo = i < 0 ? [] : LEVELS.slice(0, i + 1);
    if (Array.isArray(usable)) {
      const allowed = new Set(usable);
      return (i < 0 ? LEVELS : upTo).filter((lv) => allowed.has(lv));
    }
    return upTo;
  }

  // Read; a member that can only chat gets chat.
  function defaultLevel(choices) {
    if (choices.includes("read")) return "read";
    return choices.includes("chat") ? "chat" : null;
  }

  // What a key in the message box does: "send" (Enter), "default" (anything
  // else, Shift+Enter makes a new line) or "ignore" (an input method is
  // composing: Enter picks its candidate and must never send).
  function messageKey(e) {
    if (e.key !== "Enter") return "default";
    if (e.isComposing || e.keyCode === 229) return "ignore";
    if (e.shiftKey || e.altKey || e.ctrlKey || e.metaKey) return "default";
    return "send";
  }

  // -- debates, races and splits (DESIGN section 19, second batch) -------------
  //
  // The page offers the ticks, the level, the comparer and the parts, and
  // says what will happen; the server checks everything again
  // (crewdesk/engine/messages.py mode_request) before writing anything.

  const STANCES = ["for", "against", "neutral"];

  function stanceOf(i) {
    return STANCES[i % STANCES.length];
  }

  // Who may be ticked (or get a part), in the team's order: every member
  // for a race or a split, the dispatcher's member included;
  // every member but the dispatcher for a debate (the dispatcher judges it).
  function modeCandidates(ids, dispatcher, mode) {
    return (ids || []).filter((i) => mode !== "debate" || i !== dispatcher);
  }

  // The levels every racer may work at: intersection of each racer's usable
  // levels (or up to its ceiling when usable levels were not given).
  function raceLevels(racers, ceilings, usableLevels) {
    if (!racers.length) return LEVELS.slice();
    let common = LEVELS.slice();
    for (const r of racers) {
      const avail = levelChoices((ceilings || {})[r], usableLevels && usableLevels[r]);
      common = common.filter((lv) => avail.includes(lv));
    }
    return common;
  }

  // Edit when every racer may edit, else the highest level they all have.
  function defaultRaceLevel(choices) {
    if (choices.includes("edit")) return "edit";
    return choices.length ? choices[choices.length - 1] : null;
  }

  // The first member who does not race and is not the dispatcher; when
  // there is none, the dispatcher's member if it does not race (it may
  // compare; it may also race, and a
  // racer never compares); else nobody. The server also skips one whose
  // tool cannot read or chat here.
  function defaultComparer(ids, dispatcher, racers) {
    return comparerChoices(ids, dispatcher, racers)[0] || null;
  }

  // Who may be chosen to compare a race: every member who does not race,
  // the dispatcher's member last.
  function comparerChoices(ids, dispatcher, racers) {
    const out = (ids || []).filter((i) => i !== dispatcher && !racers.includes(i));
    if (dispatcher && (ids || []).includes(dispatcher) && !racers.includes(dispatcher)) out.push(dispatcher);
    return out;
  }

  // What a debate, race or split will do, as {ok, key, args} for the line
  // under the box, or {ok: false, code, args} when it cannot be sent (codes
  // as the server's). o: {members, level, comparer ("" default, null
  // nobody), split ("dispatcher" | "user"), parts [{member, text}], ids,
  // dispatcher, ceilings, text}.
  // A plan that can be sent also has ``steps``: [key, args] of the sentence
  // saying how many steps it takes (DESIGN section 19, "cost": the page says
  // how many steps a mode runs before it is sent). The member
  // steps all count against the run's step limit.
  function modePlan(mode, o) {
    const members = o.members || [];
    if (mode === "normal") return { ok: true, key: null, args: [] };
    if (o.text !== undefined && LEADING.test(String(o.text))) return { ok: false, code: "mode_with_name", args: [] };
    if (mode === "debate") {
      if (members.length < 2) return { ok: false, code: "too_few_members", args: [members.length] };
      // Two rounds, one statement each, then the dispatcher's judging turn.
      return { ok: true, key: "plan_debate", args: [members.slice(), o.dispatcher || "?"],
        steps: ["planSteps_debate", [members.length * 2, members.length]] };
    }
    if (mode === "race") {
      if (members.length < 2) return { ok: false, code: "too_few_members", args: [members.length] };
      const choices = raceLevels(members, o.ceilings, o.levels);
      if (!o.level || !choices.includes(o.level)) return { ok: false, code: "level_ceiling", args: [o.level || "?"] };
      let comparer = o.comparer;
      if (comparer === "" || comparer === undefined) comparer = defaultComparer(o.ids, o.dispatcher, members);
      if (comparer && members.includes(comparer)) return { ok: false, code: "comparer_racer", args: [comparer] };
      const writes = o.level === "edit" || o.level === "run";
      // One copy per racer, then the comparison (when someone compares).
      return { ok: true, key: writes ? "plan_race_write" : "plan_race_read",
        args: [members.join(", "), o.level, comparer || null, !!comparer && comparer === o.dispatcher],
        steps: comparer ? ["planSteps_race_compare", [members.length + 1, members.length]]
          : ["planSteps_race", [members.length]] };
    }
    if (mode === "split") {
      // How many parts the dispatcher proposes is known only at its card.
      if (o.split !== "user") {
        return { ok: true, key: "plan_split_dispatcher", args: [o.dispatcher || "?"],
          steps: ["planSteps_split_dispatcher", []] };
      }
      const parts = (o.parts || []).filter((p) => String(p.text || "").trim());
      if (parts.length < 2) return { ok: false, code: "too_few_members", args: [parts.length] };
      // args[2]: the dispatcher's member has a part (the user's choice, so
      // it does that part without a self_assign pause).
      // One step per part at least; the dispatcher adds the tests and reviews.
      return { ok: true, key: "plan_split_user", args: [parts.map((p) => p.member).join(", "), o.dispatcher || "?",
        !!o.dispatcher && parts.some((p) => p.member === o.dispatcher)],
        steps: ["planSteps_split_user", [parts.length]] };
    }
    return { ok: false, code: "bad_mode", args: [mode] };
  }

  // The whitespace of Python's str.strip(), which the server uses to drop an
  // empty part; JavaScript's trim() differs (U+001C..U+001F and U+0085 are
  // whitespace only in Python, U+FEFF only in JavaScript).
  const PY_BLANK = /^[\t\n\x0b\x0c\r\x1c-\x1f \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*$/;

  // The rows of the split card that approving keeps, in order: the server
  // drops a part whose text is empty or only whitespace and numbers the
  // rest from 1 (crewdesk/engine/messages.py mode_request, via check_parts).
  function approvedParts(parts) {
    return (parts || []).filter((p) => typeof p.text === "string" && !PY_BLANK.test(p.text));
  }

  // The numbers (from 1) of the parts of a split given to the dispatcher's
  // member, as the split card says them; the card passes the
  // parts approvedParts keeps, so the numbers are the ones approval gives.
  function ownParts(parts, dispatcher) {
    const out = [];
    (parts || []).forEach((p, i) => { if (dispatcher && p.member === dispatcher) out.push(i + 1); });
    return out;
  }

  // The number each row of the split card has once approved, or null for a
  // row whose text is empty (approval removes that part; the card marks it
  // "removed"). The rows numbered are the ones approvedParts keeps, in the
  // same order, so the number before a row, the name of its boxes and the
  // note of the dispatcher's own parts all agree.
  function partNumbers(parts) {
    let n = 0;
    return (parts || []).map((p) => (approvedParts([p]).length ? ++n : null));
  }

  // The fields sent with the text for a mode (see the server's MODE_FIELDS).
  function modeFields(mode, o) {
    if (mode === "normal") return {};
    const out = { mode };
    if (mode === "debate" || mode === "race") out.members = (o.members || []).slice();
    if (mode === "race") {
      out.level = o.level;
      if (o.comparer === null) out.comparer = null;
      else if (o.comparer) out.comparer = o.comparer;
    }
    if (mode === "split") {
      out.split = o.split === "user" ? "user" : "dispatcher";
      if (out.split === "user") {
        out.parts = (o.parts || []).filter((p) => String(p.text || "").trim())
          .map((p) => ({ member: p.member, text: p.text }));
      }
    }
    return out;
  }

  // The label of a step of a mode in the timeline: [key, args].
  function stepLabel(v) {
    if (v.step === "debate1" || v.step === "debate2") return ["step_debate", [v.round, v.stance || ""]];
    if (v.step === "racer") return ["step_racer", [v.racer, v.racers]];
    if (v.step === "compare") return ["step_compare", []];
    if (v.step === "judge") return ["step_judge", []];
    if (v.step === "split_plan") return ["step_split_plan", []];
    return [null, []];
  }

  // -- pause and guard reasons in the page's language ----------------------------
  //
  // The engine writes its reasons in English. For the kinds of pause and the
  // guard rules the page knows, it shows a short explanation of its own,
  // built only from the structured fields of the record (never by
  // translating the engine's text), as [key, args]; the page keeps the
  // engine's text in a smaller line below. null: no explanation (an unknown
  // kind, or a question, whose reason is the dispatcher's own words).

  // The dollar figure of a row of the cost tab, as [[key, args], ...] joined
  // by spaces (key "" is the amount itself, args[0]); ``fmt`` writes an
  // amount. c: {usd, unknown, counted, tool_usd}. A cost the tool did not
  // report and no price covers is unknown, never 0. A member billed by
  // subscription counts $0 and is never unknown: it says so,
  // with what its tool reported, if anything.
  function costCell(c, fmt) {
    if (c.counted === false) {
      const out = [["costNotCounted", []]];
      if (c.tool_usd !== null && c.tool_usd !== undefined) out.push(["costToolEstimate", [fmt(c.tool_usd)]]);
      return out;
    }
    const unknown = c.unknown || 0;
    if (c.usd === null || c.usd === undefined) return [["costUnknown", []]];
    if (c.usd === 0 && unknown > 0) return [["costUnknown", []], ["unknownTurns", [unknown]]];
    return unknown ? [["", [fmt(c.usd)]], ["plusUnknown", [unknown]]] : [["", [fmt(c.usd)]]];
  }

  // The short cost of a run (the runs list): what counts, the tool's own
  // estimate for subscription members apart, and turns of unknown cost.
  // c: the "total" of the cost summary.
  function runCostParts(c, fmt) {
    if (!c) return [];
    const out = [];
    if (c.api_usd) out.push(["", [fmt(c.api_usd)]]);
    if (c.subscription_usd) out.push(["costEstimateShort", [fmt(c.subscription_usd)]]);
    if (c.unknown) out.push(["costUnknownTurns", [c.unknown]]);
    return out;
  }

  function money(x) {
    const n = Number(x);
    return Number.isFinite(n) ? "$" + (Math.round(n * 100) / 100) : "?";
  }

  // g: {rule, outcome, limit, options, to, level}
  function guardExplain(g) {
    const lim = g.limit || null;
    const opts = g.options || [];
    switch (g.rule) {
      case "budget":
        if (!lim) return ["why_budget", []];
        if (lim.name === "max_steps") return ["why_budget_steps", [lim.spent, lim.limit]];
        if (lim.name === "max_total_usd") {
          return lim.unmeasured ? ["why_budget_total_unmeasured", [money(lim.limit)]]
            : ["why_budget_total", [money(lim.spent), money(lim.limit)]];
        }
        if (lim.name === "member_usd") {
          return lim.unmeasured ? ["why_budget_member_unmeasured", [lim.member || "?", money(lim.limit)]]
            : ["why_budget_member_usd", [lim.member || "?", money(lim.spent), money(lim.limit)]];
        }
        if (lim.name === "member_tokens") return ["why_budget_member_tokens", [lim.member || "?", lim.spent, lim.limit]];
        return ["why_budget", []];
      case "anti_loop":
        if (lim && lim.name === "max_dispatcher_turns") return ["why_turns", [lim.spent, lim.limit]];
        if (opts.includes("retry")) return ["why_rejections", []];
        if (opts.includes("approve")) return g.to ? ["why_same_assignment", [g.to]] : ["why_anti_loop", []];
        return ["why_anti_loop", []];
      case "write_approval":
        if (g.mode === "race" && g.racers && g.racers.length)
          return ["why_write_approval_race", [g.racers.join(", "), g.mode_level || g.level || "?"]];
        return g.to ? ["why_write_approval", [g.to, g.level || "?"]] : ["why_write_approval_any", []];
      case "self_assign":
        return g.to ? ["why_self_assign", [g.to, g.level || "?"]] : ["why_self_assign_any", []];
      case "unanswered_question":
        return ["why_unanswered", []];
      case "finish_check":
        // finish_check rejects only for a message the dispatcher has not
        // seen; the final report's own problems are report_check below.
        return g.outcome === "reject" ? ["why_finish_unseen", []] : ["why_finish_check", []];
      case "report_check":
        // Rejected: the steps the report relies on ("checks") are not
        // reviews or tests members finished well, or the user asked for a
        // review nobody did (the first time). Paused or warned: the second
        // time, the user decides.
        return g.outcome === "reject" ? ["why_report_check_reject", []] : ["why_report_check", []];
      case "writer_reviewer":
        // A check that named the changes it checks ("covers"):
        // the engine's text says which step was wrong or who made it.
        if (g.covers && g.covers.length) return ["why_writer_reviewer_covers", [g.to || "?", g.covers.join(", ")]];
        return g.to ? ["why_writer_reviewer", [g.to]] : ["why_writer_reviewer_any", []];
      case "level_ceiling":
        return g.to ? ["why_level_ceiling", [g.to, g.level || "?"]] : ["why_level_ceiling_any", []];
      case "one_writer":
        return ["why_one_writer", []];
      case "unknown_member":
        return g.to ? ["why_unknown_member", [g.to]] : ["why_unknown_member_any", []];
      case "attach":
        return ["why_attach", []];
      case "keep":
        return ["why_keep", []];
      case "split":
        return ["why_split_part", []];
      case "decision_format":
        return ["why_decision_format", []];
      default:
        return null;
    }
  }

  // -- kept replies (DESIGN section 18, step 2) ----------------------------

  // The start of a kept reply in the list: at most ``maxLines`` lines and
  // ``maxChars`` characters of ``text`` (the server sends the first few
  // hundred), and whether the reply (``total`` characters) goes on.
  function keptPreview(text, total, maxLines, maxChars) {
    text = String(text || "");
    let out = text.split("\n").slice(0, maxLines || 4).join("\n");
    if (out.length > (maxChars || 300)) out = out.slice(0, maxChars || 300);
    out = out.replace(/\s+$/, "");
    // More: lines or characters were left out here, or the server sent
    // only the start of the reply.
    return { text: out, more: out.length < text.replace(/\s+$/, "").length || (total || 0) > text.length };
  }

  // The marks of one kept reply, in order, as [i18n key, args]: who kept
  // it, then whether it cannot be read or is over the limit (the next run
  // is not given it), then whether this run's dispatcher had it.
  function keptMarks(k) {
    const out = [[k.by === "user" ? "keptByUser" : "keptByDispatcher", []]];
    if (k.problem) out.push(["keptUnreadable", []]);
    else if (k.over_limit) out.push(["keptOverLimit", [k.limit === undefined ? "?" : k.limit]]);
    if (k.given) out.push(["keptGiven", []]);
    return out;
  }

  // What to say when keeping or removing was refused: an i18n key for the
  // codes the page knows (the server's text is shown otherwise).
  function keptErrorKey(code) {
    return ["name_used", "bad_name", "not_keepable", "kept_unreadable", "busy", "changed", "no_kept"]
      .includes(code) ? "keptErr_" + code : null;
  }

  // Whether a timeline entry of a member's finished work may be kept: it
  // finished well with a reply that is not empty.
  function canKeep(v) {
    return !!v && v.kind === "work_end" && v.status === "ok" && typeof v.final === "string"
      && v.final.trim() !== "";
  }

  // p: {kind, rule, limit, options, to, level, started_with, mode}
  function pauseExplain(p) {
    switch (p.kind) {
      case "guard":
        return guardExplain({ rule: p.rule, outcome: "pause", limit: p.limit, options: p.options,
          to: p.to, level: p.level, mode: p.mode, racers: p.racers, mode_level: p.mode_level });
      case "dispatcher_error":
        return ["why_dispatcher_error", []];
      case "snapshot":
        return ["why_snapshot", []];
      case "message":
        return ["why_message_" + (["debate", "race"].includes(p.started_with) ? p.started_with : "direct"), []];
      case "race":
        return ["why_race", []];
      case "split":
        return ["why_split", []];
      case "mode":
        return ["debate", "race", "split"].includes(p.mode) ? ["why_mode_" + p.mode, []] : ["why_mode", []];
      default:
        return null;
    }
  }

  // A guard rule that pauses the run writes two records one after the
  // other: the guard line (with the member and level of the decision it
  // checked) and the pause (with the limit reached and the choices). Apart,
  // the guard line of a budget pause could only say "a budget is reached"
  // while the pause line and the card said which. g: the guard
  // line's view; p: the pause line's view right after it. Returns the
  // pause as the card has it, for pauseExplain (so both lines say what the
  // card says), or null when p is not that guard's pause.
  function guardPauseFields(g, p) {
    if (!g || !p || g.kind !== "guard" || p.kind !== "paused" || g.outcome !== "pause"
      || p.pause_kind !== "guard" || g.rule !== p.rule) return null;
    const pick = (k) => (g[k] !== undefined && g[k] !== null ? g[k] : p[k]);
    return { kind: "guard", rule: g.rule, limit: p.limit || null, options: p.options || [],
      to: pick("to"), level: pick("level"), mode: pick("mode"), racers: pick("racers"),
      mode_level: pick("mode_level") };
  }

  // -- 0.1.0 -------------------------------------------------------------------

  // Whether an answer card has the "note for the dispatcher" box: not while
  // a run started with "@name" (or a debate or race) waits for the next
  // message, where the only choice is to stop and the next message goes in
  // the message box below; and not for a guard or snapshot pause on the
  // user's own direct "@name" assignment (which does not go through the
  // dispatcher).
  function pauseHasNote(p) {
    if (!p || p.kind === "message") return false;
    if (p.message && !p.mode) return false;
    return true;
  }

  // -- Direction B UI helpers -------------------------------------------------

  const THEMES = ["system", "dark", "light"];

  function normalizeTheme(v) {
    return v === "dark" || v === "light" ? v : "system";
  }

  function nextTheme(v) {
    const cur = normalizeTheme(v);
    if (cur === "system") return "dark";
    if (cur === "dark") return "light";
    return "system";
  }

  // Vendor-neutral avatar initials from display name (or id when empty).
  function memberInitials(id, name) {
    const s = (typeof name === "string" && name.trim()) ? name.trim() : String(id || "").trim();
    if (!s) return "?";
    if (/^[\u3400-\u9fff\uf900-\ufaff]/.test(s)) return Array.from(s)[0];
    const chars = s.replace(/[^A-Za-z0-9]/g, "");
    if (chars.length >= 2) return chars[0].toUpperCase() + chars[1].toLowerCase();
    return Array.from(s)[0].toUpperCase();
  }

  // Deterministic neutral/muted avatar tone index (0..5) mapped to .av-tN in CSS.
  function memberTone(id) {
    const s = String(id || "");
    let h = 0;
    for (let i = 0; i < s.length; i++) h = ((h * 31) + s.charCodeAt(i)) >>> 0;
    return h % 6;
  }

  // True when both requested and reported models are known and differ (case-insensitive).
  function modelDiffers(asked, reported) {
    if (typeof asked !== "string" || typeof reported !== "string") return false;
    const a = asked.trim();
    const r = reported.trim();
    if (!a || !r) return false;
    return a.toLowerCase() !== r.toLowerCase();
  }

  // True when a dispatcher decision record can merge into the immediately preceding
  // dispatcher turn bubble (Direction B chat stream).
  function canMergeDecision(lastDispatch, decision) {
    return !!lastDispatch && !lastDispatch.hasDecision && !!decision && decision.kind === "decision";
  }

  // Localized explanation key + args for structured engine note records
  // (snapshot, undo, snapshots_removed); null leaves the engine text as-is.
  function noteExplain(v) {
    if (!v || v.kind !== "note") return null;
    if (v.note_kind === "snapshot") {
      if (v.error) return ["note_snapshot_failed", [v.of || ""]];
      if ((v.changes || 0) > 0) return ["note_snapshot_changes", [v.of || "", v.changes]];
      return ["note_snapshot_clean", [v.of || ""]];
    }
    if (v.note_kind === "undo") {
      if (v.error) return ["note_undo_failed", [v.undo_id || "", v.target || ""]];
      if (v.purpose === "race_restore") return ["note_undo_race_restore", [v.target || "", v.message || ""]];
      if (v.purpose === "race_pick") return ["note_undo_race_pick", [v.target || "", v.message || ""]];
      if (v.mode === "alone") return ["note_undo_alone", [v.undo_id || "", v.target || ""]];
      return ["note_undo_and_later", [v.undo_id || "", v.target || ""]];
    }
    if (v.note_kind === "snapshots_removed") {
      return ["note_snapshots_removed", [v.count || 0]];
    }
    return null;
  }

  // Concise billing label for the Cost tab (Chinese: 订阅 / API; English: Subscription / API).
  function costBillingText(billing, subLabel, apiLabel, lang) {
    if (billing === "subscription") {
      return lang === "zh" ? (subLabel || displayValue("subscription")) : displayValue("subscription");
    }
    return apiLabel || displayValue("api");
  }

  // Starting a run sends it at once (no review page before it); the one
  // question is git init, when the server says the folder is not in a git
  // repository (HTTP 409, code "not_a_git_repo"). The page asks, and on yes
  // sends the same request again with "init_git": true.
  function needsGitInit(status, body) {
    return status === 409 && !!body && body.code === "not_a_git_repo";
  }

  // Extract a valid session token from location.hash (e.g. "#token=..."), or
  // null when the hash does not carry one.
  function tokenFromHash(hash) {
    const m = /^#token=([A-Za-z0-9_-]{16,256})$/.exec(String(hash || ""));
    return m ? m[1] : null;
  }

  // What the page says after asking the server to stop: the runs it
  // interrupted (they can be resumed later), or null when no answer came
  // (the server may have gone before answering). ``res``: the answer, or
  // null.
  function stopResult(res) {
    return { interrupted: res && Array.isArray(res.interrupted) ? res.interrupted.map(String) : null };
  }

  // After "stop the server", nothing is driven by this page any more: each
  // run driven "here" becomes undriven so the runs list shows "interrupted"
  // or "waiting (resume to answer)" instead of "running" / "waiting for you".
  function runsAfterStop(runs) {
    return (runs || []).map((r) => {
      if (!r || !r.driver || r.driver.by !== "here") return r;
      return Object.assign({}, r, { driver: { by: "nobody" } });
    });
  }

  // The tools table's capability columns (GET /api/models, "limits"): each
  // as "yes", "no", "unverified" (null: not measured), "na" (the run level
  // is not offered, so what it may do does not apply), "unknown" (an older
  // server without "limits", or a value the page does not know), or for the
  // cost "cost_tool", "cost_estimate", "cost_none". An adapter that declares
  // no level at all (one not yet verified on a real model, or codex on
  // native Windows) is "unverified" in all four, not "na".
  const LIMITS = ["run_network", "run_writes_git", "approval_ends_turn", "cost"];

  function limitCells(entry) {
    const lim = entry && entry.limits && typeof entry.limits === "object" && !Array.isArray(entry.limits)
      ? entry.limits : null;
    const levels = entry && Array.isArray(entry.levels) ? entry.levels : null;
    const out = {};
    for (const k of LIMITS) {
      const v = lim ? lim[k] : undefined;
      if (levels && !levels.length) out[k] = "unverified";
      else if (!lim) out[k] = "unknown";
      else if ((k === "run_network" || k === "run_writes_git") && levels && !levels.includes("run")) out[k] = "na";
      else if (v === null) out[k] = "unverified";
      else if (k === "cost") out[k] = ["tool", "estimate", "none"].includes(v) ? "cost_" + v : "unknown";
      else out[k] = v === true ? "yes" : v === false ? "no" : "unknown";
    }
    return out;
  }

  // The page's explanation of a kind of member error (the adapters'
  // categories), as an i18n key, or null when it has none to add: "network"
  // (the member could not reach its model), "auth", "quota",
  // "denied".
  function errorCategoryKey(category) {
    return ["network", "auth", "quota", "denied"].includes(category) ? "errCat_" + category : null;
  }

  // -- how values and settings keys are shown ----------------------------------

  // Values the page shows from a closed set (levels, efforts, billing, the
  // guards' modes, roles) start with a capital letter; these few are spelled
  // their own way. Only the text shown changes: option values and what is
  // saved stay as they are.
  const VALUE_SPELLING = { xhigh: "XHigh", api: "API" };

  // ``value`` as the page shows it: "read" -> "Read", "xhigh" -> "XHigh",
  // "api" -> "API". ``gloss``: the page's own words for the value (from
  // valueGlossKey), put after it in brackets, full-width when ``lang`` is
  // "zh" ("Read（只读）", "Edit (may edit files)"); left out when empty or
  // the same word ("Subscription", not "Subscription (subscription)").
  function displayValue(value, gloss, lang) {
    if (value === null || value === undefined) return "";
    const s = String(value);
    if (!s) return "";
    const low = s.toLowerCase();
    const shown = Object.prototype.hasOwnProperty.call(VALUE_SPELLING, low) ? VALUE_SPELLING[low]
      : s.charAt(0).toUpperCase() + s.slice(1);
    const g = typeof gloss === "string" ? gloss.trim() : "";
    if (!g || g.toLowerCase() === shown.toLowerCase()) return shown;
    return lang === "zh" ? shown + "（" + g + "）" : shown + " (" + g + ")";
  }

  // The i18n key of the page's own words for a value of this kind, when it
  // has them: a level ("level_read") or a billing ("billingSubscription",
  // "billingApi"); null otherwise.
  function valueGlossKey(kind, value) {
    if (kind === "level") return value ? "level_" + value : null;
    if (kind === "billing") return value === "subscription" ? "billingSubscription" : value === "api" ? "billingApi" : null;
    return null;
  }

  // The key a field of the settings form edits, shown in small type next to
  // its label: the path in the settings file without the member's place
  // (["members", 2, "budget", "usd"] -> "budget.usd") and without "guards"
  // (["guards", "max_steps"] -> "max_steps"), which the section's title says.
  function fieldKey(path) {
    const p = (path || []).map(String);
    let from = 0;
    if (p[0] === "members" && p.length > 2) from = 2;
    else if (p[0] === "guards" && p.length > 1) from = 1;
    return p.slice(from).join(".");
  }

  // True when a field's label only repeats its key in other letter case
  // ("Name" for "name", "ID" for "id"): the label without spaces and without
  // anything in brackets, ignoring case, is the key's last segment. The
  // small key after the label is then left out (the tooltip still gives it).
  function labelRepeatsKey(label, key) {
    const last = String(key === null || key === undefined ? "" : key).split(".").pop();
    if (!last) return false;
    const words = String(label === null || label === undefined ? "" : label)
      .replace(/\([^)]*\)|（[^）]*）/g, "").replace(/\s+/g, "");
    return words.toLowerCase() === last.toLowerCase();
  }

  // -- the members' cards in the settings form ----------------------------------

  // The title of a member's card: its name, or its id when the name is empty.
  function memberTitle(m) {
    const name = m && typeof m.name === "string" ? m.name.trim() : "";
    return name || String((m && m.id) || "");
  }

  // The type of the adapter named ``name``: the type of its entry under
  // "adapters" (the form's draft), else the name itself for a built-in
  // adapter (``builtin``: the server's list), else null.
  function adapterType(name, adapters, builtin) {
    const own = adapters && typeof adapters === "object" && Object.prototype.hasOwnProperty.call(adapters, name)
      ? adapters[name] : null;
    if (own && typeof own === "object" && typeof own.type === "string") return own.type;
    return (builtin || []).includes(name) ? name : null;
  }

  // The vendor a member is used with and where it comes from, as the server
  // decides it (settings.py Settings.vendor_of): {vendor, source, adapterVendor}
  // with source "settings" (the member's own vendor), "adapter" (its
  // adapter type's default) or "none". ``defaults``: the server's
  // adapter_defaults; adapterVendor is the adapter's default (or null), so
  // the card can say when a vendor written in the file differs from it.
  function memberVendor(m, type, defaults) {
    const d = defaults && type && defaults[type] ? defaults[type] : {};
    const adapterVendor = typeof d.vendor === "string" && d.vendor ? d.vendor : null;
    const own = m && typeof m.vendor === "string" && m.vendor ? m.vendor : null;
    if (own) return { vendor: own, source: "settings", adapterVendor };
    if (adapterVendor) return { vendor: adapterVendor, source: "adapter", adapterVendor };
    return { vendor: null, source: "none", adapterVendor: null };
  }

  // The billing a new member of an adapter of this type starts with: the
  // server's default for the type, else "api".
  function newMemberBilling(type, defaults) {
    const d = defaults && type && defaults[type] ? defaults[type] : {};
    return d.billing === "subscription" || d.billing === "api" ? d.billing : "api";
  }

  // -- signing in (the member checks) ----------------------------------------------

  // A member check's sign-in state as the page shows it: "missing" (no such
  // adapter), "not_installed", "signed_out" (the tool says no), "unknown"
  // (installed, but it could not be told: the member can be used as usual)
  // or "signed_in".
  function loginState(m) {
    if (!m || m.missing) return "missing";
    if (m.installed === false) return "not_installed";
    if (m.signed_in === false) return "signed_out";
    if (m.signed_in === true) return "signed_in";
    return "unknown";
  }

  // What to show under a signed-out member: {kind: "command", command, alt,
  // note, verified} or {kind: "env", env}, from the adapter's login_hint;
  // null when the member is not signed out or the hint is not one of these.
  function loginHelp(m) {
    if (loginState(m) !== "signed_out") return null;
    const h = m.login_hint;
    if (!h || typeof h !== "object") return null;
    const str = (v) => (typeof v === "string" && v ? v : null);
    if (h.kind === "command" && str(h.command)) {
      return { kind: "command", command: h.command, alt: str(h.alt), note: str(h.note),
        verified: h.verified === true };
    }
    if (h.kind === "env" && str(h.env)) return { kind: "env", env: h.env };
    return null;
  }

  function checkedMembers(checks) {
    return checks && checks.ok && Array.isArray(checks.members) ? checks.members : [];
  }

  // The tools (adapter names) that some member found signed out, each once,
  // sorted: what "got it" on the start page's notice is kept for, so a
  // member renamed, or another member of a tool already announced, does not
  // bring the notice back.
  function signedOutTools(checks) {
    const out = [];
    for (const m of checkedMembers(checks)) {
      if (loginState(m) === "signed_out" && typeof m.adapter === "string" && !out.includes(m.adapter)) {
        out.push(m.adapter);
      }
    }
    return out.sort();
  }

  // The members found signed out, by the name the user gave them (their id
  // when there is none; memberTitle), in the order of the check, each name
  // once: what the start page's notice names. Every signed-out member is
  // named, also when several share one tool.
  function signedOutNames(checks) {
    const out = [];
    for (const m of checkedMembers(checks)) {
      if (loginState(m) !== "signed_out") continue;
      const name = memberTitle({ name: m.name, id: m.member });
      if (name && !out.includes(name)) out.push(name);
    }
    return out;
  }

  // What "got it" keeps (in localStorage) for that list of tools.
  function loginNoticeKey(tools) {
    return (tools || []).join("\n");
  }

  // Whether the start page shows the notice: some tool is signed out and the
  // list is not the one "got it" was clicked for (``kept``, or null).
  function showLoginNotice(tools, kept) {
    return !!tools && tools.length > 0 && loginNoticeKey(tools) !== kept;
  }

  const api = { FOLLOW_PX, JUMP_PX, READ_INPUT_MS, MERGE_MS, FRESH_END_MS, GUARD_MS,
    followAfterScroll, showJump, isReading, attentionOf, notifyDecision, orderRuns,
    groupRuns, groupMarks, folderRuns, projectLabels, choiceOptions, initialOrigin, matchChoice, previewBlock, listSource, undoButtons,
    diffOffered, blockActivation, shortLine, bounded,
    MESSAGE_MODES, parseMessage, levelChoices, defaultLevel, messageKey,
    STANCES, stanceOf, modeCandidates, raceLevels, defaultRaceLevel, defaultComparer, comparerChoices, modePlan,
    modeFields, approvedParts, ownParts, partNumbers, stepLabel, costCell, runCostParts, guardExplain, pauseExplain, guardPauseFields,
    keptPreview, keptMarks, keptErrorKey, canKeep,
    pauseHasNote, needsGitInit, tokenFromHash, stopResult, runsAfterStop, LIMITS, limitCells, errorCategoryKey,
    memberTitle, adapterType, memberVendor, newMemberBilling, VALUE_SPELLING, displayValue, valueGlossKey,
    fieldKey, labelRepeatsKey, loginState, loginHelp, signedOutTools, signedOutNames, loginNoticeKey, showLoginNotice,
    THEMES, normalizeTheme, nextTheme, memberInitials, memberTone, modelDiffers, canMergeDecision,
    noteExplain, costBillingText };
  if (typeof module === "object" && module && module.exports) module.exports = api;
  else root.CREWDESK_LOGIC = api;
})(typeof window !== "undefined" ? window : globalThis);
