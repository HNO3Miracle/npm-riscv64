#!/usr/bin/env bash
# Opens (or refreshes) the daily pull request in one target repository.
#
# The two target repositories need the same procedure but different files, so the
# procedure lives here and both workflow jobs call it: clone the target, drop the
# generated file in place, and either stop ("no diff") or open one PR from a branch
# named after the UTC datetime of this run.
#
# Everything that identifies the bot, the assignee and the reviewers comes from the
# environment, because the plan makes them configuration, not code (A13):
#
#   RUYI_SYNC_TOKEN        required, the bot's PAT (already masked by the caller)
#   RUYI_SYNC_BOT_NAME     commit author name
#   RUYI_SYNC_BOT_EMAIL    commit author email (the bot's noreply address)
#   RUYI_SYNC_ASSIGNEE     login to assign the PR to (empty: no assignee)
#   RUYI_SYNC_REVIEWERS    comma separated logins to request review from
#
# Two more exist for tests and mirrors, and for nothing else:
#
#   RUYI_SYNC_REMOTE_BASE  where to clone from (default https://x-access-token:<token>@github.com)
#
# Usage:
#   ruyirepo_pr.sh --target OWNER/REPO --path src/data/npm.json \
#       --file npm.json --source-dir sync-out --body sync-out/pr-body-home.md \
#       --branch update-npm-2026-11-30T03-00-00Z [--label automation/npm-sync] \
#       [--close-stale] [--dry-run]
set -euo pipefail

log() { printf '[pr] %s\n' "$*"; }
die() { printf '[pr] error: %s\n' "$*" >&2; exit 1; }

target=""
target_path=""
file_name=""
source_dir=""
body_file=""
branch=""
base_branch="main"
label=""
close_stale="false"
dry_run="false"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --target) target="$2"; shift 2 ;;
    --path) target_path="$2"; shift 2 ;;
    --file) file_name="$2"; shift 2 ;;
    --source-dir) source_dir="$2"; shift 2 ;;
    --body) body_file="$2"; shift 2 ;;
    --branch) branch="$2"; shift 2 ;;
    --base) base_branch="$2"; shift 2 ;;
    --label) label="$2"; shift 2 ;;
    --close-stale) close_stale="true"; shift ;;
    --dry-run) dry_run="true"; shift ;;
    *) die "unknown argument: $1" ;;
  esac
done

[ -n "$target" ] || die "--target is required"
[ -n "$target_path" ] || die "--path is required"
[ -n "$file_name" ] || die "--file is required"
[ -n "$source_dir" ] || die "--source-dir is required"
[ -n "$branch" ] || die "--branch is required"
[ -f "$source_dir/$file_name" ] || die "generated file not found: $source_dir/$file_name"

token="${RUYI_SYNC_TOKEN:-}"
[ -n "$token" ] || die "RUYI_SYNC_TOKEN is empty: the bot PAT is required to push and open a PR"

bot_name="${RUYI_SYNC_BOT_NAME:-}"
bot_email="${RUYI_SYNC_BOT_EMAIL:-}"
[ -n "$bot_name" ] || die "RUYI_SYNC_BOT_NAME is empty: set it to the bot's login"
[ -n "$bot_email" ] || die "RUYI_SYNC_BOT_EMAIL is empty: use the bot's noreply address"

assignee="${RUYI_SYNC_ASSIGNEE:-}"
reviewers="${RUYI_SYNC_REVIEWERS:-}"

# The caller masks the token (the workflow does it as its first step). Printing it
# here, even inside an ::add-mask:: command, would put it in this job's log.

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

remote_base="${RUYI_SYNC_REMOTE_BASE:-https://x-access-token:${token}@github.com}"

log "cloning $target ($base_branch)"
git clone --quiet --depth 1 --branch "$base_branch" "${remote_base}/${target}.git" "$work/target"

repository_dir="$work/target"
mkdir -p "$repository_dir/$(dirname "$target_path")"
cp "$source_dir/$file_name" "$repository_dir/$target_path"

# A .gitignore that covers the data directory would make `git add` fail with its own
# message; say plainly what it means instead.
if git -C "$repository_dir" check-ignore --quiet -- "$target_path" 2>/dev/null; then
  die "$target ignores $target_path (see its .gitignore) - the data cannot be published there"
fi

# Stage it before looking for a change: `git diff` ignores untracked files, so a file the
# target repository does not have yet - the ordinary first run - looked exactly like
# "nothing changed" and the run stopped without opening anything.
git -C "$repository_dir" add -- "$target_path"

if git -C "$repository_dir" diff --cached --quiet -- "$target_path"; then
  # Nothing changed at all. The npm.md footer and npm.json's updated_at make this rare
  # (only a same-minute rerun); GitHub refuses a PR whose branch has no commits, so
  # stopping here is the honest outcome.
  log "no diff in $target_path - nothing to open"
  exit 0
fi

commit_message="data(npm): update supported npm packages ($(date -u +%Y-%m-%d))"

if [ "$dry_run" = "true" ]; then
  log "dry run: would create branch $branch in $target and open a PR for $target_path"
  git -C "$repository_dir" diff --cached --stat -- "$target_path" || true

  # Read-only readiness probe, so a rehearsal answers "would tomorrow's run work?"
  # instead of only "can it generate a file?" The clone above already proved the token
  # can read; these two ask about write access and pull request access.
  can_push="$(GH_TOKEN="$token" gh api "repos/${target}" --jq '.permissions.push' 2>/dev/null || echo '')"
  if [ "$can_push" = "true" ]; then
    log "the token can push to $target"
  elif [ -n "$can_push" ]; then
    log "the token cannot push to $target (permissions.push=$can_push)"
    printf '::warning::the token cannot push to %s - a real run fails at git push\n' "$target"
  else
    log "could not read the token's permissions on $target"
    printf '::warning::could not read the token permissions on %s\n' "$target"
  fi

  if GH_TOKEN="$token" gh pr list --repo "$target" --limit 1 >/dev/null 2>&1; then
    log "the token can read pull requests in $target"
  else
    log "the token cannot read pull requests in $target"
    printf '::warning::the token cannot read pull requests in %s - a real run fails at gh pr create\n' "$target"
  fi

  exit 0
fi

if git -C "$repository_dir" cat-file -e "HEAD:$target_path" 2>/dev/null; then
  log "updating $target_path"
else
  log "creating $target_path - the target repository does not have it yet"
fi

git -C "$repository_dir" -c user.name="$bot_name" -c user.email="$bot_email" \
  commit --quiet --message "$commit_message"
git -C "$repository_dir" push --quiet origin "HEAD:refs/heads/${branch}"

supersedes=""
previous=""
list_file="$work/open-prs.json"
if ! GH_TOKEN="$token" gh pr list --repo "$target" --state open --limit 20 \
    --json number,headRefName,author > "$list_file" 2>/dev/null; then
  # A failed listing is not fatal: the PR still opens, just without "supersedes".
  printf '[]\n' > "$list_file"
fi
previous="$(python3 - "$list_file" "$bot_name" <<'JQEOF'
import json
import sys

try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    data = []
bot = sys.argv[2]
for pr in data if isinstance(data, list) else []:
    head = str(pr.get("headRefName") or "")
    login = str((pr.get("author") or {}).get("login") or "")
    if head.startswith("update-npm-") and login == bot:
        print(pr.get("number"))
        break
JQEOF
)"
if [ -n "$previous" ]; then
  supersedes="supersedes #$previous"
  log "this PR supersedes #$previous"
fi

body="$work/body.md"
{
  cat "$body_file"
  if [ -n "$supersedes" ]; then
    printf '\n%s\n' "$supersedes"
  fi
} > "$body"

# The pull request itself is the deliverable, so it is created with nothing but the
# facts it cannot do without. Assignee, reviewers and label are applied afterwards, each
# best effort: a login without access to the target repository, or a label the
# repository does not define, must not cost the run its PR. Each failure is a
# ::warning:: annotation on the run, so a wrong configuration is still visible.
url="$(GH_TOKEN="$token" gh pr create --repo "$target" --base "$base_branch" --head "$branch" \
  --title "$commit_message" --body-file "$body")"
log "opened $url"
number="${url##*/}"

pr_edit() {
  # pr_edit <flag> <value> <what>
  #
  # The reason gh gives matters: a missing token scope ("Resource not accessible by
  # integration") and a login without access to the repository ("Validation Failed:
  # Assignee has no access") are different problems with different fixes. Print what
  # gh actually said, in one line, instead of guessing.
  if output="$(GH_TOKEN="$token" gh pr edit "$number" --repo "$target" "$1" "$2" 2>&1)"; then
    log "$3 applied"
  else
    reason="$(printf '%s' "$output" | tr '\n' ' ' | tr -s ' ' | cut -c1-240)"
    log "$3 not applied: $reason"
    printf '::warning::could not apply %s to %s (%s): %s\n' "$3" "$url" "$2" "$reason"
  fi
}

if [ -n "$label" ]; then
  pr_edit --add-label "$label" "label $label"
fi

if [ -n "$assignee" ]; then
  pr_edit --add-assignee "$assignee" "assignee $assignee"
fi

if [ -n "$reviewers" ]; then
  # Never request a review from the bot itself: gh refuses, and it makes no sense.
  cleaned=""
  IFS=',' read -r -a parts <<< "$reviewers"
  for part in "${parts[@]}"; do
    trimmed="$(printf '%s' "$part" | tr -d '[:space:]')"
    [ -n "$trimmed" ] || continue
    [ "$trimmed" = "$bot_name" ] && continue
    cleaned="${cleaned:+$cleaned,}$trimmed"
  done
  if [ -n "$cleaned" ]; then
    pr_edit --add-reviewer "$cleaned" "review request to $cleaned"
  else
    log "no reviewer left after removing the bot itself - none requested"
  fi
fi

if [ "$close_stale" = "true" ] && [ -n "$previous" ]; then
  log "closing the previous PR #$previous (close-stale was requested)"
  GH_TOKEN="$token" gh pr close "$previous" --repo "$target" --delete-branch >/dev/null 2>&1 || \
    log "could not close #$previous (already closed or merged?)"
fi

printf 'pr-url=%s\n' "$url" >> "${GITHUB_OUTPUT:-/dev/null}"
