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
instead of opening a branch with no commits - GitHub refuses such a PR. A file the
target repository does not have yet counts as a change, not as "no difference": it
is staged before the comparison, because `git diff` alone cannot see an untracked
file and would have reported the first run as a no-op.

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
one). Assigning the PR is an *issue* field, so a fine-grained token also needs
`Issues: Read and write`; without it the PR still opens and the log says
`could not apply assignee <login>: ...` with gh's own reason. The bot must be a
collaborator with write access on both repositories; the assignee and the reviewers
must have access too, or GitHub refuses the request. The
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
first. `scripts/ruyirepo_pr.sh --dry-run` prints the branch name and the diffstat,
pushes nothing, and then answers the question a rehearsal is really asked:

```
[pr] the token can push to RuyiRepo/RuyiRepo.github.io
[pr] the token can read pull requests in RuyiRepo/RuyiRepo.github.io
```

Those two lines are read-only probes (`gh api repos/<target> --jq .permissions.push`
and `gh pr list`), and they cover what a real run needs beyond generating a file:
the token's write access and its pull request access. A `::warning::` there means
tomorrow's run would fail at `git push` or at `gh pr create`. What a dry run
cannot prove is that `Pull requests: write` is granted on a fine-grained token -
only a real PR shows that.

Dispatch inputs:

| input | default | meaning |
| --- | --- | --- |
| `dry_run` | `false` | generate and compare, print, but push nothing |
| `target` | `both` | `home`, `repo` or `both` |
| `close_stale` | `false` | close the bot's previous unmerged PR after opening this one (the script's own flag is `--close-stale`) |

## What the generator decides

* a package counts as riscv64 when a publish target says `cpu: riscv64`, when it
  depends on a riscv64 platform package, when `.stat` declares `variants:`, or when
  what it stages/overlays is a `linux-riscv64` path; otherwise it is `noarch`;
* `arch` is a **list** of ABI names, because one version can now ship more than one
  binary (`["riscv64_glibc"]`, `["riscv64_glibc", "riscv64_musl"]`). It comes from
  `.stat` `variants` first, then from a publish target's `libc`, then from a libc tag in
  the file names the recipe stages (`pkg.glibc.node` / `pkg.musl.node`,
  `...riscv64-gnu.node` / `...riscv64-musl.node`) - never from a directory suffix, since
  node-gyp-build does not read one (measured 2026-12-02);
* the order is fixed, glibc before musl, and a single ABI is still a list: the column
  has one shape, so adding musl does not rewrite the file (A17);
* `base` is the *upstream* baseline tarball (`npm_publish[].base.url`, or npm's own
  URL convention when the recipe does not declare one - rolldown's wrapper does not);
  for a package split into a wrapper plus per-platform bindings, the row is the
  wrapper's, because the bindings have no upstream tarball (theirs is 404 on npm);
* `patch` links the recipe's `upstream/*.patch` files on the source repository's
  `main`; several increments share one cell joined with `, `; a recipe with no upstream
  increment writes `-` in both files;
* one row per version, because `base` and `patch` belong to a version;
* every version is checked against the read registry
  (`https://forgestash.artifact.yuantu.ac.cn/repository/npm-riscv-group`): a version
  the registry does not serve is **dropped and named** in the PR body, while a lookup
  that *fails* only marks the package unchecked - a flaky registry must not delete
  rows silently. And if the registry says "not published" for **every** recipe, the
  run refuses instead of publishing an empty list, because that would delete every
  row in both target repositories; a run that cannot publish anything is not a run
  worth trusting.

## Readiness checklist before the first scheduled run

The schedule pushes on its own; there is no dry-run mode to forget. It fails only
for configuration reasons, and each of them is visible in a rehearsal or in a red
run. In order:

1. the workflow file is on the **default branch** - `schedule` and
   `workflow_dispatch` do not exist until it is, and after 60 days without
   repository activity GitHub disables the schedule;
2. `RUYI_SYNC_TOKEN` exists as a secret (a missing secret reaches the job as an
   empty string, so the run fails at the identity check rather than silently);
3. `RUYI_SYNC_BOT_NAME`, `RUYI_SYNC_BOT_EMAIL`, `RUYI_SYNC_ASSIGNEE` exist as
   variables;
4. the bot is a collaborator with write access on **both** target repositories;
5. the assignee and any reviewer can see both target repositories.

A dispatch with `dry_run: true` checks 1-4 for both targets in about a minute and
prints a warning for whatever is missing. That is the rehearsal to run before
trusting the schedule.

## When something is wrong

| symptom | what happened |
| --- | --- |
| the job failed in `generate` | a recipe did not validate, or the generated document failed its own schema check; nothing was pushed, so the target repositories are untouched |
| `Not published yet` in the PR body | `packages/` has a recipe whose version the read registry does not serve; publish it, or the row stays out |
| `Registry check failed (entries kept unchecked)` | the lookup could not answer (network, credentials, npm cache); the rows were kept - fix the lookup, do not edit the file |
| `jsons: invalid` / a red schema message | never merged: the generator refuses to write an invalid document at all |
| the file is missing in the target repository | first run: the PR creates it, and the body says so |
| PRs piling up | expected: one a day, and the body names the one it supersedes. `close_stale` closes the previous one when you want a single open PR |
| `could not apply assignee <login>: Resource not accessible` | the token cannot assign: a fine-grained PAT is missing `Issues: Read and write` (the PR is open and fine, only the assignee is missing) |
| `could not apply assignee <login>: Assignee has no access to repository` | that login cannot see the target repository: add it as a collaborator |
| `could not apply label automation/npm-sync` | the target repository does not define that label; harmless |

## Changing the shape

Both files are snapshots in `tests/golden/ruyirepo/`. If a change is meant to alter
what gets published, regenerate deliberately and read the diff:

```bash
python3 tests/regen_ruyirepo_golden.py && git diff -- tests/golden/ruyirepo
```

The generator also validates its own output (`problems_with_document`) and the
workflow refuses to publish anything the check rejects.

### How the two files differ on purpose

`npm.json` carries the raw URL; `npm.md` carries `[filename](url)`. The JSON is read by
programs, so a link there would be noise they would have to parse; the markdown is read
by people, and a raw URL in a table cell makes every row wide enough to scroll sideways
and hides the one thing a reader wants to scan - the name and the version (A17, Q13).

* the link label is the file name, so the cell still says which artifact it points at;
* several patches in one cell are `[a](u1), [b](u2)` - a second row per patch would break
  the one-row-per-version rule (Q14);
* a `)` or a space inside a URL is percent-encoded before it goes into the link, because
  a bare `)` ends the target and turns the rest of the row into extra columns (Q15);
* the table is padded to the *rendered* cell, so the separator row stays the same width
  as the rows it separates. Padding by the label alone looks narrower but leaves a
  ragged file, and the file is read in more diffs than browsers.
