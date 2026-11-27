---
name: repo-engineering
description: Inspect a granted code repository, make a focused change, and report concrete evidence.
---

# Repository engineering workflow

1. Locate the repository using `files.search` and `files.read`; establish its language, project instructions, current worktree state, and existing check commands before editing.
2. Break broad work into independent investigation tracks with `agents.parallel`, then make the lead agent reconcile findings before changing files.
3. Use the approved `system.run_command` tool for repository commands. Keep the working directory inside a granted root and state the exact command before it runs.
4. Make the smallest change that meets the request. Prefer existing conventions and avoid unrelated generated files.
5. After edits, inspect the result in the real files and run relevant existing checks when the user authorizes them. Never claim checks passed without their output.
6. Summarize changed paths, behavior, checks performed, and known gaps. Do not commit, publish, or deploy unless the user asked for that outcome.
