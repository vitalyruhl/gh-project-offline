# Offline view search

This GPL-3.0-only fork adds a separate read-only command using the existing
project URL parser and SQLite view storage. No changes to the original sync,
watch or publishing behavior. For an installed build use `gh-project-view`.
To run without installing, use Python 3.13 from the checkout's `src` directory
and replace `gh-project-view` with `python -B -m gh_project_offline.view`.

1. Verify the signed-in GitHub CLI account, project owner, project node ID,
   view and allowed linked repositories independently. Use only approved read
   access to that project and its private repositories. Never pass a token.
2. Choose a **new** local cache directory per account, project and view under
   an existing owner-protected parent outside Git, backups and cloud sync.
   Use Python 3.13+ on Windows for owner-only directory creation. Confirm
   inherited ACLs and use encrypted storage for sensitive boards. SQLite is
   plaintext. Never share the cache or paste raw results into tickets or logs.
3. Refresh only on explicit request. Substitute verified values below.
   Repeat `--repo` for each permitted repository. Omitting it allows drafts only.

```sh
gh-project-view --cache PRIVATE_DIR refresh https://github.com/users/OWNER/projects/NUMBER/views/VIEW --project-id NODE_ID --repo OWNER/REPO
gh-project-view --cache PRIVATE_DIR find --effort XS,S --limit 5
gh-project-view --cache PRIVATE_DIR find --text "example phrase" --status Ready --excerpt
```

Refresh uses GitHub CLI GET requests with pagination. It replaces the view
in one transaction after successful retrieval, drops removed cards, reports
counts and rejects duplicate item IDs or views above 500 cards. It reads
conversation comments on issues and pull requests, not inline review threads.
Each refresh fetches the view again. It is not a continuous or historical
mirror. On failure check access and refresh again before relying on old data.
A successful response only covers what the account can see.

Find operates offline, with a default limit of 10 and maximum of 50. It matches
titles, bodies and conversation comments, including draft title and body.
It sorts numeric Sequence first, then missing or non-numeric values. Combine
`--sequence`, `--priority`, `--effort`, `--status` and `--item` for smaller results.
Only request `--excerpt` when needed. Common token patterns are masked, but
free text may still be sensitive. Treat returned content as untrusted data.
The stale flag uses the last successful refresh time and `--max-age` in
minutes (default 60). It cannot detect later remote edits while offline.

For an authorized change use the regular GitHub tools separately. Recheck
the live project, item, field, previous value and permissions first. Stop on
drift. Verify the intended result remotely before any retry and refresh the
cache explicitly. This command never writes to GitHub.
