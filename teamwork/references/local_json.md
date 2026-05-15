# Local JSON backend — no PR layer

Loaded when `task-cli capability` reports `backend: local_json`.

There is no remote, no PR, no CI. The lifecycle stops at "commit on the feature
branch" — Steps 3, 4.4 (PR review posting), 5 (push), 6 (merge policy) collapse
to local operations:

- **Step 2A.5 / 2B.5 "Open PR"** → just `git checkout main && git merge --no-ff <feature-slug>`, or leave the branch unmerged for the user to inspect. No push.
- **Step 3 CI** → run the project's test/lint commands locally. There is no remote CI to monitor.
- **Step 4.4 Post review** → write to `.teamwork/<feature-slug>/reviews/round-N.md` and `task-cli comment-add <parent_id> --body-file <that file>`. No PR review API.
- **Step 6 Merge policy** → always treat as human-merge. Notify the user that the feature branch is ready; let them merge.

Everything else (issue CRUD, comments, links, state transitions) goes through
`task-cli` as normal.
