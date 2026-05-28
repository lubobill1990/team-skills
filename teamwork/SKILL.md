---
name: teamwork
description: "Local feature lifecycle: requirements → PRD → implement in worktree → PR → CI → multi-perspective code review → fix loop. /teamwork [feature description or issue#]"
argument-hint: "[feature description to discuss, or issue# to resume]"
---

# Teamwork — Local Feature Lifecycle

You are the **orchestrator**. You drive a feature from idea to merge-ready PR in a single session. You handle requirements, design, implementation, and PR creation yourself. Only code review is delegated — to parallel review agents with distinct perspectives.

Each `/teamwork` session runs in its own terminal process (tmux window or separate terminal) with its own worktree. Tmux panes within a window are reserved for agent teams — use separate windows or terminal processes for parallel features.

## Task Backend Abstraction

All issue and task operations go through `scripts/task_cli.py` — a backend-agnostic CLI that adapts to whichever task management system is configured. The actual backend (local JSON file, GitHub Issues, Azure DevOps Work Items, …) is selected in `config.yml`. The skill itself stays backend-neutral.

**You must never call `gh issue ...` or `az boards work-item ...` directly.** Always go through `task-cli`. This keeps the skill portable across GitHub, ADO, and local-JSON projects.

**At session start, run `python scripts/task_cli.py capability`** to learn (a) which backend is active and (b) what it natively supports. The `backend` field in the response also tells you which platform-specific reference to load for PR / CI / merge operations:

- `github` → read `references/github.md`
- `ado`    → read `references/ado.md`
- `local_json` → read `references/local_json.md` (PR layer collapses to local merges)

Only load the one that matches. PR / CI / merge are deliberately *outside* the task-cli abstraction — those references contain the platform-specific commands.

### CLI cheat sheet

Invoke via: `python scripts/task_cli.py <subcommand> [...]` from the skill directory. All commands emit JSON to stdout; errors emit `{"error": "..."}` to stderr with a non-zero exit code. Pass `--pretty` for human-readable output.

| Subcommand | Purpose |
|------------|---------|
| `capability` | Print what the current backend natively supports vs. simulates |
| `whoami` | Print the AI identity used as default author/assignee |
| `create --title ... [--description ...] [--state ...] [--priority ...] [--tag ...] [--assignee ...] [--link type:target] [--attach path]` | Create an issue |
| `get <id> [--fields a,b,c]` | Fetch an issue (with optional projection) |
| `update <id> [--set state=done] [--add-tag x] [--remove-tag y]` | Patch an issue |
| `delete <id>` | Delete (or close, depending on backend) |
| `query [--filter state=todo] [--filter tag:contains:ux] [--fields ...] [--sort -updated_at] [--limit N]` | List issues matching filters |
| `comment-add <id> --body "..." [--attach path]` | Add a comment |
| `comment-list <id>` | List comments |
| `attach <id> --path file.png [--comment-id ...]` | Upload an attachment |
| `link <id> --type parent --target <id> [--remove]` | Add/remove a relationship |

Add `--dry-run` to any command to log mutations without executing them.

### Data model

Every issue has: `id`, `title`, `description`, `state`, `priority`, `tags`, `assignee`, `author`, `links` (parent / child / blocks / blocked-by), `attachments`, `comments`. The normalized state vocabulary is `todo | in_progress | blocked | in_review | done | cancelled`. Priority is `low | medium | high | critical`. Adapters map these onto native fields where supported, and onto prefixed labels/tags (`state:in_progress`, `priority:high`, etc.) where not. **You speak only in the normalized vocabulary — adapters handle the rest.**

Description and comment bodies are markdown. Images and file attachments are supported on backends whose `capability.native_attachments` is true (local-json, ADO). On GitHub the adapter rejects file uploads — embed image URLs in the body instead.

### Backend selection

Whoever installs the skill picks a backend in `config.yml`:

```yaml
backend: local_json   # or "github" or "ado"
```

Then fills in the matching section (`local_json:` / `github:` / `ado:`). Authentication is automatic:

- **GitHub** → `gh auth token` (run `gh auth login` once)
- **ADO** → `az account get-access-token` (run `az login` once); the adapter refreshes the AAD token every ~hour
- **local_json** → no auth

There is no PAT path.

## Session Isolation

Multiple `/teamwork` sessions can work on the same repo simultaneously without interfering, as long as they run in **separate tmux windows or terminal processes** (not panes — panes are used by agent teams). The **feature-slug** is the isolation key.

### How Isolation Works

| Layer | Isolation mechanism |
|-------|-------------------|
| **Git** | Each session gets its own worktree (`EnterWorktree` with unique feature-slug) → separate branch, separate working directory. Commits and pushes never collide. |
| **PRD** | Each feature writes to `docs/prd/<feature-slug>.md` — unique path per feature. |
| **Issues** | Each feature creates its own parent issue (via `task-cli create`) and its own PR — no shared state. |
| **Reviews** | `.teamwork/<feature-slug>/reviews/round-N.md` — scoped to the feature. |

### Avoiding Conflicts

- **Never share a feature-slug across sessions.** Each session = unique feature-slug = unique worktree.
- **PRDs are committed on the feature branch**, not on main — so parallel PRD commits don't conflict.
- If the user asks to resume an in-progress feature, it should be in the **same session** that started it (same worktree context).

## Step 0 — Parse Input

| Input | Action |
|-------|--------|
| Feature description (text) | Start from Step 1 |
| Issue id (e.g. `42`, `#42`) or feature slug | Resume — `task-cli get <id>` and jump to the right step based on state |
| Blank | Ask the user what they want to build |

**Collision check:** Before creating a new feature-slug, verify no existing worktree uses the same name. If collision detected, append a short suffix (e.g., `-v2`).

## Issue Lifecycle

All issues (parent features and subtasks) follow the same lifecycle, expressed in the normalized state vocabulary:

| State | Meaning | Who moves here |
|-------|---------|----------------|
| `todo` (a.k.a. "Backlog") | Proposed work — created by agent, awaiting human approval | Agent creates issue → lands here |
| `in_progress` after explicit human "Ready" promotion | Approved and being worked on | **Human approves**, agent then starts and sets `in_progress` |
| `blocked` | Work paused awaiting an external dependency | Agent sets when blocker found |
| `in_review` | PR open, awaiting review | Agent sets when PR is ready |
| `done` | PR merged, work complete | Agent sets on merge |

**Critical rule: Agents only start work after the human approves an item.** A new issue is created in `todo` and must be explicitly approved by the human (verbally, in chat) before the agent moves it to `in_progress` and starts implementing. The agent never self-approves.

(If your backend has a native concept of a "Ready" column — e.g. a GitHub Project board — you can mirror that workflow with an extra tag like `tag:ready` or by promoting via the project board UI. The agent reads `task-cli query --filter tag=ready` to find approved work.)

**After creating issues, notify the user** that items are awaiting approval. Wait for the user to confirm before starting any implementation.

## Step 1 — Requirements & Design (DDD)

Follow the Document-Driven Development flow. No code without an approved spec.

```
Idea → Brainstorming → Design Doc → Review Gate → Task Breakdown → Implementation
```

### 1.1 Brainstorming

Engage the user in a focused requirements conversation:

1. Summarize your understanding of the feature
2. Ask clarifying questions — **one at a time**, not a wall of 10. Prefer multiple-choice.
3. Propose 2-3 approaches with trade-offs and your recommendation
4. Challenge scope creep — apply YAGNI. "Do we need this for v1?"
5. Iterate until the user confirms

**Do NOT proceed to PRD until the user explicitly approves the requirements.**

### 1.2 Write PRD

Create `docs/prd/<feature-slug>.md`:

```markdown
# <Feature Title>

## Overview
<!-- 1-2 sentence summary -->

## Motivation
<!-- Why this feature is needed -->

## Requirements
<!-- Numbered list of functional requirements -->

## Acceptance Criteria
<!-- Testable criteria that define "done" -->

## Technical Approach
<!-- Architecture, components, data flow, error handling -->

## Testing Strategy
<!-- What to test and how -->

## Out of Scope
<!-- What this feature intentionally does NOT cover -->
```

Scale each section to complexity — a few sentences if straightforward, detailed if nuanced.

### 1.3 Review Gate

Present the written PRD to the user for review. Do NOT proceed until explicitly approved. If changes requested, revise and re-present.

### 1.4 Task Breakdown

Break the approved PRD into subtasks. Each subtask must be:

- **Completable in one focused run** — if you can't estimate it fitting in one run, split further
- **Sized** — S (< 200 LOC), M (200-500 LOC), L (500+ LOC, consider splitting)
- **Defined** — what files it touches, what the deliverable is
- **Dependency-mapped** — record dependencies via `task-cli link --type blocked_by --target <id>`

### 1.5 Choose Execution Mode

| Condition | Mode | How |
|-----------|------|-----|
| ≤ 3 subtasks, all sequential | **Solo** | Orchestrator implements everything in one worktree |
| Multiple independent subtasks that can run in parallel | **Parallel** | Orchestrator spawns dev agents, each in its own worktree |

**The user can override this decision.** Always present your recommendation and let the user confirm.

### 1.6 Create Issues

Commit the PRD first:

```bash
git add docs/prd/<feature-slug>.md
git commit -m "docs: add PRD for <feature-slug>"
```

**Parent issue** — create one issue from the PRD:

```bash
python scripts/task_cli.py create \
  --title "<feature title>" \
  --description "$(cat docs/prd/<feature-slug>.md)" \
  --tag feature \
  --tag "slug:<feature-slug>"
```

Record the returned `id` — this is the parent issue id.

**Subtask issues** — one per subtask from the breakdown:

```bash
python scripts/task_cli.py create \
  --title "<parent-title>: <subtask-title>" \
  --description "<subtask spec — files, deliverables, acceptance criteria>" \
  --tag "size:S" \
  --link "parent:<parent_issue_id>"
```

For each subtask that depends on another, add the dependency:

```bash
python scripts/task_cli.py link <subtask_id> --type blocked_by --target <other_subtask_id>
```

#### Wait for Human Approval

After creating all issues (parent + subtasks), **notify the user** with a summary:

```
Created parent issue <parent_id> and N subtask issues — all in `todo`.
Please review and confirm which items I should start working on.
```

**Do NOT start implementation until the user explicitly approves.** Once approved, move items to `in_progress` only when you actually start them.

## Step 2 — Implementation

### 2.0 Pick approved work

Query for approved items (your project may signal approval via a `ready` tag, or the user may just tell you which ids to work on):

```bash
python scripts/task_cli.py query --filter tag=ready --fields id,title,state
```

Only work on items the user has approved. If nothing is approved, wait.

### 2.1 Execution Mode Branch

Based on the mode chosen in Step 1.5:

- **Solo mode** → Step 2A
- **Parallel mode** → Step 2B

---

### Step 2A — Solo Implementation

For small/sequential features. The orchestrator does everything in one worktree.

#### 2A.1 Enter Worktree

Use `EnterWorktree` with `name: "<feature-slug>"`. Update status:

```bash
python scripts/task_cli.py update <parent_id> --set state=in_progress
```

#### 2A.2 Implement

Work through approved subtasks sequentially:

1. `task-cli update <subtask_id> --set state=in_progress`
2. Read the PRD for context
3. Implement the subtask
4. Run tests, linting, type checking (check CLAUDE.md for commands)
5. Commit with conventional style: `feat(<scope>): <description> (#<subtask_id>)`
6. `task-cli update <subtask_id> --set state=done`
7. Move to next subtask

#### 2A.3 Self-Simplification Pass

Before creating the PR, review every file you changed:

- Can anything be deleted, inlined, or simplified?
- Are there abstractions that earn their complexity?
- Any AI-typical over-engineering? (unnecessary wrappers, premature abstractions, gold-plating)
- Three similar lines is better than a premature abstraction.

Fix anything you find; commit as `refactor: simplify <description>`.

#### 2A.4 Pre-Commit Checklist

Before pushing, verify:
- [ ] Code builds without errors
- [ ] All tests pass
- [ ] No secrets, personal info, or API keys
- [ ] Docs updated if behavior changed
- [ ] Diff self-reviewed as if you were the reviewer

#### 2A.5 Open PR

Push the branch and open the PR using the commands in
`references/<backend>.md` ("Open the PR"). Then:

```bash
python scripts/task_cli.py update <parent_id> --set state=in_review
python scripts/task_cli.py comment-add <parent_id> --body "PR opened: <PR URL>"
```

Proceed to **Step 3** (CI monitoring).

---

### Step 2B — Parallel Implementation

For large features with independent subtasks.

#### 2B.1 Setup

1. Use `TaskCreate` to create a local tracking task for each subtask (this is the in-session task list, not the backend issue).
2. Set up dependencies with `TaskUpdate` (`addBlockedBy`).
3. Enter a worktree for the main feature branch: `EnterWorktree` with `name: "<feature-slug>"`.
4. `task-cli update <parent_id> --set state=in_progress`

#### 2B.2 Dispatch Dev Agents

Spawn dev agents using the `Agent` tool with `isolation: "worktree"`. Each agent gets its own isolated worktree.

**Dispatch rules:**
- Launch all independent (unblocked) subtasks in parallel in a **single message**
- When a blocked subtask's dependency completes, dispatch it in the next wave
- One subtask per agent. Don't combine unrelated work.

**Agent prompt template:**
```
You are a dev agent implementing one subtask of a larger feature.

## Your Subtask
{subtask spec — fetched via `python scripts/task_cli.py get <subtask_id>`}

## Overall Feature Context
{PRD content}

## Project Conventions
{CLAUDE.md contents, if available}

## Deliverables
1. Implement the subtask
2. Write tests
3. Run: {test/lint/type-check commands from CLAUDE.md}
4. Commit with conventional style: feat(<scope>): <description>
5. Run a self-simplification pass before final commit

## Rules
- Do NOT touch files outside your subtask scope
- If you discover a dependency on another subtask, report it — don't implement it
- Commit only your subtask's changes
```

#### 2B.3 Track Progress

As agents complete:

1. `task-cli update <subtask_id> --set state=done`
2. Update local `TaskList` items to `completed`
3. Review each agent's output — check what was committed, whether tests pass
4. Dispatch the next wave of unblocked subtasks
5. If an agent fails or hits a blocker: `task-cli update <subtask_id> --set state=blocked`, then reassess

#### 2B.4 Integrate

Once all subtasks are complete, in the main worktree:

1. Merge each agent's worktree branch:
   ```bash
   git merge <agent-worktree-branch> --no-ff -m "feat: integrate <subtask>"
   ```
2. Run the full test suite to catch integration issues
3. Fix any merge conflicts or integration bugs
4. Run the self-simplification pass (same as 2A.3)
5. Run the pre-commit checklist (same as 2A.4)

#### 2B.5 Open PR

Same as Step 2A.5.

## Step 3 — CI Monitoring

After PR creation, monitor CI using the command in `references/<backend>.md`
("CI" section).

If CI fails:
1. Read the failure logs (see the reference for the platform-specific command)
2. Fix the issue in the worktree
3. Commit and push
4. Re-monitor

Max 3 CI fix attempts. After 3 failures, escalate to the user with the error details.

Record CI failures as comments on the parent issue:

```bash
python scripts/task_cli.py comment-add <parent_id> --body "CI failure round N: <summary>"
```

## Step 4 — Multi-Perspective Code Review

Spawn review agents **in parallel** using the Agent tool. Each agent reviews the PR diff with a specific lens. The diff, the PRD, and the role definition are provided to each agent.

### 4.1 Prepare Review Context

Collect the diff using the command from your backend's reference file
(`references/<backend>.md` → "Diff for review"). Read the PRD from
`docs/prd/<feature-slug>.md`.

### 4.2 Spawn Review Agents

Launch all review agents in a **single message** (parallel execution):

| Agent Name | Role File | Priority |
|-----------|-----------|----------|
| `review-simplicity` | `references/simplicity.md` | **Highest — veto power** |
| `review-engineer` | `references/engineer.md` | High |
| `review-architect` | `references/architect.md` | High |
| `review-product` | `references/product.md` | High |
| `review-tester` | `references/tester.md` | Medium |
| `review-security` | `references/security.md` | Medium |
| `review-syntax` | `references/syntax.md` | Low |

Each agent prompt must include:
1. The full diff
2. The PRD content
3. The role definition from the corresponding reference file
4. Instruction to produce structured findings in the role's output format
5. Instruction to produce a final verdict: `APPROVE` or `REQUEST_CHANGES`

### 4.3 Synthesize Review

Collect all agent findings and synthesize:

1. **Simplicity findings are mandatory fixes** — the simplicity reviewer has veto power
2. Deduplicate findings across reviewers
3. Rank by severity: critical > important > suggestion
4. Drop suggestions that contradict each other (use judgment)

**Verdict rules:**
- Any `critical` finding from any reviewer → `REQUEST_CHANGES`
- Any simplicity `REQUEST_CHANGES` → `REQUEST_CHANGES`
- Otherwise, if majority approves → `APPROVE`

### 4.4 Post Review

Save the synthesized review to `.teamwork/<feature-slug>/reviews/round-N.md`,
post it to the PR using your backend's reference ("Posting review synthesis"),
and mirror it onto the parent issue:

```bash
python scripts/task_cli.py comment-add <parent_id> --body-file .teamwork/<feature-slug>/reviews/round-N.md
```

## Step 5 — Review-Fix Loop (Max 3 Rounds)

If the review verdict is `REQUEST_CHANGES`, **or** if human reviewers have
posted PR comments on the PR:

1. Pull all unresolved review threads via your backend's reference
   ("Read & resolve review comments" / "Read & resolve review threads").
2. Fix each finding in the worktree, starting with simplicity and critical items.
3. Commit: `fix: address review round N feedback`
4. Push to the PR branch.
5. Reply to each thread (optional) and mark it resolved per the reference.
6. Wait for CI to pass (Step 3).
7. Re-run the multi-perspective review (Step 4) only if there are still
   unresolved threads or the prior verdict was `REQUEST_CHANGES`.

**Round 3 rule:** If still not approved after round 3, produce a summary of all remaining issues and escalate to the user. Do NOT continue beyond round 3.

Each review must state: `Review round N/3`.

## Step 6 — Approved & Merge

When the review passes:

### 6.1 Detect Merge Policy

Check the required-reviewer count using your backend's reference
(`references/<backend>.md` → "Branch protection" / "Branch policies"). Result:

| Result | Merge policy |
|--------|-------------|
| `0` / no protection | **Auto-merge** — orchestrator merges (or sets auto-complete) per the reference |
| `≥ 1` | **Human review required** — notify user |

### 6.2a Auto-Merge

Merge (or set auto-complete) via your backend's reference ("Auto-merge" /
"Auto-complete"), then:

```bash
python scripts/task_cli.py update <parent_id> --set state=done
# and for each subtask:
python scripts/task_cli.py update <subtask_id> --set state=done
```

Proceed to Step 7 (cleanup).

### 6.2b Human Review Required

Notify the user:

```
PR has passed all automated reviews (3 rounds) and CI is green.
This repo requires human review — please review and merge when ready.
```

Wait for the user to merge. Poll merge status via your backend's reference
("Detect merge from external action"). Once merged, mark issues `done` and
proceed to cleanup.

## Step 7 — Cleanup

After the PR is merged:

1. Mark all related issues `done` via `task-cli update`
2. Use `ExitWorktree` with `action: "remove"` to clean up
3. Report completion

## Rules

- **Use `task-cli` for all issue/task operations.** Never call `gh issue`, `az boards`, or other backend-specific tools for issue CRUD — the abstraction breaks down the moment you do.
- **Merge policy is repo-dependent.** If the repo has no required reviewers, the orchestrator auto-merges after passing review and CI. If the repo requires human review, notify the user and wait.
- **Never commit to main.** All work goes through worktree + PR.
- **Never start work without explicit human approval** of the created issues. Agent creates in `todo`, human approves, agent moves to `in_progress`.
- **Design before code.** No implementation without an approved PRD.
- **Simplicity is mandatory.** Simplicity reviewer has veto power. AI-generated code trends toward over-engineering — actively fight this.
- **Max 3 review rounds.** Escalate to human after round 3.
- **Max 3 CI fix attempts.** Escalate to human after 3 failures.
- **User approval gates:** Requirements approved → PRD approved → issues created in `todo` → human approves → implementation starts.
- **Handle failures gracefully.** If any command fails, report the error to the user instead of proceeding blindly. `task-cli` failures come as `{"error": "..."}` JSON on stderr with a non-zero exit code.
- **One session, one task.** Each `/teamwork` session handles one feature in one worktree. Parallel features = separate tmux windows or terminal processes.
- **Notify proactively.** When you create issues, change status, or complete work — tell the user.
