// The Factory's Assistant tab: a chat about one project's code, answered by a
// Bedrock model in the user's own account (desktop/assistant_api.py). The model
// can check the repo out on this Mac, read it, and run commands the user approves.
(() => {
  "use strict";

  const { $, $$, esc, api, call, toast, errMsg, ICONS, autosize, openModal, closeModals } = window.CA;

  const TOOL = {
    factory_items: { label: "Read the board", icon: "tool" },
    factory_item: { label: "Read item", icon: "tool" },
    checkout: { label: "Checked out", icon: "pr" },
    list_files: { label: "Listed", icon: "folder" },
    read_file: { label: "Read", icon: "file" },
    search: { label: "Searched for", icon: "file" },
    run_command: { label: "Ran", icon: "terminal" },
    process_output: { label: "Checked output of", icon: "terminal" },
    stop_process: { label: "Stopped", icon: "terminal" },
    open_url: { label: "Opened", icon: "globe" },
    check_page: { label: "Checked the page", icon: "globe" },
    project_settings: { label: "Read the project's settings", icon: "tool" },
    create_issue: { label: "Filed issue", icon: "pr" },
    tell_agent: { label: "Sent to the agent", icon: "pr" },
    close_issue: { label: "Closed issue", icon: "pr" },
    request_changes: { label: "Sent back to the agent", icon: "pr" },   // older conversations
    write_file: { label: "Wrote", icon: "file" },
    edit_file: { label: "Edited", icon: "file" },
    push: { label: "Pushed", icon: "pr" },
  };

  const A = {
    project: null, item: "",   // item: the work item this chat is about, or "" for the project's chat
    shown: false, info: null, given: null,
    events: [], v: 0, running: false, timer: null,
    open: new Set(),      // expanded tool rows
    answered: new Set(),  // approvals already clicked
    models: null,         // assistant_models(): { models, error }, the list a project's model picker offers
    model: null,          // the assistant's own model id, "" while it follows the default; null until the chat has opened
    defaultModel: "",     // what it uses with none chosen: the agents' model
    customModel: false,   // "Other model id…" chosen: a text box sits next to the picker
    suggestions: null,
    drafts: {},           // chat -> unsent text
    attached: {},         // chat -> screenshots waiting to go with the next message: [{ name, data }], data a data URL
    attaching: Promise.resolve(),   // settles when every picked, pasted or dropped file has been read
    shots: new Map(),     // image id -> the <img> showing it, kept so re-renders don't reload it
    // The History view, shown in place of the conversation: `list` is the rows it shows (null while they load):
    // what assistant_history() returned, or with a `query` in the search box what assistant_history_search()
    // found for it. The first of them is the conversation the person is in, once something was said in it: it
    // has `current` set, and its row only goes back to it. In the project's chat that search also finds
    // conversations of the project's work items: such a row has the item's id as its `item_id`, and is renamed,
    // deleted and opened in that item's chat (pastItem).
    // `total` is how many past conversations the chat has, found or not (null while that is not known): what
    // Clear history deletes, so neither an item's result nor the current conversation is counted. `error` is why
    // the rows couldn't be read, `asked` counts the reads so that only the latest one is shown, and `timer` is
    // the pause before a search for what is being typed.
    // `opening` holds the chats that have an assistant_history_open call in flight. `renaming` is the id of the
    // conversation whose title is a text box, and `saving` the ids whose new title is on its way to the backend.
    history: { open: false, list: null, total: null, query: "", timer: 0, error: "", asked: 0, scroll: null, opening: new Set(), renaming: null, saving: new Set() },
    // The side chat, shown in place of the conversation and the composer while it is open: a second conversation,
    // opened from the main one to ask a follow-up about it (assistant_side_open). `id` names it in every call
    // after that, and `project` and `item` are the chat it was opened from, kept for closing it once the page
    // has gone on to another. `events`, `v`, `running` and `timer` are its own, as the main chat's above are the
    // main chat's, which goes on being polled and drawn underneath. `opening` is true while it is being opened,
    // `scroll` is where the main conversation was scrolled to, and `worked` says that the main chat was seen
    // answering while the side chat was open. `quote` is the passage of the main conversation it was opened
    // about, "" when it is about the whole of it.
    side: { open: false, opening: false, id: "", project: null, item: "", events: [], v: 0, running: false, timer: 0, scroll: null, worked: false, quote: "" },
    // The passage highlighted in the main conversation, which a side chat can be opened about. `text` is taken
    // when the selection is made (pickChanged), not when a button is pressed. `held` says that it is kept though
    // the selection is no longer on screen: a repaint of the conversation took it and it could not be put back,
    // or a button was pressed, which can collapse it. `dragging` is true while the mouse is still selecting.
    pick: { text: "", held: false, dragging: false },
  };
  const chatKey = (project = A.project, item = A.item) => `${project}#${item || ""}`;

  /** Take in what a poll brought: of the main chat, or with `into` of the side chat (A.side). */
  function merge(update, into = A) {
    for (const e of update.events) {
      const at = into.events.findIndex((x) => x.id === e.id);
      if (at >= 0) into.events[at] = e; else into.events.push(e);
    }
    into.v = update.v;
    into.running = update.running;
  }

  // ---------------------------------------------------------------- screenshots
  // Attached by pasting, dropping or picking a file, and sent with the message as image input for the
  // model. Bedrock takes PNG, JPEG, GIF and WebP up to 3.75 MB each; anything else the webview can
  // draw, and anything bigger (a Retina screenshot easily is), is redrawn smaller here first.
  const SHOT = { max: 4, bytes: 3_750_000, edge: 2560, types: ["image/png", "image/jpeg", "image/gif", "image/webp"] };
  const HISTORY_BUSY = "The assistant is still answering, or a command is waiting for your OK. Stop it or let it finish, then open another conversation.";
  const HISTORY_TITLE = 120;   // the longest title assistant_history_rename takes
  const HISTORY_PAUSE = 200;   // ms without a keystroke before the History view searches for what was typed
  const HISTORY_ICON = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 5.7A5.5 5.5 0 1 1 2.8 9.9M2.9 2.6v3.2h3.2M8 5.2V8l1.9 1.3" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  // The arrow that leaves the History view for the chat: the one that leads back to the board from a column's "See all" list (IC.back in factory.js).
  const BACK_ICON = '<svg viewBox="0 0 16 16"><path d="M9.5 3.5 5 8l4.5 4.5" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  const SIDE_ICON = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2.6 2.75h6.3a1.1 1.1 0 0 1 1.1 1.1v3.8a1.1 1.1 0 0 1-1.1 1.1H5.6L3.4 10.6V8.75h-.8a1.1 1.1 0 0 1-1.1-1.1v-3.8a1.1 1.1 0 0 1 1.1-1.1Z" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/><path d="M12.4 6.25h1a1.1 1.1 0 0 1 1.1 1.1v3.4a1.1 1.1 0 0 1-1.1 1.1h-.8v1.75l-2-1.75H8.2" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  const SIDE_EMPTY = "This side chat has read the main chat up to now, and answers from it and from the code. It only reads, and nothing said here is added to the main chat or interrupts it. Closing it brings you back to the main chat; what was said here is not kept.";
  // The same, for a side chat that was opened about a passage highlighted in the main chat (A.side.quote).
  const SIDE_EMPTY_QUOTE = "This side chat is about the text you highlighted, quoted above. It has read the main chat up to now as well, and answers from both and from the code. It only reads, and nothing said here is added to the main chat or interrupts it. Closing it brings you back to the main chat; what was said here is not kept.";
  const SIDE_ASK = { chat: "Ask a follow-up about the main chat…", quote: "Ask about the highlighted text…" };   // the side chat's composer
  const MODEL_CHEVRON = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6.25 4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  const MODEL_OTHER = "__other";   // the list's "Other model id…": not a model id
  const SHOT_ICON = '<svg viewBox="0 0 16 16"><rect x="2" y="3" width="12" height="10" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.4"/><circle cx="5.75" cy="6.5" r="1.1" fill="currentColor"/><path d="m2.5 11.5 3.5-3 2.5 2 2-1.75 3 2.75" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/></svg>';
  const attached = (key = chatKey()) => A.attached[key] || (A.attached[key] = []);
  const dataBytes = (url) => Math.floor((url.length - url.indexOf(",") - 1) * 3 / 4);

  const readFile = (file) => new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });

  const decode = (url) => new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("That isn't an image."));
    img.src = url;
  });

  /** A file as a data URL the assistant accepts: untouched when it already fits, otherwise redrawn. */
  async function prepare(file) {
    const url = await readFile(file);
    const img = await decode(url);
    const scale = Math.min(1, SHOT.edge / Math.max(img.naturalWidth, img.naturalHeight));
    if (scale === 1 && file.size <= SHOT.bytes && SHOT.types.includes(file.type)) return url;
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(img.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(img.naturalHeight * scale));
    const ctx = canvas.getContext("2d");
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
    let out = canvas.toDataURL("image/png");
    if (dataBytes(out) > SHOT.bytes) {
      ctx.globalCompositeOperation = "destination-over";   // JPEG has no transparency: white behind it
      ctx.fillStyle = "#fff";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      out = canvas.toDataURL("image/jpeg", 0.85);
    }
    if (dataBytes(out) > SHOT.bytes) throw new Error("That image is too large.");
    return out;
  }

  async function attach(files, key) {
    const images = files.filter((f) => f.type.startsWith("image/"));
    if (images.length < files.length) toast("Only images can be attached.", "error");
    for (const file of images) {
      const name = file.name || "Screenshot";
      if (attached(key).length >= SHOT.max) { toast(`A message takes at most ${SHOT.max} screenshots.`, "error"); break; }
      try { attached(key).push({ name, data: await prepare(file) }); }
      catch { toast(`${name} couldn't be attached. Use a PNG, JPEG, GIF or WebP image.`, "error"); }
      if (key === chatKey()) renderAttached();
    }
  }

  /** Attach files to the chat that is open now. One batch at a time, so the limit holds and Send can wait for it. */
  function addFiles(fileList) {
    const files = [...fileList], key = chatKey();
    A.attaching = A.attaching.then(() => attach(files, key));
    return A.attaching;
  }

  function renderAttached() {
    const el = $("#as-attached");
    if (!el) return;
    const list = attached();
    el.hidden = !list.length;
    el.innerHTML = list.map((a, n) => `
      <span class="as-shot" title="${esc(a.name)}">
        <img src="${a.data}" alt="${esc(a.name)}">
        <button type="button" data-unattach="${n}" aria-label="Remove ${esc(a.name)}" title="Remove">${ICONS.x}</button>
      </span>`).join("");
  }

  function shotImage(id, name, url) {
    const img = new Image();
    img.className = "msg-shot";
    img.alt = img.title = name || "Screenshot";
    if (url) img.src = url;
    A.shots.set(id, img);
    return img;
  }

  /** The screenshots sent with a message. hydrateShots() swaps the real pictures in after each render. */
  function shotsHtml(e) {
    if (!e.images?.length) return "";
    return `<div class="msg-shots${e.text ? " with-text" : ""}">${e.images.map((i) =>
      `<img class="msg-shot" data-shot="${esc(i.id)}" data-name="${esc(i.name)}" alt="${esc(i.name)}">`).join("")}</div>`;
  }

  function hydrateShots(root) {
    const project = A.project, item = A.item;
    root.querySelectorAll("img[data-shot]").forEach((slot) => {
      const id = slot.dataset.shot;
      let img = A.shots.get(id);
      if (!img) {
        img = shotImage(id, slot.dataset.name);
        api().assistant_image(project, id, item).then((url) => { img.src = url; }, () => {
          img.classList.add("broken");
          img.alt = `${img.alt} (no longer on this Mac)`;
        });
      }
      slot.replaceWith(img);
    });
  }

  // ---------------------------------------------------------------- render
  function toolHtml(e) {
    const def = TOOL[e.name] || { label: e.name, icon: "tool" };
    const state = e.state === "running" ? '<span class="tool-state"><span class="spinner"></span></span>'
      : e.state === "done" ? `<span class="tool-state ok" title="Succeeded">${ICONS.check}</span>`
      : e.state === "declined" ? '<span class="tool-state as-declined">not run</span>'
      : e.state === "stopped" ? '<span class="tool-state as-declined">stopped</span>'
      : `<span class="tool-state fail" title="Failed">${ICONS.x}</span>`;
    return `
      <div class="tool${A.open.has(e.id) ? " open" : ""}" data-tool="${e.id}">
        <button class="tool-head" type="button">
          <span class="tool-icon">${ICONS[def.icon] || ICONS.tool}</span>
          <span class="tool-name">${esc(e.state === "running" && e.name === "run_command" ? "Running" : e.state === "running" && e.name === "check_page" ? "Checking the page" : def.label)}</span>
          <span class="tool-summary">${esc(e.summary || "")}</span>
          ${state}${ICONS.chev}
        </button>
        <div class="tool-body">
          ${e.output ? `<pre class="${e.state === "failed" ? "fail" : ""}">${esc(e.output)}</pre>` : '<div class="muted">No output yet.</div>'}
        </div>
      </div>`;
  }

  /** A step waiting for the person's OK. The backend says what to show (e.ask). */
  function approvalHtml(e) {
    const sent = A.answered.has(e.id);
    const ask = e.ask || { title: "Allow this?", code: e.summary, ok: "Allow", no: "Don't" };
    const off = sent ? "disabled" : "";
    return `
      <div class="turn"><div class="as-approve">
        <b>${esc(ask.title)}</b>
        ${ask.heading || ask.markdown ? `<div class="as-issue">${ask.heading ? `<strong>${esc(ask.heading)}</strong>` : ""}${ask.markdown ? `<div class="md">${window.renderMarkdown(ask.markdown)}</div>` : ""}</div>` : ""}
        ${ask.code ? `<pre>${esc(ask.code)}</pre>` : ""}
        ${ask.note ? `<span class="muted">${esc(ask.note)}</span>` : ""}
        <div class="f-row-actions">
          <button class="btn btn-primary btn-sm" data-approve="once" data-id="${e.id}" ${off}>${esc(ask.ok || "Allow")}</button>
          ${ask.alt ? `<button class="btn btn-secondary btn-sm" data-approve="alt" data-id="${e.id}" ${off}>${esc(ask.alt)}</button>` : ""}
          ${ask.always ? `<button class="btn btn-secondary btn-sm" data-approve="always" data-id="${e.id}" ${off}>Run everything in this chat</button>` : ""}
          <button class="btn btn-ghost btn-sm" data-approve="deny" data-id="${e.id}" ${off}>${esc(ask.no || "Don't")}</button>
        </div>
      </div></div>`;
  }

  function emptyHtml() {
    const chips = (A.suggestions || []).map((s) => `<button class="chip" data-suggest="${esc(s)}">${esc(s)}</button>`).join("");
    return `
      <div class="as-empty">
        <h3>${A.item ? "Ask about this item" : "Ask about this project"}</h3>
        <p>${A.item
          ? "This chat already knows the issue, its branch and its pull request. Ask about the code, or ask for a change: changes go to an agent in a cloud sandbox, which runs the checks and updates the pull request. It can also run the code on this Mac so you can try it. Anything that runs here or goes to an agent waits for your OK."
          : "Ask about the code and what the agents built, or describe work and it files it for them. Code is only changed by agents in cloud sandboxes; this Mac is for reading and trying things out. Commands and new work wait for your OK."}</p>
        <div class="as-chips">${chips}</div>
      </div>`;
  }

  /** A conversation's turns: the main chat's, or the side chat's when given its events and whether it is answering. */
  function convoHtml(events = A.events, running = A.running, empty = emptyHtml) {
    if (!events.length) return empty();
    let html = "";
    let tools = [];
    const flush = () => { if (tools.length) { html += `<div class="turn"><div class="tools">${tools.join("")}</div></div>`; tools = []; } };
    for (const e of events) {
      if (e.type === "tool" && e.state !== "pending") { tools.push(toolHtml(e)); continue; }
      flush();
      if (e.type === "tool") html += approvalHtml(e);
      else if (e.type === "user") html += `<div class="turn"><div class="msg-user">${shotsHtml(e)}${esc(e.text)}</div></div>`;
      else if (e.type === "text") html += `<div class="turn msg-agent"><div class="md">${window.renderMarkdown(e.text)}</div></div>`;
      else if (e.type === "error") html += `<div class="turn"><div class="dr-note bad">${esc(e.text)}</div></div>`;
      else html += `<div class="turn"><div class="as-note">${esc(e.text)}</div></div>`;
    }
    flush();
    const last = events[events.length - 1];
    const waiting = last.type === "tool" && last.state === "pending";
    if (running && !waiting && last.type !== "text") html += '<div class="turn"><span class="orbit-loader"><i></i><i></i><i></i></span></div>';
    return html;
  }

  function renderConvo(force = false) {
    const el = $("#as-convo");
    if (!el) return;
    syncSide();   // an open side chat says what the main chat is doing
    const html = convoHtml();
    if (!force && el.dataset.sig === String(html.length) + ":" + A.v) return;
    const pinned = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    el.dataset.sig = String(html.length) + ":" + A.v;
    const picked = pickBefore(el);   // the repaint takes the selection with the nodes it was in
    el.innerHTML = html;
    hydrateShots(el);
    pickAfter(el, picked);
    if (pinned || force) el.scrollTop = el.scrollHeight;
    placePick();
    const send = $("#as-send");
    if (send) { send.textContent = A.running ? "Stop" : "Send"; send.className = `btn btn-sm ${A.running ? "btn-secondary" : "btn-primary"}`; }
    const ws = $("#as-ws");
    if (ws && A.info) ws.hidden = !A.info.checked_out;
  }

  // ---------------------------------------------------------------- a picker's list
  /** The list a picker's button opens, drawn by the page: the chat's model picker (below), the setup wizard's
      (setup.js) and Settings' Default model (app.js), the last two through window.Assistant.pickList, all use it.
      A <select> will not do: the open list of one is the system's own menu, which the page can neither style nor
      scroll. This one is a child of <body> at a fixed place by the button, so nothing around the picker clips it,
      and it scrolls inside itself (.pick-list in styles.css).
        id       the list's id while it is open; its options' and its headings' ids start with it
        label    the list's accessible name
        button   () => the picker's button. Asked for each time, as a repaint may have put a new element there
        choices  () => { value, rows }: `rows` holds options ([value, label]) and groups of them
                 ({ heading, options }), top to bottom, and `value` is the option that is chosen
        choose   (value) => an option was chosen. The list has closed and the keyboard is on the button
        flip     the list may open above the button, when it does not fit under it and there is more room above
      Returns { isOpen, open, close, toggle, paint, label, buttonKey }: `toggle` is for a click on the button and
      `buttonKey` for a key on it, `label` is what the button says, and `paint` draws an open list again. */
  function pickList({ id, label, button, choices, choose, flip = false }) {
    let active = null;   // while the list is open, the value of the option the keyboard is on
    const el = () => document.getElementById(id);
    const flat = (rows) => rows.flatMap((row) => row.options || [row]);

    /** Draw the open list's rows, by the button there is now. It stays scrolled to where it was, and the
        keyboard stays on the option it was on if the list still has that one. */
    function paint() {
      const list = el();
      if (!list) return;
      const { value, rows } = choices();
      const values = flat(rows).map(([v]) => v);
      if (!values.includes(active)) active = values.includes(value) ? value : values[0];
      let n = 0;
      const option = ([v, text]) => `<div class="pick-opt${v === active ? " active" : ""}" role="option" id="${id}-opt-${n++}" aria-selected="${v === value}" data-value="${esc(v)}"><span class="t">${esc(text)}</span></div>`;
      const scrolled = list.scrollTop;
      list.innerHTML = rows.map((row, g) => (row.options
        ? `<div role="group" aria-labelledby="${id}-group-${g}"><div class="pick-head" id="${id}-group-${g}">${esc(row.heading)}</div>${row.options.map(option).join("")}</div>`
        : option(row))).join("");
      list.setAttribute("aria-activedescendant", list.querySelector(".pick-opt.active").id);
      if (!place()) return;
      list.scrollTop = scrolled;
      button().setAttribute("aria-expanded", "true");
      button().setAttribute("aria-controls", id);
    }

    /** Put the open list by the button: at least as wide as the button, inside the window, and no taller than
        the room the window has on that side of the button (--room: .pick-list in styles.css caps its height
        with it). It goes under the button, or with `flip` above it when it is too tall for the room under it and
        there is more room above. False, with the list closed, if the button is no longer on screen. */
    function place() {
      const list = el(), at = button()?.getBoundingClientRect();
      if (!list) return false;
      if (!at?.width || at.bottom <= 0 || at.top >= window.innerHeight) { close(); return false; }
      const gap = 5, edge = 8, below = window.innerHeight - at.bottom - gap - edge, above = at.top - gap - edge;
      let up = false;
      list.style.left = "0";   // measured with all the room, then moved
      list.style.minWidth = `${at.width}px`;
      if (flip) {
        const scrolled = list.scrollTop;
        list.style.removeProperty("--room");   // as tall as it is when nothing is in its way
        up = list.offsetHeight > below && above > below;
        list.style.setProperty("--room", `${Math.max(0, up ? above : below)}px`);
        list.scrollTop = scrolled;
      } else list.style.setProperty("--room", `${Math.max(0, below)}px`);
      list.style.top = up ? "auto" : `${at.bottom + gap}px`;
      list.style.bottom = up ? `${window.innerHeight - at.top + gap}px` : "auto";
      list.style.left = `${Math.max(edge, Math.min(at.left, window.innerWidth - edge - list.offsetWidth))}px`;
      return true;
    }
    const placeOpen = () => void place();
    /** Something under the list was scrolled, which may have moved the button: the list goes with it. */
    const scrolledUnder = (e) => { if (!el()?.contains(e.target)) place(); };

    /** Put the keyboard on an option of the open list and bring it into view: with its group's heading if it is
        the first of a group, and with the top or the bottom of the list if it is the first or the last option. */
    function setActive(option) {
      const list = el(), options = [...list.querySelectorAll(".pick-opt")];
      list.querySelector(".pick-opt.active")?.classList.remove("active");
      option.classList.add("active");
      active = option.dataset.value;
      list.setAttribute("aria-activedescendant", option.id);
      const heading = option.previousElementSibling?.matches(".pick-head") ? option.previousElementSibling : option;
      const top = option === options[0] ? 0 : heading.offsetTop;
      const bottom = option === options[options.length - 1] ? list.scrollHeight : option.offsetTop + option.offsetHeight;
      if (top < list.scrollTop) list.scrollTop = top;
      else if (bottom > list.scrollTop + list.clientHeight) list.scrollTop = bottom - list.clientHeight;
    }

    /** Open the list by the button, with the chosen option marked and in view, and the keyboard in the list. */
    function open() {
      if (!button() || el()) return;
      const list = document.createElement("div");
      list.id = id;
      list.className = "pick-list";
      list.tabIndex = -1;
      list.setAttribute("role", "listbox");
      list.setAttribute("aria-label", label);
      list.addEventListener("click", (e) => { const option = e.target.closest(".pick-opt"); if (option) chosen(option.dataset.value); });
      list.addEventListener("keydown", key);
      // The keyboard went somewhere else in the page (a click on the button is its own way of closing).
      list.addEventListener("focusout", (e) => { if (e.relatedTarget && e.relatedTarget !== button() && !list.contains(e.relatedTarget)) close(); });
      document.body.append(list);
      active = choices().value;
      paint();
      if (!el()) return;
      // The chosen option in the middle of the list, as far as the list scrolls.
      const marked = list.querySelector('.pick-opt[aria-selected="true"]');
      if (marked) list.scrollTop = marked.offsetTop - (list.clientHeight - marked.offsetHeight) / 2;
      list.focus({ preventScroll: true });
      document.addEventListener("mousedown", outside, true);
      window.addEventListener("resize", placeOpen);
      window.addEventListener("scroll", scrolledUnder, true);   // on the way down: a scroll does not bubble
    }

    /** Close the list, if it is open, without choosing. With `focus`, the keyboard goes back to the button. */
    function close(focus = false) {
      const list = el(), at = button();
      if (!list) return;
      document.removeEventListener("mousedown", outside, true);
      window.removeEventListener("resize", placeOpen);
      window.removeEventListener("scroll", scrolledUnder, true);
      list.remove();
      active = null;
      at?.setAttribute("aria-expanded", "false");
      at?.removeAttribute("aria-controls");
      if (focus) at?.focus();
    }

    /** A press anywhere but in the list or on the button (or its label, which is a click on the button) closes the list. */
    function outside(e) {
      const at = button();
      if (!e.target.closest?.(`#${id}`) && !at?.contains(e.target) && !e.target.closest?.(`label[for="${at?.id}"]`)) close();
    }

    /** Keys in the open list: Up and Down move through the options, Home and End go to the first and the last,
        Enter or Space chooses, Escape closes the list (and nothing else: not what the picker is in), and Tab
        closes it and moves on from the button. */
    function key(e) {
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const options = [...e.currentTarget.querySelectorAll(".pick-opt")];
      const at = options.findIndex((o) => o.dataset.value === active);
      const to = { ArrowDown: Math.min(at + 1, options.length - 1), ArrowUp: Math.max(at - 1, 0), Home: 0, End: options.length - 1 }[e.key];
      if (e.key === "Tab") return close(true);
      if (to !== undefined) setActive(options[to]);
      else if (e.key === "Enter" || e.key === " ") chosen(active);
      else if (e.key === "Escape") close(true);
      else return;
      e.preventDefault();
      e.stopPropagation();
    }

    /** An option of the open list was chosen: the list closes, and the picker is told. */
    function chosen(value) {
      close(true);
      choose(value);
    }

    return {
      isOpen: () => !!el(), open, close, paint,
      /** A click on the button: open the list, or close it. */
      toggle: () => (el() ? close(true) : open()),
      /** What the button says: the chosen option's label. */
      label: () => { const { value, rows } = choices(); return flat(rows).find(([v]) => v === value)?.[1] ?? value; },
      /** A key on the button. As a <select> does: the arrows open the list too. */
      buttonKey: (e) => { if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); open(); } },
    };
  }

  pickList.chevron = MODEL_CHEVRON;   // what a picker's button ends with

  // ---------------------------------------------------------------- model
  // The picker is a button in the bar (#as-model) and, while it is open, a list the page draws itself
  // (#as-model-list, a pickList): under the button, where neither the bar nor the panel the chat is in clips it.
  const modelPicker = pickList({
    id: "as-model-list", label: "Model", button: () => $("#as-model"),
    choices: () => modelChoices(), choose: (value) => chooseModel(value),
  });

  /** What the picker offers, in the order it lists it. `rows` holds options ([value, label]) and groups of them
      ({ heading, options }), `value` is the option that is chosen, and `custom` says that it is "Other model id…".
      The list and the labels are a project's (modelFieldHtml in factory.js). Here every model is in a group named
      after its provider, in the order the list arrived in, and a provider with no models has no group. A model
      whose `provider` is neither "openai" nor "amazon" is a Claude one. */
  function modelChoices() {
    const M = A.models;
    const list = M?.models || [];
    const selected = A.model;   // "" is the default model
    const name = (id) => list.find((m) => m.id === id)?.name || id;
    // A saved id the list doesn't have is shown in the "Other model id…" box, not dropped.
    const custom = A.customModel || (!!selected && !!M && !list.some((m) => m.id === selected));
    const option = (m) => [m.id, `${m.name}${m.legacy ? " (legacy)" : ""}${m.scope === "global" ? " · global routing" : ""}`];
    const group = (heading, models) => (models.length ? [{ heading, options: models.map(option) }] : []);
    return { custom, value: custom ? MODEL_OTHER : selected, rows: [
      ["", A.defaultModel ? `Default model (${name(A.defaultModel)})` : "Default model"],
      ...group("Anthropic Claude", list.filter((m) => m.provider !== "openai" && m.provider !== "amazon")),
      ...group("OpenAI GPT", list.filter((m) => m.provider === "openai")),
      ...group("Amazon Ergo", list.filter((m) => m.provider === "amazon")),
      ...(!M && selected ? [[selected, selected]] : []),   // the list has not arrived yet: the model in use, by its id
      [MODEL_OTHER, "Other model id…"],
    ] };
  }

  /** Fill in the model picker: the button says what is chosen, and the list, if it is open, is drawn again where
      it is. With `keep`, an id being typed in the "Other model id…" box is left alone. */
  function renderModel(keep = false) {
    const box = $("#as-model-box");
    if (!box || A.model === null) return;
    const M = A.models;
    const { custom } = modelChoices();
    $("#as-model-value").textContent = modelPicker.label();
    const input = $("#as-model-id");
    if (!keep || input.hidden) input.value = A.model;
    input.hidden = !custom;
    const note = $("#as-model-note");
    note.hidden = !M?.error;
    note.title = M?.error || "";
    box.hidden = false;
    modelPicker.paint();
  }

  /** An option of the open list was chosen, and the list has closed: a choice that is not the one already made
      is saved. "Other model id…" puts the keyboard in its text box. */
  function chooseModel(value) {
    if (value !== modelChoices().value) modelChanged(value, true);
    else if (value === MODEL_OTHER) $("#as-model-id")?.focus();
  }

  /** A choice in the list (`listed`), or the "Other model id…" box left with an id in it: save it, or put the
      saved one back if it is refused. */
  async function modelChanged(value, listed = false) {
    if (listed && value === MODEL_OTHER) {
      A.customModel = true;
      renderModel();
      return void $("#as-model-id")?.focus();
    }
    value = value.trim();
    A.customModel = false;
    if (value || listed) {   // an emptied box is not a choice: "Default model" is in the list
      try {
        const used = await call("assistant_set_model", value);
        A.model = value ? used : "";
        if (A.info) A.info.model_id = used;
        toast("Model updated", "success");
      } catch { /* call() has said why */ }
    }
    renderModel();
  }

  /** A click on a step's row, in the main chat or the side chat: show what it returned, or hide it again. */
  function toggleTool(e) {
    const head = e.target.closest(".tool-head");
    if (!head) return;
    const id = head.parentElement.dataset.tool;
    if (A.open.has(id)) A.open.delete(id); else A.open.add(id);
    head.parentElement.classList.toggle("open");
    placePick();   // what is highlighted under the row has moved
  }

  function skeleton(el) {
    modelPicker.close();   // it belongs to the bar that is about to be replaced
    const ws = '<button class="meta-link" id="as-ws" hidden title="Show the local checkout in Finder"></button>';
    // The path sits inside the spacer, so it only ever gets the room nothing else in the bar wants
    // (.as-ws-slot in styles.css). An item's compact bar is the same, without the model picker.
    el.innerHTML = `
      <div class="as">
        <div class="as-bar${A.item ? " compact" : ""}">
          ${A.item ? "" : `<div class="as-model" id="as-model-box" title="The Bedrock model that answers, called in your AWS account" hidden>
            <label for="as-model">Model</label>
            <button type="button" id="as-model" aria-label="Model" aria-haspopup="listbox" aria-expanded="false" aria-describedby="as-model-value"><span id="as-model-value"></span>${MODEL_CHEVRON}</button>
            <input id="as-model-id" class="code" placeholder="Bedrock model id or inference profile" spellcheck="false" autocomplete="off" aria-label="Model id" title="Any Bedrock model id or inference profile your account can call" hidden>
            <span class="as-model-note" id="as-model-note" hidden>Couldn't load the model list</span>
          </div>`}
          <span class="spacer as-ws-slot">${ws}</span>
          <button class="btn btn-secondary btn-sm" id="as-issues" title="Turn into issues: draft issues from what you've discussed here. You check them before any is filed." aria-label="Turn into issues"><span class="as-long">Turn into issues</span><span class="as-short">Issues</span></button>
          <button class="btn btn-ghost btn-sm" id="as-history" title="History: the past conversations of this chat, kept on this Mac" aria-label="History" aria-expanded="false" aria-controls="as-history-view">${HISTORY_ICON}<span class="as-history-label">History</span></button>
          <button class="btn btn-ghost btn-sm" id="as-reset">New chat</button>
        </div>
        <div class="conversation" id="as-convo"><div class="loading"><span class="spinner"></span>Loading…</div></div>
        <button type="button" class="btn btn-secondary btn-sm as-pick" id="as-pick" title="Side chat about the highlighted text: ask about it in a chat of its own. This conversation is not interrupted and gets none of it." aria-label="Side chat about the highlighted text" aria-controls="as-side-view" hidden>${SIDE_ICON}Side chat</button>
        <section class="as-history" id="as-history-view" aria-label="History" hidden>
          <div class="as-history-head">
            <button type="button" class="btn btn-icon as-history-back" id="as-history-back" title="Back to chat" aria-label="Back to chat">${BACK_ICON}</button>
            <h3>History</h3>
            <button type="button" class="btn btn-ghost btn-sm" id="as-history-clear" title="Delete every past conversation of this ${A.item ? "item" : "project"} from this Mac" disabled>Clear history</button>
          </div>
          <div class="as-history-search">
            <input type="search" id="as-history-search" placeholder="Search past conversations" aria-label="Search past conversations" aria-controls="as-history-list" spellcheck="false" autocomplete="off">
          </div>
          <p class="as-history-note" id="as-history-note" role="status" hidden></p>
          <div class="as-history-list" id="as-history-list"></div>
        </section>
        <section class="as-side" id="as-side-view" aria-label="Side chat" hidden>
          <div class="as-side-head">
            <h3>${SIDE_ICON}Side chat</h3>
            <span class="as-side-main" id="as-side-main" role="status" hidden></span>
            <button type="button" class="btn btn-secondary btn-sm" id="as-side-back" title="Close the side chat and go back to the main chat, which is as you left it. What was said in the side chat is not kept.">Back to main chat</button>
          </div>
          <figure class="as-side-quote" id="as-side-quote" hidden>
            <figcaption id="as-side-quote-label">Highlighted in the main chat</figcaption>
            <blockquote id="as-side-quote-text" tabindex="0" aria-labelledby="as-side-quote-label"></blockquote>
          </figure>
          <div class="conversation" id="as-side-convo"></div>
          <form class="composer" id="as-side-form">
            <textarea id="as-side-input" rows="1" placeholder="${SIDE_ASK.chat}" aria-label="Ask in the side chat"></textarea>
            <div class="composer-bar">
              <span class="hint">↩ to send · ⇧↩ for a new line</span>
              <button type="submit" class="btn btn-primary btn-sm" id="as-side-send">Send</button>
            </div>
          </form>
        </section>
        <form class="composer" id="as-form">
          <div class="as-attached" id="as-attached" hidden></div>
          <textarea id="as-input" rows="1" placeholder="${A.item ? "Ask about this item, or ask for a fix…" : "Ask about the code, or ask to run it locally…"}"></textarea>
          <div class="composer-bar">
            <button type="button" class="btn btn-icon btn-sm" id="as-attach" title="Attach a screenshot. You can also paste one, or drop it here." aria-label="Attach a screenshot">${SHOT_ICON}</button>
            <input type="file" id="as-file" accept="${SHOT.types.join(",")}" multiple hidden>
            <button type="button" class="btn btn-ghost btn-sm" id="as-side" title="Side chat: ask a follow-up about this conversation, or about the text you have highlighted in it, in a chat of its own. This conversation is not interrupted and gets none of it, and closing the side chat brings you back here." aria-label="Side chat" aria-controls="as-side-view">${SIDE_ICON}<span class="as-side-label">Side chat</span></button>
            <span class="hint">↩ to send · ⇧↩ for a new line</span>
            <button type="submit" class="btn btn-primary btn-sm" id="as-send">Send</button>
          </div>
        </form>
      </div>`;
    const input = $("#as-input");
    input.value = A.drafts[chatKey()] || "";
    input.addEventListener("input", () => { A.drafts[chatKey()] = input.value; autosize(input); });
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); }
    });
    const form = $("#as-form"), picker = $("#as-file");
    form.addEventListener("submit", (e) => { e.preventDefault(); submit(); });
    $("#as-attach").onclick = () => picker.click();
    picker.addEventListener("change", () => { addFiles(picker.files); picker.value = ""; input.focus(); });
    input.addEventListener("paste", (e) => {
      const clip = e.clipboardData;
      const files = [...(clip?.files || [])].filter((f) => f.type.startsWith("image/"));
      // Text copied from a document or a spreadsheet comes with a picture of itself; that is still a text paste.
      const rich = clip && clip.getData("text/plain") && [...clip.types].some((t) => t === "text/html" || t === "text/rtf");
      if (!files.length || rich) return;
      e.preventDefault();
      addFiles(files);
    });
    const dragsFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
    form.addEventListener("dragover", (e) => { if (dragsFiles(e)) { e.preventDefault(); form.classList.add("dropping"); } });
    form.addEventListener("dragleave", (e) => { if (!form.contains(e.relatedTarget)) form.classList.remove("dropping"); });
    form.addEventListener("drop", (e) => {
      if (!dragsFiles(e)) return;
      e.preventDefault();
      form.classList.remove("dropping");
      addFiles(e.dataTransfer.files);
    });
    $("#as-attached").addEventListener("click", (e) => {
      const remove = e.target.closest("[data-unattach]");
      if (!remove) return;
      attached().splice(Number(remove.dataset.unattach), 1);
      renderAttached();
      input.focus();
    });
    renderAttached();
    $("#as-model-id")?.addEventListener("change", (e) => modelChanged(e.target.value));
    const model = $("#as-model");
    if (model) {
      model.onclick = modelPicker.toggle;
      model.onkeydown = modelPicker.buttonKey;
    }
    renderModel();
    $("#as-ws").onclick = () => call("assistant_reveal", A.project).catch(() => {});
    $("#as-reset").onclick = reset;
    $("#as-issues").onclick = draftIssues;
    $("#as-side").onclick = () => openSide();
    $("#as-pick").onclick = () => openSide();
    // The action stays by the selection as the conversation is scrolled, and as the panel is made wider or narrower.
    $("#as-convo").addEventListener("scroll", placePick, { passive: true });
    if (window.ResizeObserver) new ResizeObserver(placePick).observe($("#as-convo"));
    $("#as-side-back").onclick = () => closeSide(true);
    const sideInput = $("#as-side-input");
    sideInput.addEventListener("input", () => autosize(sideInput));
    sideInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submitSide(); }
    });
    $("#as-side-form").addEventListener("submit", (e) => { e.preventDefault(); submitSide(); });
    $("#as-side-convo").addEventListener("click", toggleTool);
    $("#as-history").onclick = () => (A.history.open ? closeHistory(true) : openHistory());
    $("#as-history-back").onclick = () => closeHistory(true);
    $("#as-history-clear").onclick = clearHistory;
    $("#as-history-search").oninput = typedInHistory;
    const past = $("#as-history-list");
    past.addEventListener("click", (e) => {
      const rename = e.target.closest("[data-history-rename]"), del = e.target.closest("[data-history-delete]");
      if (rename) return startRename(rename.dataset.historyRename);
      if (del) return deletePast(del.dataset.historyDelete);
      const row = e.target.closest("[data-history-open]");
      if (row && !row.disabled) openPast(row.dataset.historyOpen);
    });
    // The text box a title is renamed in: Enter saves, and so does leaving it. Escape is taken further down.
    past.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" || e.isComposing || !e.target.matches(".as-history-edit")) return;
      e.preventDefault();
      endRename(true, true);
    });
    past.addEventListener("focusout", (e) => { if (e.target.matches(".as-history-edit")) endRename(true); });
    $("#as-convo").addEventListener("click", (e) => {
      const approve = e.target.closest("[data-approve]");
      if (approve) {
        A.answered.add(approve.dataset.id);
        renderConvo(true);
        return void api().assistant_approve(A.project, approve.dataset.id, approve.dataset.approve, A.item).then(poll);
      }
      const suggest = e.target.closest("[data-suggest]");
      if (suggest) { input.value = suggest.dataset.suggest; submit(); return; }
      toggleTool(e);
    });
    autosize(input);
    setTimeout(() => input.focus(), 50);
  }

  // ---------------------------------------------------------------- flow
  async function poll() {
    if (!A.shown || !A.project) return;
    const key = chatKey();
    let update;
    try { update = await api().assistant_poll(A.project, A.v, A.item); } catch { return; }
    if (key !== chatKey()) return;
    const was = A.running;
    merge(update);
    if (update.events.length || was !== A.running) {
      if (was && !A.running) refreshInfo();
      renderConvo();
    }
    if (was !== A.running) syncHistory();
    schedule();
  }

  function schedule() {
    clearTimeout(A.timer);
    if (A.shown && A.running) A.timer = setTimeout(poll, 400);
  }

  async function refreshInfo() {
    try {
      const info = await api().assistant_open(A.project, A.item);
      A.info = { ...A.info, workspace: info.workspace, checked_out: info.checked_out };
      const ws = $("#as-ws");
      if (ws) { ws.hidden = !info.checked_out; ws.textContent = info.workspace; }
    } catch { /* cosmetic */ }
  }

  async function submit() {
    const input = $("#as-input");
    if (A.running) { await api().assistant_stop(A.project, A.item); return void poll(); }
    const key = chatKey();
    await A.attaching;
    if (key !== chatKey()) return;
    const text = input.value.trim();
    const images = [...attached()];
    if (!text && !images.length) return;
    let update;
    try { update = await call("assistant_send", A.project, text, A.item, images); } catch { return; }
    input.value = ""; A.drafts[key] = ""; autosize(input);
    A.attached[key] = attached(key).filter((a) => !images.includes(a));
    renderAttached();
    // The message just sent is the last one: show its screenshots from what is already here.
    const sent = [...update.events].reverse().find((e) => e.type === "user");
    (sent?.images || []).forEach((i, n) => { if (images[n]) shotImage(i.id, i.name, images[n].data); });
    A.events = []; A.v = 0;
    merge(update);
    renderConvo(true);
    schedule();
  }

  // ---------------------------------------------------------------- conversation -> issues
  const ref = (id) => (/^\d+$/.test(String(id)) ? `#${id}` : String(id));   // an issue's id as factory.js writes it

  /** One thing a draft waits for, as a chip that can be removed: an open issue, by number and title, or another
      draft of this batch (`draft`: its key), by its title. What fileIssues sends is read back off these chips. */
  function draftDepHtml({ issue, draft, title }) {
    const name = title || "(untitled)";
    return issue !== undefined
      ? `<span class="f-dep" role="listitem" data-dep-issue="${esc(issue)}"><span class="f-id">${esc(ref(issue))}</span><span class="t">${esc(name)}</span>`
        + `<button type="button" data-dep-remove aria-label="Remove ${esc(ref(issue))}" title="Remove">${ICONS.x}</button></span>`
      : `<span class="f-dep" role="listitem" data-dep-draft="${esc(draft)}"><span class="t">${esc(name)}</span>`
        + `<button type="button" data-dep-remove aria-label="Remove ${esc(name)}" title="Remove">${ICONS.x}</button></span>`;
  }

  /** Keep the chips true to the drafts they name: a draft's chip carries its title as it is now, is crossed out
      while that draft is unticked (it is not filed, so nothing waits for it) and goes when the draft has gone.
      A draft that waits for nothing shows no row. */
  function syncDraftDeps() {
    const drafts = new Map($$("#as-issues-list .as-draft").map((d) => [d.dataset.key, d]));
    for (const chip of $$("#as-issues-list [data-dep-draft]")) {
      const d = drafts.get(chip.dataset.depDraft);
      if (!d) { chip.remove(); continue; }
      const name = $(".as-draft-title", d).value.trim() || "(untitled)", kept = $("input[type=checkbox]", d).checked;
      $(".t", chip).textContent = name;
      $("button", chip).setAttribute("aria-label", `Remove ${name}`);
      chip.classList.toggle("off", !kept);
      chip.title = kept ? "Another issue in this list. It is filed first." : "Unticked, so it is not filed and this issue will not wait for it.";
    }
    for (const row of $$("#as-issues-list .as-draft-deps")) row.hidden = !$(".f-dep", row);
  }

  /** Draft the issues this conversation adds up to and show them for checking. Nothing is filed yet. */
  async function draftIssues() {
    if (A.running) return void toast("Wait for the assistant to finish answering first.", "error");
    if (!A.events.some((e) => e.type === "user")) return void toast("Talk through what you want first, then turn it into issues.", "error");
    const key = chatKey();
    const [list, lede, submit] = [$("#as-issues-list"), $("#as-issues-lede"), $("#as-issues-submit")];
    lede.textContent = "";
    list.innerHTML = '<div class="loading" style="justify-content:flex-start"><span class="spinner"></span>Reading the conversation…</div>';
    submit.disabled = true;
    submit.textContent = "Hand to agents";
    $("#as-issues-queue-row").hidden = true;
    openModal("#as-issues-modal");
    let drafted;
    try { drafted = await api().assistant_draft_issues(A.project, A.item); } catch (e) {
      list.innerHTML = `<div class="dr-note bad">${esc(errMsg(e))}</div>`;
      return;
    }
    if (key !== chatKey()) return;
    if (!drafted.issues.length) {
      list.innerHTML = '<p class="muted">Nothing in this conversation reads as work to hand off yet. Say what you want changed, then try again.</p>';
      return;
    }
    $("#as-issues-queue-row").hidden = false;
    lede.textContent = `Drafted by ${drafted.model_id}. Untick any you don't want and edit the rest; the agents see only what's written here, not the conversation.`;
    const titles = new Map(drafted.issues.map((d) => [d.key, d.title]));
    const deps = (d) => [...(d.depends_on || []).map((id) => ({ issue: id, title: drafted.open_issues?.[id] })),
                         ...(d.depends_on_drafts || []).filter((k) => titles.has(k)).map((k) => ({ draft: k, title: titles.get(k) }))];
    list.innerHTML = drafted.issues.map((d, n) => `
      <div class="as-draft" data-draft="${n}" data-key="${esc(d.key ?? n)}">
        <div class="as-draft-head">
          <input type="checkbox" checked aria-label="File this issue">
          <input class="as-draft-title" value="${esc(d.title)}" spellcheck="false" aria-label="Title">
          <select aria-label="Kind" title="Task: one agent, one pull request. PRD: planned into sub-tasks first.">
            <option value="task" ${d.kind === "prd" ? "" : "selected"}>Task</option><option value="prd" ${d.kind === "prd" ? "selected" : ""}>PRD</option>
          </select>
        </div>
        <textarea rows="6" aria-label="Description">${esc(d.body)}</textarea>
        <div class="as-draft-deps"><span class="as-draft-deps-label">Waits for</span><div class="f-deps-chosen" role="list" aria-label="Waits for">${deps(d).map(draftDepHtml).join("")}</div></div>
      </div>`).join("");
    $("#as-issues-queue").checked = true;
    const count = () => {
      const n = $$("#as-issues-list .as-draft-head input[type=checkbox]:checked").length;
      const queue = $("#as-issues-queue").checked;
      submit.disabled = !n;
      submit.textContent = !n ? (queue ? "Hand to agents" : "File to backlog")
        : queue ? `Hand ${n} issue${n === 1 ? "" : "s"} to agents` : `File ${n} issue${n === 1 ? "" : "s"} to backlog`;
      $("#as-issues-queue-text").textContent = queue ? "Agents start on them right away."
        : "They are only created. Hand each over from the board's Backlog column when you want it done.";
    };
    list.onchange = () => { count(); syncDraftDeps(); };
    $("#as-issues-queue").onchange = count;
    list.oninput = (e) => { if (e.target.matches(".as-draft-title")) syncDraftDeps(); };
    list.onclick = (e) => {
      const chip = e.target.closest("[data-dep-remove]")?.closest(".f-dep");
      if (chip) { chip.remove(); syncDraftDeps(); }
    };
    count();
    syncDraftDeps();
  }

  async function fileIssues(e) {
    e.preventDefault();
    const submit = $("#as-issues-submit");
    // What each kept draft waits for is what its chips still say. One on an unticked draft is left out here as
    // it is left out there (assistant_file_issues drops a key that is no draft's among the ones it is sent).
    const issues = $$("#as-issues-list .as-draft").filter((d) => $("input[type=checkbox]", d).checked).map((d) => ({
      key: d.dataset.key, title: $(".as-draft-title", d).value, body: $("textarea", d).value, kind: $("select", d).value,
      depends_on: $$("[data-dep-issue]", d).map((c) => c.dataset.depIssue),
      depends_on_drafts: $$("[data-dep-draft]:not(.off)", d).map((c) => c.dataset.depDraft) }));
    if (!issues.length || submit.disabled) return;
    submit.disabled = true;
    submit.innerHTML = '<span class="spinner"></span>Filing…';
    let result;
    const queue = $("#as-issues-queue").checked;
    try { result = await call("assistant_file_issues", A.project, issues, A.item, queue); } catch { submit.disabled = false; submit.textContent = "Try again"; return; }
    const n = result.filed.length;
    // Filed, asked to be handed over and was not: a dependency link could not be set. The chat's note says which and why.
    const held = queue ? result.filed.filter((f) => f.queued === false).length : 0;
    const heldText = `${held} ${held === 1 ? "was" : "were"} filed but not handed to the agents: the chat says why`;
    if (result.failed.length) {
      // Keep the ones that didn't go through on screen, with the reason.
      const failed = new Map(result.failed.map((f) => [f.key, f.error]));
      // A draft that waited for one filed just now waits for the issue it became, so trying again keeps the dependency.
      for (const f of result.filed) {
        for (const chip of $$("#as-issues-list [data-dep-draft]").filter((c) => c.dataset.depDraft === f.key)) {
          chip.outerHTML = draftDepHtml({ issue: f.item_id, title: f.title });
        }
      }
      for (const d of $$("#as-issues-list .as-draft")) {
        const why = failed.get(d.dataset.key);
        $(".dr-note", d)?.remove();
        if (why && $("input[type=checkbox]", d).checked) d.insertAdjacentHTML("beforeend", `<div class="dr-note bad">${esc(why)}</div>`); else d.remove();
      }
      syncDraftDeps();
      submit.disabled = false;
      submit.textContent = "Try the rest again";
      toast(n ? `Filed ${n}; ${result.failed.length} couldn't be filed${held ? `; ${heldText}` : ""}` : "None could be filed", "error");
    } else {
      closeModals();
      if (held) toast(held === n ? `Filed ${n} issue${n === 1 ? "" : "s"}, but ${held === 1 ? "it was" : "they were"} not handed to the agents: the chat says why`
        : `Handed ${n - held} issue${n - held === 1 ? "" : "s"} to the agents; ${heldText}`, "error");
      else toast(queue ? `Handed ${n} issue${n === 1 ? "" : "s"} to the agents` : `Filed ${n} issue${n === 1 ? "" : "s"} to the backlog`, "success");
    }
    poll();
    window.Factory?.refresh?.();
  }

  /** New chat: put the conversation away and show the new, empty one. From the History view that closes the
      view, with the caret in the composer: the new chat is what was asked for, not the list. A conversation in
      which nothing was said is the new chat already, so nothing is asked or put away; the view closes on it
      all the same. Cancelled or refused, everything stays as it is, the view too. */
  async function reset() {
    if (!A.events.length) return closeHistory(true);
    if (!(await window.CA.confirmDialog({ title: "Start a new chat?", body: "The conversation is saved to History on this Mac, and anything the assistant left running is stopped. The local checkout stays.", ok: "New chat" }))) return;
    try { await call("assistant_reset", A.project, A.item); } catch { return; }
    closeSide();   // it was about the conversation that has just been put away
    dropPick();    // and so was the text that is highlighted in it
    A.events = []; A.v = 0; A.running = false; A.open.clear(); A.answered.clear();
    closeHistory(true);   // the conversation just put away is in the list the next time the view is opened
    renderConvo(true);
  }

  // ---------------------------------------------------------------- history
  // The conversations of this chat, listed in place of the conversation and the composer: first the one the
  // person is in, marked "Current", then the past ones (the ones "New chat" put away). The conversation
  // underneath keeps polling and repainting, and nothing typed is lost.

  /** When a conversation was last active: a short local date, with the time when that is today. */
  function historyDate(at) {
    const date = new Date(at * 1000), now = new Date();
    if (!at || Number.isNaN(date.getTime())) return "";
    if (date.toDateString() === now.toDateString()) return date.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
    return date.toLocaleDateString(undefined, { month: "short", day: "numeric", ...(date.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }) });
  }

  /** The chat a past conversation belongs to, as the item id the history calls take: its own `item_id` when a
      search in the project's chat found it in a work item's history, and otherwise the chat that is open. */
  const pastItem = (c) => String(c?.item_id || A.item || "");

  /** The part of a row that opens the conversation: its title, date and count, and under them the excerpt a
      search found it by. The conversation the person is in says "Current" between the title and the date, and
      one of a work item's chat, found from the project's, says which item there. While it is renamed
      (A.history.renaming) it is not a button, and the title is a text box holding `c.title`. */
  function historyOpenHtml(c) {
    const n = Number(c.messages) || 0, date = historyDate(c.active_at);
    const of = c.current ? `
          <span class="f-chip ok as-history-current" title="The conversation you are in">Current</span>` : pastItem(c) !== A.item ? `
          <span class="f-chip as-history-of" title="From this work item's chat. It opens there.">Item ${esc(ref(c.item_id))}</span>` : "";
    const meta = `${of}
          <span class="as-history-meta">
            ${date ? `<span class="as-history-date" title="Last active ${esc(new Date(c.active_at * 1000).toLocaleString())}">${esc(date)}</span>` : ""}
            <span class="as-history-count">${esc(`${n} message${n === 1 ? "" : "s"}`)}</span>
          </span>${c.excerpt ? `
          <span class="as-history-excerpt">${esc(c.excerpt)}</span>` : ""}`;
    if (A.history.renaming === c.id) return `
        <div class="as-history-row editing">
          <input type="text" class="as-history-edit" value="${esc(c.title)}" maxlength="${HISTORY_TITLE}" aria-label="Title of the conversation" spellcheck="false" autocomplete="off">${meta}
        </div>`;
    return `
        <button type="button" class="as-history-row" data-history-open="${esc(c.id)}"${c.current ? " data-history-current" : ""}>
          <span class="as-history-title" title="${esc(c.title)}">${esc(c.title)}</span>${meta}
        </button>`;
  }

  /** What the two buttons beside a row are called: each names the conversation it acts on. */
  const historyToolLabels = (c) => ({ rename: `Rename ${c.title}`, delete: `Delete ${c.title}` });

  /** One row of the list. The current conversation's has no Rename and no Delete beside it: those are for the
      ones in the history. */
  function historyRowHtml(c) {
    if (c.current) return `
      <div class="as-history-item current" role="listitem" data-history-item="${esc(c.id)}">${historyOpenHtml(c)}
      </div>`;
    const label = historyToolLabels(c);
    return `
      <div class="as-history-item" role="listitem" data-history-item="${esc(c.id)}">${historyOpenHtml(c)}
        <span class="as-history-tools">
          <button type="button" class="btn btn-icon btn-sm" data-history-rename="${esc(c.id)}" aria-label="${esc(label.rename)}" title="Rename">${ICONS.pencil}</button>
          <button type="button" class="btn btn-icon btn-sm" data-history-delete="${esc(c.id)}" aria-label="${esc(label.delete)}" title="Delete">${ICONS.x}</button>
        </span>
      </div>`;
  }

  const pastById = (id) => A.history.list?.find((c) => c.id === id) || null;
  const pastRow = (id) => [...document.querySelectorAll("#as-history-list [data-history-item]")].find((el) => el.dataset.historyItem === id) || null;

  /** Draw one row again where it is, as `c` (the conversation, or it with a title that is being saved). Only
      the part that opens it is replaced: the two buttons beside it stay, so a click that is under way on one
      of them still lands. */
  function drawPast(c) {
    const item = pastRow(c.id);
    if (!item) return null;
    item.querySelector(".as-history-row").outerHTML = historyOpenHtml(c);
    const label = historyToolLabels(c);
    item.querySelector("[data-history-rename]").setAttribute("aria-label", label.rename);
    item.querySelector("[data-history-delete]").setAttribute("aria-label", label.delete);
    syncHistory();
    return item;
  }

  function renderHistory() {
    const el = $("#as-history-list");
    if (!el) return;
    const H = A.history;
    H.renaming = null;   // a text box that goes with the old rows saves nothing
    el.innerHTML = H.error ? `<div class="dr-note bad">${esc(H.error)}</div>`
      : !H.list ? '<div class="loading"><span class="spinner"></span>Loading…</div>'
      : !H.list.length ? `<p class="as-history-empty">${H.query && H.total !== 0 ? `No past conversation matches “${esc(H.query)}”.`
        : "No past conversations yet. New chat saves the current one here."}</p>`
      : `<div class="as-history-rows" role="list">${H.list.map(historyRowHtml).join("")}</div>`;
    syncHistory();
  }

  /** Whether the rows can be opened now, and the line that says why not. A conversation is not switched away
      from while the assistant answers or a command waits for an OK (A.running is true in both), and one click
      opens once. The current conversation's row switches away from nothing, so it stays on while the others
      are off for that, and the line is about the others. Renaming, deleting and clearing change the history
      only, so they are not held back; Clear history is off when the chat has nothing to clear, whatever a
      search shows of it. Called whenever the list or a row of it is drawn, and when a poll changes A.running
      under an open view. */
  function syncHistory() {
    const note = $("#as-history-note"), list = $("#as-history-list"), clear = $("#as-history-clear");
    if (!note || !list) return;
    if (clear) clear.disabled = !A.history.total;   // nothing to clear, or not known yet
    const rows = [...list.querySelectorAll("[data-history-open]")];
    const isCurrent = (row) => row.hasAttribute("data-history-current");
    const why = A.running && rows.some((row) => !isCurrent(row));
    note.hidden = !why;
    note.textContent = why ? HISTORY_BUSY : "";
    const opening = A.history.opening.has(chatKey());
    for (const row of rows) {
      const current = isCurrent(row), off = opening || (A.running && !current);
      row.disabled = off;
      row.setAttribute("aria-disabled", String(off));
      if (why && !current) row.setAttribute("aria-describedby", "as-history-note"); else row.removeAttribute("aria-describedby");
    }
  }

  /** Make a past conversation the current one and show it. The backend puts the conversation that was current
      into the history first, so nothing is lost and nothing is asked. If it refuses, call() has said why and
      the view stays as it is. The current conversation's row only closes the view: the conversation is under
      it as it was left, so the backend is not asked for anything, and it does that while the assistant is
      answering too. */
  async function openPast(id) {
    const H = A.history, key = chatKey(), c = pastById(id);
    if (!H.open || H.opening.has(key)) return;
    if (c?.current) return closeHistory(true);
    if (A.running) return;
    if (c && pastItem(c) !== A.item) return openItemPast(c);   // a work item's: in that item's chat, never in this one
    H.opening.add(key);
    syncHistory();
    let info = null;
    try { info = await call("assistant_history_open", A.project, id, A.item); } catch { /* call() has said why */ }
    H.opening.delete(key);
    if (key !== chatKey() || !A.shown) return;
    if (!info) {
      // Refused: what is on screen was out of date. The poll brings what the assistant is doing, and with it
      // the line that says why; the list is read again in case the conversation is no longer in it.
      poll();
      if (H.open) loadHistory();
      return;
    }
    closeHistory(true);
    dropPick();   // what was highlighted was in the conversation that this one replaces
    A.info = info;
    A.events = []; A.v = 0; A.open.clear(); A.answered.clear();
    merge(info);
    renderConvo(true);
    schedule();
  }

  /** Open a work item's past conversation that a search in the project's chat found. It becomes the current
      conversation of that item's chat (the backend puts the one that was current there into the item's history
      first), and the item's panel opens on its Chat tab to show it. The project's own conversation and history
      are not touched. An item that is no longer in the factory has no chat to open it in: the person is told,
      and the conversation stays in the history. If the backend refuses (that item's chat is busy), call() has
      said why. */
  async function openItemPast(c) {
    const H = A.history, key = chatKey(), project = A.project, item = pastItem(c);
    H.opening.add(key);
    syncHistory();
    let there = true, opened = false;
    try { await api().factory_item(project, item); } catch { there = false; }
    if (!there) toast(`Item ${ref(item)} is no longer on the board, so its chat can't be opened. The conversation stays in the history.`, "error");
    else try { await call("assistant_history_open", project, c.id, item); opened = true; } catch { /* call() has said why */ }
    H.opening.delete(key);
    if (key !== chatKey() || !A.shown) return;   // the person has gone elsewhere: it is in the item's chat when they open that
    if (!opened) return void (H.open && (there ? loadHistory() : syncHistory()));   // refused: it may be gone, so read what is there again
    window.Factory?.openItemChat?.(project, item);   // leaves this chat, and with it this view
    if (A.shown && H.open && key === chatKey()) loadHistory(true);   // still here: the conversation is not in the history any more
  }

  /** Rename: the row's title becomes a text box holding it, with the caret in it. */
  function startRename(id) {
    const H = A.history, c = pastById(id);
    if (!H.open || !c || H.saving.has(id) || H.renaming === id) return;
    endRename(true);   // another row's, if its text box is still open
    H.renaming = id;
    const input = drawPast(c)?.querySelector(".as-history-edit");
    if (!input) { H.renaming = null; return; }
    input.focus();
    input.select();
  }

  /** Close the text box. With `save`, a title that is not empty and not the one it had goes to the backend:
      the row shows it at once, and goes back to the old one if the backend refuses (call() says why). `focus`
      leaves the keyboard on the row's Rename button, for an Enter or an Escape. */
  async function endRename(save, focus = false) {
    const H = A.history, id = H.renaming, c = pastById(id), key = chatKey(), project = A.project;
    if (!id) return;
    const title = save ? ($("#as-history-list .as-history-edit")?.value || "").trim().replace(/\s+/g, " ") : "";
    H.renaming = null;
    if (!c) return;
    const changed = !!title && title !== c.title;
    const item = drawPast(changed ? { ...c, title } : c);
    if (focus) item?.querySelector("[data-history-rename]")?.focus();
    if (!changed) return;
    H.saving.add(id);
    let summary = null;
    try { summary = await call("assistant_history_rename", project, id, title, pastItem(c)); } catch { /* call() has said why */ }
    H.saving.delete(id);
    if (key !== chatKey() || !H.open) return;
    const at = H.list ? H.list.findIndex((x) => x.id === id) : -1;
    if (at < 0) return;
    if (summary) H.list[at] = { ...H.list[at], ...summary };   // in place: a rename does not move it
    if (H.renaming !== id) drawPast(H.list[at]);
  }

  /** Delete one past conversation, after asking. The row goes once the backend has removed it. */
  async function deletePast(id) {
    const H = A.history, c = pastById(id), key = chatKey(), project = A.project, item = pastItem(c);
    if (!H.open || !c) return;
    const sure = await window.CA.confirmDialog({
      title: "Delete this conversation?",
      body: `"${c.title}" and its screenshots are removed from this Mac and cannot be brought back.`,
      ok: "Delete",
    });
    if (!sure) return;
    let gone = false;
    try { await call("assistant_history_delete", project, id, item); gone = true; } catch { /* call() has said why */ }
    if (key !== chatKey() || !H.open) return;
    if (!gone) return loadHistory();   // what is on screen was out of date: read it again
    if (!H.list) return;               // being read again: that list is without it
    H.list = H.list.filter((x) => x.id !== id);
    if (H.total && item === A.item) H.total--;   // one fewer in this chat's history, whether a search shows all of it or not; an item's result was never counted
    if (H.renaming === id) H.renaming = null;
    if (!H.list.length) return renderHistory();   // the last one: the empty state, or that nothing else matches
    pastRow(id)?.remove();
    syncHistory();
  }

  /** Delete every past conversation of this chat, after asking with how many that is: all of them, not only
      the ones a search shows. The current conversation is not one of them, and neither are the work items'
      conversations a search in the project's chat shows: those rows stay, and so does the current one's. */
  async function clearHistory() {
    const H = A.history, n = H.total || 0, key = chatKey(), project = A.project, item = A.item;
    if (!H.open || !n) return;
    const sure = await window.CA.confirmDialog({
      title: "Clear history?",
      body: `This deletes ${n === 1 ? "the 1 past conversation" : `all ${n} past conversations`} of this ${item ? "item" : "project"} and ${n === 1 ? "its" : "their"} screenshots from this Mac. The current conversation stays.`,
      ok: "Clear history",
    });
    if (!sure) return;
    let cleared = false;
    try { await call("assistant_history_clear", project, item); cleared = true; } catch { /* call() has said why */ }
    if (key !== chatKey() || !H.open) return;
    if (!cleared) return loadHistory();   // some may be gone: show what is left
    H.asked++;                            // a list that was being read meanwhile is out of date
    clearTimeout(H.timer);                // and there is nothing left to search
    H.list = (H.list || []).filter((c) => c.current || pastItem(c) !== item); H.total = 0; H.error = "";
    renderHistory();
  }

  /** Read the list for the chat that is open now, and with something in the search box what of it that finds:
      the list says how many there are, the search which of them to show. An answer that comes back after the
      view was closed, or after a later read or search was started, is dropped. With `keep`, what is shown
      stays until the answer is there, instead of a spinner. */
  async function loadHistory(keep = false) {
    const H = A.history, asked = ++H.asked, query = H.query;
    clearTimeout(H.timer);   // a search that was waiting for a pause: this reads what it would have
    if (!keep) { H.list = null; H.error = ""; renderHistory(); }
    let list = [], total = null, error = "";
    try {
      list = (await api().assistant_history(A.project, A.item)).conversations || [];
      total = list.filter((c) => !c.current).length;   // the past ones: what Clear history deletes
      if (query) list = (await api().assistant_history_search(A.project, query, A.item)).conversations || [];
    } catch (e) { list = []; error = errMsg(e) || "The history couldn't be read."; }
    if (asked !== H.asked || !H.open) return;
    H.list = list; H.total = total; H.error = error;
    renderHistory();
  }

  /** Show the past conversations that have what is in the search box, each with the excerpt it was found by.
      The rows on screen stay until the answer is there. Answers can come back in another order than they were
      asked for: only the one to the latest question is shown, and only while the box still says what it asked. */
  async function searchHistory() {
    const H = A.history, query = H.query;
    clearTimeout(H.timer);
    if (!H.open) return;
    if (!query || H.total === null) return loadHistory(!!H.list);   // the whole list, or how many there are is not known yet
    const asked = ++H.asked;
    let found = [], error = "";
    try { found = (await api().assistant_history_search(A.project, query, A.item)).conversations || []; } catch (e) { error = errMsg(e) || "The history couldn't be searched."; }
    if (asked !== H.asked || !H.open || query !== H.query) return;   // or more was typed since: that is searched for after its pause
    H.list = found; H.error = error;
    renderHistory();
  }

  /** Something was typed in the search box, or it was emptied. A search waits for a short pause in the typing,
      so a word typed in one go is one call; an empty box shows the whole list again at once. */
  function typedInHistory() {
    const H = A.history, query = ($("#as-history-search")?.value || "").trim();
    if (!H.open || query === H.query) return;   // a space before or after it changes nothing
    H.query = query;
    clearTimeout(H.timer);
    if (!query) return void searchHistory();
    H.timer = setTimeout(searchHistory, HISTORY_PAUSE);
  }

  function openHistory() {
    const view = $("#as-history-view"), convo = $("#as-convo"), form = $("#as-form");
    if (!view || !convo || !form) return;
    closeSide();   // one view at a time in the conversation's place
    dropPick();    // the conversation is not on screen to have text highlighted in it
    // Where the conversation was scrolled to: a hidden element has no scroll position to come back to.
    A.history.scroll = { top: convo.scrollTop, pinned: convo.scrollHeight - convo.scrollTop - convo.clientHeight < 80 };
    A.history.open = true;
    convo.hidden = form.hidden = true;
    view.hidden = false;
    const button = $("#as-history");
    button.setAttribute("aria-expanded", "true");
    button.classList.add("on");
    const search = $("#as-history-search");
    if (search) { search.value = ""; search.focus(); }
    loadHistory();
  }

  /** Back to the conversation, as it is now, and the composer with whatever was typed in it. `focus` puts the
      caret back in the composer. Safe to call with the view closed or the chat's elements already gone. */
  function closeHistory(focus = false) {
    const H = A.history, was = H.scroll;
    if (!H.open) return;
    H.open = false; H.asked++; H.list = null; H.total = null; H.query = ""; H.error = ""; H.scroll = null; H.renaming = null;
    clearTimeout(H.timer);
    const view = $("#as-history-view"), convo = $("#as-convo"), form = $("#as-form");
    if (!view || !convo || !form) return;
    view.hidden = true;
    convo.hidden = form.hidden = false;
    $("#as-history-list").innerHTML = "";
    const button = $("#as-history");
    button?.setAttribute("aria-expanded", "false");
    button?.classList.remove("on");
    if (was) convo.scrollTop = was.pinned ? convo.scrollHeight : was.top;
    const input = $("#as-input");
    if (input) { autosize(input); if (focus) input.focus(); }
  }

  // ---------------------------------------------------------------- highlighted text
  // Text highlighted in the main conversation can be asked about in a side chat: an action is shown by the
  // selection (#as-pick), and the composer's Side chat button takes the selection too (openSide). The passage is
  // taken into A.pick when the selection is made, so that it outlasts what can take the selection away before it
  // is used: a repaint of the conversation while an answer is arriving, and the press of a button.

  /** The text that is highlighted in the main conversation now, trimmed. "" with nothing highlighted, with
      whitespace alone, with a selection that begins or ends outside the conversation (in the composer, the side
      chat or the History view), and while there is nothing a side chat could be opened on. */
  function pickedNow() {
    const convo = $("#as-convo"), sel = window.getSelection();
    if (!A.shown || !convo || convo.hidden || A.side.open || A.history.open) return "";
    if (!sel || sel.isCollapsed || !sel.rangeCount) return "";
    if (!convo.contains(sel.anchorNode) || !convo.contains(sel.focusNode)) return "";
    if (!A.events.some((e) => e.type === "user")) return "";
    return sel.toString().trim();
  }

  /** The selection changed: take what is highlighted in the conversation, or let go of what was. A passage that
      is held (A.pick) stays until the person presses the mouse somewhere else. */
  function pickChanged() {
    const P = A.pick, text = pickedNow();
    if (text) { P.text = text; P.held = false; }
    else if (!P.held) P.text = "";
    placePick();
  }

  /** Let go of the passage, and of the selection it was taken from if that is still in the conversation. */
  function dropPick() {
    const P = A.pick, convo = $("#as-convo"), sel = window.getSelection();
    P.text = ""; P.held = false; P.dragging = false;
    if (convo && sel && sel.rangeCount && !sel.isCollapsed && convo.contains(sel.anchorNode) && convo.contains(sel.focusNode)) sel.removeAllRanges();
    placePick();
  }

  /** Show the action by the highlighted text, or hide it. It goes above where the selection begins, under the
      selection where there is no room above, and stays inside the part of the conversation that is on screen;
      a selection that has been scrolled out of sight has none. A passage that is held has no selection to be
      put by: the action stays where it was. It is not shown while the mouse is still selecting. */
  function placePick() {
    const P = A.pick, btn = $("#as-pick"), convo = $("#as-convo");
    if (!btn || !convo) return;
    if (!P.text || P.dragging || convo.hidden || A.side.open || A.history.open) return void (btn.hidden = true);
    const box = convo.getBoundingClientRect(), right = box.left + convo.clientWidth;
    const put = (x, y) => {
      btn.hidden = false;
      const host = btn.parentElement.getBoundingClientRect();
      btn.style.left = `${Math.max(box.left + 8, Math.min(x, right - btn.offsetWidth - 8)) - host.left}px`;
      btn.style.top = `${y - host.top}px`;
    };
    if (pickedNow() !== P.text) {
      // Held, and no longer highlighted. Where there was no action yet, it goes in the conversation's corner.
      if (btn.hidden) { btn.hidden = false; put(right, box.bottom - btn.offsetHeight - 8); }
      return;
    }
    const range = window.getSelection().getRangeAt(0), all = range.getBoundingClientRect();
    const top = Math.max(all.top, box.top), bottom = Math.min(all.bottom, box.bottom);
    if (bottom <= top) return void (btn.hidden = true);
    btn.hidden = false;
    const h = btn.offsetHeight, gap = 6;
    const first = [...range.getClientRects()].find((r) => r.width > 0 && r.height > 0);
    put(first && first.top >= box.top ? first.left : all.left,
      top - h - gap >= box.top ? top - h - gap : bottom + gap + h <= box.bottom ? bottom + gap : top + gap);
  }

  /** Before the conversation is repainted: where the highlighted passage is in it, counted in characters of its
      text, so that it can be highlighted again in what replaces it (pickAfter). Null with none highlighted. */
  function pickBefore(el) {
    const P = A.pick, sel = window.getSelection(), text = pickedNow();
    if (!text) return null;
    const at = (node, offset) => { const r = document.createRange(); r.selectNodeContents(el); r.setEnd(node, offset); return r.toString().length; };
    P.text = text;
    P.held = true;   // the nodes it is in are about to go
    return { anchor: at(sel.anchorNode, sel.anchorOffset), focus: at(sel.focusNode, sel.focusOffset) };
  }

  /** After the repaint: highlight the passage again where it was, if the same text is there, which it is
      while an answer only grows. Otherwise the passage stays held, with nothing highlighted. */
  function pickAfter(el, was) {
    if (!was) return;
    const P = A.pick, sel = window.getSelection();
    // The text node, and the place in it, that `count` characters of the conversation's text reach: for where
    // the selection ends the last character of a node, for where it begins the first of the next.
    const point = (count, ends) => {
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(), left = count; node; node = walker.nextNode()) {
        if (left < node.data.length || (ends && left === node.data.length)) return [node, left];
        left -= node.data.length;
      }
      return null;
    };
    const forward = was.anchor <= was.focus;
    const anchor = point(was.anchor, !forward), focus = point(was.focus, forward);
    if (anchor && focus) {
      sel.setBaseAndExtent(anchor[0], anchor[1], focus[0], focus[1]);
      if (sel.toString().trim() === P.text) return void (P.held = false);
    }
    sel.removeAllRanges();
  }

  document.addEventListener("selectionchange", pickChanged);
  // A press on either button that opens a side chat must not cost the passage: it is held, and the press is kept
  // from collapsing the selection. A press anywhere else ends the hold, and one in the conversation may be the
  // start of a new selection, so the action is not shown again until the mouse is let go.
  document.addEventListener("mousedown", (e) => {
    const P = A.pick, on = e.target instanceof Element ? e.target : e.target?.parentElement;
    if (on?.closest("#as-pick, #as-side")) {
      if (P.text) { P.held = true; e.preventDefault(); }
      return;
    }
    if (P.held) { P.held = false; P.text = pickedNow(); }
    P.dragging = e.button === 0 && !!on?.closest("#as-convo");
    placePick();
  }, true);
  const pickReleased = () => { if (A.pick.dragging) { A.pick.dragging = false; pickChanged(); } };
  document.addEventListener("mouseup", pickReleased, true);
  window.addEventListener("blur", pickReleased);
  window.addEventListener("resize", placePick);

  // ---------------------------------------------------------------- side chat
  // A second conversation opened from the main one, to ask a follow-up about it, or about the passage that is
  // highlighted in it (A.pick). It is shown in place of the conversation and the composer, with a composer of
  // its own, and with the passage quoted above its transcript. The backend answers it from the main conversation
  // as that stands (assistant_side_send) and writes nothing to it, so the main chat is never stopped, asked or
  // added to from here: it keeps polling and repainting underneath, and the side chat's header says what it is
  // doing. Closing the side chat ends it and shows the main conversation again, as it is by then.

  /** Open a side chat of the conversation that is showing: about the text that is highlighted in it, or with
      none about the whole of it. With nothing said in that yet there is nothing to follow up on. */
  async function openSide() {
    const S = A.side, key = chatKey(), project = A.project, item = A.item;
    if (S.open || S.opening || A.history.open) return;
    if (!A.events.some((e) => e.type === "user")) return void toast("There's nothing to follow up on yet. Ask in this chat first, then open a side chat.", "error");
    const about = A.pick.text;   // as it was highlighted: the conversation may have been repainted since
    S.opening = true;
    let made = null;
    try { made = await call("assistant_side_open", project, item, ...(about ? [about] : [])); } catch { /* call() has said why */ }
    S.opening = false;
    if (!made) return;
    const view = $("#as-side-view"), convo = $("#as-convo"), form = $("#as-form");
    if (key !== chatKey() || !A.shown || A.history.open || !view || !convo || !form) {
      // The person has gone elsewhere meanwhile: the side chat that was made for them is not one they will see.
      return void api().assistant_side_close(project, made.id, item).catch(() => {});
    }
    // The passage as the side chat has it, which is what its model is given: cut, and marked as cut, if it was very long.
    Object.assign(S, { open: true, id: made.id, project, item, events: [], v: 0, running: false, worked: false, quote: typeof made.quote === "string" ? made.quote : about });
    merge(made, S);
    dropPick();   // it is the side chat's now: the next one starts with nothing highlighted
    // Where the main conversation was scrolled to: a hidden element has no scroll position to come back to.
    S.scroll = { top: convo.scrollTop, pinned: convo.scrollHeight - convo.scrollTop - convo.clientHeight < 80 };
    convo.hidden = form.hidden = true;
    view.hidden = false;
    const input = $("#as-side-input");
    input.value = "";
    input.placeholder = S.quote ? SIDE_ASK.quote : SIDE_ASK.chat;
    autosize(input);
    $("#as-side-quote").hidden = !S.quote;
    $("#as-side-quote-text").textContent = S.quote;
    $("#as-side-quote-text").scrollTop = 0;
    syncSide();
    renderSide(true);
    input.focus();
  }

  /** Close the side chat and show the main conversation again, as it is now, with the composer and whatever
      was typed in it. The backend is told, which stops an answer the side chat was still giving. `focus` puts
      the caret back in the main composer. Safe to call with no side chat open or the chat's elements gone. */
  function closeSide(focus = false) {
    const S = A.side, was = S.scroll;
    if (!S.open) return;
    api().assistant_side_close(S.project, S.id, S.item).catch(() => {});   // nothing to say if it had already ended
    clearTimeout(S.timer);
    Object.assign(S, { open: false, id: "", project: null, item: "", events: [], v: 0, running: false, scroll: null, worked: false, quote: "" });
    const view = $("#as-side-view"), convo = $("#as-convo"), form = $("#as-form");
    if (!view || !convo || !form) return;
    view.hidden = true;
    convo.hidden = form.hidden = false;
    $("#as-side-convo").innerHTML = "";
    $("#as-side-quote").hidden = true;
    $("#as-side-quote-text").textContent = "";
    if (was) convo.scrollTop = was.pinned ? convo.scrollHeight : was.top;
    const input = $("#as-input");
    if (input) { autosize(input); if (focus) input.focus(); }
  }

  /** What the main chat is doing, in the open side chat's header: answering, waiting for an OK that only the
      main chat can take, or done with the answer it was giving when the side chat was opened. */
  function syncSide() {
    const S = A.side, el = $("#as-side-main");
    if (!S.open || !el) return;
    const last = A.events[A.events.length - 1];
    const waiting = A.running && last?.type === "tool" && last.state === "pending";
    if (A.running) S.worked = true;
    const state = waiting ? "waiting" : A.running ? "answering" : S.worked ? "done" : "";
    el.hidden = !state;
    el.dataset.state = state;
    el.innerHTML = waiting ? "The main chat is waiting for your OK. Go back to answer it."
      : A.running ? '<span class="spinner"></span>The main chat is still answering.'
      : S.worked ? "The main chat has finished answering." : "";
  }

  function renderSide(force = false) {
    const S = A.side, el = $("#as-side-convo");
    if (!S.open || !el) return;
    const html = convoHtml(S.events, S.running, () => `<div class="as-empty"><h3>${S.quote ? "Ask about the highlighted text" : "Ask a follow-up"}</h3><p>${S.quote ? SIDE_EMPTY_QUOTE : SIDE_EMPTY}</p></div>`);
    const send = $("#as-side-send");
    if (send) { send.textContent = S.running ? "Stop" : "Send"; send.className = `btn btn-sm ${S.running ? "btn-secondary" : "btn-primary"}`; }
    if (!force && el.dataset.sig === String(html.length) + ":" + S.id + ":" + S.v) return;
    const pinned = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    el.dataset.sig = String(html.length) + ":" + S.id + ":" + S.v;
    el.innerHTML = html;
    if (pinned || force) el.scrollTop = el.scrollHeight;
  }

  async function pollSide() {
    const S = A.side, id = S.id;
    if (!A.shown || !S.open) return;
    let update;
    try { update = await api().assistant_side_poll(S.project, id, S.v, S.item); } catch { return; }
    if (!S.open || S.id !== id) return;
    const was = S.running;
    merge(update, S);
    if (update.events.length || was !== S.running) renderSide();
    scheduleSide();
  }

  function scheduleSide() {
    const S = A.side;
    clearTimeout(S.timer);
    if (A.shown && S.open && S.running) S.timer = setTimeout(pollSide, 400);
  }

  /** Send what is in the side chat's composer to the side chat, or stop the answer it is giving. */
  async function submitSide() {
    const S = A.side, id = S.id, input = $("#as-side-input");
    if (!S.open || !input) return;
    if (S.running) { await api().assistant_side_stop(S.project, id, S.item).catch(() => {}); return void pollSide(); }
    const text = input.value.trim();
    if (!text) return;
    let update;
    try { update = await call("assistant_side_send", S.project, id, text, S.item); } catch { return; }
    if (!S.open || S.id !== id) return;
    input.value = ""; autosize(input);
    S.events = []; S.v = 0;
    merge(update, S);
    renderSide(true);
    scheduleSide();
  }

  async function loadSuggestions(project) {
    if (A.given) { A.suggestions = A.given; if (!A.events.length) renderConvo(true); return; }
    const list = [];
    try {
      const board = await api().factory_board(project);
      const pr = board.items.filter((i) => i.pr_number).sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0))[0];
      if (pr) {
        list.push(`Check out pull request #${pr.pr_number} and run it locally so I can try it`);
        list.push(`Walk me through what pull request #${pr.pr_number} changed`);
      }
    } catch { /* suggestions are optional */ }
    list.push("Explain how this codebase is organised", "Suggest three improvements and file the best one as an issue");
    if (project !== A.project || A.item) return;
    A.suggestions = list.slice(0, 4);
    if (!A.events.length) renderConvo(true);
  }

  async function loadModels() {
    if (A.models && !A.models.error) return;   // a list that failed to load is tried again
    try { A.models = await api().assistant_models(); } catch (e) { A.models = { models: [], error: errMsg(e) }; }
    renderModel(true);
  }

  /** Show a chat inside `el`: the project's, or with opts.item the one about that work item. */
  async function show(project, el, opts = {}) {
    const item = String(opts.item || "");
    if (chatKey(project, item) !== chatKey()) { A.events = []; A.v = 0; A.running = false; A.info = null; A.suggestions = null; A.open.clear(); A.answered.clear(); }
    A.project = project;
    A.item = item;
    A.given = opts.suggestions || null;
    A.shown = true;
    A.customModel = false;
    closeHistory();   // the skeleton starts on the conversation, whichever chat was showing before
    closeSide();
    dropPick();
    const key = chatKey();
    skeleton(el);
    let info;
    try { info = await api().assistant_open(project, item); } catch (e) {
      if (key === chatKey() && $("#as-convo")) $("#as-convo").innerHTML = `<div class="turn"><div class="dr-note bad">${esc(errMsg(e))}</div></div>`;
      return;
    }
    if (key !== chatKey() || !A.shown) return;
    A.info = info;
    A.events = []; A.v = 0;
    merge(info);
    A.model = info.assistant_model_id || "";
    A.defaultModel = info.default_model_id || "";
    renderModel();
    $("#as-ws").textContent = info.workspace;
    renderConvo(true);
    schedule();
    if (!item) loadModels();
    loadSuggestions(project);
  }

  function hide() { A.shown = false; clearTimeout(A.timer); closeHistory(); closeSide(); dropPick(); modelPicker.close(); }

  /** Put text in the composer, e.g. from an item's "Ask the assistant" button. */
  function prefill(project, text, item = "") {
    A.drafts[chatKey(project, item)] = text;
    const input = $("#as-input");
    if (input && A.shown && chatKey(project, item) === chatKey()) { closeHistory(); closeSide(); input.value = text; autosize(input); input.focus(); }
  }

  // Escape in the History view goes back to the chat. It is taken here, on the way down, so that the app's own
  // Escape (which closes the item's panel) does not run as well. A dialog or the setup wizard on top keeps its Escape.
  // While a title is being renamed it only closes that text box, with the title as it was, and the view stays.
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !A.shown || !A.history.open || !$("#as-history-view")?.getClientRects().length) return;
    if (modelPicker.isOpen()) return;   // the model picker's open list takes this Escape (pickList)
    if (document.querySelector(".modal:not([hidden])") || window.Setup?.isOpen?.()) return;
    if (A.history.renaming && e.isComposing) return;   // the input method's own Escape
    e.preventDefault();
    e.stopPropagation();
    if (A.history.renaming) return endRename(false, true);
    closeHistory(true);
  }, true);

  document.addEventListener("DOMContentLoaded", () => $("#as-issues-form")?.addEventListener("submit", fileIssues));
  if (document.readyState !== "loading") $("#as-issues-form")?.addEventListener("submit", fileIssues);

  window.Assistant = { show, hide, prefill, pickList };
})();
