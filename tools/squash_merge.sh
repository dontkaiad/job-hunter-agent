#!/usr/bin/env bash
# Guarded local squash of a pull request into main. A developer tool: it lives outside scripts/ because everything
# tracked in scripts/ must be allowlisted into the Docker image (tests/test_docker_context.py), and this is not for the image.
#
#   tools/squash_merge.sh [--dry-run] [--no-wait-deploy] PR_NUMBER "commit subject" ["commit body"]
#
# This is THE way a PR is merged (CLAUDE.md, "How a pull request is merged"). It refuses, with a message, when:
#   - the author identity is not exactly `Kai Lark <noreply@heylark.dev>` (author AND committer);
#   - the PR is not open, is a draft, targets another branch, or has conflicts;
#   - the checks did not finish with success: it WAITS for them (`gh pr checks --watch`), and treats "no checks
#     reported", a failed or cancelled check, or a skipped one as a stop. Fail closed;
#   - new commits were pushed to the PR after the checks started (they would not cover the head being merged);
#   - the commit message carries `Co-Authored-By`, «Generated with», or a keyword that closes an issue
#     (closing an issue is the owner's decision, and a keyword in a commit pushed to main closes it by itself).
# It never closes an issue and never uses force. After the push it closes the PR with the commit hash and waits
# for the Deploy run (read-only); `--no-wait-deploy` skips that. `--dry-run` runs every check and stops before
# the squash.
set -euo pipefail

EXPECTED_IDENT="Kai Lark <noreply@heylark.dev>"
BASE="main"
DEPLOY_WORKFLOW="Deploy"
DRY=0
WAIT_DEPLOY=1

stop() { printf 'STOP: %s\nNothing was merged.\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1; shift ;;
    --no-wait-deploy) WAIT_DEPLOY=0; shift ;;
    --) shift; break ;;
    -*) stop "unknown option $1" ;;
    *) break ;;
  esac
done
PR="${1:-}"; SUBJECT="${2:-}"; BODY="${3:-}"
[ -n "$PR" ] && [ -n "$SUBJECT" ] || stop 'usage: tools/squash_merge.sh [--dry-run] [--no-wait-deploy] PR_NUMBER "subject" ["body"]'
case "$PR" in *[!0-9]*) stop "PR number must be digits, got '$PR'" ;; esac

field() { python3 -c 'import json,sys; v=json.load(sys.stdin).get(sys.argv[1]); print("" if v is None else v)' "$1"; }
ident() { git var "$1" | sed -E 's/ [0-9]+ [+-][0-9]{4}$//'; }

ROOT="$(git rev-parse --show-toplevel)" || stop "not inside a git repository"
cd "$ROOT"

# 1) who I am: author AND committer, environment variables included (they beat git config)
for v in GIT_AUTHOR_IDENT GIT_COMMITTER_IDENT; do
  got="$(ident "$v")"
  [ "$got" = "$EXPECTED_IDENT" ] || stop "$v is '$got', it must be exactly '$EXPECTED_IDENT'."
done

# 2) the message: no banned lines, no issue-closing keyword
MESSAGE="$SUBJECT (#$PR)"
[ -n "$BODY" ] && MESSAGE="$MESSAGE

$BODY"
if printf '%s' "$MESSAGE" | grep -qiE 'co-authored-by|generated with'; then
  stop "the commit message contains Co-Authored-By or «Generated with»."
fi
if printf '%s' "$MESSAGE" | grep -qiE '\b(close[sd]?|fix(e[sd])?|resolve[sd]?)[: ]+#[0-9]+'; then
  stop "the commit message contains an issue-closing keyword (closes/fixes/resolves #N). Closing an issue is the owner's decision."
fi

# 3) the PR itself
info="$(gh pr view "$PR" --json state,isDraft,mergeable,headRefName,headRefOid,baseRefName)" || stop "cannot read PR #$PR."
[ "$(printf '%s' "$info" | field state)" = "OPEN" ] || stop "PR #$PR is not open."
[ "$(printf '%s' "$info" | field isDraft)" = "False" ] || stop "PR #$PR is a draft."
[ "$(printf '%s' "$info" | field baseRefName)" = "$BASE" ] || stop "PR #$PR does not target $BASE."
BRANCH="$(printf '%s' "$info" | field headRefName)"
HEAD0="$(printf '%s' "$info" | field headRefOid)"
for _ in 1 2 3 4 5; do
  m="$(printf '%s' "$info" | field mergeable)"
  [ "$m" = "UNKNOWN" ] || break
  sleep 3; info="$(gh pr view "$PR" --json mergeable)"
done
[ "$m" = "MERGEABLE" ] || stop "PR #$PR is not mergeable (GitHub says: $m). Conflicts or an unfinished check of the base."

# 4) wait for the checks, then verify the outcome from the data, not from the exit code alone
echo "waiting for the checks of PR #$PR (head ${HEAD0:0:7}) ..."
set +e
watch_out="$(gh pr checks "$PR" --watch --interval 15 2>&1)"
watch_rc=$?
set -e
printf '%s\n' "$watch_out"
if printf '%s' "$watch_out" | grep -qi 'no checks reported'; then
  stop "no checks are reported for PR #$PR: a PR without CI is not merged by this script."
fi
[ "$watch_rc" -eq 0 ] || stop "the checks of PR #$PR did not finish with success (exit code $watch_rc, 1 = a check failed, 8 = still pending)."

after="$(gh pr view "$PR" --json headRefOid,statusCheckRollup)"
[ "$(printf '%s' "$after" | field headRefOid)" = "$HEAD0" ] || stop "new commits were pushed to PR #$PR while the checks ran: they do not cover the head. Run the script again."
verdict="$(AFTER_JSON="$after" python3 - <<'PY'
import json, os
rollup = json.loads(os.environ["AFTER_JSON"]).get("statusCheckRollup") or []
if not rollup:
    print("EMPTY")
else:
    bad = []
    for c in rollup:
        outcome = c.get("conclusion") or c.get("state") or c.get("status")
        if (c.get("conclusion") or c.get("state")) != "SUCCESS":
            bad.append("%s: %s" % (c.get("name") or c.get("context"), outcome))
    print("BAD " + "; ".join(bad) if bad else "OK %d" % len(rollup))
PY
)"
case "$verdict" in
  OK*) echo "checks: all ${verdict#OK } finished with success." ;;
  EMPTY) stop "PR #$PR has no check results at all." ;;
  *) stop "not every check is a success: ${verdict#BAD }." ;;
esac

if [ "$DRY" -eq 1 ]; then
  echo "DRY RUN OK: PR #$PR (branch $BRANCH, head ${HEAD0:0:7}) would be squashed into $BASE as: $SUBJECT (#$PR)"
  exit 0
fi

# 5) squash in a throwaway detached worktree (the caller's working tree is never touched)
git fetch -q origin "+refs/heads/$BASE:refs/remotes/origin/$BASE" "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH"
[ "$(git rev-parse "origin/$BRANCH")" = "$HEAD0" ] || stop "origin/$BRANCH is not the head that the checks covered."
TMP="$(mktemp -d)"
cleanup() { git -C "$ROOT" worktree remove --force "$TMP" >/dev/null 2>&1 || true; rm -rf "$TMP"; }
trap cleanup EXIT
git worktree add -q --detach "$TMP" "origin/$BASE"
cd "$TMP"
if ! git merge --squash "origin/$BRANCH" >/dev/null 2>&1; then
  stop "the squash does not apply cleanly onto origin/$BASE (conflict). Nothing was pushed."
fi
git commit -q -m "$MESSAGE"
for v in GIT_AUTHOR_IDENT GIT_COMMITTER_IDENT; do
  [ "$(ident "$v")" = "$EXPECTED_IDENT" ] || stop "the commit was made with a wrong identity ($v)."
done
SHA="$(git rev-parse HEAD)"
git push -q origin "HEAD:$BASE" || stop "the push to $BASE was rejected (main moved?). Nothing was merged; run the script again."
gh pr close "$PR" --comment "Squashed into ${SHA:0:7} on $BASE." >/dev/null || echo "WARNING: pushed, but closing PR #$PR failed; close it by hand." >&2
echo "MERGED: ${SHA:0:7} on $BASE"
git log -1 --format='author:    %an <%ae>%ncommitter: %cn <%ce>'
echo "Issues are not touched: closing them is the owner's decision."

# 6) the deploy of that commit (read-only)
if [ "$WAIT_DEPLOY" -eq 1 ]; then
  echo "waiting for the $DEPLOY_WORKFLOW run of ${SHA:0:7} ..."
  state="not found"
  for _ in $(seq 1 80); do
    state="$(gh run list --branch "$BASE" --limit 10 --json headSha,workflowName,status,conclusion 2>/dev/null | python3 -c '
import json, sys
sha, wf = sys.argv[1], sys.argv[2]
runs = [r for r in json.load(sys.stdin) if r.get("headSha") == sha and r.get("workflowName") == wf]
print("not found" if not runs else "%s/%s" % (runs[0]["status"], runs[0].get("conclusion") or ""))
' "$SHA" "$DEPLOY_WORKFLOW" || echo "not found")"
    case "$state" in completed/*) break ;; esac
    sleep 15
  done
  echo "$DEPLOY_WORKFLOW: $state"
  [ "$state" = "completed/success" ] || { echo "WARNING: merged, but the deploy is not a success. Check it before anything else." >&2; exit 2; }
fi
