# AWS Software Factory

A sandboxed cloud coding agent, in the shape of Cursor's background/cloud
agents: give it a repo and a task, it works unattended inside an isolated
cloud sandbox (clone, edit, run tests, commit), you can watch it and send
follow-up messages while it's running, and it finishes by opening a pull
request.

It also runs as a **software factory**: many agents working a shared backlog
unattended. Label an issue in GitHub Issues, Jira or Linear and an agent
claims it under an atomic lock, pulls in the relevant code context, writes
the change, fixes whatever the compiler, linter and tests reject, and opens
a pull request. PRDs are broken into dependent sub-tasks automatically. See
[docs/factory.md](docs/factory.md) for how to use it, and
[docs/how-it-works.md](docs/how-it-works.md) for how it is built.

It's built on:

- **[Amazon Bedrock AgentCore Runtime](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/what-is-bedrock-agentcore.html)**
  for the sandbox. Each task runs in its own session, and each session gets
  a dedicated, isolated Firecracker microVM (its own filesystem, CPU,
  memory, network) that AWS provisions, keeps warm across follow-up
  messages for up to 8 hours, and tears down when you're done. That
  isolation is what makes this safe to point at a real repo and let it run
  shell commands unattended.
- **[Strands Agents](https://strandsagents.com/)** for the agent loop
  (tool-use loop, streaming), running **Claude Sonnet 5** via Bedrock.
- A small set of tools: `shell`, `read_file`/`write_file`/`list_dir`,
  `open_pull_request` (pushes the branch, opens a PR via the GitHub API), and
  `start_preview_server`/`screenshot_preview`/`stop_preview_server`, which run
  the repo's web app in the sandbox and screenshot it with headless Chromium
  so the agent can see the UI it's building.

## How it fits together

```
 cloudagent CLI                    AgentCore Runtime
┌───────────────┐  invoke_agent_   ┌──────────────────────────────┐
│ start/followup│─runtime(session)─▶  one dedicated microVM per    │
│ streams NDJSON│◀── stream ───────│  session, running agent/main.py│
└───────────────┘                 │                               │
                                   │  Strands Agent (Claude Sonnet 5)│
                                   │   tools: shell, files, github  │
                                   │  git checkout at /app/workspace│
                                   └──────────────────────────────┘
```

A session's first message must include `repo_url` (and optionally
`base_branch`); the agent clones it, creates a working branch, and works
the task. Every subsequent message in that same session (`cloudagent
followup`) is routed by AgentCore Runtime to that same warm microVM, so the
checkout, git history, and the agent's conversation memory are all still
there - that's what lets you steer a running task instead of just firing
one-shot prompts at it.

## Project layout

```
agent/                 the code that runs inside the sandbox
  main.py                 AgentCore Runtime entrypoint (BedrockAgentCoreApp)
  coding_agent.py          Strands Agent + system prompt
  workspace.py             repo clone / branch handling
  secrets.py                GitHub token lookup (Secrets Manager or env)
  terminal.py               streams user commands (the desktop Terminal tab)
  preview.py                background dev server + Playwright screenshots
  tools/{shell,files,github,preview}.py
  factory_run.py            one unattended factory task (context, code, verify, review, PR)
  context.py / checks.py / review.py
cli/                    the client you run locally
  main.py                  start / followup / sessions / stop
factory/                the software factory, shared by Lambdas, sandbox and CLI
  store.py                 DynamoDB work items and the atomic lock
  dispatch.py / sync.py / handlers.py / planner.py
  trackers/                GitHub Issues, Jira, Linear
deploy/
  deploy.sh                ECR + IAM + build/push + create/update runtime + factory stack
  create_runtime.py        boto3 create_agent_runtime/update_agent_runtime
  wait_runtime.py          waits for the runtime to be READY; fails the deploy if its rollout fails
  factory.yaml             CloudFormation: DynamoDB, SQS, Lambdas, API Gateway, alarms
tests/                  pytest suite for the factory
Dockerfile              ARM64 image (required by AgentCore Runtime)
```

## Quick start (desktop app)

On a Mac with an AWS account, the app sets everything up for you:

```bash
git clone <this repo> && cd CloudAgent
./install.sh
```

That installs `~/Applications/AWS Software Factory.app` and opens it. On first launch a
setup wizard walks through four steps:

1. **AWS account** - pick a credentials profile from `~/.aws` and a region;
   the app confirms which account that is.
2. **Requirements** - checks the AWS CLI, Docker (running, with `buildx`) and
   Bedrock model access, and says how to fix whatever is missing. Here you
   choose the model agents use. Claude Sonnet 5 is the default. The list is
   read live from Bedrock for that region: every Claude model from 4.5 on
   (Fable, Mythos, Opus, Sonnet, Haiku), then the OpenAI GPT models that take
   both text and images, since agents are sent screenshots. Each is listed by
   the inference profile that reaches it from the region; a model with no way
   to call it there is left out, and so are the `gpt-oss` models (open-weight
   models and safeguard classifiers). Any other model id can be typed. Access
   to a model is enabled in the Bedrock console, and the check makes a real
   call to the one you chose. To switch models later, choose another under
   **Default model** in the app's Settings: it is saved in the factory and
   used from the next run, with nothing redeployed. A project can also
   override the model in its own Configuration tab.
3. **GitHub** - paste a token; it is checked with GitHub and stored in
   Secrets Manager in your account (`cloudagent/github-token`).
4. **Deploy** - runs `deploy/deploy.sh` against that account and shows its
   progress. About 5 to 10 minutes; it is finished when AWS has rolled out
   the agent runtime, not before. You can close the wizard meanwhile: the
   deploy carries on, and Run setup in Settings shows where it is or how it
   went. Afterwards this step shows when the account was last deployed.

Everything is created in your own account, and the wizard finds an existing
deployment if the account already has one. Reopen it any time from
Settings → **Run setup…**. The rest of this README covers the same steps by
hand and the CLI.

## Prerequisites

- An AWS account with Bedrock model access enabled for Claude Sonnet 5
  (`us.anthropic.claude-sonnet-5`) and AgentCore Runtime available in your
  region.
- `aws` CLI configured, Docker with `buildx`, Python 3.11+.
- A GitHub token (classic PAT with `repo` scope, or a fine-grained token
  with Contents + Pull requests write access) for the repos you'll point
  this at.

## Setup

1. **Store the GitHub token in Secrets Manager:**

   ```bash
   aws secretsmanager create-secret \
     --name cloudagent/github-token \
     --secret-string "ghp_..."
   ```

2. **Configure:**

   ```bash
   cp .env.example .env
   # edit .env: AWS_REGION, ECR_REPOSITORY, GITHUB_TOKEN_SECRET_ID, etc.
   ```

3. **(Optional) test the agent locally first**, without AWS deployment -
   only needs Bedrock model access:

   ```bash
   pip install -r requirements.txt
   export AWS_REGION=us-west-2
   export GITHUB_TOKEN=ghp_...          # skips Secrets Manager for local runs
   export WORKSPACE_ROOT=/tmp/cloudagent-workspace
   python -m agent.main
   # in another terminal:
   curl -s http://localhost:8080/ping
   curl -s -X POST http://localhost:8080/invocations -H 'Content-Type: application/json' -d '{
     "prompt": "Add a CONTRIBUTING.md explaining how to run the tests.",
     "repo_url": "https://github.com/your-org/your-repo",
     "base_branch": "main"
   }'
   ```

   Watch the NDJSON stream to confirm the event shapes match what
   `cli/main.py`'s `_print_event` expects - `strands-agents`' exact
   streaming event keys can vary by version, so this is worth eyeballing
   once before deploying.

4. **Deploy:**

   ```bash
   ./deploy/deploy.sh
   ```

   This creates the ECR repo, an IAM execution role
   (`CloudAgentRuntimeRole`), builds and pushes the ARM64 image, and
   creates (or updates, on re-run) the AgentCore Runtime. It prints an
   `agentRuntimeArn` at the end - export it:

   ```bash
   export CLOUDAGENT_ARN='arn:aws:bedrock-agentcore:...'
   ```

## Usage

```bash
# kick off a task in a fresh sandbox
python -m cli.main start fix-login \
  --repo https://github.com/your-org/your-repo \
  --task "The login form doesn't handle empty passwords - fix it and add a test."

# watch it work, then steer it while the session is still warm
python -m cli.main followup fix-login "also update the CHANGELOG"

# see what's running
python -m cli.main sessions

# tear down the sandbox early (otherwise it idles out / hits maxLifetime)
python -m cli.main stop fix-login
```

If you installed the project (`pip install -e .`), `cloudagent` is
available directly in place of `python -m cli.main`.

## Software factory

`./deploy/deploy.sh` also deploys the factory (set `FACTORY=0` to skip it).
Connect a repo's backlog and let agents work it:

```bash
cloudagent factory project add web --repo https://github.com/your-org/your-repo --webhook
# label an issue "factory" in the tracker, then:
cloudagent factory status
cloudagent factory items web
cloudagent factory show web 42
```

How it works, the lock, PRD planning, other trackers, limits and
monitoring: [docs/factory.md](docs/factory.md).

## Customizing the sandbox

The Dockerfile is the sandbox's OS image - it only has `git` and
`build-essential` installed by default. If the repos you're pointing this
at need Node, Go, a JDK, etc., add them there; anything installed in the
image is available to every task.

## Security notes

- The GitHub token is fetched from Secrets Manager at runtime using the
  execution role's credentials, not baked into the image.
- Give the execution role (`deploy/deploy.sh` creates
  `CloudAgentRuntimeRole`) only what it needs - the generated policy scopes
  ECR pulls and the Secrets Manager read to this project's specific
  resources.
- The execution role can only write to the factory's artifacts bucket
  (`s3:PutObject` under `runs/` and `deps/`); it cannot read or list it. What
  a sandbox needs back from the bucket reaches it as a short-lived signed
  link from the dispatcher Lambda.
- The agent has an unrestricted shell inside its sandbox by design (that's
  how it runs builds/tests/git); the isolation boundary is the microVM
  itself, not anything inside it. Don't reuse a session's sandbox across
  repos you don't want to share blast radius, and treat the GitHub token's
  scope as the actual permission boundary on what the agent can affect
  outside the sandbox.

## Known caveats

AgentCore Runtime (and its control-plane API, `bedrock-agentcore-control`)
is a fast-moving preview-era AWS service as of this writing. A few things
in here are best-effort against the current docs and may need small
adjustments against whatever SDK version you actually install:

- The exact NDJSON event shape `agent.stream_async()` yields (handled in
  `cli/main.py:_print_event`) - verify with the local curl test above.
- `create_runtime.py`'s use of `list_agent_runtimes` / `update_agent_runtime`
  to make `deploy.sh` idempotent - check `aws bedrock-agentcore-control
  help` if a field name has moved.

## Desktop app

A native macOS app over the same runtime calls as the CLI: start tasks, watch
the agent work live, review the diff, and open the PR when you're happy.

```bash
.venv/bin/pip install -e '.[desktop]'
.venv/bin/cloudagent-desktop          # run it directly, or:
./desktop/make_app.sh                 # install ~/Applications/AWS Software Factory.app
```

The app is the factory: connect a project, describe what you want built in the
box above its board (⌘N; a Bedrock model in your account drafts the issue for
you to check and file), and watch the board of queued,
working, in-review and failed items, open any item for its pipeline progress,
check results, history and run artifacts, file issues and PRDs, request
changes on a pull request, approve a plan, and pause or sync the factory. It
reads the deployed factory directly, so it needs the same AWS credentials as
`cloudagent factory ...`.

Each project also has an **Assistant** tab (⌘2): a chat answered by a Bedrock
model in your own account (pick the model at the top of the chat). Ask it
about the code, or to check a pull request out on your Mac and run it so you
can try what the agents built. Ask it for a change and it hands the work to an
agent in a cloud sandbox; it never edits or pushes code itself. Paste or drop
a screenshot into a message to ask about what it shows. It reads and
runs code in `~/.cloudagent/workspaces/<project>` and asks before running any
command. To track down a bug it can also load a `localhost` page in a hidden
browser and script it, and read the project's stored settings.

Review happens in the app too: an item in review opens a diff you can comment
on line by line, with its check results and CI status, and buttons to request
changes or merge the pull request. **Home** lists everything waiting for you
across projects. An item's panel opens beside the board; drag its left edge to
make it narrower or wider (double-click the edge to reset). The width lasts
until the panel is closed: it opens at its default width every time. Switching
to another of the project's tabs closes the panel.

The setup wizard opens on first launch and saves the AWS profile, region and
runtime ARN to `~/.cloudagent/config.json` (Settings still lets you point at a
different deployment by hand). Shortcuts: ⌘N describe a task,
⌘1–⌘4 board/assistant/activity/settings, ⌘B collapse the sidebar, ⌘, app settings. Logs from
the installed app go to `~/.cloudagent/desktop.log`.

**Running the UI in a browser.** To work on the app's UI, or to reproduce a UI
bug without an AWS account, serve it against a pretend factory:

```bash
.venv/bin/pip install -e '.[desktop,dev]'
.venv/bin/python -m desktop.dev_server      # http://127.0.0.1:8765/ (--port to change it)
```

It is the real UI and the real `Api` class behind it, with AWS replaced by an
in-memory fake, GitHub and all other network calls refused, and a throwaway
`~/.cloudagent`. There is one project, `demo`, with an item in each column;
nothing is saved when it stops. For scripts driving the page (a headless
browser, or the Assistant's page check), `await demo.calls()` returns the calls
the page has made to the app, as `[{name, args, ok, error}]`, and
`await demo.reset()` forgets them: click **Save changes**, then look for
`factory_save_project` in the list. Bugs in what the UI does are reproduced
here, not by calling the `Api` method the UI is supposed to call.

The single-agent flow (one sandbox you steer by hand, with a sandbox terminal
and web previews) is no longer a view in the app; it remains in the CLI, as
described under [Usage](#usage) and below.

**Sandbox terminal.** `cloudagent run <session> -- <command>` runs a command in
a task's sandbox checkout
(exits with the command's exit code; Ctrl-C stops it remotely). Commands run
with the runtime's IAM role, the same as the agent's own shell tool, and can't
start while the agent is mid-turn (or vice versa).

**Web previews.** When an agent works on UI in its sandbox it can start the
app's dev server there and screenshot it with headless Chromium (see
[docs/how-previews-work.md](docs/how-previews-work.md)). There's no port
forwarding: the app is only reachable from inside the sandbox, and only images
leave it. To use the app yourself, ask the Assistant to run the pull request
on your Mac.
