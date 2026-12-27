# Game update investigations and publication checks

The archive watcher provides early warnings. Automated checks establish that our
regression harnesses and builds pass; neither establishes live-game compatibility.

## Archive watcher

`Investigate Game Archive Updates` runs daily at 09:23 UTC on the default branch.
It can also be dispatched manually, with dry-run enabled by default. Scheduling
starts only after the workflow reaches the default branch. No upstream webhook,
additional secret, or game installation is required.

`.github/game-update-watch.json` tracks `alternate` and `alternate-beta`. The
initial baselines are the archive heads inspected when introducing the watcher,
not claims that those game builds have passed compatibility testing.

The watcher keeps **one issue per game version**. Every `0.4.8fN` build on either
archive branch belongs to the single `0.4.8` issue:

1. The first build of a version opens *Game update 0.4.8: …*. Its body compares
   the whole version, from the last build of the previous version to the newest
   build.
2. Each later build (`0.4.8f4`, `f5`, …) adds a comment with that build's own
   report, then rewrites the body, build table and title. A closed issue reopens
   only when the new build has 🔴 items; otherwise it stays closed and still gets
   the comment.
3. The first build of the version on `alternate` (the default game branch) says
   in its comment that a release is due, and the issue body keeps that reminder.
   An issue created with that build has no comment; the reminder is only in the
   body.

Ticked checklist items and the text between the `s1ds-game-update-notes` markers
(*Port notes*) survive the rewrites. Anything else edited in the body is replaced,
so keep discussion in comments.

Issues from the earlier per-build watcher (marker `s1ds-archive-watch`) are folded
in on the first run: the oldest open one for the version becomes the version issue,
and the others are closed as duplicates of it, then get a comment pointing to it.
Their builds are not announced again, and a closed issue is not reopened for them.
The version issue lists every earlier issue with its count of unticked checklist
items under *Earlier per-build issues*. Later runs keep closing any earlier issue
that is still open, so a failed close is retried without a second comment.

The workflow calls the shared
[`ifBars/s1-game-update-watcher`](https://github.com/ifBars/s1-game-update-watcher)
action at `@v1`, which S1API uses too; only the configuration differs. Engine
fixes and the watcher's tests live there, including this project's suite, which
runs against a copy of this config (`tests/fixtures/s1ds.json`).

### What a report contains

For every archive revision after the baseline, the watcher:

1. Parses the stripped declarations of every changed game file before and after
   the revision and diffs them member by member (added, removed, signature changed,
   overload added). Types are matched by full name and generic arity across all
   changed files, so a declaration that moved to another file is not reported as
   removed.
2. Builds a static index of how the mod (`mod_sources` in the config) uses game
   types: Harmony patch targets (including class-level `[HarmonyPatch(typeof(T))]`
   with method-level names, and separate type, name and parameter-type annotations
   on one method, merged as Harmony does; a target with parameter types is not
   made ambiguous by a new overload), `___field` injections, typed reflection lookups
   (`AccessTools.*`, `typeof(T).GetMethod(...)`, `SafeReflection.Find*`),
   `nameof(T.Member)`, qualified member access through `using` aliases of types
   and namespaces (`S1Persistence.LoadManager`), namespace imports, and
   `Il2CppScheduleOne` names.
3. Cross-references the two and classifies each changed game type the mod uses:

| Severity | Meaning |
|---|---|
| 🔴 Likely needs mod changes | A member the mod patches, reflects on or references directly was removed or changed, a new overload makes a name-only Harmony target or reflection lookup ambiguous, or a used type no longer exists. |
| 🟠 Needs review | A patched type changed elsewhere, or a changed member's name appears as a string or member access in a file using the type (heuristic). |
| 🟡 Referenced, low risk | A used type changed, but not in members the mod is known to use. |

Each entry links the upstream file diff and the mod files that use the type, lists
the members the mod patches (marking unchanged ones), and shows the declaration
changes. The report also lists configured **focus areas** that changed, with their
extra manual checks, counts of unreferenced changes by game area, and newly added
game files, which are where new systems the server may need to support appear.

Issues are titled with the game version, the whole-version impact counts and the
latest build, and labelled `game-update` plus `game-update: breaking` when 🔴 items
exist (labels are created on first use and only ever added). Bodies and comments
are compacted to fit GitHub's size limit. The complete, uncompacted version report
and every per-build report are uploaded as the `game-update-reports` workflow
artifact.

Every archive version commit is announced, even without mod impact. Other commits
join the running version and are announced only when they change types the mod
uses (any severity, including 🟡) or a focus area.
The watcher never executes archive code or copies commit text other than the
version number. It analyses the mod source at the commit the workflow runs on.

### Limits of the analysis

Archive files are stripped Mono declarations: unchanged declarations do not prove
unchanged method bodies, assets, or IL2CPP behaviour. Usage matching is static and
heuristic. It cannot resolve types reached only through runtime strings built
from variables, and a member name shared by unrelated types can produce 🟠 noise.
Treat the report as a prioritised starting point for review, not a verdict.

### Configuration

| Key | Purpose |
|---|---|
| `project`, `marker_prefix`, `legacy_marker_prefix`, `other_changes_hint` | Names and wording used in issues, and the markers of this and the earlier watcher. |
| `branches.<name>.baseline` | Last accounted-for archive revision on that branch. |
| `branches.<name>.channel` | `default` marks the live game branch (release reminder). |
| `branches.<name>.mod_ref` | Optional mod branch to analyse; by default the checked-out commit. |
| `trusted_authors` | Only issues and comments by these accounts count as the watcher's own. |
| `archive_root`, `game_namespace`, `il2cpp_prefix` | Archive layout and game namespace mapping. |
| `mod_sources` | Mod source folders to index (`obj`/`bin` are skipped). |
| `labels`, `breaking_label`, `reopen_on_breaking` | Issue labels and reopening. |
| `checklist` | The issue checklist; `{series}` becomes the game version. |
| `focus_areas` | Named subsystems: `paths` (glob patterns, `*` also matches `/`), `notes` and `checks` copied into the report as checklist items. |

Add a focus area when a subsystem needs manual checks beyond a build and the
regression suite. You do not need to list files the mod uses: the index finds them.

### Deduplication and baselines

Each version issue carries a hidden version marker and a state marker listing the
builds it covers; each build comment carries a build marker. Only markers written
by `trusted_authors` count. Comments are posted before the body is rewritten and
are skipped when their marker already exists, so a rerun after a partial failure
neither loses nor repeats a notification. Do not remove these markers: a version
issue whose state marker is gone stops the run instead of re-announcing builds.
Runs are serialized. API, fetch, or ancestry errors fail the workflow rather than
silently advancing a cursor. Branch history rewrites require maintainer review.

History is replayed from the checked-in baseline, so missed schedules do not lose
updates and no disposable Actions cache is used as authoritative state. Baselines
may be advanced in a reviewed PR after all intervening revisions are accounted for.
Do not advance them to suppress an uninvestigated update. Advancing a baseline
never duplicates a version issue: it is found by its marker.

### Previewing, replaying and refreshing

A manual dispatch accepts `branch` to inspect one archive branch, and, for dry runs
only, `from_revision` to replay starting at an older archive revision, inclusive,
as if no issue existed. `refresh` re-renders existing version issues against the
current mod source without commenting; new builds wait for the next normal run,
and it cannot be combined with `from_revision`. A run limited to one `branch`
still reads the branches of builds the issue already tracks, so the newest build
stays the latest. Dry runs write nothing; results appear in
the step summary and artifact, which is written before any issue is changed.

## Automated publication gate

PR builds and the release workflow call the same `Regression Tests` workflow from
the caller's commit. It runs watcher tests and these game-independent harnesses:

- Persistence, player join bootstrap and console input
- Sleep patch registration/readiness and dedicated runtime policy
- Headless message visibility and loopback public-server status queries

The suite is maintained in `scripts/ci/Run-RegressionTests.ps1`. It stops on a
failed harness. Release creation depends on its successful completion, then builds
all four runtime/side configurations before publishing packages. Docker publication
depends on release creation. This also applies to manual release dispatches; it
does not rely on a green check from an older commit or another branch.

The Build and Test summary fails if either regression or build jobs fail or skip.
Actions logs retain the test output. Repository administrators may additionally
require this summary through branch protection; this change does not alter rulesets.

Run locally from the repository root:

```powershell
python -m unittest discover -s tests/WorkflowGateTests -v
./scripts/ci/Run-RegressionTests.ps1
# Archive watcher dry run, with ifBars/s1-game-update-watcher checked out next to this repo:
$env:GH_REPO = 'ifBars/S1DedicatedServers'
$env:WATCH_DRY_RUN = 'true'
$env:WATCH_REPORT_DIR = 'game-update-reports'   # optional: write full reports
# Optional replay of a past update:
# $env:WATCH_BRANCH = 'alternate'; $env:WATCH_FROM = '<archive revision>'
python ../s1-game-update-watcher/src/game_update_watch.py
```

The dry run reads GitHub with the authenticated `gh` CLI and prints the issue
actions (create, comment, update, close) without performing them. The scheduled workflow uses its scoped `GITHUB_TOKEN`.

## Investigation evidence

Before closing a version issue, record the game version, private assembly
revisions, proposed mod commit, automated run links, and disposition of relevant
changes. Refresh assembly repositories deliberately: passing builds against older
assemblies do not establish support for the newly archived game.

Live game testing is not available in CI and is not a publication prerequisite.
Record it as not performed unless separately verified. In particular, stub-based
console tests cannot detect native IL2CPP getter bypass or Unity focus callbacks.
Local console checks should use the actual input action, not directly invoke the
getter or `Open`/`Close`, and cover open/close/reopen, denied and revoked permissions,
pause and reconnect on both runtimes. An open investigation is a tracking item,
not an automatic release veto or a confirmed defect.
