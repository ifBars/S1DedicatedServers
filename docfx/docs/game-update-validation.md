# Game update investigations and publication checks

The archive watcher provides early warnings. Automated checks establish that our
regression harnesses and builds pass; neither establishes live-game compatibility.

## Archive watcher

`Investigate Game Archive Updates` runs daily at 09:23 UTC on the default branch.
It can also be dispatched manually, with dry-run enabled by default. Scheduling
starts only after the workflow reaches the default branch. No upstream webhook,
additional secret, or game installation is required.

`.github/archive-watch.json` tracks `alternate` and `alternate-beta` independently.
The initial baselines are the archive heads inspected when introducing the watcher,
not claims that those game builds have passed compatibility testing.

### What a report contains

For every archive revision after the baseline, the watcher:

1. Parses the stripped declarations of every changed game file before and after
   the revision and diffs them member by member (added, removed, signature changed,
   overload added). Types are matched by full name and generic arity across all
   changed files, so a declaration that moved to another file is not reported as
   removed.
2. Builds a static index of how the mod (`mod_sources` in the config) uses game
   types: Harmony patch targets (including class-level `[HarmonyPatch(typeof(T))]`
   with method-level names), `___field` injections, typed reflection lookups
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

Issues are titled with the branch, game version and impact counts, and labelled
`game-update` plus `game-update: breaking` when 🔴 items exist (labels are created
on first use). Bodies are compacted to fit GitHub's size limit. The complete,
uncompacted report for every investigation is uploaded as the `game-update-reports`
workflow artifact; the step summary repeats the size-limited issue bodies and may
omit later reports when it reaches its own limit.

Every archive version commit produces an investigation, even without mod impact.
Other commits trigger only when they affect types the mod uses or a focus area.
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
| `branches` | Archive branch to last accounted-for revision. |
| `archive_root`, `game_namespace`, `il2cpp_prefix` | Archive layout and game namespace mapping. |
| `mod_sources` | Mod source folders to index (`obj`/`bin` are skipped). |
| `labels`, `breaking_label` | Issue labels. |
| `focus_areas` | Named subsystems: `paths` (glob patterns, `*` also matches `/`), `notes` and `checks` copied into the report as checklist items. |

Add a focus area when a subsystem needs manual checks beyond a build and the
regression suite. You do not need to list files the mod uses: the index finds them.

### Deduplication and baselines

An embedded branch/revision marker deduplicates against all open and closed issues.
Closing an investigation leaves it closed; reruns recover partial publication
without duplicating previously created issues. Do not remove these markers. Runs
are serialized. API, fetch, or ancestry errors fail the workflow rather than
silently advancing a cursor. Branch history rewrites require maintainer review.

History is replayed from the checked-in baseline, so missed schedules do not lose
updates and no disposable Actions cache is used as authoritative state. Baselines
may be advanced in a reviewed PR after all intervening revisions are accounted for.
Do not advance them to suppress an uninvestigated update.

### Previewing and replaying

A manual dispatch accepts `branch` to inspect one archive branch, and, for dry runs
only, `from_revision` to replay starting at an older archive revision; that revision
itself is included in the replay. Replays also re-render revisions that already have
issues, which is useful for previewing the report for a past update. Results appear
in the step summary and artifact. The artifact report is written before its issue is
created and is never compacted.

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
python -m unittest discover -s tests/ArchiveWatcherTests -v
./scripts/ci/Run-RegressionTests.ps1
$env:GH_REPO = 'ifBars/S1DedicatedServers'
$env:WATCH_DRY_RUN = 'true'
$env:WATCH_REPORT_DIR = 'archive-watch-reports'   # optional: write full reports
# Optional replay of a past update:
# $env:WATCH_BRANCH = 'alternate'; $env:WATCH_FROM = '<archive revision>'
python scripts/ci/archive_watch.py
```

The dry run reads GitHub with the authenticated `gh` CLI and prints proposed issues
without posting them. The scheduled workflow uses its scoped `GITHUB_TOKEN`.

## Investigation evidence

Before closing an investigation, record the game version, private assembly
revisions, proposed mod commit, automated run links, and disposition of relevant
changes. Refresh assembly repositories deliberately: passing builds against older
assemblies do not establish support for the newly archived game.

Live game testing is not available in CI and is not a publication prerequisite.
Record it as not performed unless separately verified. In particular, stub-based
console tests cannot detect native IL2CPP getter bypass or Unity focus callbacks.
Local console checks should use the actual input action, not directly invoke the
getter or `SetIsOpen`, and cover open/close/reopen, denied and revoked permissions,
pause and reconnect on both runtimes. An open investigation is a tracking item,
not an automatic release veto or a confirmed defect.
