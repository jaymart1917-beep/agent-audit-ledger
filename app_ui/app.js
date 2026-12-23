/* Agent Audit Ledger front end. Plain JS, no libraries, nothing loaded from the web.
   Talks to Python through window.pywebview.api (see app_web.py). Every string that
   comes from the ledger is escaped before it reaches the page. */
"use strict";

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const sleep = ms => new Promise(r => setTimeout(r, ms));
const reduceMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const icon = (id, cls = "") => `<svg class="icon ${cls}" aria-hidden="true"><use href="#i-${id}"/></svg>`;
const plural = (n, w, many) => `${n} ${n === 1 ? w : (many || w + "s")}`;

const state = { page: "home", sessionId: null, filter: "all", query: "", boot: {}, home: null,
                sessions: null, session: null, busy: 0, nav: 0,
                tl: { id: null, filter: "all", query: "", shown: 150, open: false } };

/* --- talking to Python ----------------------------------------------------------- */
function apiReady() {
  return new Promise(resolve => {
    if (window.pywebview && window.pywebview.api && window.pywebview.api.boot) return resolve();
    window.addEventListener("pywebviewready", () => resolve(), { once: true });
  });
}

async function call(name, ...args) {
  let r;
  try {
    r = await window.pywebview.api[name](...args);
  } catch (e) {
    throw new Error("The app couldn't reach its engine. Close it and open it again.");
  }
  if (!r || !r.ok) throw new Error((r && r.error) || "Something went wrong.");
  return r.data;
}

async function withBusy(fn, btn) {
  state.busy++;
  $("#progress").classList.add("on");
  if (btn) {
    btn.disabled = true;
    btn.classList.add("busy");
    btn.insertAdjacentHTML("afterbegin", '<span class="spinner" aria-hidden="true"></span>');
  }
  try {
    return await fn();
  } finally {
    state.busy--;
    if (!state.busy) $("#progress").classList.remove("on");
    if (btn && btn.isConnected) {
      btn.disabled = false;
      btn.classList.remove("busy");
      btn.querySelector(".spinner")?.remove();
    }
  }
}

/* --- toasts and modals --------------------------------------------------------------- */
function toast(kind, title, text = "", action = null) {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.setAttribute("role", kind === "error" ? "alert" : "status");
  const ic = { success: "check", error: "octagon", info: "info" }[kind] || "info";
  el.innerHTML = `${icon(ic)}<div class="toast-body"><div class="toast-title">${esc(title)}</div>
    ${text ? `<div class="muted">${esc(text)}</div>` : ""}
    ${action ? `<button class="link" data-t>${esc(action.label)}</button>` : ""}</div>
    <button class="toast-close" aria-label="Dismiss">${icon("x", "sm")}</button>`;
  const close = () => { el.classList.add("out"); setTimeout(() => el.remove(), reduceMotion() ? 0 : 200); };
  el.querySelector(".toast-close").onclick = close;
  if (action) el.querySelector("[data-t]").onclick = () => { close(); action.fn(); };
  $("#toasts").append(el);
  setTimeout(close, kind === "error" ? 8000 : 4500);
}

function openModal(html, { onClose } = {}) {
  const ov = document.createElement("div");
  ov.className = "overlay";
  ov.innerHTML = `<div class="modal" role="dialog" aria-modal="true">${html}</div>`;
  const close = () => {
    if (!ov.isConnected) return;
    ov.classList.add("out");
    document.removeEventListener("keydown", onKey);
    setTimeout(() => ov.remove(), reduceMotion() ? 0 : 150);
    onClose && onClose();
  };
  const onKey = e => { if (e.key === "Escape") close(); };
  ov.addEventListener("mousedown", e => { if (e.target === ov) close(); });
  ov.addEventListener("click", e => { if (e.target.closest("[data-close]")) close(); });
  document.addEventListener("keydown", onKey);
  $("#modal-root").append(ov);
  setTimeout(() => ov.querySelector("input, textarea, button.primary")?.focus(), 30);
  return { el: ov, close };
}

function reviewersBody(s) {
  const list = s.reviewers.length
    ? `<div class="reviewer-list">${s.reviewers.map(r => `<div class="reviewer-row">${icon("pen", "sm")}
        <strong>${esc(r.name)}</strong><span class="faint mono">${esc(r.id)}</span>
        ${r.you ? `<span class="badge blue">You</span>` : ""}<span class="faint grow-right">${r.added ? "added " + esc(r.added) : ""}</span></div>`).join("")}</div>`
    : `<div class="note">${icon("info", "sm")}<span>No reviewers yet.</span></div>`;
  const add = s.reviewer ? "" : s.reviewer_key_unlisted
    ? `<div class="note amber">${icon("alert", "sm")}<span>This account has a reviewer key that isn't in the anchors repo. Add yourself again to list it.</span></div>
       <div class="input-row"><input class="input" id="reviewer-name" placeholder="Your name" autocomplete="name"><button class="btn" data-action="add-reviewer">${icon("pen")}Add me</button></div>`
    : `<div class="input-row"><input class="input" id="reviewer-name" placeholder="Your name" autocomplete="name" value="${esc(state.boot.last_reviewer || "")}"><button class="btn" data-action="add-reviewer">${icon("pen")}Add me as a reviewer</button></div>`;
  const ind = s.review_independent
    ? "Independent review is on: nobody can sign off a session their own Windows account ran."
    : "To require that someone other than the person who ran a session signs it off, set independent = true under [review] in config.toml.";
  return list + add + `<p class="faint">${esc(ind)} A program running as a reviewer could still use their key, like the signing key.</p>`;
}

async function addReviewer(btn) {
  const name = $("#reviewer-name")?.value.trim();
  if (!name) return toast("error", "Enter your name", "It's shown on every sign-off you make.");
  try {
    const r = await withBusy(() => call("add_reviewer", name), btn);
    Object.assign(state.boot, { reviewer: r.reviewer, reviewer_key_unlisted: r.reviewer_key_unlisted, reviewers: r.reviewers });
    toast("success", r.already ? "You're already a reviewer" : "You're a reviewer",
      `Your sign-offs are signed as ${r.name} with key ${r.reviewer_id}. Back up now copies the reviewer list to GitHub.`);
    if (state.page === "settings") go("settings");
  } catch (ex) { toast("error", "Couldn't add the reviewer", ex.message); }
}

function openRotateKey() {
  const m = openModal(`<div class="modal-head"><h2>Replace the signing key?</h2></div>
    <div class="modal-body">
      <p>This PC gets a new key, and the old one is retired at the newest entry in the log.</p>
      <ul class="plain-list">
        <li>Everything signed so far stays valid.</li>
        <li>If anything signs a new entry with the old key, Home turns red. That's how you'd spot a leaked key being used.</li>
        <li>The old key is deleted from this PC.</li>
      </ul>
      <p class="faint">Back up now afterwards, so GitHub has the new key and the retirement.</p></div>
    <div class="modal-foot"><button class="btn ghost" data-close>Cancel</button>
      <button class="btn primary" id="rotate-go">${icon("refresh")}Replace the key</button></div>`);
  m.el.querySelector("#rotate-go").addEventListener("click", async e => {
    try {
      const r = await withBusy(() => call("rotate_signing_key"), e.currentTarget);
      m.close();
      toast("success", "Signing key replaced",
        `New entries are signed with key ${r.key_id}. Key ${r.old_key_id} is retired after entry #${r.last_seq}. Back up now to copy this to GitHub.`);
      if (state.page === "settings") go("settings");
    } catch (ex) { toast("error", "Couldn't replace the key", ex.message); }
  });
}

function showOutput(title, text) {
  openModal(`<div class="modal-head"><h2>${esc(title)}</h2></div>
    <div class="modal-body"><pre class="output">${esc(text)}</pre></div>
    <div class="modal-foot"><button class="btn primary" data-close>Close</button></div>`);
}

/* --- small pieces ---------------------------------------------------------------------- */
function stagger(root) {
  $$(".rise", root).forEach((e, i) => e.style.setProperty("--delay", reduceMotion() ? "0ms" : `${Math.min(i, 10) * 35}ms`));
}

function agentLook(name) {
  if (name === "Claude Code") return { cls: "claude", ic: "terminal" };
  if (name === "Claim Verifier") return { cls: "claim", ic: "list-check" };
  if (name === "Maintenance") return { cls: "maint", ic: "wrench" };
  return { cls: "", ic: "bolt" };
}

const badge = b => `<span class="badge ${esc(b.tone)}">${esc(b.label)}</span>`;

function sessionCard(c) {
  const look = agentLook(c.name);
  return `<button class="card session-card rise" data-action="open-session" data-id="${esc(c.id)}">
    <div class="sc-top"><div class="agent-icon ${look.cls}">${icon(look.ic)}</div>
      <div class="grow"><div class="sc-name">${esc(c.name)}</div><div class="sc-when">${c.project ? `${esc(c.project)} · ` : ""}${esc(c.when)}</div></div></div>
    <div class="sc-meta"><span>${icon("bolt", "sm")}${esc(plural(c.actions, "action"))}</span>
      ${c.duration ? `<span>${icon("clock", "sm")}${esc(c.duration)}</span>` : ""}</div>
    <div class="sc-foot">${badge(c.badge)}${c.badge.kind === "signed" || c.badge.sub.startsWith("New activity")
      ? `<span class="sc-sub">${esc(c.badge.sub)}</span>`
      : `<span class="sc-sub adv ${esc(c.advice.verdict)}">${esc(c.advice.text)}</span>`}</div>
  </button>`;
}

const skelCard = () => `<div class="card skel-card"><div class="skel skel-line"></div><div class="skel skel-line"></div><div class="skel skel-line"></div></div>`;

function errorBlock(msg) {
  return `<div class="card empty rise">${icon("octagon")}<h3>Couldn't load this</h3><p>${esc(msg)}</p>
    <p class="faint">Details were saved to errors.log.</p><br><button class="btn" data-action="retry">${icon("refresh")}Try again</button></div>`;
}

function greeting() {
  const h = new Date().getHours();
  return h < 5 ? "Good evening" : h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
}

function applyTheme(t) {
  if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
  else delete document.documentElement.dataset.theme;
}

function updateChrome(home) {
  const lvl = home.advice ? home.advice.mood : home.state.level;
  const short = { green: "All good", amber: "Things to do", red: "Problem found" }[lvl];
  $("#health").innerHTML = `<span class="dot ${lvl}"></span><span>${esc(short)}</span>`;
  const n = home.counts.review + home.counts.exceptions;
  const nav = $("#nav-review");
  nav.textContent = n;
  nav.classList.toggle("hidden", !n);
}

/* --- navigation ------------------------------------------------------------------------- */
async function go(page, params = {}) {
  const from = state.page;
  state.page = page;
  if (params.id) state.sessionId = params.id;
  if (page === "sessions" && from !== "session" && from !== "sessions") {   // kept for a session and back, or a retry
    state.filter = params.filter || "all";
    state.query = "";
  } else if (params.filter) state.filter = params.filter;
  if (params.report) state.report = params.report;
  const navPage = page === "session" ? "sessions"
    : page === "report" ? (state.reportBack?.page === "session" ? "sessions" : "reports") : page;
  $$(".nav-item").forEach(b => b.setAttribute("aria-current", b.dataset.page === navPage ? "page" : "false"));
  const el = $("#page");
  const token = ++state.nav;
  if (!reduceMotion() && el.innerHTML.trim()) {
    el.classList.remove("enter");
    el.classList.add("leave");
    await sleep(140);
    if (token !== state.nav) return;
  }
  el.classList.remove("leave");
  $("#main").scrollTop = 0;
  const p = pages[page](el, token);
  el.classList.remove("enter");
  void el.offsetWidth;
  el.classList.add("enter");
  return p;
}
const stale = token => token !== state.nav;

/* --- Home ---------------------------------------------------------------------------------- */
const FIX_ICON = { verify: "refresh", push: "cloud", anchor: "anchor", backup: "cloud", protect: "lock", settings: "sliders",
  signing: "pen", "record-all": "check" };

const TODO_ICON = { red: "octagon", amber: "alert", blue: "stack", setup: "sparkle" };

function todoButton(a, primary) {
  const cls = `btn${primary ? " primary" : ""}`;
  if (a.kind === "fix") return `<button class="${cls}" data-action="fix" data-fix="${esc(a.id)}">${icon(FIX_ICON[a.id] || "refresh")}${esc(a.label)}</button>`;
  if (a.kind === "nav") return `<button class="${cls}" data-action="nav" data-page="${esc(a.page)}"${a.filter ? ` data-filter="${esc(a.filter)}"` : ""}>${esc(a.label)}${icon("chev-r", "sm")}</button>`;
  return `<button class="${cls}" data-action="open-errors">${icon("file")}${esc(a.label)}</button>`;
}

function auditorCard(d, justVerified = false) {
  const a = d.advice, s = d.state;
  const check = justVerified && a.mood === "green";
  const iconHtml = check
    ? `<svg class="icon check-draw" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>`
    : icon({ green: "shield", amber: "alert", red: "octagon" }[a.mood]);
  const todos = a.todos.length ? `<ol class="todos">${a.todos.map((t, i) => `<li class="todo ${esc(t.level)}">
      <span class="todo-num">${icon(TODO_ICON[t.level] || "info", "sm")}</span>
      <div class="grow"><div class="todo-title">${esc(t.title)}</div><div class="todo-why">${esc(t.why)}</div></div>
      <div class="todo-act">${todoButton(t.action, i === 0)}</div></li>`).join("")}</ol>` : "";
  return `<section class="card status auditor ${esc(a.mood)} rise" aria-live="polite">
    <div class="aud-head">
      <div class="status-icon ${check ? "pop" : ""}">${iconHtml}</div>
      <div class="grow"><div class="aud-who">Your auditor says</div><h2 class="status-title">${esc(a.headline)}</h2></div>
      <button class="btn ghost sm" data-action="fix" data-fix="verify">${icon("refresh", "sm")}Check again</button>
    </div>
    ${todos}
    <button class="expander-btn" data-action="toggle" aria-expanded="false">The technical details ${icon("chev-d", "sm")}</button>
    <div class="expander"><div><p class="tech-status"><strong>${esc(s.title)}.</strong> ${esc(s.message)}</p>
      <dl class="details-grid">${s.details.map(x => `<dt>${esc(x.label)}</dt><dd>${esc(x.value)}</dd>`).join("")}</dl></div></div>
  </section>`;
}

function recordingCard(r) {
  if (!r) return "";
  if (r.level === "ok") {
    return `<div class="rec-line rise">${icon("check", "sm")}<span><strong>${esc(r.title)}.</strong> ${esc(r.message)}</span></div>`;
  }
  const ic = { ok: "check", warn: "alert", info: "info" }[r.level] || "info";
  const act = r.action ? `<button class="btn" data-action="open-errors">${icon("file")}${esc(r.action.label)}</button>` : "";
  return `<section class="card recording ${esc(r.level)} rise" aria-label="Recording">
    <div class="rec-head"><div class="rec-icon">${icon(ic)}</div>
      <div class="grow"><h2 class="rec-title">${esc(r.title)}</h2><p class="rec-msg">${esc(r.message)}</p></div>${act}</div>
    <dl class="rec-rows">${r.rows.map(x => `<div><dt>${esc(x.label)}</dt><dd>${esc(x.value)}</dd></div>`).join("")}</dl>
  </section>`;
}

function pushProblem(r) {
  const p = r.problem;
  const m = openModal(`<div class="modal-head"><h2>${esc(p.title)}</h2></div>
    <div class="modal-body">${r.note ? `<p class="muted">${esc(r.note)}</p>` : ""}<p>${esc(p.text)}</p>
      <details class="git-out"><summary>Git's output</summary><pre class="output">${esc(r.output)}</pre></details></div>
    <div class="modal-foot"><button class="btn ghost" data-close>Close</button>
      ${p.terminal ? `<button class="btn primary" data-term>${icon("terminal")}Open a terminal there</button>` : ""}</div>`);
  m.el.querySelector("[data-term]")?.addEventListener("click", async e => {
    try {
      const repo = await withBusy(() => call("open_anchors_terminal"), e.currentTarget);
      m.close();
      toast("info", "Terminal opened", `In ${repo}. Run git push there.`);
    } catch (err) { toast("error", "Couldn't open a terminal", err.message); }
  });
}

function homeBody(d, justVerified) {
  const stat = (n, label, tone, filter) => `<button class="card stat rise" data-action="nav" data-page="sessions" data-filter="${filter}">
    <div class="stat-num">${n}</div><div class="stat-label"><span class="dot ${tone}"></span>${label}</div></button>`;
  return `${auditorCard(d, justVerified)}
    <div class="stats">
      ${stat(d.counts.needs, "To review", "blue-dot", "needs")}
      ${stat(d.counts.signed, "Done", "green", "signed")}
      ${stat(d.total, "All sessions", "gray-dot", "all")}
    </div>
    ${recordingCard(d.recording)}
    <h2 class="section-title">Recent sessions ${d.total > 4 ? `<button class="link" data-action="nav" data-page="sessions">See all ${d.total} ${icon("chev-r", "sm")}</button>` : ""}</h2>
    ${d.recent.length ? `<div class="grid">${d.recent.map(sessionCard).join("")}</div>`
      : `<div class="card empty">${icon("stack")}<h3>No sessions yet</h3><p>Sessions appear here once Claude Code or one of your agents runs with the ledger switched on.</p></div>`}`;
}

async function renderHome(el, token, justVerified = false) {
  const head = `<div class="page-head"><div><h1 class="page-title">${greeting()}</h1>
    <p class="page-sub">Your auditor has checked everything your AI agents did.</p></div></div>`;
  if (!state.home) {
    el.innerHTML = `${head}<div class="skel skel-status"></div>
      <div class="stats">${'<div class="card skel-card"><div class="skel skel-line"></div><div class="skel skel-line"></div></div>'.repeat(3)}</div>
      <h2 class="section-title">Recent sessions</h2><div class="grid">${skelCard().repeat(4)}</div>`;
  } else {
    el.innerHTML = head + homeBody(state.home, false);
    stagger(el);
  }
  try {
    const d = await call("home");
    if (stale(token)) return;
    state.home = d;
    updateChrome(d);
    el.innerHTML = head + homeBody(d, justVerified);
    stagger(el);
  } catch (e) {
    if (!stale(token)) el.innerHTML = head + errorBlock(e.message);
  }
}

async function fix(kind, btn) {
  try {
    if (kind === "settings") return go("settings");
    if (kind === "verify") {
      const d = await withBusy(() => call("home", true), btn);
      state.home = d;
      updateChrome(d);
      if (state.page === "home") { $("#page").innerHTML = $("#page .page-head").outerHTML + homeBody(d, true); stagger($("#page")); }
      if (d.state.level === "green") toast("success", "Everything checks out",
        d.remote.ok ? "Nothing in the log has changed, and GitHub has the latest anchor." : "Nothing in the log has changed.");
      else toast(d.state.level === "red" ? "error" : "info", d.state.title, d.state.message);
      if (d.remote.checked && !d.remote.ok && d.remote.message)
        toast("info", "Couldn't check with GitHub", `${d.remote.message}. This shows what the PC last saw.`);
      return;
    }
    if (kind === "push") {
      const r = await withBusy(() => call("push"), btn);
      if (r.pushed) toast("success", "Anchors pushed to GitHub", "There's now a copy off this PC.", { label: "View git output", fn: () => showOutput("Push output", r.output) });
      else pushProblem(r);
    } else if (kind === "backup") {
      const r = await withBusy(() => call("backup"), btn);
      const sum = r.summary;
      if (r.problem) pushProblem({ problem: r.problem, output: r.output, note: sum.text.replace(/ The push didn't go through\.$/, "") });
      else toast(sum.kind, sum.title, sum.text,
        sum.settings ? { label: "Open Settings", fn: () => go("settings") }
          : r.output ? { label: "View git output", fn: () => showOutput("Push output", r.output) } : null);
      if (state.page === "settings" && $("#backup-line span")) {
        const st = await call("settings").catch(() => null);
        if (st) {
          $("#backup-line span").textContent = `GitHub copy: ${st.backup}`;
          $("#timestamp-line span").textContent = st.timestamps;
        }
      }
    } else if (kind === "signing") {
      const r = await withBusy(() => call("enable_signing"), btn);
      toast("success", r.created ? "Signing is on" : "Signing key added",
        `New entries are signed with key ${r.key_id}. Back up now copies its public key to GitHub with your anchors.`);
      if (state.page === "settings") go("settings");
    } else if (kind === "record-all") {
      await withBusy(() => call("record_all_projects"), btn);
      toast("success", "All your projects are recorded", "Start a new session in each project that's already open, so it picks this up.");
    } else if (kind === "anchor") {
      const r = await withBusy(() => call("anchor"), btn);
      toast("success", r.written ? "Anchor saved" : "Already anchored",
            r.commit ? `Committed in the anchors repo (${r.commit}). Push it when you're ready.` : "");
    } else if (kind === "protect") {
      const r = await withBusy(() => call("protect"), btn);
      toast("success", "Write protection is back on", r.restored.length ? `Restored ${r.restored.length} guard(s).` : "");
    }
    await refreshHomeQuietly();
  } catch (e) {
    toast("error", "That didn't work", e.message);
  }
}

async function refreshHomeQuietly() {
  try {
    const d = await call("home");
    state.home = d;
    updateChrome(d);
    if (state.page === "home" && $("#page .page-head")) {
      const wasOpen = $("#page .status .expander-btn")?.getAttribute("aria-expanded") === "true";
      $("#page").innerHTML = $("#page .page-head").outerHTML + homeBody(d, false);
      $$("#page .rise").forEach(e => e.classList.remove("rise"));     // a quiet refresh doesn't animate
      if (wasOpen) { const b = $("#page .status .expander-btn"); b.setAttribute("aria-expanded", "true"); b.nextElementSibling.classList.add("open"); }
    }
  } catch (e) { /* the next navigation shows the error */ }
}

/* --- Sessions --------------------------------------------------------------------------- */
const FILTERS = [["all", "All"], ["needs", "To review"], ["signed", "Done"]];
const inFilter = (c, f) => f === "all" || (f === "needs" ? c.badge.kind !== "signed" : c.badge.kind === f);

function sessionSearched(c) {
  const q = state.query.trim().toLowerCase();
  return !q || `${c.name} ${c.project} ${c.when} ${c.id} ${c.badge.label}`.toLowerCase().includes(q);
}

function sessionsGrid() {
  const list = (state.sessions || []).filter(c =>
    inFilter(c, state.filter) && sessionSearched(c));
  if (!list.length) {
    return `<div class="card empty rise">${icon("search")}<h3>Nothing here</h3>
      <p>${state.sessions && state.sessions.length ? "No sessions match. Try another filter." : "No sessions have been recorded yet."}</p></div>`;
  }
  return `<div class="grid">${list.map(sessionCard).join("")}</div>`;
}

function chips() {
  const found = (state.sessions || []).filter(sessionSearched);
  const count = k => found.filter(c => inFilter(c, k)).length;
  return FILTERS.map(([k, label]) => `<button class="chip" data-action="filter" data-filter="${k}" aria-pressed="${state.filter === k}">
    ${label}${state.sessions ? ` <span class="faint">${count(k)}</span>` : ""}</button>`).join("");
}

async function renderSessions(el, token) {
  el.innerHTML = `<div class="page-head"><div><h1 class="page-title">Sessions</h1>
      <p class="page-sub">Each card is one job an agent did. Open one to read what the auditor thinks, then sign it off.</p></div></div>
    <div class="toolbar"><label class="search">${icon("search", "sm")}<input id="search" placeholder="Search sessions" value="${esc(state.query)}" aria-label="Search sessions"></label>
      <div class="chips" id="chips">${chips()}</div></div>
    <div id="sessions-list">${state.sessions ? sessionsGrid() : `<div class="grid">${skelCard().repeat(6)}</div>`}</div>`;
  stagger(el);
  let t;
  $("#search").addEventListener("input", e => {
    clearTimeout(t);
    t = setTimeout(() => {
      state.query = e.target.value;
      $("#sessions-list").innerHTML = sessionsGrid();
      if (state.sessions) $("#chips").innerHTML = chips();
      stagger($("#sessions-list"));
    }, 120);
  });
  try {
    const list = await call("sessions");
    if (stale(token)) return;
    state.sessions = list;
    $("#chips").innerHTML = chips();
    $("#sessions-list").innerHTML = sessionsGrid();
    stagger($("#sessions-list"));
  } catch (e) {
    if (!stale(token)) $("#sessions-list").innerHTML = errorBlock(e.message);
  }
}

/* --- One session ------------------------------------------------------------------------ */
function reportLine(r) {
  if (r.state === "current") {
    return `<div class="card report-line">${icon("file")}<div class="grow">Report made ${esc(r.made)}. It covers everything in this session.</div>
      <button class="btn sm" data-action="open-report" data-name="${esc(r.name)}">${icon("open", "sm")}Open report</button></div>`;
  }
  const text = r.state === "stale"
    ? "The report is out of date. This session changed after it was made."
    : "No report yet. Make one to read the full details before you sign off.";
  return `<div class="card report-line">${icon(r.state === "stale" ? "alert" : "info")}<div class="grow">${text}</div>
    ${r.state === "stale" ? `<button class="btn sm ghost" data-action="open-report" data-name="${esc(r.name)}">Open old report</button>` : ""}</div>`;
}

function checkRow(c) {
  const findings = c.findings.map(f => `<div class="finding"><code>${esc(f.text)}</code>
      <div class="faint">Log ${f.entries.length === 1 ? "entry" : "entries"} ${esc(f.entries.join(", "))}</div></div>`).join("");
  return `<div class="check ${c.ok ? "ok" : "bad"}">
    <button class="check-row" ${c.ok ? 'tabindex="-1"' : 'data-action="toggle-check" aria-expanded="false"'}>
      <span class="check-mark">${icon(c.ok ? "check" : "alert")}</span>
      <span class="check-body"><span class="check-title">${esc(c.title)}</span><span class="check-text">${esc(c.text)}</span></span>
      <span class="check-side"><span>${esc(c.count)}</span>
        <span class="badge ${c.ok ? "green" : "amber"}">${c.ok ? "Passed" : plural(c.findings.length, "issue")}</span>
        ${c.ok ? "" : icon("chev-d", "sm")}</span>
    </button>
    ${c.ok ? "" : `<div class="expander"><div><div class="findings">${c.note ? `<div class="note">${icon("info", "sm")}${esc(c.note)}</div>` : ""}${findings}</div></div></div>`}
  </div>`;
}

/* --- Session timeline ------------------------------------------------------------------- */
const TL_PAGE = 150;
const TL_FILTERS = [["all", "All"], ["prompt", "Your requests"], ["command", "Commands"], ["file", "Files"],
                    ["web", "Websites"], ["problems", "Problems"]];
const TL_ICON = { prompt: "pen", command: "terminal", file: "file", read: "search", web: "cloud", agent: "stack",
                  model: "sparkle", session: "clock", reply: "book", review: "shield", other: "bolt" };
const isProblem = i => i.flags.length || (i.outcome && i.outcome.state !== "ok");

const tlInKind = (i, k) => k === "all" || (k === "problems" ? isProblem(i) : i.kind === k);

function tlSearched(i) {
  const q = state.tl.query.trim().toLowerCase();
  return !q || `${i.title} ${i.detail} ${i.flags.join(" ")} ${(i.outcome || {}).error || ""}`.toLowerCase().includes(q);
}

const tlMatches = i => tlInKind(i, state.tl.filter) && tlSearched(i);

function tlChips(items) {
  // Which chips show depends on the whole session (so they don't jump while you type);
  // the counts follow the search.
  const found = items.filter(tlSearched);
  const n = k => found.filter(i => tlInKind(i, k)).length;
  return TL_FILTERS.filter(([k]) => k === "all" || k === state.tl.filter || items.some(i => tlInKind(i, k))).map(([k, label]) =>
    `<button class="chip" data-action="tl-filter" data-filter="${k}" aria-pressed="${state.tl.filter === k}">${label} <span class="faint">${n(k)}</span></button>`).join("");
}

function tlItem(i) {
  const o = i.outcome;
  const pill = !o ? "" : o.state === "ok" ? `<span class="tl-took">${esc(o.text)}</span>`
    : `<span class="badge ${o.state === "failed" ? "red" : "amber"}">${esc(o.text)}</span>`;
  const flags = i.flags.map(f => `<span class="badge amber">${esc(f)}</span>`).join("");
  return `<div class="tl-item ${i.flags.length ? "flagged" : ""}" data-action="tl-toggle" role="button" tabindex="0" aria-expanded="false">
    <div class="tl-time">${esc(i.time)}</div>
    <div class="tl-dot k-${esc(i.kind)}">${icon(TL_ICON[i.kind] || "bolt", "sm")}</div>
    <div class="tl-main">
      <div class="tl-head"><span class="tl-title">${esc(i.title)}</span>${pill}${flags}</div>
      ${i.detail ? `<div class="tl-detail ${i.mono ? "mono" : ""}">${esc(i.detail)}</div>` : ""}
      ${o && o.error ? `<div class="tl-error">${esc(o.error)}</div>` : ""}
      <div class="tl-extra">Log ${i.seqs.length > 1 ? "entries" : "entry"} ${i.seqs.map(q => "#" + q).join(", ")}</div>
    </div>
  </div>`;
}

function timelineRows(items) {
  const shown = items.filter(tlMatches);
  if (!shown.length) return `<div class="tl-empty muted">Nothing matches. Try another filter or search.</div>`;
  let day = null;
  const html = shown.slice(0, state.tl.shown).map(i => {
    const head = i.day !== day ? `<div class="tl-day">${esc(i.day)}</div>` : "";
    day = i.day;
    return head + tlItem(i);
  }).join("");
  const more = shown.length - state.tl.shown;
  return html + (more > 0 ? `<button class="btn tl-more-btn" data-action="tl-more">Show ${Math.min(more, TL_PAGE)} more of ${more}</button>` : "");
}

function timelineSection(d) {
  if (!d.timeline || !d.timeline.length) return "";
  return `<h2 class="section-title">What happened <span class="muted">${plural(d.timeline.length, "event")}</span></h2>
    <div class="toolbar tl-tools"><label class="search">${icon("search", "sm")}<input id="tl-search" placeholder="Search this session" value="${esc(state.tl.query)}" aria-label="Search this session"></label>
      <div class="chips" id="tl-chips">${tlChips(d.timeline)}</div></div>
    <div class="card timeline rise" id="timeline">${timelineRows(d.timeline)}</div>`;
}

function redrawTimeline() {
  const d = state.session;
  if (!d || !$("#timeline")) return;
  $("#timeline").innerHTML = timelineRows(d.timeline);
  $("#tl-chips").innerHTML = tlChips(d.timeline);
}

function wireTimeline() {
  let t;
  $("#tl-search")?.addEventListener("input", e => {
    clearTimeout(t);
    t = setTimeout(() => { state.tl.query = e.target.value; state.tl.shown = TL_PAGE; redrawTimeline(); }, 120);
  });
}

const NOTE_ICON = { serious: "octagon", look: "alert", info: "info" };
const NOTE_WORD = { serious: ["red", "Important"], look: ["amber", "Worth a look"], info: ["gray", "Probably fine"] };

function noteExamples(n) {
  if (!n.examples || !n.examples.length) return "";
  const shown = n.examples.slice(0, 5), more = n.examples.length - shown.length;
  return `<ul class="anote-examples">${shown.map(x => `<li><code>${esc(x)}</code></li>`).join("")}
    ${more ? `<li class="faint">and ${more} more</li>` : ""}</ul>`;
}

function adviceCard(d) {
  const a = d.advice;
  const tone = { fine: "green", look: "amber", stop: "red" }[a.verdict];
  const signed = d.badge.kind === "signed";
  const pick = CONCLUSIONS.find(c => c[0] === a.suggest.conclusion);
  const notes = a.notes.length ? `<ul class="anotes">${a.notes.map(n => `<li class="anote ${esc(n.level)}">
      <span class="anote-icon">${icon(NOTE_ICON[n.level], "sm")}</span>
      <div class="grow"><div class="anote-title">${esc(n.title)} <span class="badge ${NOTE_WORD[n.level][0]}">${NOTE_WORD[n.level][1]}</span></div>
        <p class="anote-text">${esc(n.explain)}</p>${noteExamples(n)}
        <p class="anote-advice"><strong>What to do:</strong> ${esc(n.advice)}</p></div></li>`).join("")}</ul>` : "";
  const suggest = signed
    ? `<div class="grow"><div class="suggest-label">Done</div><div>${esc(d.badge.sub)}. Sign off again only if something changed.</div></div>
       <button class="btn" data-action="sign-off">${icon("pen")}Sign off again</button>`
    : `<div class="grow"><div class="suggest-label">The auditor suggests</div><div><strong>${esc(pick ? pick[1] : "")}.</strong> ${esc(a.suggest.text)}</div></div>
       <button class="btn primary" data-action="sign-off">${icon("pen")}Sign off</button>`;
  return `<section class="card status auditor ${tone} rise">
    <div class="aud-head"><div class="status-icon">${icon({ fine: "shield", look: "alert", stop: "octagon" }[a.verdict])}</div>
      <div class="grow"><div class="aud-who">Your auditor says</div><h2 class="status-title">${esc(a.headline)}</h2>
        <p class="status-msg">${esc(a.summary)}</p></div></div>
    ${notes}
    <div class="suggest">${suggest}</div>
  </section>`;
}

function sessionBody(d) {
  const look = agentLook(d.name);
  const open = state.tl.open;
  const history = d.signoffs.length ? `<h2 class="section-title">Sign-offs</h2><div class="history">
    ${d.signoffs.map(s => `<div class="card history-item rise">${icon("pen")}<div class="grow">
      <div><strong>${esc(s.conclusion)}</strong> by ${esc(s.reviewer)} ${reviewBadge(s.review)}</div>
      ${s.review && s.review.state !== "unsigned" ? `<div class="faint">${esc(s.review.text)}${s.review.independent === "no" ? ". The reviewer's own account ran this session." : ""}</div>` : ""}
      <div class="muted">${esc(s.when)}</div>${s.notes ? `<p class="muted">${esc(s.notes)}</p>` : ""}</div></div>`).join("")}</div>` : "";
  const steps = d.timeline ? d.timeline.length : 0;
  return `<button class="btn ghost sm back" data-action="nav" data-page="sessions">${icon("chev-l", "sm")}All sessions</button>
    <div class="session-head rise">
      <div class="agent-icon ${look.cls}">${icon(look.ic, "lg")}</div>
      <div class="grow"><h1 class="page-title">${esc(d.name)} ${badge(d.badge)}</h1>
        <div class="muted">${d.project ? `${esc(d.project)} · ` : ""}${esc(d.when)}${d.duration ? ` · ${esc(d.duration)}` : ""}</div></div>
    </div>
    ${adviceCard(d)}
    ${history}
    <button class="btn show-all" data-action="show-all" aria-expanded="${open}">${icon("chev-d", "sm")}<span>${open ? "Hide" : "Show"} everything it did</span>
      <span class="faint">${plural(steps, "step")} · ${d.total} rules · the report</span></button>
    <div class="expander ${open ? "open" : ""}" id="all-details"><div>
      ${reportLine(d.report)}
      <div class="report-actions"><button class="btn" data-action="make-report">${icon("file")}Make report</button>
        <label class="check-toggle narrative-toggle"><input type="checkbox" id="narrative"> Add an AI-written summary (slow, needs LM Studio)</label></div>
      <div class="tiles">${d.summary.map(s => `<div class="card tile"><div class="tile-num">${esc(s.value)}</div><div class="tile-label">${esc(s.label)}</div></div>`).join("")}</div>
      <h2 class="section-title">The ${d.total} rules <span class="muted">${d.passed} of ${d.total} passed</span></h2>
      <div class="card checks">${d.checks.map(checkRow).join("")}</div>
      ${timelineSection(d)}
      <button class="expander-btn" data-action="toggle" aria-expanded="false">Technical details ${icon("chev-d", "sm")}</button>
      <div class="expander"><div><dl class="details-grid">
        <dt>Session ID</dt><dd>${esc(d.id)}</dd><dt>Agent ID</dt><dd>${esc(d.agent)}</dd>
        ${d.cwd ? `<dt>Working folder</dt><dd>${esc(d.cwd)}</dd>` : ""}
        <dt>Websites</dt><dd>${esc(d.hosts.join(", ") || "none")}</dd>
        <dt>Started</dt><dd>${esc(d.started)}</dd><dt>Last activity</dt><dd>${esc(d.last)}</dd>
        <dt>Report file</dt><dd>${esc(d.report.path)}</dd>
      </dl></div></div>
    </div></div>`;
}

async function renderSession(el, token) {
  el.innerHTML = `<button class="btn ghost sm back" data-action="nav" data-page="sessions">${icon("chev-l", "sm")}All sessions</button>
    <div class="skel skel-line" ></div><div class="tiles">${'<div class="card skel-card"><div class="skel skel-line"></div></div>'.repeat(5)}</div>
    <div class="card skel-card">${'<div class="skel skel-line"></div>'.repeat(6)}</div>`;
  try {
    const d = await call("session", state.sessionId);
    if (stale(token)) return;
    if (state.tl.id !== d.id) state.tl = { id: d.id, filter: "all", query: "", shown: TL_PAGE, open: false };
    state.session = d;
    el.innerHTML = sessionBody(d);
    wireTimeline();
    stagger(el);
  } catch (e) {
    if (!stale(token)) el.innerHTML = errorBlock(e.message);
  }
}

async function reloadSession() {
  const d = await call("session", state.sessionId);
  state.session = d;
  if (state.page === "session") {
    const keep = $("#narrative")?.checked;
    $("#page").innerHTML = sessionBody(d);
    wireTimeline();
    if (keep) $("#narrative").checked = true;
  }
  return d;
}

async function makeReport(btn, quiet = false) {
  const narrative = !!$("#narrative")?.checked;
  try {
    const r = await withBusy(() => call("make_report", state.sessionId, narrative), btn);
    state.sessions = null;
    if (quiet) { await reloadSession(); return r; }
    toast("success", "Report ready", r.exceptions ? `It lists ${r.exceptions} exception${r.exceptions === 1 ? "" : "s"}.` : "No exceptions.");
    openReport(r.name);
    return r;
  } catch (e) {
    if (!quiet) toast("error", "Couldn't make the report", e.message);
    throw e;
  }
}

/* --- Sign-off dialog --------------------------------------------------------------------- */
const CONCLUSIONS = [
  ["approved", "Approved", "Everything in this session looks right."],
  ["approved-with-exceptions", "Approved with exceptions", "Fine overall. The exceptions were expected or are being handled."],
  ["rejected", "Rejected", "Something here isn't acceptable and needs follow-up."],
];

function signoffReportNote(r) {
  if (r.state === "current") {
    return `<div class="note green">${icon("check", "sm")}<div>You're signing off on the report made ${esc(r.made)}.
      <button class="link" data-action="open-report" data-name="${esc(r.name)}">Open it</button></div></div>`;
  }
  return `<div class="note amber">${icon("alert", "sm")}<div class="grow">${r.state === "stale"
    ? "The report is out of date. Make it again and read it before signing off."
    : "There's no report yet. A sign-off has to point at the report you read."}
    <div><br><button class="btn sm" data-modal-report>${icon("file", "sm")}Make report now</button></div></div></div>`;
}

function signoffNameField() {
  const me = state.boot.reviewer;
  if (me) return `<div class="field"><label for="so-name">Reviewer</label>
      <input class="input" id="so-name" value="${esc(me.name)}" readonly>
      <p class="faint field-note">${icon("pen", "sm")}Signed with your reviewer key ${esc(me.id)}.</p></div>`;
  const note = state.boot.review_independent
    ? `<div class="note amber">${icon("alert", "sm")}<span>Independent review is on, so a sign-off needs a reviewer key. Add yourself in Settings, under Reviewers.</span></div>`
    : `<p class="faint field-note">Not signed with a reviewer key. Add yourself in Settings, under Reviewers, so your sign-offs carry your signature.</p>`;
  return `<div class="field"><label for="so-name">Your name</label>
      <input class="input" id="so-name" autocomplete="name" value="${esc(state.boot.last_reviewer || "")}">${note}</div>`;
}

function reviewBadge(r) {
  if (!r) return "";
  const cls = { signed: "green", failed: "red", unsigned: "" }[r.state];
  const label = { signed: "Reviewer key", failed: "Doesn't check out", unsigned: "No reviewer key" }[r.state];
  return `<span class="badge ${cls}" title="${esc(r.text)}">${esc(label)}</span>`;
}

function openSignoff() {
  const d = state.session;
  if (!d) return;
  const html = `<div class="modal-head"><h2>Sign off this session</h2>
      <p class="muted">${esc(d.name)} · ${esc(d.when)}</p></div>
    <form class="modal-body" id="signoff-form" novalidate>
      <div id="so-report">${signoffReportNote(d.report)}</div>
      ${signoffNameField()}
      <div class="field"><label>Conclusion</label>
        ${d.advice && d.badge.kind !== "signed" ? `<div class="field-note">${icon("shield", "sm")}<span>The auditor's suggestion is picked. Change it if you disagree.</span></div>` : ""}
        <div class="choices">
        ${CONCLUSIONS.map(([v, t, s]) => `<label class="choice"><input type="radio" name="concl" value="${v}"
          ${d.advice && d.badge.kind !== "signed" && v === d.advice.suggest.conclusion ? "checked" : ""}><div><strong>${t}</strong><span>${s}</span></div></label>`).join("")}
      </div></div>
      <div class="field"><label for="so-notes">Notes <span class="faint">(optional)</span></label>
        <textarea class="input" id="so-notes" placeholder="What you checked, or what needs follow-up"></textarea></div>
      <div id="so-error"></div>
    </form>
    <div class="modal-foot"><button class="btn ghost" data-close>Cancel</button>
      <button class="btn primary" id="so-submit" ${d.report.state === "current" ? "" : "disabled"}>${icon("pen")}Sign off</button></div>`;
  const m = openModal(html);
  const err = msg => { $("#so-error", m.el).innerHTML = msg ? `<div class="note red">${icon("octagon", "sm")}${esc(msg)}</div>` : ""; };

  m.el.addEventListener("click", async e => {
    const mk = e.target.closest("[data-modal-report]");
    if (!mk) return;
    try {
      await makeReport(mk, true);
      $("#so-report", m.el).innerHTML = signoffReportNote(state.session.report);
      $("#so-submit", m.el).disabled = state.session.report.state !== "current";
    } catch (ex) { err(ex.message); }
  });

  const submit = async () => {
    const name = $("#so-name", m.el).value.trim();
    const concl = $('input[name="concl"]:checked', m.el)?.value;
    if (!name) return err("Enter your name.");
    if (!concl) return err("Choose a conclusion.");
    err("");
    try {
      const r = await withBusy(() => call("sign_off", state.sessionId, name, concl, $("#so-notes", m.el).value), $("#so-submit", m.el));
      state.boot.last_reviewer = r.reviewer;
      m.close();
      toast("success", "Signed off", `${r.conclusion} by ${r.reviewer}.${r.warning ? " " + r.warning : ""}`,
            { label: "Update the report to show it", fn: () => makeReport() });
      state.sessions = null;
      await reloadSession();
      refreshHomeQuietly();
    } catch (ex) { err(ex.message); }
  };
  $("#so-submit", m.el).onclick = submit;
  $("#signoff-form", m.el).onsubmit = e => { e.preventDefault(); submit(); };
}

/* --- Reports ------------------------------------------------------------------------------- */
async function renderReports(el, token) {
  el.innerHTML = `<div class="page-head"><div><h1 class="page-title">Reports</h1>
      <p class="page-sub">Audit reports you've made, newest first. Open one to read it here or save it as a PDF.</p></div>
      <button class="btn" data-action="open-folder">${icon("folder")}Open folder</button></div>
    <div id="reports-list" class="card list">${'<div class="row"><div class="grow"><div class="skel skel-line"></div><div class="skel skel-line"></div></div></div>'.repeat(4)}</div>`;
  try {
    const rows = await call("reports");
    if (stale(token)) return;
    const list = $("#reports-list");
    if (!rows.length) {
      list.outerHTML = `<div class="card empty rise">${icon("file")}<h3>No reports yet</h3><p>Open a session and choose Make report.</p></div>`;
      return;
    }
    list.innerHTML = rows.map(r => `<div class="row rise"><div class="file-icon">${icon("file")}</div>
      <div class="grow"><div class="row-title">${esc(r.title)}</div><div class="row-sub">Made ${esc(r.made)} · ${esc(r.name)}</div></div>
      <button class="btn sm" data-action="open-report" data-name="${esc(r.name)}">${icon("open", "sm")}Open</button></div>`).join("");
    stagger(list);
  } catch (e) {
    if (!stale(token)) $("#reports-list").outerHTML = errorBlock(e.message);
  }
}

/* --- One report --------------------------------------------------------------------------- */
function openReport(name) {
  document.querySelectorAll("#modal-root .overlay:not(.out) [data-close]").forEach(btn => btn.click());
  if (state.page !== "report") state.reportBack = { page: state.page, id: state.page === "session" ? state.sessionId : "" };
  return go("report", { report: name });
}

function reportNote(d) {
  if (d.state === "stale") {
    return `<div class="note amber report-note">${icon("alert", "sm")}<div class="grow">This session changed after the report was made,
      so the report doesn't cover all of it. Make it again before you sign off.</div>
      <button class="btn sm" data-action="report-remake" data-id="${esc(d.session)}">${icon("refresh", "sm")}Make it again</button></div>`;
  }
  if (d.state === "gone") {
    return `<div class="note report-note">${icon("info", "sm")}<div>This report's session isn't in the ledger this app is using.</div></div>`;
  }
  return "";
}

function reportHead(d) {
  const back = state.reportBack?.page === "session" ? "Back to the session" : "All reports";
  const sign = d.session && d.state === "current"
    ? `<button class="btn ${d.signed ? "" : "primary"}" data-action="report-signoff" data-id="${esc(d.session)}">${icon("pen")}${d.signed ? "Sign off again" : "Sign off"}</button>` : "";
  return `<button class="btn ghost sm back" data-action="report-back">${icon("chev-l", "sm")}${back}</button>
    <div class="page-head report-head">
      <div><h1 class="page-title">${esc(d.title)}</h1>
        <p class="page-sub">Report made ${esc(d.made)} · <span class="mono">${esc(d.name)}</span></p></div>
      <div class="head-actions">
        <button class="btn" data-action="report-pdf" data-name="${esc(d.name)}">${icon("download")}Save as PDF</button>
        <button class="btn ghost" data-action="report-external" data-name="${esc(d.name)}" title="Open the Markdown file in your default app">${icon("open")}Open file</button>
        ${sign}
      </div>
    </div>`;
}

async function renderReport(el, token) {
  const name = state.report;
  el.innerHTML = `<div class="report-doc card">${'<div class="skel skel-line"></div>'.repeat(10)}</div>`;
  try {
    const d = await call("report_preview", name);
    if (stale(token)) return;
    const toc = d.sections.length > 1
      ? `<nav class="report-toc" aria-label="Report sections">${d.sections.map(s =>
          `<button class="chip" data-action="report-jump" data-target="${esc(s.id)}">${esc(s.title)}</button>`).join("")}</nav>` : "";
    el.innerHTML = `${reportHead(d)}${reportNote(d)}${toc}
      ${d.too_big ? `<div class="note amber">${icon("alert", "sm")}This report is very long, so only the start is shown. Open the file to read all of it.</div>` : ""}
      <article class="report-doc card md rise">${d.html}</article>`;
  } catch (e) {
    if (!stale(token)) el.innerHTML = `<button class="btn ghost sm back" data-action="report-back">${icon("chev-l", "sm")}Back</button>${errorBlock(e.message)}`;
  }
}

async function saveReportPdf(btn) {
  try {
    const r = await withBusy(() => call("save_report_pdf", btn.dataset.name), btn);
    toast("success", "Saved as PDF", `${r.name} is in the reports folder and opened in your PDF viewer.`,
      { label: "Show folder", fn: () => call("open_reports_folder").catch(() => {}) });
  } catch (e) { toast("error", "Couldn't save the PDF", e.message); }
}

async function remakeReport(btn) {
  try {
    const r = await withBusy(() => call("make_report", btn.dataset.id, false), btn);
    state.sessions = null;
    toast("success", "Report made again", "It now covers everything in the session.");
    go("report", { report: r.name });
  } catch (e) { toast("error", "Couldn't make the report", e.message); }
}

/* --- Settings ------------------------------------------------------------------------------ */
async function renderSettings(el, token) {
  el.innerHTML = `<div class="page-head"><div><h1 class="page-title">Settings</h1></div></div><div class="settings">${skelCard().repeat(3)}</div>`;
  let s;
  try { s = await call("settings"); } catch (e) { if (!stale(token)) el.innerHTML = errorBlock(e.message); return; }
  if (stale(token)) return;
  const themeBtn = (v, label, ic) => `<button data-action="theme" data-theme="${v}" aria-pressed="${s.theme === v}">${icon(ic, "sm")}${label}</button>`;
  const steps = [
    [s.backup_ok, "Safety copy goes to GitHub", "Pick a private GitHub repo folder below, then Back up now."],
    [s.signing.on && !s.signing.can, "Stamp on every page", "Turn on signing below."],
    [!!s.reviewer, "You're a reviewer", "Add yourself below, under Reviewers."],
  ];
  const left = steps.filter(x => !x[0]).length;
  el.innerHTML = `<div class="page-head"><div><h1 class="page-title">Settings</h1>
    <p class="page-sub">Set these up once. After that, Home tells you what to do.</p></div></div>
  <div class="settings">
    <section class="card setting rise"><h3>${left ? `Setup: ${plural(left, "step")} left` : "Setup is done"}</h3>
      <ul class="setup-list">${steps.map(([done, title, how]) => `<li class="${done ? "done" : ""}">
        <span class="setup-mark">${icon(done ? "check" : "info", "sm")}</span>
        <div><strong>${title}</strong>${done ? "" : `<div class="muted">${how}</div>`}</div></li>`).join("")}</ul></section>
    <section class="card setting rise"><h3>Appearance</h3><p>System follows your Windows light or dark setting.</p>
      <div class="setting-body"><div class="seg" id="theme-seg">${themeBtn("system", "System", "monitor")}${themeBtn("light", "Light", "sun")}${themeBtn("dark", "Dark", "moon")}</div></div></section>

    <section class="card setting rise"><h3>Safety copy <span class="faint">(anchors)</span></h3>
      <p>A fingerprint of your agents' record, kept in a private GitHub repo. Later it proves nobody rewrote the record.</p>
      <div class="setting-body">
        <div class="field"><label for="anchors-repo">Anchors repo folder</label>
          <div class="input-row"><input class="input mono" id="anchors-repo" value="${esc(s.anchors_repo)}" spellcheck="false">
            <button class="btn" data-action="browse">${icon("folder")}Browse</button>
            <button class="btn primary" data-action="save-anchors">Save</button></div></div>
        <div class="note" id="backup-line">${icon("cloud", "sm")}<span>GitHub copy: ${esc(s.backup || "unknown")}</span></div>
        <div class="note" id="timestamp-line">${icon("clock", "sm")}<span>${esc(s.timestamps || "")}</span></div>
        <div class="backup-row"><button class="btn" data-action="fix" data-fix="backup">${icon("cloud")}Back up now</button>
          <span class="faint">Anchors anything new, gets a trusted timestamp, commits and pushes to GitHub.</span></div>
        ${s.env_override ? `<div class="note amber">${icon("alert", "sm")}The AGENT_LEDGER_ANCHORS environment variable is set, so it overrides this folder.</div>` : ""}
        <p class="faint">Saved in config.local.toml, so the Claude Code hook uses the same folder.</p>
      </div></section>

    <section class="card setting rise"><h3>Stamp on every page <span class="faint">(signing)</span></h3>
      <p>This PC puts a secret stamp on each new entry. Entries added any other way stand out.</p>
      <div class="setting-body">
        <div class="note" id="signing-line">${icon(s.signing.on ? "pen" : "info", "sm")}<span>${esc(s.signing.text)}</span></div>
        ${s.signing.can ? `<div class="backup-row"><button class="btn" data-action="fix" data-fix="signing">${icon("pen")}${s.signing.on ? "Add the key to the anchors repo" : "Turn on signing"}</button></div>` : ""}
        ${s.signing.rotate ? `<div class="backup-row"><button class="btn" data-action="rotate-key">${icon("refresh")}Replace the key</button>
          <span class="faint">For a key that may have leaked, or just a fresh one now and then.</span></div>` : ""}
        <p class="faint">A program running as you could still read the key. A signature shows an entry was written with this PC's key, not which program wrote it.</p>
      </div></section>

    <section class="card setting rise"><h3>Reviewers</h3>
      <p>The people who approve your agents' work. Each one gets their own stamp, locked to their Windows account, so an approval shows who really gave it.</p>
      <div class="setting-body" id="reviewers-body">${reviewersBody(s)}</div></section>

    <section class="card setting rise"><h3>Help</h3>
      <div class="setting-body"><div class="input-row">
        <button class="btn" data-action="welcome">${icon("sparkle")}Show the welcome tour</button>
        <button class="btn" data-action="words">${icon("book")}What do these words mean?</button>
        <button class="btn" data-action="classic">${icon("monitor")}Open the classic app</button></div></div></section>

    <section class="card setting rise"><h3>About</h3>
      <div class="setting-body"><dl class="kv"><dt>Version</dt><dd>${esc(s.version)}</dd>
        <dt>Ledger file</dt><dd class="mono">${esc(s.ledger)}</dd>
        <dt>Anchors file</dt><dd class="mono">${esc(s.anchors_file)}</dd>
        <dt>Local settings</dt><dd class="mono">${esc(s.local_config)}</dd></dl></div></section>
  </div>`;
  stagger(el);
}

/* --- Welcome ---------------------------------------------------------------------------------- */
const WELCOME = [
  ["book", "What it does", "A diary of everything your AI agents do",
   "Every time Claude Code or another agent does something, the app writes it down. Nobody can secretly change a page: the app would notice."],
  ["shield", "Who checks it", "A built-in auditor reads it for you",
   "It checks every job against six simple rules, then tells you in plain words what's fine, what to look at, and what it would do."],
  ["list-check", "What you do", "Follow the to-do list on Home",
   "Open each job, read the auditor's notes, and sign it off. When Home says so, press Back up now. That's it."],
];

const WORDS = [
  ["Session", "One job an agent did, from start to finish."],
  ["The auditor", "The part of the app that reads the record and tells you what it thinks. It uses fixed rules, not AI, so it says the same thing every time."],
  ["Sign off", "You saying \u201cI checked this.\u201d You approve it, approve it with exceptions, or reject it. Your answer is saved in the record too."],
  ["Exception", "Something one of the six rules flagged. It doesn't always mean something is wrong, just \u201clook at this\u201d."],
  ["The six rules", "Nothing in the record changed. Every action finished. It stayed in its folder. No risky deletes. Only approved websites. No passwords left in the record."],
  ["Safety copy (anchor)", "A fingerprint of the record kept in a separate place. If someone rewrites the record later, it won't match."],
  ["Back up now", "Makes a safety copy of anything new, gets a date stamp, and sends it to your private GitHub."],
  ["Date stamp (timestamp)", "A trusted company confirms when your safety copy existed, so nobody can pretend it was made earlier."],
  ["Stamp (signing)", "A secret only this PC has. It marks every entry it writes, so entries added any other way stand out."],
  ["Reviewer key", "Your own stamp for sign-offs, so everyone can tell an approval really came from you."],
  ["Report", "A summary of one session you can read, print or save as a PDF."],
];

function openWords() {
  openModal(`<div class="modal-head"><h2>What do these words mean?</h2></div>
    <div class="modal-body"><dl class="words">${WORDS.map(([w, m]) => `<dt>${esc(w)}</dt><dd>${esc(m)}</dd>`).join("")}</dl></div>
    <div class="modal-foot"><button class="btn primary" data-close>Got it</button></div>`);
}

function showWelcome() {
  let step = 0;
  const root = $("#welcome-root");
  root.innerHTML = `<div class="welcome" role="dialog" aria-modal="true" aria-label="Welcome"><div class="welcome-card">
    <div class="welcome-art"><div class="art" id="w-art"></div></div>
    <div class="welcome-step" id="w-step"></div>
    <div class="welcome-foot"><div class="dots" id="w-dots">${WELCOME.map(() => "<span></span>").join("")}</div>
      <div class="input-row"><button class="btn ghost" id="w-back">Back</button><button class="btn primary" id="w-next">Next</button></div></div>
  </div></div>`;
  const draw = () => {
    const [ic, kicker, title, text] = WELCOME[step];
    $("#w-art").innerHTML = icon(ic);
    const st = $("#w-step");
    st.innerHTML = `<div class="welcome-kicker">Step ${step + 1} of 3 · ${kicker}</div><h2>${title}</h2><p>${text}</p>`;
    st.classList.remove("enter"); void st.offsetWidth; st.classList.add("enter");
    $$("#w-dots span").forEach((d, i) => d.classList.toggle("on", i === step));
    $("#w-back").textContent = step ? "Back" : "Skip";
    $("#w-next").textContent = step === WELCOME.length - 1 ? "Get started" : "Next";
  };
  let done = false;
  const finish = async () => {
    if (done) return;
    done = true;
    const w = $(".welcome", root);
    w.classList.add("out");
    setTimeout(() => { root.innerHTML = ""; }, reduceMotion() ? 0 : 200);
    try { await call("welcome_done", true); } catch (e) { /* not important */ }
  };
  $("#w-next").onclick = () => { if (step < WELCOME.length - 1) { step++; draw(); } else finish(); };
  $("#w-back").onclick = () => { if (step) { step--; draw(); } else finish(); };
  draw();
  setTimeout(() => $("#w-next").focus(), 50);
}

/* --- clicks ------------------------------------------------------------------------------- */
document.addEventListener("click", async e => {
  const t = e.target.closest("[data-action]");
  if (!t) return;
  const a = t.dataset.action;
  if (a === "nav") return go(t.dataset.page, t.dataset.filter ? { filter: t.dataset.filter } : {});
  if (a === "open-session") return go("session", { id: t.dataset.id });
  if (a === "fix") return fix(t.dataset.fix, t);
  if (a === "open-errors") return call("open_errors_log").catch(e => toast("info", "Nothing to open", e.message));
  if (a === "retry") return go(state.page);
  if (a === "toggle") {
    const open = t.getAttribute("aria-expanded") !== "true";
    t.setAttribute("aria-expanded", open);
    t.nextElementSibling.classList.toggle("open", open);
    return;
  }
  if (a === "tl-toggle") {
    if (window.getSelection()?.toString()) return;          // selecting text, not toggling
    const open = t.getAttribute("aria-expanded") !== "true";
    t.setAttribute("aria-expanded", open);
    t.classList.toggle("open", open);
    return;
  }
  if (a === "show-all") {
    state.tl.open = !state.tl.open;
    t.setAttribute("aria-expanded", state.tl.open);
    t.querySelector("span").textContent = `${state.tl.open ? "Hide" : "Show"} everything it did`;
    $("#all-details").classList.toggle("open", state.tl.open);
    return;
  }
  if (a === "words") return openWords();
  if (a === "tl-filter") { state.tl.filter = t.dataset.filter; state.tl.shown = TL_PAGE; redrawTimeline(); return; }
  if (a === "tl-more") { state.tl.shown += TL_PAGE; redrawTimeline(); return; }
  if (a === "reload-session") {
    $(".new-pill")?.remove();
    return withBusy(() => reloadSession()).catch(e => toast("error", "Couldn't refresh", e.message));
  }
  if (a === "toggle-check") {
    const row = t.closest(".check");
    const open = !row.classList.contains("open");
    row.classList.toggle("open", open);
    t.setAttribute("aria-expanded", open);
    row.querySelector(".expander").classList.toggle("open", open);
    return;
  }
  if (a === "filter") {
    state.filter = t.dataset.filter;
    $$("#chips .chip").forEach(c => c.setAttribute("aria-pressed", c.dataset.filter === state.filter));
    $("#sessions-list").innerHTML = sessionsGrid();
    return stagger($("#sessions-list"));
  }
  if (a === "rotate-key") return openRotateKey();
  if (a === "add-reviewer") return addReviewer(t);
  if (a === "make-report") return makeReport(t).catch(() => {});
  if (a === "sign-off") return openSignoff();
  if (a === "open-report") return openReport(t.dataset.name);
  if (a === "report-external") {
    try { await call("open_report", t.dataset.name); } catch (ex) { toast("error", "Couldn't open the report", ex.message); }
    return;
  }
  if (a === "report-back") {
    const b = state.reportBack || { page: "reports" };
    return go(b.page, b.id ? { id: b.id } : {});
  }
  if (a === "report-jump") {
    document.getElementById(t.dataset.target)?.scrollIntoView({ behavior: reduceMotion() ? "auto" : "smooth", block: "start" });
    return;
  }
  if (a === "report-pdf") return saveReportPdf(t);
  if (a === "report-remake") return remakeReport(t);
  if (a === "report-signoff") {
    await go("session", { id: t.dataset.id });
    if (state.session && state.session.id === t.dataset.id) openSignoff();
    return;
  }
  if (a === "open-folder") {
    try { await call("open_reports_folder"); } catch (ex) { toast("error", "Couldn't open the folder", ex.message); }
    return;
  }
  if (a === "theme") {
    try {
      const th = await call("save_theme", t.dataset.theme);
      applyTheme(th);
      $$("#theme-seg button").forEach(b => b.setAttribute("aria-pressed", b.dataset.theme === th));
    } catch (ex) { toast("error", "Couldn't change the theme", ex.message); }
    return;
  }
  if (a === "browse") {
    try { const p = await call("browse_folder", $("#anchors-repo").value); if (p) $("#anchors-repo").value = p; }
    catch (ex) { toast("error", "Couldn't open the folder picker", ex.message); }
    return;
  }
  if (a === "save-anchors") {
    try {
      const r = await withBusy(() => call("set_anchors_repo", $("#anchors-repo").value), t);
      $("#anchors-repo").value = r.anchors_repo;
      $("#backup-line span").textContent = `GitHub copy: ${r.backup}`;
      toast("success", "Anchors folder saved", "The app and the Claude Code hook now use it.");
      state.home = null;
    } catch (ex) { toast("error", "Couldn't use that folder", ex.message); }
    return;
  }
  if (a === "welcome") return showWelcome();
  if (a === "classic") {
    try { await call("open_classic"); toast("info", "Opening the classic app"); } catch (ex) { toast("error", "Couldn't open it", ex.message); }
  }
});

$$(".nav-item").forEach(b => b.addEventListener("click", () => go(b.dataset.page)));

const pages = { home: renderHome, sessions: renderSessions, session: renderSession, reports: renderReports,
  report: renderReport, settings: renderSettings };

/* --- start ------------------------------------------------------------------------------------ */
(async () => {
  const started = Date.now();
  const splash = $("#splash");
  try {
    await apiReady();
    state.boot = await call("boot");
    applyTheme(state.boot.theme);
    await go("home");
  } catch (e) {
    $("#splash-text").textContent = e.message;
    return;
  }
  await sleep(Math.max(0, 450 - (Date.now() - started)));
  splash.classList.add("gone");
  if (!state.boot.welcome_seen) setTimeout(showWelcome, reduceMotion() ? 0 : 250);
})();

window.App = { go, state, showWelcome, openSignoff, fix };   // used by the screenshot script


/* --- Auto-refresh: notice new activity while the app is open -------------------------------- */
const POLL_MS = 4000, MIN_REFRESH_MS = 8000;
const live = { stamp: null, lastRefresh: 0, running: false };

function quietMoment() {
  return !document.hidden && !state.busy && !$("#modal-root").children.length && !$("#welcome-root").children.length;
}

async function refreshSessionsQuietly() {
  const list = await call("sessions");
  state.sessions = list;
  if (state.page !== "sessions" || !$("#sessions-list")) return;
  $("#chips").innerHTML = chips();
  $("#sessions-list").innerHTML = sessionsGrid();
  $$("#sessions-list .rise").forEach(e => e.classList.remove("rise"));
}

function showNewActivityPill() {
  if ($(".new-pill") || !$("#page .session-head")) return;
  $("#page").insertAdjacentHTML("afterbegin", `<div class="new-pill" role="status">${icon("bolt", "sm")}
    New activity in this session <button class="link" data-action="reload-session">Show it</button></div>`);
}

async function poll() {
  if (live.running || !quietMoment()) return;
  live.running = true;
  try {
    const onSession = state.page === "session" && state.session;
    const c = await call("changes", onSession ? state.session.id : "");
    if (live.stamp === null) { live.stamp = c.stamp; return; }
    if (c.stamp === live.stamp || Date.now() - live.lastRefresh < MIN_REFRESH_MS || !quietMoment()) return;
    live.stamp = c.stamp;
    live.lastRefresh = Date.now();
    await refreshHomeQuietly();                    // also updates the sidebar count and health dot
    if (state.page === "sessions") await refreshSessionsQuietly();
    else state.sessions = null;                    // reload on the next visit
    if (onSession && state.page === "session" && c.session_last > state.session.last_seq) showNewActivityPill();
  } catch (e) {
    /* a failed check just waits for the next one */
  } finally {
    live.running = false;
  }
}

setInterval(poll, POLL_MS);
document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
window.addEventListener("focus", poll);
document.addEventListener("keydown", e => {
  const t = e.target.closest && e.target.closest('[data-action="tl-toggle"]');
  if (t && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); t.click(); }
});
