// The Factory side of the app: projects, the board of work items, one item's
// history, and the controls that steer the deployed factory. app.js owns the
// window and the Tasks side; it calls window.Factory.enter()/leave() when the
// sidebar switch changes and shares its helpers through window.CA.
(() => {
  "use strict";

  const { $, $$, esc, api, call, toast, errMsg, copyText, timeAgo, repoShort, ICONS, world, confirmDialog, openModal, closeModals } = window.CA;

  const POLL_MS = 5000;
  const POLL_STUCK_MS = 30000;   // how long the timer waits for the refresh it started before it starts another: see poll()
  // "Try again" on the screen that says the factory isn't reachable: how long it shows that it is checking
  // at the least (a retry that fails at once is still seen to have happened), and how long it waits at the most.
  const RETRY_MIN_MS = 500;
  const RETRY_TIMEOUT_MS = 15000;

  const F = {
    active: false,
    overview: null,        // factory_overview()
    project: null,         // selected project id, or null for the overview
    tab: "board",
    tabMenu: false,        // the list of tabs under the collapsed tab control is open (the bar is too narrow for the pills)
    colMenu: false,        // the list of columns under the board's collapsed "Columns" control is open (the row is too narrow for the switches)
    board: null,           // factory_board(project)
    all: null,             // key of the column whose "See all" view is open (the "all" tab): "backlog" or one of COLUMNS
    done: null,            // factory_done(project): every finished item, for the Done column's "See all" view
    queueAt: 0,            // when the merge queue was last given a pass from here
    activity: null,
    backlog: null,         // factory_backlog(project): open issues not yet handed to agents
    backlogWhole: false,   // F.backlog is every such issue (the Backlog's "See all" view asked), not just what the column loads
    repoMode: "existing",  // connect form: use an existing GitHub repo, or create one
    owners: null,          // factory_github_owners(), for the "create a repo" form
    accounts: null,        // factory_github_accounts(): the GitHub accounts a project can be connected through
    addingAccount: false,  // the "add another GitHub account" token field is showing
    models: null,          // { default: factory_default_model(), models: setup_models().models }, for a project's model picker
    customModel: false,    // "Other model id…" chosen in a project form: a text box replaces the list
    backlogItem: null,     // id of the backlog issue open in the drawer (not yet a work item)
    item: null,            // id of the item open in the drawer
    itemProject: null,
    detail: null,          // factory_item(...)
    openEvents: new Set(), // expanded timeline rows, survives re-renders
    openPlan: new Set(),   // expanded sub-tasks in the open item's plan (see planRowKey), survives re-renders
    planIssues: {},        // issue id -> { loading } | { issue } | { error }: factory_issue() for each sub-task expanded since the item was opened
    seen: {},              // project -> { item id -> status }, to notice transitions
    busy: new Set(),       // keys of the actions under way: see act() and actionBtn()
    describe: {},          // project -> text in the board's "describe a task" box
    timer: null,
    polling: null,         // { at }: the refresh the timer started that hasn't settled yet, and when it started
    sig: {},               // region -> last rendered JSON, to skip identical re-renders
    related: { for: null, list: [], candidates: null, suggested: [], error: "" },   // Configuration tab: the project's related repos
    issueKind: "task",
    issueDeps: [],         // the issue form's dependency field: the open issues chosen, as { id, title }
    depActive: 0,          // which row of that field's list of matches is highlighted
    trackerType: "github",
    live: null,            // { key, steps, at }: what the agent on the open item is doing right now
    planPick: null,        // { key, ids:Set }: proposed sub-tasks ticked for release
    needSeen: null,        // keys of "needs you" entries already announced
    shots: {},             // screenshot key -> data URL
    drawerWidth: null,     // px the open drawer was dragged to; null is the default width, which every open starts from
    hiddenCols: null,      // keys of the board columns switched off with their toggles; null is "not read from the saved preferences yet"
  };
  // The review screen: one item's diff, your comments on its lines, and what to do with it.
  const R = { pid: null, id: null, item: null, data: null, files: [], comments: [], draft: null, confirmMerge: false, busy: false };

  const IC = {
    play: '<svg viewBox="0 0 16 16"><path d="M5 3.5v9l7.5-4.5z" fill="currentColor"/></svg>',
    pause: '<svg viewBox="0 0 16 16"><path d="M5 3.5v9M11 3.5v9" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/></svg>',
    sync: '<svg viewBox="0 0 16 16"><path d="M13 8a5 5 0 1 1-1.5-3.55M13 2.5V5h-2.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    plus: '<svg viewBox="0 0 16 16"><path d="M8 3v10M3 8h10" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>',
    close: '<svg viewBox="0 0 16 16"><path d="m4 4 8 8m0-8-8 8" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>',
    link: '<svg viewBox="0 0 16 16"><path d="M9 3h4v4M13 3 7.5 8.5M11.5 9.5v3h-8v-8h3" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    clock: '<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="5.75" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M8 5v3.2l2 1.3" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
    dot: '<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="3" fill="currentColor"/></svg>',
    lock: '<svg viewBox="0 0 16 16"><rect x="3.5" y="7" width="9" height="6.5" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>',
    back: '<svg viewBox="0 0 16 16"><path d="M9.5 3.5 5 8l4.5 4.5" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    eye: '<svg viewBox="0 0 16 16"><path d="M1.5 8S4 3.5 8 3.5 14.5 8 14.5 8 12 12.5 8 12.5 1.5 8 1.5 8z" fill="none" stroke="currentColor" stroke-width="1.4"/><circle cx="8" cy="8" r="2" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>',
  };

  // Columns of the board, left to right.
  const COLUMNS = [
    { key: "plans", title: "Plans", statuses: ["PLANNED"], empty: "", optional: true },
    { key: "queued", title: "Queued", statuses: ["READY"], empty: "Nothing is waiting for an agent." },
    { key: "working", title: "Working", statuses: ["CLAIMED", "RUNNING"], empty: "No agents at work." },
    { key: "review", title: "In review", statuses: ["IN_REVIEW"], empty: "Finished work waiting for you shows up here." },
    { key: "attention", title: "Needs attention", statuses: ["FAILED"], empty: "", optional: true },   // shows only when something failed
    { key: "done", title: "Done", statuses: ["DONE", "CANCELLED"], empty: "Merged work lands here." },
  ];
  const STATUS_LABEL = {
    READY: "Queued", CLAIMED: "Starting", RUNNING: "Working", IN_REVIEW: "In review", PLANNED: "Planned",
    DONE: "Done", FAILED: "Failed", CANCELLED: "Cancelled",
  };
  const TASK_STEPS = [["context", "Context"], ["coding", "Code"], ["verifying", "Verify"], ["reviewing", "Review"], ["publishing", "Publish"]];
  const PRD_STEPS = [["context", "Context"], ["planning", "Plan"], ["creating", "Sub-tasks"]];
  const PHASE_LABEL = {
    context: "Gathering context", coding: "Writing code", verifying: "Running checks", fixing: "Fixing failures",
    reviewing: "Agent review", publishing: "Opening pull request", planning: "Planning", creating: "Creating sub-tasks",
  };
  const TRACKER_LABEL = { github: "GitHub Issues", jira: "Jira", linear: "Linear" };

  // ---------------------------------------------------------------- helpers
  const ref = (id) => (/^\d+$/.test(String(id)) ? `#${id}` : String(id));
  // What an item that waits is waiting for. A dependency is either work of the factory's or an issue it was never
  // handed (one in another repository, say), and the two finish differently.
  const WAITS_UNTIL = "merged if the factory is working on them, closed otherwise";
  const WAITS_TIP = `Starts when these are finished: ${WAITS_UNTIL}`;
  // Merged is not always enough: a blocker merged into another branch than the item targets is waited for until that
  // work has reached the item's branch. `blocked_on` names the branch for each such blocker ({blocker id: branch}).
  // It is empty for most items and missing from a Python side that never sends it, and what follows then adds nothing
  // to the two texts above.
  const heldOn = (i, id) => {
    const on = i.blocked_on;
    return on && Object.prototype.hasOwnProperty.call(on, id) && on[id] ? String(on[id]) : "";
  };
  /** A branch name as text, followed by `then`: the punctuation after it. The two are handed over together because the
   *  panel's note draws the name as a box, and has to keep a line from breaking between that box and its full stop. */
  const branchText = (name, then = "") => `${esc(name)}${then}`;
  /** What a waiting item waits for, as HTML: "#2, #12 (merged into try-x)". `branch` is how a branch name is written. */
  const waitsOn = (i, branch = branchText) => i.blocked_by.map((id) => {
    const on = heldOn(i, id);
    return `${esc(ref(id))}${on ? ` (merged into ${branch(on, ")")}` : ""}`;
  }).join(", ");
  /** For an item with blockers merged into other branches, a sentence for each such branch saying what it takes, as
   *  HTML; "" for any other item. `p` is the item's project: an item without a target of its own is for its base branch. */
  function waitsWhy(i, p, branch = branchText) {
    const held = new Map();   // branch -> the blockers merged into it
    for (const id of i.blocked_by) {
      const on = heldOn(i, id);
      if (on) held.set(on, [...(held.get(on) || []), esc(ref(id))]);
    }
    const into = i.target_branch || p?.base_branch;
    return [...held].map(([on, ids]) => `${ids.join(", ")} ${ids.length > 1 ? "were" : "was"} merged into ${branch(on, ":")} `
      + `this starts only once ${branch(on)} has been merged into ${into ? branch(into, ".") : "the base branch."}`).join(" ");
  }
  /** What the "waiting on" chip says when pointed at. */
  const waitsTip = (i, p) => {
    const why = waitsWhy(i, p);
    return why ? `${WAITS_TIP}. ${why}` : WAITS_TIP;
  };
  const project = (id = F.project) => F.overview?.projects?.find((p) => p.id === id) || null;
  const firstLine = (t) => (t || "").split("\n").find((l) => l.trim())?.trim() || "";
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const fmtTokens = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(n || 0));
  const tokenCount = (t) => (t && typeof t === "object" ? (t.input_tokens || 0) + (t.output_tokens || 0) : t || 0);
  /** Dollars for a token count, when the project has prices set; otherwise "". */
  function costOf(t, p) {
    if (!p || !(p.price_in || p.price_out) || !t || typeof t !== "object") return "";
    const usd = ((t.input_tokens || 0) * p.price_in + (t.output_tokens || 0) * p.price_out) / 1e6;
    return usd >= 100 ? `$${Math.round(usd)}` : usd >= 0.995 ? `$${usd.toFixed(2)}` : `$${usd.toFixed(usd < 0.1 ? 3 : 2)}`;
  }
  const fmtBytes = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB` : n >= 1e3 ? `${Math.round(n / 1e3)} KB` : `${n} B`);

  /** Set innerHTML only when it changed, so polling doesn't reset scroll or hover. */
  function paint(el, html, key) {
    if (F.sig[key] === html) return false;
    F.sig[key] = html;
    el.innerHTML = html;
    return true;
  }

  /** Which step of the pipeline an item is on: -1 before it starts. */
  function stepIndex(item) {
    const steps = item.kind === "prd" ? PRD_STEPS : TASK_STEPS;
    const phase = item.phase === "fixing" ? "verifying" : item.phase;
    return steps.findIndex(([k]) => k === phase);
  }

  function slotsHtml(p) {
    const pips = Array.from({ length: Math.min(p.max_agents, 12) }, (_, i) => `<i class="${i < p.busy ? "on" : ""}"></i>`).join("");
    return `<span class="slots" title="${p.busy} of ${p.max_agents} agent slots in use"><span class="pips">${pips}</span>${p.busy}/${p.max_agents} agents</span>`;
  }

  /** Run one of the factory's actions under a key. While it runs the key is in F.busy: a second click is
   *  ignored, and every button drawn for the key by actionBtn() is disabled and says so. The buttons are
   *  drawn again when it starts and when it ends, whether it worked or failed. */
  async function act(key, fn) {
    if (F.busy.has(key)) return;
    const held = keyboardAt();
    F.busy.add(key);
    redrawAction(key, held);
    try { return await fn(); } catch { /* call() already showed it */ } finally { F.busy.delete(key); redrawAction(key, held); }
  }

  /** The button (or, with `tag`, another element) that starts the action act() runs under `key`. Its state is
   *  read from F.busy every time it is drawn, never kept on the element, so it survives the view being painted
   *  again and a panel being closed and reopened. Busy, it is disabled and shows a spinner with `busy`, a short
   *  word for what is happening, in place of `html`; `off` disables it as it is (something else is under way).
   *  A control that stands for more than one action takes a list of keys, and is busy while any of them is.
   *  `attrs` holds what routes its click, and stays while it is busy: an element that can't be disabled (the
   *  pill on a backlog card) still hands its click to the action, where act() ignores it. */
  function actionBtn(key, { cls, html, busy = "", attrs = "", off = false, tag = "button" }) {
    const keys = [].concat(key);
    const on = keys.some((k) => F.busy.has(k));
    const disabled = !on && !off ? "" : tag === "button" ? " disabled" : ' aria-disabled="true"';
    return `<${tag} class="${cls}" ${attrs} data-act="${esc(keys.join(" "))}"${on ? ' aria-busy="true"' : ""}${disabled}>${on ? `<span class="spinner"></span>${busy}` : html}</${tag}>`;
  }

  // Where action buttons are drawn, and what paints each again. A project form is never painted again for its
  // button, only the button is: renderColumns() leaves the Configuration tab alone, and redrawSubmit() does the rest.
  const ACTION_VIEWS = [
    ["#f-offline", () => renderOffline()],
    ["#f-tabs", () => renderHeader()],
    ["#f-body", () => renderColumns()],
    ["#f-drawer", () => (F.backlogItem ? renderBacklogDrawer() : renderDrawer())],
    ["#f-review-foot", () => renderReviewFoot()],
    ["#f-settings-form", () => redrawSubmit($("#f-settings-form"))],   // in the page only while the Configuration tab is
    ["#f-project-form", () => redrawSubmit($("#f-project-form"))],
  ];

  /** An action started or ended: paint again whatever is showing a button of its. Only that: a view without
   *  one is left alone. `held` (keyboardAt) is where the keyboard was when the action started; a repaint
   *  replaces that element, so the keyboard goes back to it when it has ended up nowhere. */
  function redrawAction(key, held) {
    const shown = `[data-act~="${CSS.escape(key)}"]`;
    for (const [view, draw] of ACTION_VIEWS) if ($(`${view} ${shown}`)) draw();
    if (!held || (document.activeElement && document.activeElement !== document.body)) return;
    const el = $(held);
    if (el && !$$(".modal").some((m) => !m.hidden && !m.contains(el))) el.focus({ preventScroll: true });
  }

  /** How to find the element the keyboard is on again once a repaint has replaced it: by its tag and its data attributes. */
  function keyboardAt() {
    const el = document.activeElement?.closest?.("#view-factory, #f-review-modal, #f-project-modal") && document.activeElement;
    const data = el ? [...el.attributes].filter((a) => a.name.startsWith("data-")) : [];
    return data.length ? el.tagName.toLowerCase() + data.map((a) => `[${a.name}="${CSS.escape(a.value)}"]`).join("") : null;
  }

  // ---------------------------------------------------------------- loading
  async function loadOverview() {
    let overview;
    try { overview = await api().factory_overview(); } catch (e) { overview = { connected: false, error: errMsg(e), projects: [], working: [] }; }
    F.overview = overview;
    announceNeeds(overview);
    if (F.project && !project()) { F.project = null; F.board = null; closeDrawer(); }
    renderSidebar();
    renderShell();
  }

  async function loadBoard() {
    if (!F.project) return;
    const id = F.project;
    let board;
    try { board = await api().factory_board(id); } catch { return; }
    if (F.project !== id) return;
    noticeTransitions(id, board.items);
    F.board = board;
    renderColumns();
  }

  async function loadDone() {
    if (!F.project) return;
    const id = F.project;
    let done;
    try { done = await api().factory_done(id); } catch { return; }
    if (F.project !== id) return;
    F.done = done;
    if (F.tab === "all") renderAll();
  }

  async function loadActivity() {
    if (!F.project) return;
    const id = F.project;
    try { F.activity = await api().factory_activity(id); } catch { return; }
    if (F.project === id && F.tab === "activity") renderActivity();
  }

  async function loadBacklog(force = false) {
    if (!F.project) return;
    const id = F.project;
    // The column loads the newest issues the tracker lists; the Backlog's "See all" view asks for every one.
    const whole = seeingAll("backlog");
    let backlog = null;
    try { backlog = await api().factory_backlog(id, force, whole); } catch { /* keep showing what we had */ }
    if (F.project !== id || whole !== seeingAll("backlog")) return;   // answered for a view that has been left
    F.backlogSettled = true;
    if (!backlog && F.backlog) return;
    F.backlog = backlog;
    F.backlogWhole = !!backlog && whole;
    renderColumns();
    if (F.backlogItem) renderBacklogDrawer();
  }

  /** Is the "See all" view open (on this column)? */
  function seeingAll(key) {
    return F.tab === "all" && (!key || F.all === key);
  }

  /** Reload what the open "See all" view lists. Only Done and the Backlog are cut short on the
   *  board; every other column's items all come with it. */
  function loadAll(force = false) {
    if (F.all === "done") return loadDone();
    if (F.all === "backlog") return loadBacklog(force);
    return loadBoard();
  }

  /** A macOS notification when something new starts waiting for the person. */
  function announceNeeds(o) {
    if (!o?.connected) return;
    const keys = new Set((o.needs || []).map((n) => `${n.project}#${n.item_id}#${n.kind}`));
    if (F.needSeen) {
      for (const n of o.needs) {
        if (F.needSeen.has(`${n.project}#${n.item_id}#${n.kind}`)) continue;
        try { api().notify(`${n.project} ${ref(n.item_id)} needs you`, `${n.title ? `${n.title}: ` : ""}${n.text}`, { project: n.project, item_id: n.item_id }); } catch { /* optional */ }
      }
    }
    F.needSeen = keys;
  }

  async function loadLive() {
    const i = F.detail;
    if (!F.item || !i || !["CLAIMED", "RUNNING"].includes(i.status)) { F.live = null; return; }
    const key = `${F.itemProject}#${F.item}`;
    let live;
    try { live = await api().factory_live(F.itemProject, F.item); } catch { return; }
    if (key !== `${F.itemProject}#${F.item}`) return;
    F.live = { key, ...live };
    renderDrawer();
  }

  async function loadItem() {
    if (!F.item) return;
    const [pid, id] = [F.itemProject, F.item];
    let detail;
    try { detail = await api().factory_item(pid, id); } catch (e) {
      if (!F.detail) { toast(errMsg(e), "error"); closeDrawer(); }
      return;
    }
    if (F.item !== id || F.itemProject !== pid) return;
    F.detail = detail;
    renderDrawer();
    loadLive();
  }

  /** Say so when a pull request opens or an item fails while you're watching. */
  function noticeTransitions(pid, items) {
    const before = F.seen[pid];
    const now = Object.fromEntries(items.map((i) => [i.item_id, i.status]));
    F.seen[pid] = now;
    if (!before) return;
    for (const item of items) {
      const was = before[item.item_id];
      if (!was || was === item.status) continue;
      if (item.status === "IN_REVIEW") { toast(item.awaiting_approval ? `${ref(item.item_id)} ${item.title || ""} is ready for you to review` : `Pull request opened for ${ref(item.item_id)} ${item.title || ""}`, "success"); world?.celebrate(); }
      else if (item.status === "FAILED") toast(`${ref(item.item_id)} failed and needs a person`, "error");
      else if (item.status === "DONE") toast(`${ref(item.item_id)} merged`, "success");
      else if (item.status === "PLANNED") toast(`${ref(item.item_id)} planned into ${plural(item.plan_issues.length, "sub-task")}`, "success");
      else if (item.status === "RUNNING" || item.status === "CLAIMED") world?.ping();
    }
  }

  async function refresh() {
    await loadOverview();
    if (!F.overview?.connected) return;
    await runMergeQueue();
    const jobs = [];
    if (F.project && F.tab === "board") jobs.push(loadBoard(), loadBacklog());
    if (F.project && F.tab === "all") jobs.push(loadAll());
    if (F.project && F.tab === "activity") jobs.push(loadActivity());
    if (F.item) jobs.push(loadItem());
    await Promise.all(jobs);
  }

  // ---------------------------------------------------------------- merge all
  const QUEUE_MS = 15000;
  const mergeable = (i) => i.status === "IN_REVIEW" && i.pr_number && !i.automerge;

  /** While "Merge all" has pull requests queued, give the queue a pass every so often: it merges
   *  the ones an agent has finished resolving. The scheduler does the same when the app is closed. */
  async function runMergeQueue() {
    const pid = F.project;
    if (!pid || !F.board?.items.some((i) => i.automerge) || Date.now() - F.queueAt < QUEUE_MS) return;
    F.queueAt = Date.now();
    let r;
    try { r = await api().factory_merge_queue(pid); } catch { return; }
    for (const id of r.stopped) toast(`${ref(id)} couldn't be merged automatically and needs you`, "error");
  }

  async function mergeAll() {
    const pid = F.project;
    const n = (F.board?.items || []).filter(mergeable).length;
    if (!pid || !n) return;
    const ok = await confirmDialog({
      title: `Merge ${plural(n, "pull request")}?`,
      body: "They are squash-merged one after another, oldest first. One that conflicts with what merged before it goes back to an agent to resolve, then merges on its own once the fix is ready.",
      ok: "Merge all", no: "Not now" });
    if (!ok) return;
    let r;
    const repaint = () => { if (F.project === pid && F.tab === "board") renderBoard(); };
    F.mergingAll = true;
    repaint();
    try { r = await call("factory_merge_all", pid, "squash"); } catch { return; } finally { F.mergingAll = false; repaint(); }
    F.queueAt = Date.now();
    const bits = [];
    if (r.merged.length) bits.push(`${r.merged.length} merged`);
    if (r.fixing.length) bits.push(`${r.fixing.length} sent to an agent to resolve conflicts`);
    if (r.waiting.length) bits.push(`${r.waiting.length} waiting on GitHub`);
    if (r.stopped.length) bits.push(`${r.stopped.length} need${r.stopped.length === 1 ? "s" : ""} you`);
    toast(bits.join(", ") || "Nothing to merge", r.stopped.length ? "error" : "success");
    await refresh();
  }

  async function stopMergeAll() {
    const pid = F.project;
    await act(`stop-merge:${pid}`, async () => {
      await call("factory_stop_merge_all", pid);
      toast("Stopped. Nothing else will merge on its own.");
      await refresh();
    });
  }

  function startPolling() {
    stopPolling();
    F.timer = setInterval(poll, POLL_MS);
  }
  function stopPolling() { clearInterval(F.timer); F.timer = null; }

  /** One tick of the timer: refresh, unless the refresh the timer started before is still out. With AWS not
   *  answering, each one waits for the backend to give up, and a new one every tick would pile up behind it.
   *  One that is still out after POLL_STUCK_MS is not waited for any longer, so polling never stops for good.
   *  Only the timer holds back: a refresh() from a button or after an action runs at once, whatever is out. */
  function poll() {
    if (!F.active || document.hidden) return;
    if (F.polling && Date.now() - F.polling.at < POLL_STUCK_MS) return;
    const mine = F.polling = { at: Date.now() };
    refresh().finally(() => { if (F.polling === mine) F.polling = null; });
  }

  // ---------------------------------------------------------------- sidebar
  function renderSidebar() {
    const o = F.overview;
    const el = $("#f-project-list");
    if (!o?.connected) { paint(el, `<div class="empty-list">Not connected</div>`, "side"); return; }
    if (!o.projects.length) { paint(el, `<div class="empty-list">No projects yet.<br><button class="meta-link" data-connect>Connect one</button> to start.</div>`, "side"); return; }
    const queued = (p) => p.counts.READY;
    const sub = (p) => {
      const bits = [repoShort(p.repo_url)];
      if (queued(p)) bits.push(`${queued(p)} queued`);
      if (p.counts.IN_REVIEW) bits.push(`${p.counts.IN_REVIEW} in review`);
      return bits.map(esc).join(" · ") + (p.counts.FAILED ? ` · <span class="pr" style="color:var(--red)">${p.counts.FAILED} failed</span>` : "");
    };
    const row = (p) => `
      <button class="session-item${p.id === F.project ? " active" : ""}" data-project="${esc(p.id)}" title="${esc(p.id)} · ${esc(repoShort(p.repo_url))}">
        <span class="initial" aria-hidden="true">${esc(p.id.slice(0, 2))}</span>
        <span class="dot ${p.paused || o.paused ? "paused" : p.busy ? "running" : "idle"}"></span>
        <span class="title">${esc(p.id)}</span>
        <span class="time slots">${p.busy}/${p.max_agents}</span>
        <span class="sub">${sub(p)}</span>
      </button>`;
    const total = o.working.length;
    // Home sits above the projects, like an inbox: what needs you across all of them.
    paint(el, `
      <button class="session-item${F.project ? "" : " active"}" data-project="" title="Home: what needs you, across all projects">
        <span class="initial" aria-hidden="true"><svg viewBox="0 0 16 16"><path d="M2.5 7.2 8 2.6l5.5 4.6v5.3a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1z" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/></svg></span>
        <span class="dot ${o.paused ? "paused" : total ? "running" : "idle"}"></span>
        <span class="title">Home</span>
        <span class="time">${o.needs.length ? `<b class="need-count" title="${plural(o.needs.length, "item")} waiting for you">${o.needs.length}</b>` : ""}</span>
        <span class="sub">${o.needs.length ? `${o.needs.length} need${o.needs.length === 1 ? "s" : ""} you` : o.paused ? "Factory paused" : total ? `${plural(total, "agent")} working` : "Nothing needs you"}</span>
      </button>
      <div class="group-label side-group"><span>Projects</span><button class="side-add" data-connect title="Connect a project" aria-label="Connect a project">${IC.plus}</button></div>${o.projects.map(row).join("")}`, "side");
  }

  // ---------------------------------------------------------------- shell
  function renderShell() {
    const o = F.overview;
    const offline = !o?.connected;
    const empty = !offline && !o.projects.length;
    $("#f-loading").hidden = true;
    $("#f-offline").hidden = !offline;
    $("#f-onboard").hidden = !empty;
    $("#f-main").hidden = offline || empty;
    if (offline) return void renderOffline();
    if (empty) return;
    renderHeader();
    if (!F.project) renderOverview();
  }

  /** The screen that says the factory isn't reachable: why, and its "Try again". Both are read from F each
   *  time, so the periodic refresh painting the screen again while a retry is under way leaves it checking. */
  function renderOffline() {
    $("#f-offline-msg").textContent = F.busy.has("reload") ? "Checking…" : F.overview?.error || "Checking…";
    paint($("#f-offline-retry"), actionBtn("reload", { cls: "btn btn-secondary", attrs: 'data-f="reload"', html: "Try again", busy: "Checking…" }), "offline");
  }

  /** "Try again": ask the factory once more, and say so on the button from the click until the answer is in,
   *  for RETRY_MIN_MS at the least. An answer that hasn't come after RETRY_TIMEOUT_MS is no longer waited
   *  for: the button can be pressed again and the screen says why. loadOverview() still applies that answer
   *  if it comes. */
  function retryConnection() {
    return act("reload", async () => {
      const shown = new Promise((resolve) => setTimeout(resolve, RETRY_MIN_MS));
      let timer;
      const gaveUp = new Promise((resolve) => { timer = setTimeout(resolve, RETRY_TIMEOUT_MS, true); });
      const late = await Promise.race([refresh().catch(() => false), gaveUp]);
      clearTimeout(timer);
      if (late === true && !F.overview?.connected) {
        F.overview = { projects: [], working: [], ...F.overview, connected: false,
                       error: `The factory still couldn’t be reached after ${RETRY_TIMEOUT_MS / 1000} seconds. Check your internet connection, then try again.` };
      }
      await shown;
    });
  }

  /** This month's spend for the header: tokens, dollars when prices are set, and the cap. */
  function usageHtml(p) {
    const u = p.usage;
    if (!u) return "";
    const spent = u.input_tokens + u.output_tokens;
    const limit = p.monthly_token_budget ?? null;      // null: this project has no monthly limit
    if (!spent && limit === null) return "";
    const cost = costOf(u, p);
    const cap = limit === null ? "" : ` of ${fmtTokens(limit)}`;
    const title = p.over_budget ? "The monthly token budget is spent, so queued work is waiting. Raise it or set it to no limit in the Configuration tab, or wait for next month."
      : `Tokens used by this project's agents in ${u.month} (UTC)${limit === null ? ". No monthly limit is set, so work never waits because of tokens used" : ""}`;
    return `<span class="meta-sep">·</span><span class="${p.over_budget ? "tag-chip over" : ""}" title="${title}">${p.over_budget ? "Budget reached: " : ""}${fmtTokens(spent)}${cap} tokens this month${limit === null ? " (no limit)" : ""}${cost ? ` · ≈ ${cost}` : ""}</span>`;
  }

  function renderHeader() {
    const o = F.overview;
    const p = project();
    const sync = actionBtn("sync", { cls: "btn btn-secondary btn-sm btn-icon", attrs: 'data-f="sync" aria-label="Sync now" title="Sync now: check the tracker and start agents now instead of waiting for the next minute"', html: IC.sync });
    // Pause keeps its words while the row has room for them; fitTabs() leaves only the icon when it doesn't.
    const pause = (action, on, label, title) => actionBtn("pause", {
      cls: "btn btn-secondary btn-sm f-pause", attrs: `data-f="${action}" aria-label="${label}" title="${title}"`,
      html: `${on ? IC.play : IC.pause}<span class="lbl">${label}</span>`, busy: `<span class="lbl">${on ? "Resuming…" : "Pausing…"}</span>`,
    });
    const bar = (html) => { if (paint($("#f-tabs"), html, "tabs")) fitTabs(); };
    if (!p) {
      $("#f-title").textContent = o.needs.length ? `${o.needs.length} ${o.needs.length === 1 ? "thing needs" : "things need"} you` : "Nothing needs you";
      paint($("#f-meta"), `
        <span class="status-pill ${o.paused ? "paused" : o.working.length ? "running" : "idle"}"><span class="dot"></span>${o.paused ? "Paused" : o.working.length ? "Working" : "Idle"}</span>
        <span>${plural(o.projects.length, "project")}</span><span class="meta-sep">·</span>
        <span>${plural(o.working.length, "agent")} at work</span><span class="meta-sep">·</span>
        <button class="meta-link" data-f="dashboard">CloudWatch dashboard</button>`, "meta");
      bar(`
        <span class="spacer"></span>
        <div class="f-actions">
          ${sync}
          ${pause("pause-all", o.paused, o.paused ? "Resume factory" : "Pause factory", o.paused ? "Let agents start again on every project" : "Stop new agents starting on every project. Ones already working finish.")}
        </div>`);
      return;
    }
    const paused = p.paused || o.paused;
    $("#f-title").textContent = p.id;
    paint($("#f-meta"), `
      <span class="status-pill ${paused ? "paused" : p.busy ? "running" : "idle"}" title="${paused ? "Agents already working will finish; no new ones start." : p.busy ? "" : "Agents start within a minute of an issue being queued."}"><span class="dot"></span>${o.paused ? "Factory paused" : p.paused ? "Paused" : p.busy ? "Working" : "Idle"}</span>
      <button class="meta-link" data-f="open-repo">${esc(repoShort(p.repo_url))}</button>
      <span class="meta-sep">·</span>
      <span class="tag-chip">${esc(TRACKER_LABEL[p.tracker_type] || p.tracker_type)} · label “${esc(p.trigger_label)}”</span>
      <span class="meta-sep">·</span>${slotsHtml(p)}${usageHtml(p)}`, "meta");
    const TABS = [["board", "Board"], ["assistant", "Assistant"], ["activity", "Activity"], ["settings", "Configuration"]];
    const current = F.tab === "all" ? "board" : F.tab;   // a column's "See all" view belongs to the board
    const tab = ([key, label], n) => `<button role="tab" class="tab" data-ftab="${key}" aria-selected="${key === current}">${label} <kbd>⌘${n + 1}</kbd></button>`;
    // What the pills collapse into when the row is too narrow for them (fitTabs): the current tab's name, and a menu of all four.
    const name = TABS.find(([key]) => key === current)?.[1] || "Board";
    const choice = ([key, label], n) => `<button role="menuitemradio" aria-checked="${key === current}" data-ftab="${key}">${label}<kbd>⌘${n + 1}</kbd></button>`;
    bar(`
      ${TABS.map(tab).join("")}
      <div class="menu-wrap f-tabpick">
        <button class="tab f-tabpick-btn" data-tab-menu aria-haspopup="menu" aria-expanded="${!!F.tabMenu}" aria-label="${name}: switch tab" title="Switch tab"><span class="lbl">${name}</span>${ICONS.chev}</button>
        <div class="menu" role="menu" aria-label="Tabs"${F.tabMenu ? "" : " hidden"}>${TABS.map(choice).join("")}</div>
      </div>
      <span class="spacer"></span>
      <div class="f-actions">
        ${sync}
        ${pause("pause-project", p.paused, p.paused ? "Resume" : "Pause", p.paused ? "Let agents start on this project again" : "Stop new agents starting on this project. Ones already working finish.")}
      </div>`);
  }

  /** Keep the tab bar on one row at whatever width the main panel has. Tries the row in full (0),
   *  then with Pause as an icon (1), then with the tabs folded into one menu (2), and leaves the
   *  first that fits in data-fit for styles.css. What fits depends only on the row's contents and
   *  the width, never on the level it was at, so it cannot flip back and forth at a threshold. */
  function fitTabs() {
    const bar = $("#f-tabs"), actions = $(".f-actions", bar);
    if (!actions || !bar.clientWidth) return;   // nothing painted yet, or the panel is hidden
    const room = bar.getBoundingClientRect().right - (parseFloat(getComputedStyle(bar).paddingRight) || 0);
    let fit = 0;
    for (; fit < 2; fit++) {
      bar.dataset.fit = fit;
      if (actions.getBoundingClientRect().right <= room + 0.5) break;   // nothing in the row shrinks but the spacer, so this is "it all fits"
    }
    bar.dataset.fit = fit;
    if (fit < 2) closeTabMenu();   // the pills are back: an open menu has nothing to hang from
  }

  /** Open or close the list of tabs under the collapsed control, and put the keyboard where it is. */
  function toggleTabMenu() {
    if (closeTabMenu()) return;
    F.tabMenu = true;
    renderHeader();
    $('.f-tabpick [aria-checked="true"]', $("#f-tabs"))?.focus();
  }

  function closeTabMenu() {
    if (!F.tabMenu) return false;
    const held = !!document.activeElement?.closest?.(".f-tabpick");   // the keyboard was in the menu: hand it back to the control
    F.tabMenu = false;
    renderHeader();
    if (held) $(".f-tabpick-btn", $("#f-tabs"))?.focus();
    return true;
  }

  // ---------------------------------------------------------------- overview
  function renderOverview() {
    const o = F.overview;
    const stat = (n, label, cls = "") => `<div class="f-stat ${n ? cls : ""}"><b>${n}</b><span>${label}</span></div>`;
    const card = (p) => `
      <button class="f-project" data-project="${esc(p.id)}">
        <div class="f-project-head">
          <span class="dot ${p.paused || o.paused ? "paused" : p.busy ? "running" : "idle"}"></span>
          <strong>${esc(p.id)}</strong><span class="spacer"></span>${slotsHtml(p)}
        </div>
        <div class="f-project-repo">${esc(repoShort(p.repo_url))} · ${esc(TRACKER_LABEL[p.tracker_type] || p.tracker_type)}${p.paused ? " · paused" : ""}</div>
        <div class="f-stats">
          ${stat(p.counts.READY, "Queued")}
          ${stat(p.counts.CLAIMED + p.counts.RUNNING, "Working", "hot")}
          ${stat(p.counts.IN_REVIEW, "Review")}
          ${stat(p.counts.FAILED, "Failed", "bad")}
        </div>
      </button>`;
    const work = (i) => `
      <button class="f-work-row" data-item="${esc(i.item_id)}" data-project="${esc(i.project)}">
        <span class="tag-chip">${esc(i.project)}</span>
        <span class="f-id">${esc(ref(i.item_id))}</span>
        <span class="t">${esc(i.title || "")}</span>
        <span class="p">${esc(PHASE_LABEL[i.phase] || (i.status === "CLAIMED" ? "Starting sandbox" : i.phase || ""))}</span>
        <span class="a">${timeAgo(i.claimed_at)}</span>
      </button>`;
    const NEED = { approve: ["todo", IC.eye, "Review"], review: ["todo", ICONS.pr, "Review"], plan: ["todo", ICONS.check, "Approve"], failed: ["bad", IC.close, "Look"], conflict: ["warn", ICONS.pr, "Look"] };
    const need = (n) => `
      <button class="f-need-row" data-item="${esc(n.item_id)}" data-project="${esc(n.project)}" data-need="${n.kind}">
        <span class="ev-icon ${NEED[n.kind][0]}">${NEED[n.kind][1]}</span>
        <span class="tag-chip">${esc(n.project)}</span>
        <span class="f-id">${esc(ref(n.item_id))}</span>
        <span class="t"><b>${esc(n.title || "(untitled)")}</b><small>${esc(firstLine(n.text))}</small></span>
        <span class="a">${timeAgo(n.at)}</span>
        <span class="go">${NEED[n.kind][2]}</span>
      </button>`;
    paint($("#f-body"), `
      <div class="f-overview">
        <section>
          <h3 class="f-section-title">Needs you</h3>
          ${o.needs.length ? `<div class="f-work">${o.needs.map(need).join("")}</div>`
            : '<div class="f-quiet">Nothing is waiting for you. Finished work, plans to approve and failures show up here, across every project.</div>'}
        </section>
        <section>
          <h3 class="f-section-title">Projects</h3>
          <div class="f-projects">${o.projects.map(card).join("")}</div>
        </section>
        <section>
          <h3 class="f-section-title">Agents at work</h3>
          ${o.working.length ? `<div class="f-work">${o.working.map(work).join("")}</div>`
            : `<div class="f-quiet">${o.paused ? "The factory is paused, so no new agents start." : "No agents are working right now. They start within a minute of an issue getting its label."}</div>`}
        </section>
      </div>`, "body");
  }

  // ---------------------------------------------------------------- board
  /** The branch an item is worked against when that is not its project's base branch (a `base:<branch>` label), else "". */
  const targetOf = (i, p) => (i.target_branch && i.target_branch !== p?.base_branch ? i.target_branch : "");
  /** What the chip naming an item's target branch says when pointed at. */
  const targetTip = (i, branch) => `${i.kind === "prd" ? "Its sub-tasks’ pull requests go" : "Its pull request goes"} into ${esc(branch)}`;

  function cardHtml(i, fresh) {
    const working = i.status === "CLAIMED" || i.status === "RUNNING";
    const chips = [];
    const text = (label) => `<span class="f-chip-text">${label}</span>`;   // the part of a chip that is cut short, with an ellipsis, in a narrow column
    const target = targetOf(i, project());
    if (working) {
      chips.push(`<span class="f-chip live"><span class="dot running"></span>${text(esc(PHASE_LABEL[i.phase] || "Starting sandbox"))}</span>`);
      if (i.attempts > 1) chips.push(`<span class="f-chip warn">${text(`attempt ${i.attempts}`)}</span>`);
    }
    if (i.status === "READY") {
      if (i.target_error) chips.push(`<span class="f-chip warn" title="${esc(i.target_error)}">${text("bad target label")}</span>`);
      if (i.blocked_by.length) chips.push(`<span class="f-chip warn" title="${waitsTip(i, project())}">${IC.lock}${text(`waiting on ${waitsOn(i)}`)}</span>`);
      else if (i.rework_count && !i.conflicted) chips.push(`<span class="f-chip">${text(`rework ${i.rework_count}`)}</span>`);
      else if (i.attempts) chips.push(`<span class="f-chip warn">${text("retrying")}</span>`);
    }
    if (i.pr_number && i.status !== "READY") chips.push(`<span class="f-chip pr">${ICONS.pr}${text(`PR #${i.pr_number}`)}</span>`);
    if (i.awaiting_approval) chips.push(`<span class="f-chip todo" title="Read the diff, then open the pull request">${IC.eye}${text("review the diff")}</span>`);
    if (i.conflicted) chips.push(`<span class="f-chip warn" title="Its pull request no longer merges cleanly">${text(working || i.status === "READY" ? "resolving conflict" : "merge conflict")}</span>`);
    if (i.automerge) chips.push(`<span class="f-chip live" title="This merges on its own as soon as it can">${ICONS.pr}${text(i.status === "IN_REVIEW" ? "merging" : "merges when resolved")}</span>`);
    if (i.status === "IN_REVIEW" && i.rework_exhausted) chips.push(`<span class="f-chip warn">${text("rework limit reached")}</span>`);
    if (i.status === "PLANNED") chips.push(`<span class="f-chip">${text(plural(i.plan_issues.length, "sub-task"))}</span>`);
    if (i.status === "CANCELLED") chips.push(`<span class="f-chip">${text("cancelled")}</span>`);
    if (i.status === "DONE") chips.push(`<span class="f-chip ok">${ICONS.check}${text(i.kind === "prd" ? "sub-tasks finished" : "merged")}</span>`);
    if (target) chips.push(`<span class="f-chip target" title="${targetTip(i, target)}">${text(`→ ${esc(target)}`)}</span>`);
    let pipe = "";
    if (working) {
      const steps = i.kind === "prd" ? PRD_STEPS : TASK_STEPS;
      const at = stepIndex(i);
      pipe = `<div class="f-pipe">${steps.map((_, n) => `<i class="${n < at ? "done" : n === at ? "now" : ""}"></i>`).join("")}</div>`;
    }
    const when = working ? i.claimed_at : i.updated_at || i.created_at;
    return `
      <button class="f-card${i.item_id === F.item ? " active" : ""}${i.status === "CANCELLED" ? " dim" : ""}${fresh ? " enter" : ""}" data-item="${esc(i.item_id)}">
        <div class="f-card-top"><span class="f-id">${esc(ref(i.item_id))}</span>${i.kind === "prd" ? '<span class="f-kind">PRD</span>' : ""}<span class="f-age">${timeAgo(when)}</span></div>
        <div class="f-card-title">${esc(i.title || "(untitled)")}</div>
        ${i.status === "FAILED" && i.error ? `<div class="f-card-err">${esc(firstLine(i.error))}</div>` : ""}
        ${chips.length ? `<div class="f-card-foot">${chips.join("")}</div>` : ""}
        ${pipe}
      </button>`;
  }

  /** The In review column's action: merge everything, or (once that is under way) stop. */
  function mergeAllHtml(items) {
    if (F.mergingAll) return `<button class="btn btn-secondary btn-sm col-act" disabled><span class="spinner"></span>Merging…</button>`;
    const queued = items.filter((i) => i.automerge).length;
    if (queued) return actionBtn(`stop-merge:${F.project}`, { cls: "btn btn-ghost btn-sm col-act", attrs: `data-stop-merge-all title="${plural(queued, "pull request")} will merge as soon as ${queued === 1 ? "it" : "they"} can"`, html: "Stop merging", busy: "Stopping…" });
    const n = items.filter(mergeable).length;
    return n > 1 ? `<button class="btn btn-secondary btn-sm col-act" data-merge-all title="Merge all ${n} pull requests; conflicts are resolved by an agent">Merge all</button>` : "";
  }

  /** Repaint the board, or the "See all" view of one of its columns, whichever is showing. */
  function renderColumns() {
    if (F.tab === "board") renderBoard();
    else if (F.tab === "all") renderAll();
  }

  /** The items the board has for a column, in the column's order. */
  function columnItems(c) {
    const p = project();
    const order = { CLAIMED: 0, RUNNING: 0 };
    // A cancelled item whose issue is back in the Backlog column is shown there, not twice.
    const inBacklog = new Set(F.backlog?.supported ? F.backlog.issues.map((i) => i.id) : []);
    const items = F.board.items.filter((i) => c.statuses.includes(i.status) && !(i.status === "CANCELLED" && (inBacklog.has(i.item_id) || p.has_backlog)));
    if (c.key === "queued") items.sort((x, y) => (x.blocked_by.length - y.blocked_by.length) || (x.priority ?? 5) - (y.priority ?? 5) || (x.created_at || 0) - (y.created_at || 0));
    else if (c.key === "working") items.sort((x, y) => (order[x.status] - order[y.status]) || (x.claimed_at || 0) - (y.claimed_at || 0));
    else items.sort((x, y) => (y.updated_at || 0) - (x.updated_at || 0));
    return items;
  }

  /** The button at the foot of every column that opens all of the column's items as a list. */
  function seeAllHtml(key, title, total = 0) {
    return `<button class="btn btn-ghost btn-sm col-more" data-see-all="${key}" title="Every item in ${title}, as a list">See all${total ? ` ${total}` : ""}</button>`;
  }

  function renderBoard() {
    const b = F.board;
    const shell = $("#f-body");
    if (!$("#f-board", shell)) {   // built once per visit, so typing in the box survives board refreshes
      shell.innerHTML = `
        <form class="f-describe" id="f-describe" autocomplete="off">
          <div class="f-describe-box"><textarea id="f-describe-input" rows="1" placeholder="${DESCRIBE_HINTS[0]}"></textarea></div>
          <div class="f-describe-acts">
            <button type="button" class="btn btn-ghost btn-sm" data-f="new-issue" title="Skip the draft and fill in the title and description yourself">Write it myself</button>
            <button type="submit" class="btn btn-primary btn-sm" id="f-describe-go" title="A model in your AWS account drafts the issue for you to check before it's filed">Draft issue <kbd>⌘N</kbd></button>
          </div>
        </form>
        <div id="f-board" class="f-board"></div>`;
      F.sig.body = "board-shell";
      delete F.sig.board;
      const input = $("#f-describe-input");
      input.value = F.describe[F.project] || "";
      input.addEventListener("input", () => { F.describe[F.project] = input.value; window.CA.autosize(input); });
      input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); describeTask(); } });
      $("#f-describe").addEventListener("submit", (e) => { e.preventDefault(); describeTask(); });
      $(".f-describe-box").addEventListener("mousedown", (e) => { if (e.target !== input) { e.preventDefault(); input.focus(); } });   // a click on the box's own padding lands in the text
      window.CA.autosize(input);
      fitBoard();
    }
    const body = $("#f-board");
    if (!b) { paint(body, `<div class="loading"><span class="spinner"></span>Loading the board…</div>`, "board"); return; }
    const known = F.boardKnown || new Set();
    const first = !F.boardKnown;
    // Every column the board has right now gets a toggle, whether it is switched off or not.
    const hidden = F.hiddenCols || new Set();
    const present = [];
    const backlog = backlogColumnHtml();
    if (backlog) present.push(["backlog", "Backlog"]);
    const cols = (hidden.has("backlog") ? "" : backlog) + COLUMNS.map((c) => {
      const items = columnItems(c);
      if (c.optional && !items.length) return "";
      present.push([c.key, c.title]);
      if (hidden.has(c.key)) return "";
      // The Done column holds only the newest few (factory_board caps it); the rest are behind "See all".
      const total = items.length + (c.key === "done" ? b.hidden_done || 0 : 0);
      return `
        <section class="col c-${c.key}">
          <div class="col-head"><span class="mark"></span>${c.title}<span class="n">${total}</span></div>${c.key === "review" ? mergeAllHtml(b.items) : ""}
          <div class="col-body">${items.map((i) => cardHtml(i, !first && !known.has(`${i.item_id}:${c.key}`))).join("") || `<div class="col-empty">${c.empty}</div>`}</div>${seeAllHtml(c.key, c.title, total)}
        </section>`;
    }).join("");
    // Keep each column's scroll position across a re-render.
    const scroll = $$(".col", body).map((c) => [c.className, $(".col-body", c).scrollTop]);
    const left = $(".board", body)?.scrollLeft || 0;
    const hint = ([key, title]) => `${hidden.has(key) ? "Show" : "Hide"} the ${title} column`;
    const toggles = present.map(([key, title]) => `<button class="col-toggle t-${key}" role="switch" aria-checked="${!hidden.has(key)}" data-col-toggle="${key}" title="${hint([key, title])}"><span class="mark"></span>${title}</button>`).join("");
    // What the switches collapse into when the row is too narrow for them (fitBoard): one control that says how many columns are off, and a menu of them all.
    const off = present.filter(([key]) => hidden.has(key)).length;
    const choice = ([key, title]) => `<button class="t-${key}" role="menuitemcheckbox" aria-checked="${!hidden.has(key)}" data-col-toggle="${key}" title="${hint([key, title])}"><span class="mark"></span>${title}${ICONS.check}</button>`;
    const pick = !present.length ? "" : `
      <div class="menu-wrap col-pick">
        <button class="col-toggle col-pick-btn" data-col-menu aria-haspopup="menu" aria-expanded="${!!F.colMenu}" title="Show or hide columns">Columns${off ? ` · ${off} hidden` : ""}${ICONS.chev}</button>
        <div class="menu" role="menu" aria-label="Columns shown on the board"${F.colMenu ? "" : " hidden"}>${present.map(choice).join("")}</div>
      </div>`;
    const none = '<div class="board-empty">Every column is hidden. Switch one back on above.</div>';
    const held = document.activeElement?.closest?.(".col-toggles [data-col-toggle]")?.dataset.colToggle;   // the keyboard is on a column's switch or menu entry
    if (paint(body, `<div class="col-toggles" role="group" aria-label="Columns shown on the board">${toggles}${pick}</div><div class="board">${cols || none}</div>`, "board")) {
      for (const [cls, top] of scroll) { const col = $$(".col", body).find((c) => c.className === cls); if (col) $(".col-body", col).scrollTop = top; }
      $(".board", body).scrollLeft = left;
      fitBoard();
      if (held) focusColumn(held);   // the repaint replaced what had the keyboard
    }
    F.boardKnown = new Set(b.items.map((i) => `${i.item_id}:${COLUMNS.find((c) => c.statuses.includes(i.status))?.key}`));
  }

  /** A column's switch, or its entry in the "Columns" menu, was clicked: hide the column or show it again, and remember that across launches. */
  function toggleColumn(key) {
    const hidden = F.hiddenCols || (F.hiddenCols = new Set());
    if (!hidden.delete(key)) hidden.add(key);
    renderBoard();   // an open "Columns" menu stays open, so several columns can be changed
    focusColumn(key);   // the board was repainted: keep the keyboard where it was
    api().save_ui_pref("hidden_columns", [...hidden]).catch(() => { /* not critical */ });
  }

  /** Put the keyboard on a column's control: its switch or its entry in the open "Columns" menu, whichever is showing. */
  function focusColumn(key) {
    const row = $(".col-toggles", $("#f-board"));
    if (!row) return;
    ($$(`[data-col-toggle="${key}"]`, row).find((el) => el.offsetParent) || $("[data-col-menu]", row))?.focus();
  }

  const DESCRIBE_TEXT_MIN = 180;   // px of text the "describe a task" box keeps beside the buttons before they drop below it
  // What the empty box says, longest first: it shows the first that fits on one line, so that it is no taller than a box with a word in it.
  const DESCRIBE_HINTS = ["Describe what you want built or fixed, in your own words…", "Describe what you want built or fixed…", "Describe what you want…"];

  /** Keep the top of the Board tab tidy at whatever width the main panel has, the way fitTabs() does
   *  for the tab bar: each part tries its layouts widest first and leaves the first that fits in
   *  data-fit for styles.css. What fits depends only on the contents and the width, never on the
   *  layout it was in, so nothing flips back and forth at a threshold.
   *  The "describe a task" box: the buttons beside the box (0), then without the ⌘N hint (1), then
   *  on a row of their own under the box (2), then that drawn tighter (3). The room for the text is
   *  measured without the scrollbar a long text brings, so what is typed never moves the buttons.
   *  Its placeholder is the longest of DESCRIBE_HINTS that the room has on one line.
   *  The column switches: all on one row (0), or folded into one "Columns" control with a menu (1). */
  function fitBoard() {
    const form = $("#f-describe");
    if (!form || !form.clientWidth) return;   // another tab is showing, or the panel is hidden
    const input = $("#f-describe-input"), acts = $(".f-describe-acts", form);
    const style = getComputedStyle(input);
    const textRoom = () => input.offsetWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
    let fit = 0;
    for (; fit < 3; fit++) {
      form.dataset.fit = fit;
      if (fit < 2 ? textRoom() >= DESCRIBE_TEXT_MIN : acts.offsetWidth <= form.clientWidth) break;
    }
    form.dataset.fit = fit;
    const pen = document.createElement("canvas").getContext("2d");
    pen.font = `${style.fontStyle} ${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
    const space = textRoom();
    input.placeholder = DESCRIBE_HINTS.find((text) => pen.measureText(text).width + 1 <= space) || DESCRIBE_HINTS[DESCRIBE_HINTS.length - 1];
    window.CA.autosize(input);   // the lines are as long as the box is wide

    const row = $(".col-toggles", $("#f-board"));
    const last = row && $$('.col-toggle[role="switch"]', row).pop();
    if (!last) return;
    row.dataset.fit = 0;
    const room = row.getBoundingClientRect().right - (parseFloat(getComputedStyle(row).paddingRight) || 0);
    const fits = last.getBoundingClientRect().right <= room + 0.5;   // the switches neither shrink nor wrap, so this is "they all fit"
    row.dataset.fit = fits ? 0 : 1;
    if (fits) closeColMenu();   // the switches are back: an open menu has nothing to hang from
  }

  /** Open or close the list of columns under the collapsed "Columns" control, and put the keyboard where it is. */
  function toggleColMenu() {
    if (closeColMenu()) return;
    F.colMenu = true;
    renderBoard();
    $(".col-pick .menu button", $("#f-board"))?.focus();
  }

  function closeColMenu() {
    if (!F.colMenu) return false;
    const held = !!document.activeElement?.closest?.(".col-pick");   // the keyboard was in the menu: hand it back to the control
    F.colMenu = false;
    if (F.tab !== "board") return true;   // the board, and the menu with it, is gone already
    renderBoard();
    if (held) $(".col-pick-btn", $("#f-board"))?.focus();
    return true;
  }

  // ---------------------------------------------------------------- see all
  /** What a "See all" row says about where its item stands: the card's chips, cut down to one. */
  function rowStateHtml(i) {
    if (i.status === "DONE") return `<span class="f-chip ok">${ICONS.check}merged</span>`;
    if (i.status === "CANCELLED") return '<span class="f-chip">cancelled</span>';
    if (i.status === "FAILED") return '<span class="f-chip bad">failed</span>';
    if (i.status === "PLANNED") return `<span class="f-chip">${plural(i.plan_issues.length, "sub-task")}</span>`;
    if (i.status === "CLAIMED" || i.status === "RUNNING") return `<span class="f-chip live"><span class="dot running"></span>${esc(PHASE_LABEL[i.phase] || "Starting sandbox")}</span>`;
    if (i.status === "READY" && i.target_error) return `<span class="f-chip warn" title="${esc(i.target_error)}">bad target label</span>`;
    if (i.status === "READY" && i.blocked_by.length) return `<span class="f-chip warn" title="${waitsTip(i, project())}">${IC.lock}waiting on ${waitsOn(i)}</span>`;
    if (i.awaiting_approval) return `<span class="f-chip todo" title="Read the diff, then open the pull request">${IC.eye}review the diff</span>`;
    if (i.conflicted) return `<span class="f-chip warn" title="Its pull request no longer merges cleanly">${i.status === "READY" ? "resolving conflict" : "merge conflict"}</span>`;
    return `<span class="f-chip">${esc((STATUS_LABEL[i.status] || i.status).toLowerCase())}</span>`;
  }

  /** Every item of one column as a list, in place of the board: what the column's "See all" opens.
   *  Done and the Backlog hold only the newest few on the board, so theirs are fetched whole; the
   *  board already carries every item of the other columns. */
  function renderAll() {
    const body = $("#f-body");
    const col = COLUMNS.find((c) => c.key === F.all);
    const backlog = F.all === "backlog";
    const p = project();
    let rows = null;   // null while what the view lists is still on its way
    let empty = col?.empty || "Nothing here right now.";
    if (backlog) {
      const b = F.backlogWhole ? F.backlog : null;
      if (b) {
        rows = b.issues.map((i) => `
          <button class="f-all-row backlog${i.id === F.backlogItem ? " active" : ""}" data-backlog-card="${esc(i.id)}">
            <span class="f-id">${esc(ref(i.id))}</span>
            <span class="t">${esc(i.title || "(untitled)")}</span>
            <span class="pr">${i.prd ? '<span class="f-kind">PRD</span>' : ""}</span>
            <span class="st">${handPillHtml(i)}</span>
          </button>`);
        empty = b.error ? `Couldn't read the tracker: ${esc(b.error)}` : `No open issues are waiting to be handed to the agents${p ? ` (ones without the “${esc(p.trigger_label)}” label)` : ""}.`;
      }
    } else {
      const items = !col ? [] : col.key === "done" ? F.done : F.board && columnItems(col);
      if (items) {
        rows = items.map((i) => `
          <button class="f-all-row${i.item_id === F.item ? " active" : ""}" data-item="${esc(i.item_id)}">
            <span class="f-id">${esc(ref(i.item_id))}</span>
            <span class="t">${esc(i.title || "(untitled)")}</span>
            <span class="pr">${i.pr_number ? `<span class="f-chip pr">${ICONS.pr}PR #${i.pr_number}</span>` : ""}</span>
            <span class="st">${rowStateHtml(i)}</span>
            <span class="a" title="${i.updated_at ? esc(new Date(i.updated_at * 1000).toLocaleString()) : ""}">${timeAgo(i.status === "CLAIMED" || i.status === "RUNNING" ? i.claimed_at : i.updated_at || i.created_at)}</span>
          </button>`);
      }
    }
    const head = `
      <div class="f-all-head">
        <button class="btn btn-icon f-all-back" data-ftab="board" title="Back to board" aria-label="Back to board">${IC.back}</button>
        <h3>${backlog ? "Backlog" : esc(col?.title || "")}</h3>${rows ? `<span class="n">${rows.length}</span>` : ""}
      </div>`;
    if (!rows) { paint(body, `<div class="f-all">${head}<div class="loading"><span class="spinner"></span>Loading every item…</div></div>`, "body"); return; }
    const top = $(".f-all-list", body)?.scrollTop || 0;   // keep the place in the list across a refresh
    if (paint(body, `<div class="f-all">${head}<div class="f-all-list"><div class="f-all-rows">${rows.join("") || `<div class="col-empty">${empty}</div>`}</div></div></div>`, "body")) {
      $(".f-all-list", body).scrollTop = top;
    }
  }

  // ---------------------------------------------------------------- backlog
  // Open issues in the tracker that nobody has handed to the agents yet. They are the
  // board's first column, so the whole life of an issue reads left to right.
  /** The key a backlog issue's hand-off runs under: the panel's "Plan as PRD" has its own, so that the button
   *  pressed is the one that says so. An issue is only ever handed over one way at a time (backlogAction).
   *  Issue ids have no spaces in them, which is what lets actionBtn() list several keys on one element. */
  const handKey = (id, prd = false) => `${prd ? "plan" : "hand"}:${id}`;

  /** "Hand to agents" (for a PRD, "Plan it") on a backlog issue's card and on its row in "See all". It sits
   *  inside the button that opens the issue, so it is not a button itself. */
  function handPillHtml(i) {
    return actionBtn([handKey(i.id), handKey(i.id, true)], {
      tag: "span", cls: "f-hand", attrs: `data-backlog="hand" data-id="${esc(i.id)}" title="${i.prd ? "A planning agent breaks it into sub-tasks" : "Queue it for an agent now"}"`,
      html: i.prd ? "Plan it" : "Hand to agents", busy: "Handing over…",
    });
  }

  function backlogColumnHtml() {
    const b = F.backlog;
    const p = project();
    // The tracker answers a moment after the board does. Hold the column's place meanwhile,
    // so the other columns don't jump sideways when it arrives.
    if (!b && p?.has_backlog && !F.backlogSettled) return `
      <section class="col c-backlog">
        <div class="col-head"><span class="mark"></span>Backlog</div>
        <div class="col-body"><div class="col-empty"><span class="spinner"></span></div></div>
      </section>`;
    if (!b || !b.supported || !p) return "";
    const card = (i) => `
      <button class="f-card f-card-backlog${i.id === F.backlogItem ? " active" : ""}" data-backlog-card="${esc(i.id)}">
        <div class="f-card-top"><span class="f-id">${esc(ref(i.id))}</span>${i.prd ? '<span class="f-kind">PRD</span>' : ""}</div>
        <div class="f-card-title">${esc(i.title || "(untitled)")}</div>
        <div class="f-card-foot">${handPillHtml(i)}</div>
      </button>`;
    const empty = b.error ? `Couldn't read the tracker: ${esc(b.error)}`
      : `Issues not yet handed to the agents wait here: ones you save for later, or open on GitHub without the “${esc(p.trigger_label)}” label.`;
    // No count on its "See all": the column holds the newest issues the tracker lists, which may not be all of them.
    return `
      <section class="col c-backlog">
        <div class="col-head"><span class="mark"></span>Backlog<span class="n">${b.issues.length}</span></div>
        <div class="col-body">${b.issues.map(card).join("") || `<div class="col-empty">${empty}</div>`}</div>${seeAllHtml("backlog", "Backlog")}
      </section>`;
  }

  function openBacklogIssue(id) {
    const width = F.drawerWidth;
    closeDrawer();
    setDrawerWidth(width);   // going from one issue straight to another isn't a reopen: the panel keeps its width
    F.backlogItem = String(id);
    $("#f-drawer").hidden = false;
    $("#view-factory").classList.add("has-drawer");
    $$(".f-card, .f-all-row").forEach((c) => c.classList.toggle("active", c.dataset.backlogCard === F.backlogItem));
    renderBacklogDrawer();
  }

  function renderBacklogDrawer() {
    const i = F.backlog?.issues.find((x) => x.id === F.backlogItem);
    if (!i) return void closeDrawer();   // handed over, closed or labelled elsewhere
    const p = project();
    const closing = F.busy.has(`close:${i.id}`);   // being closed in the tracker: nothing else can be started on it meanwhile
    const handing = F.busy.has(handKey(i.id)) || F.busy.has(handKey(i.id, true));   // one of the two buttons is handing it over: the other waits
    const btn = (action, label, cls, title = "") => actionBtn(handKey(i.id, action === "prd"), {
      cls: `btn ${cls} btn-sm`, attrs: `data-backlog="${action}" data-id="${esc(i.id)}" title="${title}"`, html: label, busy: "Handing over…", off: closing || handing,
    });
    paint($("#f-drawer"), `
      <div class="dr-head">
        <div class="dr-top">
          <button class="f-id dr-ref" data-backlog="open" data-id="${esc(i.id)}" title="Open the issue in ${esc(TRACKER_LABEL[p.tracker_type] || p.tracker_type)}">${esc(p.id)} · ${esc(ref(i.id))}${IC.link}</button>${i.prd ? '<span class="f-kind">PRD</span>' : ""}
          <span class="status-pill">Backlog</span>
          <span class="spacer"></span>
          <button class="btn btn-icon" data-item-action="close" aria-label="Close">${IC.close}</button>
        </div>
        <h3>${esc(i.title || "(untitled)")}</h3>
        <div class="dr-actions">
          ${btn("hand", i.prd ? "Plan it" : "Hand to agents", "btn-primary", i.prd ? "A planning agent breaks it into sub-tasks" : "One agent takes it from here to a pull request")}
          ${i.prd ? "" : btn("prd", "Plan as PRD", "btn-secondary", "Have a planning agent break this into sub-tasks instead")}
          <span class="spacer"></span>${closeBtnHtml(i.id, `data-backlog="close" data-id="${esc(i.id)}"`)}
        </div>
      </div>
      <div class="dr-main"><div class="dr-body">
        ${i.unlabelling
          ? `<div class="dr-note${i.unlabel_error ? " warn" : ""}">Taken back from the agents; nothing happens to it until you hand it over again. ${i.unlabel_error
            ? `The factory couldn't remove the “${esc(p.trigger_label)}” label in ${esc(TRACKER_LABEL[p.tracker_type] || p.tracker_type)} (${esc(i.unlabel_error)}) and tries again on each sync. Removing the label there yourself also settles it.`
            : `The factory is still removing its “${esc(p.trigger_label)}” label in ${esc(TRACKER_LABEL[p.tracker_type] || p.tracker_type)}.`}</div>`
          : `<div class="dr-note">Not handed to the agents yet. Nothing happens to it until you hand it over${p.tracker_type === "github" ? ` or add the “${esc(p.trigger_label)}” label on GitHub` : ""}.</div>`}
        ${i.labels.length ? `<dl class="dr-facts"><dt>Labels</dt><dd>${i.labels.map((l) => `<span class="tag-chip">${esc(l)}</span>`).join(" ")}</dd></dl>` : ""}
        <section class="dr-section"><h5>Description</h5>${i.body ? `<div class="dr-desc md">${window.renderMarkdown(i.body)}</div>` : '<div class="dr-desc"><span class="muted">No description.</span></div>'}</section>
      </div></div>`, "drawer");
  }

  async function backlogAction(action, id) {
    const issue = F.backlog?.issues.find((i) => i.id === id);
    if (!issue) return;
    if (action === "open") return void api().open_url(issue.url);
    if (action === "close") return void closeIssue(F.project, id, issue.title, null);
    if (F.busy.has(`close:${id}`)) return;   // its card's "Hand to agents" still shows while it is being closed
    const prd = action === "prd";
    if (F.busy.has(handKey(id, !prd))) return;   // already being handed over the other way
    await act(handKey(id, prd), async () => {
      await call("factory_hand_off", F.project, id, prd);
      toast(prd || issue.prd ? `${ref(id)} is queued for planning` : `${ref(id)} handed to the agents`, "success");
      F.backlog.issues = F.backlog.issues.filter((i) => i.id !== id);
      if (F.backlogItem === id) closeDrawer();
      renderColumns();
      await loadBoard();
      loadOverview();
    });
  }

  // ---------------------------------------------------------------- activity
  const checkFailed = (c) => !c.passed && c.exit_code !== 127;   // 127: the tool isn't installed, which is nobody's failure

  /** The names of the checks that were already failing before the agent changed anything, for a "checks" event:
   *  the factory doesn't hold those against the agent. Older runs didn't mark them, so the baseline run says. */
  function alreadyFailing(e, events) {
    const marked = (e.data?.checks || []).filter((c) => c.already_failing !== undefined);
    if (marked.length) return new Set(marked.filter((c) => c.already_failing).map((c) => c.name));
    const at = events.indexOf(e);
    const before = events.slice(0, at < 0 ? events.length : at).reverse().find((x) => x.kind === "baseline" && x.data?.checks);
    return new Set((before?.data.checks || []).filter(checkFailed).map((c) => c.name));
  }

  /** The last run of the factory's checks on an item: how many there were, how many the change broke, and how many were failing anyway. */
  function checksSummary(events) {
    const ran = [...events].reverse().find((e) => e.kind === "checks" && e.data?.checks);
    if (!ran) return null;
    const excused = alreadyFailing(ran, events);
    const failed = ran.data.checks.filter(checkFailed);
    return { event: ran, total: ran.data.checks.length, failing: failed.filter((c) => !excused.has(c.name)).length,
             excused: failed.filter((c) => excused.has(c.name)).length };
  }

  function eventIcon(e, events = []) {
    const checks = e.data?.checks;
    if (e.kind === "checks" || e.kind === "baseline") {
      const excused = e.kind === "checks" ? alreadyFailing(e, events) : new Set();
      const failed = checks?.some((c) => checkFailed(c) && !excused.has(c.name));
      return e.kind === "checks" ? (failed ? ["bad", ICONS.x] : ["ok", ICONS.check]) : ["", ICONS.terminal];
    }
    return {
      queued: ["", IC.clock], claimed: ["live", IC.play], phase: ["live", IC.dot], context: ["", ICONS.file],
      review: [/^request_changes/.test(e.message) ? "bad" : "ok", IC.eye], published: ["ok", ICONS.pr], planned: ["ok", ICONS.check],
      related: ["", ICONS.folder], ready: ["ok", IC.eye], steer: ["", ICONS.pencil], steered: ["live", ICONS.pencil], merged: ["ok", ICONS.pr], automerge: ["", ICONS.pr],
      conflict: ["bad", ICONS.alert], approved: ["ok", ICONS.check], done: ["ok", ICONS.check], failed: ["bad", ICONS.alert], reaped: ["bad", ICONS.alert],
      start_failed: ["bad", ICONS.alert], unlabel_failed: ["bad", ICONS.alert], release_failed: ["bad", ICONS.alert], wind_down: ["", IC.clock], follow_up: ["ok", ICONS.file],
      follow_up_failed: ["bad", ICONS.alert], resumed: ["", IC.play], cancelled: ["", ICONS.x], rework: ["", ICONS.pencil], artifacts: ["", ICONS.folder],
    }[e.kind] || ["", IC.dot];
  }

  function renderActivity() {
    const body = $("#f-body");
    if (!F.activity) { paint(body, `<div class="loading"><span class="spinner"></span>Loading activity…</div>`, "body"); return; }
    const feed = F.activity.filter((e) => e.kind !== "artifacts");
    if (!feed.length) {
      paint(body, `<div class="empty-state">${IC.clock}<h4>Nothing has happened yet</h4><p>Every step an agent takes on this project's items is recorded here.</p></div>`, "body");
      return;
    }
    const top = $(".f-feed", body)?.scrollTop || 0;   // keep the place in the feed across a refresh
    const painted = paint(body, `<div class="f-feed">${feed.map((e) => {
      const [cls, icon] = eventIcon(e);
      return `
        <button class="f-feed-row" data-item="${esc(e.item_id)}">
          <span class="when">${timeAgo(e.at)}</span>
          <span class="ev-icon ${cls}">${icon}</span>
          <span class="what"><b>${esc(ref(e.item_id))} ${esc(e.title)}</b><span>${esc(e.message)}</span></span>
        </button>`;
    }).join("")}</div>`, "body");
    if (painted) $(".f-feed", body).scrollTop = top;
  }

  // ---------------------------------------------------------------- project form
  function projectFormHtml(p, isNew) {
    const d = F.overview?.defaults || {};
    const v = (key, fallback = "") => esc(p?.[key] ?? fallback);
    const t = p?.tracker || {};
    const type = isNew ? F.trackerType : (p?.tracker_type || "github");
    const seg = ["github", "jira", "linear"].map((k) =>
      `<button type="button" role="radio" data-tracker="${k}" aria-checked="${k === type}">${TRACKER_LABEL[k]}</button>`).join("");
    const trackerFields = {
      github: `<label class="field wide"><span>Issues repo <em>(only if issues live in a different repo than the code)</em></span>
        <input name="tracker_repo" placeholder="owner/name" value="${esc(t.repo || "")}" spellcheck="false"></label>`,
      jira: `<label class="field"><span>Jira site</span><input name="jira_url" placeholder="https://acme.atlassian.net" value="${esc(t.base_url || "")}" spellcheck="false"></label>
        <label class="field"><span>Project key</span><input name="jira_project" placeholder="ENG" value="${esc(t.project_key || "")}" spellcheck="false"></label>
        <label class="field wide"><span>Credentials secret</span><input name="tracker_secret" class="code" placeholder="cloudagent/trackers/jira" value="${esc(t.secret_id || "")}" spellcheck="false">
          <small>A Secrets Manager secret holding <code>{"email": "...", "token": "..."}</code>. Name it <code>cloudagent/trackers/…</code></small></label>`,
      linear: `<label class="field"><span>Team key</span><input name="linear_team" placeholder="ENG" value="${esc(t.team_key || "")}" spellcheck="false"></label>
        <label class="field"><span>Credentials secret</span><input name="tracker_secret" class="code" placeholder="cloudagent/trackers/linear" value="${esc(t.secret_id || "")}" spellcheck="false">
          <small>Holds <code>{"token": "lin_api_..."}</code>.</small></label>`,
    }[type];
    const toggle = (name, on, title, text) => `
      <label class="f-toggle"><input type="checkbox" name="${name}" ${on ? "checked" : ""}><div><b>${title}</b><span>${text}</span></div></label>`;
    const num = (name, label, hint) => `
      <label class="field"><span>${label}</span><input name="${name}" type="number" value="${v(name, d[name])}"><small>${hint}</small></label>`;
    const budget = (p ? p.monthly_token_budget : d.monthly_token_budget) ?? null;      // null: no limit
    return `
      <div class="f-grid">
        <label class="field"><span>Name</span><input name="id" placeholder="web" value="${v("id")}" ${isNew ? "required" : "disabled"} spellcheck="false"></label>
        <label class="field"><span>Base branch</span><input name="base_branch" value="${v("base_branch", d.base_branch || "main")}" spellcheck="false"></label>
        <div class="field wide" data-role="account">${accountFieldHtml(p?.github_account || "")}</div>
        ${isNew ? `<div class="field wide"><span>Repository</span><div class="seg" role="radiogroup">
          <button type="button" role="radio" data-repo-mode="existing" aria-checked="${F.repoMode === "existing"}">Use an existing repo</button>
          <button type="button" role="radio" data-repo-mode="new" aria-checked="${F.repoMode === "new"}">Create a new repo</button></div></div>` : ""}
        ${isNew && F.repoMode === "new" ? `
          <label class="field"><span>Owner</span><select name="repo_owner">${F.owners
            ? [F.owners.user, ...F.owners.orgs].map((o) => `<option>${esc(o)}</option>`).join("") : "<option value=\"\">Loading…</option>"}</select></label>
          <label class="field"><span>Repository name</span><input name="repo_name" placeholder="my-new-app" required spellcheck="false"></label>
          <label class="field wide"><span>Description <em>(optional)</em></span><input name="repo_description" placeholder="What this project is"></label>
          <div class="wide f-toggles">${toggle("repo_private", true, "Private repository", "Created on GitHub with a first commit, so agents have a branch to start from.")}</div>`
          : `<label class="field wide"><span>${isNew ? "Repository URL" : "Repository"}</span><input name="repo_url" placeholder="https://github.com/owner/repo" value="${v("repo_url")}" required spellcheck="false"></label>`}
        <div class="field wide" data-role="model">${modelFieldHtml(p?.model_id || "")}</div>
      </div>
      <div class="field"><span>Issues come from</span><div class="seg" data-role="tracker-seg" role="radiogroup">${seg}</div></div>
      <div class="f-grid">${trackerFields}</div>
      <div class="f-grid">
        <label class="field"><span>Trigger label</span><input name="trigger_label" value="${v("trigger_label", d.trigger_label || "factory")}" spellcheck="false">
          <small>Only issues with this label go to agents.</small></label>
        ${num("max_agents", "Agents at once", "Sandboxes working this project in parallel.")}
      </div>
      ${isNew ? "" : `<div class="field wide f-related-field"><span>Related repositories <em>(agents read these for context; tick one to let them change it too)</em></span><div id="f-related"></div></div>`}
      ${isNew ? "" : `<label class="field wide"><span>Project instructions <em>(every agent, planner and reviewer on this project reads these)</em></span>
        <textarea name="instructions" rows="4" placeholder="e.g. Use pnpm, not npm.&#10;Every new endpoint needs an integration test.&#10;Never change files under vendor/.">${esc(p?.instructions || "")}</textarea>
        <small>Conventions and standing rules. “Remember this” on a change request adds a line here.</small></label>`}
      <div class="f-toggles">
        ${toggle("review", p ? p.review : true, "Reviewer agent", "A second agent reviews each diff before the pull request opens.")}
        ${toggle("approve_before_pr", p?.approve_before_pr, "Ask me before opening pull requests", "Finished work waits in In review. You read the diff and open the pull request, or send it back.")}
        ${toggle("resolve_conflicts", p ? p.resolve_conflicts : true, "Resolve merge conflicts automatically", "When a pull request stops merging cleanly, an agent merges the base branch in and re-runs the checks.")}
        ${toggle("auto_merge", p?.auto_merge, "Merge pull requests automatically", "A finished pull request is merged once it merges cleanly and the repository's CI has passed, so work that depends on it starts without waiting for you.")}
        ${toggle("auto_approve_plans", p?.auto_approve_plans, "Start planned sub-tasks automatically", "Otherwise sub-tasks from a PRD wait for you to approve the plan.")}
        ${toggle("cache_dependencies", p ? p.cache_dependencies : true, "Cache dependencies between runs", "A run whose dependencies have not changed restores them from the last run instead of installing them again.")}
        ${isNew ? toggle("webhook", true, "Create the GitHub webhook", "So the factory hears about reviews, CI failures and merges right away. Needs webhook admin rights on the token.") : ""}
      </div>
      <details class="f-more">
        <summary>Checks and limits</summary>
        <div class="f-grid">
          <label class="field wide"><span>Checks <em>(one per line, name=command; leave empty to detect from the repo)</em></span>
            <textarea name="checks" class="code" rows="3" placeholder="lint=npm run lint&#10;test=npm test" spellcheck="false">${esc((p?.checks || []).map((c) => `${c.name}=${c.command}`).join("\n"))}</textarea></label>
          <label class="field wide"><span>Setup commands <em>(run before the checks)</em></span>
            <textarea name="setup" class="code" rows="2" placeholder="npm ci" spellcheck="false">${esc((p?.setup || []).join("\n"))}</textarea></label>
          ${num("max_attempts", "Attempts", "Fresh sandboxes tried before an item fails.")}
          ${num("max_fix_iterations", "Fix rounds", "Check-and-fix loops inside one sandbox.")}
          ${num("max_review_rounds", "Review rounds", "Reviewer-and-fix loops.")}
          ${num("max_rework_rounds", "Rework rounds", "Times a PR is reworked after review or CI.")}
          ${num("max_tokens", "Token budget", "Model tokens per attempt.")}
          <div class="field"><span>Monthly token budget</span>
            <input name="monthly_token_budget" type="number" value="${esc(budget ?? "")}" placeholder="No limit" aria-label="Monthly token budget">
            <label class="f-check"><input type="checkbox" name="monthly_token_unlimited" ${budget === null ? "checked" : ""}>No limit</label>
            <small>Across all agents, per calendar month (UTC). When it is spent, queued work waits. With no limit, work never waits because of tokens used.</small></div>
          ${isNew ? "" : `<label class="field"><span>Input price <em>($ per million tokens)</em></span><input name="price_in" type="number" step="any" min="0" value="${p?.price_in || ""}" placeholder="not set"><small>Optional. With both prices set, token counts also show an estimated cost.</small></label>
          <label class="field"><span>Output price <em>($ per million tokens)</em></span><input name="price_out" type="number" step="any" min="0" value="${p?.price_out || ""}" placeholder="not set"><small>Use your model's Bedrock on-demand rates.</small></label>`}
        </div>
      </details>
      <input type="hidden" name="tracker_type" value="${type}">
      ${isNew ? `<input type="hidden" name="repo_mode" value="${F.repoMode}">` : ""}
      <div class="modal-actions">
        <span class="spacer"></span>
        ${isNew ? '<button type="button" class="btn btn-ghost" data-close>Cancel</button>' : ""}
        ${submitBtnHtml(isNew, saveKey(isNew, p?.id))}
      </div>`;
  }

  /** What act() runs a project form's save under: the connect dialog has one key, and each project's Configuration tab its own. */
  const saveKey = (isNew, id) => (isNew ? "connect" : `save:${id}`);

  /** A project form's submit button. It is an action button (actionBtn), so while the form's save runs it is
   *  disabled and says so, also in a form drawn meanwhile: the Configuration tab left and opened again. */
  function submitBtnHtml(isNew, key) {
    const label = !isNew ? "Save changes" : F.repoMode === "new" ? "Create repo and connect" : "Connect project";
    return actionBtn(key, { cls: "btn btn-primary", attrs: 'type="submit"', html: label, busy: isNew ? "Connecting…" : "Saving…" });
  }

  /** Draw a project form's submit button again, and nothing else of the form: painting the form would lose what is typed in it. */
  function redrawSubmit(form) {
    const button = form && $('button[type="submit"]', form);
    if (button) button.outerHTML = submitBtnHtml(form.dataset.new === "1", button.dataset.act);
  }

  // ---------------------------------------------------------------- model
  /** The "Model" picker in a project form. `selected` is a model id; "" means the factory's default model.
      The Claude models are listed as they come; the OpenAI ones (`provider: "openai"`) follow in a group of their own,
      and the Amazon Ergo ones (`provider: "amazon"`) in another after it. */
  function modelFieldHtml(selected) {
    const M = F.models;
    const list = M?.models || [];
    const name = (id) => { const m = list.find((x) => x.id === id); return m ? m.name : id; };
    const fallback = M?.default?.model_id ? `Default model (${name(M.default.model_id)})` : "Default model";
    const custom = F.customModel || (!!selected && !!M && !list.some((m) => m.id === selected));
    const option = (value, label) => `<option value="${esc(value)}" ${!custom && value === selected ? "selected" : ""}>${esc(label)}</option>`;
    const options = (models) => models.map((m) => option(m.id, `${m.name}${m.legacy ? " (legacy)" : ""}${m.scope === "global" ? " · global routing" : ""}`)).join("");
    const openai = list.filter((m) => m.provider === "openai"), amazon = list.filter((m) => m.provider === "amazon");
    return `
      <span>Model</span>
      <select ${custom ? "data-model-pick" : 'name="model_id" data-model-pick'}>
        ${option("", fallback)}
        ${options(list.filter((m) => m.provider !== "openai" && m.provider !== "amazon"))}${openai.length ? `<optgroup label="OpenAI GPT">${options(openai)}</optgroup>` : ""}${amazon.length ? `<optgroup label="Amazon Ergo">${options(amazon)}</optgroup>` : ""}
        ${!M && selected ? option(selected, selected) : ""}
        <option value="__other" ${custom ? "selected" : ""}>Other model id…</option>
      </select>
      ${custom ? `<input name="model_id" class="code" value="${esc(selected)}" placeholder="Bedrock model id or inference profile" spellcheck="false" style="margin-top:6px">` : ""}
      <small>${custom ? "Any Bedrock model id or inference profile your account can call."
        : "The model this project's agents think with. The default is the one set in Settings, and follows it when that changes."}</small>`;
  }

  function refreshModelField(form, selected) {
    const box = form && $('[data-role="model"]', form);
    if (box) box.innerHTML = modelFieldHtml(selected ?? form.elements.model_id?.value ?? "");
  }

  async function loadModels() {
    try {
      const [chosen, listed] = await Promise.all([api().factory_default_model(), api().setup_models()]);
      F.models = { default: chosen, models: listed.models || [] };
    } catch { return; }
    accountForms().forEach((form) => refreshModelField(form));
  }

  /** The model list changed: "Other model id…" swaps in a text box, anything else swaps it back out. */
  function modelPicked(select) {
    const form = select.closest("form");
    F.customModel = select.value === "__other";
    refreshModelField(form, F.customModel ? "" : select.value);
    if (F.customModel) form.elements.model_id?.focus();
  }

  // ---------------------------------------------------------------- GitHub accounts
  /** The "GitHub account" picker in a project form. `selected` is a login; "" is the default account. */
  function accountFieldHtml(selected) {
    const A = F.accounts;
    if (A && selected.toLowerCase() === (A.default || "").toLowerCase()) selected = "";   // pinned to what is now the default
    const others = A ? A.accounts.filter((a) => !a.default).map((a) => a.login) : (selected ? [selected] : []);
    const option = (value, label) => `<option value="${esc(value)}" ${value === selected ? "selected" : ""}>${esc(label)}</option>`;
    return `
      <span>GitHub account</span>
      <select name="github_account" data-prev="${esc(selected)}">
        ${option("", A?.default ? `${A.default} (default)` : "Default account")}
        ${others.map((login) => option(login, login)).join("")}
        <option value="__add">Add another GitHub account…</option>
      </select>
      <small>Agents clone, push and open pull requests for this project as this account.</small>
      ${F.addingAccount ? `
        <div class="f-account-add">
          <input id="f-account-token" type="password" placeholder="Token for the other account: ghp_… or github_pat_…" spellcheck="false" autocomplete="off">
          <button type="button" class="btn btn-secondary" data-account="add">Add account</button>
          <button type="button" class="btn btn-ghost" data-account="cancel">Cancel</button>
        </div>
        <small>Create the token while signed in to that GitHub account, with access to the repos you'll connect (a classic token needs the <code>repo</code> scope). It is checked with GitHub and stored in your AWS account, like the first one.</small>` : ""}`;
  }

  function refreshAccountField(form, selected) {
    const box = form && $('[data-role="account"]', form);
    if (!box) return;
    box.innerHTML = accountFieldHtml(selected ?? form.elements.github_account?.value ?? "");
  }

  const accountForms = () => [$("#f-project-form"), $("#f-settings-form")].filter(Boolean);

  async function loadAccounts() {
    try { F.accounts = await api().factory_github_accounts(); } catch { return; }
    accountForms().forEach((form) => refreshAccountField(form));
  }

  /** A different account was picked: the owners a new repo can be created under are that account's. */
  function accountChanged(select) {
    const form = select.closest("form");
    if (select.value === "__add") {
      F.addingAccount = true;
      refreshAccountField(form, select.dataset.prev || "");
      return void $("#f-account-token", form)?.focus();
    }
    select.dataset.prev = select.value;
    F.owners = null;
    if (form.dataset.new === "1" && F.repoMode === "new") setRepoMode(form, "new");
  }

  async function accountAction(action, el) {
    const form = el.closest("form");
    if (action === "cancel") { F.addingAccount = false; return void refreshAccountField(form); }
    const token = $("#f-account-token", form)?.value.trim();
    if (!token) return void toast("Paste a token for the other GitHub account.", "error");
    el.disabled = true;
    el.innerHTML = '<span class="spinner"></span>Checking…';
    let added;
    try { added = await call("factory_add_github_account", token); } catch { return void refreshAccountField(form); }
    F.addingAccount = false;
    F.owners = null;
    await loadAccounts();
    refreshAccountField(form, added.login);
    toast(`Added the GitHub account ${added.login}`, "success");
    if (form.dataset.new === "1" && F.repoMode === "new") setRepoMode(form, "new");
  }

  /** The app Settings dialog's list of GitHub accounts: which is the default, and what each is used by. */
  async function renderAccountList(el) {
    if (!el) return;
    el.innerHTML = '<div class="loading" style="justify-content:flex-start"><span class="spinner"></span>Loading…</div>';
    let A;
    try { A = F.accounts = await api().factory_github_accounts(); } catch (e) { el.innerHTML = `<small>${esc(errMsg(e))}</small>`; return; }
    el.innerHTML = A.accounts.map((a) => `
      <div class="set-account${a.valid ? "" : " bad"}">
        <b>${esc(a.login || "Unknown account")}</b>
        ${a.default ? '<span class="tag-default">Default</span>' : ""}
        <span class="muted">${esc(a.valid ? (a.projects ? plural(a.projects, "project") : "not used by any project") : (a.error || "The stored token doesn't work."))}</span><span class="spacer"></span>
        ${a.default || !a.valid ? "" : `<button type="button" class="btn btn-ghost btn-sm" data-default-account="${esc(a.login)}">Make default</button>`}
        ${a.default || a.projects ? "" : `<button type="button" class="btn btn-ghost btn-sm" data-remove-account="${esc(a.login)}">Remove</button>`}
      </div>`).join("") || "<small>No GitHub account yet. Add one in setup.</small>";
    el.onclick = async (e) => {
      const make = e.target.closest("[data-default-account]");
      const remove = e.target.closest("[data-remove-account]");
      if (make) {
        const login = make.dataset.defaultAccount;
        try { await call("factory_default_github_account", login); } catch { return; }
        toast(`${login} is now the default for new projects`, "success");
      } else if (remove) {
        const login = remove.dataset.removeAccount;
        const ok = await confirmDialog({ title: `Remove the GitHub account ${login}?`, body: "Its token is deleted from your AWS account. Nothing on GitHub changes.", ok: "Remove account" });
        if (!ok) return;
        try { await call("factory_remove_github_account", login); } catch { return; }
        toast(`Removed ${login}`);
      } else return;
      renderAccountList(el);
    };
  }

  function readForm(form) {
    const data = {};
    for (const el of form.elements) {
      if (!el.name) continue;
      data[el.name] = el.type === "checkbox" ? el.checked : el.value;
    }
    return data;
  }

  function openConnect() {
    if (!F.overview?.connected) return;
    F.trackerType = "github";
    F.repoMode = "existing";
    const form = $("#f-project-form");
    delete form.dataset.named;
    F.addingAccount = false;
    F.owners = null;
    F.customModel = false;
    form.innerHTML = projectFormHtml(null, true);
    openModal("#f-project-modal");
    loadAccounts();
    loadModels();
  }

  /** Re-render a project form (tracker or repo mode changed), keeping what was typed. */
  function rerenderForm(form) {
    const typed = readForm(form);
    const isNew = form.dataset.new === "1";
    form.innerHTML = projectFormHtml(isNew ? null : project(), isNew);
    for (const [name, value] of Object.entries(typed)) {
      const el = form.elements[name];
      if (!el || name === "tracker_type" || name === "repo_mode") continue;
      if (el.type === "checkbox") el.checked = value; else if (value) el.value = value;
    }
    const account = form.elements.github_account;
    if (account) account.dataset.prev = account.value;
  }

  async function setRepoMode(form, mode) {
    F.repoMode = mode;
    rerenderForm(form);
    if (mode !== "new") return;
    form.elements.repo_name?.focus();
    if (F.owners) return;
    try { F.owners = await call("factory_github_owners", form.elements.github_account?.value || ""); } catch { F.repoMode = "existing"; }
    if (!$("#f-project-modal").hidden) rerenderForm(form);
  }

  function switchTracker(form, type) {
    if (form.dataset.new === "1") { F.trackerType = type; rerenderForm(form); return; }
    const typed = readForm(form);
    form.innerHTML = projectFormHtml({ ...project(), tracker_type: type }, false);
    for (const [name, value] of Object.entries(typed)) {
      const el = form.elements[name];
      if (!el || name === "tracker_type") continue;
      if (el.type === "checkbox") el.checked = value; else el.value = value;
    }
  }

  /** Save a project form: the connect dialog's, or the Configuration tab's. The save is an action (act), so the
   *  form's button says it is under way until it has returned, and a second submit meanwhile starts nothing. */
  async function submitProject(form) {
    const isNew = form.dataset.new === "1";
    await act(saveKey(isNew, F.project), async () => {
      const data = { ...readForm(form), new: isNew };
      const budget = form.elements.monthly_token_budget, unlimited = form.elements.monthly_token_unlimited;
      if (budget && unlimited && (unlimited.checked || !budget.value.trim())) {      // "No limit" is sent as null, never as 0
        unlimited.checked = true;
        budget.value = "";
        data.monthly_token_budget = null;
      }
      delete data.monthly_token_unlimited;
      if (!isNew) { data.id = F.project; data.related_repos = F.related.list.map((r) => ({ url: r.url, note: r.note || "", writable: !!r.writable })); }
      const result = await call("factory_save_project", data);
      const id = result.project.id;
      if (isNew) {
        closeModals();
        if (result.repo_created) toast(`Created ${result.repo_created.full_name} on GitHub`, "success");
        toast(result.tracker_error ? `Connected ${id}, but the tracker didn't answer: ${result.tracker_error}`
          : `Connected ${id}. ${plural(result.waiting, "labelled issue")} waiting.`, result.tracker_error ? "error" : "success");
        if (result.webhook?.ok) toast(result.webhook.existing ? "The GitHub webhook was already there." : "GitHub webhook created.", "success");
        else if (result.webhook) toast(`Couldn't create the webhook: ${result.webhook.error}. Set it up from the Configuration tab.`, "error");
        world?.celebrate();
        await loadOverview();
        selectProject(id);
      } else {
        toast("Saved", "success");
        await loadOverview();
      }
    });
  }

  // ---------------------------------------------------------------- settings
  async function renderSettings() {
    const p = project();
    const body = $("#f-body");
    if (!p) return;
    let hook = F.hook?.id === p.id ? F.hook : null;
    if (!hook) {
      try { hook = { id: p.id, ...(await api().factory_webhook_info(p.id)) }; F.hook = hook; } catch { hook = { id: p.id, url: "", events: [], secret_id: "" }; }
      if (F.project !== p.id || F.tab !== "settings") return;
    }
    const html = `
      <div class="f-settings">
        <div class="f-panel">
          <h4>Project</h4>
          <p>How agents work <b>${esc(repoShort(p.repo_url))}</b> and where their tasks come from.</p>
          <form class="f-form" id="f-settings-form" data-new="0" autocomplete="off">${projectFormHtml(p, false)}</form>
        </div>
        <div class="f-panel">
          <h4>Webhook</h4>
          <p>Without a webhook the factory still polls for labelled issues, but it won't hear about reviews, CI failures or merges.</p>
          <dl class="f-kv">
            <dt>Payload URL</dt><dd title="${esc(hook.url)}">${esc(hook.url)}</dd><button class="btn btn-ghost btn-sm" data-f="copy-hook-url">Copy</button>
            <dt>Content type</dt><dd>application/json</dd><span></span>
            <dt>Secret</dt><dd>stored in Secrets Manager</dd><button class="btn btn-ghost btn-sm" data-f="copy-hook-secret">Copy</button>
            <dt>Events</dt><dd title="${esc(hook.events.join(", "))}">${esc(hook.events.join(", "))}</dd><span></span>
          </dl>
          <div class="f-row-actions">
            <button class="btn btn-secondary btn-sm" data-f="create-hook">Create it on GitHub for me</button>
            <button class="btn btn-ghost btn-sm" data-f="open-hooks">Open the repo's webhook settings</button>
          </div>
        </div>
        <div class="f-panel danger">
          <h4>Remove project</h4>
          <p>Agents stop being started for it. Its issues, branches and pull requests are left alone, and its history stays in the table.</p>
          <button class="btn btn-danger btn-sm" data-f="remove-project">Remove ${esc(p.id)}</button>
        </div>
      </div>`;
    // Don't repaint a form someone is typing in.
    if (F.sig.body !== undefined && $("#f-settings-form") && F.settingsFor === p.id) return;
    F.settingsFor = p.id;
    F.addingAccount = false;
    F.customModel = false;
    paint(body, html, "body");
    loadAccounts();
    loadModels();
    F.related = { for: p.id, list: (p.related_repos || []).map((r) => ({ ...r })), candidates: null, suggested: [], error: "" };
    renderRelated();
    loadRelated(p.id);
  }

  // ---- related repositories: siblings the agents can read (the API a client calls, a shared schema)
  const repoName = (url) => repoShort(url);

  async function loadRelated(pid) {
    try {
      const r = await api().factory_related_repos(pid);
      if (F.related.for !== pid) return;
      F.related.candidates = r.candidates; F.related.suggested = r.suggested;
    } catch (e) {
      if (F.related.for !== pid) return;
      F.related.candidates = []; F.related.error = errMsg(e);
    }
    renderRelated();
  }

  function renderRelated() {
    const el = $("#f-related");
    if (!el) return;
    const R = F.related;
    const have = new Set(R.list.map((r) => r.url.toLowerCase()));
    const rows = R.list.map((r, n) => `
      <div class="rel-row">
        <span class="rel-name" title="${esc(r.url)}">${ICONS.folder}${esc(repoName(r.url))}</span>
        <input class="rel-note" data-related-note="${n}" value="${esc(r.note || "")}" placeholder="What is it? e.g. the REST API this app calls" maxlength="300">
        <label class="rel-write" title="Agents may commit to this repository when an issue needs it. The factory opens a pull request there, linked to the main one."><input type="checkbox" data-related-write="${n}" ${r.writable ? "checked" : ""}>Agents may change it</label>
        <button type="button" class="btn btn-icon" data-related="remove" data-n="${n}" aria-label="Remove ${esc(repoName(r.url))}" title="Remove">${IC.close}</button>
      </div>`).join("");
    const suggested = R.suggested.filter((s) => !have.has(s.url.toLowerCase()));
    const options = (R.candidates || []).filter((c) => !have.has(c.url.toLowerCase()));
    el.innerHTML = `
      ${rows || '<div class="rel-empty">None yet. Add the other repositories this one works with, so agents can check what they expect.</div>'}
      ${suggested.length ? `<div class="rel-suggest"><span>Suggested</span>${suggested.map((s) =>
        `<button type="button" class="chip" data-related="suggest" data-url="${esc(s.url)}" title="${esc(s.reason)}${s.description ? ` · ${esc(s.description)}` : ""}">${IC.plus}${esc(s.name)} <em>${esc(s.reason)}</em></button>`).join("")}</div>` : ""}
      <div class="rel-add">
        <input id="f-related-input" list="f-related-options" placeholder="${R.candidates === null ? "Loading repositories…" : "owner/name"}" spellcheck="false" autocomplete="off">
        <datalist id="f-related-options">${options.map((c) => `<option value="${esc(c.name)}">${esc(c.description || (c.private ? "private" : ""))}</option>`).join("")}</datalist>
        <button type="button" class="btn btn-secondary btn-sm" data-related="add">${IC.plus}Add</button>
      </div>
      ${R.error ? `<small class="rel-error">Couldn't list repositories (${esc(R.error)}). You can still type owner/name.</small>` : ""}`;
  }

  function relatedAction(action, el) {
    const R = F.related;
    const pool = [...(R.candidates || []), ...R.suggested];
    const add = (text) => {
      text = (text || "").trim().replace(/\.git$/, "").replace(/\/$/, "");
      if (!text) return;
      const url = text.startsWith("https://") ? text : `https://github.com/${text}`;
      if (!/^https:\/\/github\.com\/[^/\s]+\/[^/\s]+$/.test(url)) return void toast("Type the repository as owner/name.", "error");
      if (R.list.some((r) => r.url.toLowerCase() === url.toLowerCase())) return;
      if (R.list.length >= 8) return void toast("A project can have at most 8 related repositories.", "error");
      const known = pool.find((c) => c.url.toLowerCase() === url.toLowerCase());
      R.list.push({ url: known?.url || url, note: known?.description || "" });   // GitHub's description is a good first note
    };
    if (action === "remove") R.list.splice(+el.dataset.n, 1);
    else if (action === "suggest") add(el.dataset.url);
    else if (action === "add") add($("#f-related-input").value);
    renderRelated();
    if (action === "add") $("#f-related-input")?.focus();
  }

  // ---------------------------------------------------------------- drawer
  function openItem(pid, id) {
    F.backlogItem = null;
    F.item = String(id);
    F.itemProject = pid;
    F.detail = null;
    F.openEvents = new Set();
    F.openPlan = new Set();
    F.planIssues = {};     // a reopened panel reads the tracker again: the issues may have been edited there
    F.drawerTab = "details";
    window.Assistant?.hide();
    delete F.sig.drawerHead;
    $("#f-drawer").hidden = false;
    $("#view-factory").classList.add("has-drawer");   // the board narrows to make room
    paint($("#f-drawer"), `<div class="loading"><span class="spinner"></span>Loading…</div>`, "drawer");
    $$(".f-card, .f-all-row").forEach((c) => c.classList.toggle("active", c.dataset.item === F.item));
    requestAnimationFrame(() => $(".f-card.active")?.scrollIntoView({ block: "nearest", inline: "nearest" }));
    loadItem();
  }

  function closeDrawer() {
    if (!F.item && $("#f-drawer").hidden) return false;
    F.item = F.itemProject = F.detail = F.backlogItem = null;
    $("#f-drawer").hidden = true;
    $("#f-drawer").innerHTML = "";     // the chat's elements must not linger: the Assistant tab reuses their ids
    if (F.drawerTab === "chat") window.Assistant?.hide();
    F.drawerTab = "details";
    $("#view-factory").classList.remove("has-drawer");
    setDrawerWidth(null);              // a dragged width lasts while the drawer is open: the next open starts from the default
    delete F.sig.drawer;
    delete F.sig.drawerHead;
    $$(".f-card.active, .f-all-row.active").forEach((c) => c.classList.remove("active"));
    return true;
  }

  // The drawer's left edge drags. The chosen width lives in --drawer-w on the view, where styles.css
  // clamps it again, so a width picked in a wide window can't crowd the board out of a narrow one.
  /** The narrowest and widest the drawer may be in this window, in px: the limits styles.css sets. */
  function drawerBounds() {
    const view = $("#view-factory"), css = getComputedStyle(view);
    const px = (name) => parseFloat(css.getPropertyValue(name)) || 0;
    const min = px("--drawer-min");
    return { min, max: Math.max(min, view.clientWidth - px("--board-min") - 24) };   // 24: the margins around the two panels
  }

  /** Tell assistive tech where the edge is; called when it takes focus and after every move. */
  function describeResizer() {
    const handle = $("#f-resizer"), { min, max } = drawerBounds();
    handle.setAttribute("aria-valuemin", Math.round(min));
    handle.setAttribute("aria-valuemax", Math.round(max));
    handle.setAttribute("aria-valuenow", Math.round($("#f-drawer").getBoundingClientRect().width));
  }

  /** Use `width` px for the drawer (anything that isn't a positive number: the default width). */
  function setDrawerWidth(width) {
    F.drawerWidth = width > 0 ? Math.round(width) : null;
    const style = $("#view-factory").style;
    if (F.drawerWidth) style.setProperty("--drawer-w", `${F.drawerWidth}px`);
    else style.removeProperty("--drawer-w");
  }

  /** The user moved the edge (or reset it with null): apply it within the limits. It holds until the drawer closes. */
  function resizeDrawer(width) {
    if ($("#f-drawer").hidden) return;   // closed mid-drag: nothing to size, and nothing to carry into the next open
    const { min, max } = drawerBounds();
    setDrawerWidth(width === null ? null : Math.min(max, Math.max(min, width)));
    describeResizer();
  }

  function wireResizer() {
    const handle = $("#f-resizer"), view = $("#view-factory");
    const width = () => $("#f-drawer").getBoundingClientRect().width;
    let drag = null;   // { x, width, moved }: where the pointer went down and how wide the drawer was then
    handle.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();   // a drag across the panels must not select their text
      drag = { x: e.clientX, width: width() };
      handle.setPointerCapture(e.pointerId);
      view.classList.add("resizing");
    });
    handle.addEventListener("pointermove", (e) => {
      if (!drag || (!drag.moved && e.clientX === drag.x)) return;   // a plain click (or the first half of a double-click) changes nothing
      drag.moved = true;
      resizeDrawer(drag.width + drag.x - e.clientX);   // the drawer is on the right: dragging left widens it
    });
    const end = () => { drag = null; view.classList.remove("resizing"); };
    handle.addEventListener("pointerup", end);
    handle.addEventListener("pointercancel", end);
    handle.addEventListener("dblclick", () => resizeDrawer(null));
    handle.addEventListener("focus", describeResizer);
    handle.addEventListener("keydown", (e) => {
      const dir = { ArrowLeft: 1, ArrowRight: -1 }[e.key];
      if (!dir || e.metaKey || e.ctrlKey || e.altKey) return;
      e.preventDefault();
      resizeDrawer(width() + dir * (e.shiftKey ? 64 : 16));
    });
  }

  function stepperHtml(i) {
    const steps = i.kind === "prd" ? PRD_STEPS : TASK_STEPS;
    const working = i.status === "CLAIMED" || i.status === "RUNNING";
    const finished = ["IN_REVIEW", "DONE", "PLANNED"].includes(i.status);
    const at = working ? stepIndex(i) : -1;
    return `<div class="stepper">${steps.map(([key, label], n) => {
      const held = i.awaiting_approval && n === steps.length - 1;   // everything but the pull request is done
      const cls = held ? "now" : finished || (working && n < at) ? "done" : working && n === at ? "now" : "";
      const text = working && n === at && i.phase === "fixing" && key === "verifying" ? "Fixing" : label;
      return `<div class="step ${cls}"><i>${cls === "done" ? ICONS.check : ""}</i>${text}</div>`;
    }).join("")}</div>`;
  }

  function eventDataHtml(e, events = []) {
    const d = e.data;
    if (!d) return "";
    const parts = [];
    if (Array.isArray(d.checks) && d.checks.length) {
      const excused = e.kind === "checks" ? alreadyFailing(e, events) : new Set();
      parts.push(`<table class="checks">${d.checks.map((c) => {
        const state = c.passed ? ["ok", "passed"] : c.exit_code === 127 ? ["skip", "not installed"] : excused.has(c.name) ? ["skip", "already failing"]
          : c.timed_out ? ["bad", "timed out"] : ["bad", `exit ${c.exit_code}`];
        return `<tr><td><b>${esc(c.name)}</b></td><td class="${state[0]}">${state[1]}</td><td class="cmd">${esc(c.command)}</td><td>${Number(c.seconds || 0).toFixed(1)}s</td></tr>`;
      }).join("")}</table>`);
      // The output is kept for the last run only.
      if (e.kind === "checks" && e === checksSummary(events)?.event) parts.push(`<button type="button" class="btn btn-ghost btn-sm checks-more" data-checks>View the output</button>`);
    }
    if (Array.isArray(d.findings) && d.findings.length) {
      parts.push(`<ul>${d.findings.map((f) => `<li><b>${esc(f.severity || "note")}</b> ${f.file ? `<code>${esc(f.file)}${f.line ? `:${esc(f.line)}` : ""}</code> ` : ""}${esc(f.comment)}</li>`).join("")}</ul>`);
    }
    if (Array.isArray(d.files) && d.files.length && e.kind === "context") parts.push(`<pre>${esc(d.files.join("\n"))}</pre>`);
    for (const key of ["feedback", "detail"]) if (d[key]) parts.push(`<pre>${esc(d[key])}</pre>`);
    return parts.join("");
  }

  function renderDrawer() {
    const i = F.detail;
    if (!i) return;
    const pid = F.itemProject;
    const working = i.status === "CLAIMED" || i.status === "RUNNING";
    const closing = F.busy.has(`close:${i.item_id}`);   // being closed in the tracker: nothing else can be started on it meanwhile
    const btn = (action, label, cls = "btn-secondary", icon = "") => `<button class="btn ${cls} btn-sm" data-item-action="${action}"${closing ? " disabled" : ""}>${icon}${label}</button>`;
    // The ones that call the factory: `key` is what itemAction() runs them under, `busy` what they say meanwhile.
    const run = (key, busy, action, label, cls = "btn-secondary", icon = "") => actionBtn(`${key}:${i.item_id}`, {
      cls: `btn ${cls} btn-sm`, attrs: `data-item-action="${action}"`, html: `${icon}${label}`, busy, off: closing,
    });
    const actions = [];
    const diff = i.artifacts.filter((a) => a.name === "diff.patch").sort((x, y) => Number(y.attempt) - Number(x.attempt))[0];   // the latest run's
    // Reviewing happens in the app: the diff, comments on its lines, and the pull request's open/merge button.
    if (i.status === "IN_REVIEW" && (i.pr_number || i.awaiting_approval)) actions.push(btn("review", i.awaiting_approval ? "Review changes" : "Review and merge", "btn-primary", IC.eye));
    else if (diff || i.pr_number) actions.push(btn("review", "View changes", "btn-ghost", ICONS.file));
    if (i.status === "IN_REVIEW" && !i.rework_exhausted) actions.push(btn("fix", "Request changes", "btn-secondary", ICONS.pencil));
    if ((working || i.status === "READY") && i.kind !== "prd") actions.push(btn("fix", "Send note to agent", "btn-secondary", ICONS.pencil));
    if (i.status === "FAILED" || i.status === "CANCELLED") actions.push(run("retry", "Retrying…", "retry", "Retry", "btn-primary", IC.sync));
    if (i.status === "FAILED" && i.kind !== "prd") actions.push(btn("fix", "Retry with instructions", "btn-secondary", ICONS.pencil));
    if (i.pr_url) actions.push(btn("open-pr", `PR #${i.pr_number} on GitHub`, "btn-ghost", IC.link));
    if (working) actions.push(run("cancel", "Stopping…", "stop", "Stop agent", "btn-secondary", IC.close));
    if (i.status === "READY") actions.push(run("cancel", "Removing…", "stop", "Remove from queue", "btn-secondary", IC.close));
    const unreleased = i.plan_detail.filter((s) => !s.status).length;
    if (i.status === "PLANNED" && unreleased) actions.push(run("approve", "Releasing…", "approve", `Approve plan (${unreleased})`, "btn-primary", ICONS.check));
    if (i.pr_number || i.awaiting_approval) actions.push(btn("ask", "Try it locally", "btn-secondary", ICONS.terminal));
    const github = !!project(pid)?.has_backlog;   // every tracker that lists a backlog can also close issues
    const quiet = [];   // ways to drop the item sit beside the tabs, out of the way of the main actions
    if (["FAILED", "IN_REVIEW"].includes(i.status)) {
      quiet.push(actionBtn(`cancel:${i.item_id}`, {
        cls: "dr-quiet", attrs: `data-item-action="cancel" title="Take it back from the agents. The issue stays open${github ? " and returns to the Backlog column" : ""}."`,
        html: github ? "Move to backlog" : "Cancel", busy: github ? "Moving…" : "Cancelling…", off: closing,
      }));
    }
    if (github && ["READY", "FAILED", "IN_REVIEW", "CANCELLED"].includes(i.status)) {
      quiet.push(closeBtnHtml(i.item_id, 'data-item-action="close-issue"'));
    }

    const facts = [];
    if (working) facts.push(["Phase", esc(PHASE_LABEL[i.phase] || "Starting sandbox")]);
    if (i.attempts) facts.push(["Attempt", `${i.attempts}${working && i.claimed_at ? ` · started ${timeAgo(i.claimed_at)} ago`.replace("now ago", "just now") : ""}`]);
    if (i.branch) facts.push(["Branch", `<span class="branch">${esc(i.branch)}</span>`]);
    const target = targetOf(i, project(pid));
    if (target) facts.push(["Target branch", `<span class="branch wraps" title="${targetTip(i, target)}">${esc(target)}</span>`]);
    if (i.rework_count) facts.push(["Reworked", `${plural(i.rework_count, "time")}${i.rework_exhausted ? " (limit reached)" : ""}`]);
    const tokens = tokenCount(i.tokens);
    const cost = costOf(i.tokens, project(pid));
    if (tokens) facts.push(["Tokens", `${fmtTokens(tokens)}${cost ? ` · ≈ ${cost}` : ""} <span class="muted">(latest run)</span>`]);
    if (working && i.lock_expires) {
      const left = Math.round(i.lock_expires - Date.now() / 1000);
      facts.push(["Lock", `held by ${esc((i.lock_owner || "").slice(0, 18))}… · ${left > 0 ? `renews within ${left}s` : "expired, will be reassigned"}`]);
    }
    if (i.labels?.length) facts.push(["Labels", i.labels.map((l) => `<span class="tag-chip">${esc(l)}</span>`).join(" ")]);

    // A sub-task that isn't an item yet has no panel to open: `expands` lets it show its issue under its row instead.
    // A dependency that is finished but was merged into another branch than this item targets says which (`landed_on`).
    const linkRow = (s, expands = false) => {
      const task = { issue_id: s.item_id, title: s.title || "" };
      const open = expands && !s.status && F.openPlan.has(planRowKey(task));
      return `
      <button class="dr-link" ${expands && !s.status ? planToggleAttrs(task, open) : `data-goto="${esc(s.item_id)}" ${s.status ? "" : "disabled"}`}>
        ${expands && !s.status ? ICONS.chev : ""}<span class="f-id">${esc(ref(s.item_id))}</span><span class="t">${esc(s.title || (s.status ? "" : "waiting for approval"))}</span>
        ${s.landed_on ? `<span class="landed" title="Finished for this item once ${esc(s.landed_on)} has been merged into ${esc(i.target_branch || project(pid)?.base_branch || "the base branch")}">merged into <span class="branch">${esc(s.landed_on)}</span></span>` : ""}${s.status ? `<span class="status-pill s-${s.status}">${STATUS_LABEL[s.status]}</span>` : '<span class="tag-chip">proposed</span>'}
      </button>${open ? planMoreHtml(task) : ""}`;
    };

    // A dependency the factory has no item for (an issue nobody handed over, or one in another repository): what the
    // tracker said about it at the last sync, and a link to it there. `open` is null until a sync has read it.
    const depRow = (s) => `
      <button class="dr-link out" ${s.url ? `data-href="${esc(s.url)}" title="Open the issue in the tracker"` : "disabled"}>
        <span class="f-id">${esc(ref(s.item_id))}</span><span class="t">${esc(s.title || "")}</span>
        ${s.open === false ? '<span class="status-pill s-DONE">closed</span>' : `<span class="tag-chip">${s.open ? "open" : "state unknown"}</span>`}${s.url ? IC.link : ""}
      </button>`;

    const events = i.events.filter((e) => e.kind !== "artifacts").reverse();   // newest first, like the Live steps above it
    const timeline = events.map((e) => {
      const [cls, icon] = eventIcon(e, i.events);
      const data = eventDataHtml(e, i.events);
      const open = F.openEvents.has(e.key);
      return `
        <div class="tl">
          <span class="ev-icon ${cls}">${icon}</span>
          <span class="msg">${esc(e.message)}</span>
          <span class="when">${timeAgo(e.at)}</span>
          ${data ? `<div class="tl-more"><button class="tl-toggle" data-event="${esc(e.key)}">${open ? "Hide details" : "Show details"}</button>${open ? `<div class="tl-data">${data}</div>` : ""}</div>` : ""}
        </div>`;
    }).join("");

    const shotCount = latestShots(i).length;
    const attempts = [...new Set(i.artifacts.map((a) => a.attempt))];
    const artifacts = attempts.map((n) => `
      <div class="art-group"><span>Attempt ${esc(n)}</span>
        ${i.artifacts.filter((a) => a.attempt === n && !a.image).map((a) => `<button class="chip" data-artifact="${esc(a.key)}" title="${fmtBytes(a.size)}">${esc(a.name)}</button>`).join("")}
      </div>`).join("");

    const dtab = (key, label) => `<button role="tab" class="tab" data-drawer-tab="${key}" aria-selected="${F.drawerTab === key}">${label}</button>`;
    const head = `
      <div class="dr-head">
        <div class="dr-top">
          ${i.url ? `<button class="f-id dr-ref" data-item-action="open-issue" title="Open the issue in the tracker">${esc(pid)} · ${esc(ref(i.item_id))}${IC.link}</button>` : `<span class="f-id">${esc(pid)} · ${esc(ref(i.item_id))}</span>`}${i.kind === "prd" ? '<span class="f-kind">PRD</span>' : ""}
          <span class="status-pill s-${i.status}">${working ? '<span class="dot running"></span>' : ""}${STATUS_LABEL[i.status] || i.status}</span>
          <span class="spacer"></span>
          <button class="btn btn-icon" data-item-action="close" aria-label="Close">${IC.close}</button>
        </div>
        <h3>${esc(i.title || "(untitled)")}</h3>
        <div class="dr-actions">${actions.join("")}</div>
        <div class="dr-tabs" role="tablist">${dtab("details", "Details")}${dtab("chat", "Chat")}<span class="spacer"></span>${quiet.join("")}</div>
        ${F.drawerTab === "chat" ? liveBarHtml(i) : ""}
      </div>`;
    // Why a bad `base:` label keeps the item in the queue. It shares a line of the template below, so a panel without one is the HTML it always was.
    const badTarget = i.status === "READY" && i.target_error
      ? `<div class="dr-note warn"><b>Bad target label.</b> ${esc(i.target_error)} An agent will not start on this until the label is fixed.</div>\n        ` : "";
    const branchHtml = (name, then = "") => {
      const mark = `<span class="branch wraps">${esc(name)}</span>`;
      return then ? `<span class="kept">${mark}${then}</span>` : mark;
    };
    const heldWhy = waitsWhy(i, project(pid), branchHtml);   // "" unless a finished blocker was merged into another branch
    const html = `
      <div class="dr-body">
        ${i.status !== "CANCELLED" ? stepperHtml(i) : ""}
        ${i.status === "FAILED" && i.error ? `<div class="dr-note bad">${esc(i.error)}</div>` : ""}
        ${badTarget}${i.status === "READY" && i.blocked_by.length ? `<div class="dr-note warn">Waiting on ${waitsOn(i, branchHtml)} to be finished before an agent starts: ${WAITS_UNTIL}.${heldWhy ? ` ${heldWhy}` : ""}</div>` : ""}
        ${i.status === "READY" && i.rework?.feedback ? `<div class="dr-note"><b>Queued for rework</b> (${esc(i.rework.source || "")}):<br>${esc(i.rework.feedback).slice(0, 600)}</div>` : ""}
        ${i.awaiting_approval ? `<div class="dr-note todo"><b>Ready for your review.</b> The agent finished and its checks passed. The changes are on the <span class="branch">${esc(i.branch || "")}</span> branch; no pull request exists yet. View the diff, then open the pull request or request changes.</div>` : ""}
        ${i.conflicted ? `<div class="dr-note warn">${conflictNote(i, project(pid))}</div>` : ""}
        ${i.linked_prs?.length ? `<div class="dr-note"><b>This change spans repositories.</b> ${i.linked_prs.map(linkedHtml).join(" ")} ${i.awaiting_approval ? "Their pull requests open together with this one." : "Review and merge them on GitHub together with this one."}</div>` : ""}
        ${i.status === "IN_REVIEW" && i.rework_exhausted ? `<div class="dr-note warn">The factory has reworked this pull request as many times as the project allows. A person should take it from here.</div>` : ""}
        ${facts.length ? `<dl class="dr-facts">${facts.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>` : ""}
        ${i.body ? `<section class="dr-section"><h5>Description</h5><div class="dr-desc md">${window.renderMarkdown(i.body)}</div></section>` : ""}
        ${liveHtml(i)}
        ${i.plan?.length ? planHtml(i) : i.plan_detail.length ? `<section class="dr-section"><h5>Sub-tasks</h5><div class="dr-links">${i.plan_detail.map((s) => linkRow(s, true)).join("")}</div></section>` : ""}
        ${i.deps_detail.length ? `<section class="dr-section"><h5>Depends on</h5><div class="dr-links">${i.deps_detail.map((s) => (s.status ? linkRow(s) : depRow(s))).join("")}</div></section>` : ""}
        ${shotCount ? `<section class="dr-section"><h5>Screenshots</h5><button class="chip" data-item-action="review">${ICONS.file}${plural(shotCount, "screenshot")} from the agent’s last run</button></section>` : ""}
        <section class="dr-section"><h5>History</h5><div class="timeline">${timeline || '<div class="muted">Nothing yet.</div>'}</div></section>
        ${artifacts ? `<section class="dr-section"><h5>Run artifacts</h5>${artifacts}</section>` : ""}
      </div>`;
    const el = $("#f-drawer");
    if (!$("#dr-head-slot", el)) {   // the head and the main area repaint separately, so the chat survives item refreshes
      el.innerHTML = '<div id="dr-head-slot"></div><div id="dr-main" class="dr-main"></div>';
      delete F.sig.drawerHead; delete F.sig.drawer;
    }
    paint($("#dr-head-slot"), head, "drawerHead");
    const main = $("#dr-main");
    if (F.drawerTab === "chat") {
      const key = `${pid}#${i.item_id}`;
      if (main.dataset.chat !== key) {
        main.dataset.chat = key;
        F.sig.drawer = "chat";
        window.Assistant?.show(pid, main, { item: i.item_id, suggestions: itemSuggestions(i) });
      }
      return;
    }
    delete main.dataset.chat;
    const scrolled = scrollPositions(main);
    // A repaint replaces the button the keyboard is on. For a sub-task's row (or the "Try again" under it) put it back on that row.
    const held = main.contains(document.activeElement) ? document.activeElement.closest("[data-plan-toggle], [data-plan-retry]") : null;
    const heldKey = held && (held.dataset.planToggle || planRowKey({ issue_id: held.dataset.planRetry }));
    if (!paint(main, html, "drawer")) return;
    restoreScroll(main, scrolled);
    if (heldKey) $$("[data-plan-toggle]", main).find((b) => b.dataset.planToggle === heldKey)?.focus({ preventScroll: true });
  }

  /** The drawer is repainted whole whenever anything in it changes (a new history entry, a time label ticking over),
   *  which would send every scrolled box in it back to the top. These remember where each one was and put it back.
   *  A box inside a history entry is found again by that entry's key, so entries arriving above it don't matter. */
  function scrollKey(el, root) {
    const entry = el.closest(".tl-more");
    const scope = entry && root.contains(entry) ? entry : root;
    const peers = [...scope.querySelectorAll(el.tagName)].filter((x) => x.className === el.className && (scope === entry || !x.closest(".tl-more")));
    return `${scope === entry ? entry.querySelector("[data-event]")?.dataset.event : ""}|${el.tagName}.${el.className}|${peers.indexOf(el)}`;
  }
  function scrollPositions(root) {
    return [...root.querySelectorAll("*")].filter((el) => el.scrollTop || el.scrollLeft).map((el) => [scrollKey(el, root), el.scrollTop, el.scrollLeft]);
  }
  function restoreScroll(root, saved) {
    if (!saved.length) return;
    const at = new Map(saved.map(([key, top, left]) => [key, [top, left]]));
    const tags = new Set(saved.map(([key]) => key.split("|")[1].split(".")[0]));
    for (const el of root.querySelectorAll([...tags].join(","))) {
      const was = at.get(scrollKey(el, root));
      if (was) [el.scrollTop, el.scrollLeft] = was;
    }
  }

  function conflictNote(i, p) {
    const pr = i.pr_number ? `Pull request #${i.pr_number}` : "This pull request";
    const into = i.target_branch || p?.base_branch;   // the branch the pull request goes into: the item's own target, else the project's base
    const base = into ? `<span class="branch wraps">${esc(into)}</span>` : "the base branch";
    if (i.status === "READY") return `<b>Merge conflict.</b> ${pr} no longer merges cleanly. It is queued for an agent to merge ${base} in and re-run the checks.`;
    if (i.status === "CLAIMED" || i.status === "RUNNING") return `<b>Merge conflict.</b> An agent is merging ${base} into this branch and resolving the conflicts.`;
    const why = i.rework_exhausted ? "The factory has reworked it as many times as the project allows."
      : p && !p.resolve_conflicts ? "Automatic conflict resolution is off for this project."
      : "An agent already tried and it still conflicts.";
    return `<b>Merge conflict.</b> ${pr} no longer merges cleanly. ${why} Request changes to send it to an agent again with your own instructions, or fix it on GitHub.`;
  }

  /** Starting points for an item's chat, from where the item stands. */
  function itemSuggestions(i) {
    const list = [];
    if (i.awaiting_approval) list.push("Check out this item's branch and run it locally so I can try it", "Walk me through what the agent changed on this branch");
    if (i.pr_number) {
      list.push("Run this pull request locally so I can try it", "Walk me through what this pull request changed");
      if (i.status === "IN_REVIEW" && i.conflicted) list.push("This pull request has a merge conflict. Have an agent resolve it");
      else if (i.status === "IN_REVIEW") list.push("Is there anything in this pull request I should push back on?");
    }
    if (i.status === "FAILED") list.push("Why did this fail, and what should I do about it?");
    if (i.status === "CLAIMED" || i.status === "RUNNING") list.push("What is the agent doing right now?");
    if (!i.pr_number) list.push("What would it take to build this?", "Which parts of the code will this touch?");
    return list.slice(0, 4);
  }

  function setDrawerTab(tab) {
    if (F.drawerTab === tab) return;
    if (F.drawerTab === "chat") window.Assistant?.hide();
    F.drawerTab = tab;
    delete F.sig.drawer;
    renderDrawer();
  }

  /** Open an item's panel on its Chat tab: for a past conversation of that item's chat, found by a search in
   *  the project's Assistant tab and made the item's current one again. The Assistant tab's chat makes way
   *  first: there is one chat on screen at a time (the two use the same element ids), and the panel belongs
   *  with the board, where its item is. */
  function openItemChat(pid, id) {
    if (pid !== F.project) selectProject(pid);
    else if (F.tab === "assistant") setTab("board");
    openItem(pid, id);
    setDrawerTab("chat");
  }

  /** Release a plan's sub-tasks (all, or `only` these). The tracker is written to and read back for
   *  each one, which takes a few seconds: the buttons say so meanwhile, and the result is what
   *  was really queued, not what was asked for. */
  async function releasePlan(pid, id, only) {
    await act(`approve:${id}`, async () => {
      try {
        const r = await (only ? call("factory_approve", pid, id, only) : call("factory_approve", pid, id));
        if (r.failed.length) toast(`Released ${plural(r.released, "sub-task")}; ${r.failed.map((f) => `${ref(f.id)} wasn't (${f.reason})`).join(", ")}`, "error");
        else toast(`Released ${plural(r.released, "sub-task")} to the agents`, "success");
        if (r.released) world?.celebrate();
      } finally { await refresh(); }   // still busy while the plan is read back: the buttons never show what was true before
    });
  }

  async function itemAction(action) {
    const i = F.detail;
    const [pid, id] = [F.itemProject, F.item];
    if (action === "close") return void closeDrawer();
    if (!i) return;
    if (action === "open-pr") return void api().open_url(i.pr_url);
    if (action === "ask") {   // the item's own chat already knows which pull request this is
      window.Assistant?.prefill(pid, i.pr_number ? "Run this pull request locally so I can try it." : `Check out the ${i.branch} branch and run it locally so I can try it.`, id);
      return void setDrawerTab("chat");
    }
    if (action === "open-issue") return void api().open_url(i.url);
    if (action === "fix") return void openTell();
    if (action === "review") return void openReview();
    if (action === "approve-some") return void releasePlan(pid, id, [...planPicks(i)]);
    if (action === "approve") return void releasePlan(pid, id);
    if (action === "approve-pr") {
      await act(`pr:${id}`, async () => {
        const r = await call("factory_open_pr", pid, id);
        toast(`Opened pull request #${r.pr_number}`, "success");
        world?.celebrate();
      });
    } else if (action === "retry") {
      return void act(`retry:${id}`, async () => {
        try { await call("factory_retry", pid, id); toast(`${ref(id)} is queued again`, "success"); }
        finally { await refresh(); }   // still busy while the item is read back: Retry never shows as it was in between
      });
    } else if (action === "close-issue") {
      return void closeIssue(pid, id, i.title, i.status === "IN_REVIEW" ? i.pr_number : null);
    } else if (action === "stop") {
      const running = ["CLAIMED", "RUNNING"].includes(i.status);
      const ok = await confirmDialog(running
        ? { title: `Stop the agent working on ${ref(id)}?`, body: `The agent is stopped and its sandbox shut down. Nothing it hasn't already published is pushed${i.pr_number ? "; its pull request is left open as it is" : ""}. The issue stays open and goes back to the Backlog. Retry starts it again from the beginning.`, ok: "Stop agent", no: "Keep working" }
        : { title: `Remove ${ref(id)} from the queue?`, body: "No agent starts on it. The issue stays open and goes back to the Backlog; hand it over again whenever you like.", ok: "Remove from queue", no: "Keep it queued" });
      if (!ok) return;
      await act(`cancel:${id}`, async () => {
        const r = await call("factory_cancel", pid, id);
        toast(r.was === "working" ? (r.sandbox_stopped ? `Stopped the agent on ${ref(id)}` : `${ref(id)} is stopped; its agent winds down within a minute`) : `${ref(id)} is out of the queue`);
        closeDrawer(); await loadBacklog(true);
      });
    } else if (action === "cancel") {
      const github = !!project(pid)?.has_backlog;
      const ok = await confirmDialog({ title: github ? `Move ${ref(id)} back to the backlog?` : `Cancel ${ref(id)}?`, body: `The agents stop working on it. The issue stays open and goes back to the Backlog${i.pr_number ? ", and its pull request is left open" : ""}; hand it over again whenever you like.`, ok: github ? "Move to backlog" : "Cancel item", no: "Keep it" });
      if (!ok) return;
      await act(`cancel:${id}`, async () => { await call("factory_cancel", pid, id); toast(`${ref(id)} is back in the backlog`); closeDrawer(); await loadBacklog(true); });
    }
    refresh();
  }

  /** A panel's "Close issue": "Closing…" while the tracker is closing the issue. `attrs` is what routes its click. */
  const closeBtnHtml = (id, attrs) => actionBtn(`close:${id}`, {
    cls: "dr-quiet", attrs: `${attrs} title="Close the issue in the tracker as not planned"`, html: "Close issue", busy: "Closing…",
  });

  /** Drop an issue for good: closed on GitHub as not planned, gone from the board. The tracker is
   *  written to up to three times, which takes a few seconds: the open panel's button says so meanwhile. */
  async function closeIssue(pid, id, title, prNumber) {
    const ok = await confirmDialog({
      title: `Close ${ref(id)}?`,
      body: `“${title || "(untitled)"}” is closed in ${TRACKER_LABEL[project(pid)?.tracker_type] || "the tracker"} as not planned and leaves the board. You can reopen it there.`,
      // (work waiting for approval has no pull request to close; its branch stays on GitHub)
      ok: "Close issue", no: "Keep it",
      option: prNumber ? { label: `Also close pull request #${prNumber} (its branch is kept)`, checked: true } : null,
    });
    if (!ok) return;
    const closePr = !!prNumber && $("#confirm-option").checked;
    await act(`close:${id}`, async () => {
      const r = await call("factory_close_issue", pid, id, closePr);
      if (r.pr_error) toast(`Closed ${ref(id)}, but pull request #${prNumber} couldn't be closed: ${r.pr_error}`, "error");
      else toast(`Closed ${ref(id)}${r.pr_closed ? ` and pull request #${prNumber}` : ""}`);
      closeDrawer();
      if (F.backlog) F.backlog.issues = F.backlog.issues.filter((x) => x.id !== id);
      renderColumns();
      await Promise.all([refresh(), loadBacklog(true)]);
    });
  }

  const FILE_STATUS = { A: "new file", D: "deleted", R: "renamed", M: "" };
  /** One file of a diff. With `fi` (its index in the review) its lines can be commented on. */
  function diffFileHtml(f, fi) {
    const can = fi !== undefined && canComment();
    const row = (r, ri) => {
      if (r.t === "hunk") return `<tr class="hunk"><td class="ln"></td><td class="ln"></td><td class="code">${esc(r.text)}</td></tr>`;
      const at = `${fi}:${ri}`;
      const pick = can ? ` data-rv-line="${at}" title="Comment on this line"` : "";
      let html = `<tr class="${r.t}"><td class="ln"${pick}>${r.n ?? ""}</td><td class="ln"${pick}>${r.m ?? ""}</td><td class="code" data-sign="${r.t === "add" ? "+" : r.t === "del" ? "−" : " "}">${esc(r.text) || " "}</td></tr>`;
      if (fi === undefined) return html;
      R.comments.forEach((c, k) => { if (c.at === at) html += `<tr class="rv-comment"><td colspan="3"><div><span>${esc(c.text)}</span>${can ? `<button class="dr-quiet" data-rv-del="${k}">Remove</button>` : ""}</div></td></tr>`; });
      if (R.draft?.at === at) html += `<tr class="rv-draft"><td colspan="3"><textarea id="rv-draft-text" rows="2" placeholder="What should change on this line?">${esc(R.draft.text || "")}</textarea><div><button class="btn btn-primary btn-sm" data-rv="add">Add comment</button><button class="btn btn-ghost btn-sm" data-rv="cancel">Cancel</button></div></td></tr>`;
      return html;
    };
    const rows = f.binary ? '<div class="diff-note">Binary or too large to show here.</div>'
      : `<table class="diff-table${can ? " commentable" : ""}">${f.rows.map(row).join("")}</table>`;
    return `
      <div class="diff-file">
        <div class="diff-file-head">
          <span class="path" title="${esc(f.path)}">${esc(f.status === "R" ? `${f.oldPath} → ${f.path}` : f.path)}</span>
          ${FILE_STATUS[f.status] ? `<span class="tag-chip">${FILE_STATUS[f.status]}</span>` : ""}
          <span class="n-add">+${f.add}</span><span class="n-del">−${f.del}</span>
        </div>
        ${rows}
      </div>`;
  }

  const CHECK_STATE_LABEL = { passed: ["ok", "Passed"], failed: ["bad", "Failed"], timed_out: ["bad", "Timed out"],
                              already_failing: ["skip", "Already failing before this change"], not_installed: ["skip", "Not installed in the sandbox"] };

  /** Each of the factory's checks from an item's last run: the command, how it ended and what it printed. */
  async function openChecks(pid, id) {
    $("#f-checks-meta").textContent = "Loading…";
    $("#f-checks-body").innerHTML = "";
    $("#f-checks-modal").hidden = false;
    let data;
    try { data = await call("factory_checks", pid, id); } catch { $("#f-checks-modal").hidden = true; return; }
    $("#f-checks-meta").textContent = data.at ? `last run ${timeAgo(data.at)}` : "";
    const output = (run, open) => {
      const text = [run.stdout, run.stderr].filter((s) => s && s.trim()).join("\n\n");
      if (!run.has_output) return `<p class="f-run-check-note">The output of this run wasn’t kept.</p>`;
      return `<details${open ? " open" : ""}><summary>Output</summary><pre>${esc(text.trim() || "It printed nothing.")}</pre></details>`;
    };
    $("#f-checks-body").innerHTML = data.checks.length ? data.checks.map((c) => {
      const [cls, label] = CHECK_STATE_LABEL[c.state] || ["bad", c.state];
      const ended = c.state === "passed" || c.state === "not_installed" ? "" : ` · exit ${c.exit_code}`;
      const note = c.state === "already_failing"
        ? `<p class="f-run-check-note">This check failed before the agent changed anything${c.before ? ` (exit ${esc(c.before.exit_code)})` : ""}, so the factory didn’t hold it against the change. It also means nothing checked the change this way: usually the check can’t run in the sandbox, for example because something it needs isn’t installed. Add what it needs under Setup commands in the project’s Configuration.</p>`
        : c.state === "not_installed" ? `<p class="f-run-check-note">The command isn’t available in the sandbox, so this check was skipped.</p>` : "";
      return `<div class="f-run-check">
        <div class="f-run-check-head"><b>${esc(c.name)}</b><code>${esc(c.command)}</code><span class="f-run-check-state ${cls}">${label}${ended}</span><span class="muted">${Number(c.seconds || 0).toFixed(1)}s</span></div>
        ${note}${output(c, c.state !== "passed")}
        ${c.before ? `<details><summary>Output before the agent’s change</summary>${c.before.has_output ? `<pre>${esc([c.before.stdout, c.before.stderr].filter((s) => s && s.trim()).join("\n\n").trim() || "It printed nothing.")}</pre>` : `<p class="f-run-check-note" style="padding-top:9px">The output of that run wasn’t kept.</p>`}</details>` : ""}
      </div>`;
    }).join("") : `<div class="muted">The factory hasn’t run its checks on this item yet.</div>`;
  }

  async function openArtifact(key) {
    const name = key.split("/").pop();
    $("#f-artifact-title").textContent = name;
    $("#f-artifact-meta").textContent = "Loading…";
    $("#f-artifact-body").textContent = "";
    $("#f-artifact-body").hidden = false;
    $("#f-artifact-diff").hidden = true;
    $("#f-artifact-diff").innerHTML = "";
    $("#f-artifact-modal").hidden = false;
    let art;
    try { art = await call("factory_artifact", F.itemProject, F.item, key); } catch { $("#f-artifact-modal").hidden = true; return; }
    $("#f-artifact-meta").textContent = `${fmtBytes(art.size)}${art.truncated ? " · showing the first part" : ""}`;
    const body = $("#f-artifact-body");
    const files = /\.(patch|diff)$/.test(name) ? window.CA.parseDiff(art.text) : [];
    if (files.length) {   // a real diff view: one block per file, removed lines red, added lines green
      const add = files.reduce((n, f) => n + f.add, 0), del = files.reduce((n, f) => n + f.del, 0);
      $("#f-artifact-title").textContent = "Changes";
      $("#f-artifact-meta").innerHTML = `${plural(files.length, "file")} · <span class="n-add">+${add}</span> <span class="n-del">−${del}</span>${art.truncated ? " · showing the first part" : ""}`;
      body.hidden = true;
      const view = $("#f-artifact-diff");
      view.innerHTML = files.map(diffFileHtml).join("");
      view.hidden = false;
      view.scrollTop = 0;
    } else if (/\.(patch|diff)$/.test(name) && !art.text.trim()) body.textContent = "No changes.";
    else body.textContent = art.text;
    $("#f-artifact-copy").onclick = async () => { await copyText(art.text); toast("Copied"); };
  }

  // ---------------------------------------------------------------- live view, plan, screenshots
  function stepHtml(s) {
    const when = s.at ? `<time>${ago(s.at)}</time>` : "";
    if (s.type === "status") return `<div class="lv st"><span>${esc(s.text)}</span>${when}</div>`;
    if (s.type === "tool") {
      let arg = s.input || "";
      try { const o = JSON.parse(arg); arg = o.command || o.path || o.query || o.url || Object.values(o)[0] || ""; } catch { /* cut-off JSON: show it as it is */ }
      return `<div class="lv call"><b>${esc(s.name || "tool")}</b><code>${esc(String(arg).slice(0, 160))}</code>${when}</div>`;
    }
    if (s.type === "result") return s.ok ? "" : `<div class="lv bad">${esc(firstLine(s.output).slice(0, 200) || "failed")}</div>`;
    if (s.type === "screenshot") return `<div class="lv st">took a screenshot${s.text ? ` of ${esc(s.text)}` : ""}</div>`;
    if (s.type === "text") { const t = (s.text || "").trim(); return t ? `<div class="lv say">${esc(t.length > 320 ? `…${t.slice(-320)}` : t)}</div>` : ""; }
    return "";
  }

  const linkedHtml = (l) => (l.url
    ? `<button class="meta-link" data-href="${esc(l.url)}">${esc(l.repo)} #${esc(l.number)}</button>`
    : `<span class="tag-chip" title="${esc(l.error || `branch ${l.branch}`)}">${esc(l.repo)}${l.error ? " (pull request not opened)" : ""}</span>`);

  const liveFor = (i) => (F.live?.key === `${F.itemProject}#${i.item_id}` ? F.live : null);

  /** What the agent is doing right now, for an item that is being worked on. */
  /** "12s ago", "4m ago": finer than timeAgo, for telling a working agent from a stalled one. */
  function ago(ts) {
    const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
    return s < 5 ? "just now" : s < 90 ? `${s}s ago` : s < 5400 ? `${Math.round(s / 60)}m ago` : `${Math.round(s / 3600)}h ago`;
  }

  const SILENT_S = 90;    // the sandbox saves its state every 10s; this long without one means it isn't reporting
  const QUIET_S = 240;    // this long without model output: it is waiting on a slow step, or stuck

  /** Is the agent alive and getting somewhere? From what its sandbox last saved (the drawer's live view or a card's summary). */
  function liveState(live) {
    if (!live?.at) return null;
    const now = Date.now() / 1000;
    const stepAt = live.step_at ?? [...(live.steps || [])].reverse().find((s) => s.at)?.at ?? null;
    const activeAt = live.active_at || stepAt || live.at;
    if (now - live.at > SILENT_S) return { level: "bad", text: `No word from the sandbox since ${ago(live.at)}. It may have stopped; the factory takes the item back if it stays silent.` , short: `no sign of life since ${ago(live.at)}` };
    if (now - activeAt > QUIET_S) return { level: "warn", text: `The sandbox is up, but the agent has produced nothing since ${ago(activeAt)}. It is either waiting on a slow command or stuck.`, short: `quiet since ${ago(activeAt)}` };
    if (stepAt && now - stepAt > 45 && now - activeAt < 20) return { level: "ok", text: `The model is writing its next step. Last finished step ${ago(stepAt)}.`, short: "writing its next step" };
    return { level: "ok", text: stepAt ? `Working. Last step ${ago(stepAt)}.` : "Working.", short: stepAt ? ago(stepAt) : "working" };
  }

  const spendText = (live) => (live?.tokens ? `${fmtTokens(live.tokens)}${live.budget ? ` of ${fmtTokens(live.budget)}` : ""} tokens` : "");

  /** What the working agent is doing right now. It sits near the top of the drawer and reads
   *  newest first, as History does, so the two read as one timeline with the present on top. */
  function liveHtml(i) {
    if (!["CLAIMED", "RUNNING"].includes(i.status)) return "";
    const live = liveFor(i);
    const state = liveState(live);
    const steps = (live?.steps || []).map(stepHtml).filter(Boolean).slice(-14).reverse();
    const facts = state ? [live.calls ? plural(live.calls, "step") + " so far" : "", spendText(live)].filter(Boolean).join(" · ") : "";
    return `
      <section class="dr-section"><h5>Live</h5>
        ${state ? `<div class="live-state ${state.level}"><span class="dot ${state.level === "ok" ? "running" : "paused"}"></span><span>${esc(state.text)}${facts ? ` <em>${esc(facts)}</em>` : ""}</span></div>` : ""}
        <div class="dr-live">${steps.join("") || '<div class="muted">The sandbox is starting. The agent’s steps appear here within a minute.</div>'}</div>
      </section>`;
  }

  /** One line for the chat tab: is an agent on this, and what was its last step. */
  function liveBarHtml(i) {
    const working = ["CLAIMED", "RUNNING"].includes(i.status);
    if (!working && i.status !== "READY") return "";
    if (!working) return `<div class="dr-livebar"><span class="dot paused"></span><span>Queued for an agent${i.rework?.feedback ? " to rework" : ""}.</span></div>`;
    const last = [...(liveFor(i)?.steps || [])].reverse().find((s) => s.type === "tool" || s.type === "status");
    let what = "";
    if (last?.type === "status") what = last.text;
    else if (last) { try { const o = JSON.parse(last.input); what = `${last.name}: ${o.command || o.path || Object.values(o)[0] || ""}`; } catch { what = last.name || ""; } }
    return `<div class="dr-livebar"><span class="dot running"></span><b>${esc(PHASE_LABEL[i.phase] || "Starting sandbox")}</b><span class="what">${esc(String(what).slice(0, 120))}</span></div>`;
  }

  function planPicks(i) {
    const key = `${F.itemProject}#${i.item_id}`;
    const open = i.plan.filter((t) => t.issue_id && !t.status).map((t) => String(t.issue_id));
    if (F.planPick?.key !== key) F.planPick = { key, ids: new Set(open) };
    for (const id of [...F.planPick.ids]) if (!open.includes(id)) F.planPick.ids.delete(id);
    return F.planPick.ids;
  }

  /** A PRD's plan in dependency order. Proposed tasks can be released a few at a time. */
  function planHtml(i) {
    const picks = planPicks(i);
    const releasing = F.busy.has(`approve:${i.item_id}`);
    const byKey = Object.fromEntries(i.plan.map((t) => [t.key, t]));
    const open = i.plan.filter((t) => t.issue_id && !t.status);
    const row = (t) => {
      const proposed = t.issue_id && !t.status;
      const after = t.depends_on.map((k) => byKey[k]).filter(Boolean).map((d) => (d.issue_id ? ref(d.issue_id) : d.title));
      const expanded = !t.status && F.openPlan.has(planRowKey(t));   // a released task opens its own panel instead
      return `
        <div class="plan-row${proposed ? "" : " released"}">
          ${proposed ? `<input type="checkbox" data-plan-pick="${esc(t.issue_id)}" ${picks.has(String(t.issue_id)) ? "checked" : ""} ${releasing ? "disabled" : ""} aria-label="Release ${esc(t.title)}">` : `<span class="plan-dot">${t.status === "DONE" ? ICONS.check : ""}</span>`}
          <button class="plan-main" ${t.status ? `data-goto="${esc(t.issue_id)}"` : planToggleAttrs(t, expanded)}>
            ${t.status ? "" : ICONS.chev}<span class="t">${t.issue_id ? `<span class="f-id">${esc(ref(t.issue_id))}</span>` : ""}${esc(t.title)}</span>
            ${after.length ? `<small>after ${after.map(esc).join(", ")}</small>` : ""}
          </button>
          ${t.size ? `<span class="tag-chip">${esc(t.size)}</span>` : ""}
          ${t.status ? `<span class="status-pill s-${t.status}">${STATUS_LABEL[t.status]}</span>` : `<span class="tag-chip">${t.issue_id ? "proposed" : "not created"}</span>`}
          ${expanded ? planMoreHtml(t) : ""}
        </div>`;
    };
    return `
      <section class="dr-section"><h5>Plan</h5>
        <div class="plan">${i.plan.map(row).join("")}</div>
        ${open.length ? `<div class="plan-actions"><span class="muted">Untick what shouldn’t start yet. A task brings the tasks it depends on with it.</span>${actionBtn(`approve:${i.item_id}`, { cls: "btn btn-primary btn-sm", attrs: 'data-item-action="approve-some"', html: `Release ${picks.size} of ${open.length}`, busy: "Releasing…", off: !picks.size || F.busy.has(`close:${i.item_id}`) })}</div>` : ""}
      </section>`;
  }

  // ---- a sub-task that hasn't been released: its row expands to show what its issue says
  /** What F.openPlan calls a plan row: by its issue, or by the planner's key while no issue has been created for it. */
  const planRowKey = (t) => (t.issue_id ? `i:${t.issue_id}` : `k:${t.key}`);
  const planMoreId = (t) => `plan-more-${planRowKey(t).replace(/[^\w-]/g, "_")}`;

  /** The attributes that make a row's button expand it. */
  function planToggleAttrs(t, open) {
    return `data-plan-toggle="${esc(planRowKey(t))}" ${t.issue_id ? `data-plan-issue="${esc(t.issue_id)}"` : ""} aria-expanded="${open}" ${open ? `aria-controls="${esc(planMoreId(t))}"` : ""}`;
  }

  /** The planner's text for a task, laid out the way the issue made from it would be (factory/planner.py task_body). */
  function planTaskText(t) {
    const list = (title, lines) => (lines.length ? `### ${title}\n${lines.join("\n")}` : "");
    return [
      (t.description || "").trim(),
      list("Acceptance criteria", (t.acceptance_criteria || []).map((c) => `- [ ] ${String(c).trim()}`)),
      list("Likely files", (t.files || []).map((f) => `- \`${f}\``)),
    ].filter(Boolean).join("\n\n");
  }

  /** Under an expanded row: the issue as the tracker has it now, or the planner's text while there is no issue. */
  function planMoreHtml(t) {
    const where = TRACKER_LABEL[project(F.itemProject)?.tracker_type] || "the tracker";
    const md = (text) => (text.trim() ? `<div class="plan-body md">${window.renderMarkdown(text)}</div>` : '<div class="muted">No description.</div>');
    const got = t.issue_id ? F.planIssues[t.issue_id] : null;
    let inner;
    if (!t.issue_id) {
      inner = `<div class="plan-state">No issue has been created for this task yet. This is what the planner wrote.</div>${md(planTaskText(t))}`;
    } else if (got?.error) {
      inner = `<div class="plan-fail" role="alert"><span>Couldn’t read ${esc(ref(t.issue_id))} from ${esc(where)}: ${esc(got.error)}</span><button class="btn btn-secondary btn-sm" data-plan-retry="${esc(t.issue_id)}">Try again</button></div>`;
    } else if (!got?.issue) {
      inner = `<div class="plan-wait"><span class="spinner"></span>Reading ${esc(ref(t.issue_id))} from ${esc(where)}…</div>`;
    } else {
      const issue = got.issue;
      inner = `
        ${issue.open === false ? `<div class="plan-state warn">This issue has been closed in ${esc(where)}.</div>` : ""}
        ${issue.title && issue.title !== t.title ? `<div class="plan-title">${esc(issue.title)}</div>` : ""}
        ${md(issue.body || "")}
        ${issue.url ? `<button class="meta-link plan-open" data-href="${esc(issue.url)}">Open in ${esc(where)}${IC.link}</button>` : ""}`;
    }
    return `<div class="plan-more" id="${esc(planMoreId(t))}" role="region" aria-label="${esc(t.title || ref(t.issue_id))}" ${got?.issue || got?.error || !t.issue_id ? "" : 'aria-busy="true"'}>${inner}</div>`;
  }

  /** Read a sub-task's issue for the open panel. Once: what came back is kept until another item is opened
   *  (or this one again), so the panel's refreshes don't ask the tracker again. `again` asks anew after a failure. */
  function loadPlanIssue(id, again = false) {
    const kept = F.planIssues;
    if (kept[id] && !(again && kept[id].error)) return;
    kept[id] = { loading: true };
    api().factory_issue(F.itemProject, id)
      .then((issue) => { kept[id] = { issue }; }, (e) => { kept[id] = { error: errMsg(e).replace(/^"(.*)"$/, "$1") }; })   // Python quotes a KeyError's text
      .then(() => { if (F.planIssues === kept) renderDrawer(); });   // a panel opened since has its own
  }

  /** Expand or collapse a row. The checkbox beside it is left alone: reading a task doesn't pick it. */
  function togglePlanRow(key, issueId) {
    if (!F.openPlan.delete(key)) {
      F.openPlan.add(key);
      if (issueId) loadPlanIssue(issueId, true);
    }
    renderDrawer();
  }

  function togglePlanPick(id, on) {
    const i = F.detail;
    if (!i?.plan) return;
    const picks = planPicks(i);
    const byKey = Object.fromEntries(i.plan.map((t) => [t.key, t]));
    const isOpen = (t) => t && t.issue_id && !t.status;
    const add = (t) => { if (!isOpen(t) || picks.has(String(t.issue_id))) return; picks.add(String(t.issue_id)); t.depends_on.forEach((k) => add(byKey[k])); };
    const drop = (t) => { if (!picks.delete(String(t.issue_id))) return; i.plan.filter((x) => x.depends_on.includes(t.key)).forEach(drop); };
    const task = i.plan.find((t) => String(t.issue_id) === String(id));
    if (task) (on ? add : drop)(task);
    delete F.sig.drawer;
    renderDrawer();
  }

  /** The screenshots the agent took on its latest run. */
  function latestShots(i) {
    const shots = i.artifacts.filter((a) => a.image);
    const last = Math.max(0, ...shots.map((a) => Number(a.attempt) || 0));
    return shots.filter((a) => (Number(a.attempt) || 0) === last);
  }

  async function loadShots(i, then) {
    const [pid, id] = [F.itemProject, F.item];
    for (const a of latestShots(i)) {
      if (F.shots[a.key]) continue;
      try { F.shots[a.key] = await api().factory_screenshot(pid, id, a.key); } catch { F.shots[a.key] = { data: "", page: "" }; }
      then();
    }
  }

  // ---------------------------------------------------------------- telling the agent
  /** One dialog for everything said to an item's agent: a note while it works, a change request afterwards. */
  function openTell() {
    const i = F.detail;
    if (!i) return;
    const working = ["CLAIMED", "RUNNING"].includes(i.status);
    const [title, lede, label, ok] = working
      ? ["Send note to agent", "The agent working on this reads your note within a step or two and carries on with it in mind.", "What should it know?", "Send note"]
      : i.status === "READY"
        ? ["Send note to agent", "The agent that picks this up reads your note before it starts.", "What should it know?", "Send note"]
        : i.status === "FAILED"
          ? ["Retry with instructions", "The item is queued again, and the agent gets these instructions on top of the issue.", "What should it do differently?", "Send to an agent"]
          : ["Request changes", i.pr_number
            ? "An agent checks out the same branch in a cloud sandbox, makes the change, re-runs the checks, and updates the pull request."
            : "An agent checks out the same branch in a cloud sandbox, makes the change and re-runs the checks. You review the diff again before a pull request opens.", "What should change?", "Send to an agent"];
    $("#f-fix-title").textContent = title;
    $("#f-fix-lede").textContent = lede;
    $("#f-fix-label").textContent = label;
    $("#f-fix-form button[type=submit]").textContent = ok;
    $("#f-fix-text").value = "";
    $("#f-fix-remember").checked = false;
    openModal("#f-fix-modal");
    setTimeout(() => $("#f-fix-text").focus(), 0);
  }

  // ---------------------------------------------------------------- review
  const CHECK_STATE = { success: "ok", neutral: "ok", skipped: "ok", failure: "bad", timed_out: "bad", cancelled: "bad", action_required: "bad", error: "bad" };
  const canComment = () => R.item?.status === "IN_REVIEW" && !R.item.rework_exhausted;

  async function openReview() {
    const i = F.detail;
    if (!i) return;
    Object.assign(R, { pid: F.itemProject, id: F.item, item: i, data: null, files: [], comments: [], draft: null, confirmMerge: false, merging: false, busy: false, text: "", shot: null, method: "squash" });
    $("#f-review-modal").hidden = false;
    renderReview();
    let data;
    try { data = await call("factory_review", R.pid, R.id); } catch { $("#f-review-modal").hidden = true; return; }
    if (R.id !== i.item_id || $("#f-review-modal").hidden) return;
    R.data = data;
    R.files = window.CA.parseDiff(data.diff);
    renderReview();
    loadShots(i, () => { if (R.id === i.item_id && !$("#f-review-modal").hidden) renderReviewBody(); });
  }

  function renderReview() {
    const i = R.item, d = R.data;
    $("#f-review-title").textContent = `${ref(R.id)} ${i.title || ""}`;
    $("#f-review-github").hidden = !i.pr_url;
    if (!d) {
      $("#f-review-meta").textContent = "Loading the changes…";
      $("#f-review-status").innerHTML = "";
      $("#f-review-body").innerHTML = '<div class="loading"><span class="spinner"></span>Loading…</div>';
      $("#f-review-foot").innerHTML = "";
      return;
    }
    const add = R.files.reduce((n, f) => n + f.add, 0), del = R.files.reduce((n, f) => n + f.del, 0);
    $("#f-review-meta").innerHTML = `${plural(R.files.length, "file")} · <span class="n-add">+${add}</span> <span class="n-del">−${del}</span> · ${d.pr_number ? `pull request #${d.pr_number} into ${esc(d.base)}` : `${esc(i.branch || "branch")} against ${esc(d.base)}`}${d.source === "the agent's last run" ? " · as of the agent’s last run" : ""}`;
    const chip = (cls, text, url = "", full = "") => `<${url ? `button data-href="${esc(url)}"` : "span"} class="rv-chip ${cls}"${full ? ` title="${esc(full)}"` : ""}>${esc(text)}</${url ? "button" : "span"}>`;
    const chips = [];
    const ran = checksSummary(i.events);
    if (ran) {   // click it for each check's command, result and output
      const [cls, text] = ran.failing ? ["bad", `${ran.failing} failing`]
        : ran.excused ? ["warn", `${ran.excused} already failing before this change`] : ["ok", `${ran.total} passed`];
      chips.push(`<button type="button" data-checks class="rv-chip ${cls}" title="See what each check ran and printed">${esc(`Factory checks: ${text}`)}</button>`);
    }
    const verdict = [...i.events].reverse().find((e) => e.kind === "review");
    if (verdict) chips.push(chip(/^request_changes/.test(verdict.message) ? "warn" : "ok", `Agent review: ${firstLine(verdict.message).slice(0, 90)}`, "", verdict.message));
    for (const c of d.checks) chips.push(chip(CHECK_STATE[c.state] || "wait", `CI ${c.name}: ${(c.state || "pending").replace(/_/g, " ")}`, c.url));
    if (d.pr_number && d.state === "open") chips.push(d.mergeable === true ? chip("ok", "Merges cleanly") : d.mergeable === false ? chip("bad", "Merge conflict") : chip("wait", "Checking whether it merges…"));
    if (d.state === "merged") chips.push(chip("ok", "Merged"));
    if (d.state === "closed") chips.push(chip("warn", "Pull request closed"));
    if (d.state === "branch") chips.push(chip("wait", "No pull request yet"));
    for (const l of i.linked_prs || []) chips.push(chip(l.error ? "bad" : "warn", `Also changes ${l.repo}${l.number ? ` (#${l.number}, review it on GitHub)` : ""}`, l.url));
    $("#f-review-status").innerHTML = chips.join("") + (d.error && d.diff ? `<span class="rv-chip warn" title="${esc(d.error)}">GitHub didn’t answer; showing the diff the agent saved</span>` : "");
    renderReviewBody();
    renderReviewFoot();
  }

  function renderReviewBody() {
    const body = $("#f-review-body");
    if (!R.data) return;
    const top = body.scrollTop;
    const shots = latestShots(R.item);
    const strip = shots.length ? `
      <div class="rv-shots">
        <h5>What the agent saw (${plural(shots.length, "screenshot")} from its last run)</h5>
        <div class="shots">${shots.map((a) => { const s = F.shots[a.key]; return `<button class="shot${R.shot === a.key ? " on" : ""}" data-shot="${esc(a.key)}" title="${esc(s?.page || a.name)}">${s ? (s.data ? `<img src="${s.data}" alt="Screenshot of ${esc(s.page || "the running app")}">` : "<span>unavailable</span>") : '<span class="spinner"></span>'}</button>`; }).join("")}</div>
        ${R.shot && F.shots[R.shot]?.data ? `<figure class="shot-big"><img src="${F.shots[R.shot].data}" alt=""><figcaption>${esc(F.shots[R.shot].page || "")} ${esc(F.shots[R.shot].size || "")}</figcaption></figure>` : ""}
      </div>` : "";
    const diff = R.files.length ? R.files.map((f, n) => diffFileHtml(f, n)).join("")
      : `<div class="f-quiet">${R.data.error && !R.data.diff ? `Couldn’t load the changes: ${esc(R.data.error)}` : "No changes to show."}</div>`;
    body.innerHTML = strip + diff + (R.data.truncated ? '<div class="f-quiet">This is a large change; only the first part is shown. Open it on GitHub for the rest.</div>' : "");
    body.scrollTop = top;
    const draft = $("#rv-draft-text");
    if (draft) { draft.focus(); draft.setSelectionRange(draft.value.length, draft.value.length); }
  }

  /** Left/right arrow on the review screen, once a screenshot has been clicked open: show the
   *  one before or after it. Like the strip itself, it stops at either end. Returns true when
   *  the key was used. */
  function stepShot(e) {
    const dir = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (!dir || e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return false;
    if ($("#f-review-modal").hidden || !R.data || !R.shot) return false;
    if ($$(".modal").some((m) => !m.hidden && m.id !== "f-review-modal")) return false;   // a dialog on top of the review has the keyboard
    if (e.target.closest?.("textarea, input, select, [contenteditable]")) return false;   // the arrows move the caret there
    const keys = latestShots(R.item).map((a) => a.key);
    const at = keys.indexOf(R.shot);
    if (at < 0) return false;
    e.preventDefault();
    const next = keys[at + dir];
    if (!next) return true;   // already at the first or the last one
    const scrolled = $("#f-review-body .shots")?.scrollLeft || 0;
    R.shot = next;
    renderReviewBody();
    // The repaint rebuilt the strip: put it back where it was, then bring the new one into view.
    const strip = $("#f-review-body .shots"), on = strip && $(".shot.on", strip);
    if (!on) return true;
    strip.scrollLeft = scrolled;
    const a = strip.getBoundingClientRect(), b = on.getBoundingClientRect();
    if (b.left < a.left) strip.scrollLeft -= a.left - b.left;
    else if (b.right > a.right) strip.scrollLeft += b.right - a.right;
    return true;
  }

  function renderReviewFoot() {
    const i = R.item, d = R.data;
    if (!d) return;
    const n = R.comments.length;
    let primary = "";
    const [opening, sending] = [`pr:${i.item_id}`, `rework:${i.item_id}`];   // what reviewAction() runs the two under: while one is, the other waits
    if (i.awaiting_approval) primary = actionBtn(opening, { cls: "btn btn-primary", attrs: 'data-rv="open-pr"', html: "Open pull request", busy: "Opening…", off: F.busy.has(sending) });
    else if (i.status === "IN_REVIEW" && d.pr_number && d.state === "open") {
      const opt = (v, label) => `<option value="${v}" ${R.method === v ? "selected" : ""}>${label}</option>`;
      primary = `<select id="f-review-method" aria-label="How to merge">${opt("squash", "Squash and merge")}${opt("merge", "Merge commit")}${opt("rebase", "Rebase and merge")}</select>
        <button class="btn btn-primary" data-rv="merge" ${d.mergeable === false ? `disabled title="It conflicts with ${d.base ? esc(d.base) : "the base branch"}"` : ""}>Merge pull request</button>`;
    }
    // Merging is a two-step: the footer turns into a question, then shows the merge under way.
    if (R.confirmMerge && primary) {
      const how = { squash: "Squash and merge", merge: "Merge", rebase: "Rebase and merge" }[R.method] || "Merge";
      $("#f-review-foot").innerHTML = `<div class="rv-actions rv-confirm">
        <div><strong>${how} pull request #${d.pr_number} into ${esc(d.base)}?</strong><span class="muted">${R.merging ? "Merging on GitHub. This takes a few seconds…" : `${ref(i.item_id)} is marked done and its issue is closed.`}</span></div>
        <span class="spacer"></span>
        <button class="btn btn-secondary" data-rv="cancel-merge" ${R.merging ? "disabled" : ""}>Cancel</button>
        <button class="btn btn-primary" data-rv="merge" ${R.merging ? "disabled" : ""}>${R.merging ? '<span class="spinner"></span>Merging…' : "Yes, merge it"}</button></div>`;
      return;
    }
    $("#f-review-foot").innerHTML = canComment()
      ? `<textarea id="f-review-text" rows="2" placeholder="${n ? "Anything to add to your line comments? (optional)" : "Click a line number to comment on that line, or say here what should change…"}">${esc(R.text || "")}</textarea>
         <div class="rv-actions"><span class="muted">${n ? `${plural(n, "line comment")} will go to the agent` : ""}</span><span class="spacer"></span>
           ${actionBtn(sending, { cls: "btn btn-secondary", attrs: 'data-rv="request"', html: "Request changes", busy: "Sending…", off: F.busy.has(opening) })}${primary}</div>`
      : `<div class="rv-actions"><span class="muted">${i.status === "IN_REVIEW" ? "This item has been reworked as many times as the project allows." : `This item is ${(STATUS_LABEL[i.status] || i.status).toLowerCase()}; there is nothing to decide here.`}</span><span class="spacer"></span>${primary}</div>`;
  }

  async function reviewAction(action) {
    if (R.busy) return;
    if (action === "cancel") { R.draft = null; return void renderReviewBody(); }
    if (action === "cancel-merge") { R.confirmMerge = false; return void renderReviewFoot(); }
    if (action === "add") {
      const text = (R.draft?.text || "").trim();
      if (!text) return;
      const [fi, ri] = R.draft.at.split(":").map(Number);
      const f = R.files[fi], r = f.rows[ri];
      R.comments.push({ at: R.draft.at, path: f.path, line: r.m ?? r.n, removed: r.t === "del", code: r.text, text });
      R.draft = null;
      renderReviewBody();
      return void renderReviewFoot();
    }
    const done = (message) => { closeModals(); toast(message, "success"); refresh(); };
    R.busy = true;
    try {
      if (action === "request") {
        const text = (R.text || "").trim();
        if (!text && !R.comments.length) return void toast("Comment on a line, or say what should change.", "error");
        const lines = R.comments.map((c) => `- \`${c.path}:${c.line}\`${c.removed ? " (a removed line)" : ""} \`${c.code.trim().slice(0, 140)}\`: ${c.text}`);
        const feedback = [text, lines.length ? `Comments on specific lines:\n${lines.join("\n")}` : ""].filter(Boolean).join("\n\n");
        await act(`rework:${R.id}`, async () => {
          await call("factory_tell_agent", R.pid, R.id, feedback, false);
          done(`${ref(R.id)} is queued for an agent to rework`);
        });
      } else if (action === "open-pr") {
        await act(`pr:${R.id}`, async () => {
          const r = await call("factory_open_pr", R.pid, R.id);
          done(`Opened pull request #${r.pr_number}`);
          world?.celebrate();
        });
      } else if (action === "merge") {
        if (!R.confirmMerge) { R.confirmMerge = true; return void renderReviewFoot(); }
        R.merging = true;
        renderReviewFoot();
        await call("factory_merge", R.pid, R.id, R.method || "squash");
        done(`Merged pull request #${R.data.pr_number}`);
        world?.celebrate();
        loadBacklog(true);
      }
    } catch { R.confirmMerge = R.merging = false; renderReviewFoot(); } finally { R.busy = R.merging = false; }
  }

  // ---------------------------------------------------------------- actions
  /** ⌘N: jump to the board's "describe what you want" box. From Home it only knows where to go
   *  when there is a single project. */
  function compose() {
    const only = F.overview?.projects.length === 1 ? F.overview.projects[0].id : null;
    const pid = F.project || only;
    if (!pid) return;
    if (F.project !== pid) selectProject(pid);
    else if (F.tab !== "board") setTab("board");
    setTimeout(() => $("#f-describe-input")?.focus(), 0);
  }

  function selectProject(id, tab = "board") {
    closeDrawer();
    F.project = id || null;
    F.tab = tab;
    F.tabMenu = F.colMenu = false;
    F.board = F.done = F.activity = F.backlog = null;
    F.backlogSettled = F.backlogWhole = false;
    F.boardKnown = null;
    F.settingsFor = null;
    delete F.sig.body;
    renderSidebar();
    renderShell();
    if (F.project) setTab(tab);
  }

  function setTab(tab) {
    if (!F.project) return;
    // Another tab: the item panel goes, since what it shows is picked out nowhere in the new one. It goes
    // before anything is drawn, because the tab bar and the board lay themselves out by the width they have.
    // A column's "See all" view belongs to the board, and showing the same tab again changes nothing.
    const shown = (t) => (t === "all" ? "board" : t);
    if (shown(tab) !== shown(F.tab)) closeDrawer();
    F.tab = tab;
    F.tabMenu = F.colMenu = false;
    F.settingsFor = null;
    delete F.sig.body;
    renderHeader();
    // The panel is still open only when the tab is the same one, and then its chat goes on.
    if (tab !== "assistant" && !(F.item && F.drawerTab === "chat")) window.Assistant?.hide();
    if (tab === "assistant") window.Assistant?.show(F.project, $("#f-body"));
    else if (tab === "board") { renderBoard(); loadBoard(); loadBacklog(); }
    else if (tab === "all") { renderAll(); loadAll(); }      // a column's "See all" view (F.all), not a tab of its own
    else if (tab === "activity") { renderActivity(); loadActivity(); }
    else renderSettings();
  }

  function openIssue(queue = true, draft = null) {
    const p = project();
    if (!p) return;
    // "Write it myself" with something already typed in the box: keep those words.
    const typed = draft ? "" : ($("#f-describe-input")?.value.trim() || "");
    $("#f-issue-queue").checked = queue;
    setIssueKind(draft?.kind || "task");
    $("#f-issue-name").value = draft?.title || "";
    $("#f-issue-body").value = draft?.body || typed;
    F.issueFromDescribe = !!draft || !!typed;
    // The dependency field starts empty, or with what the draft names among the issues it offers.
    const wanted = new Set(p.can_depend && Array.isArray(draft?.depends_on) ? draft.depends_on.map(String) : []);
    F.issueDeps = depChoices().filter((c) => wanted.has(c.id));
    $("#f-issue-deps").hidden = !p.can_depend;
    $("#f-issue-deps-input").value = "";
    renderDeps();
    // The target branch always starts empty: the issue is worked against the project's base branch unless one is typed.
    $("#f-issue-target").value = "";
    $("#f-issue-target").placeholder = `${p.base_branch || "main"} (the project's base branch)`;
    const where = `${TRACKER_LABEL[p.tracker_type] || p.tracker_type} for ${p.id} (${repoShort(p.repo_url)})`;
    $("#f-issue-title").textContent = draft?.model_id ? "Check the draft" : "New issue";
    setTimeout(() => $("#f-issue-name").focus(), 0);
    $("#f-issue-lede").textContent = draft?.model_id
      ? `Drafted from your description by ${draft.model_id}. Edit anything, then file it to ${where}.`
      : `Written to ${where}. The factory reads it from there, so it's the same issue everywhere.`;
    openModal("#f-issue-modal");
  }

  // ---- The issue form's dependency field: the open issues the new one waits for.
  /** The issues the field offers: what is on the board and neither finished nor cancelled, then the
   *  backlog the board lists (none when the tracker lists no backlog). */
  function depChoices() {
    const seen = new Set();
    const onBoard = (F.board?.items || []).filter((i) => !["DONE", "CANCELLED"].includes(i.status)).map((i) => ({ id: String(i.item_id), title: i.title || "" }));
    const waiting = (F.backlog?.supported ? F.backlog.issues : []).map((i) => ({ id: String(i.id), title: i.title || "" }));
    return [...onBoard, ...waiting].filter((c) => !seen.has(c.id) && seen.add(c.id));
  }

  /** The choices that match what is typed, a number or part of a title, without the ones already chosen.
   *  An issue whose number is the one typed comes first, then numbers that start with it. */
  function depMatches() {
    const typed = $("#f-issue-deps-input").value.trim().toLowerCase();
    const number = typed.replace(/^#/, "");
    const chosen = new Set(F.issueDeps.map((d) => d.id));
    const rank = (c) => {
      const id = c.id.toLowerCase();
      return id === number ? 0 : id.startsWith(number) ? 1 : id.includes(number) ? 2 : c.title.toLowerCase().includes(typed) ? 3 : -1;
    };
    return depChoices().filter((c) => !chosen.has(c.id)).map((c) => [rank(c), c]).filter(([r]) => r >= 0)
      .sort((x, y) => x[0] - y[0]).map(([, c]) => c);
  }

  /** Draw the chosen issues as chips and, with `open`, the list of matches under the input. */
  function renderDeps(open = false) {
    $("#f-issue-deps-chosen").innerHTML = F.issueDeps.map((d) =>
      `<span class="f-dep" role="listitem" data-dep="${esc(d.id)}"><span class="f-id">${esc(ref(d.id))}</span><span class="t">${esc(d.title || "(untitled)")}</span>`
      + `<button type="button" data-dep-remove="${esc(d.id)}" aria-label="Remove ${esc(ref(d.id))}" title="Remove">${IC.close}</button></span>`).join("");
    renderDepList(open);
  }

  /** The list of matches alone: the chips are left as they are, so that one being clicked is still there for the click. */
  function renderDepList(open) {
    const input = $("#f-issue-deps-input"), list = $("#f-issue-deps-list");
    const matches = open ? depMatches() : [];
    F.depActive = Math.max(0, Math.min(F.depActive, matches.length - 1));
    list.innerHTML = matches.map((c, n) =>
      `<div class="f-dep-opt${n === F.depActive ? " active" : ""}" role="option" id="f-dep-opt-${n}" aria-selected="${n === F.depActive}" data-dep-pick="${esc(c.id)}">`
      + `<span class="f-id">${esc(ref(c.id))}</span><span class="t">${esc(c.title || "(untitled)")}</span></div>`).join("")
      || `<div class="f-deps-none">${input.value.trim() ? "No open issue matches." : "No other open issues."}</div>`;
    list.hidden = !open;
    // Upward when the form has no room for it under the input and has room above.
    const card = input.closest(".modal-card").getBoundingClientRect(), at = input.getBoundingClientRect(), need = list.offsetHeight + 12;
    list.classList.toggle("up", open && card.bottom - at.bottom < need && at.top - card.top >= need);
    input.setAttribute("aria-expanded", String(open));
    if (matches.length) input.setAttribute("aria-activedescendant", `f-dep-opt-${F.depActive}`);
    else input.removeAttribute("aria-activedescendant");
    $(".f-dep-opt.active", list)?.scrollIntoView({ block: "nearest" });
  }

  function pickDep(id) {
    const choice = depChoices().find((c) => c.id === id);
    if (choice && !F.issueDeps.some((d) => d.id === id)) F.issueDeps.push(choice);
    $("#f-issue-deps-input").value = "";
    F.depActive = 0;
    renderDeps();
  }

  function removeDep(id) {
    F.issueDeps = F.issueDeps.filter((d) => d.id !== id);
    renderDeps();
  }

  /** Keys in the field's input: the arrows move through the matches, Enter chooses one (and never files
   *  the issue), Escape closes the list rather than the form, Backspace in an empty input takes the last chip off. */
  function depKey(e) {
    const input = e.target, list = $("#f-issue-deps-list");
    const rows = list.hidden ? [] : $$("[data-dep-pick]", list);
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (rows.length) F.depActive = (F.depActive + (e.key === "ArrowDown" ? 1 : rows.length - 1)) % rows.length;
      renderDepList(true);
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (rows[F.depActive]) pickDep(rows[F.depActive].dataset.depPick);
    } else if (e.key === "Escape" && !list.hidden) {
      e.stopPropagation();
      renderDepList(false);
    } else if (e.key === "Backspace" && !input.value && F.issueDeps.length) {
      removeDep(F.issueDeps[F.issueDeps.length - 1].id);
    }
  }

  /** The board's box: plain words in, an issue draft out, for the person to check and file. */
  async function describeTask() {
    const input = $("#f-describe-input");
    const text = input?.value.trim();
    if (!text || F.busy.has("describe")) return;
    const button = $("#f-describe-go");
    F.busy.add("describe");
    button.disabled = input.disabled = true;
    button.innerHTML = '<span class="spinner"></span>Drafting…';
    let draft;
    try { draft = await api().assistant_draft_issue(F.project, text); }
    catch (e) {
      // No model, no problem: the form still works, with their words as the description.
      toast(`Couldn't draft it (${errMsg(e)}). Write the title yourself.`, "error");
      draft = { title: "", body: text, kind: "task" };
    } finally {
      F.busy.delete("describe");
      if (button.isConnected) { button.disabled = input.disabled = false; button.innerHTML = "Draft issue <kbd>⌘N</kbd>"; }
    }
    openIssue(true, draft);
  }

  function setIssueKind(kind) {
    F.issueKind = kind;
    const p = project();
    $$("#f-issue-kind [data-kind]").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.kind === kind)));
    const prd = kind === "prd";
    $("#f-issue-body-label").textContent = prd ? "Requirements" : "Description";
    $("#f-issue-body").placeholder = prd
      ? "Describe the feature: who it's for, what it must do, and what's out of scope."
      : "What should change, and how will you know it works?";
    $("#f-issue-hint").textContent = prd
      ? `A planning agent breaks this into sub-tasks with dependencies. ${p?.auto_approve_plans ? "They start automatically." : "They wait for you to approve the plan."}`
      : "One agent takes it from here to a pull request.";
    const queue = $("#f-issue-queue").checked;
    $("#f-issue-queue-text").textContent = queue
      ? `Labelled “${p?.trigger_label}” right away; an agent starts within a minute.`
      : "Saved to the board's Backlog column. Hand it over from there when you're ready.";
    $("#f-issue-submit").textContent = !queue ? "Save to backlog" : prd ? "Plan this PRD" : "Hand to agents";
  }

  async function submitIssue(e) {
    e.preventDefault();
    const button = $("#f-issue-submit");
    button.disabled = true;
    try {
      const queue = $("#f-issue-queue").checked;
      const p = project();
      const deps = p?.can_depend ? F.issueDeps.map((d) => d.id) : [];
      // A target branch is sent only when one is typed: without it the call is the six arguments it always was.
      const branch = $("#f-issue-target").value.trim();
      const made = await call("factory_create_issue", F.project, $("#f-issue-name").value, $("#f-issue-body").value, F.issueKind === "prd", queue, deps,
        ...(branch ? [branch] : []));
      closeModals();
      if (F.issueFromDescribe) { F.describe[F.project] = ""; const box = $("#f-describe-input"); if (box) { box.value = ""; window.CA.autosize(box); } }
      // An issue missing one of its links is filed but not handed over: say which link, and why. So is one
      // the tracker would not label once its links were set.
      const unlinked = made.unlinked || [];
      const why = unlinked.length ? `it could not be set to depend on ${unlinked.map((u) => `${ref(u.id)} (${u.reason})`).join(", ")}`
        : queue && made.queued === false ? `the “${p?.trigger_label}” label could not be added${made.refused ? ` (${made.refused})` : ""}` : "";
      if (why) toast(`Filed ${ref(made.item_id)}, but it was not handed to the agents: ${why}.${p?.has_backlog ? " It is in the backlog." : ""}`, "error");
      else {
        toast(queue ? `Filed ${ref(made.item_id)} and queued it` : `Filed ${ref(made.item_id)} in the backlog`, "success");
        world?.spark($("#f-describe-go"), "ok", 24);
      }
      if (F.tab !== "board") setTab("board");
      await Promise.all([loadBoard(), queue && !why ? null : loadBacklog(true)]);
      loadOverview();
    } catch { /* shown */ } finally { button.disabled = false; }
  }

  async function submitFix(e) {
    e.preventDefault();
    const [pid, id] = [F.itemProject, F.item];
    try {
      const remember = $("#f-fix-remember").checked;
      const r = await call("factory_tell_agent", pid, id, $("#f-fix-text").value, remember);
      closeModals();
      toast(`${r.how === "note" ? `Note sent to the agent on ${ref(id)}` : `${ref(id)} is queued for an agent`}${remember ? ", and added to the project’s instructions" : ""}`, "success");
      if (remember) { F.settingsFor = null; loadOverview(); }
      refresh();
    } catch { /* shown */ }
  }

  async function shellAction(action, el) {
    const p = project();
    const o = F.overview;
    if (action === "reload") return void retryConnection();
    if (action === "connect") return void openConnect();
    if (action === "setup") return void window.Setup?.open();
    if (action === "new-issue") return void openIssue();
    if (action === "dashboard") return void (o.dashboard_url && api().open_url(o.dashboard_url));
    if (action === "open-repo") return void api().open_url(p.repo_url);
    if (action === "open-hooks") return void api().open_url(`${p.repo_url.replace(/\.git$/, "")}/settings/hooks`);
    if (action === "copy-hook-url") { await copyText(F.hook?.url || ""); return void toast("Payload URL copied"); }
    if (action === "copy-hook-secret") {
      return void act("hook-secret", async () => { await copyText(await call("factory_copy_webhook_secret")); toast("Webhook secret copied"); });
    }
    if (action === "create-hook") {
      return void act("create-hook", async () => {
        el.disabled = true;
        try {
          const r = await call("factory_create_webhook", p.id);
          toast(r.ok ? (r.existing ? "The webhook is already set up on GitHub." : "Webhook created on GitHub.") : `Couldn't create it: ${r.error}`, r.ok ? "success" : "error");
        } finally { el.disabled = false; }
      });
    }
    if (action === "sync") {
      return void act("sync", async () => {
        const r = await call("factory_sync");
        toast(r.paused ? "The factory is paused, so nothing was started." : `Synced ${plural(r.synced || 0, "project")}, started ${plural(r.started || 0, "agent")}${r.reaped ? `, reassigned ${r.reaped}` : ""}.`, "success");
        await Promise.all([refresh(), F.tab === "board" || seeingAll("backlog") ? loadBacklog(true) : null]);
      });
    }
    if (action === "pause-all") {
      return void act("pause", async () => { await call("factory_pause", null, !o.paused); toast(o.paused ? "Factory resumed" : "Factory paused. Agents already working will finish."); await loadOverview(); });
    }
    if (action === "pause-project") {
      return void act("pause", async () => { await call("factory_pause", p.id, !p.paused); toast(p.paused ? `${p.id} resumed` : `${p.id} paused. Agents already working will finish.`); await loadOverview(); });
    }
    if (action === "remove-project") {
      const ok = await confirmDialog({
        title: `Remove ${p.id}?`,
        body: "The factory stops starting agents for this project. Nothing in the repo or tracker is deleted, and the chat's conversations stay on this Mac unless you tick the box below.",
        ok: "Remove project",
        option: { label: "Also delete this project's chat conversations from this Mac", checked: false },
      });
      if (!ok) return;
      const forget = $("#confirm-option").checked;
      return void act("remove", async () => {
        await call("factory_remove_project", p.id, false);
        // Only once the project is gone. It stays gone if the conversations can't be deleted: call() says why.
        const forgotten = forget && await call("assistant_forget_project", p.id).then(() => true, () => false);
        toast(forgotten ? `Removed ${p.id} and its chat conversations from this Mac` : `Removed ${p.id}`);
        F.project = null; await loadOverview(); selectProject(null);
      });
    }
  }

  // ---------------------------------------------------------------- wiring
  function wire() {
    $("#f-project-list").onclick = (e) => {
      if (e.target.closest("[data-connect]")) return void openConnect();
      const b = e.target.closest("[data-project]");
      if (b) selectProject(b.dataset.project);
    };

    $("#view-factory").addEventListener("click", (e) => {
      if (e.target.closest("[data-merge-all]")) return void mergeAll();
      if (e.target.closest("[data-stop-merge-all]")) return void stopMergeAll();
      const colToggle = e.target.closest("[data-col-toggle]");
      if (colToggle) return void toggleColumn(colToggle.dataset.colToggle);
      if (e.target.closest("[data-col-menu]")) return void toggleColMenu();
      const drawerBtn = e.target.closest("[data-item-action]");
      if (drawerBtn) return void itemAction(drawerBtn.dataset.itemAction);
      const drawerTab = e.target.closest("[data-drawer-tab]");
      if (drawerTab) return void setDrawerTab(drawerTab.dataset.drawerTab);
      const toggle = e.target.closest("[data-event]");
      if (toggle) { const k = toggle.dataset.event; F.openEvents.has(k) ? F.openEvents.delete(k) : F.openEvents.add(k); return void renderDrawer(); }
      const planRow = e.target.closest("[data-plan-toggle]");
      if (planRow) return void togglePlanRow(planRow.dataset.planToggle, planRow.dataset.planIssue);
      const planRetry = e.target.closest("[data-plan-retry]");
      if (planRetry) { loadPlanIssue(planRetry.dataset.planRetry, true); return void renderDrawer(); }
      const art = e.target.closest("[data-artifact]");
      if (art) return void openArtifact(art.dataset.artifact);
      if (e.target.closest("[data-checks]")) return void openChecks(F.itemProject, F.item);
      const go = e.target.closest("[data-goto]");
      if (go) return void openItem(F.itemProject, go.dataset.goto);
      const href = e.target.closest("[data-href]");
      if (href) return void api().open_url(href.dataset.href);
      const link = e.target.closest(".dr-desc a[href], .plan-body a[href]");
      if (link) { e.preventDefault(); return void api().open_url(link.href); }
      if (e.target.closest("[data-tab-menu]")) return void toggleTabMenu();
      const tab = e.target.closest("[data-ftab]");
      if (tab) return void setTab(tab.dataset.ftab);
      const all = e.target.closest("[data-see-all]");
      if (all) { F.all = all.dataset.seeAll; return void setTab("all"); }
      const action = e.target.closest("[data-f]");
      if (action) return void shellAction(action.dataset.f, action);
      const rel = e.target.closest("[data-related]");
      if (rel) return void relatedAction(rel.dataset.related, rel);
      const tracker = e.target.closest("[data-tracker]");
      if (tracker) return void switchTracker(tracker.closest("form"), tracker.dataset.tracker);
      const bl = e.target.closest("[data-backlog]");
      if (bl) return void backlogAction(bl.dataset.backlog, bl.dataset.id);
      const blCard = e.target.closest("[data-backlog-card]");
      if (blCard) return void openBacklogIssue(blCard.dataset.backlogCard);
      const item = e.target.closest("[data-item]");
      if (item) {
        const pid = item.dataset.project || F.project;
        if (pid !== F.project) selectProject(pid);
        return void openItem(pid, item.dataset.item);
      }
      const proj = e.target.closest(".f-project[data-project]");
      if (proj) return void selectProject(proj.dataset.project);
      // A click on the board's empty space closes the drawer.
      if ((F.item || F.backlogItem) && !e.target.closest(".f-drawer") && e.target.closest(".board, .f-feed, .f-all")) closeDrawer();
    });
    $("#view-factory").addEventListener("change", (e) => {
      const w = e.target.dataset?.relatedWrite;
      if (w !== undefined && F.related.list[+w]) F.related.list[+w].writable = e.target.checked;
      if (e.target.dataset?.planPick) togglePlanPick(e.target.dataset.planPick, e.target.checked);
    });
    $("#f-review-modal").addEventListener("click", (e) => {
      const line = e.target.closest("[data-rv-line]");
      if (line) { R.draft = { at: line.dataset.rvLine, text: "" }; return void renderReviewBody(); }
      const del = e.target.closest("[data-rv-del]");
      if (del) { R.comments.splice(+del.dataset.rvDel, 1); renderReviewBody(); return void renderReviewFoot(); }
      const shot = e.target.closest("[data-shot]");
      if (shot) { R.shot = R.shot === shot.dataset.shot ? null : shot.dataset.shot; return void renderReviewBody(); }
      const action = e.target.closest("[data-rv]");
      if (action) return void reviewAction(action.dataset.rv);
      if (e.target.closest("[data-checks]")) return void openChecks(R.pid, R.id);
      const link = e.target.closest("[data-href]");
      if (link) api().open_url(link.dataset.href);
    });
    $("#f-checks-modal").addEventListener("click", (e) => {
      if (e.target.closest("[data-close-checks]") || e.target === e.currentTarget) $("#f-checks-modal").hidden = true;
    });
    $("#f-review-modal").addEventListener("input", (e) => {
      if (e.target.id === "rv-draft-text" && R.draft) R.draft.text = e.target.value;
      if (e.target.id === "f-review-text") R.text = e.target.value;
    });
    $("#f-review-modal").addEventListener("change", (e) => {
      if (e.target.id === "f-review-method") { R.method = e.target.value; R.confirmMerge = false; renderReviewFoot(); }
    });
    $("#f-review-modal").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && e.target.id === "rv-draft-text") { e.preventDefault(); reviewAction("add"); }
    });
    $("#f-review-github").onclick = () => { if (R.item?.pr_url) api().open_url(R.item.pr_url); };
    $("#view-factory").addEventListener("input", (e) => {
      const n = e.target.dataset?.relatedNote;
      if (n !== undefined && F.related.list[+n]) F.related.list[+n].note = e.target.value;
    });
    $("#view-factory").addEventListener("keydown", (e) => {   // Enter in the picker adds the repo; it must not save the form
      if (e.key === "Enter" && e.target.id === "f-related-input") { e.preventDefault(); relatedAction("add", e.target); }
    });
    $("#view-factory").addEventListener("submit", (e) => {
      // Not `e.target.id`: the form has a field named "id", and a form's named fields shadow its own properties.
      if (e.target.matches("#f-settings-form")) { e.preventDefault(); submitProject(e.target); }
    });

    $("#f-project-form").addEventListener("click", (e) => { const t = e.target.closest("[data-tracker]"); if (t) switchTracker($("#f-project-form"), t.dataset.tracker); });
    $("#f-project-form").addEventListener("click", (e) => { if (e.target.closest("[data-close]")) closeModals(); });
    $("#f-project-form").addEventListener("click", (e) => { const m = e.target.closest("[data-repo-mode]"); if (m && m.dataset.repoMode !== F.repoMode) setRepoMode($("#f-project-form"), m.dataset.repoMode); });
    // A new repo's name is a good default for the project's name.
    $("#f-project-form").addEventListener("input", (e) => {
      const form = $("#f-project-form");
      if (e.target.name === "id") form.dataset.named = "1";
      if (e.target.name === "repo_name" && !form.dataset.named) {
        form.elements.id.value = e.target.value.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 31);
      }
    });
    $("#f-issue-queue").onchange = () => setIssueKind(F.issueKind);
    $("#f-project-form").onsubmit = (e) => { e.preventDefault(); submitProject(e.target); };
    // The GitHub account picker lives in both project forms (the connect dialog and the Configuration tab).
    document.addEventListener("change", (e) => { if (e.target.name === "github_account") accountChanged(e.target); });
    document.addEventListener("change", (e) => { if (e.target.matches?.("select[data-model-pick]")) modelPicked(e.target); });
    // "No limit" and the monthly token budget are one setting: ticking the box empties the number, typing a number unticks it.
    document.addEventListener("change", (e) => {
      const number = e.target.name === "monthly_token_unlimited" && e.target.form?.elements.monthly_token_budget;
      if (!number) return;
      if (e.target.checked) number.value = ""; else number.focus();
    });
    document.addEventListener("input", (e) => {
      const box = e.target.name === "monthly_token_budget" && e.target.form?.elements.monthly_token_unlimited;
      if (box) box.checked = !e.target.value;
    });
    document.addEventListener("click", (e) => { const b = e.target.closest("[data-account]"); if (b) accountAction(b.dataset.account, b); });
    document.addEventListener("keydown", (e) => {   // Enter in the token box adds the account; it must not submit the form
      if (e.key === "Enter" && e.target.id === "f-account-token") { e.preventDefault(); accountAction("add", $('[data-account="add"]', e.target.closest("form"))); }
    });
    $("#f-issue-kind").onclick = (e) => { const b = e.target.closest("[data-kind]"); if (b) setIssueKind(b.dataset.kind); };
    $("#f-issue-form").onsubmit = submitIssue;
    const depInput = $("#f-issue-deps-input");
    depInput.addEventListener("input", () => { F.depActive = 0; renderDepList(true); });
    depInput.addEventListener("focus", () => renderDepList(true));
    depInput.addEventListener("click", () => renderDepList(true));
    depInput.addEventListener("blur", () => renderDepList(false));
    depInput.addEventListener("keydown", depKey);
    $("#f-issue-deps-list").addEventListener("mousedown", (e) => e.preventDefault());   // choosing with the mouse keeps the input focused
    $("#f-issue-deps").addEventListener("click", (e) => {
      const pick = e.target.closest("[data-dep-pick]"), remove = e.target.closest("[data-dep-remove]");
      if (pick) pickDep(pick.dataset.depPick);
      else if (remove) removeDep(remove.dataset.depRemove);
    });
    $("#f-issue-body").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) submitIssue(e); });
    $("#f-fix-form").onsubmit = submitFix;
    $("#f-fix-text").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) submitFix(e); });
    document.addEventListener("visibilitychange", () => { if (F.active && !document.hidden) refresh(); });
    // Clicking a notification brings the window forward; open the item it was about.
    window.addEventListener("focus", async () => {
      let about = null;
      try { about = await api().notification_clicked(); } catch { return; }
      if (!F.active || !about?.project || !about.item_id || !project(about.project)) return;
      closeModals();
      if (about.project !== F.project) selectProject(about.project);
      openItem(about.project, about.item_id);
    });
    // The menus of the collapsed tab control and of the board's collapsed "Columns" control: a click anywhere else closes one, and the arrow keys walk its entries.
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".f-tabpick")) closeTabMenu();
      if (!e.target.closest(".col-pick")) closeColMenu();
    });
    $("#f-main").addEventListener("keydown", (e) => {
      const step = { ArrowDown: 1, ArrowUp: -1 }[e.key];
      const menu = step && e.target.closest(".f-tabpick .menu, .col-pick .menu");
      const entries = menu ? $$("button", menu) : [];
      if (!entries.length) return;
      e.preventDefault();
      entries[(entries.indexOf(e.target) + step + entries.length) % entries.length].focus();
    });
    // The tab bar refits whenever the main panel's width changes: the item panel opening, its edge being dragged, the window resizing.
    if (window.ResizeObserver) new ResizeObserver(() => { if (!closeTabMenu()) fitTabs(); }).observe($("#f-tabs"));
    // So does the top of the Board tab: the "describe a task" box and the column switches.
    if (window.ResizeObserver) new ResizeObserver(fitBoard).observe($("#f-body"));
    wireResizer();
  }

  window.Factory = {
    /** The sidebar switched to Factory. */
    async enter() {
      F.active = true;
      if (!F.hiddenCols) { const saved = window.CA.S.settings?.ui?.hidden_columns; F.hiddenCols = new Set(Array.isArray(saved) ? saved : []); }   // the columns left switched off last time
      if (!F.overview) {
        $("#f-offline").hidden = $("#f-onboard").hidden = $("#f-main").hidden = true;
        $("#f-loading").hidden = false;
      }
      startPolling();
      const first = !F.overview;
      await loadOverview();
      if (!F.active) return;
      const projects = F.overview?.projects || [];
      // With a single project there's nothing to choose between: go to its board.
      if (first && projects.length === 1) selectProject(projects[0].id);
      else if (F.project) setTab(F.tab);
    },
    leave() { F.active = false; stopPolling(); window.Assistant?.hide(); },
    /** Escape: close the open tab or "Columns" menu, or else the drawer. */
    escape() { return closeTabMenu() || closeColMenu() || closeDrawer(); },
    /** Keyboard shortcuts while the Factory is showing. Returns true when handled. */
    key(e, mod) {
      if (stepShot(e)) return true;   // the review screen: ← and → step through the screenshots
      if (!mod || e.shiftKey) return false;
      const k = e.key.toLowerCase();
      if (["1", "2", "3", "4", "5"].includes(k)) {   // never let these reach the hidden Tasks tabs
        e.preventDefault();
        const tab = ["board", "assistant", "activity", "settings"][+k - 1];
        if (F.project && tab) setTab(tab);
        return true;
      }
      if (k === "n") {   // jump to the "describe a task" box
        e.preventDefault();
        compose();
        return true;
      }
      if (k === "r") { e.preventDefault(); refresh(); return true; }
      return false;
    },
    /** Fill the Settings dialog's GitHub accounts list. */
    accounts(el) { return renderAccountList(el); },
    /** Something outside the board filed or changed work: reload it now. */
    refresh() { return F.active ? refresh() : undefined; },
    /** Show an item's chat: its panel, on the Chat tab. */
    openItemChat,
    /** Keep the sidebar badge fresh while the Tasks side is showing. */
    async peek() {
      try {
        const o = await api().factory_overview();
        const n = o.working?.length || 0;
        void n;
      } catch { /* not connected; no badge */ }
    },
  };

  wire();
})();
