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

## Personal wording: the hash guard

`tests/test_needle_hashes.py` fails the build when a personal term appears in a public file. The terms
themselves are never stored: `tests/_needle_hashes.json` holds SHA-256 hashes of 1-3 word n-grams.

- When a new personal wording shows up (a name, an employer, a place, a distinctive phrase of the profile),
  add it to the maintainer's gitignored `tests/_personal_needles.local.py` AND its hash to
  `tests/_needle_hashes.json`. The hash is of the normalised form (lowercase, tokens as in `_norm_tokens`,
  joined by one space).
- Never write the term itself into a commit message, a PR, an issue or the JSON note.
- A passing guard on a clean checkout proves nothing about a term that is not on the list: the list is
  only as good as it is kept.

## No card ids in public scripts and baselines

A card id (a `work_items.id`, a sample id, a Telegram message id) points to a real posting. In this
public repository:

- a one-off script takes ids as arguments or selects them by a query; no hard-coded id lists;
- a baseline, a result file or a write-up holds aggregates or anonymised rows, no card ids;
- the real ids stay in `*.local.json` files or in the terminal.

## Commit author

- Every commit and every squash is authored and committed by `Kai Lark <noreply@heylark.dev>`. No other address, no personal mailbox.
- No `Co-Authored-By` trailer and no «Generated with Claude Code» line in commits or PR descriptions.
- Git history is not rewritten.
- Before committing, `git var GIT_AUTHOR_IDENT GIT_COMMITTER_IDENT` must show exactly that author. The `GIT_AUTHOR_*` / `GIT_COMMITTER_*` environment variables beat `git config`, so they count too.
- Squash a PR locally, with `tools/squash_merge.sh` (see «How a pull request is merged»). The GitHub merge button takes the author address from the account settings, not from this rule.

## Who merges a pull request

**The assistant (Claude Code) merges it itself** when all of this holds:

- CI is green and there are no conflicts (`tools/squash_merge.sh` waits for the checks and stops unless every one is a success);
- squash, author `Kai Lark <noreply@heylark.dev>`, no `Co-Authored-By` and no «Generated with» line, with
  `tools/squash_merge.sh`: a merge made on GitHub takes the author address from the account settings;
- after the deploy, a read-only check: containers healthy, no errors, no `PROFILE INCOMPLETE`.

**Merge only after Kai's explicit ok** when the PR:

- changes what Kai sees: scoring, verdict, flags, geo, letters, the requirements block, the dashboard;
- needs an edit of a `*.local.yaml` or anything on the server beyond the deploy;
- involves paid calls, deleting data, secrets, a force-push or a history rewrite.

In doubt about which group a PR belongs to, wait for the ok.

## How a pull request is merged

The rule above says *when* the assistant may merge. This is *how*, and it is enforced by a script, not by remembering:

```sh
tools/squash_merge.sh [--dry-run] PR_NUMBER "subject" ["body"]
```

A merge is made only with this script. No `gh pr merge`, no hand-made `git merge` or `git push` to `main`.

1. **It waits for CI.** `gh pr checks --watch` runs until the checks finish. Then the script reads the result itself:
   every check must be `SUCCESS`. A failed, cancelled, skipped or pending check, a PR with no checks at all, and new
   commits pushed to the PR during the wait (the checks would not cover the head) all **stop the merge**.
2. **It stops with a message.** A stop prints `STOP: <reason>` and `Nothing was merged`, exits with code 1, and pushes
   nothing. The assistant passes that message to the owner as it is and does not look for a way around it: a red check
   is fixed in the PR, a missing one is added, then the script is run again.
3. **It checks the rest of the rule:** the identity of author and committer is exactly `Kai Lark <noreply@heylark.dev>`
   (environment variables included); the PR is open, not a draft, targets `main`, has no conflicts; the message has no
   `Co-Authored-By`, no «Generated with», and no keyword that closes an issue (`closes #N`, `fixes #N`, `resolves #N`).
4. **It squashes in a throwaway worktree** from `origin/main`, so the caller's working tree is never touched, commits
   with the subject and `(#N)`, pushes without force, closes the PR with the commit hash, and waits for the `Deploy`
   run of that commit. A merge whose deploy is not a success ends with a warning and exit code 2.
5. **What it never does:** close, edit or comment on an issue. Closing an issue is the owner's decision.

`--dry-run` runs every check, including the wait for CI, and stops before the squash. After the deploy the read-only
check from the rule above still applies (containers healthy, no errors, no `PROFILE INCOMPLETE`). The script is covered
by `tests/test_squash_merge_script.py`, which runs it against a fake `gh` and a local `origin`.

