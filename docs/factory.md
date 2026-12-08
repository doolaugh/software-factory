# The software factory

The factory turns AWS Software Factory from "one person steering one agent" into a
team of agents working a shared backlog on their own. You label an issue in
your tracker; an agent claims it, gathers the relevant code, writes the
change, proves it against the repo's compiler, linter and tests, has it
reviewed, and opens a pull request. Many agents do this at once without
stepping on each other.

![Architecture](factory-architecture.svg)

Everything runs in your AWS account: sandboxes on Bedrock AgentCore Runtime,
models on Bedrock, state in DynamoDB, orchestration on Lambda, EventBridge,
SQS and API Gateway.

## What happens to an issue

1. **Intake.** Someone adds the `factory` label to an issue. The tracker's
   webhook (or the one-minute poll) records it as a `READY` work item in
   DynamoDB.
2. **Claim.** The dispatcher takes a free agent slot for the project and
   locks the item (see [the lock](#the-lock)). Only then does it start a
   sandbox.
3. **Context.** In the sandbox, the harness reads the issue and builds a
   context pack before the model sees anything: the best-matching files with
   their functions and classes, the import graph around them (what they
   import, what imports them, their tests), HTTP routes and API schema
   files, declared dependencies, and excerpts.
4. **Code.** The agent works the issue. It can ask for more context
   (`get_code_context`) and run the gate itself (`run_checks`). When it
   ends on a passing `run_checks` and changes no file afterwards
   (committing is not a change; starting to track a new file with
   `git add` is), the gate in step 5 uses those results
   instead of running the same checks on the same files again. The item's
   history and the pull request say so.
5. **Verify and self-correct.** The harness, not the model, runs the repo's
   checks. For each failing check it captures stdout and stderr separately
   and sends them straight back to the agent as its next message. This
   repeats until everything passes or the fix rounds run out (5 by default).
6. **Review.** A second agent with a fresh context reviews the diff against
   the issue. It reads the diff while step 5's checks run, not after them.
   Blocking findings go back to the coding agent, then step 5 runs again.
   If the checks fail, the findings go back with the failures in one
   message, and the fixed code is reviewed again before anything is
   published.
7. **Publish.** Only now does anything leave the sandbox: the harness
   re-checks the lock, pushes the branch and opens the pull request, with
   the verification results in its description. The item becomes
   `IN_REVIEW` and the lock is released.
8. **After the PR.** A merge marks the item `DONE` and unblocks whatever
   depended on it. A "changes requested" review, a failed CI run, or a
   `/factory fix <instructions>` comment sends it back to an agent, which
   continues on the same branch.

If the checks never pass, nothing is pushed. The item becomes `FAILED`, the
issue gets a comment with the failing output, and the work is kept as a
patch in the artifacts bucket.

All of this happens against the project's base branch: the agent starts from
it and the pull request goes into it. An issue that also carries a
`base:<branch>` label is worked against that branch instead; see
[Working on a branch other than the base branch](#working-on-a-branch-other-than-the-base-branch).

## PRDs become sub-tasks

Label an issue `factory` and `prd` (or run `cloudagent factory plan
<project> <issue>`). A planning agent reads the PRD and the repo, then
submits a task list: each task has a title, a description that stands on its
own, acceptance criteria, likely files, and the tasks it depends on. The
plan is rejected and sent back if it has cycles, unknown dependencies, or
missing fields.

Each task becomes an issue in your tracker, linked there to the tasks it
depends on, and the dispatcher holds a task until everything it depends on
has merged.
Independent tasks run in parallel.

A PRD that carries a `base:<branch>` label files every sub-task with the same
label, so the whole plan is worked against that branch; see
[Working on a branch other than the base branch](#working-on-a-branch-other-than-the-base-branch).

By default the sub-tasks are created with the `factory:proposed` label and
wait for a person: edit or close any you disagree with, then comment
`/factory approve` on the PRD. Pass `--auto-approve-plans` when adding the
project to skip that step.

The PRD waits in the board's Plans column while its sub-tasks are worked.
When every one of them is finished (merged, or closed), the factory closes
the PRD's issue with a comment naming them and the PRD moves to Done. A
sub-task you never released counts once you close its issue. A plan with a
sub-task that failed, or that you took back to the backlog, stays in Plans
until that is dealt with; closing the PRD's issue yourself also moves it to
Done.

## The lock

Two agents must never work the same item. The factory's lock is a lease on
the item's DynamoDB record:

- **Claiming is one conditional write.** `claim_item` sets the owner only if
  the item is `READY` and holds no live lock. DynamoDB applies the write
  atomically, so when two dispatchers race, exactly one succeeds and the
  other is told the condition failed.
- **The lease has to be renewed.** The working sandbox renews it every 60
  seconds; it lasts 5 minutes. If the sandbox dies, the lease runs out and
  the next tick hands the item to a fresh agent (up to 3 attempts, then
  `FAILED`).
- **Stale agents are fenced off.** Every claim increments a `fence` counter.
  All of an agent's writes are conditional on it still being the owner with
  the current fence, so an agent that stalled and lost its lease can't
  overwrite its replacement, and it checks the lock before pushing.

Agent slots (the per-project concurrency limit) are leases of the same kind,
so a crashed agent's slot frees itself.

Labels on the issue (`factory:in-progress`, `factory:in-review`,
`factory:failed`) mirror the state for people watching the board. They are
not the lock.

## Setting it up

The quickest way is the desktop app: `./install.sh`, then follow its setup
wizard (AWS account, requirements, GitHub token, deploy) and connect a project
from the Factory view. A deploy started from the wizard survives quitting the
app: it carries on, and the next time the app is opened setup shows it still in
progress, or how it ended. Its log is `~/.cloudagent/deploy.log`. By hand:

```bash
./deploy/deploy.sh                       # image, runtime, the factory stack; waits for the runtime to be ready
pip install -e .

cloudagent factory project add web \
  --repo https://github.com/acme/web --webhook
```

`--webhook` creates the GitHub webhook for you (the token needs webhook
admin rights on the repo). Without a webhook the factory still polls for
labelled issues every two minutes, but it won't hear about reviews, CI
failures or merges.

Then label an issue `factory` and watch:

```bash
cloudagent factory status                # projects, agents at work
cloudagent factory items web             # every item and what it's waiting on
cloudagent factory show web 42 -v        # one item's history, check results, findings
cloudagent factory artifacts web 42 --download ./run   # transcript, context pack, diff
```

### The desktop app

Everything above is also in the desktop app (`cloudagent-desktop`, or
`./desktop/make_app.sh` to install it): switch the sidebar to **Factory**.

- **Connect a project** with the **+** beside the project list. It asks for
  the repo and tracker and can create the GitHub webhook for you. Choose
  **Create a new repo** to have the app create the repository on GitHub first
  (private by default, with a first commit). The factory's GitHub token needs
  permission to create repositories: the `repo` scope on a classic token, or
  Administration write on a fine-grained one that covers all repositories.
- **Board** shows the whole life of an issue, left to right: Backlog, Queued,
  Working, In review, Needs attention and Done. Needs attention appears
  only while it holds something (failures are also listed on Home). Backlog holds the tracker's
  open issues that haven't been handed to the agents; **Hand to agents** on
  a card queues it. Cards under Working show
  the pipeline step an agent is on, and queued cards say what they wait for.
  The row of small switches above the columns has one per column: click a
  column's name to hide it, and again to bring it back. The choice is kept
  across launches and applies to every project's board.
- **See all** at the bottom of every column opens that column as a list in
  place of the board: every item in it, one per row, in the column's order,
  with its pull request, where it stands, and when. Clicking a row opens the
  item as a card does; the back arrow beside the column's name (or the Board
  tab) returns to the board.
- **Done** keeps only the 5 most recently finished items, newest first; the
  number in its header is the total. Its **See all** lists every finished
  item of the project, newest first, merged or cancelled.
- **Backlog** shows the newest open issues the tracker lists (up to 100).
  Its **See all** reads the whole backlog from the tracker, however long, and
  each row can be handed to the agents from there.
- Clicking a card opens it beside the board: every phase, the result of each
  check, the reviewer's findings, the run's artifacts (transcript, context
  pack, check output, patch), and a chat about that item. The item's number
  at the top opens the issue in the tracker.
- **New work starts in the box above the board** (⌘N), described below. The
  tracker stays the source of truth: the app writes the issue there.
- **Home** (top of the sidebar) lists everything waiting for a person across
  all projects: diffs to approve, pull requests to review and merge, plans to
  approve, failures, and conflicts the agents couldn't resolve. The badge is
  the count. While the app is open, something new landing there also raises a
  macOS notification from the app itself: clicking it brings the window forward and opens that item (set `"ui": {"notifications": "off"}` in
  `~/.cloudagent/config.json` to turn that off).
- **Review and merge** on an item in review opens the review screen: the diff
  as GitHub has it now, the factory's check results, the reviewer agent's
  verdict, the state of the pull request's CI checks, whether it merges
  cleanly, and the screenshots the agent took. Click a screenshot to see it
  full size; the left and right arrow keys then step through the others
  (stopping at the first and the last). Click a line number to comment
  on that line. **Request changes** sends your comments (with the file, line
  and code each is about) to an agent, which reworks the branch. **Merge pull
  request** merges it (squash by default) and marks the item done. On a
  project that asks before opening pull requests the same screen has **Open
  pull request** instead.
- **While an agent is working**, the item shows a **Live** section near the
  top, newest first like the History below it: its recent
  steps (files read and written, commands, what it said), each with how long
  ago it happened, refreshed every few seconds. A line above them says whether
  the agent is working, writing its next step, or has gone quiet, with the
  number of steps and the tokens used against the budget, and warns when the
  sandbox has stopped reporting (90 seconds) or the agent has produced nothing
  for four minutes. **Send note to agent** reaches it between two tool calls, so
  it can change course without starting over; the note and its delivery are in
  the item's history. A note on a queued item is read when the agent starts.
- **Request changes**, **Retry**, **Retry with instructions**, **Try it
  locally** and **Approve plan** are buttons on the item; **Pause** and **Sync
  now** (the circular arrow) are beside the tabs. Request changes and notes
  have a **remember this** box that adds the text to the project's
  instructions.
- **The tab bar stays on one row.** When the main panel is too narrow for it
  (an item is open and its panel dragged wide, or the window is small), Pause
  shrinks to its icon first, and then the four tabs fold into one button that
  shows the current tab and opens a list of all four. ⌘1 to ⌘4 work either
  way.
- **A PRD's plan** is listed on the item in dependency order, with each
  sub-task's size and what it waits for. Untick sub-tasks to release only
  part of the plan; a task brings the tasks it depends on with it, and the
  rest stay proposed until you release them. The button reads "Releasing…"
  while the tracker is updated, and the message afterwards says how many
  sub-tasks were actually queued; one the tracker refused is named, with
  the reason, and stays proposed. Click a proposed sub-task's title to read
  it before you release it: the row opens to show the issue as it is in the
  tracker now (edits made there included), with a link to it. Opening a row
  doesn't change what is ticked. A released sub-task opens its own panel.
- **Stop agent**, on an item an agent is working on, takes the item away from
  the agent and shuts its sandbox down. Nothing it hadn't already published is
  pushed, and an open pull request is left as it is. **Remove from queue**
  does the same for an item no agent has started. Either way the issue stays
  open and returns to the backlog; **Retry** starts it again from the
  beginning (the stopped agent's unfinished work is not carried over). A stop holds even if the tracker is slow to drop the trigger
  label or refuses to: the item stays stopped, the factory retries the
  removal on each sync, and the issue's panel in the Backlog says so. Adding
  the label back yourself, or handing the issue over again, is what restarts
  it.
- **Move to backlog** (beside the item's tabs) takes an item back from the
  agents without closing anything: the issue stays open, its trigger label is
  removed, and it returns to the Backlog column, where **Hand to agents**
  queues it again.
- **When a pull request merges**, its item is done (even if it had been moved
  back to the backlog) and the factory closes the issue as completed, with a
  comment naming the pull request. GitHub only does that itself when the issue
  is in the same repository and the merge went into the default branch. If the
  close can't be made, the board still keeps the finished issue out of the
  Backlog column; reopen an issue and it is backlog again.
- **Close issue** drops the work for good: the issue is closed in the tracker
  as not planned and leaves the board, and you can choose to close its open
  pull request too (the branch is kept). On Jira this uses the workflow's own
  transition to a done status (preferring one named like "Won't do"), and
  says so if the workflow has none from the issue's current status; on Linear
  it moves the issue to the team's Canceled state.
- **Remove project** (at the bottom of the Configuration tab) stops the
  factory starting agents for the project. Nothing in the repo or the tracker
  is deleted, and the chat's conversations stay on this Mac, the current ones
  and the past ones, unless you tick **Also delete this project's chat
  conversations from this Mac** in the confirmation. The box is unticked each
  time. Ticked, the project's and its items' conversations are deleted with
  their screenshots once the project has been removed, and anything the
  assistant left running for it is stopped; if the removal fails, nothing is
  deleted. The local checkout stays either way.
- **Project instructions** (Configuration) are standing rules every agent, planner
  and reviewer on the project reads: conventions, things never to touch,
  how to test.
- **Spend**: the project header shows the tokens its agents used this
  calendar month (UTC). Set **Monthly token budget** in Configuration (under
  Checks and limits) and queued work waits once it is spent; agents
  already running finish. Tick **No limit** (the default, stored as no
  `monthly_token_budget` at all) and work never waits because of the tokens
  used; they are still counted and shown. Prompt caching is on, and tokens
  the model read from its cache count toward the month and the budget like
  any others. Enter your model's input and output prices there
  and token counts also show an estimated cost. The estimate uses the prices
  you typed, not your AWS bill, and prices every input token at the input
  price: cached tokens are billed for less, so it reads high.

### Reviewing the diff before a pull request opens

By default an agent opens the pull request itself once its checks pass. Turn
on **Ask me before opening pull requests** in a project's Configuration
(`approve_before_pr`) to add a review gate: the agent still pushes its branch,
so the work is safe on GitHub, but it stops there. The item waits under In
review with a "review the diff" chip. Open it and:

- **View diff** shows what the agent changed (also available on any item that
  has run, gate or not).
- **Try it locally** checks the branch out on your Mac through the item's chat.
- **Open pull request** opens exactly the pull request the agent prepared,
  with its description and check results.
- **Request changes** sends it back to an agent on the same branch; the gate
  holds again when that agent finishes.

### The model agents use

The default model is saved in the factory's settings record in DynamoDB
(`model_id`), and every run reads it as it starts, so changing it under
**Default model** in the app's Settings applies from the next run without a
redeploy. The app checks the model first, with two one-token calls, and
saves nothing if either fails. The first is a plain call: a model Bedrock
won't run for the account is refused, with the advice to enable access to it
in the Bedrock console. The second sends the same request with one tool
definition: a model Bedrock runs but that turns this down as invalid is
refused because it doesn't accept tool definitions, which agents work
through, and the only fix is another model. The setup wizard makes the same
two calls for its **Bedrock model access** row and before it saves a changed
model. A project's own model (Configuration tab) still wins over
the default. Deploying from setup saves the model chosen there as the
default; a runtime with no saved default, such as one deployed before this
existed, uses the `BEDROCK_MODEL_ID` it was deployed with, and its model can
only be changed by updating the deployment.

The model can be a Claude model, an OpenAI GPT model or Amazon's Ergo model,
as Bedrock serves them: any of them can be chosen as the default for agents,
for one project, and for the chat. The model pickers (setup's, **Default model** in Settings, a project's
**Model** in its Configuration tab, and the chat's) all offer the same list,
read live from Bedrock for the factory's region:

- Every Claude model from 4.5 on, most capable family first and newest first
  within a family.
- Every OpenAI GPT model that takes both text and images, newest version
  first. Text-only models are left out because agents and the chat send
  screenshots. The `gpt-oss` models are left out by name, later ones
  included: the `gpt-oss-safeguard` ones are classifiers, which label text
  rather than do an agent's work, and the others are OpenAI's open-weight
  models, not the GPT line the pickers are for. One of them can still be
  typed under **Other model id…**.
- Amazon Ergo, newest version first, as "Amazon Ergo 1.0". Bedrock lists
  Ergo differently from the others: it has inference profiles
  (`us.amazon.ergo-1.0`, `global.amazon.ergo-1.0`) and no foundation model
  entry, so the pickers list it from its active inference profiles alone.
  With no such entry Bedrock gives no name for it and does not say whether
  it takes images, so the rule that keeps text-only GPT models out is not
  applied to it: Ergo is listed without knowing whether it can read a
  screenshot. A later Ergo version is listed when Bedrock has a profile for
  it. Amazon's other models (Nova and the rest) are not listed, and can be
  typed under **Other model id…**.
- A model is listed by the id it is called with: the inference profile for
  the region's geography (`us.`, `eu.`, `apac.`), else the global one (marked
  "global routing"), else the model's own id where Bedrock runs it on demand.
  A model with none of these in the region is not listed, since there is no
  way to call it from there, and one Bedrock calls legacy is marked
  "(legacy)".
- A model has the name Bedrock gives it, with two exceptions. Bedrock writes
  some GPT names with a space ("GPT 5.4") and others with a hyphen ("GPT-6.2
  Sol"), and the pickers write them all with the hyphen, `GPT-<version>`. And
  Ergo, which Bedrock gives no name, is "Amazon Ergo" and its version.

Being listed means Bedrock offers the model in the region, not that your
account may call it. Access to a model, a GPT one or Ergo included, is
enabled in the Bedrock console; until then a call to it is refused. This
matters most for Ergo: when it was added to the pickers, Bedrock listed its
profiles as active and still refused every call to it from the account it
was checked in ("The provided model identifier is invalid"), so nothing
about how it works as an agent's model, with tools, screenshots or prompt
caching, has been tried. Setup and **Default model** in Settings make their
two calls to it as to any model, and save nothing while they are refused; a
project's **Model** and the chat's are saved without a call. So before
choosing Ergo for agents, pick it in the Assistant chat and send a message;
then, on one project, confirm that a run makes its tool calls and that a
screenshot is either read or refused with a clear message. The default stays
Claude Sonnet 5 until you choose another.

The pickers group what they list by provider, in the order the list arrives:

- The Claude models come first. Setup shows them in a group for each family
  (Claude Opus, Claude Sonnet and so on), with a note on what the family is
  good at. The chat shows them under one **Anthropic Claude** heading. A
  project's picker and Settings' show them as a plain list.
- Models from OpenAI, when the list has any, follow in one **OpenAI GPT**
  group.
- Amazon Ergo, when the list has it, follows in one **Amazon Ergo** group,
  shown the way that picker shows the OpenAI group. In setup the group is
  "Amazon Ergo · Amazon models served by Bedrock". A list with no Ergo entry
  has no such group.
- **Other model id…**, where a picker has it, is last. It takes any Bedrock
  model id or inference profile your account can call, whoever makes the
  model.

A saved model that is in the list is shown selected in its group; one that
is not is shown in the **Other model id…** box (Settings has no such box, and
lists it by its id above the others).

Setup's picker, the chat's and Settings' **Default model** are each a button
that shows the current choice and a list drawn by the app, not by macOS. Only
a project's **Model** is still the system's own menu. In setup, click the
button, or the **Default model** label above it, and the list opens:

- Top to bottom it has a heading for each Claude family with its models
  under it ("Claude Opus · Strongest reasoning" and so on), then the
  "OpenAI GPT · OpenAI models served by Bedrock" and "Amazon Ergo · Amazon
  models served by Bedrock" groups, then **Other model id…**. A heading
  cannot be chosen.
- It opens under the button when it fits there. The picker sits below the
  checks, often low in the window, so when there is less room under the
  button than the list needs and more above, it opens above the button
  instead. Either way it is never taller than the room the window has on
  that side, it stays inside the window and in front of setup, and it
  scrolls inside itself, up and down, with the wheel or the trackpad.
- It opens on the model in use, which is ticked. Click a model to choose it,
  or use the keyboard: Up and Down move through the options, Home and End go
  to the first and the last, Enter or Space chooses. Escape or a click
  anywhere else closes the list and changes nothing; setup stays open.
- Choosing a model runs the checks again with it, the call to the model
  included. Choosing the model already chosen runs nothing.
- **Other model id…** shows a **Model id** box under the picker with the
  cursor in it. Type an id and press Enter, or **Check again**, to check it.
  The box is also there when the list can't be read from Bedrock: the picker
  says so and offers only **Other model id…**.
- The step is drawn again when the checks come back. A list that is open
  then stays open, scrolled to where it was. It follows the button if the
  page is scrolled or the window resized, and closes if the button is no
  longer in the window, or when you leave the step or close setup.

**Default model** in Settings opens the same list, the same way: by a click
on the button or on its label, or with the Up or Down arrow on the button.

- Top to bottom it has what the menu had: a saved id the list does not have,
  shown by its id; the Claude models, with no heading; then the **OpenAI
  GPT** and **Amazon Ergo** groups. There is no **Other model id…** here.
- It opens under the button, or above it when there is less room under it
  than the list needs and more above. It is in front of the Settings dialog
  and not cut off by it, never taller than the room the window has on that
  side of the button, and it scrolls inside itself, up and down. It opens on
  the model in use, which is ticked, and the keys are setup's.
- Choosing a model saves it at once, after the two calls to it described
  above, and says "Agents now use <name>, from their next run". The button
  is disabled while that runs. If the model is refused the message says why
  and the button shows the saved model again. Choosing the model already
  chosen saves nothing.
- Escape or a click anywhere else closes the list and changes nothing, and
  Settings stays open. That includes a click on the dimmed area around the
  dialog: the first closes the list, the next closes Settings. Closing
  Settings any other way (**Cancel**, **Save**, **Setup**) closes the list
  with it.
- The list follows the button if Settings is scrolled or the window resized,
  and closes once the button is scrolled out of view.
- The button is disabled, and opens nothing, in three cases: while the list
  is being read ("Loading…"), when it can't be read ("Unavailable", with the
  reason under it), and on a deployment made before the model could be
  changed here, where it shows the model in use and the note under it says
  to update the deployment once.

### More than one GitHub account

The factory can hold a token for each GitHub account you work in. Setup's
GitHub step lists them, labeled by whose they are, and takes more: each token
is checked with GitHub and stored in Secrets Manager as
`cloudagent/github-token/<login>`, a name the roles the deploy created can
already read. One account is the **default**: its token is also kept in
`cloudagent/github-token`, and new projects use it. The first token added is
the default; **Make default** on another account changes it for new projects
only, since projects that were on the old default are kept on it.

A project can use any of the accounts: in the connect dialog or the project's
Configuration tab, choose it under **GitHub account** (or **Add another GitHub
account…** to paste a token there). The project records it as
`github_secret_id`, and everything done for that project uses it: syncing
issues, the agents' clone and push, pull requests, merges and the webhook.
The app's Settings lists the accounts too; one that isn't the default and
that no project uses can be removed, which deletes its token from AWS.

### Merge conflicts between agents

Agents working in parallel each branch from the base branch as it was when
they started, so the second pull request to touch the same lines stops merging
cleanly when the first one merges. Each sync asks GitHub whether every open
factory pull request still merges. When one doesn't, the item is flagged
"merge conflict" and, with **Resolve merge conflicts automatically** on
(`resolve_conflicts`, the default), sent back to an agent that merges the base
branch into the pull request's branch, resolves the conflicts so both changes
survive, and re-runs the checks before pushing. This counts as a rework round.
An agent is asked once per state of the two branches; if the pull request
still conflicts, or the rework limit is reached, the flag stays for a person
to resolve (the item's chat can do it on your Mac). Work waiting at the review
gate has no pull request yet, so it is checked once its pull request is open.

**Merge all.** When two or more items in review have open pull requests, the
board's In review column offers **Merge all**. It puts them in a merge queue
and squash-merges them one after another, oldest pull request first. One that
conflicts with what merged before it goes back to an agent as above (whatever
`resolve_conflicts` is set to) and stays queued; it merges on its own once the
agent's fix is back in review. The queue is worked each time a project syncs
and, while the board is open, every few seconds from the app. An item leaves
the queue and waits for you when GitHub refuses the merge (a required check or
review, say), when an agent comes back without resolving the conflict, or when
the rework limit is reached. **Stop merging** empties the queue.

**Merging automatically.** Turn on **Merge pull requests automatically** in a
project's Configuration (`auto_merge`, off by default; `--auto-merge` when
adding a project from the CLI) and you don't have to merge at all: each sync
puts a finished pull request in the same merge queue once it is open, merges
cleanly, and the repository's own CI has finished without a failure (a
repository with no CI counts as passed). This is what lets a chain of issues,
each linked in the tracker as waiting for the one before it, run from the
first to the last without you. The
factory's checks and its reviewer have still run before the pull request
opened, but nobody has read the diff, so use it where that is acceptable.
What it leaves for a person:

- a pull request GitHub refuses to merge (a required review, or squash merges
  not allowed). It leaves the queue and isn't queued again until an agent
  pushes to its branch;
- a pull request with failing CI, which goes back to an agent as usual and is
  considered again when the fix is in review;
- a conflicted one while **Resolve merge conflicts automatically** is off;
- an item with linked pull requests in other repositories, which are merged
  together by hand;
- work waiting at the review gate (**Ask me before opening pull requests**):
  it is merged automatically only after you open its pull request.

**Stop merging** takes automatically queued items out of the queue too.

With a webhook on the repository, the merge happens within seconds of the pull
request opening (or of its CI passing), and the work that depends on it starts
right after. Without one, it happens on the next sync, a couple of minutes
later at most.

To avoid conflicts in the first place, make one issue wait for the other, in
the tracker: the factory reads the tracker's dependency links and nothing
else. The waiting issue starts once the one it is linked to has merged, or,
when that is an issue the factory isn't working on, once it is closed. It can
be an issue in another repository, Jira project or Linear team. A link added
or removed takes effect on the next sync, for an issue no agent has started.

A line in the description no longer does anything, on any tracker. When
filing an issue from the app, set the dependency with the form's
**Depends on** field (see
[Describing work in your own words](#describing-work-in-your-own-words)),
which sets the tracker's link. On an issue that already exists, set it with
the tracker's own control: on GitHub, **Mark as blocked by**
under an issue's Relationships; in Jira, a link of the 'is blocked by' kind;
in Linear, the **Blocked by** relation. Issues that were waiting because of
such a line when this changed were linked in the tracker once, the first time
their project was synced, so they go on waiting.

### Working on a branch other than the base branch

Every project has one base branch (`base_branch`), and by default all work
starts from it and is merged into it. To keep a piece of work away from it,
an experiment say, put the label `base:<branch>` on the issue, next to the
`factory` label: `base:try-x` for the branch `try-x`. The factory then works
that issue against `try-x`:

- the agent starts from `try-x`, not from the base branch;
- the pull request is opened against `try-x`. Whoever merges it (you, **Merge
  all**, or the factory with `auto_merge` on) merges it into `try-x`, never
  into the base branch;
- when the pull request is merged, the item is done and the factory closes
  the issue itself. GitHub only closes an issue for a merge into the
  repository's default branch;
- a merge conflict is a conflict with `try-x`, and the agent that resolves it
  merges `try-x` in.

The item's card shows the branch as a chip (`→ try-x`), and its panel lists it
as **Target branch**.

**No label, nothing changes.** An issue without a `base:` label targets the
project's base branch, exactly as before. So does one whose label names the
base branch itself.

**Any tracker.** It is an ordinary label, read the same way from GitHub, Jira
and Linear. It has to start with `base:`, in lower case, and what follows is
the branch name.

**A branch that doesn't exist yet** is created for you. The first agent to
need it creates it on GitHub from the project's base branch as that is at the
time, and the item's history says so:

```
created branch `try-x` from `main`: it did not exist
```

If the branch can't be created (the factory's token may not push it, say),
the attempt fails and the item says why.

**Dependencies across branches.** An issue still waits for the issues it is
linked to in the tracker. What changes is when a blocker counts as finished:
when its merged work is on the branch the waiting issue targets.

- Two issues that target the same branch wait for each other as they always
  did.
- A blocker merged into another branch is not enough. An issue for the base
  branch that waits for one merged into `try-x` stays queued, and its card
  names the branch the blocker landed on:
  `waiting on #12 (merged into try-x)`. Its panel says what it takes ("this
  starts only once try-x has been merged into main"), and the blocker's row
  under **Depends on** reads "merged into try-x". It works the same the other
  way round: an issue for `try-x` waits for a blocker merged into the base
  branch until the base branch has been merged into `try-x`.
- The factory looks on GitHub for the blocker's work on each pass over the
  queue, so the waiting issue starts a minute or two after the work arrives.
- A blocker that was not merged (its issue was closed by hand, or it is a
  finished PRD), and one the factory isn't working on, count as finished as
  before, whatever the branches.

**PRDs.** A PRD with a `base:<branch>` label is planned from that branch, and
each sub-task is filed with the same label, so the sub-tasks' pull requests
all go into it. A sub-task's label is its own from then on: you can change it
in the tracker before work on that sub-task starts.

**A label the factory can't follow** keeps the item from starting. That is an
issue with two different `base:` labels, or one whose label doesn't name a
valid git branch (a space in it, for example). The item stays queued and is
not failed. Its card shows a **bad target label** chip, and the chip's
tooltip and the item's panel say why: "It has two target labels (base:try-x,
base:try-y). Keep one." Fix the label in the tracker and the next sync
releases it.

**Changing the label after work has started does not move the work.** Until
then the item follows the label: change or remove it, and the next sync
changes the item's target. Work has started once an agent has picked the item
up, or the item has a branch or a pull request (open, or waiting for you at
the review gate). From then on the target stays what it was, through reworks
too. An attempt that failed with nothing pushed has not started anything, so
a retry of it follows the label again.

**Filing an issue for a branch.** The new-issue form has an optional **Target
branch** field under **Depends on**. Leave it empty to work against the base
branch, whose name it shows; type a branch name and the issue is filed with
the `base:<branch>` label already on it. A name that isn't a valid branch name
is refused and nothing is filed. The Assistant can do the same: when you ask
it to file work for a branch, its `create_issue` tool passes the branch as
`target_branch`, and the card you confirm shows the target branch above the
description. On an issue that already exists, add the label in the tracker.

**Promotion is done by hand.** The factory never merges the experiment branch
into the base branch. When the experiment is good, do it on GitHub: open a
pull request from `try-x` into the base branch and merge it, with any merge
method, or merge it yourself and push. Issues for the base branch that were
waiting for work on `try-x` start once the factory sees it there. It
recognises a base branch that contains the blocker's merge commit, and a pull
request from `try-x` into the base branch that was merged after the blocker's
own. It cannot recognise a squash or a rebase made outside a pull request;
remove the dependency link in the tracker to release an issue that waits on
one.

The dependency cache is not saved by runs for another branch; see
[Caching dependencies between runs](#caching-dependencies-between-runs).

### A task too big for its budget

Each attempt has a token budget (`max_tokens`). Every token the model reads
or writes counts toward it, including the ones served from the prompt cache.
A task that needs more than that doesn't have to end as a failure:

- **The agent is told before the budget runs out**, while there is enough
  left to finish cleanly. It stops adding to the change, gets what works
  passing, and that goes out as a pull request that says it covers part of
  the issue.
- **The rest becomes a follow-up issue**, written by the agent: a task if
  what remains is modest, a PRD if it is more, which a planning agent then
  breaks into sub-tasks. The follow-up is linked to the original issue in
  your tracker as waiting for it, so it starts only after that pull request
  is merged. Whether it starts by itself follows **Start planned sub-tasks
  automatically** in the project's configuration; otherwise it waits in the
  backlog for you. If the link can't be set, the follow-up is still filed
  but is not handed to the agents: the item's history says why, and it
  waits until you link it to the original issue and add the label.
- **If nothing could be landed**, the item fails as before, and its
  unfinished work is kept.

**Retry continues, it doesn't start over.** While an agent works on an
issue, its changes and a short progress note it keeps are saved every few
minutes. When an attempt fails, for any reason, the next one starts from
those changes and that note, and is told why the last attempt stopped.
**Retry with instructions** does the same, with your instructions on top.
Stopping an agent or removing an item from the queue discards the saved
work: the next run of that issue starts clean.

### Projects that span several repositories

A project has one repository that agents change. List the others it works
with (the API a client calls, a shared schema, a design-token package) under
**Related repositories** in the project's Configuration, and agents get them as
read-only context:

- The picker offers the repositories the factory's GitHub token can read, and
  **Suggested** shows the ones the project's own files refer to
  (`.gitmodules`, `package.json`, `requirements.txt`, `pyproject.toml`,
  `go.mod`, `Cargo.toml`, docker-compose files, the README). Nothing is added
  until you add it. Up to eight.
- Each one takes a short note ("the REST API this app calls"); it starts as
  the repository's GitHub description. The note tells the agent when to look
  there.
- In the sandbox each is a shallow clone of its default branch at
  `../related/<name>/`, with read-only files and no credentials. The agent is
  told what each one is and shown its top level and the start of its README,
  and reads further with its normal file tools. Nothing in a related
  repository is ever pushed.
- An issue that needs a change in a read-only related repository still needs
  its own issue in that repository's project; the agent does its side and
  says what is needed on the other.

Tick **Agents may change it** on a related repository and one issue can change
both. The factory's token needs push access to it (checked when you save).

- The agent commits in `../related/<name>/` as well as in the main checkout.
  Work is held back until both are committed.
- The factory pushes a branch with the same name to the related repository
  and opens a pull request there, and each pull request links to the other.
  With "Ask me before opening pull requests" on, the branches are pushed and
  both pull requests open when you approve.
- Limits of this first version: the project's checks run on the main
  repository only; the app's review screen shows the main repository's diff
  and links to the other pull request; **Merge pull request** merges the main
  one, and you merge the linked one on GitHub; conflicts and CI failures on
  the linked pull request are not sent back to agents automatically.
- A change that belongs entirely to the other repository is refused: file it
  in that repository's own project.

### Describing work in your own words

The box above a project's board takes a plain description ("let me pause the
game with P"). The assistant model turns it into an issue draft, with a title,
a description with acceptance criteria, and a choice of task or PRD, and
shows it for you to check. The draft can also propose dependencies: open
issues of the project that the new one should wait for. They are already
chosen in the form's **Depends on** field (described below), where you can
keep, change or remove them before filing. Nothing is filed until you press
**Hand to agents**; turn "Hand to agents now" off to save it to the Backlog column
instead. If the model can't be reached the form opens with your words as the
description, and **Write it myself** opens the same form without a draft. The Assistant chat can file issues the same way, and always asks
before it does.
Drafting works on whichever model the Assistant uses (see "Asking about the
code"), an OpenAI GPT model that Bedrock serves included, and the draft you
get has the same parts. The app asks the model to answer in a fixed form (a
forced tool call). A model that refuses that, of any provider, is asked a
second time in plain words to answer in that form, and for the rest of the
app session only that way; the first draft on such a model takes one more
request, and nothing else differs. If the second request fails as well, the
form opens with your words as the description, as it does when the model
can't be reached.
Under its description the form has a **Depends on** field, on a tracker whose
dependency links the factory can set (GitHub, Jira, Linear). Type a number or
part of a title to choose the issues the new one waits for, among the
project's open issues on the board and in the Backlog; each one chosen is
shown as a chip that can be removed. They are set as dependency links in the
tracker when the issue is filed, and the description is filed as written. If
a link can't be set, the issue is still filed but it is not handed to the
agents, and the app says which one failed and why. To change the dependencies
of an issue that is already filed, use the tracker.

### Asking about the code

The **Assistant** tab in a project is a chat with a Bedrock model in your own
AWS account. The model defaults to the one the agents use; change it with the
**Model** picker at the top of the chat. It lists the same models as a
project's Configuration tab: every Claude model from 4.5 on that Bedrock
offers in the factory's region, newest first within each family, then
the OpenAI GPT models that take text and images, newest first, and then
Amazon Ergo (what is left out, and why, is under
[The model agents use](#the-model-agents-use)). So a GPT model or Ergo can be
chosen for the chat as well, once access to it is enabled in the Bedrock
console. Ergo is listed from its inference profiles: Bedrock does not say
whether it takes images, and being listed does not mean your account can
call it. The chat is the place to find out: when Bedrock won't run the
chosen model, the first message is answered with an error that says so. The
choice is saved as `assistant_model_id` in
`~/.cloudagent/config.json` and applies from the next message.

The picker is a button that shows the current choice. Click it and a list
opens under it, top to bottom:

- **Default model**, with the name of the model the agents use.
- An **Anthropic Claude** heading, then the Claude models.
- An **OpenAI GPT** heading, then the OpenAI models.
- An **Amazon Ergo** heading, then the Ergo models.
- **Other model id…**.

The headings look the same and every model sits at the same indent. A
provider with no models in the list has no heading. The list is drawn by the
app, not by macOS: it is never taller than the room the window has below the
button, and it scrolls inside itself, up and down, with the wheel or the
trackpad. It opens on the model in use, which is ticked. Click a model to
choose it, or use the keyboard: Up and Down move through the options, Home
and End go to the first and the last, Enter or Space chooses. Escape or a
click anywhere else closes the list and changes nothing.

- **Default model** follows the agents' model again (it clears
  `assistant_model_id`).
- **Other model id…** opens a box next to the picker for any Bedrock model id
  or inference profile your account can call, such as an older model or a
  global profile. What you type is saved when you leave the box. A saved model
  that is not in the list is shown there.
- If the list can't be read from Bedrock, the picker says so and still shows
  the model in use and **Other model id…**, so an id can be typed.

The chat in an item's drawer uses the same model and has no picker of its own.

The chat and the issue drafts are not tied to Claude. They also work on an
OpenAI GPT model that Bedrock serves, such as `us.openai.gpt-6.2-sol`: type
its id under **Other model id…**. The tools, the approvals, Stop, screenshots
and the issue drafts work the same way. What differs:

- **Prompt caching.** The chat marks its requests so that Bedrock can read
  the unchanged part from its cache. A model that refuses those marks (the GPT
  model above does) is asked again without them, before anything is shown,
  and is not sent them again until the app restarts. You may notice a slightly
  slower first answer; no error reaches the chat. Whether such a model's
  input is cached is then up to Bedrock and the model.
- **Reasoning.** Some models send their reasoning along with the answer. The
  chat shows and keeps what the model says and does, not its reasoning.
- **Screenshots** are sent to any model. One that takes no images refuses the
  message; the chat says so and leaves the screenshots out of the
  conversation so that your next message goes through. Whether Amazon Ergo
  takes them is not known: Bedrock does not say, and it could not be tried.
- **Drafting issues** is described under "Describing work in your own words".

Code is changed in one place only: by an agent in a cloud sandbox, where the
project's checks and the reviewer agent run before anything is published. The
assistant never edits, commits or pushes. When you ask it for a change it
works out what should change and hands it over, after you confirm:

- for an item in review or failed, an agent reworks the same branch and
  updates the pull request (the same thing **Request changes** does);
- for an item an agent is working on, or one that is queued, it reaches that
  agent as a note;
- for anything else it files a new issue. The confirmation offers **File and
  hand to agents**, which starts work on it right away, or **File to backlog
  only**, which just creates it for you to hand over later from the board.

Ask it to drop an item ("close the search one, we're not doing it") and it
does what **Close issue** in the item's panel does, after you confirm. The
confirmation names the issue by number and title, so you can see it picked
the right one. For an item with a pull request it offers **Close issue and
pull request #N** or **Close issue only**; otherwise **Close issue**. **Keep
it** closes nothing. The issue is closed in the tracker as not planned and
leaves the board; you can reopen it there, and the pull request on GitHub.
It is refused while an agent is working on the item: pause the project or
stop the agent first.

For looking and trying things out it has tools that run on your Mac:

- it reads the project's board, so "the Tetris pull request" resolves to a branch and PR number;
- it clones the repo into `~/.cloudagent/workspaces/<project>` with the project's GitHub token (used for the clone and fetch only, never written into the checkout) and switches to a branch or a pull request;
- it lists, reads and searches the checked-out code;
- it runs shell commands in the checkout, including long-running ones such as a dev server, and opens `localhost` URLs in your browser;
- it checks a page served from your Mac in a hidden browser: it loads a `localhost` URL in the Chrome, Edge, Chromium or Brave you already have, runs a script it wrote (click this, type that, read the page) and gets back what the script returned, the console, uncaught errors, failed requests and every navigation. That is how it reproduces a bug that only exists in a running page, such as a button whose click never reaches the code behind it. It asks first and shows you the script; only `localhost` pages can be loaded;
- it reads the project's settings as the factory has them stored, with the time they were last saved, without asking. "Did my change save?" is answered from the table, not from the code.

When you report a bug it is told to check what is stored and reproduce the
problem where you saw it (in the page, for a page) before it reads much code
or files anything. When it needs an answer from you to know what to look at or
do, it is told to ask and wait: the question ends its reply, with no steps
after it. When the work can go on without the answer, it says what it assumed
and puts any open question at the end of its final reply.

A message can carry screenshots, so you can ask about what you see ("what is
wrong with this column?"): paste one into the message box, drop it there, or
pick a file with the picture button. The model gets them as images along with
your text, and the newest 20 stay part of the conversation. Up to 4 per message, as
PNG, JPEG, GIF or WebP; anything larger than Bedrock takes (3.75 MB) is scaled
down first. The model has to be one that accepts images.

Every work item also has its own chat: open the item and choose **Chat**. It
is a separate conversation that already knows the issue, its branch and its
pull request, so "run it", "what changed?" or "have an agent fix the failing
test" need no further explanation. While an agent is working on the item, the
chat shows what it is doing. Sending work to an agent, filing issues and
closing an issue each ask first, every time.

Every command and every page check waits for you: **Run**, **Run everything in this chat**, or
**Don't run**. The file tools only read, and cannot leave the checkout. "Try it locally" on an
item with a pull request opens the chat with that request filled in. **New
chat** starts an empty conversation, saves the one so far to the history and
stops anything left running; processes are also stopped when the app quits. A
conversation in which you sent nothing is not saved. Conversations are kept in
`~/.cloudagent/assistant/<project>.json` (the project's) and
`~/.cloudagent/assistant/<project>/items/` (one per item), each with its
screenshots in a `.images` folder beside it. The ones a new chat put away are
in `~/.cloudagent/assistant/<project>/history/project/` (the project's) and
`~/.cloudagent/assistant/<project>/history/items/<item>/` (an item's), one
`<id>.json` each with its screenshots in `<id>.images` beside it. They stay on
this Mac: none of it is uploaded, and the assistant is not sent a conversation
that was put away. All of a project's
chats share one checkout, so let one finish before starting another that
switches branches.

**History**, at the top of the chat beside **New chat**, lists the
conversations that were put away. It is the word in a wide
panel and a clock icon in a narrow one and in an item's chat. The list takes
the place of the conversation and the box you type in, and shows for each past
conversation its title (the start of your first message), the date it was last
active (with the time when that is today) and how many messages it has, the one
that was active most recently first. The back arrow before the view's title
(the one a column's **See all** list has), the History button again or Escape
returns to the current conversation, with whatever you had typed still in the
box. **New chat** from the list starts the new conversation and shows it, in
place of the list. An item's chat has its own history: History there lists that
item's past conversations only, and the project's chat lists the project's.
Past conversations are kept on this Mac only and are never uploaded.

The search box at the top of the History view, which has the caret when the
view opens, finds a past conversation by what was said in it. Type a word or
several: a moment after you stop typing, the list shows only the conversations
that have every one of them, in their title or in what you and the assistant
wrote. Command output, what the assistant read from files and pages, and
screenshots are not searched. Upper and lower case make no difference, and a
word is also found inside a longer one ("cach" finds "cached"). Each result
shows its title, the date it was last active, how many messages it has and,
under them, a short excerpt of what was said around the first match (the start
of the conversation when only the title matches). When no conversation has
every word the view says **No past conversation matches** and what you typed.
Empty the box and the whole list is back. A result is reopened, renamed and
deleted like any other row. In an item's chat the search covers that item's
past conversations only. In the Assistant tab it covers the project's and, with
them, those of every work item of the project, so something you discussed on
an item is found from there too. A result from an item's chat carries a small
label naming the item, such as **Item #12**; the list itself, with the box
empty, never shows an item's conversations. The search runs on this Mac, over
the conversations kept there: what you type in the box is not sent anywhere.

Click a past conversation to reopen it. The conversation you were in is saved
to the history first, as **New chat** saves it (anything the assistant left
running is stopped), so nothing is lost and nothing is asked. The reopened
conversation is then shown in full, with its screenshots, and the next message
you send continues it. What you had typed and not yet sent, and screenshots
you had attached, stay in the box: they belong to the chat, not to a
conversation. A conversation cannot be reopened while the assistant is
answering or a command is waiting for your OK: the rows are then greyed out
and a line above them says why. Go back to the chat, stop the assistant or
answer the request, and the rows can be used again as soon as it has finished.

A result labelled with an item is that item's conversation, and it opens in
that item's chat, never in the project's. Click it and it becomes the item's
current conversation (the one the item's chat had is saved to the item's
history first), and the app goes to the board and opens the item's panel on
its **Chat** tab, where it is shown. The project's own conversation and
history are left as they are. If that item's chat is answering or waiting for
your OK, the conversation is not opened and a message says why. If the item is
no longer in the factory, there is no chat to open it in: a message says the
item is no longer on the board, and the conversation stays in the history.
Renaming or deleting such a result from the Assistant tab renames or deletes
it in the item's history.

Beside each past conversation are two small buttons. **Rename** (the pencil)
turns its title into a text box holding the title: Enter, or clicking anywhere
else, saves what you typed, and Escape puts the old title back. A title can be
up to 120 characters; an empty one, or the one it already had, changes nothing.
A renamed conversation keeps its place in the list. **Delete** (the ×) asks
first, naming the conversation, and then takes it out of the list. **Clear
history**, at the top of the view across from the back arrow, deletes every past
conversation of that chat at once: the project's from the project's chat, that
item's from an item's chat. It tells you how many that is and asks before it
does anything; with no past conversations it is greyed out. A search does not
narrow it: with only some conversations shown it still counts, and deletes,
all of that chat's. Nor does a search widen it: the items' conversations that
a search in the Assistant tab shows are not counted and not deleted, and an
item's history is cleared from that item's chat. Deleting, one
conversation or all of them, removes the conversation and its screenshots from
this Mac for good: there is no undo, and nothing they can be brought back
from. The conversation you are in is never one of them, and renaming, deleting
and clearing all work while the assistant is answering.

A **side chat** is a second chat opened from the conversation you are in, for
a follow-up you don't want to put into it: "what does that word mean?" while
the assistant is in the middle of a long answer, or a question about something
it said earlier. You open one by highlighting text in the conversation (part
of an answer, of your own message, or of a step's output once its row is
open): a small **Side chat** button appears by the selection, and pressing it
opens the side chat with that text quoted under its header. That button is
the only way to open one; there is none in the message box. The side chat is
given the conversation as it stands when you ask (what you and the assistant
said, the steps it took and, if it is still answering, the answer so far), so
"this" and "that" mean what they mean there. It has a transcript of its own:
what you ask and what it answers stay in the side chat, and the main
conversation gets no turn, no note and no token count from it. The main chat is
not stopped or held up either. An answer it is giving goes on arriving while
the side chat is open, and the side chat's header says so: that the main chat
is still answering, that it has finished, or that it is waiting for your OK,
which you give in the main chat. A side chat only reads: the board, the
checked-out code and the project's settings. It cannot run a command, switch
the checkout, file an issue or send anything to an agent, and says so if you
ask; those belong in the main chat. **Back to main chat** closes it and shows
the same conversation again, as it is by then, with whatever you had typed
still in the box. Closing a side chat ends it: its answer is stopped if one is
arriving, and what was said in it is not kept, on this Mac or in the History.
The next one starts empty. So do **History**, **New chat**, and leaving the
chat. A conversation has one side chat at a time, the project's chat and each
item's chat have their own, and a conversation in which nothing has been said
yet has nothing to open one on.

A side chat is always about the passage you highlighted. "This" and "it"
mean the quoted text first, and the assistant still has the whole
conversation to place it in. A long passage is shown a few lines tall and
scrolls; one over 8,000 characters is cut there and ends with a line that
says so, and that is what the assistant is given too. The passage is taken as
you highlight it, so it is not lost if the conversation is redrawn while an
answer is arriving. The quote stays for as long as that side chat is open,
and goes with it: back in the main chat nothing is highlighted, and the next
side chat is opened by highlighting something again. With nothing
highlighted, or only spaces, there is no button and nothing in the chat opens
a side chat. Text selected in the message box, in a side chat or in the History
view offers nothing.

**Turn conversation into issues**, above the message box on the right, reads
the conversation and drafts the issues it adds up to: one per change that can
ship as its own pull request, leaving out ideas you rejected and work already on the board. Nothing is filed
until you have checked them: untick the ones you don't want, edit the rest, and
either hand them to the agents together or, with **Hand to agents now** off,
only add them to the backlog. The chat notes what was filed, so the
assistant doesn't file the same work again.

On a tracker whose dependency links the factory can set, a draft can wait for
other work: for open issues of the project, and for other drafts in the same
list. Each draft shows what it waits for as chips under its description, an
open issue by number and title and another draft by its title, and each chip
can be removed. The drafts are filed in the order that needs, a draft after
the ones it waits for, and each is linked in the tracker to the issues they
became. A dependency on a draft you unticked is dropped. If a draft can't be
filed, the ones that wait for it are not filed either and stay in the list
with the reason, so **Try the rest again** files them in order. If an issue is
filed but one of its links can't be set, it is not handed to the agents, and
the chat's note says which link is missing and why.

Past conversations are kept on this Mac until you delete them. To have old
ones removed for you, open the app's Settings and, under **Chat history**,
tick **Delete past conversations not used for** and give a number of days
(1 to 3650; 90 is offered). It is off by default, and a change is saved as
soon as you make it, without the dialog's **Save** button. The check runs
each time the app starts, not when you turn the setting on, so nothing is
deleted before the next start. It then removes, with their screenshots, the
past conversations whose last message is older than that many days. Only
past conversations are removed: the current conversation of a project or of
a work item never is, however old it is. The number is saved as
`assistant_history_days` in `~/.cloudagent/config.json`; 0, or no such key,
means off.

### From Claude Code

If you work in Claude Code, it can hand work to the factory from your own
terminal. The app's Settings shows a command under **Claude Code**; run it once:

```
claude mcp add --scope user software-factory -- /path/to/.venv/bin/python -m desktop.mcp_server
```

That registers `desktop/mcp_server.py`, a small MCP server that uses the same
AWS account, region and stack as the app. It gives Claude Code five tools:
`list_projects`, `list_items` and `get_item` to read the board, `create_issue`
to file an issue (queued for the agents or backlog only, which it asks you), and `tell_agent` to send instructions about an
existing item to its agent. `create_issue` takes `depends_on`, the ids of the
project's issues the new one must wait for: they become dependency links in
the tracker and are not written into the description. If a link can't be set,
the issue is still filed, but it is not handed to the agents, and Claude Code
is told which dependency is missing and why. There is deliberately no tool that changes a
project's code: that stays with the agents, behind the checks and the reviewer.
Claude Code asks before it calls a tool, which is the confirmation step for the
two that start agent work.

### From Codex

Codex can connect to the same MCP server. It starts `desktop/mcp_server.py` as
a subprocess and talks to it over stdio, as Claude Code does, so there is
nothing else to run or deploy. The app's Settings shows a second command under
**Codex**; run it once in Terminal, from any folder:

```
codex mcp add software-factory --env PYTHONPATH=/path/to/checkout -- /path/to/.venv/bin/python -m desktop.mcp_server
```

The command the app shows has this installation's own paths in it, quoted
where they need it, so paste it as it is.

To set the server up by hand instead, add this entry to `~/.codex/config.toml`
(create the file if it does not exist):

```toml
[mcp_servers.software-factory]
command = "/path/to/software-factory/.venv/bin/python"
args = ["-m", "desktop.mcp_server"]
cwd = "/path/to/software-factory"
```

Replace both example paths with your own, written out in full (no `~`):

- `command` is the absolute path to the Python of the environment the factory
  is installed in, the one that runs the desktop app. It is the same path as
  in the command the app's Settings shows under **Claude Code**.
- `cwd` is the directory of your checkout of this repository, the one that
  contains `desktop/`. The server is started from there, so
  `-m desktop.mcp_server` is found even if the environment does not have the
  package installed.

Codex reads `config.toml` when it starts, so a session that is already open
does not see the new entry. After running the command or saving the file, quit
Codex and start it again (in an editor extension, reload the editor window),
then open a new session.

To check the connection, ask Codex to list your factory projects, for example
"List my Software Factory projects". It should call `list_projects` and answer
with each project's name, repository and item counts. If it says it has no
such tool, or the server fails to start, check the paths in the command or the
entry and that the desktop app itself works with the same environment: the
server reads the app's settings from `~/.cloudagent/config.json`.

Codex gets the same five tools described above, with the same rules:
`create_issue` and `tell_agent` can start paid agent work, and there is no tool
that changes a project's code.

### Other trackers

The code always lives on GitHub (that's where agents push and open pull
requests), but the issues can come from elsewhere:

```bash
# Jira Cloud - secret: {"email": "bot@acme.com", "token": "<API token>"}
cloudagent factory project add web --repo https://github.com/acme/web \
  --tracker jira --jira-url https://acme.atlassian.net --jira-project ENG \
  --tracker-secret cloudagent/trackers/jira

# Linear - secret: {"token": "lin_api_..."}
cloudagent factory project add web --repo https://github.com/acme/web \
  --tracker linear --linear-team ENG --tracker-secret cloudagent/trackers/linear
```

Name tracker secrets `cloudagent/trackers/...`; that prefix is what the
factory's IAM roles are allowed to read. To add another tracker, implement
the six methods of `factory/trackers/base.py:Tracker` and register the class
in `factory/trackers/__init__.py`.

The GitHub adapter is covered by tests against recorded API shapes. The Jira
and Linear adapters follow the same interface and are tested for field
mapping, but have not been run against a live Jira or Linear workspace yet.

### Telling the factory how to check a repo

The gate's checks come from the first of these that exists:

1. the project's config: `--check lint="npm run lint" --check test="npm test" --setup "npm ci"`
2. `.cloudagent/factory.json` in the repo:
   `{"setup": ["npm ci"], "checks": [{"name": "test", "command": "npm test"}]}`
3. detection from the repo's manifests: `package.json` scripts (lint,
   typecheck, build, test), `pyproject.toml` (py_compile, ruff, mypy,
   pytest), `go.mod`, `Cargo.toml`, or `Makefile` targets.

Detection also installs what the checks need. For Python that is the
requirements files, the package itself together with its test extras
(`pip install -e '.[dev,test]'` for extras or dependency groups named `dev`,
`test`, `tests`, `testing`, `lint` or `ci`), and pytest when the repo has
tests. Setup commands given on their own, without checks, run after the
detected ones, so a project can add the one thing the sandbox is missing
without spelling out every check.

Checks are run once before the agent starts, unless an earlier run already found that they pass on
exactly this code: then the agent starts straight away, and the item's history says whose result
was reused. A remembered failure is never reused; that check is run again. One that was already failing is
reported but not held against the agent, so a broken main branch doesn't
trap every task. It is not counted as passed either: the item's history says
which checks were excused, and a pull request that got through that way shows
**Factory checks: 1 already failing before this change** when you review it.
That usually means the check cannot run in the sandbox at all, and nothing
checked the change that way. A check whose tool isn't installed in the sandbox
image (exit code 127) is skipped and called out in the pull request; add the
toolchain to the `Dockerfile` to enforce it.

Click the **Factory checks** chip in the review, or **View the output** under
the checks in an item's history, to see each check from the last run: the
command, how it ended, what it printed, and, for one that was already
failing, what it printed before the agent's change.

### Caching dependencies between runs

Installing a project's dependencies is often the slowest part of starting a
run, and most runs install exactly what the run before them did. So the
factory keeps a per-project cache of installed dependencies in S3, and a later
sandbox run restores them from it instead of installing them again.

This is one setting, `cache_dependencies`, and it is either on or off. It is
on by default. To change it, open the project's **Configuration** tab and use
the **Cache dependencies between runs** toggle.

What is cached depends on how the project's dependencies are installed:

| The project | What is cached |
| --- | --- |
| Node, installed with the detected `npm ci` or `pnpm install --frozen-lockfile` | `node_modules` |
| Python, installed with the detected `pip` / `uv pip` commands | The installer's cache of downloads and builds. The install still runs, and is served from that cache. |
| Setup commands of its own (in the project's configuration or in `.cloudagent/factory.json`) | Nothing |
| yarn, or npm without a lockfile (`npm install`) | Nothing |
| Node workspaces | Nothing |

A project that is not covered works as it always did: every run installs its
dependencies.

The first run of a project always installs normally: there is nothing to
restore yet. Once its install has succeeded, the run saves what was installed
in the background, while the agent is already working, and nothing waits for
that. The same happens again whenever the dependencies on the base branch
change (a new lockfile, say). Only a run that starts from the base branch
saves; a rework of an open pull request never does. Neither does a run for
an issue that targets another branch with a `base:<branch>` label (see
[Working on a branch other than the base branch](#working-on-a-branch-other-than-the-base-branch)):
only runs targeting the project's base branch save the cache. Such a run
still restores from the cache when its branch needs exactly the dependencies
that were saved, and installs as usual when it doesn't.

**Did a run use the cache?** Open the item and look at its **History** (or
run `cloudagent factory show <project> <item>`). Every run on a task writes
one entry there when its dependencies are in place. It starts with how long the clone
took, `cloned in 4s; `, and then says one of these:

| The entry says | What happened |
| --- | --- |
| `dependencies restored from the cache in 3s (download 5s, unpack 2s)` | The cache was used and nothing was installed (Node). |
| `dependencies restored from the cache in 3s (download 5s, unpack 2s), then installed in 4s` | The cache was used and install commands still ran: a Python project, whose install is served from the restored cache, or a repo with both Node and Python. |
| `dependencies installed in 40s (the cache was for different dependencies)` | The project has a cache, but not for what this run needs: the lockfile, the setup commands or the sandbox image changed since it was saved, or this is a rework of a branch with dependencies of its own. The run installed as usual. |
| `dependencies installed in 40s (the cache could not be used: ...)` | The cache was the right one and could not be had: the download failed, its link had expired, or the archive was damaged. The reason is given, cut short if it is long. The run installed as usual. |
| `dependencies installed in 40s` | No cache was involved: the setting is off, the project is not covered, or nothing has been saved yet. |

The download starts before the clone and runs beside it, so "restored in" is
only what the run had to wait for: the rest of the download once the clone
was done, and the unpack. That is why the download's own time, in the
brackets, can be the longer one. To see what a run saved, compare "restored
in" with "installed in" on an earlier run of the same project.

An entry that ends with `; saving them to the cache` is from a run that
installed and is keeping the result for the runs after it. If a setup command
failed, the entry says how many (`(1 of 2 commands failed)`), and nothing is
saved.

## Steering it

| From the tracker (comment) | From the CLI | Effect |
| --- | --- | --- |
| `/factory retry` | `factory retry <project> <item>` | Queue a failed or cancelled item again |
| `/factory fix <instructions>` | | Rework an open pull request |
| `/factory approve` (on a PRD) | `factory approve <project> <issue>` | Release planned sub-tasks |
| `/factory cancel` | `factory cancel <project> <item>` | Take an item back from the agents, stopping the one working on it if there is one: the issue stays open, loses the trigger label and returns to the backlog |
| | `factory pause [project]` / `resume` | Stop starting new agents; running ones finish |
| | `factory sync` | Run a scheduler tick now |

Comment commands are only accepted from the repo's owner, members and
collaborators.

## Limits and safety

Per project, all adjustable in its config (`factory/config.py:DEFAULTS`):

| Setting | Default | What it bounds |
| --- | --- | --- |
| `max_agents` | 3 | sandboxes working the project at once |
| `max_attempts` | 3 | fresh sandboxes tried before an item is `FAILED` |
| `max_fix_iterations` | 5 | check-and-fix rounds inside one sandbox |
| `max_review_rounds` | 2 | reviewer-and-fix rounds. Only a review of code whose checks passed counts: one that ran beside failing checks goes back with the failures and uses no round |
| `max_rework_rounds` | 3 | times a PR is automatically reworked after review or CI |
| `max_tokens` | 4,000,000 | model tokens per attempt, cached ones included |
| `wind_down_turns` | 30 | model calls' worth of budget kept back so a task that is too big can still land a smaller change; 0 turns this off |
| `monthly_token_budget` | no limit | model tokens per calendar month, across all of the project's agents, cached ones included |

- **Who can start an agent.** Only issues carrying the trigger label are
  picked up, and only people with triage rights can label. Treat the label
  as "I've read this and it's safe to hand to an agent": the issue text goes
  to the model, so don't label issues from strangers without reading them.
- **What leaves the sandbox.** The checkout's git remote doesn't carry the
  token in factory runs; the harness pushes after the gate. The sandbox's
  IAM role can still read the token from Secrets Manager, so the microVM and
  the token's scope remain the real boundaries, as in the interactive agent.
- **What sandboxes share.** Every project's sandbox runs with the same IAM
  role. It can only write to the artifacts bucket (run artifacts under
  `runs/`, cached dependencies under `deps/`) and cannot read or list it, so
  an agent on one project cannot fetch another project's runs or packages
  from the bucket. It can, however, write under another project's prefix,
  and read and write every project's rows in the table: the dependency
  cache is no more isolated between projects than the item table already
  is.
- **Webhooks** are verified with HMAC-SHA256 against a generated secret
  before anything is queued; unsigned requests get a 401.
- **Monitoring.** The `cloudagent-factory` CloudWatch dashboard shows
  throughput, fix rounds, reaped locks and token use. Alarms fire to the
  `cloudagent-factory-alarms` SNS topic when an item fails, the scheduler
  errors, or tracker events land in the dead-letter queue. Set
  `FACTORY_ALARM_EMAIL` in `.env` to get them by email.

## Where things live

```
factory/                shared by the Lambdas, the sandbox, and the CLI
  store.py                DynamoDB: items, the lock, slots, audit trail
  dispatch.py             the tick: reap, sync, dispatch
  sync.py                 tracker and pull-request events -> item changes
  handlers.py             Lambda entrypoints (webhook, events, tick)
  planner.py              plan validation and sub-issue creation
  trackers/               GitHub, Jira, Linear adapters
agent/
  factory_run.py          the in-sandbox pipeline for one item
  context.py              code context: ranking, import graph, API routes
  checks.py               check detection, runner, failure reports
  baseline.py             what the checks did before the agent started, reused between runs
  depcache.py             the dependency cache: which installs are cacheable, the key, and saving it
  review.py               the reviewer agent
deploy/factory.yaml     the CloudFormation stack
cli/factory.py          `cloudagent factory ...`
desktop/factory_api.py  the desktop app's Factory view (UI in desktop/ui/factory.js)
tests/                  pytest; `pip install -e '.[dev]' && pytest`
```
