# Keeping the npm support list published

`packages/**` is where this repository declares what it builds for riscv64. Two other
repositories publish that fact, in two shapes:

| repository | file | shape |
| --- | --- | --- |
| `RuyiRepo/RuyiRepo.github.io` | `src/data/npm.json` | an object the homepage renders |
| `RuyiRepo/ruyirepo` | `data/npm.md` | a markdown table next to `data/pypi.md` |

Both are generated from this repository and opened as pull requests every day at
11:00 (UTC+8) by `.github/workflows/sync-ruyirepo.yml`, which calls
`scripts/ruyirepo_sync.py` (generate and compare) and `scripts/ruyirepo_pr.sh` (clone,
commit, push, open the PR). The decisions behind the file shapes are recorded in
`.dsh/主页与主仓同步计划-2026-11-27.md` (A1-A16); this page is the operator's view.

## What a run does

```
cron 03:00 UTC (11:00 UTC+8)
  generate        scan packages/, verify against the read registry, write the two files
  pr (home)       clone RuyiRepo.github.io, write src/data/npm.json, open a PR
  pr (repo)       clone ruyirepo,         write data/npm.md,     open a PR
```

A **pull request is opened every day**, even when no package changed: `npm.json`'s
`updated_at` and `npm.md`'s footer carry the run's own time, which is what makes the
published lists show that this project is alive. A PR whose body says
`No package changes - updated_at only` is exactly that and needs no review of the data.

When a run finds no difference at all (a rerun within the same minute), it stops
instead of opening a branch with no commits - GitHub refuses such a PR.

### The push check

A push to `main` touching `packages/**` or `scripts/ruyirepo_sync.py` runs a **read-only**
job instead: it generates the files, compares them with both target repositories, and
puts the result where a person will see it:

* the run's **Summary** page (counts plus each file's diff, folded away);
* an **annotation** on the commit's checks (`npm.json: +1 ~0 -0 rows would change`,
  or `no package changes (timestamp only)`);
* an artifact `sync-check` holding both files and `report.json`.

It never pushes and never opens a PR. Its purpose is that a recipe change shows its
effect on the published list immediately, instead of at the next morning's run.

## Configuration

Everything about identity is a repository setting, not code. Set these in this
repository under **Settings → Secrets and variables → Actions**:

| name | kind | required | what it is |
| --- | --- | --- | --- |
| `RUYI_SYNC_TOKEN` | secret | yes | the bot account's PAT, the identity that opens the PR |
| `RUYI_SYNC_BOT_NAME` | variable | yes | the bot's login; also the commit author name |
| `RUYI_SYNC_BOT_EMAIL` | variable | yes | the bot's noreply address, `<id>+<login>@users.noreply.github.com` |
| `RUYI_SYNC_ASSIGNEE` | variable | yes | who the PR is assigned to (not the bot) |
| `RUYI_SYNC_REVIEWERS` | variable | no | comma separated logins to request review from |
| `RUYI_SYNC_SOURCE_REPO` | variable | no | default `RuyiRepo/npm-riscv64`; the repository the `patch` links point into |
| `RUYI_SYNC_TARGET_HOME` | variable | no | default `RuyiRepo/RuyiRepo.github.io` |
| `RUYI_SYNC_TARGET_REPO` | variable | no | default `RuyiRepo/ruyirepo` |

The token needs, on **both** target repositories, `Contents: Read and write` and
`Pull requests: Read and write` (a fine-grained PAT) or the `repo` scope (a classic
one). The bot must be a collaborator with write access on both repositories; the
assignee and the reviewers must have access too, or GitHub refuses the request. The
bot cannot be asked to review its own PR - the script drops that entry.

The schedule is written into the workflow: a variable cannot inject a `cron`, so
changing the time means editing `.github/workflows/sync-ruyirepo.yml`.

## Rehearsing, and running by hand

```bash
# what would be published right now, without touching anything
python3 scripts/ruyirepo_sync.py --out-dir .dsh/tmp/sync --no-registry-check

# ... and how it compares with the live repositories
git clone --depth 1 https://github.com/RuyiRepo/RuyiRepo.github.io .dsh/tmp/targets/home
git clone --depth 1 https://github.com/RuyiRepo/ruyirepo .dsh/tmp/targets/repo
python3 scripts/ruyirepo_sync.py --out-dir .dsh/tmp/sync \
  --existing-json .dsh/tmp/targets/home/src/data/npm.json \
  --existing-md .dsh/tmp/targets/repo/data/npm.md \
  --summary .dsh/tmp/sync/summary.md --run-url ""
```

Rehearse a PR against a fork by pointing `RUYI_SYNC_TARGET_HOME` /
`RUYI_SYNC_TARGET_REPO` at it and dispatching the workflow with `dry_run: true`
first. `scripts/ruyirepo_pr.sh --dry-run` prints the branch name, the diffstat and
stops.

Dispatch inputs:

| input | default | meaning |
| --- | --- | --- |
| `dry_run` | `false` | generate and compare, print, but push nothing |
| `target` | `both` | `home`, `repo` or `both` |
| `close_stale` | `false` | close the bot's previous unmerged PR after opening this one (the script's own flag is `--close-stale`) |

## What the generator decides

* a package counts as riscv64 when a publish target says `cpu: riscv64`, when it
  depends on a riscv64 platform package, or when what it stages/overlays is a
  `linux-riscv64` path; otherwise it is `noarch`;
* `arch` is `riscv64_glibc` or `riscv64_musl`, from the recipe's `libc` or from the
  prebuild directory name;
* `base` is the *upstream* baseline tarball (`npm_publish[].base.url`, or npm's own
  URL convention when the recipe does not declare one - rolldown's wrapper does not);
  for a package split into a wrapper plus per-platform bindings, the row is the
  wrapper's, because the bindings have no upstream tarball (theirs is 404 on npm);
* `patch` links the recipe's `upstream/*.patch` files on the source repository's
  `main`; a recipe with no upstream increment writes `-` in both files;
* one row per version, because `base` and `patch` belong to a version;
* every version is checked against the read registry
  (`https://forgestash.artifact.yuantu.ac.cn/repository/npm-riscv-group`): a version
  the registry does not serve is **dropped and named** in the PR body, while a lookup
  that *fails* only marks the package unchecked - a flaky registry must not delete
  rows silently.

## When something is wrong

| symptom | what happened |
| --- | --- |
| the job failed in `generate` | a recipe did not validate, or the generated document failed its own schema check; nothing was pushed, so the target repositories are untouched |
| `Not published yet` in the PR body | `packages/` has a recipe whose version the read registry does not serve; publish it, or the row stays out |
| `Registry check failed (entries kept unchecked)` | the lookup could not answer (network, credentials, npm cache); the rows were kept - fix the lookup, do not edit the file |
| `jsons: invalid` / a red schema message | never merged: the generator refuses to write an invalid document at all |
| the file is missing in the target repository | first run: the PR creates it, and the body says so |
| PRs piling up | expected: one a day, and the body names the one it supersedes. `close_stale` closes the previous one when you want a single open PR |

## Changing the shape

Both files are snapshots in `tests/golden/ruyirepo/`. If a change is meant to alter
what gets published, regenerate deliberately and read the diff:

```bash
python3 tests/regen_ruyirepo_golden.py && git diff -- tests/golden/ruyirepo
```

The generator also validates its own output (`problems_with_document`) and the
workflow refuses to publish anything the check rejects.
