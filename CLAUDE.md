# CLAUDE.md

Rules for anyone (a person or an assistant) working on this repository.

## Private config: `config/profile.local.yaml`, `config/competencies.local.yaml`

Both are gitignored, live on the developer machine and on the server, and are mounted into the
containers. Git does not protect them: a copy over the server file destroys whatever only the server
had, with no trace. This is how the geo guard lost its `eligibility` block and stayed silently off.

- **Backups go to `~/backups/jha/` only**, on the developer machine and on the server, with the date in
  the name. Never beside the original and never inside the checkout: the image is built with
  `COPY . .`, so a copy left there is baked into it.
- **Edit them ONLY in the local checkout. Never edit them directly on the server** (no `nano`, no
  `>>`, no `sed` over ssh).
- **Before ANY `scp` to the server, diff the server file against the local one.** `$VPS` is the ssh
  target, `$APP_DIR` the repository directory on it:

  ```sh
  for f in profile.local.yaml competencies.local.yaml; do
    echo "== $f"
    ssh "$VPS" "cat $APP_DIR/config/$f" | diff - "config/$f"
  done
  ```

  `<` lines exist only on the server (the copy would delete them), `>` lines only locally.
- The only expected differences are the changes being shipped right now. **Anything else: STOP, show
  the diff to the operator and wait.** No `scp` until they decide.
- A matching sha256 after the copy proves the file arrived, not that nothing was lost. The diff comes
  before the copy.
- The diff prints private data: it stays in the terminal, never in an issue, a PR or a commit. This
  repository is public.
- The containers read these files at start: after a copy, `docker compose up -d --force-recreate`.

A deploy checklist, wherever it is kept, has this diff as its own step before the copy step.

## Fixtures and eval results: synthetic or anonymised only

This repository is public.

- Everything in git under `evals/synthetic/` and `evals/results/`, in test fixtures, and in write-ups
  that repeat them is invented or anonymised: no real posting text, company, employer domain or
  channel name.
- Real ones live only in `*.local.json` files, which git and the image both ignore.
- A script that saves a result anonymises the names itself (`evals/common.anonymize_hosts`). Fixing
  the file by hand after a run does not count: the next run would bring them back.

## Commit author

- Every commit and every squash is authored and committed by `Kai Lark <noreply@heylark.dev>`. No other address, no personal mailbox.
- No `Co-Authored-By` trailer and no «Generated with Claude Code» line in commits or PR descriptions.
- Git history is not rewritten.
- Before committing, `git var GIT_AUTHOR_IDENT GIT_COMMITTER_IDENT` must show exactly that author. The `GIT_AUTHOR_*` / `GIT_COMMITTER_*` environment variables beat `git config`, so they count too.
- Squash a PR locally (`git merge --squash` on a detached `origin/main`, push to `main`, close the PR with the commit hash). The GitHub merge button takes the author address from the account settings, not from this rule.

## Who merges a pull request

**The assistant (Claude Code) merges it itself** when all of this holds:

- CI is green and there are no conflicts;
- squash, author `Kai Lark <noreply@heylark.dev>`, no `Co-Authored-By` and no «Generated with» line. Squash locally
  (`git merge --squash`) and push to `main`, then close the PR with the commit hash: a merge made on
  GitHub takes the author address from the account settings;
- after the deploy, a read-only check: containers healthy, no errors, no `PROFILE INCOMPLETE`.

**Merge only after Kai's explicit ok** when the PR:

- changes what Kai sees: scoring, verdict, flags, geo, letters, the requirements block, the dashboard;
- needs an edit of a `*.local.yaml` or anything on the server beyond the deploy;
- involves paid calls, deleting data, secrets, a force-push or a history rewrite.

In doubt about which group a PR belongs to, wait for the ok.

