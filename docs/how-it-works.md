# How AWS Software Factory works

This is the implementation, end to end: what runs where, in what order, and why each part is built
the way it is. Read it top to bottom to understand the whole system, or jump to a section.

- [`factory.md`](factory.md) is the guide for someone *using* the factory (setting it up, steering it).
- This file is for someone *changing* it. When the implementation changes, this file changes with it.

Internal names (`cloudagent`, the `factory/` and `agent/` packages, the `cloudagent-factory` table)
predate the product name and stay as they are.

## Contents

1. [The shape of it](#1-the-shape-of-it)
2. [The one table](#2-the-one-table)
3. [The life of an item](#3-the-life-of-an-item)
4. [The lock](#4-the-lock)
5. [The tick](#5-the-tick)
6. [Getting issues in: sync and webhooks](#6-getting-issues-in-sync-and-webhooks)
7. [The sandbox](#7-the-sandbox)
8. [A run, phase by phase](#8-a-run-phase-by-phase)
9. [The agent loop](#9-the-agent-loop)
10. [Checks and the baseline](#10-checks-and-the-baseline)
11. [Leaving the sandbox: publishing](#11-leaving-the-sandbox-publishing)
12. [After the pull request: rework, conflicts, merging](#12-after-the-pull-request-rework-conflicts-merging)
13. [PRDs](#13-prds)
14. [Watching and steering a working agent](#14-watching-and-steering-a-working-agent)
15. [How a run ends](#15-how-a-run-ends)
16. [The desktop app](#16-the-desktop-app)
17. [Deployment](#17-deployment)
18. [Tests](#18-tests)
19. [Timings and limits](#19-timings-and-limits)
20. [Things that are easy to get wrong](#20-things-that-are-easy-to-get-wrong)

---

## 1. The shape of it

Three programs share one DynamoDB table.

| Program | Where it runs | Code | What it does |
| --- | --- | --- | --- |
| The orchestrator | Three Lambda functions | `factory/` | Reads the tracker, decides what runs, starts and stops sandboxes |
| The sandbox | One AgentCore Runtime session per task | `agent/` (plus `factory/`) | Does one task: clone, code, check, review, publish |
| The clients | Your Mac | `desktop/`, `cli/` | Show the table, and change it when you steer: the desktop app, the CLI, and the Claude Code connector |

None of them calls another directly, with one exception: the orchestrator starts a sandbox with one
`InvokeAgentRuntime` call and waits only for it to say "accepted". After that the sandbox and the
orchestrator talk through the table. The desktop app has no server of its own: it reads and writes
the same table with your AWS credentials.

`factory/` is imported by all three, so it depends only on boto3 and the standard library.

Everything is in your AWS account:

- **DynamoDB**: all state (section 2).
- **S3**: what each run leaves behind (`runs/<project>/<item>/attempt-<n>/`), expired by a lifecycle rule.
- **Lambda**: `webhook` (10 s), `events` and `tick` (300 s each).
- **EventBridge**: runs `tick` every minute.
- **API Gateway + SQS**: receive tracker webhooks and queue them, with a dead-letter queue.
- **Bedrock AgentCore Runtime**: the sandboxes.
- **Bedrock**: the models, called from inside the sandbox.
- **Secrets Manager**: GitHub tokens and the webhook secret.
- **CloudWatch**: metrics in the `CloudAgent/Factory` namespace, alarms, a dashboard.

## 2. The one table

`factory/store.py`. One table, keyed by `pk` / `sk`:

| pk | sk | What |
| --- | --- | --- |
| `PROJECT` | project id | A project's configuration |
| `ITEMS#<project>` | item id | One work item per tracker issue |
| `SLOTS#<project>` | `000`, `001`, ... | Concurrency slots, each a lease |
| `PRS#<project>` | pull request number | Which item a pull request belongs to |
| `EVENTS#<project>#<item>` | time + random | The item's history; expires after 90 days |
| `BASELINE#<project>` | cache key | What the checks do on one exact state of the code; expires after 7 days |
| `SESSIONS` | session id | Sandboxes that finished and are waiting to be shut down |
| `FACTORY` | `SETTINGS` | The global pause switch and the default model |

A global index, `status-index`, lists items by status, highest priority first and oldest first within
a priority. It is how the tick finds READY items without scanning.

The item is the source of truth. Labels and comments on the tracker issue are a courtesy to people
looking at the tracker (`factory/board.py`): every write there is best effort and never fails the
work it reports on.

**The branch an item targets** is three optional item fields, described at the top of
`factory/target.py`. Most items have none of them:

| Field | Present when | What it holds |
| --- | --- | --- |
| `target_branch` | The issue carries one valid `base:<branch>` label, and the branch is not the project's `base_branch` | The branch the work starts from and its pull request goes into. Read it with `target.of(project, item)`, which answers the project's `base_branch` for an item without one, never directly |
| `target_error` | The item has not been started and its `base:` labels can't be followed: several of them, or one that names no valid branch | The reason as a sentence, from `target.read`. The dispatcher starts no agent on the item while it is there (section 5) |
| `landed_on` | The item is `DONE` and merged, and the dispatcher found its work on a branch other than the one it was merged into | A list of those branches (section 5) |

An item without a `base:` label stores exactly what it did before there were such labels. The
sync writes the first two (section 6), the dispatcher the third.

`store.table()` gives each thread its own handle on the table: a boto3 resource is not safe to share
between threads, and a sandbox and the desktop app both read from several. `store.reset()` makes
every thread build a new one the next time it asks. Code that points the store somewhere else
changes `config.REGION` and `config.TABLE_NAME` first and calls `reset()` after, so no handle made
from the old values is used again. In the desktop app a thread is one call from the window
(section 16), so each call that reads the table opens a connection of its own.

## 3. The life of an item

| Status | Meaning |
| --- | --- |
| `READY` | Waiting for an agent |
| `CLAIMED` | Locked by the dispatcher; the sandbox is starting |
| `RUNNING` | An agent is working on it (its `phase` says which step) |
| `IN_REVIEW` | Work is pushed: a pull request is open, or one is waiting for a person to approve it |
| `PLANNED` | A PRD whose sub-task issues have been created, until they are all finished |
| `DONE` | Merged, or the issue was closed; for a PRD, every sub-task is finished |
| `FAILED` | The factory gave up; a person has to act |
| `CANCELLED` | Taken back from the agents; the issue is an ordinary backlog issue again |

The usual path is `READY → CLAIMED → RUNNING → IN_REVIEW → DONE`. The side paths:

- **Retry**: a run that hit infrastructure trouble goes back to `READY` for a fresh sandbox, up to
  `max_attempts` (3). Then `FAILED`.
- **Rework**: an `IN_REVIEW` item goes back to `READY` carrying `rework` (who asked, what for, which
  branch). The next agent resumes that branch (section 12).
- **Cancel**: `READY`, `FAILED` or `IN_REVIEW` becomes `CANCELLED`, and the issue loses its trigger
  label. Leaving the label on would make the next sync queue it straight back.
- **Stop**: the same for an item an agent is working on right now. The agent's lock is revoked; it
  stops at its next step and publishes nothing. Stopping also releases the slot recorded on the
  item straight away, so the next queued item can start.
- **The label doesn't come off in the same instant**, and a sync can run in between: removing a
  label sends a webhook, which starts one. "Cancelled, but labelled" would then read as "someone
  wants it again" and a second agent would start. So the write that cancels an item also sets
  `unlabelling` on it, and `sync.unlabel` does the tracker half (trigger label first, then the
  state labels):

  | `unlabelling` | Means | A sync that finds the issue still labelled |
  | --- | --- | --- |
  | `pending` | The removal isn't known to have gone through | Tries the removal again; never queues it |
  | `removed` | The tracker accepted the removal | Reads the issue itself: no label there means the listing is behind, so nothing; a label there means someone put it back, so it is queued |
  | not set | The label has been seen gone (or the factory never removed one) | Queues it: the label is a request |

  A sync clears `unlabelling` when the issue is no longer among the labelled ones. Queuing the item
  again (Retry, hand to agents, `/factory retry`) clears it too. A removal the tracker refuses
  leaves the item `pending` with the reason in `unlabel_error` and, once per reason, in its
  history; every sync retries. Meanwhile the app lists the issue in the Backlog with a note, since
  it is on neither the board nor the tracker's list of unlabelled issues.

Two kinds of write exist, and the difference matters:

- `update_locked`: by the agent that holds the item. Applies only while it still owns the lock.
- `update_unlocked`: by everything else (sync, the desktop app). Applies only when the item is in one
  of the statuses the caller expects **and** carries no live lock.

So nothing outside a sandbox can change an item an agent holds, except by revoking the lock.

### `phase`, and how an item's state is read

Beside its `status` an item has a `phase`: the sandbox's own progress marker. `store.claim_item`
sets it to `starting`; the run (`agent/factory_run.py`) writes the step it is on (section 8) and,
as it lets go of the item, `in review`, `awaiting approval`, `planned` or `failed`.

- **It is only meaningful while an agent holds the item** (`CLAIMED` / `RUNNING`). After that it is
  what the last run happened to write, and the status moves on without it: a merged pull request
  is `DONE`, not "in review".
- **A status change from outside the sandbox removes it**, in the same write: `update_unlocked`
  when it is given a `status`, `revoke_lock` and `expire_lock`. What the sandbox writes through
  `update_locked` is left as written, and so is a `phase` a caller passes on purpose
  (`sync.open_pending_pr` sets `in review` when a person opens the waiting pull request). Items
  that finished before this was so keep their old `phase`; nothing migrates them.
- **Text readers go through `store.item_state`**, never the raw field: the Assistant's
  `factory_items` and `factory_item` tools and the item facts in its system prompt, the Claude Code
  connector's `list_items` and `get_item`, and `cloudagent factory show`. It takes a stored item
  or the desktop's view of one and returns:

  | Status | Reads as |
  | --- | --- |
  | `CLAIMED`, `RUNNING` | The status with the phase: `RUNNING/coding` |
  | `IN_REVIEW` | `IN_REVIEW/pull request open`, or `IN_REVIEW/waiting for a person to open the pull request` while `pending_pr` is set and there is no pull request yet |
  | `DONE` | `DONE/merged` (`merged` is set when the pull request merged), `DONE/sub-tasks finished` for a PRD, otherwise `DONE/issue closed` |
  | every other | The status alone |

  The JSON those two item tools print carries it as `state`, and a raw `phase` only for an item an
  agent is working on.
- **The board and the item panel** (`desktop/ui/factory.js`) read `phase` themselves, and only for
  a working item.

## 4. The lock

An agent may only work an item it has claimed. Claiming is one conditional write
(`store.claim_item`): the item must be `READY` and unlocked, or its lock must have expired. DynamoDB
decides which of two racing dispatchers wins.

- **Lease.** The lock is a lease of 300 seconds. The sandbox renews it every 60 seconds, so it has
  to miss several renewals in a row to lose the item. A failed renewal call is survivable; being
  told "you no longer own this" is not.
- **Fence.** Every claim adds one to `fence`, a counter that only goes up. Every write by a worker
  is conditional on its owner id and its fence. A sandbox that stalls, loses its lease and wakes up
  later still carries the old fence, so all of its writes fail from then on. It can't overwrite the
  agent that replaced it.
- **Before publishing.** `Run.save` checks the lock before every write, and publishing begins with
  one. An agent that lost its item does not push.
- **Slots.** A project's concurrency limit (`max_agents`, 3) is a set of slot rows, each a lease
  like the lock. A crashed sandbox's slot frees itself when its lease runs out.

The fence is also the attempt number: artifacts live under `attempt-<fence>`, and the working branch
ends in `-a<fence>`, so a retry never collides with a branch an earlier attempt pushed.

## 5. The tick

`factory/dispatch.py`. One function, `tick()`, run every minute by EventBridge, after every batch of
webhook events, and on demand by the CLI and the desktop app ("Sync"). Ticks may overlap; that is
safe because every decision that matters is a conditional write.

In order:

1. **Reap.** Items in `CLAIMED` or `RUNNING` whose lease ran out go back to `READY`, or to `FAILED`
   if they have used up their attempts.
2. **Clean up.** Call `StopRuntimeSession` for every sandbox that recorded itself as finished.
3. **Sync** each project that is due (`poll_seconds`, 120): pull issues from the tracker, look for
   pull requests that stopped merging cleanly, queue finished pull requests to merge when the
   project's `auto_merge` is on, work through the merge queue. One project's failure doesn't stop
   the others.
4. **Dispatch.** For each `READY` item, in index order, skip it when:
   - the project or the whole factory is paused;
   - it has used up its attempts (it becomes `FAILED`);
   - it has a `target_error`: its `base:` labels can't be followed (section 6). It stays `READY`,
     not failed, until a sync finds the labels fixed, and it carries no `factory:blocked`, since
     no dependency is what holds it;
   - an issue it waits for isn't finished. Those are the item's `deps`, which the sync takes from
     the tracker's dependency links (section 6). One that is an item is finished when it is `DONE`
     and, if its work was merged, that work is on the branch this item targets (see below); one
     that isn't, when it is closed in the tracker;
   - the project's monthly token budget is spent;
   - the project has no free slot (the rest of that project's items are skipped too).

   Otherwise take a slot, claim the item, and start a sandbox. The slot number is recorded on the
   item in the same write as the claim. If the sandbox can't be started, the item goes back to
   `READY` and the slot is released.

   The payload a sandbox starts with carries `deps_cache`: the `key`, `sha256` and `bytes` of the
   project's current dependency cache archive (what a sandbox last recorded on the project record
   as `deps_cache`), and a `url` to download it from. The URL is a presigned GET for the one object
   `deps/<project id>/<key>/<sha256>.tgz`, valid for 15 minutes (`DEPS_LINK_SECONDS`) and signed by
   the Lambda role, which may read `deps/*`. The sandbox's own role still cannot read the bucket,
   only write to it, so one project's sandbox can't fetch another project's packages; like the
   links to a failed attempt's work (section 15), this link is the only way it gets the archive.
   The dispatcher builds the object key itself and signs it only when the recorded key and checksum
   are plain hex, because sandboxes can write the table. With `cache_dependencies` off, no cache
   recorded, or a PRD (planning installs nothing), `deps_cache` is None and no link is sent; the
   same when signing fails, which never holds up the dispatch.

   A queued item held by a dependency carries `factory:blocked` on its issue, so people watching
   the tracker see why it isn't moving. The dispatcher adds the label the first time it finds the
   item waiting and notes on the item that it is there (`blocked_label`), so later ticks call the
   tracker only when that changes. The label comes off when everything the item waits for is
   finished, whether an agent then starts on it (it is swapped for `factory:in-progress`) or it
   stays queued for another reason (no free slot, a spent budget), and when the item is cancelled
   or given up on, with its other state labels. Like every label it is best effort: a call the
   tracker refuses is made again on the next tick and never holds up the items behind it. Items of
   a paused project are not looked at, so their labels stay as they were.

   **Dependencies across branches** (`_deps_done`). An item targets one branch,
   `target.of(project, item)`: its `target_branch`, or the project's `base_branch`. A `DONE`
   blocker is finished for it only when the blocker's work is where the item will start from.
   `store.merged_elsewhere` is the rule, and it makes no call:
   - the blocker was not merged (its issue was closed by hand, or it is a finished PRD): finished,
     whatever the branches;
   - the blocker targets the same branch as the item: finished. A started item's target does not
     change (section 6), so that is the branch its pull request was merged into;
   - the item's branch is in the blocker's `landed_on`: finished;
   - otherwise the work is on another branch, and `_landed` asks GitHub (`_reached`) whether it
     has reached the item's branch since.

   `_reached` reads the blocker's pull request and says yes in three cases: the pull request's
   base is the item's branch after all; the item's branch contains the pull request's
   `merge_commit_sha` (`GET /compare/<branch>...<sha>` answers `ahead_by: 0`), which is what a
   promotion by merge commit or fast-forward leaves; or a pull request from the blocker's branch
   into the item's branch was merged at or after the blocker's `merged_at`, which covers a squash
   promotion, where no commit is shared. A blocker with no `pr_number`, and any call that fails,
   is a no: the item waits and the next tick asks again, and the items behind it are not held up.

   A yes is remembered: the item's branch is appended to the blocker's `landed_on`
   (`store.update_unlocked` on the `DONE` blocker), so no later tick asks GitHub about that
   blocker and branch again, and the desktop app and the CLI, which read the table and never ask
   GitHub, stop showing the item as waiting. Within one tick the answers are kept by (project,
   dependency, target branch), not by dependency alone: the same blocker can be finished for one
   dependent and not for another. Items on the project's base branch whose blockers are too never
   reach `_reached`, so a project without `base:` labels makes no extra call.

Two details:

- The call that starts a sandbox is **never retried** (`retries={"total_max_attempts": 1}`). A retry
  would start the same task twice.
- The tick stops starting sandboxes 45 seconds before Lambda would cut it off.

## 6. Getting issues in: sync and webhooks

`factory/sync.py`, `factory/trackers/`, `factory/handlers.py`.

**Sync** reconciles one project with its tracker:

- Every open issue carrying the trigger label (`factory` by default) is upserted. A new one becomes a
  `READY` item. An existing one only has its description refreshed: sync never touches status or lock.
- An issue with the PRD label (`prd`) is a PRD, planned and not coded. That can only change before
  work starts.
- A `base:<branch>` label is the item's target (`factory/target.py`, the fields in section 2). It
  is read in one place, `sync._store_issue`, which every sync and `sync.queue_issue` go through:
  `_target_fields` turns the issue's labels into the fields that apply (`target.read`), a new
  item is created with them in the same write (`store.upsert_item`'s `new`), and an existing one
  is brought in line by `_retarget`, which also removes a field that no longer applies. A label
  naming the project's own `base_branch` stores nothing. Several `base:` labels, or one whose
  name `target.valid` refuses, store `target_error` and no `target_branch`. An existing item is
  brought in line even when the issue's dependency links can't be read.
- **A started item keeps its target.** `_retarget` writes nothing once `_started(item)` is true:
  an agent holds the item (`CLAIMED` or `RUNNING`), or it has a `branch`, a `pr_number` or a
  `pending_pr`. A label changed after that does not move the work: an agent has cloned the old
  target, or a branch and a pull request already have it as their base. Before that the item
  follows its labels on every sync, a `FAILED` one with nothing pushed included. The write is a
  `store.update_unlocked` on `READY`, `FAILED` or `CANCELLED`, so it can't touch an item an agent
  took in the meantime, and nothing is written when nothing changed.
- An item whose issue was closed becomes `DONE`. One whose issue lost the label becomes `CANCELLED`.
  A cancelled item whose label came back is queued again, unless the label is only still there
  because the factory's own removal hasn't gone through (`unlabelling`, section 3).
- An item's `deps` are the issues the tracker's dependency links say it waits for, and nothing
  else: the description is not consulted, and a line there naming another issue has no effect on
  any tracker. The links are read on every sync, and when an issue is queued the moment it is
  labelled (`sync.queue_issue`), so one added or removed in the tracker holds or releases an item
  no agent has started from the next sync. The dispatcher holds the item until each is done
  (section 5). The blocking issue doesn't have to be an item, or even be among the issues this
  tracker lists (another repository, another team): the item then waits until it is closed.
- With `deps` the sync stores `deps_info`: the title, address and open or closed state the
  tracker gave for each of those issues. The board, the item panel and `cloudagent factory items`
  list every dependency that isn't finished (`store.unfinished_deps`): one that is an item until
  the item is done, one that isn't until `deps_info` says its issue is closed. They show what the
  last sync read; the dispatcher asks the tracker itself.
- An issue filed from the app goes through `factory_create_issue` (`desktop/factory_api.py`), which
  sets the links for the issues it is told the new one waits for, in the order create, link, label.
  An issue whose link failed stays filed and is not handed over: it gets no trigger label and no
  item, and the result names each link that is missing and why.
- If an issue's links can't be read, nothing is known about what it waits for, and an empty list
  is never stored in place of an answer. An item that exists keeps the `deps` and `deps_info` it
  has; an issue that isn't an item yet is not queued until a sync can read them.

**The one-time conversion** (`factory/convert.py`). `deps` used to come from the description.
Before the first read of a project's links (its first sync, or the first issue queued for it),
`link_stored_deps` writes the dependencies stored on its unfinished items to the tracker as links,
so an issue that was waiting goes on waiting. Only a dependency that holds its item today and
isn't linked yet is written, and descriptions are left as they are. `deps_linked_at` on the project
record says it has run; it never runs again, so a link someone removes afterwards stays removed.
A link the tracker refuses goes into the item's history (`link_failed`), and a `READY` item is taken
back from the agents so that it cannot start early. Any other error stops the conversion: that sync
fails for the project, the stored `deps` stay as they are, and the next sync starts it over.

**Webhooks** make this immediate instead of waiting for the poll:

1. API Gateway calls the `webhook` Lambda. It verifies the HMAC-SHA256 signature against the shared
   secret, reduces the payload to a compact event, puts it on SQS and answers. It makes no outbound
   calls, so the tracker always gets a quick reply.
2. The `events` Lambda takes events off the queue, acts on each (`sync.process_event`), then runs a
   tick without the sync step. A failed event is retried by SQS and then dead-lettered.
3. `process_event` can hand back an event to look at again. The `events` Lambda puts it on the same
   queue with a delay (`DelaySeconds`), which is why its role may send to that queue. Only the
   "pull request may be ready" event does this (see Auto-merge in section 12).

Events from GitHub: an issue or its dependency links changed, a pull request was merged or closed,
a pull request was opened or pushed to or its CI passed (it may be ready to merge), a review
requested changes, CI failed, or someone commented a command (`/factory retry`,
`/factory fix <text>`, `/factory cancel`, `/factory approve`). For other trackers a signed webhook
only means "something changed", which triggers a sync.

A dependency link added or removed on GitHub is handled as an event: GitHub sends
`issue_dependencies`, and `normalize_webhook` reduces it to the same `issue_changed` event an edited
issue produces, which syncs the project, so the item is held or released within seconds. A webhook
made before that event was in the list the factory subscribes to doesn't receive it. There, and in
Jira or Linear when their webhook doesn't report link changes, the change is picked up on the next
sync, a poll later at most.

A tracker adapter is a small class (`trackers/base.py`): list the issues waiting, read one, comment,
label, create, close, and, where the tracker has them, read and set the dependency links between
issues (`blocked_by`, `add_dependency`; an adapter that can says so with `can_depend`). GitHub, Jira
and Linear exist, and each keeps the links in its own way:

- **GitHub**: issue dependencies, read and set through the REST API. Reading them needs read
  access to Issues for the factory's token, and setting them read and write (a fine-grained token's
  "Issues" permission, a classic token's `repo` scope). A listing says how many each issue has, so
  only an issue that has some costs a request. A blocking issue in another repository is named
  `owner/repo#N`, and the token has to be able to read it.
- **Jira**: issue links of one type, named by the tracker's `link_type` setting (`Blocks` unless
  the site renamed or translated it). They come with every issue read, from any Jira project.
- **Linear**: issue relations of type `blocks`. They come with every issue read, from any team.

An adapter without them leaves `can_depend` off, and every item of such a project has empty `deps`.
The code always lives on GitHub whatever the tracker, so pull requests and CI always go through
`trackers/github.py`.

## 7. The sandbox

`Dockerfile`, `agent/main.py`, `deploy/create_runtime.py`.

- **One session, one microVM.** The dispatcher calls `InvokeAgentRuntime` with a new session id.
  AgentCore starts the container image in its own isolated microVM for that session. That is why
  one fixed workspace path (`/app/workspace`) is safe.
- **The image is the whole sandbox.** Python 3.12, Node 22, git, build tools, headless Chromium (for
  screenshots), ruff, uv, and the `agent/` and `factory/` code. A repo's own dependencies are not in
  it: each run puts them in place at its start, restored from the project's dependency cache when
  there is one for exactly what the run needs, installed otherwise (sections 8 and 10).
- **The contract.** The container serves `POST /invocations` and `GET /ping` on port 8080
  (`BedrockAgentCoreApp`).
- **A factory task runs in the background.** On a `factory_run` payload the container checks it is
  unused, replies `{"type": "accepted"}` and does the work on a thread. It registers the work as an
  async task, so `/ping` reports busy and AgentCore doesn't idle the session out while nobody is
  connected.
- **Lifetime.** 15 minutes idle, 8 hours at most.
- **What AgentCore doesn't do.** It doesn't run the agent loop or call the model. It provides the
  isolated machine, the IAM role and the network. The loop is our code, and the model calls go from
  the container to Bedrock.

The sandbox's IAM role can: call Bedrock models, read its GitHub tokens from Secrets Manager, read
and write the factory table, put objects under `runs/` and `deps/` in the bucket (it cannot read
either back, or list them), and write logs and metrics. `deps/` is the dependency cache: archives
of installed dependencies, `deps/<project>/<key>/<sha256>.tgz`. They are big enough to be uploaded
in parts, so under `deps/` the role may also abort a multipart upload, which is how a failed
upload clears its parts.

The same container also serves interactive sessions (a person chatting with one agent from the CLI
or the desktop app's session view): `prompt`, `diff`, `exec`, `preview` and `open_pr` actions. While
a factory task owns a sandbox only `diff` and the preview reads are allowed.

## 8. A run, phase by phase

`agent/factory_run.py`. `run(payload)` never raises: every outcome ends with the item released, or
already taken by someone else.

Three threads start first: the lock heartbeat, the live view writer and the steering watcher
(sections 4 and 14).

| Phase | What happens |
| --- | --- |
| `setup` | Start downloading the project's dependency cache, when the payload has a link to one. Clone the branch the item targets (`Run.target`: the project's base branch, or the item's `target_branch`) and create `factory/<issue>-<title>-a<attempt>` (or resume the rework branch). Clone related repositories. Work out the dependency cache key from the checkout. Restore the downloaded archive if it is for that key, otherwise install dependencies. Start saving what was installed, in the background. Establish the baseline (section 10). |
| `context` | Build the code context pack for the issue (`agent/context.py`). |
| `coding` | One agent turn: the issue, the checks, project instructions, the context pack. |
| `verifying` | The gate. The harness runs every check, unless the agent's last `run_checks` passed on exactly these files: then it uses those results (section 10). While the checks run, the reviewer reads the diff. No changes at all ends the run. |
| `fixing` | Failures, or uncommitted files, go back to the same agent, together with any blocking findings of a review that ran beside the failing checks. Up to `max_fix_iterations` (5) rounds, each followed by `verifying`. |
| `reviewing` | A second agent reads the diff: beside the gate's checks when they run, after them when their results were reused. The phase is shown only while the review is all the run is waiting for. Blocking findings go back to the coding agent, then `verifying` again. Up to `max_review_rounds` (2), counting only reviews of code whose checks passed. |
| `publishing` | The agent writes the pull request description. The harness pushes and opens the pull request, or leaves it at the review gate. |

Notes on each:

- **The clone has no token in it.** The token is used for the clone and then removed from the
  checkout's remote. Only the harness can push; the agent's own shell cannot.
- **The branch a run starts from** is `Run.target`, which is `target.of(project, item)`: the
  dispatcher's payload carries the item's `target_branch`. It is read before anything is fetched,
  and a stored name that `target.valid` refuses is a `GaveUp`, so it never reaches a git command.
  `run()` passes it to `workspace.ensure_repo` as `base`, and from there on it is
  `workspace.base_branch`: what the working branch forks from, what the agent is told to diff
  against, what the run's own diff is taken against, and the base of the pull request
  (section 11). A rework and a planning run get it the same way.
- **A target branch the remote doesn't have is created.** When the target is not the project's
  base branch, `run()` also passes `create_from`, the project's `base_branch`. `ensure_repo` then
  asks the remote first (`git ls-remote --exit-code --heads`; exit code 2 is "no such branch")
  and, when the branch is missing, `workspace._clone_creating` clones `create_from`, pushes its
  tip as the new branch and leaves the checkout as a clone of that branch would be. The push
  carries an empty lease (`--force-with-lease=refs/heads/<branch>:`), which means "only if the
  remote has no such branch": when another sandbox created it in the meantime nothing is moved,
  and this run starts from what the remote has. `workspace.base_created` says whether this call
  created the branch, and `run()` then writes a `branch` event to the item's history ("created
  branch `try-x` from `main`: it did not exist"). A push refused for another reason (no
  permission, a protected name) removes the half-made checkout and raises, which fails the
  attempt like any failed clone. A run on the project's base branch passes no `create_from` and
  never asks the remote whether its branch exists.
- **Related repositories** are cloned next to the checkout. By default they are read-only context.
  One marked writable is put on the same branch name, and the harness pushes it and opens a linked
  pull request.
- **The order of setup, and what runs beside what.** With `cache_dependencies` on and a
  `deps_cache` link in the payload (section 5), the first thing a coding run does is start
  `depcache.Download` (`Run.fetch_dependencies`): a thread that streams the archive to
  `.depcache-download.tgz` beside the checkout, never inside it, because the clone needs its
  directory empty. Starting it does not block and cannot fail the run. The clone and the related
  repositories' clones then go ahead **while the archive is arriving**. Nothing is known yet about
  whether it is the right archive: the link is to whatever the project recorded last. Only with
  the checkout on disk does `_restore_dependencies` work out this run's own key
  (`depcache.plan`) and compare:
  - *no download was started* (no link): install as before. Outcome `none`.
  - *the keys differ, or this checkout's setup is not covered*: the download is discarded on the
    spot and the installs run. Outcome `mismatch`. The download thread is not joined, so a
    transfer that is still going costs the run no time at all.
  - *the keys match*: wait for the download (it has usually finished during the clone; at most
    `depcache.DOWNLOAD_TIMEOUT_SECONDS`, 300 s), check that the checksum of the bytes that arrived
    is the recorded one, unpack. Then the setup commands run except those in the plan's
    `skip_on_hit`: a Node install is skipped, Python installs still run and are served from the
    restored installer caches. Outcome `hit`.
  - *the keys match and any of that fails*: outcome `error`, and every setup command runs. The
    list of what can fail is in section 10.

  After the installs the save starts (next note) and is left running in the background while the
  baseline is taken and the agent works. So two things run beside the run and neither is ever
  waited for when it is not needed: the download before the installs, the upload after them. If
  the run ends before its installs (the clone failed, the lock was lost), `run()`'s `finally`
  discards the download. The `setup` history entry carries `deps_cache`: `key`, `outcome`
  (`hit`, `mismatch`, `error` or `none`), `reason`, `download_seconds`, `wait_seconds`,
  `unpack_seconds` and `saving`; a setup command that was skipped is in `installs` with
  `restored: true` and 0 seconds. Its message says the same in words (section 10 has the
  wordings). With the setting off no download starts even when a link is there, nothing in
  `depcache` is called, and the entry has no `deps_cache`.
- **Saving the dependency cache.** With `cache_dependencies` on, a run whose installs all
  succeeded keeps what they produced for the runs after it (section 10). Right after the last
  setup command, `depcache.save` makes a hard-link copy of the installed directories beside the
  checkout (`.depcache`), which is the only part the run waits for and takes an instant. A
  daemon thread then packs that copy at the lowest priority, uploads the archive, and only when the
  upload has returned records it on the project as `deps_cache`. Nothing waits for the thread: the
  run goes straight on to the baseline and the agent, and it is not joined when the run ends. How
  long the install took plays no part in whether a save happens. **Only a run that starts from the
  base branch saves.** A rework continues a branch that may have another lockfile, and so may a
  run whose item targets another branch (`target_branch`). Neither must become the project's
  current cache: what is recorded is the key that matches the base branch's dependencies
  (section 10 has the guard). Nothing is saved either when a setup command failed, when the
  setup is not covered, or when the dependencies were restored from the cache (outcome `hit`):
  what the project records is then what this run unpacked. Every other outcome saves, including
  `error`, so a record whose archive has expired from the bucket or fails its checksum is replaced
  by the run that had to install. The `setup` history entry's `deps_cache.saving` says whether a
  save was started. A failure anywhere on this path is printed
  (`[factory] dependency cache not saved: ...`) and changes nothing about the run.
- **The context pack** is lexical (BM25 over identifiers, boosted by paths and symbols the issue
  mentions), widened one hop along the import graph. No embeddings, no index service; the same
  answer every time, in a second or two.
- **"No changes"** means no commits beyond the fork point and nothing uncommitted. It is a
  `GaveUp`: retrying in a fresh sandbox wouldn't help, so the item goes to `FAILED` with the
  agent's explanation.
- **The reviewer** (`agent/review.py`) has a fresh context: the issue and the diff, not the coding
  agent's reasoning. It can read files and can't change anything.
  - **The verdict depends on no provider feature.** The reviewer is asked to end its reply with a
    JSON object (`verdict`, `summary`, `findings`), and `parse_verdict` reads it out of the reply's
    text: no forced tool, no structured-output option, nothing a model could refuse. So it is the
    same on Claude and on a GPT model.
  - **Where the object may be.** The last thing in the reply, inside a ```` ```json ```` fence, or
    followed by a closing sentence. When the words after it hold a brace of their own, the last
    object in the reply that is a verdict is taken. `request_changes` counts only with at least
    one `blocking` finding.
  - **A reply with no verdict** (or no text at all after the reviewer's last tool result) is an
    approval with the note "The reviewer's reply could not be parsed": a reviewer malfunction
    doesn't block work that passed every check. Its tokens are counted either way.

## 9. The agent loop

Two loops, one inside the other.

**The inner loop is the model and its tools** (`agent/coding_agent.py`, a Strands `Agent`). The
model is sent the system prompt, the conversation and the tool list. It answers with text or a tool
call. A tool call is run and its result appended, and the model is called again. A reply with no
tool call ends the turn.

- **Tools for a coding run:** `shell`, `read_file`, `edit_file`, `write_file`, `list_dir`,
  `get_code_context`, `run_checks`, `save_progress`, `file_follow_up`, `start_preview_server`,
  `screenshot_preview`, `stop_preview_server`. There is no tool that pushes or opens a pull
  request. `save_progress` keeps the note a later attempt continues from (section 15);
  `file_follow_up` hands on what a run low on budget won't get to (below).
- **What the agent is told about running tests.** The first prompt (`_task_prompt`) lists the
  checks and says which of them passed in the baseline (section 10), so the agent need not run
  them to learn where it starts; a check that was already failing, or whose tool the sandbox
  lacks, is not called passing, and a continued attempt is told the passes are for the base
  branch, not for the carried-over work. `CODING_PROMPT` says to run only the tests for what is
  being changed while working, and to leave the whole suite to `run_checks`.
- **Several tool calls in one message run at the same time.** The agent library's default
  executor (`ConcurrentToolExecutor`; `build_agent` chooses no other) starts them together. So
  `CODING_PROMPT` asks for independent reads in one message, which saves model calls, but never
  for edits, and for `run_checks` in a message of its own: a check run on files that are
  changing proves nothing.
- **Tools for a planning run:** `shell`, `read_file`, `list_dir`, `get_code_context`, `submit_plan`.
  The plan is the input of an ordinary tool call (section 13).
- **Conversation length.** A sliding window keeps about 40 messages and drops the oldest when a
  prompt has been answered. The first message is pinned (`pin_first=1` in `build_agent`) and is
  never dropped: in a coding run it is the "Resolve this issue" prompt with the issue and the
  gathered code context, and one answer is often longer than the window, so without the pin the
  fix rounds, the review rounds and the pull request description ran without it. After a trim the
  issue can be followed directly by the next prompt, two user messages in a row, which Bedrock
  accepts. Newer Claude models sign each thinking block against everything before it, and refuse a
  request that replays one after earlier content changed. So whenever the history is cut, the
  thinking blocks left in it are removed too (`ThinkingSafeWindow`). A conversation with no
  thinking blocks in it is left exactly as the library's own window leaves it. A GPT model's
  conversation can hold some: `us.openai.gpt-6.2-sol` returns a reasoning block unasked now and
  then (below). Until a trim it goes back with the conversation as it came, which Bedrock
  accepts; a trim removes it like any other.
- **Prompt caching.** On for every agent, the planner and the reviewer:
  `cache_config=CacheConfig(strategy="auto")` in `bedrock_model` (`agent/coding_agent.py`). The
  library marks the end of the system prompt and the end of the conversation so far, and Bedrock
  reads everything up to a mark from its cache when an earlier call sent the same thing. The tool
  definitions come before the system prompt in a request, so they are inside the first mark and
  get none of their own. A model that takes no cache points is sent none: for an OpenAI GPT model
  the library places none, because Bedrock caches those by itself (below). A trim changes the
  conversation, so the call after one writes the conversation to the cache again.
- **Library version.** `strands-agents` is pinned (`requirements.txt`, `pyproject.toml`) to the
  version in the sandbox image, because trimming and caching depend on it. A task's setup installs
  the repo's requirements into the Python the agent itself runs in, so for this repository a pin
  that differs from the image would replace the library under a running agent. Change the pin and
  redeploy together.
- **Output limit.** A model the agent library has no data on gets `max_tokens = 32000`. Without it
  Bedrock applies a small default, and a response cut off mid tool call fails the turn.
- **The request depends on the model's provider.** Claude's own request fields are sent to Claude
  and to nothing that names another provider. See "One request per provider" below.

- **A live stream, so silence means a dead connection.** See below.

**The outer loop is the harness** (section 8): plain code that decides what the agent is asked next
and when it is done. The model cannot declare success; the checks do.

What wraps every turn (`Run._ask`):

- Each streamed event checks the lock, so a revoked agent stops within a step.
- Tokens are counted as they stream (`count_usage` in `agent/events.py`; the reviewer's are
  counted the same way). With caching on, Bedrock's `inputTokens` leaves out what was read from or
  written to the cache and reports it as `cacheReadInputTokens` and `cacheWriteInputTokens`. All
  three are added into `input_tokens`, so it stays "all input" and a cached token counts toward
  every budget like any other. The two cache counts are also kept apart (`cache_read_tokens`,
  `cache_write_tokens`) on the item's `tokens`, in `live.json` and in the month's usage record, to
  show what caching saves. They are a part of `input_tokens`, never an addition to it: a total is
  `input_tokens + output_tokens` (`total_tokens`). Bedrock reports a GPT model's cached tokens
  the same way, and a report with no cache fields adds none. A report that instead holds the
  cached tokens inside `inputTokens` shows it by `totalTokens` being input plus output alone, and
  its input is taken as it is. Passing the per-attempt budget (`max_tokens`,
  4,000,000) ends the turn and fails the run. Before that point a coding run winds down (below).
- A response cut off for length doesn't fail the attempt: the agent is told why and asked to take
  smaller steps, up to three times. Bedrock ends such a response with the stop reason `max_tokens`
  whatever the model, and the agent library raises on it (`MaxTokensReachedException`). The
  response that was cut off was paid for, so its tokens are counted toward the budget before the
  turn goes on (`Run._ask_whole`); they used to be dropped.
- Text before a tool call is treated as thinking aloud. Only the text after the last tool call is
  the turn's answer. A turn that ends on a tool result with no text after it has an empty answer,
  on any model, and no caller depends on it: the pull request description falls back to the
  coding summary, the planner's reply is not read at all (the plan is its tool call, section 13),
  and the reviewer's verdict is the approval with a note (section 8).
- Everything goes into the transcript, which is uploaded when the run ends.

### Telling a working model from a dead connection

`agent/coding_agent.py`. The connection to the model gives up after 120 seconds without a byte.
That is only a fair test if a working model keeps sending bytes, and by default it doesn't:

- A Claude 5 model returns nothing while it thinks (its thinking text is omitted by default).
- A tool call's input is delivered in one piece, once the model has finished writing it.

Measured on Claude Fable 5.2, asked for one 250-line file: 85 seconds without a single event. On a
task that starts from an empty repo, every attempt died after exactly 120 seconds of that, three
times, in three fresh sandboxes.

Waiting longer was the wrong fix: a dead connection would then take as long to notice. So the model
is asked to keep the stream moving, with two request fields (`LIVE_STREAM_FIELDS`):

- `thinking: {type: adaptive, display: summarized}`: a running summary of its thinking;
- `anthropic_beta: fine-grained-tool-streaming-2025-05-14`: tool input as it is written.

With both, the same request never went quiet for more than 6 seconds, so the 120-second limit stays
and means what it should. Thinking is billed in full whether or not it is shown, so this adds no cost
on a model that already thinks.

Not every model takes these fields. They are Claude's, so a model whose id names another provider
is never sent them: it starts at level 2 (`takes_claude_fields`, next section). Anything else starts
at level 0. A model that doesn't take a level is refused by Bedrock with a validation error before
it produces anything, so the agent steps down and tries again (`stream`, `invoke`):

| Level | Asked for | Read timeout | Who |
| --- | --- | --- | --- |
| 0 | Thinking summaries and tool input as written | 120 s | Claude 4.6 and later. Also where an id that names no provider starts (an application inference profile ARN) |
| 1 | Tool input as written | 120 s | Claude 4.5, which doesn't think unless asked to |
| 2 | Nothing | 900 s | A model of any other provider (OpenAI GPT, ...), from its first call. Anything that refused 0 and 1. A long response is silent, so it has to be waited for |

Details that matter:

- **Only a refusal steps down.** The error has to be a validation error that names one of the
  fields. A timeout, throttling or anything else goes to the caller unchanged.
- **The conversation is put back first.** The agent library appends the prompt before calling the
  model, so retrying without restoring the messages would send the prompt twice.
- **The step down lasts for the run.** The agent keeps the model it ended up with.
- **Level 0 asks for adaptive thinking by name.** On a model that supports it but leaves it off by
  default, that turns it on, and the model then decides how much to think. Verified on Claude Fable
  5.2 (level 0) and Claude Haiku 4.5 (refuses level 0, runs at level 1); not on a 4.6 model.
- The coding agent, the planner, the reviewer and interactive sessions all go through this.
- The coding prompt also asks for a long new file to be written in parts. That is about the output
  limit (a response cut off for length), not about the timeout.

### One request per provider

Every sandbox agent's model is built by `bedrock_model` (`agent/coding_agent.py`): the coding agent
and the planner through `build_agent`, the reviewer in `agent/review.py`, interactive sessions in
`agent/main.py`. What it sends depends on the provider the model id names, which `provider_of`
reads from the id:

- a bare id is `<provider>.<model>`: `anthropic.claude-…`, `openai.gpt-…`;
- an inference profile id has where it routes in front: `us.`, `eu.`, `apac.`, `global.` (and
  `us-gov.`, `jp.`, `au.`, `ca.`);
- the ARN of a foundation model or an inference profile ends in one of those;
- any other name says nothing about the model behind it (an application inference profile ARN, a
  provisioned or imported model), and `provider_of` returns `None`.

`takes_claude_fields` is the one decision made from it: Claude's request fields go to a model whose
provider is `anthropic` **or cannot be told**. So every deployment that worked before providers were
told apart sends exactly what it sent, and a model hidden behind an opaque ARN is still found out by
the step-down. Only an id that names another provider changes anything.

| | Claude (`anthropic`), and an id naming no provider | Another provider (`openai`, ...) |
| --- | --- | --- |
| Request fields | `LIVE_STREAM_FIELDS`, level 0, stepping down on a refusal | None: no `additionalModelRequestFields` at all, whatever `level` is passed |
| Thinking | Adaptive, summarized into the stream; blocks are dropped when the history is cut | Not asked for: no reasoning option is sent. `us.openai.gpt-6.2-sol` still returns a reasoning block in some answers, holding only `redactedContent`; it is replayed as it came and dropped on a trim the same way |
| Read timeout | 120 s (900 s once stepped down to level 2) | 900 s from the first call |
| Prompt caching | `CacheConfig(strategy="auto")`: cache points after the system prompt and the conversation | The same configuration, for which the library places no point on a GPT model. Bedrock caches those by itself |
| A refused cache point | Goes to the caller: Claude takes them | The model is rebuilt without `cache_config` and the call retried |
| Output limit | The library's figure, else 32,000 | The same rule |

**A refused cache point.** `strands-agents` 1.67.0 resolves `"auto"` per model
(`BedrockModel._cache_strategy`): cache points for Claude and the Nova models it lists, none for an
`openai.` id (it records that Converse caches GPT implicitly), none for an id it does not know
unless the id says Claude. So today no GPT model is sent a cache point. Should a library or a model
change that, `_ask_for_less` handles the refusal as it handles a refused stream field: for a model
whose id names another provider than Anthropic, an error about cache points puts the conversation
back, rebuilds the model with no `cache_config`, and the call is made again. Bedrock's refusal is
not a validation error but `AccessDeniedException: You invoked an unsupported model or your request
did not allow prompt caching`; a validation error that names the cache point is treated the same.
The step lasts for the run, and a model with no `cache_config` left has nothing more to give up.

**What real calls showed.** November 2026, `us-east-1`, with the sandbox's own role, against
`us.openai.gpt-6.2-sol` and `global.openai.gpt-5.4`:

- *A tool-using turn* through `build_agent` and `stream`, on each model: the tool was called, its
  result read and the answer given, in two model calls. Neither request held
  `additionalModelRequestFields` or a cache point; the read timeout was 900 s. The tool call's
  input arrived in several deltas and the answers held no reasoning block.
- *Claude's fields, sent on purpose.* `gpt-6.2-sol` refuses them: `ValidationException: … Unknown
  parameter: 'anthropic_beta'`, which the step-down recognises. `gpt-5.4` accepts and ignores them,
  so before providers were told apart it would have stayed at level 0, on the 120-second timeout.
- *Silence.* Asked for one 250-line file in a single tool call, `gpt-6.2-sol` sent nothing for
  13.9 s and then the whole response within 1.4 s; `gpt-5.4` nothing for 19.3 s, then all of it
  within a second. A GPT model's response arrives when it is finished, so its silence grows with
  the response and the patient timeout is the right one.
- *Cache points, sent on purpose.* `gpt-6.2-sol` accepts one and caches no differently for it.
  `gpt-5.4` (also as `us.openai.gpt-5.4`) refuses the request with the `AccessDeniedException`
  above. Forced onto `gpt-5.4` through `stream`, the refusal was stepped down from and the turn
  completed, with the prompt in the conversation once.
- *Caching without points.* A 5,240-token prompt sent three times: `gpt-6.2-sol` wrote 5,238
  tokens to the cache and read them back on both later calls; `gpt-5.4` read 4,958 on the third.
  Cached tokens are reported outside `inputTokens` and inside `totalTokens`, as for Claude, so
  `count_usage` needed no change. The streamed reports of the short turns had no cache fields.
- *Output limit.* Both accept `maxTokens` of 32,000 and of 128,000.
- *Reasoning.* Not sent by the agents. The option is not the same on the two models:
  `gpt-6.2-sol` takes `reasoning: {effort}` and refuses `reasoning_effort`; `gpt-5.4` takes
  `reasoning_effort`, and given `reasoning: {effort}` returns a `reasoningContent` block holding
  only `redactedContent`. Turning it on is a decision for whoever needs it, per model.
- A bare `openai.gpt-…` id is refused by Bedrock for on-demand use: a GPT model is named by an
  inference profile.

**The reviewer, the planner and a coding turn, for real.** 30 November 2026, `us-east-1`, the
sandbox's own role, `us.openai.gpt-6.2-sol`, on a throwaway three-file repository:

- *The reviewer* (`agent.review.review`), four times. A diff with a bug in it: `request_changes`
  with one blocking finding, in one model call. A diff that needed the code around it: three tool
  calls (`read_file` and `list_dir` in one message, then `read_file`), then `request_changes` with a
  blocking finding and a note. Two correct diffs: `approve`, no findings. Every reply was the JSON
  object and nothing else, pretty-printed or on one line, so every verdict parsed. Usage was
  counted; these short reviews' reports had no cache fields.
- *The planner* (the agent `_plan` builds, asked through `Run.ask`), seven times. Given
  `submit_plan` from the start it read the repository with `shell`, called `submit_plan` once, was
  told `plan accepted`, and replied with a summary: three model calls. `factory_tools.submitted_plan`
  was set each time. Without `submit_plan` on its first turn it answered in text, and the "No valid
  plan has been submitted yet" prompt then got the plan in one tool call. Words in the PRD prompt
  asking for a text answer first did not: it submitted, as its system prompt says to.
- *Reasoning nobody asked for.* In five of those seven planning runs one answer began with a
  `reasoningContent` block; the two looked into held only `redactedContent` (opaque bytes starting
  `rsn_`). None came in the coding or review turns. The request after it was accepted with the
  block in the conversation. Nothing reads it: the text of a turn and a tool call's input are
  taken from their own blocks.
- *A coding turn* (`CODING_PROMPT`, the coding tools, `_task_prompt`, through `Run.ask`), twice.
  It read two files in one message, edited, saved a progress note, ran `run_checks` (both checks
  passed), committed, and ended with a summary: seven and eight model calls of 2,200 to 3,000
  tokens, most of each read from Bedrock's cache and reported outside `inputTokens`. Asked for the
  pull request description afterwards, it replied with the description only.
- *Winding down.* The second of those turns had a budget of 24,000 tokens with five calls kept
  back. The `wind_down` event came at 12,140 tokens, after the fifth call; the notice went out on
  the output of the next `shell` call (the commit), and the agent saved its progress note and
  finished without starting anything new. That script's budget left no room for a review after
  the description, and the review took it past 24,000: `GaveUp`, as for any run over its budget.

Nothing in these runs behaved differently from a Claude run. The two defects fixed with them came
from the scripted tests and are not GPT's own: a verdict followed by words with a brace in them
was not found, and a cut-off response's tokens were not counted.

Not run: a whole factory run from the queue to a pull request (the table, a tracker and a push are
not part of a sandbox's own role); a real response cut off at the output limit; the planner or the
reviewer on `global.openai.gpt-5.4`; a conversation long enough to be trimmed; an `eu.` or `apac.`
profile; an agent turn on any other provider's model.

### Running low on budget: winding down

A task too big for its budget used to end as a failure with nothing published. Now a coding run
is told before the budget is gone, while there is still enough left to land something.

- **When.** Every model call re-sends the conversation, so late calls are the expensive ones.
  `Run.reserve()` is `wind_down_turns` (30) times the average size of the last 10 model calls,
  capped at half the budget. Once what is left of the budget is no more than that
  (`Run.check_budget`, after each model call), the run is winding down. A big budget is told
  late, a small one earlier, and `wind_down_turns: 0` turns it off. PRD planning never winds down.
- **How the agent is told.** Once, by `WIND_DOWN_PROMPT`: on the next tool output (the same route
  a person's steering note takes, `steer.attach`), or with the next prompt if the turn ended
  first. It says to start nothing new, get what works passing and committed, and call
  `file_follow_up` for whatever is left.
- **`file_follow_up(title, description, kind)`** only records the hand-over, and refuses unless
  the run is winding down. `kind` is `task` for a modest remainder, `prd` for more: the planner
  then breaks it down like any PRD.
- **The rest of the run is the usual one.** The checks still gate the work. The reviewer is told
  the change is partial on purpose (`_partial_note`), so it judges what is there and doesn't ask
  for the missing part. The pull request says it covers part of the issue and what is left.
- **Filing it** (`_file_follow_up`, once the pull request is open or the branch is waiting at the
  review gate). The new issue is linked to this issue in the tracker as waiting for it, so it
  starts only after this pull request merges and its agent sees the landed work. That link is what
  holds it; its description ends with the paragraph saying which issue it follows up. It is filed
  through `filing.file_issue`, in an order that cannot start it early: created without the label
  that hands it to the agents (a PRD follow-up with the `prd` label), then linked, then labelled.
  That label is the trigger label with `auto_approve_plans`, and it starts by itself; otherwise
  `factory:proposed`, and it waits in the backlog. If the link cannot be set (the tracker has no
  dependency links, or the credentials may not set them), the issue stays filed without that
  label and no agent picks it up: the item's history names the issue it should wait for and the
  reason (`follow_up_unlinked`), and a person links and labels it. The pull request names the
  follow-up either way. If the tracker refuses to create the issue, the run still publishes:
  the text is in the pull request and in the `follow-up.md` artifact.
- **If nothing can be landed**, the run fails at the budget as before, files nothing, and its
  work is kept for a retry (section 15).

## 10. Checks and the baseline

`agent/checks.py`, `agent/baseline.py`, `agent/depcache.py`.

**Which checks.** First match wins:

1. The project's configuration in the factory: `{"setup": [...], "checks": [...]}`.
2. `.cloudagent/factory.json` in the repo, same shape.
3. Detection from the repo's manifests: `package.json` scripts, `pyproject.toml`, `go.mod`,
   `Cargo.toml`, a `Makefile`.

Setup commands given in the project without checks are *added* to what detection installs. That is
the way to supply the one thing a sandbox is missing without spelling out every check.

For Python, detection installs the project with its conventional test extras (`dev`, `test`, ...),
its dependency groups, and pytest itself if the repo lists it nowhere. The checks run the tests, so
the tools have to be there.

Those installs run at the start of a task. The dependency cache below takes a Node install away
when it has what the install would write; a Python install runs every time, against the restored
installer cache when there is one. So detection uses `uv pip install` when the sandbox has uv,
with the same `pip install` behind it (`uv ... || pip ...`) for a project uv won't install.
The image sets `UV_SYSTEM_PYTHON=1` because there is no virtualenv in it. In the sandbox's base
image this repo's install took 1.8 seconds with uv against 4.3 to 5.2 with pip, from an empty cache
both times. Setup commands a project wrote itself are run exactly as written.

Each run records how long this took, and whether it installed at all: one `setup` entry in the
item's history, written when the dependencies are in place. `factory_run.setup_message` builds its
message from the entry's own data and from nothing else:

| The run | The message, after `cloned in Ns; ` |
| --- | --- |
| had no cache to use: the setting is off, the setup is not covered, or there was no link (outcome `none`) | `dependencies installed in Ns` |
| restored, and every setup command was skipped (Node) | `dependencies restored from the cache in Ns (download Ns, unpack Ns)` |
| restored, and setup commands still ran (Python, or a repository with both) | `dependencies restored from the cache in Ns (download Ns, unpack Ns), then installed in Ns` |
| was offered a cache for another key (`mismatch`) | `dependencies installed in Ns (the cache was for different dependencies)` |
| could not have the cache for its key (`error`) | `dependencies installed in Ns (the cache could not be used: <reason>)` |

"Restored in" is `wait_seconds + unpack_seconds`: what the run waited for. The download has been
going since before the clone, so `download_seconds`, the transfer's own time, overlaps the clone
and is given beside it, not added to it. "Installed in" is the sum of the setup commands that ran.
The reason is the first `SETUP_REASON_CHARS` (100) characters of `deps_cache.reason`; the data has
all of it. After any of these comes ` (k of n commands failed)` when setup commands failed, and
`; saving them to the cache` when a save was started. Without a cache the message is exactly what
it was before there was one. Nothing compares one time with another: the entry says what happened,
and a slow restore is used like a fast one.

The entry's data:

- `clone_seconds`.
- `installs`: one `{command, seconds, ok}` per setup command, in order. A command that was skipped
  after a restore has `restored: true` and 0 seconds.
- `deps_cache`, absent with `cache_dependencies` off and for a setup that is not covered and was
  offered no link: `key` (this checkout's; absent when its setup is not covered), `outcome`
  (`hit`, `mismatch`, `error`, `none`), `reason` (why, after `mismatch` and `error`),
  `download_seconds` (how long the transfer took, or had taken when it was dropped),
  `wait_seconds` (how much of that the run waited for after the clone), `unpack_seconds`, and
  `saving` (whether a save was started).

The desktop app shows the message in the item's History and has no details view for this entry;
`cloudagent factory show <project> <item> -v` prints the data.

**How a check runs.** `bash -lc <command>` in the checkout, its own process group, stdout and
stderr kept apart, killed as a group on timeout (`check_timeout_seconds`, 900).

**Who is responsible for a failure.** A failing check is held against the agent unless:

- it was already failing in the baseline, or
- the tool isn't installed in the image (exit code 127), which is a gap in the image.

**The baseline** is what the checks do before the agent touches anything. It is what lets a failure
the agent didn't cause be excused, and it is reported: a check that was "already failing" is shown
as that, never as passed.

**The baseline is remembered.** Running the whole suite up front was most of the wait before an
agent started (about two minutes of two and a half on this repo). The answer depends only on the
code, the commands and the sandbox, so it is stored in the table under a key made from exactly
those:

- the checkout's **tree hash** (the files' contents, not the commit);
- the related repositories' commits;
- the setup commands, the checks, and the check timeout;
- the sandbox image's id (`FACTORY_IMAGE_ID`, a new value on every deployment).

How it is used:

- **Read.** A remembered *pass* is reused. A remembered *failure* is not trusted: it would excuse
  the agent from that check, so that check, and only that one, is run again. One flaky failure can't
  excuse every later run.
- **Written** after a baseline run, and after a verify run in which every check passed on a clean
  checkout.
- **Why the tree hash.** A pull request squash-merged while up to date gives the base branch a new
  commit with the very tree the sandbox verified. So the next run on that base starts warm. A
  rework resumes a branch whose tip was verified, so it starts warm too.
- **Nothing is invalidated.** Any input changing is a different key. An old entry is simply never
  found again, and expires after 7 days. The expiry also bounds the one thing the key can't see: an
  unpinned dependency releasing a new version.
- **Not remembered** from a run whose dependency setup reported problems.
- **Best effort.** With no image id (a deployment from before this existed), or when the table
  can't be reached, the checks just run.
- **Visible.** The item's history says when a baseline was reused and from which item. Reused
  results carry `reused: true`. CloudWatch gets `BaselineReused` or `BaselineRun` per run.

One judgment call to know about: a pass recorded by a *verify* run comes from a sandbox the agent
worked in. If the agent installed something by hand without declaring it, the checks could pass
there and fail in a fresh sandbox. The next run on that code would then be asked to fix a failure
it didn't cause. The fix it would make (declaring the dependency) is the right one, but it lands on
the wrong issue.

**The gate** is the `verifying` step of a run (`_implement` in `agent/factory_run.py`): the checks,
run by the harness after the agent says it is done, on whatever is in the checkout. It decides
whether the work may leave the sandbox. Two things keep it from repeating work, and neither changes
which checks run or what counts as passing.

*A passing `run_checks` is not run again.* The agents usually end on `run_checks`, which runs the
same commands with the same time limit, and then commit. Running them once more on the same files in
the same sandbox tells the factory nothing new, so the gate uses those results when all of this
holds:

- **The files are the same.** Each `run_checks` call records its results with a fingerprint of the
  files (`workspace.fingerprint`). The gate takes the fingerprint again and compares. It covers the
  contents of everything that would go into the pull request, committed or not: tracked files as
  they are in the working copy plus untracked files git doesn't ignore, in the checkout and in every
  related repository. It is the tree hash of `git add -A` into a copy of the index, so the agent's
  own index is never touched. Committing doesn't change it; any edit, new file or deletion does.
  Files git ignores are left out: test runs rewrite their own caches.
- **The same files are tracked.** The fingerprint also covers the list of paths git tracks
  (`git ls-files`). Some checks list their files with git, the detected Python `compile` check and
  `pre-commit run --all-files` among them, and never look at a file that isn't tracked yet. So a
  file that was untracked when `run_checks` ran and is added afterwards makes the gate run the
  checks, even with its contents unchanged. Staging or committing a file git already tracks changes
  nothing. The cost: a run that creates a file, calls `run_checks` and only then runs `git add` on
  it gets a full gate run.
- **It was the most recent `run_checks`, and nothing the agent is responsible for failed in it.** A
  pass is reused, a failure is run again: the baseline's rule. A check that was already failing
  before the change stays excused, and is still reported as failing before the change.
- **The checks and the time limit are the gate's own.** They are fixed for a run.

In every other case the gate runs the checks in full: any difference in the files, a failing
`run_checks`, none at all, or a fingerprint that couldn't be computed. There is no setting to force
a re-run.

- **The record is not a file.** It is in the sandbox process's memory
  (`agent/tools/factory.py`, `last_checks`), where the agent's shell can't write it. The
  harness clears it at the start of every run.
- **A file that changes during `run_checks` leaves no record.** The fingerprint is taken before the
  checks start and again after they end, and nothing is kept when the two differ.
- **Everything else at the gate happens every time:** the "no changes" test, sending uncommitted
  files back, `checks.json`, the `checks` event, and remembering a clean pass for the next run's
  baseline.
- **Visible.** The `checks` event says "results from the agent's run_checks on the same files, not
  run again" and carries `reused: {"source": "run_checks", "at": ...}`. The pull request's
  verification section says the same. The times shown are those of the run that produced the
  results. A check's own `reused: true` keeps its one meaning: a baseline result taken from an
  earlier run.

*The reviewer reads the diff while the checks run.* When the gate does run the checks, review is on,
review rounds remain and nothing is uncommitted (here or in a related repository), the review of
`fork..HEAD` starts at the same moment as the checks, and the gate waits for both. The phase stays
`verifying`; it becomes `reviewing` only if the checks pass and the review is still going. With
uncommitted files no review starts: the round goes back to the agent anyway and the diff isn't
final. When the results were reused there is nothing to run alongside, and the review follows.

- **The checks pass:** the verdict is used as before. It counts toward `max_review_rounds`, and
  blocking findings go back to the agent.
- **The checks fail:** the gate waits for the review, then sends the agent one message with the
  failures and any blocking findings, as one fix round. That review does not count toward
  `max_review_rounds`, and it is never the review the pull request reports: after the fix the diff
  is reviewed again. Its history entry is a `review` event with `counted: false`. If the reviewer
  raises in such a round, the failures go back alone (`review_failed` in the history).
- **Tokens.** Every review's usage is added to the run's total, counted as a review round or not.
- **The cost, accepted:** when checks fail quickly the round waits for the review before the agent
  is sent back, and that review's tokens are spent on a diff that is about to change.

### The dependency cache

Without a cache, the installs above run in a fresh sandbox at the start of every run. What they
produce depends only on the manifests, the commands and the sandbox, so it can be kept in S3 and
unpacked by a later run. `agent/depcache.py` holds the decisions: `plan(root, setup, source, project)` takes what
`checks.load` returned and answers with the key, the directories that hold the result, and the
setup commands that need not run after a restore. Or with `None`: this setup is not cached. It
reads the manifests and the environment and writes nothing. Making an archive and unpacking one
are separate functions, `save` is what a run calls after its installs, and restoring is what it
does before them: all at the end of this section.

**The key** is the first 40 hex characters of a SHA-256 over:

- a format version (`depcache.VERSION`), to be raised when what an archive holds changes;
- the sandbox image's id (`FACTORY_IMAGE_ID`): another image is another Node, another Python;
- the setup commands, all of them, in order;
- the name and content hash of each file that determines the result, in a fixed order. Node:
  `package.json`, the lockfile in use (`package-lock.json` or `pnpm-lock.yaml`), and `.npmrc` if
  there is one. Python: `requirements.txt`, `requirements-dev.txt`, `dev-requirements.txt`,
  `pyproject.toml`, `setup.py`, `setup.cfg` and `uv.lock`, those that exist.

The files are read from the working tree, not from git. Unlike the baseline's key there is no tree
hash in it: editing source files doesn't change what gets installed, so it doesn't change the key.

**Nothing is invalidated.** Any of those changing is a different key, and an entry under the old
one is simply never found again. No code has to notice that a lockfile changed.

**Which setups are covered.** All of this has to hold, or `plan` returns `None`:

- `FACTORY_IMAGE_ID` is set (the baseline's rule).
- The setup was detected, and every command in it is one the factory writes itself. They are
  recognised by their text: `npm ci`, `pnpm install --frozen-lockfile`, and the Python installs
  exactly as `checks._python` produces them (`uv pip install -q ... || pip install -q ...`,
  `pip install -q ...`, and `python -c 'import pytest' 2>/dev/null || ...`, for a requirements
  file, the project with its extras, a dependency group, or pytest). One command that is anything
  else and nothing is cached, the recognised ones included.
- At least one directory comes out of it. A Go or Rust project has no setup commands and no plan.

Not covered, and why:

- **A project with setup commands of its own**: checks or `setup` in the project's configuration,
  or `.cloudagent/factory.json`. Nothing is known about what such a command writes, or where, so
  there is no telling which directories would have to be kept. This holds even for a `setup` entry
  that reads like a detected install.
- **yarn** (`yarn install --frozen-lockfile`): not handled.
- **npm without a lockfile** (`npm install`): the result is whatever the registry serves that day,
  which no key made from the files can stand for.
- **Node workspaces**: a `workspaces` field in `package.json`, or a `pnpm-workspace.yaml`. Only the
  root `node_modules` is cached, and a workspace has more of them below it.
- **A Node install that detection would not have written**: its lockfile isn't at the root,
  `package.json` can't be read, or there are two of them.

**What is cached.**

- *Node:* `<root>/node_modules`, under the name `node_modules`. The install command is listed in
  the plan's `skip_on_hit`: the directory restored for the same lockfile is the one the install
  would write. What a skipped install does not do is run the root package's own lifecycle scripts
  (`prepare`, `postinstall`). `plan` does not look for them.
- *Python:* not the installed packages. The image has no virtualenv (`UV_SYSTEM_PYTHON=1`), so they
  go into the image's own Python, next to everything the image itself installed there. That
  directory can't be replaced from an archive. What is cached is what the installers downloaded and
  built: uv's cache as `uv-cache` and pip's as `pip-cache` (`UV_CACHE_DIR` and `PIP_CACHE_DIR` when
  set, else `~/.cache/uv` and `~/.cache/pip`), each only if a setup command uses that installer.
  `skip_on_hit` is empty: the install commands still run, and are served from the restored cache
  without the downloads and the builds.

That also makes the Python half forgiving. The key can't see a file that `requirements.txt`
includes, or a new release of an unpinned dependency. Since the install runs every time, a cache
that is behind costs one download, never a wrong package.

A repository with both ecosystems gets both: `node_modules` and the installer caches in one plan,
with only the Node install in `skip_on_hit`.

**The frozen copy, packing and unpacking.** The cache is saved in the background, after the
installs, while the agent is already working. By then the agent may be installing more packages,
and build tools write into `node_modules`. So what is saved is not the working directories but a
copy of them made in an instant. These are local operations in `agent/depcache.py`; `save`, below,
is the one that calls them and the only one that talks to S3.

- `freeze(plan, into)` makes a hard-link copy of each of the plan's directories that exists, at
  `into/<name>`. Hard links, because they take no time and no space: the copy is new directories
  with new names for the same files. A package added later, a file deleted and a file replaced
  (written new, then renamed over the old one, which is how installers do it) are not in the copy.
  **The caveat:** a file rewritten in place is the same file under both names, so that change does
  reach the copy. Links are kept as links and never followed (pnpm and `node_modules/.bin` are
  made of them). `node_modules/.cache` is left out: build tools keep their caches there, and they
  are not dependencies. `into` has to be on the same filesystem and outside the checkout (beside
  the workspace). If hard links can't be made, or there is nothing to copy, it returns `None` and
  leaves nothing behind. There is no slow real copy instead.
- `pack(frozen, archive)` runs `tar` into `gzip -1` under `nice -n 19` (and `ionice -c3` where
  there is one): fast compression at the lowest priority, so the run doesn't feel it. It returns
  the archive's SHA-256 and size. An archive over `depcache.MAX_ARCHIVE_BYTES` (1 GiB) is not
  kept: packing stops when it gets there, the file is deleted and the answer is `None`. The same
  if tar fails, which includes tar seeing a file change while it reads it.
- `unpack(archive, plan, sha256)` **checks the checksum first.** A file whose SHA-256 is not the
  expected one is never opened as an archive. Then each top-level name goes into its directory:
  `node_modules` replaces one that is there, the installer caches are merged into and keep the
  files they already have. A member with an absolute path, a `..`, a top-level name the plan
  doesn't have, or a path that passes through a link is refused, so nothing is written outside
  those directories. Any failure raises `CacheError` and removes the `node_modules` it had begun,
  so the caller can install as usual.
- `discard(...)` removes a frozen copy or an archive.

**Saving, and where the cache lives.** `save(project_id, plan, workdir)` is called by
`factory_run._implement` after the setup commands, by a run that did not restore its dependencies
from the cache (section 8 says when). It freezes the plan's
directories into `workdir` and returns a daemon thread that does the rest:

1. `pack` the frozen copy into `<workdir>.tgz`. Over `MAX_ARCHIVE_BYTES` it stops there and nothing
   is cached for this key.
2. Upload the archive to `deps/<project>/<key>/<sha256>.tgz` in the artifacts bucket with boto3's
   `upload_file`, which sends a large file in parts. This is the only S3 call: the sandbox role may
   put objects under `deps/` and abort a multipart upload there, and can read or list nothing
   (section 7), so there is no looking first whether the object exists.
3. **Only after the upload has returned**, write the project's `deps_cache`: `key`, `sha256`,
   `bytes` and `at`. That record is what makes an archive the project's current cache, and it is
   what the dispatcher signs a link to for the next sandbox (section 5).
4. Delete the frozen copy and the local archive, whatever happened.

**The save guard** is in `factory_run._save_dependencies`, through which `_implement` calls
`save`: a save starts only for a covered setup whose installs all succeeded, in a run that is not
a rework and whose target is the project's base branch
(`run.target == run.setting("base_branch")`). So a run for an item with a `target_branch` never
saves, as a rework never does: either branch may have a lockfile of its own, and the project's
one `deps_cache` record is for the base branch. The guard is on saving only. A run on any branch
restores the cache when its checkout's key is the recorded one (the mismatch rule below), so an
experiment branch with the base branch's lockfile still starts from the cache.

A sandbox that goes away half-way has recorded nothing, so no record ever points at half an
upload; the next run from the base branch simply saves again. **The checksum is in the object's
name** so that two runs saving the same key at the same time can't cross: their archives are as
a rule not byte-identical (file times differ), each writes its own object, and whichever record is
written last points at the bytes that same run uploaded. With one name per key, a record could name one
run's checksum over the other run's bytes, and `unpack` would refuse it every time. An object no
record points at is left to the bucket's expiry (section 17).

**Restoring.** The next sandbox gets a signed link to the recorded archive in its payload
(section 5) and starts fetching it before it clones (section 8 has the order).
`depcache.Download(url, into)` does that on a thread of its own: `start()` returns at once, the
body is streamed to a file beside the checkout with its SHA-256 worked out on the way, and it
stops at `MAX_ARCHIVE_BYTES`. `wait(timeout)` gives the file and that checksum or raises
`CacheError`; `discard()` drops the transfer and the file, whole or partial, without waiting for
anything. The link is a credential and is in no message. After the clone,
`factory_run._restore_dependencies` decides what the download is worth:

- **The mismatch rule.** The run computes its own key with `plan`, from the files in its
  checkout, and uses the archive only if that key is the one the payload names. The payload's key
  is compared, never trusted: it says what the project's last save was for, not what this
  checkout needs. They differ when the lockfile or a manifest changed on the base branch since
  the save, when the setup commands changed (a project that gains a `setup` command of its own
  stops being covered at all), when the sandbox image is a new one, and when this is a rework of
  a branch with dependencies of its own. A rework is treated like any other run here: it restores
  when its branch's key matches and installs when it doesn't, so it can never be handed the base
  branch's packages for another lockfile. On a mismatch the download is discarded **without
  being waited for** and the installs run as they always did.
- **A hit.** The keys match, `wait` returned, the checksum of what arrived is the payload's
  `sha256`, and `unpack` (which checks the file once more) put the directories in place. The
  setup commands in `skip_on_hit` are not run; the others are. Nothing is saved: the project
  already records exactly this.
- **Fallbacks: a run never fails because of the cache.** With matching keys, each of these ends
  in the same place, a normal install of every setup command:
  - the download failed: the network, or a connection that went silent;
  - the link was refused: it expired (403), or the object is gone from the bucket (404), which
    is what the bucket's expiry leaves behind while the record still names it;
  - the download had not finished after `DOWNLOAD_TIMEOUT_SECONDS`;
  - the body was larger than `MAX_ARCHIVE_BYTES`;
  - the checksum of what arrived is not the recorded one;
  - `unpack` failed: a damaged archive, a refused member, a full disk.

  The reason is printed (`[factory] dependency cache not restored, installing as usual: ...`)
  and kept in the `setup` entry. No partial `node_modules` is left: `unpack` removes the one it
  began, and the run removes any that appeared where there was none before. The installer caches
  may keep the files that did arrive, which is harmless: they are whole files the installer
  would have fetched itself. And because the run then installed, it saves: the fresh archive
  replaces the record that could not be used, so one bad or expired archive costs one run its
  install, not every run after it.

Whatever the outcome, the downloaded file is removed once the decision is made.

## 11. Leaving the sandbox: publishing

`factory_run._publish` is the only place work leaves the sandbox.

1. Save the lock-checked state. Lost the lock: stop here.
2. Push the branch (the harness adds the token for this one command).
3. Push any writable related repositories the agent committed to.
4. Then one of two things:
   - **`approve_before_pr` is on** (the review gate): the item becomes `IN_REVIEW` with a
     `pending_pr` holding the title, the body and the base. A person reads the diff in the app and
     opens the pull request (`sync.open_pending_pr`), or sends it back.
   - **Otherwise**: open the linked pull requests, then the main one, and record
     pull request → item.
5. Release the lock and report on the issue.

**The pull request's base** is `workspace.base_branch`, the branch the run cloned: the item's
`target_branch`, or the project's base branch (section 8). `_publish` passes it to
`open_pull_request`, and at the review gate stores it as `pending_pr["base"]`, which
`sync.open_pending_pr` uses; a `pending_pr` without one falls back to `target.of(project, item)`.
The app's review of work that has no pull request yet compares the item's branch with the same
target (`factory_review`). Linked pull requests in related repositories keep the base their own
repository is configured with.

The pull request body carries the agent's description, the closing reference, a verification table
(each check and how it ended, with a line saying so when the results are the ones the agent's own
`run_checks` produced on the same files), how many fix rounds were needed, and the reviewer's
verdict: always from the last review of code whose checks passed.

Publishing clears `conflicted`: the branch just changed, so an earlier "it conflicts" no longer
describes it.

## 12. After the pull request: rework, conflicts, merging

All in `factory/sync.py`.

**Rework** sends an `IN_REVIEW` item back to `READY` with `rework = {source, feedback, branch,
pr_number}`. The next agent checks out the same branch and is told to add commits, not rewrite
history. Sources:

- a review on GitHub that requests changes;
- CI failing on the pull request;
- a `/factory fix <text>` comment, or the same from the app;
- a merge conflict.

After `max_rework_rounds` (3) the factory stops reworking on its own and says so on the issue.

**Conflicts.** Each sync asks GitHub whether every open pull request still merges.

- One that doesn't is flagged `conflicted` and, when `resolve_conflicts` is on, reworked with
  instructions to merge the base branch in and keep both changes.
- The factory acts once per (branch tip, base tip) pair, so an agent that couldn't fix it isn't
  asked again until one of them moves.
- GitHub answers "not known yet" for a while after a push; that is treated as no answer, not as a
  conflict.
- The flag is otherwise only refreshed by a sync, so the desktop app re-asks GitHub when it shows a
  flagged item (`sync.recheck_conflict`, at most every 20 seconds per item).
- **Which branch is "the base" comes from the pull request.** `sync.check_conflicts` and the
  merge queue both take it from the pull request GitHub returned (`base.ref`), and only when
  that is missing from `target.of(project, item)`. It is what the `conflict` event names and what
  `CONFLICT_FEEDBACK` tells the agent to merge (`git merge origin/<base>`). So an item with a
  `target_branch` has its conflict with that branch resolved, never with the project's base
  branch, and a pull request someone pointed at another base on GitHub is still handled against
  the base it really has.

**The merge queue.** "Merge all" marks items with `automerge` (the merge method). Each pass, oldest
pull request first: merge what merges cleanly, send a conflicted one back to an agent and keep it
queued, and drop from the queue anything that needs a person. A pull request that merged a moment
ago can make the next one conflict before GitHub has noticed, so a refused merge is looked at again
before it is treated as final. Merging is `PUT /pulls/<number>/merge` (`sync.merge_pull_request`),
which names no branch: a pull request goes into its own base, so the queue, "Merge all" and
auto-merge put an item with a `target_branch` into that branch and nothing into the project's
base branch.

**Auto-merge.** With a project's `auto_merge` on (off by default), `sync.auto_merge` runs on every
sync, between the conflict check and the merge queue, and puts finished pull requests in that queue
without a person choosing "Merge all". This is what lets a chain of issues that depend on each
other run unattended.

- An `IN_REVIEW` item with a pull request is queued (squash) once GitHub says the pull request is
  open and `mergeable`, and `sync.ci_state` says the head commit's CI is `passed`: every check run
  completed as success, neutral or skipped, and no commit status is pending or failed. A
  repository with no CI counts as passed.
- Not mergeable is left to the conflict check; failing CI is left to the rework its failure starts.
- Each branch tip is queued once (`auto_merge_sha`). A pull request the queue dropped (GitHub
  refused, or someone chose "Stop merging") waits for a person until an agent pushes again.
- An item queued this way that an agent pushes to (a rework) isn't merged until the new commit's CI
  has passed. One a person queued with "Merge all" is merged without that wait, as before.
- Items with linked pull requests in other repositories are skipped: a person merges those together.
- It doesn't look at the factory reviewer's verdict. A pull request only opens after the sandbox
  checks pass and the review rounds are used up, and that is the bar.
- **It doesn't wait for the sync when there is a webhook.** GitHub's `pull_request` (opened,
  reopened, pushed to) and successful `check_suite` webhooks become a `pr_ready` event. For a pull
  request the factory opened, `sync.pr_ready` runs `auto_merge` and then the merge queue on the
  spot, and the tick that follows every event starts whatever was waiting on it. So a finished
  item merges seconds after its pull request opens, or after its CI passes. The same event also
  moves a "Merge all" queue along.
- **Too early to tell.** Two things aren't settled the moment the webhook arrives: GitHub only
  works out `mergeable` after it is first asked, and the agent that pushed may not have saved the
  item as `IN_REVIEW` yet. In either case `pr_ready` returns the event with `attempt` raised, and
  it is processed again `PR_READY_DELAY` (10) seconds later, at most `PR_READY_RETRIES` (2) times.
  After that, or without a webhook, the timed sync picks it up as before.

**Merged.** A merged pull request makes the item `DONE` from any of `IN_REVIEW`, `READY`, `FAILED`
or `CANCELLED`: the work landed, so it is done. The factory then closes the issue itself
(`sync.close_merged_issue`), because GitHub only does that when the issue is in the same repo and
the merge went into the default branch. An item with a `target_branch` relies on this whenever
that branch is not the repository's default branch, which is the usual case. "Done" here says
the pull request was merged, not where: whether that finishes the item for something that waits
for it is the dispatcher's question (section 5). A pull request closed without merging makes the
item `CANCELLED`.

## 13. PRDs

An issue with the PRD label is planned, not coded.

1. A planning agent reads the repo (it can't change files) and calls `submit_plan` with a task list:
   key, title, description, acceptance criteria, dependencies. At most `max_plan_tasks` (20).
   - **The plan depends on no provider feature.** `submit_plan` is an ordinary tool, called like
     `read_file`: the task list is its input. The call is not forced (`toolChoice`) and no
     structured output is asked for, so a model that serves tool use serves this, Claude or GPT.
   - **The tool decides, not the reply.** `submit_plan` validates the list (`planner.validate`). A
     list with problems is answered with them and the model calls again; a good one is kept in
     `factory_tools.submitted_plan` and answered `plan accepted`. What the model says afterwards
     is not read.
   - **A model that answers in text** has submitted nothing, whatever the text holds. It is
     asked up to twice more ("No valid plan has been submitted yet. Call submit_plan with the full
     task list now."), and a run that still has no plan gives up.
2. `factory/planner.py` validates the plan and files one issue per task in dependency order,
   each linked in the tracker to the issues it waits for (`planner.create_issues`, through
   `filing.file_issue`).
   - **The order is create, link, then label.** A sub-task with dependencies is created with no
     label, linked to each issue it waits for, and only then given the label that hands it over:
     the trigger label with `auto_approve_plans`, otherwise the proposed label. So it never
     carries a label an agent could pick it up by before its links exist. A sub-task that waits
     for nothing is created with the label already on it.
   - **A link that cannot be set** (the tracker refuses it, or has no dependency links) leaves the
     sub-task filed with neither label. Each failure is written into the PRD's history as a
     `link_failed` event naming the sub-task, the dependency and the reason; the sub-task is saved
     on the PRD item as `plan_unlinked` (issue id -> reason), and the comment on the PRD lists it.
     Releasing the plan skips it (step 4): a person links it in the tracker and adds the trigger
     label there.
   - **Sub-tasks inherit the PRD's `base:<branch>` label.** `factory_run._plan` reads the PRD
     item's `labels` with `target.read` and, when they name a branch, passes
     `[target.label(branch)]` to `create_issues` as `labels`: ordinary labels every sub-task is
     created with, so it is on the issue from the start and never added after the label that
     hands the sub-task over. The sync then stores each sub-task's own `target_branch` from it
     (section 6), and their pull requests go into the branch the PRD names. Nothing is copied
     from item to item: a sub-task's target is what its own issue's labels say, and a person can
     change it there until work on it starts. A PRD without the label passes none. A sub-task an
     earlier attempt already filed is left as it is. The planning run itself clones the PRD's
     target (section 8), so the plan is written against the code the sub-tasks will start from.
   - **The description** (`planner.task_body`) is the task's text, its acceptance criteria and
     likely files, and ends with `Part of #N` and the size. The links are what hold a sub-task
     until the ones before it merge; the PRD is also its parent in the tracker (`parent_id`).
3. The plan and the issues created so far are saved on the item as it goes, so a retry after a
   crash reuses them and doesn't create duplicates. An issue is saved only after it has been
   linked and labelled, together with `plan_unlinked`, so a retry never passes over one that was
   left half-linked.
4. The PRD becomes `PLANNED`. Its sub-tasks carry a "proposed" label, not the trigger label, until
   a person approves all or some of them. With `auto_approve_plans` they start at once.
   - **Releasing** (`sync.release_plan`; the app's Approve plan and Release buttons, `/factory
     approve`, the CLI). For each chosen sub-task: swap the proposed label for the trigger label,
     read the issue back, and queue it from the issue itself (`sync.queue_issue`). It never asks
     the tracker for its list of labelled issues: that list lags behind a label being added, and a
     release that looked there queued nothing while reporting success.
   - A sub-task counts as released only when the issue really carries the label. `board.reflect`
     only logs a refused label, so a missing one is asked for once more directly. What couldn't be
     released (label refused, issue closed or gone) is returned with its reason and recorded as one
     `release_failed` event; the `approved` event counts what was actually queued.
   - A sub-task in the PRD's `plan_unlinked` is not labelled or queued: nothing in the tracker
     would hold it back. It is returned as failed, with the reason its link could not be set and
     the advice to link it in the tracker and label it there.
   - In the app the buttons read "Releasing…" and the checkboxes are disabled while this runs
     (`releasePlan` in `desktop/ui/factory.js`), and the confetti is for sub-tasks that were
     released, not for the click.
5. The PRD becomes `DONE` when its plan is finished (`sync.finish_plans`): every sub-task is a
   `DONE` item, or was never released and its issue has been closed. The factory then closes the
   PRD's issue with a comment naming the sub-tasks. This is checked when a sub-task's pull request
   merges and on every sync. A sub-task that is still proposed, queued, in review, failed or
   taken back to the backlog keeps the PRD `PLANNED`. Closing the PRD's issue by hand also makes
   it `DONE`, whatever became of its sub-tasks.

## 14. Watching and steering a working agent

**Live view.** Every 10 seconds the sandbox writes `live.json` under the attempt's S3 prefix: when
it was last alive, when the model last produced anything, tokens so far (and how many of them were
read from and written to the prompt cache), and the last 80 transcript entries shortened. The
desktop app reads it. From the two timestamps it tells "working" from "the sandbox is up but the
agent is quiet" from "no word from the sandbox".

**Notes to a working agent** (`agent/steer.py`). The app records a note as a `steer` event on the
item. The sandbox polls for new ones at most every 8 seconds and attaches them to the output of the
agent's next tool call, so a note lands within a step or two. A note that arrives when no tool call
is left to carry it gets a follow-up turn. `steer_seen` on the item stops a later run from acting on
the same note twice.

**The same box in the app does different things by status**: a note while the item is queued or
being worked on; a rework once it is in review or failed.

## 15. How a run ends

| Outcome | Item becomes | Notes |
| --- | --- | --- |
| Published | `IN_REVIEW` | Lock released by the same write |
| Planned (a PRD) | `PLANNED` | |
| `GaveUp`: no changes, checks still failing, over budget | `FAILED` | A fresh sandbox wouldn't help. The work in hand is kept for a retry |
| Any other exception | `READY`, or `FAILED` after `max_attempts` | Infrastructure trouble; a fresh sandbox may do better |
| Lost the lock | Not written | Someone else owns it; publish nothing |

Whatever the outcome, the `finally` block:

- keeps unpublished work as `diff.patch`, so it isn't thrown away;
- uploads the artifacts: `transcript.json`, `context.md`, `checks-before.json`, `checks.json`,
  `diff.patch`, `progress.md`, `follow-up.md`, up to 12 screenshots, `plan.json`;
- adds the tokens used to the project's month;
- releases the slot and records the session as finished. The next tick shuts the microVM down.

If the sandbox dies without reaching `finally`, the lease runs out and the tick's reap step does
the equivalent.

### Picking up where a failed attempt stopped

A fresh sandbox used to mean starting the issue from nothing. Now a first pass at an issue (not a
rework, which continues a pushed branch, and not a PRD) leaves its work where the next attempt
finds it.

- **What is kept.** `workspace.snapshot()`: everything that differs from where the branch
  forked, as one binary patch: commits, uncommitted edits and new files (ignored files excepted).
  It is built on a copy of the git index, so it can be taken while the agent is using git. With it
  goes the agent's progress note, which the coding prompt asks it to keep up to date with the
  `save_progress` tool: what is done, what remains, decisions, dead ends.
- **When.** `Run.checkpoint()` writes `resume.patch` and `progress.md` to
  `runs/<project>/<item>/attempt-<n>/` every 5 minutes if they changed, and once more as the run
  fails (`_fail`). The first checkpoint sets `resume_attempt` on the item, so even a sandbox that
  dies without a word leaves a pointer. `_fail` also stores `resume_reason`, because claiming an
  item clears `error`.
- **Getting it back.** The sandbox's role can write to the bucket but not read it, and that stays
  so: one project's agent must not be able to read another's runs. The dispatcher signs two
  one-hour links for exactly that attempt's `resume.patch` and `progress.md`
  (`dispatch.resume_links`, in the payload as `resume`); the Lambda role may read only those two
  file names. The sandbox downloads them as it starts (`Run.fetch_earlier`).
- **The next attempt** (`Run.resume`, in `_implement`) applies the patch to its fresh clone as
  one commit, "Work carried over from an earlier attempt (unverified)", and the task prompt tells
  the agent it is continuing: why the last attempt stopped, its progress note, and to read the
  carried-over diff before anything else. If the patch no longer applies because the base branch
  moved, the checkout stays clean and the patch is left beside it for the agent to read.
- **After the baseline, on purpose.** The baseline checks run on the base branch first. Applied
  earlier, a check the carried-over work broke would have counted as "already failing" and been
  excused.
- **Cleared** when the run publishes, and when a person stops or drops the item: that isn't
  asking for the work back. Retry and Retry with instructions keep it.

## 16. The desktop app

`desktop/`. A native window (pywebview) over plain HTML, CSS and JavaScript in `desktop/ui/`.

- **The bridge.** JavaScript calls methods on `Api` (`desktop/app.py`), which is three mixins:
  `FactoryApi`, `SetupApi`, `AssistantApi`. Each call runs on its own thread and resolves a Promise.
- **No local factory state.** The Factory view reads and writes the deployed table and bucket
  directly. Local files hold only settings, chats and checkouts (`~/.cloudagent/`).
- **It runs from the repo.** The app starts from the repo's `.venv`, so a change to `desktop/` takes
  effect on quit and reopen.

Things in it that aren't obvious:

- **The Backlog column** is read from the tracker, not the table: open issues without the trigger
  label. GitHub's issue list lags a close by a few seconds, so an issue the app just closed is
  hidden for 30 seconds (`_factory_closed`); otherwise it would reappear in Backlog and then vanish.
- **Repainting.** The item panel is redrawn on a timer only when its HTML changed, and scroll
  positions inside it are saved and restored around a repaint.
- **Action buttons draw their state from `F.busy`.** Every action that calls the factory runs
  through `act(key, fn)` (`desktop/ui/factory.js`), which keeps the key in `F.busy` until the call
  has returned and ignores a second click meanwhile. A button for such an action is rendered by one
  helper, `actionBtn(key, …)`: while its key is in `F.busy` it is disabled and shows the spinner
  with a short word for what is happening ("Handing over…", "Retrying…", "Closing…"), otherwise
  it is the ordinary button. Nothing is kept on the DOM node, so the state survives the periodic
  refresh painting the view again, and a panel being closed and reopened while the call runs. `act`
  paints again whatever is showing a button of the key (the tab bar, the board or a "See all" list,
  the open panel, the review's footer) when the action starts and when it ends, whether it worked
  or failed, and puts the keyboard back where it was when a repaint replaced the element it was on.
  A new button needs only to be rendered with `actionBtn` under the key its `act` call uses. An
  action whose result has to be read back before the button can be drawn truthfully (Retry,
  releasing a plan) does that read inside its `act`, so the button is never idle in between.
  The submit button of a project form is one of these buttons: "Save changes" in the Configuration
  tab says "Saving…", and the connect dialog's ("Connect project" or "Create repo and connect")
  says "Connecting…". `submitProject` runs the save through `act` under `save:<project id>`, or
  `connect` for the dialog, and `projectFormHtml` draws the button with `actionBtn`
  (`submitBtnHtml`), so a Configuration tab that was left and opened again mid-save shows the save
  as still running, and a second submit, Enter in a field included, starts nothing. What differs
  is the repaint: a form someone is typing in is never painted again, so `act` replaces the button
  alone (`redrawSubmit`) and every field keeps what it holds. A spinner on an orange button
  (`.btn-primary`) is drawn in the colour of the button's text, since its usual arc is that orange.
  The buttons that are still drawn by hand are the ones with a flow of their own ("Merge all", the
  review's two-step merge, "Draft issue") and the submit buttons of the other forms.
- **The checks view** reads `checks.json` and `checks-before.json` from the newest attempt, and
  shows each check as passed, failed, timed out, already failing, or not installed.
- **An item's target branch, and a blocker on another branch.** `FactoryApi._item_view` passes
  the item's `target_branch` and `target_error` through and adds two things it works out from the
  project's items: `blocked_by`, the dependencies that aren't finished (`store.unfinished_deps`),
  and `blocked_on`, those of them that are finished and merged but into another branch than the
  item targets, as `{blocker id: branch}` (`store.landed_elsewhere`). Both use the dispatcher's
  rule, `store.merged_elsewhere`, on what the table holds. The app never asks GitHub where a
  blocker's work is: an item stops showing as waiting when the dispatcher has written the
  blocker's `landed_on` (section 5). In `desktop/ui/factory.js`:
  - `targetOf` gives the branch to show, or nothing for an item on its project's base branch.
    `cardHtml` draws it as a chip (`→ try-x`) and the panel lists it as "Target branch".
  - A `READY` item with a `target_error` gets a "bad target label" chip with the reason as its
    tooltip, and a note in the panel with the reason and "An agent will not start on this until
    the label is fixed."
  - `waitsOn` writes what a card's "waiting on" chip and the panel's note list, adding "(merged
    into try-x)" after a blocker that is in `blocked_on`; `waitsWhy` adds the sentence saying
    which branch has to be merged into which. An item with an empty `blocked_on` reads as it
    always did.
  - The panel's "Depends on" rows come from `factory_item`'s `deps_detail` (`_dep_view`). A row
    for a blocker in `blocked_on` carries `landed_on`, here one branch name and not the list the
    item field of that name holds, and is marked "merged into try-x".
  - `factory_review` returns `base`: the pull request's own base, or the item's target while
    there is no pull request. The merge question and the disabled merge button name it, and
    `conflictNote` names the item's target.

  `cloudagent factory items` lists the same blockers as waited on, through the same
  `store.unfinished_deps`.
- **Filing an issue for a branch.** The new-issue form's "Target branch" field (`#f-issue-target`
  in `desktop/ui/index.html`) starts empty every time the form opens. `submitIssue` sends what was
  typed as the last argument of `factory_create_issue`, `target_branch`, and sends no such
  argument for an empty field. `factory_create_issue` refuses a name `target.valid` does not
  accept before anything is filed, and otherwise adds `target.label(branch)` to the labels the
  issue is created with, so the label is on the issue before the trigger label whatever the order
  of linking. It adds the label even when the branch is the project's base branch; the sync stores
  no target for that (section 6).
- **The Assistant** (`assistant_api.py`) is a Bedrock model with tools that run on your Mac: read
  the board, check the repo out, read and search code, run commands (each waits for approval), load
  a local page in a headless browser (`browser.py`), read a project's stored settings with secrets
  redacted. It can draft issues from a conversation. It never edits the factory's work. Three of its
  tools change what the factory does, each through the method the app's own buttons call and each
  only after the person confirms on a card in the chat ("run everything in this chat" does not cover
  them): `tell_agent` (`factory_tell_agent`), `create_issue` (`factory_create_issue`; its
  `depends_on` parameter takes the ids of the open issues the new one waits for, which are passed
  on as `depends_on` and never written into the body. An id that is not an open issue of the
  project is refused before the person is asked, the card lists the dependencies with their
  titles above the body, and the tool's result says which links were set, or that the issue was
  filed but not handed to the agents and which link failed. Its optional `target_branch`
  parameter is passed on as `target_branch`: a name that is not a valid branch is refused before
  the person is asked, the card names the target branch above the body, and the result says
  which branch the issue targets) and
  `close_issue` (`factory_close_issue`: the item is taken back from the agents and its issue closed
  as not planned; the card names the issue and lets the person choose whether its pull request is
  closed too). `close_issue` is refused while an agent is working on the item, and when the number
  it was given is a pull request's: GitHub numbers those with its issues and reads one as an issue
  (`Issue.pull_request`), and closing it would leave the real issue open and its item on the board.
- **The Assistant's model.** Every call is Bedrock's Converse API, so the model can be any that
  Bedrock serves with tool use: a Claude model, or one of another provider such as an OpenAI GPT
  model (`us.openai.gpt-6.2-sol`). No request depends on the provider; what a model refuses is
  found out by asking, here and under prompt caching below. The chat's stream reader
  (`_assistant_converse`) keeps text and tool calls and passes over everything else a model
  streams, such as its reasoning (`reasoningContent`): that is neither shown nor sent back, and
  the message is what it would be without it. A tool call's input is JSON text that may arrive
  whole, in fragments, or empty for a call without arguments. The drafting calls
  (`_assistant_complete`, behind `assistant_draft_issue` and `assistant_draft_issues`) are not
  streamed and force the model to answer with one tool (`toolChoice`). Some models refuse that,
  each provider in its own words, so the words are not read: a forced request that Bedrock turns
  down with a `ValidationException` is asked once more with the choice left to the model and a
  line added to the system prompt ("Answer only by calling the … tool"). If that request is taken,
  the model is not forced again for the rest of the app session (`_assistant_unforced`); if it is
  refused too, its error is the one the person sees, so a request that is invalid for another
  reason is sent twice. A model that takes the forced choice is sent one request, as before.
  Screenshots go to every model as image blocks; when Bedrock calls a request with screenshots
  invalid, the chat says that not every model takes images and leaves them out of the
  conversation.
- **The Assistant's prompt caching.** One question is often many model calls (each file read or
  search is another call over the same, longer conversation), so the chat marks its requests for
  Bedrock's prompt cache with `cachePoint` blocks (`_assistant_converse`). There are three, of the
  four Bedrock allows: after the tools, after the fixed part of the system prompt, and at the end of
  the conversation sent in that call, which the next call then reads from the cache. For that the
  system prompt is sent in two blocks: `SYSTEM` (the role, the rules, the tools, how to work) is the
  same bytes in every call, and `SYSTEM_NOW` (project, repository, the checkout's state, the item's
  facts) follows the cache point, so a changed status costs only the few tokens after it. The
  conversation's point is added to what is sent and never stored in `chat.messages`, where old
  points would pile up. Two things rewrite earlier messages, and the conversation is then written
  to the cache again from that point on: dropping the oldest turns past `MAX_HISTORY_CHARS`
  (`Chat.trim`), and a new screenshot once the conversation holds more than `MAX_HISTORY_IMAGES`,
  when the oldest becomes a line of text (`Chat.outgoing`). A model that takes no cache points,
  of any provider, still answers: a request Bedrock turns down as invalid or not allowed is sent
  once more without them, before any of the answer has arrived, and if that one is taken the model
  gets none for the rest of the app session (`_assistant_uncached`). Stop works during the second
  request as during the first. The error's wording is not read, since it differs between models,
  so a request that is invalid for another reason is also sent twice before its error reaches the
  chat. `us.openai.gpt-6.2-sol` is such a model (measured: "This model doesn't support the
  cachePoint field"): the first call of an app session is asked twice, and from then on its
  requests carry no cache point. Bedrock still caches for it without being asked and reports what
  it read and wrote, which the token count below adds up. The short drafting calls
  (`_assistant_complete`) are not cached.
- **The Assistant's conversation file.** A conversation is one JSON file (`Chat.record`, written by
  `Chat.save` to a temporary file that then replaces it): `id`, `title`, `created_at`, `active_at`,
  `messages`, `events` (the newest 400) and `usage`. The `id` is 32 hex characters, made once and
  never changed. The `title` is made from the person's first message without a model call
  (`_title`): its first non-empty line with whitespace collapsed, at most 60 characters, cut at
  the last word boundary with "…" in place of the rest; "Untitled conversation" when that message
  is screenshots alone. It is set once and a later message does not change it. `created_at` and
  `active_at` are the times of the first and the newest event. None of the four is part of
  `messages`, so what the model is sent (`Chat.outgoing`) is as it was. A file from before
  conversations had these fields holds only `messages`, `events` and `usage`, and carries on as
  the current conversation: `Chat.__init__` loads it as it is and fills the rest in memory, a new
  `id`, the `title` from its first `user` event by the same rule, and the times from its first and
  last event (the file's modification time when an event has none). Loading moves and rewrites
  nothing, the `.images` folder stays where it is, and the fields reach the file at the next save.
  **New chat** (`assistant_reset`) ends the conversation through `_assistant_archive(chat)`: it
  stops the answer in progress and the background commands (`assistant_stop`,
  `Chat.stop_processes`), waits up to 5 seconds for the run to end, and drops the `Chat` from
  `_assistant_chats`. A conversation with a message from the person (an event of type `user`) is
  then saved to the history, `_assistant_history().save(project, item, chat.record(), images=...)`,
  which moves its `.images` folder along, and its file is removed from the current place; the call
  returns the conversation's id. A conversation with no message from the person is not archived:
  its file and screenshots are deleted, as every conversation was before, and the call returns
  None. Either way the `Chat` is marked `archived`, and `Chat.save` writes nothing for one that is,
  so a run that outlived the 5 seconds cannot write the old conversation back as the current one.
  `_assistant_lock` and then `Chat.lock` are held from the drop until the file is out of its old
  place, and `Chat.save` holds `Chat.lock` while it writes: a call in between does not load the old
  file as the current conversation, and a save is either complete before the archiving or not made.
  The next call for that chat finds no file and starts an empty conversation with a new `id`. An
  archived conversation is not read into `Chat.messages`, so the model is not sent it, until the
  person reopens it and it is the current conversation again (`assistant_history_open`, below).
- **The Assistant's token count.** Each stream's `metadata.usage` is added to the chat's `usage`
  (`Chat.count`), with the fields the factory's counts have: `input_tokens` is all input,
  `cache_read_tokens` and `cache_write_tokens` are the part of it read from and written to the
  cache, and `output_tokens`. Bedrock reports the cached tokens apart from `inputTokens`, and they
  are added to it. A report without the cache fields (a model that caches nothing) is input and
  output alone, and one whose `totalTokens` is input plus output alone has the cached tokens inside
  `inputTokens` already, so they are not added again (the rule of `count_usage` in
  `agent/events.py`). It is saved with the conversation, starts again with a new chat, and
  is returned by `assistant_open`, `assistant_poll` and `assistant_send`. The app does not show it
  yet. A call the person stops is not counted: Bedrock reports usage at the end of a stream.
- **The Assistant's side chats.** A side chat is a second conversation opened from the current
  one to ask a follow-up about it, without interrupting it or adding to it. It is a `Chat` of its
  own: `assistant_side_open(project, item)` makes one with `Chat.parent` set to the current
  conversation and puts it in that conversation's `Chat.side`, and returns its `id`, the parent's
  id as `parent`, and what `assistant_poll` returns. It has its own `messages`, `events`, `usage`,
  lock and thread, so nothing said in it is a turn or an event of the parent, and the parent's
  `running` and `stop` are never set from it: an answer the parent is giving goes on. The other
  calls name the side chat by that id, after the project: `assistant_side_poll(project, side_id,
  since, item)`, `assistant_side_send(project, side_id, text, item)`, `assistant_side_stop` and
  `assistant_side_close`. An id that is not the one open on the chat's current conversation is
  refused with a `ValueError` (closing it does nothing), so a late call for a side chat that was
  closed does nothing to one opened after it. A message is answered by the same loop as the main
  chat's (`_assistant_run`), with three differences. The instructions are `SIDE_SYSTEM`, followed
  by the same facts (`SYSTEM_NOW`) and then the main conversation as it stands at that moment
  (`_assistant_side_context`): a plain-text transcript made from the parent's events, copied with
  the parent's lock held, so it has what the person sees, including the part of an answer that has
  arrived so far; a step's output is cut to `MAX_SIDE_TOOL_CHARS` and the whole to its most recent
  `MAX_TRANSCRIPT_CHARS`. It is read once per message, so the cache point after `SIDE_SYSTEM` and
  the one at the end of the side chat's own messages hold from one model call to the next. The
  model is offered `SIDE_TOOLS` alone, the tools that read (`factory_items`, `factory_item`,
  `list_files`, `read_file`, `search`, `project_settings`): none waits for an approval, changes
  the checkout or reaches an agent, so a side chat can answer while the main one is at work, and
  a call to any other tool is answered with an error. And nothing is written: a side chat reads
  no file and `Chat.save` does nothing for one, so it exists in memory until it is closed.
  `assistant_side_close` takes it off the parent and sets its `stop`; opening another does the
  same to the one before it; and so does putting the parent away (`_assistant_archive`, for
  **New chat** and for reopening a past conversation, and `assistant_forget_project`), with the
  parent's lock held, after which `assistant_side_open` no longer attaches one to that `Chat`.
  A side chat is not archived and is not part of the History. In the app (`assistant.js`) the
  **Side chat** button is in the composer, and the side chat is shown in place of the
  conversation and the composer, as the History view is, with a composer of its own; the main
  chat keeps being polled and drawn underneath, the header says what it is doing, and **Back to
  main chat** closes the side chat and shows the main conversation where it was.
  A side chat can be opened about a passage: `assistant_side_open(project, item, selection)` takes
  the text the person highlighted in the conversation as an optional third argument and keeps it on
  the side `Chat` as `quote`, trimmed, cut to `MAX_SIDE_QUOTE_CHARS` with `SIDE_QUOTE_CUT` after it,
  and returned as `quote`. It is not a message or an event of either conversation. With a quote,
  the instructions end with one more block after the transcript, `SIDE_QUOTE`, which holds the
  passage between `<highlighted_passage>` tags, and `SIDE_SYSTEM` says that the question is then
  about that passage; without one nothing is added. The text is taken as given: the backend does
  not look for it in the parent. In the app, `assistant.js` reads the page's selection as it
  changes (`selectionchange`) and keeps the text in `A.pick` when it begins and ends inside
  `#as-convo` and is more than whitespace. While there is one, the `#as-pick` button is placed by
  the selection, and it and the composer's button open the side chat with it; the quote is shown
  in `#as-side-quote`. The passage is kept from the moment it is highlighted because two things
  take a selection away: a repaint of the conversation (`renderConvo` notes where the selection is
  in the conversation's text and selects the same place again afterwards, or holds the passage if
  the text there has changed) and, in some webviews, the press of a button.
- **The Assistant's past conversations** have a store of their own, `desktop/chat_history.py`.
  The chat keeps one current conversation per project and one per work item, and **New chat**
  saves it here (`_assistant_archive`, above; `_assistant_history()` is the store, a
  `LocalHistory` on the chat's state directory, one instance for as long as that directory is the
  same so that its summaries are kept). An item's conversation goes under that item, the
  project's under `project`. The app has no History view yet; the calls that view will make to
  list, search, rename and delete them and to reopen one are there
  (`assistant_history` and the five beside it, at the end of this bullet). The store keeps
  conversations that are over as files on the person's machine, one conversation per file, beside
  the chat's own files in `~/.cloudagent/assistant/`:

  ```
  <project>/history/project/<id>.json        archived conversations of the project's chat
  <project>/history/project/<id>.images/     its screenshots
  <project>/history/items/<item>/<id>.json   archived conversations of one work item's chat
  <project>/history/items/<item>/<id>.images/
  ```

  `<id>` is 32 lowercase hex characters (`uuid.uuid4().hex`). A record is the JSON object the chat
  already saves plus metadata: `id`, `title`, `created_at` and `active_at` (`time.time()` floats),
  and the chat's `messages`, `events` and `usage`. The chat's logic and UI are to use the store
  through the `History` interface (a `typing.Protocol`), so that another store could be added
  without touching them; `LocalHistory` is the only implementation. Its methods take the project
  and the item (`""` for the project's chat): `list` returns summaries, newest first by `active_at`
  (`id`, `title`, `created_at`, `active_at`, `item_id`, and `messages`, the number of events of
  type `user` or `text`); `load` returns one whole record (`KeyError` if it is not there) and can
  move its screenshots to a folder, for a conversation that is reopened; `save` writes a record
  under its `id` and can take a folder of screenshots in as `<id>.images`; `delete` removes the
  file and its screenshots; `scopes` names the `(project, item)` pairs that have an archived
  conversation, for one project or for all. `search(project_id, query, item_id="", items=False)`
  finds a conversation by what was said in it. The query is split on whitespace into words, and a
  conversation matches when every word occurs, whatever the case (`str.casefold`) and as part of a
  longer word too, in its title or in the text of its messages: the `text` of the events of type
  `user` (the person) and `text` (the assistant). Each word may be in a different message, or in
  the title. Nothing else is searched: not a tool event's `summary`, `output` or `ask`, not a
  `note` or an `error`, not a screenshot's name, not the `messages` the model was sent, and not
  the "Untitled conversation" a record without a title is listed as. It returns the summaries of
  `list`, newest first, each with an `excerpt`: about 140 characters of one message on one line
  (whitespace collapsed), around the first place a word of the query occurs in the first message
  that has one, cut between words where it can be and with "…" at each end that was cut. When the
  words are all in the title, the excerpt is the start of the first message. An empty query
  returns what `list` returns, each with the excerpt `""`. With `items=True` and no `item_id`, the
  archived conversations of every work item of the project (`scopes`) are searched as well, and
  each result's `item_id` says whose it is; with an `item_id`, only that item's are. Search is a
  plain scan: each file is read, matched and let go of, and only the summary and the excerpt of a
  match are kept. There is no database and no index, because there is nothing to gain from one at
  this size (three hundred conversations of half a megabyte each were scanned in a third of a
  second) and an index would be a second copy of the conversations to keep in step with files
  that are written, replaced and deleted one at a time.
  Writes are atomic, as `Chat.save` does them: the record
  goes to a temporary file in the same folder, which then replaces the conversation's file, so a
  reader finds the old record or the new one. Listing reads one file at a time and keeps only its
  summary, so the conversations are never all in memory, and remembers each summary by the file's
  path, modification time and size, so an unchanged file is not parsed again. It skips a file that
  is not valid JSON and a leftover `.tmp`, and a record without a title or times is listed as
  "Untitled conversation" with the file's modification time. Every id is checked before it becomes
  part of a path (the project and item patterns of `_assistant_chat`, `[0-9a-f]{32}` for a
  conversation), with `ValueError` otherwise, so no path leaves the directory. The store takes no
  lock of the chat (`Chat.lock`, `_assistant_lock`) and does not import `assistant_api`. It uses
  the standard library only: nothing is stored in S3 or sent anywhere.

  The page reaches the store through six methods of `AssistantApi` (the section `history` of
  `desktop/assistant_api.py`). Each takes the project and, last, `item_id` (`""` for the project's
  chat), and works on the archived conversations of that one chat: the project's list never holds
  an item's conversations, and an item's never another item's. The one exception is a search from
  the project's chat, which also finds the conversations of the project's work items ("Item
  results", below). The first five work on the history
  alone; the sixth, `assistant_history_open`, makes an archived conversation the current one
  again and is described after them.

  | Method | What it does |
  | --- | --- |
  | `assistant_history(project_id, item_id="")` | `{"conversations": [...]}`: the chat's current conversation first, with `"current": true` ("The current conversation", below), then the store's `list`, newest first by `active_at`. Each has `id`, `title`, `created_at`, `active_at`, `messages` (how many were said) and `item_id` |
  | `assistant_history_search(project_id, query, item_id="")` | `{"conversations": [...]}`: the chat's current conversation first when the query finds it, then the store's `search`, each result with its `excerpt` and its `item_id`. From the project's chat (`item_id == ""`) with a query that has a word in it, it is `search(project_id, query, "", items=True)`: the project's own conversations and those of every work item of the project, newest first. From an item's chat it is that item's alone. An empty query is the whole list of that chat (never an item's from the project's), each with the excerpt `""` |
  | `assistant_history_rename(project_id, conversation_id, title, item_id="")` | Sets the title and returns the conversation's summary. Whitespace in the title is collapsed and trimmed, and it must then be 1 to 120 characters: `ValueError("Give the conversation a title.")` otherwise. The record is loaded, given the title and saved, without `images`, so the screenshots stay where they are, and `active_at` is not changed, so the conversation keeps its place in the list |
  | `assistant_history_delete(project_id, conversation_id, item_id="")` | Removes the conversation's file and its `.images` folder. Returns nothing |
  | `assistant_history_clear(project_id, item_id="")` | Deletes every archived conversation of that chat and returns `{"deleted": n}`. From the project's chat that is the project chat's history only; an item's history is cleared from that item's chat |
  | `assistant_history_open(project_id, conversation_id, item_id="")` | Makes the archived conversation the chat's current one, after archiving the one that was current, and returns what `assistant_open` returns for it. Refused with a `RuntimeError` while the chat is answering or waiting for an approval ("Reopening", below) |

  A project or item id that does not match the patterns of `_assistant_chat` (the same check,
  `_assistant_ids`) or a conversation id that is not `[0-9a-f]{32}` is a `ValueError` before any
  file is looked at. Renaming or deleting a conversation that is not in that chat's history (one
  already deleted, or one of another chat) is
  `ValueError("That conversation is no longer in the history.")`. None of the first five changes the
  current conversation, makes a `Chat` or takes `Chat.lock` or `_assistant_lock`, so the history
  is listed and searched while the chat is answering ("What waits for what", below). They ask
  nothing: confirming a delete or a clear is the UI's job.

  **The current conversation.** The conversation the person is in is not in the store, and the
  list has it all the same, so that the History view does not look as if it did not exist:
  `assistant_history` and `assistant_history_search` put it first, whenever it was last active,
  as a summary of the same shape with `"current": true` (`_assistant_current`). Its title,
  `active_at` and count are those of the conversation as it is now: the `Chat` in memory is
  looked at as it is, without `Chat.lock`, so a message that is being answered counts; when the
  chat has not been used since the app started there is no `Chat`, none is made, and the
  conversation's file is read instead. It is listed once the person has said something in it (a
  `user` event), the rule by which `_assistant_archive` keeps a conversation, so an empty new
  chat adds no row; a side chat is not a chat's current conversation and has no file, so it is
  never listed. A search matches it as it matches an archived one (`chat_history.excerpt_of`, the
  rule of the store's `search`) and leaves it out when it does not match. From the project's
  chat only the project's own current conversation is added, never a work item's. Should its id
  also be in the store (it was put away while the store was read), it is listed once, as the
  store has it. Renaming, deleting, clearing and the expiry rule work on the store alone: the
  current conversation's id is not in it, so `assistant_history_rename`,
  `assistant_history_delete` and `assistant_history_open` refuse it like any id that is not, and
  `assistant_history_clear` neither counts nor removes it. In the History view
  (`desktop/ui/assistant.js`) its row has a green "Current" chip and no Rename or Delete; a
  click on it closes the view on the conversation (`closeHistory`) and calls nothing, and it
  stays usable while the assistant is answering, when the other rows are off.

  **Item results.** Each work item has its own chat with its own history, and the project's list
  does not mix them in; search may offer them. A result of `assistant_history_search` from the
  project's chat with a non-empty `item_id` is a conversation of that item's chat, and every call
  about it carries that `item_id`, not the open chat's `""`: an item's conversation is renamed,
  deleted and reopened in the item's history, and is never opened in the project's chat. The
  History view (`desktop/ui/assistant.js`) shows such a row with a chip naming the item, written
  as the board writes ids ("Item #12"; `pastItem` gives the item id a row's calls take). Opening
  one (`openItemPast`) first asks `factory_item(project, item_id)`: if that fails the item is no
  longer in the factory, the person is told that it is no longer on the board, and nothing else
  is called, so the conversation stays in the history. Otherwise it calls
  `assistant_history_open(project, id, item_id)`, the swap described below in the item's chat
  (the item's current conversation is archived to the item's history and the chosen one becomes
  current there; refused, with its message shown, while that item's chat is busy), and then
  `window.Factory.openItemChat(project, item_id)` (`desktop/ui/factory.js`), which is `openItem`
  followed by `setDrawerTab("chat")`: the item's panel opens on its Chat tab and `assistant_open`
  for the item returns the reopened conversation. The page has one chat on screen at a time (the
  project's and an item's use the same element ids), so from the Assistant tab `openItemChat`
  goes to the Board tab before it opens the panel. What `assistant_history_open` returned is not
  merged into the project's chat, whose current conversation and history are not touched. **Clear
  history** in the project's chat is still `assistant_history_clear(project)`, the project chat's
  history only, and the number it asks about is how many of `assistant_history(project)` are
  not the current conversation, so neither that nor item results are counted.

  **Reopening.** `assistant_history_open(project_id, conversation_id, item_id="")` makes an
  archived conversation the chat's current one, so that it is shown in full and the next message
  continues it, and returns what `assistant_open(project_id, item_id)` returns for it. It is a
  swap, in this order:

  1. The ids are checked as above, and then the current chat (`_assistant_chat`). While it is
     busy the call is refused and nothing is changed, on disk or in memory: with an approval
     waiting (`chat.waiting`),
     `RuntimeError("A command is waiting for your approval. Answer it first, then open the other conversation.")`,
     and otherwise while it is answering (`chat.running`),
     `RuntimeError("The assistant is still answering. Stop it or wait, then open the other conversation.")`.
     An approval only ever waits inside an answer, so it is looked at first and is the reason
     given. "New chat" stops a running answer; switching does not.
  2. The conversation must be in this chat's history (the store's `load`):
     `ValueError("That conversation is no longer in the history.")` otherwise, with the current
     conversation left as it is. One archived from another item's chat or from the project's is
     not found here, and neither is the current conversation's own id.
  3. The current conversation is archived by `_assistant_archive(chat)`, under the rules of "New
     chat": its background commands are stopped, and it is saved to the history with its
     screenshots, or deleted if the person wrote nothing in it.
  4. The requested one takes its place:
     `history.load(project_id, item_id, conversation_id, images_to=<the chat's .images folder>)`
     returns the record and moves its screenshots, the record is written to the current
     conversation's path (`<project>.json`, or `<project>/items/<item>.json`) through a temporary
     file that then replaces it, and `history.delete` removes it from the history. The record is
     taken out of the history only once it is in its new place, so a failure part-way leaves it
     in the history.
  5. `assistant_open` builds a fresh `Chat` from that file. Its `messages` are the ones the
     conversation was archived with, and they are what `Chat.outgoing` sends with the next
     message, so the model carries on where it stopped and is sent nothing of the conversation
     that was put away. `assistant_image` serves its screenshots from the folder that was moved,
     and "run everything in this chat" (`allow_all`) is off again, as in any new `Chat`.

  A conversation is in one place at a time. While it is current it is not in the history: it is
  not listed or found by search, and it cannot be renamed, deleted or cleared from there, or
  expire. It keeps its `id`, `title` and `created_at` (a title given by a rename included), so
  when it is next archived it is back in the list under the same id, with the `active_at` of its
  newest message. Nothing is copied, so there are never two versions of it to keep in step.
  `_assistant_archive` lets go of `_assistant_lock` when it is done, so a call in between (the
  page's poll) can start an empty conversation for the chat before the other one is in place.
  Step 4 therefore holds `_assistant_lock` and looks first: a `Chat` made since is archived as in
  step 3 (an empty one is simply dropped) and step 4 is tried again, so the next `Chat` made is
  the one that reads the reopened file. A conversation that was never archived is not touched by
  any of this, and what the model is sent for it is as it was. Tested in
  `tests/test_desktop_assistant_history.py`.

  **A project that is removed.** Removing a project from the factory (`factory_remove_project`)
  touches nothing under `~/.cloudagent/assistant/`: its current and archived conversations stay
  on the person's machine. The "Remove <project>?" dialog has a box, unticked, **Also delete this
  project's chat conversations from this Mac**. With it ticked, and only after
  `factory_remove_project` has succeeded, the page makes a second call,
  `assistant_forget_project(project_id)` (`factory_api.py` cannot make it: `assistant_api`
  imports from it). The id is checked with the project pattern of `_assistant_chat`
  (`ValueError` otherwise, before any file is looked at) and the project is not looked up, since
  it is no longer in the factory. Then, for that project only:

  1. Every `Chat` of the project in `_assistant_chats`, the project's and its items', is stopped
     as "New chat" stops it (`assistant_stop`, `Chat.stop_processes`, up to 5 seconds for the
     runs to end), dropped and marked `archived`, so a save that arrives later writes nothing.
     Nothing is archived.
  2. Every archived conversation is deleted through the store, with its screenshots:
     `history.scopes(project_id)`, then `list` and `delete` for each chat. Their number is the
     result, `{"deleted": n}`.
  3. The current conversations are deleted too, `<project>.json`, `<project>.images/` and
     `<project>/items/`, and then what is left of `<project>/`: the logs of background commands
     and the emptied `history/` folder. With the project gone the app has no other place to
     delete them from, so "delete" means all of the project's conversations.

  `_assistant_lock` is held from the drop until the files are gone, so no call in between makes
  a `Chat` from one of them. Other projects' files are not touched, and neither is the checkout
  under `~/.cloudagent/workspaces/`. If the files cannot be deleted the call raises and the page
  shows why; the project stays removed. Tested in `tests/test_desktop_assistant_history.py`,
  `tests/test_desktop_factory.py` (removal alone deletes nothing) and
  `tests/test_desktop_remove_project.py` (the dialog).
- **History retention.** Archived conversations are kept until the person deletes them, unless
  `assistant_history_days` is set in `~/.cloudagent/config.json` (the file that holds
  `assistant_model_id`). It is off by default: a missing key, 0, or a value that is not a number
  removes nothing. `assistant_set_history_days` saves it, a whole number from 0 (off) to 3650, and
  `get_settings` returns it with the rest of the config. With N days set, the app checks once each
  time it starts: `Api.__init__` in `desktop/app.py` runs `_assistant_expire_history` on a
  background thread, so the window does not wait for it, and an error in it is ignored until the
  next start. That calls `expire` in `chat_history.py`, which goes through every project and item
  that has archived conversations (`scopes`, then `list`) and deletes each one, with its
  screenshots, whose `active_at` is more than N days ago. `active_at` is the time of the
  conversation's last message, so renaming a conversation does not count as touching it. Saving
  the setting does not run the check; nothing else does either. Only archived conversations
  expire: the current conversation of a project or an item (`<project>.json`,
  `<project>/items/<item>.json`) is not in the store and is never removed by this, however old
  it is.
- **Calls overlap.** What runs one at a time, what doesn't, and the two locks: "What waits for what"
  below.
- **The model list** (`list_bedrock_models` in `setup_api.py`) is what every model picker offers:
  the wizard's, Settings' **Default model** and a project's **Model** through `setup_models`, the
  chat's through `assistant_models`, which return the same list. It is read live from Bedrock
  in the configured region: the foundation models of three providers (`byProvider="Anthropic"`,
  then `"OpenAI"`, then `"Amazon"`) and the system-defined inference profiles, page by page.
  `bedrock_models` turns those into entries, with no Bedrock call of its own, so the tests give
  it made-up summaries and profiles. Each entry is `{id, name, family, version, scope, legacy, provider}`.
  - **Claude** (`claude_models`, `provider: "anthropic"`): the models from 4.5 on (`MIN_VERSION`),
    most capable family first (`FAMILIES`) and newest first within a family.
  - **OpenAI GPT** (`gpt_models`, `provider: "openai"`, `family: "gpt"`), after all the Claude
    ones: newest version first, then by variant name. A GPT model is recognised by the shape of
    its id, `openai.gpt-<major>[.<minor>][-<variant>]` with or without a revision such as `-v1:0`
    at the end, and not from a list of ids, so a model released later is listed without a change
    here. Two kinds are left out. Any id with `gpt-oss` in it, by name: that is the open-weight
    models and the `gpt-oss-safeguard` classifiers, later ones included. And any model whose
    `inputModalities` don't have both `TEXT` and `IMAGE`, or that doesn't say what it takes:
    agents and the chat send screenshots, which a text-only model refuses. Claude entries are
    not asked for their modalities.
  - **Amazon Ergo** (`ergo_models`, `provider: "amazon"`, `family: "ergo"`), after all the GPT
    ones: newest version first. It is recognised by the shape of its id,
    `amazon.ergo-<major>[.<minor>]` with or without a revision at the end, and not from a list
    of ids, so a later version is listed without a change here. An id with anything else after
    the version (a variant, a third number) is not Ergo's, and nothing else of Amazon's is
    listed (Nova, Titan). Ergo is the one model built from its inference profiles alone. What
    was found when it was added (issue #210, from the project owner's account, in us-east-1 and
    us-west-2): `list-inference-profiles` has `us.amazon.ergo-1.0` and
    `global.amazon.ergo-1.0`, both `ACTIVE`, while `list-foundation-models` has no Ergo and
    `get-foundation-model amazon.ergo-1.0` answers "The provided model identifier is invalid".
    So there is no summary to start from, and
    `ergo_models` goes through the ids the active profiles name as well as the summaries. With
    no summary, Bedrock states no `modelName`, no `inputModalities` and no lifecycle status:
    `name` is always built (`Amazon Ergo <version>`), `legacy` is false, and the GPT rule on
    modalities is not applied, so Ergo is listed without knowing whether it takes images.
    `byProvider="Amazon"` is asked for the day Bedrock does have a summary for it: `legacy` is
    then the summary's, and a summary that supports `ON_DEMAND` lets the bare id stand in where
    no profile serves the region, as for the others. Its name and modalities are not used.
    Being in the list says the least about Ergo: in the same account `converse` refused `us.amazon.ergo-1.0`, `global.amazon.ergo-1.0`, the
    bare id and the profile's ARN in both regions with that same `ValidationException`, so no
    request has reached the model, and whether it takes tools, images or cache points is not
    known. No request is built differently for it. What the code does for any model that is
    not Claude applies to it unchanged, and untried: `provider_of` reads `amazon` from the id,
    so agents send it none of Claude's fields and wait out a long silence, and an agent or the
    chat asks again without cache points if it refuses them.
  - **Names.** `name` is Bedrock's `modelName`, or one built from the id for a model that has
    none (an Ergo name is always built). Bedrock writes GPT names two ways, `GPT 5.4` with a
    space and `GPT-6.2 Sol` with a hyphen, so `gpt_models` makes every one begin
    `GPT-<version>`: only what separates `GPT` from the version number changes, the rest of the
    name is Bedrock's, and the built name is written the same way (`GPT-6.2 Sol`). A name that doesn't begin `GPT` and a version number
    is left alone, and so is every Claude name.
  - **How a model is called** is the same for all three. Newer models are served only through
    inference profiles, so `id` is the profile for the region's geography (`us.`, `eu.`,
    `apac.`; `scope` is that prefix), else the `global.` one (`scope: "global"`, shown as
    "global routing"), else the bare model id when the model supports `ON_DEMAND`
    (`scope: "region"`). Only `ACTIVE` profiles count, and a model with no way to call it from
    the region is not listed. `legacy` is Bedrock's `modelLifecycle.status == "LEGACY"`. No id
    is listed twice. For Ergo, which has no summary, that leaves the two profiles: the
    geography's, else the global one, and no entry in a region that neither serves.
  - **The pickers** group the entries by `provider`, keeping the order they arrive in:
    `"openai"` in an **OpenAI GPT** group, `"amazon"` in an **Amazon Ergo** group after it, and
    every other entry, one with no `provider` included, as Claude. **Other model id…** is last.
    A provider with no entries has no group, so a list without Ergo gives the markup it gave
    before Ergo was listed (`modelChoices` in `setup.js`, `modelSettingChoices` in `app.js`,
    `modelFieldHtml` in `factory.js`, `modelChoices` in `assistant.js`). The wizard's picker,
    the chat's and Settings' are a button and a list the page draws itself, one piece of code
    for all three (`pickList` in `assistant.js`): the open list of a `<select>`, which a
    project's still is, is a macOS menu that the page can neither style nor scroll.
    Settings' differs from the wizard's in four ways. `app.js` loads before `assistant.js`, so
    it makes its list when Settings first shows the picker (`modelSettingList`), not as the
    file is read. The list is a child of `<body>` and the dialog is `position: fixed`, so the
    list has a `z-index` above `.modal`'s (`#set-model-list` in `styles.css`). `closeModals()`
    closes the list, which is not inside the dialog it hides. And a press on the dialog's
    backdrop that finds the list open closes the list only: a listener on `window` notes
    whether the list is open before `pickList`'s own listener on `document` closes it, and
    the backdrop's handler leaves the dialog open if it was.

  The list says what Bedrock offers in the region, not what the account has been given access
  to: that is enabled per model in the Bedrock console, and the check below finds out with a
  real call. A model the list leaves out can still be used by typing its id under **Other model
  id…**. The defaults are not part of this and stay Claude Sonnet 5 (`DEFAULT_MODEL`,
  `model_for_region`, `store.default_model`).
- **The check on a model for the agents** (`model_problem` in `setup_api.py`) is two Converse calls
  of one output token each. The first is a plain "hi": if it fails, Bedrock won't run the model for this account (no access, a
  wrong id, a retired model), and the message says to enable access in the Bedrock console or
  choose another model. The second is the same request plus a `toolConfig` with one small tool
  and no tool choice. The model doesn't have to call it; Bedrock only has to take the request. A
  `ValidationException` here means the model takes no tool definitions, since the tool is the
  only difference from the request that just passed, and an agent works through tools, so the
  message says to choose another model and nothing about the console. Any other failure of the
  second call (throttling, a timeout, access) is reported like a failure of the first: it
  doesn't show that the model lacks tool support. Two places use it. `_require_model` raises
  before a model is saved as the default (Settings' **Default model**, and the wizard when the
  model is changed on a deployment that reads it live), so the model in use stays. The wizard's
  **Bedrock model access** row (`setup_check_requirements`) shows which check failed and never
  blocks a deploy. The chat's own model (`assistant_set_model`) and a project's `model_id` are
  not checked.
- **The Claude Code connector** (`mcp_server.py`) has its own part below.
- **Notifications** (`notifier.py`). `osascript display notification` is attributed to Script
  Editor, so the app builds a tiny helper app of its own in `~/.cloudagent/notifier/` and posts
  through it. Clicking a notification starts the helper with nothing to post; it brings the window
  forward and leaves a marker, and the window opens the item when it gets focus.
- **The demo server** (`python -m desktop.dev_server`) serves the real UI over the real `Api` on a
  pretend factory: moto for AWS, no network, a throwaway home folder. It is for reproducing UI
  behaviour in a browser, by hand or from a test.

### What waits for what

This part is about calls and locks. What an *item* waits for, and how the board shows a blocker
that was merged into another branch (`blocked_on`), is under "An item's target branch, and a
blocker on another branch" in the list above.

Every call from the window runs on its own thread, so calls overlap: the board polls every five
seconds while a button's action is still running. `FactoryApi` has two locks for that.

- **Actions run one at a time** (`_factory_lock`, taken by the `_locked` decorator). An action is
  anything that changes the factory: hand off, file or close an issue, release a plan, open or merge
  a pull request, retry, stop, send back, pause, save a project. The lock is held from start to
  finish, tracker and code-host requests included, because the steps of an action belong together:
  two actions never interleave, and the second of a double click runs after the first and meets
  what it left (an item that is no longer failed, an issue already labelled).
- **Reads take no lock on the way to the table.** The board, an item's panel, the overview, Activity,
  Done, the backlog, one issue from the tracker and the chat's lookups all run while an action is in
  the middle of its requests. Releasing a plan can take a minute, and a panel opened meanwhile must
  not say "Loading" for that long. A read made during an action sees each item either before or
  after one of the action's writes, which is what it sees whenever a Lambda writes: the table is
  shared with the tick and the sandboxes, and conditional writes keep it right, not this lock.
- **What the process remembers between calls has its own lock** (`_factory_state_lock`): the stack's
  outputs (`_factory_stack`), the backlog cache (`_factory_backlogs`), the issues just closed
  (`_factory_closed`), when GitHub may be asked about a conflict again (`_factory_conflict_checks`),
  and where the factory package points (`config.REGION`, `TABLE_NAME`, `BUCKET_NAME`, which
  `_factory()` and `setup_api.apply_aws` set, each followed by `store.reset()`). It is held for a few
  statements: look something up, or put an answer in.
- **Why that lock is never held across a request.** A request to AWS, a tracker or GitHub can take
  seconds, and far longer when it is failing, and every view passes through this lock on each call.
  Held while a request is out, it would stop the whole Factory view for as long as the request
  takes. So the pattern is always: read under the lock, let go, ask, take the lock again to store
  the answer. The answer may be out of date by then, and each place has its own way of telling:
  - `_factory()` notes `_factory_switches` before it asks CloudFormation. If the account or region
    was switched meanwhile, it throws the answer away and asks again.
  - `factory_backlog` keeps hold of the project's entry in the cache while the tracker answers. An
    action that changes the backlog drops that entry (`_backlog_changed`); the list is then shown
    once and not cached.
  - `_refresh_conflicts` claims the next check of an item before asking GitHub, so of two views
    loading at once only one asks.
- **Switching the account or region** (the setup wizard, `apply_aws`) changes the region, forgets the
  stack and the backlogs and resets the store in one step under the state lock. From then on every
  thread makes its next request to the table with a new handle, a call that was already running
  included. The switch does not wait for a running action.
- **The connection check gives up early.** The stack lookup in `_factory()` and every table handle of
  the app's process are made with `AWS_LIMITS` (`desktop/factory_api.py`): 3 seconds to connect, 5 to
  read, two attempts. boto's own limits are 60 seconds each and more attempts, minutes before
  `factory_overview` could say `connected: False`. With these it is 7 seconds at most when nothing can
  be connected to, and 11 when a connection is made and nothing answers. The table handle gets the
  limits through `store.CLIENT_CONFIG`, which `_factory()` sets and only the desktop app does: the
  Lambdas, the sandbox and the CLI build theirs as before. The other clients of the app (S3, the
  tick's Lambda, AgentCore, Bedrock, setup) keep their own settings.
- **The board's timer waits for its own refresh.** A tick of the 5-second poll (`poll` in
  `desktop/ui/factory.js`) is skipped while the refresh the previous tick started has not settled, so
  calls that wait for AWS do not pile up, one more thread each tick. A refresh still out after 30
  seconds (`POLL_STUCK_MS`) is no longer waited for. Only the timer holds back: Try again on the
  "factory isn't reachable" screen and the refresh after an action run at once.
- The order is always action lock, then state lock. Nothing takes the action lock while holding the
  state lock.
- **The chat's history takes no lock of the chat.** `AssistantApi` has locks of its own:
  `Chat.lock`, held while a conversation's events change and while it is saved, and
  `_assistant_lock`, held while the current chats are looked up and while "New chat" archives one.
  Listing and searching the history (`assistant_history`, `assistant_history_search`) take neither
  and make no `Chat`: they read the archived conversations' files, which no current conversation
  writes, and for the current conversation's row they look at the `Chat` in memory without its
  lock (an answer only adds to its events) or, with none in memory, read its file. So they return
  while the chat is answering or being archived. Renaming, deleting and
  clearing (`assistant_history_rename`, `assistant_history_delete`, `assistant_history_clear`)
  take neither as well. The store (`LocalHistory`) has a short lock of its own for its cache of
  summaries and for the moment a file is written or removed, never held while a conversation is
  read or parsed. Reopening a conversation (`assistant_history_open`) is the exception, because it
  changes the current conversation: it looks at the current `Chat` under `Chat.lock`, does not
  wait for an answer or an approval but is refused while there is one, and holds
  `_assistant_lock` while the reopened conversation's file is put in place, so that no call makes
  a `Chat` for that chat before the file is there. Deleting a removed project's conversations
  (`assistant_forget_project`) holds `_assistant_lock` as well, while it drops the project's
  chats and deletes their files.

### The Claude Code connector

`desktop/mcp_server.py`. It lets Claude Code (or any MCP client) in your own terminal see the board
and hand work to the agents, without the desktop app being open.

- **What it is.** An MCP server that Claude Code starts as a subprocess. It speaks JSON-RPC over
  stdio, one message per line. It needs no dependencies beyond the app's own.
- **Connecting it.** The app's Settings shows the command (`FactoryApi.factory_mcp_command`), built
  from the Python the app itself is running, so it points at the right environment:
  `claude mcp add --scope user software-factory -- <python> -m desktop.mcp_server`.
- **Codex.** Settings shows a second command under **Codex**, from the same call, for the same
  server: `codex mcp add software-factory --env PYTHONPATH=<checkout> -- <python> -m desktop.mcp_server`.
  `<checkout>` is `setup_api.PROJECT_ROOT`, so `desktop` is importable whichever folder Codex
  starts the server in. Both paths are quoted for a shell (`shlex.quote`).
  The two commands are one group in Settings: each row has its own copy button, and one
  explanation under both says what running either does.
- **It is the desktop app's API, not a second implementation.** `Factory` subclasses `FactoryApi`
  and reads the same `~/.cloudagent/config.json` for the AWS profile and region. An issue filed
  from Claude Code goes through `factory_create_issue`, exactly as one filed from the app does,
  dependency links included (section 6).
- **Five tools.**

  | Tool | Calls | Starts agent work |
  | --- | --- | --- |
  | `list_projects` | `factory_overview` | no |
  | `list_items` | `factory_board` | no |
  | `get_item` | `factory_item` (with the last 15 history entries) | no |
  | `create_issue` | `factory_create_issue`, with `depends_on` passed through | only with `queue=true`, and only when every link in `depends_on` was set |
  | `tell_agent` | `factory_tell_agent` | yes: a note to a working agent, or a rework once in review or failed |

- **No tool edits code.** That is deliberate. Changes are made by the agents in their sandboxes,
  behind the checks and the reviewer. The server's instructions tell the client to file an issue
  or send instructions and not to edit a factory project itself.
- **Confirmation.** The two tools that can start paid work say so in their descriptions and ask the
  client to get the person's go-ahead. `create_issue` refuses a call without an explicit `queue`
  value, so "hand it to the agents now, or backlog only" is always the person's choice. The three
  reading tools are marked read-only so a client can skip its own prompt for them.
- **Dependencies are a parameter.** `create_issue` takes `depends_on`: the ids, as `list_items`
  shows them, of the project's issues the new one must wait for. They are set as the tracker's
  dependency links; the tool's description tells the client not to write them into the body, where
  they would have no effect. A value that is not a list of ids is refused before anything is filed.
  The reply says which links were set. When a link could not be set, or the tracker refused the
  trigger label once they were, the reply says the issue was filed but not handed to the agents,
  gives each missing dependency (or the refusal) with the reason from the API's result, and tells
  the client not to file it again. That reply is not an error: the issue exists.
- **`project` is optional** when the factory has one project; with several, the error lists them.
- **Errors are for the model to read.** A failed tool call comes back as a normal result with
  `isError` set and the reason as text, so the client can act on it. Only an unknown method is a
  protocol error.
- **stdout belongs to the protocol.** `main()` points `sys.stdout` at stderr before anything else
  runs, so a library that prints can't corrupt the message stream.
- Tested in `tests/test_mcp_server.py`.

## 17. Deployment

`deploy/deploy.sh`, run by the setup wizard (`desktop/setup_api.py`) or by hand.

1. Make sure the ECR repository and the sandbox's IAM role exist.
2. Build the ARM64 image and push it to ECR as `:latest`.
3. Create or update the AgentCore runtime (`deploy/create_runtime.py`) with its environment:
   table, bucket, region, token secret, and a fresh `FACTORY_IMAGE_ID`.
4. Package the Lambdas and create or update the CloudFormation stack (`deploy/factory.yaml`):
   table, bucket, queues, Lambdas, API, schedule, alarms, dashboard.
5. Wait for the runtime to be `READY` (`deploy/wait_runtime.py`). Step 3 only submits the change;
   AgentCore rolls the new image out afterwards, and the runtime reads `CREATING` or `UPDATING`
   until it has. The script asks every 5 seconds, for up to 15 minutes (`RUNTIME_READY_TIMEOUT`).
   A status ending in `FAILED`, or running out of time, fails the deploy with AgentCore's reason,
   so "deployed" always means the new runtime is the one serving.

The image tag is always `:latest`, so it can't tell two builds apart. `FACTORY_IMAGE_ID` (the
deployment's timestamp) is what does.

The bucket has one expiry for everything in it: run artifacts and the dependency cache's archives
under `deps/` are both deleted after `ArtifactRetentionDays` (30 by default). An expired archive
is a cache miss and nothing worse: the next run installs normally and uploads a fresh one. A
second lifecycle rule aborts multipart uploads left incomplete for a day, so an upload cut off by
a sandbox ending leaves nothing behind.

What takes effect when:

| You changed | It takes effect |
| --- | --- |
| `desktop/` | On quitting and reopening the app |
| `factory/` (the Lambdas) | After "Update the deployment" |
| `agent/`, or `factory/` as used in the sandbox | After "Update the deployment", for sandboxes started afterwards |
| The default model | On the next run: each sandbox reads it from the table as it starts |

"Update the deployment" is on the wizard's Deploy step (Settings, **Setup**). After a deploy
finishes, the wizard shows its closing screen once; opened again in the same session, it looks at
the account afresh (`setup_use_account`) and offers the update again, so several deploys in a row
don't need the app restarted.

The deploy survives quitting the app. `setup_deploy` starts the script as a process of its own
(`start_new_session=True`), with nothing of it tied to the app:

- Its output goes to a log file, `~/.cloudagent/deploy.log`, not to a pipe the app holds. A pipe
  closes when the app quits, and the script would die on its next write.
- `~/.cloudagent/deploy.json` records the deploy as it starts: process id, start time, region,
  account and the log's path.
- The script runs inside a small wrapper command (`DEPLOY_WRAPPER`) that writes its exit code to
  `~/.cloudagent/deploy.exit` when it ends, so how it ended is on record with no app open.

`_setup_follow` reads the log as it grows: the stage (from the `==>` lines), the runtime ARN and,
after a failure, the error summary. The app looks for a deploy it didn't start when it opens
(`Api.__init__`) and whenever it is asked for the status (`_setup_resume`), and picks up the one in
the state file:

| What it finds | What it does |
| --- | --- |
| The process is still running | Follows the log from there. The wizard shows the deploy in progress, at its stage; Cancel works; a second deploy is refused. |
| It ended, with an exit code | Works out how it went from the code and the log, exactly as for a deploy that ended with the app open. After a success it saves the runtime ARN and the default model, once. |
| It ended, with no exit code | The wrapper never got to write one, as when the machine restarts. Reported as interrupted, with the log; it can be deployed again. |

A process id is reused once its process is gone, so the id in the state file is not taken on
trust. The wrapper is started under a name unique to that deploy, and the id counts as the deploy
(and is signalled by Cancel) only while the process with that id carries that name (`_is_deploy`).

The wizard can be closed while a deploy runs, too. `desktop/ui/setup.js` keeps polling
`setup_deploy_status` either way, and starts doing so as the app opens if a deploy is running:

- Opened during a deploy, the wizard goes straight to the progress screen, at the stage it is on.
- If the deploy ends while the wizard is closed, a toast says how it went, and the outcome is
  kept (`W.unseen`): the next time the wizard opens it shows the closing screen, or the failure
  with its log, before anything else.
- If it ended while the app was closed, the status says so (`unseen`), and the wizard shows it
  the same way the next time it opens. Showing it calls `setup_deploy_seen`, which marks the state
  file, so it is shown once and not again each time the app starts.

The Deploy step of an account that already has a deployment says when it was last deployed, the
runtime's version and its status. These come from the runtime itself (`lastUpdatedAt`,
`agentRuntimeVersion` and `status`, read in `_setup_existing`), so they are right whichever
machine deployed it. While the status is `CREATING` or `UPDATING`, the screen reads it again every
five seconds (`setup_use_account`) and redraws that line when it changes, until the rollout
settles or the wizard leaves the screen (`watchRollout`).

One more thing follows from the design: agents work on a clone of the project's base branch. When
the project *is* this repo, a fix on a feature branch isn't in what agents see, or in the tests
they run, until it is merged.

## 18. Tests

`pytest` from the repo root, on moto's in-memory AWS. No account needed.

- `tests/test_factory_run.py` runs the whole in-sandbox pipeline against a real git repository with
  a scripted stand-in for the model. Where the agent library itself matters, the stand-in is
  one level down: the real agents and their real tools, with Bedrock's stream scripted (the
  `bedrock` fixture). That is how a whole coding run with a wind-down, the reviewer, the planner
  and a cut-off response are run under a GPT model id and under a Claude one. No test calls
  Bedrock.
- `tests/test_orchestration.py`, `test_store.py`, `test_trackers.py` cover the tick, the lock and
  the adapters.
- `tests/test_depcache.py` covers the dependency cache's parts on their own (section 10): the key
  and which setups are covered, the frozen copy, packing, unpacking and what it refuses, and the
  download against a local HTTP server. Saving and restoring as a run does them, against a bucket,
  are in `tests/test_factory_run.py`, with a stub `npm` that records each time it is called.
- The target branch (`base:<branch>` labels) has test files of its own:
  - `tests/test_target.py`: `factory/target.py` by itself. Reading the label, which names are
    valid branches, and `target.of`.
  - `tests/test_target_sync.py`: the label becoming the item's target on a sync, a bad label
    holding the item without failing it, an unstarted item following its labels and a started one
    keeping its target (section 6).
  - `tests/test_target_deps.py`: a blocker counting as done only when its merged work is on the
    dependent's branch, with GitHub's answers scripted for each way a branch can be promoted
    (section 5).
  - `tests/test_target_merge.py`: the review gate, conflict rework, the merge queue, auto-merge
    and issue closing, each run for an item that targets another branch and for one that doesn't
    (sections 11 and 12).
  - `tests/test_desktop_issue_target.py` and `tests/test_desktop_target_branch.py` are page
    tests: the form's Target branch field, and what the card, the panel and the review view show
    for a target, a bad label and a blocker merged into another branch (section 16).

  The rest is beside what it extends: the clone from the target, the creation of a missing
  branch, the sub-tasks' label and the cache's save guard in `tests/test_factory_run.py`,
  `store.unfinished_deps` in `tests/test_store.py`, the desktop API in
  `tests/test_desktop_factory.py`, and the Assistant's `create_issue` in
  `tests/test_desktop_assistant.py`.
- `tests/test_item_state.py` covers what each text reader says about an item's state (section 3),
  on the real desktop API over the table.
- `tests/test_desktop_locking.py` runs desktop calls that overlap: reads while an action waits for
  the tracker, two actions at once, a switch of region under threads that are reading. moto's tables
  are not safe to use from two threads at once, so where calls really run together the mock answers
  one request at a time.
- `tests/test_desktop_*.py` cover the desktop API. Those that drive a page need Playwright and are
  skipped without it; `tests/test_dev_server.py` drives the demo server with the app's own headless
  browser client and needs only Chrome.
- `tests/conftest.py` sets the environment before anything imports the factory, including
  `FACTORY_REGION`, which the sandbox sets and the code prefers over `AWS_REGION`.
- `tests/conftest.py` also has the one `browser` fixture the page tests share. Every page it opens
  starts with the app's entrance animations already finished: Playwright waits for an element to
  stop moving before it clicks it, which cost each test about a second.

The page tests run in the sandbox (the image has Chromium) and are skipped on a Mac without
Playwright's browser, so a change to the interface or to these tests has to be run in the image
before it is merged: `docker build --platform linux/arm64 -t sf-sandbox-test .`, then `pytest` in a
container with a clean export of the repo. The suite takes about 55 seconds there.

**Keeping the suite fast matters more here than in most projects.** A run executes the project's
checks for the baseline, for every `run_checks` call the agent makes, and for every verify round
whose files are not the ones a passing `run_checks` just ran on (section 10): several times per
item. It was five to ten before the gate reused those results, which saves a gate run where the
agent ended on a passing `run_checks`. Layout tests are where the time goes, so they follow three
rules:

- One colour scheme, unless colour is what the test is about.
- Assert what the user needs (nothing overlaps, it stays on one row, the text is inside its card),
  with sizes read from the page. No pixel constants for decoration such as shadows, gaps or padding.
- Measure a few widths on either side of each breakpoint, not a sweep.

## 19. Timings and limits

| What | Value | Where |
| --- | --- | --- |
| Tick | every minute | `deploy/factory.yaml` |
| Tracker poll per project | 120 s | `poll_seconds` |
| "Pull request may be ready" event looked at again | 2 times, 10 s apart | `sync.PR_READY_RETRIES`, `sync.PR_READY_DELAY` |
| Lock lease / renewal | 300 s / 60 s | `factory/config.py` |
| Live view written | every 10 s | `factory_run.LIVE_SECONDS` |
| Steering notes polled | at most every 8 s | `steer.POLL_SECONDS` |
| Agents per project | 3 | `max_agents` |
| Attempts per item | 3 | `max_attempts` |
| Fix rounds / review rounds / rework rounds | 5 / 2 / 3 | project settings |
| Tokens per attempt | 4,000,000 | `max_tokens` |
| Budget kept back for winding down | 30 model calls, at most half the budget | `wind_down_turns`, `MAX_RESERVE` |
| Work in hand saved | every 5 min | `CHECKPOINT_SECONDS` |
| Tokens per month | no limit unless set | `monthly_token_budget` |
| Check timeout / setup timeout | 900 s / 1200 s | `check_timeout_seconds`, `checks.py` |
| Model read timeout | 120 s with a live stream, 900 s without | `coding_agent.py` |
| Sandbox idle / lifetime | 15 min / 8 h | `deploy/create_runtime.py` |
| History kept | 90 days | `EVENT_TTL_DAYS` |
| Baseline results kept | 7 days | `baseline.TTL_DAYS` |
| Dependency cache archive, at most | 1 GiB (larger is not cached) | `depcache.MAX_ARCHIVE_BYTES` |
| Dependency cache between runs | on | `cache_dependencies` (project setting) |

Every project setting has a default in `factory/config.py` and can be overridden per project.

Measured on this repo in November 2026, from claim to the agent's first prompt: the sandbox
accepting the task took 1 to 3 seconds, clone and install about 10, and the baseline test run 94 to
144. The baseline cache exists because of that last number, and the move to uv because of the one
before it. Clone and install weren't recorded separately then; the `setup` history entry now does,
and says whether the dependencies were restored from the cache or installed (section 10).

This repo's own Python install, with and without the restored installer cache, measured on
30 November 2026 inside a factory sandbox (that day's image, uv 0.13.10, 2 CPUs), three times
each:

| | Seconds |
| --- | --- |
| The three detected setup commands, from empty uv and pip caches | 2.4 to 2.6 |
| The same commands, with the cache the first install left restored | 1.0 |
| `depcache.unpack` of that cache (112.5 MB packed, 304 MB and 7,800 files unpacked) | 2.2 to 2.3 |
| `depcache.pack`, in the background of the run that saves | 4.5 |

So the install itself is about 1.4 seconds faster from a restored cache, and unpacking the cache
takes about 2.3: **for this repo a restore costs roughly a second more than it saves**, before any
of the download the run still has to wait for after its clone. Python installs are cached because
the install can't be skipped (section 10), which is only worth it for a project whose packages are
slow to download or have to be built; this one's are some sixty prebuilt wheels that uv fetches
in about a second. Nothing in the code compares the two times: a project like this one gains
nothing from the setting, and a project's `setup` entries show which case it is in.

How the numbers were taken: the setup commands `checks.load` detects for this repo, run with
`bash -lc` as a run does, in a new virtualenv each time (`uv venv --seed`, `UV_SYSTEM_PYTHON`
unset), with `UV_CACHE_DIR` and `PIP_CACHE_DIR` pointing at an empty directory; then that cache
frozen, packed and unpacked into another empty directory with `depcache.freeze`, `pack` and
`unpack`, and the commands run again in another new virtualenv against it. Two things are not in
them. The virtualenv starts with nothing installed, while the image's own Python, where a real run
installs, already has the packages the agent itself needs, so a real run downloads less and both
install times are upper bounds. And the transfer of the archive from S3 could not be measured
from inside the sandbox, which may not read the bucket: it runs beside the clone, and what is left
of it afterwards is the `wait_seconds` of a real run's `setup` entry.

## 20. Things that are easy to get wrong

- **A form field named `id` shadows `form.id`.** The Configuration form has one, so its submit
  handler matches the form with a selector, not by `e.target.id`.
- **A "passed" baseline is not the same as "nothing excused".** Checks already failing are excused
  but reported as already failing, everywhere: history, the checks view, the pull request body.
- **The tracker is not the source of truth.** Labels are written best effort. Read the item.
- **Don't list right after you label.** A tracker's list of labelled issues lags behind the write.
  Code that has just labelled an issue reads that issue and queues it (`sync.queue_issue`).
- **Sync never moves an item an agent holds.** To take work away from a running agent, revoke the
  lock (`sync.stop`); don't write the status.
- **A desktop method that only reads is not `@_locked`.** That lock is for actions and is held
  through their tracker and GitHub requests, so a read that takes it shows "Loading" until the
  slowest action is done. The other lock, `_factory_state_lock`, guards the caches and the `config`
  values and is never held while a request is out: read under it, let go, ask, then take it again
  to store the answer, having checked that the answer is still wanted (section 16). Don't read or
  write `FactoryApi._factory_*` or `config.BUCKET_NAME` outside it.
- **Change the config, then `store.reset()`.** The other way round, a thread can build its new
  table handle from the old values in between and keep it.
- **Don't print an item's `phase` next to its status.** It is the last thing a sandbox wrote, true
  only while an agent holds the item. Describe an item with `store.item_state` (section 3).
- **Never retry the call that starts a sandbox.**
- **A `DONE` blocker is not done for every dependent.** `DONE` and `merged` say a pull request
  was merged, not into which branch. Whether that finishes it for an item that waits for it
  depends on the branch the item targets: ask `store.merged_elsewhere` (or `unfinished_deps`,
  `landed_elsewhere`), and don't test `status == DONE` on a dependency yourself. For the same
  reason the dispatcher's per-tick answers are kept by (project, dependency, target branch).
- **Read an item's branch with `target.of`, never `item["target_branch"]`.** The field is absent
  on every item that targets the project's base branch, which is most of them. And after a pull
  request exists, take the base from the pull request, with `target.of` as the fallback
  (section 12).
- **GitHub does not close an issue for a merge into a non-default branch.** "Closes #N" in a pull
  request body only works for the default branch, so an item with a `target_branch` would stay
  open in the tracker after its merge. `sync.close_merged_issue` closes it; a new way of marking
  an item merged has to go through `process_event`'s `pr_closed`, or call it.
- **The item field `landed_on` is a list, the `landed_on` of a `deps_detail` row is one branch.**
  The first is the dispatcher's memo on a blocker: every other branch its work is known to have
  reached. The second is what the desktop sends for one dependency of one item: the branch the
  blocker was merged into while the item still waits for it.
- **Class names in `styles.css` are global.** Two features have collided on short names before
  (`.f-check`, `.live`). Prefix by area: `.f-run-check`, `.dr-live`.
- **Event sort keys are only second-precise.** Two events in the same second can come back in
  either order; compare `at`, and don't rely on position.
- **The sandbox can write artifacts but not read them.** Anything a later sandbox needs to read
  goes in the table, which is why the baseline cache lives there and not in S3. There are two
  exceptions, both too big for the table, and both reach the next sandbox as short-lived signed
  links from the dispatcher, never through the sandbox's own role: a failed attempt's work
  (section 15), and the dependency cache's archives under `deps/`. The Lambda role may read
  exactly those names (`tests/test_deploy_permissions.py` holds both policies to this). A test
  with a fake bucket won't notice a read the role doesn't allow. One known limit: all projects'
  sandboxes share one IAM role, so any of them can write under any project's `deps/` prefix, as
  any of them can already read and write any project's rows in the item table. The cache is no
  more isolated between projects than the table is. What the write-only role does keep is that
  no sandbox can read another project's packages from the bucket.
- **The dependency cache key is computed from the checkout, never taken from the payload.** The
  payload's `deps_cache.key` is what the project last saved, for the base branch as it was then.
  This run may be on a newer base, another image, or a rework branch with its own lockfile. Use
  the archive only when `depcache.plan` on the checkout gives the same key (section 10).
- **Never wait for the cache download on a mismatch, and never wait for the upload anywhere.**
  `Download.discard()` returns at once and the thread stops by itself; joining it would make a
  run with the wrong cache slower than a run with none. The save's thread is a daemon and is not
  joined when the run ends. The only waits are for a download whose key matches, with a limit,
  and for the frozen copy.
- **The frozen copy is what makes the background save safe.** The archive is packed while the
  agent is already installing packages and build tools are writing into `node_modules`. Packing
  the working directories instead of the hard-link copy made right after the installs would
  save whatever they held minutes later, under a key that says it is the lockfile's install.
- **A test with a fake bucket will not notice a read the sandbox role does not allow.** moto
  lets every client read everything. The sandbox may only write under `deps/`; the archive
  reaches the next sandbox through the dispatcher's signed link and no other way. The run tests
  record every S3 call the sandbox's code makes and assert there is nothing but writes, and
  `tests/test_deploy_permissions.py` holds the policies themselves.
- **A model that is working can send nothing for minutes.** Thinking is hidden by default and tool
  input is delivered whole. Don't tune a timeout around that; ask the model for a live stream
  (section 9). Three identical failures in three sandboxes are the signature of a task that hits the
  same wall every time: a timeout counts as infrastructure trouble, so it is retried.
- **Don't trust a cached failure.** Anything that excuses the agent has to be confirmed in the
  sandbox that relies on it.
