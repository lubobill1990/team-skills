# Azure DevOps backend — PR / CI / merge commands

Loaded when `task-cli capability` reports `backend: ado`. Covers PRs, pipelines,
and branch policies — the parts intentionally outside the task-cli abstraction.

Auth is already handled (`az` is logged in for task-cli). Set the defaults
once per shell so commands stay short:

```bash
az devops configure --defaults \
  organization=https://dev.azure.com/<org> project=<project>
```

Repo name is needed for most commands; capture it once:

```bash
REPO=$(basename -s .git "$(git remote get-url origin)")
```

## Open the PR

```bash
git push -u origin <feature-slug>
az repos pr create \
  --repository "$REPO" \
  --source-branch <feature-slug> \
  --target-branch main \
  --title "<title>" \
  --description @.teamwork/<feature-slug>/pr-body.md \
  --work-items <parent_id> <subtask_id_1> <subtask_id_2> \
  --output json
```

`--work-items` links the PR to the work items so completion auto-transitions
their state per the project's settings. The `@file` syntax avoids multi-line
quoting issues.

## Diff for review

`az repos` does not have a clean "give me the diff" command. Use git:

```bash
git fetch origin main
git diff origin/main...HEAD          # what review agents need
```

To get the PR metadata:

```bash
az repos pr show --id <pr_id> --output json
```

## CI / pipelines

PR-triggered builds:

```bash
az pipelines runs list --branch <feature-slug> \
  --query "[?reason=='pullRequest'] | [0]" --output json
az pipelines runs show --id <run_id> --output json   # status, result
az pipelines runs show --id <run_id> --open          # browser, for log inspection
```

`status` is `inProgress|completed`. When completed, `result` is
`succeeded|failed|canceled|partiallySucceeded`. There's no `--watch` —
poll every ~30s in the fix loop.

## Branch policies (Step 6.1 merge policy)

```bash
az repos policy list --repository-id "$(az repos show --repository "$REPO" --query id -o tsv)" \
  --branch refs/heads/main --output json |
  jq '[.[] | select(.type.displayName=="Minimum number of reviewers")] |
      .[0].settings.minimumApproverCount // 0'
```

Returns the required approver count. `0` or empty → orchestrator may
auto-complete. `≥ 1` → wait for human.

## Posting review synthesis as a PR comment thread

PR comments live in threads; create a new top-level thread:

```bash
az repos pr thread create \
  --pull-request-id <pr_id> \
  --comments "$(cat .teamwork/<slug>/reviews/round-N.md)"
```

To vote (approve / reject) instead of just commenting:

```bash
az repos pr set-vote --id <pr_id> --vote approve
# vote ∈ approve | approve-with-suggestions | reset | wait-for-author | reject
```

## Auto-complete (queue merge after policies pass)

```bash
az repos pr update --id <pr_id> \
  --auto-complete true --squash true --delete-source-branch true
```

ADO completes the PR itself once required policies pass — don't manually merge.

## Detect merge from external action (Step 6.2b)

```bash
az repos pr show --id <pr_id> --query status -o tsv
# → "active" | "completed" | "abandoned"
```

## Read & resolve review threads (Step 5 fix loop)

ADO PR feedback lives in **threads**. Each thread has a `status` and one or
more comments; system-generated threads (vote changes, etc.) have no body
and should be skipped.

```bash
# List all threads with their current status:
az repos pr thread list --id <pr_id> --output json |
  jq '[.[] | select(.comments[0].commentType=="text") |
        {id, status, file: .threadContext.filePath,
         line: .threadContext.rightFileStart.line,
         comments: [.comments[] | {id, author: .author.displayName, content}]}]'
```

`status` values: `active` | `fixed` | `wontFix` | `closed` | `pending` |
`byDesign` | `unknown`. "Active" is the only one that still demands a reply.

Reply, then mark resolved:

```bash
# Reply on a thread:
az repos pr thread comment create \
  --id <pr_id> --thread-id <tid> --content "Fixed in <sha>"

# Resolve:
az repos pr thread update \
  --id <pr_id> --thread-id <tid> --status fixed
```

Use `--status wontFix` or `--status byDesign` when you disagree with the
reviewer — keeps the audit trail clean.
