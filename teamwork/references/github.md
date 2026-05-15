# GitHub backend — PR / CI / merge commands

Loaded when `task-cli capability` reports `backend: github`. Covers what's
intentionally outside the task-cli abstraction: PRs, CI, branch protection.

Auth is already handled (`gh` is logged in for task-cli). All commands run
from inside the worktree.

## Open the PR

```bash
git push -u origin <feature-slug>
gh pr create --title "<title>" --body-file .teamwork/<feature-slug>/pr-body.md
```

Write the body to a file first; `--body` inline corrupts on multi-line markdown.
Body should reference the parent issue — `Closes #<parent_id>` auto-closes on
merge.

## Diff for review

```bash
gh pr diff <pr_number>           # plain diff for review agents
gh pr view <pr_number> --json url,headRefName,baseRefName
```

## CI

```bash
gh pr checks <pr_number> --watch                     # block until done
gh pr checks <pr_number> --json name,state,link      # snapshot
gh run view <run_id> --log-failed                    # failed steps only
```

`--watch` exits non-zero on failure — use `$?` to branch into the fix loop.

## Branch protection (Step 6.1 merge policy)

```bash
gh api repos/{owner}/{repo}/branches/main/protection \
  --jq '.required_pull_request_reviews.required_approving_review_count // 0'
```

Returns `0` (or 404) → orchestrator may auto-merge. `≥ 1` → wait for human.

## Posting review synthesis

PR reviews are different from issue comments — use the reviews endpoint:

```bash
jq -n --arg body "$(cat .teamwork/<slug>/reviews/round-N.md)" \
  '{body: $body, event: "REQUEST_CHANGES"}' |
  gh api repos/{owner}/{repo}/pulls/<pr_number>/reviews \
    --method POST --input -
```

`event` is one of `APPROVE` | `REQUEST_CHANGES` | `COMMENT`.

## Auto-merge

```bash
gh pr merge <pr_number> --squash --delete-branch
```

## Detect merge from external action (Step 6.2b)

```bash
gh pr view <pr_number> --json state,mergedAt --jq '.state'
# → "MERGED" | "OPEN" | "CLOSED"
```

## Read & resolve review comments (Step 5 fix loop)

GitHub PR feedback comes in two shapes — both must be read:

```bash
# 1. Inline review comments (tied to a file + line)
gh api "repos/{owner}/{repo}/pulls/<pr_number>/comments" \
  --jq '.[] | {id, path, line, user: .user.login, body, in_reply_to_id}'

# 2. Top-level reviews (APPROVE / REQUEST_CHANGES with overall body)
gh api "repos/{owner}/{repo}/pulls/<pr_number>/reviews" \
  --jq '.[] | {id, state, user: .user.login, body, submitted_at}'
```

After fixing, mark each thread resolved. The REST API has no resolve endpoint;
use GraphQL:

```bash
# List unresolved threads to get their node IDs:
gh api graphql -f query='
  query($owner:String!,$repo:String!,$pr:Int!){
    repository(owner:$owner,name:$repo){
      pullRequest(number:$pr){
        reviewThreads(first:100){
          nodes{ id isResolved comments(first:1){nodes{path body}} }
        }
      }
    }
  }' -F owner=<owner> -F repo=<repo> -F pr=<pr_number>

# Resolve one:
gh api graphql -f query='
  mutation($id:ID!){ resolveReviewThread(input:{threadId:$id}){thread{id}} }
' -F id=<thread_node_id>
```

Optionally reply to the thread before resolving:

```bash
gh api "repos/{owner}/{repo}/pulls/<pr_number>/comments" \
  --method POST -f body="Fixed in <sha>" -F in_reply_to=<comment_id>
```
