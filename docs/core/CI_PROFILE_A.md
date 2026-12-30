# CI Profile A: how the suite runs

Profile A is the `profile-a` job of `.github/workflows/vnx-ci.yml`
(`.github/workflows/vnx-ci.yml:9-10`). Since D4 (#2361) a **heavy** run is two
pytest phases followed by a required completeness step; a **light** (docs-only)
run still stops after four stdlib doc tests (`.github/workflows/vnx-ci.yml:90-112`).
This note describes what `main` does now. It decides nothing new.

## How a heavy run takes shape

The prelude is one composite action shared with the nightly serial truth, so
both run against the same pinned tools and layout
(`.github/workflows/vnx-ci.yml:52-54`). The suite step
(`.github/workflows/vnx-ci.yml:77`) calls one selection script,
`scripts/ci/profile_a_pytest_args.sh`; the workflow holds no second copy of the
pytest arguments (`.github/workflows/vnx-ci.yml:126`).

- **Serial phase** (`.github/workflows/vnx-ci.yml:145-152`) runs `serial.args`:
  the entries of `scripts/ci/serial_tests.txt` in one process with xdist off —
  `-q <the entries> -p no:xdist -p no:cacheprovider --timeout=180 -k
  "<quarantine>" <--ignore from test_exclusions.txt>`
  (`scripts/ci/profile_a_pytest_args.sh:241-242`). With an empty list the phase
  is skipped and an inactive serial manifest is written instead
  (`.github/workflows/vnx-ci.yml:136-143`).
- **Parallel phase** (`.github/workflows/vnx-ci.yml:154-161`) runs
  `parallel.args`: the whole-tree selection with `-q`, `-p no:cacheprovider`,
  `--timeout=180`, the `-k` quarantine and the `--ignore` list from
  `scripts/ci/test_exclusions.txt`, plus `--ignore` for every serial file entry
  and `--deselect` for every serial nodeid entry, then
  `-n 4 --dist loadfile --no-loadscope-reorder --max-worker-restart=0`
  (`scripts/ci/profile_a_pytest_args.sh:244-246`). The worker count and the
  per-test timeout are `scripts/ci/profile_a_pytest_args.sh:61-63`; the shared
  base vector is assembled at `scripts/ci/profile_a_pytest_args.sh:269`.
- Both phases write a JUnit XML and a collection manifest **from the same
  pytest process** (`scripts/ci/profile_a_run_phase.sh:111-115`). The XML and
  manifest are uploaded as `profile-a-evidence`, also when the suite is red
  (`.github/workflows/vnx-ci.yml:196-205`).

### The required completeness step

`Check the xdist completeness (required)` (`.github/workflows/vnx-ci.yml:168-186`)
runs only when both phases succeeded, and has no `continue-on-error`: it is a
required check of the job. It runs
`scripts/ci/check_xdist_parity.py completeness` over this run's own two
manifests and the recorded skip set, comparing the run with itself rather than
with a serial reference. It fails on any of these differences
(`scripts/ci/check_xdist_parity.py:138-144`):

- `not_run` — a collected test the run never executed
  (`scripts/ci/check_xdist_parity.py:933-934`);
- `run_more_than_once` — a test executed twice in one phase, or in both phases
  (`scripts/ci/check_xdist_parity.py:927-932`, `scripts/ci/check_xdist_parity.py:940-942`);
- `partition` — a test (or a collection outcome) present in both phases
  (`scripts/ci/check_xdist_parity.py:924-926`);
- `collection_outcome_failed` — a file that errored during collection
  (`scripts/ci/check_xdist_parity.py:935-939`);
- `unexpected_skip` — a skip whose key is not in
  `scripts/ci/xdist_expected_skips.txt`
  (`scripts/ci/check_xdist_parity.py:943`).

Exit codes (`scripts/ci/check_xdist_parity.py:998-999`): **0** complete, **1**
incomplete (at least one difference listed above), **2** invalid evidence — a
manifest or XML missing, empty or unparsable, a tool-version mismatch, a
malformed field or a stale run stamp. Exit 2 is not "probably fine": the
evidence cannot be read, so the job fails closed instead of claiming
completeness. See the module contract at
`scripts/ci/check_xdist_parity.py:26-40`.

### The job timeout

The job's bound is
`timeout-minutes: ${{ vars.VNX_CI_XDIST == '0' && 80 || 38 }}`
(`.github/workflows/vnx-ci.yml:34`). D4 derived the xdist branch from the merge
window it landed on: `xdist_parity_history.py --last-d3-merge 983c944f` read 23
in-window runs, all exit 0, and the longest shadow suite wall time was 1134 s
(run 41827919472 on 65b7aa65, 2026-11-04); 2 x 1134 s = 2268 s = 37.8 minutes,
rounded up to 38 (`.github/workflows/vnx-ci.yml:20-33`). The serial branch keeps
80 because that shape measured 52, 52 and 54.8 minutes on `main` (same comment).

### What the job runs after the pytest phases

After the evidence upload the job runs seven guards
(`.github/workflows/vnx-ci.yml:207-316`): the side-door exhaustiveness audit,
the central-mode path gate, the out-of-repo symlink guard, the docs file:line
reference guard, the retired paths guard, the architecture doc drift guard and
the status vocabulary drift guard. The symlink, docs file:line, retired paths,
architecture doc drift and status vocabulary guards each have a second step
that runs the guard's own unit tests.

The function-size ratchet and the function-size tree check are not part of this
job. They run in `lint-patterns` (`.github/workflows/vnx-ci.yml:625`,
`.github/workflows/vnx-ci.yml:689` and `.github/workflows/vnx-ci.yml:700`).

### `Red on base` is a separate workflow

`Red on base` (`.github/workflows/red-on-base.yml:16-17`, release v1.8.0) is a
workflow of its own, not a job of `vnx-ci.yml`. It also runs when a PR
description is edited (`.github/workflows/red-on-base.yml:11-13`, `types` includes `edited`), and a
body edit must not re-enter `VNX CI`. It runs the test files a PR adds or
changes against the merge base and against the head and rules per claimed test
(`docs/core/11_RECEIPT_FORMAT.md`, section on CI red-on-base). It is not a
required check on `main`. The verdict is uploaded as the artifact
`red-on-base-verdict`.

## The serial list and its entry rule

`scripts/ci/serial_tests.txt` is the list of tests the parallel phase must not
run. It is currently empty: comments only, so the serial phase is inactive.

An entry is added only for a triaged xdist finding that **cannot** be made
worker-safe, and it carries its reason and OI on the same line
(`scripts/ci/serial_tests.txt:9-13`):

- a **file** entry (`tests/<path>.py`) is passed to the parallel phase as
  `--ignore`, so no worker imports the file. Only a file entry isolates
  **import-time** state (`scripts/ci/serial_tests.txt:13-16`);
- a **nodeid** entry (`tests/<path>.py::<Class>::<test>[<param>]`) is passed as
  `--deselect`. Its file is still imported by every worker, so it isolates the
  test's **run-time** state only (`scripts/ci/serial_tests.txt:17-20`).

Every entry must match exactly — a file entry must exist, must not be excluded
by `scripts/ci/test_exclusions.txt` and must collect at least one test; a nodeid
entry must be exactly one collected nodeid and no prefix of another
(`scripts/ci/serial_tests.txt:21-27`). The args script enforces this by
collecting the entries before emitting the vectors
(`scripts/ci/profile_a_pytest_args.sh:155-182`) and refusing the whole list with
exit 2 when an entry collects nothing
(`scripts/ci/profile_a_pytest_args.sh:189`) or prefixes more than one nodeid
(`scripts/ci/profile_a_pytest_args.sh:199`). Duplicates and a nodeid inside a
file that is itself an entry are refused too
(`scripts/ci/profile_a_pytest_args.sh:133`,
`scripts/ci/profile_a_pytest_args.sh:146`).

**What an entry costs.** Its tests run in the serial phase, before any worker
starts, so their wall time is not parallelised; a file entry additionally
removes the whole file from the parallel selection, and every entry makes the
args script run one extra `--collect-only` over the serial entries
(`scripts/ci/profile_a_pytest_args.sh:155-182`). That is why the list stays
empty until triage proves an entry is necessary.

## The skip set

`scripts/ci/xdist_expected_skips.txt` is the set of skips the completeness step
accepts. It was written from the last measurable run of the cutover window:
VNX CI run 41119890499, head 75011469, 2026-10-30, artifact
`profile-a-evidence` of its serial Profile A
(`scripts/ci/xdist_expected_skips.txt:3-11`). That run recorded 50 skips and no
collection-time skip; two keys were added afterwards, one by the D4 round of
OI-2518 and one by OI-2564 (PR #2449), which brings the file to 52 keys
(same header). The entry rule is one key per line — a test nodeid or a
collection-skipped file — with the reason after `#`
(`scripts/ci/xdist_expected_skips.txt:13-18`).

After the switch, a skip that is not in this file is an `unexpected_skip`
difference and fails the required step
(`scripts/ci/check_xdist_parity.py:943`). A PR that adds a legitimate skip adds
its key and reason here in the same PR
(`scripts/ci/xdist_expected_skips.txt:19-23`). A recorded key that stops
skipping is not a difference: it is more coverage
(`scripts/ci/xdist_expected_skips.txt:23-24`). The file is not part of the
selection fingerprint — it changes what is accepted, never what pytest selects
(`scripts/ci/xdist_expected_skips.txt:24-26`).

## The triage rule

A red parallel phase with a green serial phase is the signal. Triage never
discards the difference; it decides where it goes. First rerun the failing
nodeid 5 times serially, alone with its own file; then rerun the whole shape
(both phases, all workers) 3 times on the same SHA — a single-file rerun cannot
reproduce a cross-worker race. Then:

- **fails serially at least once** — a pre-existing flake, not an xdist finding.
  It gets an OI and goes through the existing exclusion practice in
  `scripts/ci/test_exclusions.txt`, which changes the selection fingerprint.
- **stable serially, fails under the shape** — an xdist finding. Fix it
  (worker-safe tmp path, no fixed port, no shared file, no import-time state).
- **stable serially, not reproduced under the shape** — still an xdist finding:
  an intermittent race is the failure mode this shape exists for. It gets an OI
  on a watch list, and is closed only by a repair with a red run or by an entry
  in `scripts/ci/serial_tests.txt`.

When a repair is not possible, serialise it under the entry rule above. The
numbers (5 serial reruns, 3 shape reruns) are the track plan's triage section;
the operational form of the rule is `scripts/ci/serial_tests.txt:9-12`.

## The way back to serial

`vars.VNX_CI_XDIST=0` is the one-variable rollback. It is a GitHub Actions
repository variable, read by the workflow as `vars.VNX_CI_XDIST`
(`.github/workflows/vnx-ci.yml:86`) and by the args script as
`${VNX_CI_XDIST:-1}` (`scripts/ci/profile_a_pytest_args.sh:256`); it is set in
the repository's Actions settings, not in a file in the tree.

With `0`, the args script emits only `full.args`, the whole-tree serial vector
(`scripts/ci/profile_a_pytest_args.sh:269-271`); Profile A sees that file and
runs one serial phase, writing the same JUnit XML and collection manifest as
before (`.github/workflows/vnx-ci.yml:127-134`). The selection itself does not
change: same tests, same `test_exclusions.txt` ignores, same `-k` quarantine,
same 180 s per-test timeout. The only other thing that follows the variable is
the job's own bound, 80 instead of 38
(`.github/workflows/vnx-ci.yml:34`), because the serial shape is the slower one.
A value other than `0` or `1` is refused with exit 2
(`scripts/ci/profile_a_pytest_args.sh:256-260`).

## The nightly serial truth

`.github/workflows/vnx-ci-serial-truth.yml` keeps the serial measurement after
the switch. It runs on a schedule (`cron: "23 3 * * *"`) and on manual
dispatch, always the full sweep with no light/heavy classifier.

It has **six jobs** (`shard-shape` is a matrix of eight):

1. `serial-truth` — the full serial sweep with `VNX_CI_XDIST: "0"`, limit 300
   minutes: one process over the whole tree, about 140 minutes on 28-12.
2. `xdist-shape` — the same two-phase shape as Profile A, with
   `VNX_CI_XDIST: "1"`, limit 70 minutes (longest measured round 33 min 39 s).
3. `shard-shape` — the eight Profile A shards, limit 26 minutes each.
4. `excluded-tests` — the tests on the exclusion list, limit 30 minutes.
5. `parity` — compares `serial-truth` with `xdist-shape` through
   `check_xdist_parity.py compare`, records the verdict, and on a difference
   fails and opens or comments on **one issue labelled `xdist-parity`**.
6. `shard-parity` — the same steps for `serial-truth` against the shards.

`serial-truth` and `xdist-shape` write a `::warning` and a step summary line when
their test time is above 75% of the limit, or when a duration is not there. This
never fails the job.

The issue step creates the `xdist-parity` label itself. When that fails, the
issue is opened without it; an open issue is found by label, then by its fixed
title. `parity` and `shard-parity` can run at the same moment: both may then
find no open issue and each open one. Later nights comment on one of them.

Every job carries `if: github.ref == 'refs/heads/main'`.

**Why its name is not "VNX CI".** `merge_preflight_ci_check` and
`pre_merge_gate` select runs by the workflow name "VNX CI"
(`scripts/lib/merge_preflight_ci_check.py:93`, `scripts/pre_merge_gate.py:76`),
and `closure_verifier` and `gate_executor` read every check run of a PR's head
(`scripts/closure_verifier.py:218-219`, `scripts/lib/gate_executor.py:216-219`).
The nightly's check runs attach to `main`'s commit — a squash merge creates a
new commit that no PR has as its head — so it can never become merge evidence.
The header states the reason and says the D4 tests pin both the workflow name
and the readers' selection.

## Test stability

`scripts/ci/test_stability.py` runs the changed test files (at most 12) and the
files a PR takes off an exclusion, serial or quarantine list, with the flags of
Profile A. An unstable or broken test makes the job `Test stability` red. It runs on
each PR (`.github/workflows/test-stability.yml`), and by hand, on the checked-out
head, with the same command:

```sh
base=$(git merge-base origin/main HEAD)
git diff --name-only --no-renames "$base" HEAD > "$TMPDIR/paths.txt"
python3 scripts/ci/test_stability.py --base "$base" --head "$(git rev-parse HEAD)" --paths-file "$TMPDIR/paths.txt"
```

| Run | What it does | What it looks for |
|---|---|---|
| A | each file alone | a test that needs a neighbour |
| B1-B3 | all files under the workers, order shuffled by a printed seed | order and company |
| C | as B, each process with an empty `.vnx-data/` and `build/`; only when neither is there at the start | leftover folders |
| D | as B, beside one busy process per core | time limits on a busy runner |

Run C only runs when neither `.vnx-data` nor `build` is there at the start, so
run the script in a clean worktree of its own, which no other process may use.

The verdict is one word, the first that fits, and it gives the exit code:

| Verdict | When | Exit |
|---|---|---|
| `unstable` | a test failed in one run and passed in another, not in D alone | 4 |
| `broken` | a test failed wherever it ran | 4 |
| `not_measured` | a run left no whole record, had no empty folders, or its state is unknown or missing | 3 |
| `cut_off` | a run was cut off or never started | 3 |
| `unstable_under_load` | the only failures are tests that failed in D alone and passed elsewhere | 0 |
| `partial` | all runs done, but a file was left out or gave no passing or failing test | 0 |
| `stable` | the rest | 0 |
| `nothing_to_run` | no file selected and none left out (written by `--select-only`) | 0 |

`unstable_under_load` only warns, because nobody has counted yet how often a failure
under load alone is a false alarm. Exit 2: the script could not do its work.

The PR check shows: exit 0 passes (read the verdict), exit 4 fails as "Test stability:
<verdict>", exit 3 fails as "Not measured", exit 2 or any other code fails as "Test
stability did not run".

**Repeat a failure:** paste the printed command in the repository root, with a
`python3` that has the tools of `scripts/ci/profile_a_constraints.txt`. The
command of run C makes `.vnx-data/` and `build/` and stops when one is there:
run it in a clean worktree of its own, and remove the new ones afterwards.

### Open findings

`scripts/ci/test_stability_memory.py` remembers an unstable test and repeats it.
The job `Test stability` reads the open findings, repeats them (also on a push that
changes no test) and records what stays open. A branch from before the program does
not hold it: the job warns and runs without memory.

A red job: repair the test and push; or put it on `scripts/ci/test_exclusions.txt`
with an item; or, when the summary says that the read failed, press rerun.

The record is the last line a run of `record` prints: `test-stability-record: ` and
one line of JSON with `pr`, `head`, `unread` and `open`. A finding in `open` is
`test` (node id), `shape` (`A`, `B`, `C` or `D`, the first run that failed), `files`
(the files of that run) and `since` (the head that found it).

| Subcommand | What it does |
|---|---|
| `read --repo --branch --pr --run-id --attempt --output` | the open findings of the job logs of earlier attempts |
| `again --root --head --open --output [--times 30] [--budget-seconds 1800]` | repeats them, company and shape as they were |
| `record --pr --head --report --open --again --output` | what stays open, a table in the job summary (none when nothing is open or new and the memory was read whole), the record |

By hand, in a clean worktree, with a file you write yourself:

```sh
cat > "$TMPDIR/open.json" <<'JSON'
{"open": [{"test": "tests/test_x.py::test_y", "shape": "B", "files": ["tests/test_x.py"], "since": "hand"}]}
JSON
python3 scripts/ci/test_stability_memory.py again --head "$(git rev-parse HEAD)" --open "$TMPDIR/open.json" --output "$TMPDIR/again.json"
```

`read` writes a state: `ok`, `expired` (a log is gone) or `read_error` (a rerun of
the job repairs it). `again` gives each finding a word: `red` (one test of the
company failed, whichever), `cleared` (all repeats green), `removed`, `excluded` (on
`test_exclusions.txt`) or `cut_off` (not all repeats were done, or the named test was
skipped). `read` names a completed job without steps (cancelled before it got a
runner, so it has no log) under `without_record`. Only `cleared`, `removed` and `excluded` close a finding. `record` exits 4
when a repeat stayed red, also on the head that found it, else 3 when `unread` is true or a
finding is `cut_off`, else 0. Thirty repeats miss a test that fails 1 in 30 times in
36% of the cases.
