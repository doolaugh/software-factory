// First-run setup wizard: choose the AWS account, check what the deploy
// needs, store the GitHub token, and deploy AWS Software Factory into that account.
// Backed by desktop/setup_api.py. Opens by itself when no runtime is
// configured; reopen it from Settings.
(() => {
  "use strict";

  const { $, $$, esc, api, call, toast, errMsg, ICONS } = window.CA;

  const STEPS = [
    { key: "account", title: "AWS account", sub: "Where it runs" },
    { key: "requirements", title: "Requirements", sub: "What the deploy needs" },
    { key: "github", title: "GitHub", sub: "How agents reach your repos" },
    { key: "deploy", title: "Deploy", sub: "Create it in your account" },
  ];
  const TOKEN_URL = "https://github.com/settings/tokens/new?scopes=repo&description=AWS%20Software%20Factory";

  const W = {
    open: false, step: "account", state: null,
    identity: null,       // setup_use_account() result once the account is confirmed
    checks: null, deploy: null,
    accounts: null,       // setup_github_accounts(): the GitHub tokens stored in this AWS account, by whose they are
    models: null,         // setup_models(): the models this account can use, for the picker
    customModel: false,   // "Other model id" chosen in the picker
    lines: [], logOpen: false, timer: null, busy: false, done: false,
    hasProjects: false,   // set when setup finishes: a redeploy keeps the projects already connected
    unseen: false,        // a deploy ended while setup was closed: show how it went when setup is next opened
    rollout: null,        // the timer that re-reads the runtime's status while AWS is rolling it out (watchRollout)
  };

  const stepIndex = (key = W.step) => STEPS.findIndex((s) => s.key === key);
  const spinner = '<span class="spinner"></span>';
  const fmtTime = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  const ROLLING = /^(CREATING|UPDATING)$/;   // the runtime's status while AWS is rolling out a create or an update
  const ROLLOUT_POLL_MS = 5000;

  // What's finished, which decides how far ahead the rail lets you jump.
  const complete = {
    account: () => !!W.identity,
    requirements: () => !!W.checks && W.checks.every((c) => c.ok || !c.blocking),
    github: () => !!W.accounts?.accounts?.some((a) => a.default && a.valid),
    deploy: () => W.done,
  };

  function renderRail() {
    const at = stepIndex();
    $("#setup-steps").innerHTML = STEPS.map((s, i) => {
      const done = complete[s.key]();
      const reachable = i <= at || STEPS.slice(0, i).every((p) => complete[p.key]());
      return `<li><button class="setup-step${s.key === W.step ? " now" : ""}${done ? " done" : ""}" data-step="${s.key}" ${reachable && !W.deploy?.running ? "" : "disabled"}>
        <i>${done ? ICONS.check : i + 1}</i><span><b>${s.title}</b><em>${s.sub}</em></span></button></li>`;
    }).join("");
  }

  function foot(next, { label = "Continue", enabled = true, back = true } = {}) {
    const i = stepIndex();
    return `<div class="setup-foot">
      ${back && i > 0 ? `<button class="btn btn-ghost" data-go="${STEPS[i - 1].key}">Back</button>` : ""}
      <span class="spacer"></span>
      ${next ? `<button class="btn btn-primary btn-lg" data-go="${next}" ${enabled ? "" : "disabled"}>${label}</button>` : ""}
    </div>`;
  }

  // ---------------------------------------------------------------- steps
  function accountHtml() {
    const s = W.state;
    const id = W.identity;
    const profiles = ['<option value="">Default credentials</option>']
      .concat(s.profiles.map((p) => `<option value="${esc(p)}" ${p === s.profile ? "selected" : ""}>${esc(p)}</option>`)).join("");
    const regions = s.regions.map((r) => `<option ${r === s.region ? "selected" : ""}>${r}</option>`).join("");
    const none = !s.profiles.length && !s.has_env_credentials;
    return `
      <h1>Which AWS account should it run in?</h1>
      <p class="setup-lede">AWS Software Factory is deployed into your own account: the agent sandboxes, the queue, and your GitHub token all live there. Nothing is sent anywhere else.</p>
      ${none ? `<div class="dr-note warn"><b>No AWS credentials found on this Mac.</b> Install the AWS CLI and run <code>aws configure</code> (or <code>aws configure sso</code>) in a terminal, then press “Look again”.</div>` : ""}
      <div class="setup-card">
        <div class="f-grid">
          <label class="field"><span>Credentials profile</span><select id="su-profile">${profiles}</select>
            <small>From <code>~/.aws</code>. It needs permission to create IAM roles, Lambda functions and the other resources listed at the last step; an administrator profile works.</small></label>
          <label class="field"><span>Region</span><select id="su-region">${regions}</select>
            <small>Regions where the agent runtime is available.</small></label>
        </div>
        <div class="f-row-actions">
          <button class="btn btn-secondary" data-su="check-account">${W.busy ? spinner : ""}Check this account</button>
          ${none ? '<button class="btn btn-ghost" data-su="reload">Look again</button>' : ""}
        </div>
        ${id ? `<div class="conn-result ok"><dl>
            <dt>Account</dt><dd>${esc(id.account)}</dd>
            <dt>Signed in as</dt><dd title="${esc(id.arn)}">${esc(id.arn.split(":").pop())}</dd>
            <dt>Region</dt><dd>${esc(id.region)}</dd>
            ${id.existing.runtime_arn ? `<dt>Found</dt><dd>AWS Software Factory is already deployed here</dd>` : ""}
          </dl></div>` : ""}
      </div>
      ${foot("requirements", { enabled: !!id })}`;
  }

  // The checks setup_check_requirements runs, in order (setup_api.py).
  const CHECK_LABELS = ["AWS CLI", "Docker is running", "Docker can build ARM64 images", "Bedrock model access"];

  function requirementsHtml() {
    // While the checks run, show their rows with a spinner so nothing below them moves when the results land.
    const rows = W.checks ? W.checks.map((c) => `
      <div class="su-check ${c.ok ? "ok" : c.blocking ? "bad" : "warn"}">
        <span class="ev-icon ${c.ok ? "ok" : c.blocking ? "bad" : ""}">${c.ok ? ICONS.check : c.blocking ? ICONS.x : ICONS.alert}</span>
        <div><b>${esc(c.label)}</b><span>${esc(c.detail)}</span>${c.ok ? "" : `<p>${esc(c.fix)}</p>`}</div>
      </div>`).join("") : CHECK_LABELS.map((label) => `
      <div class="su-check pending">
        <span class="ev-icon">${spinner}</span>
        <div><b>${esc(label)}</b><span>Checking…</span></div>
      </div>`).join("");
    const blocked = W.checks && !complete.requirements();
    return `
      <h1>A few things the deploy needs</h1>
      <p class="setup-lede">The agent's sandbox image is built on this Mac and uploaded to your account, so Docker has to be running. Agents think with a model on Amazon Bedrock, which your account has to have access to.</p>
      <div class="setup-card">
        ${rows}
        ${modelPickerHtml()}
        <div class="f-row-actions"><button class="btn btn-secondary" data-su="recheck" ${W.checks ? "" : "disabled"}>Check again</button></div>
      </div>
      ${foot("github", { enabled: !!W.checks && !blocked })}`;
  }

  const FAMILY_NOTE = {
    fable: "Most capable", mythos: "Most capable, for approved organizations", opus: "Strongest reasoning",
    sonnet: "Balanced speed and quality", haiku: "Fastest and cheapest",
    gpt: "OpenAI models served by Bedrock", ergo: "Amazon models served by Bedrock",
  };

  const MODEL_OTHER = "__other";   // the picker's "Other model id…": not a model id

  /** What the model picker offers, in the order it lists it, from the models Bedrock offers this account: the
      Claude models in a group for each family, then the OpenAI ones in a group of their own, then the Amazon Ergo
      ones in another, then "Other model id…". An entry whose `provider` is neither "openai" nor "amazon", or that
      has none, is a Claude model. The list comes ordered, and is grouped here, never sorted.
      `rows` holds the groups ({ heading, options: [[value, label]] }) and the last option, `value` is the option
      that is chosen, and `custom` says that it is "Other model id…". */
  function modelChoices() {
    const list = W.models?.models || [];
    const current = W.state.model_id;
    const known = list.some((m) => m.id === current);
    const custom = W.customModel || (!known && !!current);
    const option = (m) => [m.id, `${m.name}${m.legacy ? " (legacy)" : ""}${m.scope === "global" ? " · global routing" : ""}`];
    const group = (heading, models) => (models.length ? [{ heading, options: models.map(option) }] : []);
    const families = {};
    for (const m of list) if (m.provider !== "openai" && m.provider !== "amazon") (families[m.family] ||= []).push(m);
    const rows = [
      ...Object.entries(families).flatMap(([family, models]) => group(`Claude ${family[0].toUpperCase() + family.slice(1)} · ${FAMILY_NOTE[family] || ""}`, models)),
      ...group(`OpenAI GPT · ${FAMILY_NOTE.gpt}`, list.filter((m) => m.provider === "openai")),
      ...group(`Amazon Ergo · ${FAMILY_NOTE.ergo}`, list.filter((m) => m.provider === "amazon")),
      [MODEL_OTHER, "Other model id…"],
    ];
    // With no model chosen yet the first one listed is, as the first option of a <select> was.
    return { custom, rows, value: custom ? MODEL_OTHER : known ? current : rows[0].options?.[0][0] ?? MODEL_OTHER };
  }

  // The picker is a button (#su-model-pick) and, while it is open, a list the page draws itself (#su-model-list):
  // the one the chat's model picker has (pickList in assistant.js). The picker sits low on the page, so its list
  // opens above the button when that is where the room is. Every repaint of the step makes a new button: render()
  // hands an open list on to it.
  const modelPicker = window.Assistant.pickList({
    id: "su-model-list", label: "Default model", button: () => $("#su-model-pick"),
    choices: modelChoices, choose: chooseModel, flip: true,
  });

  /** The model agents think with. The button has the chosen option as its `value`, which go() reads. */
  function modelPickerHtml() {
    const M = W.models;
    const current = W.state.model_id;
    if (!M) return `<div class="su-model"><b>Model</b><div class="loading" style="justify-content:flex-start">${spinner}Listing the models on Bedrock…</div></div>`;
    const { custom, value } = modelChoices();
    const chosen = M.models.find((m) => m.id === current);
    return `
      <div class="su-model">
        <div class="field"><span><label for="su-model-pick">Default model</label></span>
          <button type="button" id="su-model-pick" class="pick-button" value="${esc(value)}" aria-label="Default model" aria-haspopup="listbox" aria-expanded="false" aria-describedby="su-model-value"><span id="su-model-value">${esc(modelPicker.label())}</span>${window.Assistant.pickList.chevron}</button>
          <small>${M.error ? `Couldn't list the models (${esc(M.error)}). Enter a model id instead.`
            : custom ? "Any Bedrock model id or inference profile your account can call."
            : `${esc(chosen ? FAMILY_NOTE[chosen.provider === "openai" ? "gpt" : chosen.provider === "amazon" ? "ergo" : chosen.family] || "" : "")}. Inference profile <code>${esc(current)}</code>. The check above confirms your account can call it.`}</small>
          <small>Agents use this model unless their project chooses another: each project can override it when you connect it or in its Configuration tab. You can change the default at any time in Settings, without redeploying.</small>
        </div>
        ${custom || M.error ? `<label class="field"><span>Model id</span><input id="su-model" class="code" value="${esc(current)}" spellcheck="false" placeholder="Bedrock model id or inference profile"></label>` : ""}
      </div>`;
  }

  /** An option of the picker's list was chosen, and the list has closed with the keyboard on the button. A model
      that is not the one already chosen is checked: the checks include a real call to it. "Other model id…"
      shows the "Model id" box and puts the keyboard in it. */
  function chooseModel(value) {
    if (value === modelChoices().value) return void (value === MODEL_OTHER && $("#su-model")?.focus());
    W.customModel = value === MODEL_OTHER;
    if (W.customModel) { render(); return void $("#su-model")?.focus(); }
    W.state.model_id = value;
    loadChecks();
  }

  async function loadModels() {
    try { W.models = await api().setup_models(); } catch (e) { W.models = { models: [], error: errMsg(e) }; }
    if (W.step === "requirements") render();
  }

/** One connected GitHub account: whose the token is, what it is, and what can be done with it. */
  function accountRowHtml(a) {
    const facts = a.valid
      ? [a.kind && `${a.kind} token`, a.scopes?.length && a.scopes.join(", "), a.projects ? `${a.projects} project${a.projects === 1 ? "" : "s"}` : ""].filter(Boolean).join(" · ")
      : a.error || "The stored token doesn't work.";
    return `
      <div class="set-account${a.valid ? "" : " bad"}">
        <b>${esc(a.login || "Unknown account")}</b>
        ${a.default ? '<span class="tag-default">Default</span>' : ""}
        <span class="muted">${esc(facts)}</span><span class="spacer"></span>
        ${a.default || !a.valid ? "" : `<button class="btn btn-ghost btn-sm" data-su="default-account" data-login="${esc(a.login)}">Make default</button>`}
        ${a.default || a.projects ? "" : `<button class="btn btn-ghost btn-sm" data-su="remove-account" data-login="${esc(a.login)}">Remove</button>`}
      </div>`;
  }

  function githubHtml() {
    const A = W.accounts;
    const rows = A?.accounts || [];
    let list = `<div class="loading" style="justify-content:flex-start">${spinner}Looking for stored tokens…</div>`;
    if (A) {
      list = (A.failed ? `<div class="conn-result bad">${esc(A.failed)}</div>` : "")
        + (rows.length ? `
          <div class="su-accounts">${rows.map(accountRowHtml).join("")}</div>
          <p class="su-note">New projects use the default account. Any project can use another one of these instead: choose it when you connect the project, or later in its Configuration tab.</p>` : "");
    }
    return `
      <h1>Give agents access to GitHub</h1>
      <p class="setup-lede">Agents clone your repos, push branches and open pull requests with a GitHub token. You can add one for each GitHub account you work in. They're stored in AWS Secrets Manager in your account, and this app never shows them again.</p>
      <div class="setup-card">
        ${list}
        <ol class="su-how">
          <li><button class="linkish" data-su="open-token-page">Create a token on GitHub</button> with the <code>repo</code> scope ticked (the link fills that in), while signed in to the account it's for. It can reach every repo that account can, create new ones, and manage webhooks.</li>
          <li>Copy the token and paste it here.</li>
        </ol>
        <label class="field"><span>${rows.length ? "Add another GitHub token" : "GitHub token"}</span>
          <input id="su-token" type="password" class="code" placeholder="ghp_… or github_pat_…" autocomplete="off" spellcheck="false">
          <small>A fine-grained token also works if it covers all repositories with read and write access to Contents, Issues, Pull requests, Webhooks and Administration.${rows.length ? " A token for an account already listed replaces that account's token." : ""}</small></label>
        <div class="f-row-actions"><button class="btn btn-secondary" data-su="save-token">${W.busy ? spinner : ""}Check and add it</button></div>
      </div>
      ${foot("deploy", { enabled: complete.github() })}`;
  }

  /** When the runtime was last updated, which every deploy does; its status says how that went. */
  function lastDeployHtml(ex) {
    const status = ex.runtime_status || "";
    return [
      ex.deployed_at ? `Last deployed ${esc(new Date(ex.deployed_at * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }))}` : "",
      ex.runtime_version ? `runtime version ${esc(ex.runtime_version)}` : "",
      status === "READY" ? "ready" : ROLLING.test(status) ? "AWS is still rolling it out"
        : /FAILED$/.test(status) ? `<b>its last rollout failed (${esc(status)}); update the deployment to try again</b>` : esc(status.toLowerCase()),
    ].filter(Boolean).join(" · ");
  }

  function deployHtml() {
    const d = W.deploy;
    const id = W.identity;
    if (W.done) {
      return `
        <div class="su-done">
          <div class="su-done-mark">${ICONS.check}</div>
          <h1>You're set up</h1>
          <p class="setup-lede">AWS Software Factory is running in account ${esc(id?.account || d?.account || "")} (${esc(id?.region || d?.region || W.state.region)})${W.adopted ? ", using the deployment that was already there; nothing in your account was changed" : ""}. ${W.hasProjects
            ? (W.adopted ? "Your projects are still connected." : "Your projects are still connected and will use the new deploy from here on.")
            : "Connect a repo, describe what you want built, and agents take it from there."}</p>
          <div class="f-row-actions" style="justify-content:center">
            <button class="btn btn-primary btn-lg" data-su="finish-factory">${W.hasProjects ? "Back to your projects" : "Connect your first project"}</button>
          </div>
        </div>`;
    }
    if (d?.started && (d.running || d.ok === false)) {
      const at = d.stages.findIndex((s) => s.key === d.stage);
      const stages = d.stages.map((s, i) => {
        const state = d.ok === false && i === at ? "bad" : i < at ? "done" : i === at ? "now" : "";
        return `<div class="su-stage ${state}"><i>${state === "done" ? ICONS.check : state === "bad" ? ICONS.x : state === "now" ? spinner : ""}</i>${esc(s.label)}</div>`;
      }).join("");
      return `
        <h1>${d.running ? "Deploying to your account…" : "The deploy didn't finish"}</h1>
        <p class="setup-lede">${d.running ? "This usually takes 5 to 10 minutes; most of it is building and uploading the agent image. The last step waits for AWS to finish rolling out the agent runtime. You can close setup and keep working, or quit the app: the deploy carries on, and Run setup in Settings brings you back to it." : "Nothing is lost: fix the problem below and deploy again. It picks up what's already there."}</p>
        <div class="setup-card">
          <div class="su-stages">${stages}</div>
          ${d.ok === false ? `<div class="dr-note bad">${esc(d.error || "The deploy failed.")}</div>` : ""}
          <div class="f-row-actions">
            <span class="muted" id="su-elapsed">${d.running ? `Elapsed ${fmtTime(d.elapsed)}` : ""}</span><span class="spacer"></span>
            <button class="btn btn-ghost btn-sm" data-su="toggle-log">${W.logOpen ? "Hide log" : "Show log"}</button>
            ${d.running ? '<button class="btn btn-secondary btn-sm" data-su="cancel-deploy">Cancel</button>' : '<button class="btn btn-primary" data-su="deploy">Deploy again</button>'}
          </div>
          ${W.logOpen ? `<pre class="pv-log su-log" id="su-log">${esc(W.lines.slice(-400).join("\n") || "No output yet.")}</pre>` : ""}
        </div>
        ${d.running ? "" : foot(null)}`;
    }
    const existing = id?.existing?.runtime_arn;
    // A deployment that reads its model from the factory's settings switches without an update;
    // an older one only gets a different model by being updated.
    const live = !!id?.existing?.model_live;
    const deployedModel = id?.existing?.model_id;
    const modelChange = existing && deployedModel && deployedModel !== W.state.model_id;
    const modelName = (mid) => W.models?.models.find((m) => m.id === mid)?.name || mid;
    const ex = id?.existing || {};
    const lastDeploy = existing && (ex.deployed_at || ex.runtime_status) ? `<p class="muted" id="su-last-deploy" style="margin:0">${lastDeployHtml(ex)}</p>` : "";
    return `
      <h1>${existing ? "AWS Software Factory is already deployed here" : "Ready to deploy"}</h1>
      <p class="setup-lede">${existing
        ? `Account ${esc(id.account)} already has a deployment in ${esc(id.region)}. Use it as it is, which changes nothing in your account, or update it: that rebuilds the agents and the factory from this version of the app and takes a few minutes.${modelChange ? (live ? ` Either way its agents switch from <b>${esc(modelName(deployedModel))}</b> to <b>${esc(modelName(W.state.model_id))}</b>, from their next run.`
          : ` Its agents use <b>${esc(modelName(deployedModel))}</b>; update it to switch them to <b>${esc(modelName(W.state.model_id))}</b>.`) : ""}`
        : `This creates everything AWS Software Factory needs in account ${esc(id?.account || "")}, region ${esc(id?.region || W.state.region)}.`}</p>
      <div class="setup-card">
        ${lastDeploy}
        <ul class="su-creates">
          <li><b>Agent runtime</b><span>Bedrock AgentCore Runtime, a container registry for its image, and an IAM role for the sandboxes</span></li>
          <li><b>Factory</b><span>A DynamoDB table, three Lambda functions, an SQS queue, a one-minute schedule and a webhook endpoint</span></li>
          <li><b>Storage and monitoring</b><span>Two S3 buckets, a CloudWatch dashboard and alarms</span></li>
        </ul>
        <p class="muted" style="margin:0">Idle, this costs close to nothing. You pay AWS for sandbox time and Bedrock model usage while agents work.</p>
        <label class="field"><span>Alert email <em>(optional)</em></span><input id="su-email" type="email" placeholder="you@example.com" value="${esc(W.state.alarm_email)}">
          <small>Notified when an item fails or the factory itself has a problem. AWS sends a confirmation link first.</small></label>
      </div>
      <div class="setup-foot">
        <button class="btn btn-ghost" data-go="github">Back</button><span class="spacer"></span>
        ${existing && modelChange && !live ? `<button class="btn btn-secondary btn-lg" data-su="adopt" title="Changes nothing in your account; keeps ${esc(modelName(deployedModel))}">Use it as it is</button><button class="btn btn-primary btn-lg" data-su="deploy">Update the deployment</button>`
          : existing ? '<button class="btn btn-secondary btn-lg" data-su="deploy" title="Rebuilds the agents and the factory from this version of the app">Update the deployment</button><button class="btn btn-primary btn-lg" data-su="adopt" title="Changes nothing in your account">Use it as it is</button>'
          : '<button class="btn btn-primary btn-lg" data-su="deploy">Deploy to my account</button>'}
      </div>`;
  }

  function render() {
    renderRail();
    const html = { account: accountHtml, requirements: requirementsHtml, github: githubHtml, deploy: deployHtml }[W.step]();
    const onPicker = document.activeElement?.id === "su-model-pick";
    $("#setup-body").innerHTML = html;
    // The model picker's button is a new element. The keyboard stays on it if it was there, and an open list goes
    // to it, scrolled as it was; with no picker on the screen now, the list closes.
    if (onPicker) $("#su-model-pick")?.focus({ preventScroll: true });
    modelPicker.paint();
    const log = $("#su-log");
    if (log) log.scrollTop = log.scrollHeight;
    watchRollout();
  }

  // The "already deployed here" screen says how the runtime's last rollout is going. Read once, that
  // goes stale: it would say AWS is still rolling it out long after AWS has finished. So while the
  // status is CREATING or UPDATING and that screen is the one showing, it is read again every few seconds.
  const onExistingScreen = () => W.open && W.step === "deploy" && !W.done && !!W.identity?.existing?.runtime_arn
    && !(W.deploy?.started && (W.deploy.running || W.deploy.ok === false));
  const rollingOut = () => onExistingScreen() && ROLLING.test(W.identity.existing.runtime_status || "");

  function watchRollout() {
    if (!rollingOut()) { clearInterval(W.rollout); W.rollout = null; return; }
    if (W.rollout) return;
    let asking = false;
    W.rollout = setInterval(async () => {
      if (!rollingOut()) return void watchRollout();
      if (asking) return;   // the last answer is still on its way
      const asked = W.identity;
      let now;
      asking = true;
      try { now = await api().setup_use_account(asked.profile, asked.region); } catch { return; } finally { asking = false; }
      // Another account, or another screen, since it was asked; or the runtime couldn't be read this time.
      if (W.identity !== asked || !rollingOut() || !now.existing?.runtime_arn) return void watchRollout();
      const changed = ["runtime_status", "deployed_at", "runtime_version"].some((k) => now.existing[k] !== asked.existing[k]);
      asked.existing = now.existing;
      // Only that line: the rest of the screen has a field that may be half typed.
      const line = $("#su-last-deploy");
      if (changed && line) line.innerHTML = lastDeployHtml(now.existing);
      watchRollout();   // stops once it has settled
    }, ROLLOUT_POLL_MS);
  }

  // ---------------------------------------------------------------- flow
  async function go(step) {
    if (W.deploy?.running && step !== "deploy") return;
    // Carry what's typed on this screen before it's replaced.
    if ($("#su-model")) W.state.model_id = $("#su-model").value.trim() || W.state.model_id;
    if (W.state && $("#su-model-pick") && !W.customModel && $("#su-model-pick").value !== MODEL_OTHER) W.state.model_id = $("#su-model-pick").value;
    modelPicker.close();
    W.step = step;
    render();
    if (step === "requirements" && !W.checks) loadChecks();
    if (step === "requirements" && !W.models) loadModels();
    if (step === "github" && !W.accounts) loadAccounts();
  }

  // Setup is complete. Projects live in the account, not the deploy, so look for existing ones
  // before the closing screen offers to connect a "first" project.
  async function finished() {
    await window.CA.reloadSettings();
    try { W.hasProjects = (await api().factory_overview()).projects.length > 0; } catch { W.hasProjects = false; }
    W.done = true;
  }

  async function loadChecks() {
    W.checks = null;
    render();
    try { W.checks = await api().setup_check_requirements(W.state.model_id); } catch (e) { W.checks = [{ key: "error", label: "Couldn't run the checks", ok: false, blocking: true, detail: errMsg(e), fix: "" }]; }
    if (W.step === "requirements") render();
  }

  async function loadAccounts() {
    try { W.accounts = await api().setup_github_accounts(); } catch (e) { W.accounts = { accounts: [], failed: errMsg(e) }; }
    if (W.step === "github") render();
  }

  async function checkAccount() {
    if (W.busy) return;
    const [profile, region] = [$("#su-profile").value, $("#su-region").value];
    W.busy = true; W.state.profile = profile; W.state.region = region;
    render();
    try {
      W.identity = await call("setup_use_account", profile, region);
      W.state.model_id = W.identity.model_id;
      W.checks = W.accounts = W.models = null;   // they describe the previous account
      W.customModel = false;
      W.done = false;
    } catch { W.identity = null; } finally { W.busy = false; render(); }
  }

  async function saveToken() {
    if (W.busy) return;
    const token = $("#su-token").value;
    if (!token.trim()) { toast("Paste the token first.", "error"); return; }
    W.busy = true; render();
    try {
      const { added, ...accounts } = await call("setup_add_github_account", token);
      W.accounts = accounts;
      toast(`Stored the token for ${added.login}${added.default ? ", the default account" : ""}`, "success");
    } catch { /* shown */ } finally { W.busy = false; render(); }
  }

  /** "Make default" or "Remove" on a listed account. */
  async function accountAction(method, login, done) {
    if (W.busy) return;
    W.busy = true;
    try {
      W.accounts = await call(method, login);
      toast(done, "success");
    } catch { /* shown */ } finally { W.busy = false; render(); }
  }

  async function startDeploy() {
    const email = $("#su-email")?.value ?? W.state.alarm_email;
    W.state.alarm_email = email;
    W.lines = [];
    try { W.deploy = await call("setup_deploy", { alarm_email: email, model_id: W.state.model_id }); } catch { return; }
    W.lines = [...(W.deploy.lines || [])];
    render();
    follow();
  }

  /** Tell the app the deploy's outcome has been shown, so the next time it starts it doesn't show it again. */
  const seen = () => api().setup_deploy_seen().catch(() => { /* it is shown once more, at worst */ });

  function follow() {
    clearInterval(W.timer);
    W.timer = setInterval(async () => {
      let d;
      try { d = await api().setup_deploy_status(W.lines.length); } catch { return; }
      const stageChanged = d.stage !== W.deploy?.stage;
      W.lines.push(...(d.lines || []));
      W.deploy = d;
      if (!d.running) {
        clearInterval(W.timer);
        if (d.ok) { W.adopted = false; await finished(); window.CA.world?.celebrate(); }
        else W.logOpen = true;
        if (W.open) { render(); seen(); }
        else {
          // It ended while setup was closed: say so now, and keep the outcome for when setup is opened.
          W.unseen = true;
          if (d.ok) toast("The deploy finished: AWS Software Factory is up to date.", "success");
          else toast("The deploy didn't finish. Run setup from Settings to see why.", "error");
        }
        return;
      }
      if (!W.open || W.step !== "deploy") return;
      if (stageChanged) render();
      else {   // only the moving parts, so the page doesn't flicker
        const el = $("#su-elapsed"); if (el) el.textContent = `Elapsed ${fmtTime(d.elapsed)}`;
        const log = $("#su-log");
        if (log && d.lines?.length) { log.textContent = W.lines.slice(-400).join("\n"); log.scrollTop = log.scrollHeight; }
      }
    }, 1000);
  }

  async function action(name, el) {
    if (name === "check-account") return void checkAccount();
    if (name === "reload") { W.state = await api().setup_state(); return void render(); }
    if (name === "recheck") { W.state.model_id = $("#su-model")?.value.trim() || W.state.model_id; return void loadChecks(); }
    if (name === "open-token-page") return void api().open_url(TOKEN_URL);
    if (name === "save-token") return void saveToken();
    if (name === "default-account") return void accountAction("setup_default_github_account", el.dataset.login, `${el.dataset.login} is now the default for new projects`);
    if (name === "remove-account") {
      const ok = await window.CA.confirmDialog({ title: `Remove the GitHub account ${el.dataset.login}?`, body: "Its token is deleted from your AWS account. Nothing on GitHub changes.", ok: "Remove account" });
      if (!ok) return;
    }
    if (name === "remove-account") return void accountAction("setup_remove_github_account", el.dataset.login, `Removed ${el.dataset.login}`);
    if (name === "deploy") return void startDeploy();
    if (name === "cancel-deploy") return void call("setup_cancel_deploy");
    if (name === "toggle-log") { W.logOpen = !W.logOpen; return void render(); }
    if (name === "adopt") {
      try { await call("setup_adopt", W.identity.existing.runtime_arn, W.state.model_id); } catch { return; }
      W.adopted = true;
      await finished();
      return void render();
    }
    if (name === "finish-factory") { close(); window.CA.setMode("factory"); return; }
  }

  async function open() {
    W.open = true;
    $("#setup").hidden = false;
    $("#setup-body").innerHTML = `<div class="loading">${spinner}Loading…</div>`;
    try { W.state = await api().setup_state(); } catch (e) { $("#setup-body").innerHTML = `<div class="dr-note bad">${esc(errMsg(e))}</div>`; return; }
    const last = W.state.deploy;
    let outcome = false;
    if (last?.running) { W.deploy = last; W.lines = [...(W.deploy.lines || [])]; W.step = "deploy"; follow(); }
    else if (W.unseen || last?.unseen) {
      // It ended while setup was closed, or while the app was: show how it went, once.
      if (!W.unseen) {   // this session never saw it end, so what the app recorded is all there is
        W.deploy = last; W.lines = [...(last.lines || [])];
        if (last.ok) { W.adopted = false; await finished(); } else W.logOpen = true;
      }
      W.step = "deploy"; outcome = true;
      seen();
    }
    else if (W.done) {
      // Opened again after it finished: the closing screen has been seen. Look at the account
      // afresh, so the Deploy step offers to update the deployment that is there now.
      W.done = false;
      W.deploy = null;
      try { W.identity = await api().setup_use_account(W.state.profile, W.state.region); W.state.model_id = W.identity.model_id; }
      catch { W.identity = null; }
    }
    W.unseen = false;
    if (!W.identity && !W.deploy?.running && !outcome) W.step = "account";
    render();
  }

  function close() {
    W.open = false;
    modelPicker.close();
    $("#setup").hidden = true;
    watchRollout();   // nothing to keep fresh while setup is closed
    if (W.deploy?.running) toast("The deploy keeps running. Reopen setup from Settings to watch it.");
  }

  $("#setup").addEventListener("click", (e) => {
    if (e.target.closest("#su-model-pick")) return void modelPicker.toggle();
    const step = e.target.closest("[data-step], [data-go]");
    if (step) return void go(step.dataset.step || step.dataset.go);
    const a = e.target.closest("[data-su]");
    if (a) return void action(a.dataset.su, a);
  });
  $("#setup").addEventListener("keydown", (e) => {
    if (e.target.id === "su-model-pick") modelPicker.buttonKey(e);
    if (e.key === "Enter" && e.target.id === "su-model") { e.preventDefault(); action("recheck"); }
    if (e.key === "Enter" && e.target.id === "su-token") { e.preventDefault(); saveToken(); }
  });
  $("#setup-close").onclick = close;

  // A deploy outlives the app. One that was still running when the app last quit is followed from
  // here on, so its end is announced like any other's; one that ended meanwhile is shown when setup opens.
  async function resume() {
    let d;
    try { d = await api().setup_deploy_status(); } catch { return; }
    if (W.open || W.deploy) return;   // setup was opened meanwhile, and has it
    if (d.running) { W.deploy = d; W.lines = [...(d.lines || [])]; follow(); }
    else if (d.unseen && d.ok) toast("The deploy finished while the app was closed.", "success");
    else if (d.unseen) toast("The deploy didn't finish. Run setup from Settings to see why.", "error");
  }
  if (window.pywebview?.api) resume();
  else window.addEventListener("pywebviewready", resume, { once: true });

  window.Setup = { open, close, isOpen: () => W.open };
})();
