import importlib.util
import json
import json as _json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('game_update_watch', ROOT / 'scripts/ci/game_update_watch.py')
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)
CONFIG = json.loads((ROOT / '.github/game-update-watch.json').read_text(encoding='utf-8'))
watch.configure(CONFIG)
BOT = {'login': 'github-actions[bot]'}

VERSION = 'Auto-update for version 0.4.8f1 Alternate'
CONSOLE_PATH = 'ScheduleOne-stripped/UI/ConsoleUI.cs'

CONSOLE_BEFORE = '''using UnityEngine;

namespace ScheduleOne.UI;
public class ConsoleUI : MonoBehaviour
{
    [Header("References")]
    public Canvas canvas;
    private static List<string> _commandHistory;
    public bool IsConsoleEnabled {[CompilerGenerated]
        get; [CompilerGenerated]
        private set; }
    public float Opacity { get; set; } = 1f;
    [SyncVar( /*Could not decode attribute arguments.*/)]
    public int Revision;
    private void Awake();
    private void Update();
    public void SetIsOpen(bool open);
    public void Submit(string val);
    public void Submit(string val, bool echo);
    public enum EMode
    {
        Closed,
        Open = 2
    }
}
'''

CONSOLE_AFTER = (CONSOLE_BEFORE
                 .replace('    public void SetIsOpen(bool open);\n', '    public void SetIsOpen(bool open, bool animate = true);\n')
                 .replace('    private void Update();\n', '    private void LateUpdate();\n')
                 .replace('    public Canvas canvas;\n', '    private Canvas _canvas;\n')
                 .replace('        Open = 2\n', '        Open = 2,\n        Locked\n'))

PATCHES = '''#if IL2CPP
using ConsoleUIType = Il2CppScheduleOne.UI.ConsoleUI;
#else
using ConsoleUIType = ScheduleOne.UI.ConsoleUI;
#endif
using HarmonyLib;

namespace DedicatedServerMod.Client.Patches
{
    [HarmonyPatch(typeof(ConsoleUIType), nameof(ConsoleUIType.SetIsOpen))]
    internal static class ConsoleOpenPatch
    {
        private static void Prefix(ConsoleUIType __instance, Canvas ___canvas) { }
    }

    [HarmonyPatch(typeof(ConsoleUIType))]
    internal static class ConsoleTickPatch
    {
        [HarmonyPatch("Update")]
        private static void Postfix() { }
    }
}
'''

MANAGER = '''using ScheduleOne.UI;
using ScheduleOne.PlayerScripts;

namespace DedicatedServerMod.Client.Managers
{
    internal sealed class ConsoleManager
    {
        // ConsoleUI.Awake is mentioned in a comment only and must not count.
        private const string Property = "IsConsoleEnabled";
        internal void Open(ConsoleUI console) => console.SetIsOpen(true);
        internal object Lookup() => AccessTools.Method(typeof(Player), "Ping");
    }
}
'''


def context(revision='a' * 40):
    return watch.Context('owner/archive', 'alternate', revision, 'b' * 40, 'owner/mod', 'c' * 40)


def type_change(name='ScheduleOne.UI.ConsoleUI', namespace='ScheduleOne.UI', members=(),
                status='modified'):
    return watch.TypeChange(name, namespace, CONSOLE_PATH, status, 'h', 'h', list(members))


class DeclarationParsingTests(unittest.TestCase):
    def setUp(self):
        self.types = watch.parse_declarations(CONSOLE_BEFORE)
        self.console = self.types['ScheduleOne.UI.ConsoleUI']

    def test_file_scoped_namespace_and_nested_types(self):
        self.assertEqual({'ScheduleOne.UI.ConsoleUI', 'ScheduleOne.UI.ConsoleUI.EMode'}, set(self.types))
        self.assertEqual('ScheduleOne.UI', self.console['namespace'])
        self.assertIn('EMode', self.console['members'])
        self.assertEqual({'Closed', 'Open'}, set(self.types['ScheduleOne.UI.ConsoleUI.EMode']['members']))

    def test_block_namespace(self):
        types = watch.parse_declarations('namespace A.B\n{\n    public struct S\n    {\n        public int X;\n    }\n}\n')
        self.assertEqual({'X'}, set(types['A.B.S']['members']))

    def test_attributes_comments_and_property_blocks_are_normalized(self):
        members = self.console['members']
        self.assertEqual({'public bool IsConsoleEnabled { get; private set; }'}, members['IsConsoleEnabled'])
        self.assertEqual({'public float Opacity { get; set; } = 1f'}, members['Opacity'])
        self.assertEqual({'public int Revision'}, members['Revision'])
        self.assertEqual({'public Canvas canvas'}, members['canvas'])

    def test_overloads_share_a_name(self):
        self.assertEqual(2, len(self.console['members']['Submit']))

    def test_member_names(self):
        cases = {
            'public static T Get<T>(string id) where T : class': 'Get',
            'public Dictionary<string, int> Map': 'Map',
            'public string Name => base.ItemInstance.Name': 'Name',
            'public void Set(int a = 5)': 'Set',
            'public Item this[int index] { get; }': 'this[]',
            'public static implicit operator Money(float value)': 'operator Money',
            'void IFoo.Bar()': 'Bar',
            'public event Action<int, int> onChanged': 'onChanged',
        }
        for signature, expected in cases.items():
            self.assertEqual(expected, watch.member_name(signature), signature)

    def test_member_level_diff(self):
        changes = watch.diff_declarations(self.types, watch.parse_declarations(CONSOLE_AFTER))
        by_type = {change.name: change for change in changes}
        console = {member.name: member for member in by_type['ScheduleOne.UI.ConsoleUI'].members}
        self.assertEqual('changed', console['SetIsOpen'].change)
        self.assertEqual(['public void SetIsOpen(bool open)'], console['SetIsOpen'].before)
        self.assertEqual('removed', console['Update'].change)
        self.assertEqual('added', console['LateUpdate'].change)
        self.assertEqual('removed', console['canvas'].change)
        self.assertNotIn('Submit', console)
        self.assertEqual('added', {m.name: m for m in by_type['ScheduleOne.UI.ConsoleUI.EMode'].members}['Locked'].change)

    def test_deleted_file_removes_types(self):
        changes = watch.diff_declarations(self.types, {})
        self.assertEqual({'removed'}, {change.status for change in changes})

    def test_generic_arity_keeps_types_separate(self):
        source = ('namespace A;\npublic class Box\n{\n    public void Open();\n}\n'
                  'public class Box<T> : Base<T> where T : class\n{\n    public T Value;\n}\n'
                  'public class Map<TKey, TValue>\n{\n    public class Entry\n    {\n    }\n}\n')
        types = watch.parse_declarations(source)
        self.assertEqual({'A.Box', 'A.Box<>', 'A.Map<,>', 'A.Map<,>.Entry'}, set(types))
        changes = watch.diff_declarations(types, watch.parse_declarations(
            source.replace('    public void Open();\n', '')))
        self.assertEqual(['A.Box'], [change.name for change in changes])
        generic = watch.TypeChange('A.Map<,>.Entry', 'A', CONSOLE_PATH, 'modified')
        self.assertEqual('A.Map.Entry', generic.source_name)
        self.assertEqual('Map.Entry', generic.local_name)

    def test_pure_overload_addition_is_classified_separately(self):
        after = CONSOLE_BEFORE.replace('    public void SetIsOpen(bool open);\n',
                                       '    public void SetIsOpen(bool open);\n'
                                       '    public void SetIsOpen(bool open, int delay);\n')
        changes = watch.diff_declarations(self.types, watch.parse_declarations(after))
        member = changes[0].members[0]
        self.assertEqual(('SetIsOpen', 'overload added'), (member.name, member.change))
        self.assertEqual([], member.before)

    def test_moved_declaration_is_compared_across_files(self):
        moved = 'ScheduleOne-stripped/UI/Console/ConsoleUI.cs'
        before = watch.parse_declarations(CONSOLE_BEFORE, CONSOLE_PATH)
        self.assertEqual([], watch.diff_declarations(before, watch.parse_declarations(CONSOLE_BEFORE, moved)))
        changes = watch.diff_declarations(before, watch.parse_declarations(CONSOLE_AFTER, moved))
        console = {change.name: change for change in changes}['ScheduleOne.UI.ConsoleUI']
        self.assertEqual(('modified', moved, CONSOLE_PATH), (console.status, console.path, console.previous_path))


class ModIndexTests(unittest.TestCase):
    def setUp(self):
        self.index = watch.ModIndex({'Client/Patches/ConsolePatches.cs': PATCHES,
                                     'Client/Managers/ConsoleManager.cs': MANAGER,
                                     'Server/Unrelated.cs': 'namespace X { class Y { void Update() {} } }'})
        self.patches, self.manager, self.unrelated = (
            {f.path: f for f in self.index.files}[path] for path in
            ('Client/Patches/ConsolePatches.cs', 'Client/Managers/ConsoleManager.cs', 'Server/Unrelated.cs'))

    def test_references_via_alias_import_and_il2cpp_prefix(self):
        console = type_change()
        self.assertEqual({self.patches, self.manager}, set(self.index.referencing(console)))
        self.assertEqual({'ScheduleOne.UI.ConsoleUI'}, self.patches.aliases['ConsoleUIType'])

    def test_import_alone_does_not_reference_unused_types(self):
        self.assertEqual([], self.index.referencing(type_change('ScheduleOne.UI.PauseMenu')))

    def test_harmony_targets_including_class_level_attribute(self):
        uses = self.patches.uses(type_change())
        harmony = {use.member for use in uses if use.kind == 'harmony'}
        self.assertEqual({'SetIsOpen', 'Update'}, harmony)
        self.assertTrue(self.patches.patches(type_change()))
        self.assertFalse(self.manager.patches(type_change()))

    def test_field_injection_and_reflection(self):
        injected = {use.member for use in self.patches.uses(type_change()) if use.kind == 'field-injection'}
        self.assertEqual({'canvas'}, injected)
        player = type_change('ScheduleOne.PlayerScripts.Player', 'ScheduleOne.PlayerScripts')
        self.assertIn(watch.ModUse('reflection', 'Ping', 'Client/Managers/ConsoleManager.cs'),
                      self.manager.uses(player))

    def test_field_injection_belongs_to_its_own_patch_target(self):
        source = '''using WheelType = ScheduleOne.Vehicles.Wheel;
using ManagerType = ScheduleOne.Weather.EnvironmentManager;
using HelperType = ScheduleOne.Weather.Helper;
using HarmonyLib;

namespace DedicatedServerMod.Shared.Patches
{
    [HarmonyPatch(typeof(WheelType), "Awake")]
    internal static class WheelAwakePatches
    {
        private static void Postfix(object ____settings) { }
    }

    [HarmonyPatch(typeof(ManagerType), "BlendWeatherProfiles")]
    internal static class BlendPatches
    {
        private static void Prefix(object ____activeWeatherVolumes) { }
    }

    [HarmonyPatch]
    internal static class DynamicPatches
    {
        private static System.Reflection.MethodBase TargetMethod() => null;
        private static void Prefix(object ___unresolved) { }
    }
}
'''
        mod_file = watch.ModIndex({'Shared/Patches/WeatherPatches.cs': source}).files[0]

        def injected(name, namespace):
            return {use.member for use in mod_file.uses(type_change(name, namespace))
                    if use.kind == 'field-injection'}
        self.assertEqual({'_settings'}, injected('ScheduleOne.Vehicles.Wheel', 'ScheduleOne.Vehicles'))
        self.assertEqual({'_activeWeatherVolumes'},
                         injected('ScheduleOne.Weather.EnvironmentManager', 'ScheduleOne.Weather'))
        self.assertFalse(any(use.member == 'unresolved' for use in mod_file.uses(
            type_change('ScheduleOne.Weather.Helper', 'ScheduleOne.Weather'))))

    def test_name_only_patch_does_not_inherit_another_class_target(self):
        source = '''using WheelType = ScheduleOne.Vehicles.Wheel;
using HarmonyLib;

namespace DedicatedServerMod.Shared.Patches
{
    [HarmonyPatch(typeof(WheelType)), HarmonyPriority(Priority.First)]
    [HarmonyPatch("Awake")]
    internal static class WheelAwakePatches
    {
        private static void Postfix(object ____settings) { }

        [HarmonyPatch("OnWeatherChange")]
        private static void Prefix() { }
    }

    [HarmonyPatch("Unresolved")]
    internal static class UnresolvedPatches
    {
        private static void Prefix(object ____other) { }
    }

    internal static class MethodLevelPatches
    {
        [HarmonyPatch("AlsoUnresolved")]
        private static void Prefix(object ____third) { }
    }
}
'''
        source = source.replace('''    [HarmonyPatch("Unresolved")]''', '''    internal static class PlainHelper
    {
        private static void Use(object ___plain) { }
    }

    [HarmonyPatch("Unresolved")]''')
        mod_file = watch.ModIndex({'Shared/Patches/WheelPatches.cs': source}).files[0]
        uses = mod_file.uses(type_change('ScheduleOne.Vehicles.Wheel', 'ScheduleOne.Vehicles'))
        self.assertEqual({('harmony', 'Awake'), ('harmony', 'OnWeatherChange'),
                          ('field-injection', '_settings')},
                         {(use.kind, use.member) for use in uses})

    def test_fully_qualified_member_access_is_direct(self):
        source = '''namespace DedicatedServerMod.Client
{
    internal static class Saver
    {
        internal static void Save() => ScheduleOne.PlayerScripts.Player.Local.RequestSavePlayer();
        internal static void Load() => Il2CppScheduleOne.PlayerScripts.Player.Load();
    }
}
'''
        mod_file = watch.ModIndex({'Client/Saver.cs': source}).files[0]
        player = type_change('ScheduleOne.PlayerScripts.Player', 'ScheduleOne.PlayerScripts')
        self.assertTrue(mod_file.references(player))
        self.assertEqual({'Local', 'Load'}, {use.member for use in mod_file.uses(player) if use.kind == 'direct'})

    def test_namespace_alias_references_type_and_members(self):
        source = '''#if IL2CPP
using S1Persistence = Il2CppScheduleOne.Persistence;
#else
using S1Persistence = ScheduleOne.Persistence;
#endif
using HarmonyLib;

namespace DedicatedServerMod.Server.Persistence
{
    [HarmonyPatch(typeof(S1Persistence.LoadManager), nameof(S1Persistence.LoadManager.LoadAsClient))]
    internal static class LoadPatches
    {
        private static void Prefix() => S1Persistence.LoadManager.Instance.ExitToMenu();
    }
}
'''
        mod_file = watch.ModIndex({'Server/Persistence/LoadPatches.cs': source}).files[0]
        load = type_change('ScheduleOne.Persistence.LoadManager', 'ScheduleOne.Persistence')
        self.assertTrue(mod_file.references(load))
        self.assertTrue(mod_file.patches(load))
        uses = {(use.kind, use.member) for use in mod_file.uses(load)}
        self.assertIn(('harmony', 'LoadAsClient'), uses)
        self.assertIn(('direct', 'Instance'), uses)
        self.assertFalse(mod_file.references(
            type_change('ScheduleOne.Persistence.SaveManager', 'ScheduleOne.Persistence')))

    def test_heuristic_mentions_ignore_comments(self):
        self.assertTrue(self.manager.mentions('IsConsoleEnabled'))
        self.assertTrue(self.manager.mentions('SetIsOpen'))
        self.assertFalse(self.manager.mentions('Awake'))

    def test_index_reads_configured_sources(self):
        config = CONFIG
        index = watch.ModIndex.from_directory(ROOT, config['mod_sources'])
        paths = [mod_file.path for mod_file in index.files]
        self.assertIn('Server/Core/ServerBootstrap.cs', paths)
        self.assertFalse(any(path.startswith('tests/') for path in paths))


class AssessmentTests(unittest.TestCase):
    def setUp(self):
        self.config = CONFIG
        self.index = watch.ModIndex({'Client/Patches/ConsolePatches.cs': PATCHES,
                                     'Client/Managers/ConsoleManager.cs': MANAGER})

    def analysis(self, changes=(('M', CONSOLE_PATH),), before=CONSOLE_BEFORE, after=CONSOLE_AFTER):
        files = {'old': before, 'new': after}
        return watch.analyze(self.config, self.index, list(changes), lambda side, path: files[side])

    def test_changed_patch_target_is_breaking(self):
        report = self.analysis().reports[0]
        self.assertEqual('breaking', report.severity)
        findings = {f.change.name: f for f in report.findings}
        self.assertEqual({'harmony', 'direct'}, {use.kind for use in findings['SetIsOpen'].uses})
        self.assertEqual('removed', findings['Update'].change.change)
        self.assertIn('field-injection', {use.kind for use in findings['canvas'].uses})
        self.assertEqual(['SetIsOpen', 'Update'], report.patched_members)

    def test_patched_type_with_unrelated_change_needs_review(self):
        after = CONSOLE_BEFORE.replace('    private void Awake();\n', '    private void Awake();\n    public void Clear();\n')
        report = self.analysis(after=after).reports[0]
        self.assertEqual('review', report.severity)
        self.assertEqual([], report.findings)

    def test_heuristic_name_match_needs_review(self):
        change = type_change('ScheduleOne.UI.Other', members=[watch.MemberChange('IsConsoleEnabled', 'removed', ['x'], [])])
        index = watch.ModIndex({'Client/Managers/ConsoleManager.cs': MANAGER.replace(
            'ConsoleUI console', 'ConsoleUI console, Other other')})
        report = watch.assess(change, index)
        self.assertEqual('review', report.severity)
        self.assertEqual(['Client/Managers/ConsoleManager.cs'], report.findings[0].heuristic)

    def test_overload_addition_breaks_only_name_only_lookups(self):
        overload = watch.MemberChange('SetIsOpen', 'overload added', [], ['public void SetIsOpen(bool open, int delay)'])
        patched = watch.assess(type_change(members=[overload]), self.index)
        self.assertEqual('breaking', patched.severity)
        caller = ('using ScheduleOne.UI;\nnamespace M { class C { '
                  'string Name => nameof(ConsoleUI.SetIsOpen); } }')
        called = watch.assess(type_change(members=[overload]), watch.ModIndex({'Client/C.cs': caller}))
        self.assertEqual(['direct'], [use.kind for use in called.findings[0].uses])
        self.assertEqual('review', called.severity)

    def test_moved_file_is_not_a_removed_type(self):
        moved = 'ScheduleOne-stripped/UI/Console/ConsoleUI.cs'
        analysis = self.analysis(changes=[('D', CONSOLE_PATH), ('A', moved)], after=CONSOLE_BEFORE)
        self.assertEqual([], analysis.reports)
        analysis = self.analysis(changes=[('D', CONSOLE_PATH), ('A', moved)])
        console = {report.change.name: report for report in analysis.reports}['ScheduleOne.UI.ConsoleUI']
        self.assertEqual(('modified', moved), (console.change.status, console.change.path))
        self.assertEqual({'modified'}, {report.change.status for report in analysis.reports})
        self.assertEqual(0, sum(analysis.other.values()))
        self.assertEqual([], analysis.added)

    def test_referenced_type_with_only_additions_is_info(self):
        index = watch.ModIndex({'Client/Managers/ConsoleManager.cs': MANAGER})
        change = type_change(members=[watch.MemberChange('Clear', 'added', [], ['public void Clear()'])])
        self.assertEqual('info', watch.assess(change, index).severity)

    def test_removed_type_is_breaking_and_new_or_unreferenced_types_are_skipped(self):
        analysis = self.analysis(changes=[('D', CONSOLE_PATH)])
        self.assertEqual({'breaking'}, {report.severity for report in analysis.reports})
        self.assertEqual([], self.analysis(changes=[('A', CONSOLE_PATH)]).reports)
        self.assertIsNone(watch.assess(type_change('ScheduleOne.UI.Unused'), self.index))

    def test_unreferenced_files_are_counted_by_area_and_focus_areas_match(self):
        analysis = self.analysis(changes=[('M', CONSOLE_PATH), ('A', 'ScheduleOne-stripped/Xbox/XboxManager.cs'),
                                          ('M', 'README.md')])
        self.assertEqual(1, analysis.other[('Xbox', 'A')])
        self.assertEqual(1, analysis.other[('(archive tooling)', 'M')])
        self.assertEqual(['ScheduleOne-stripped/Xbox/XboxManager.cs'], analysis.added)
        self.assertEqual(['Console and input'], [area['name'] for area, _ in analysis.focus])


class FakeGitHub:
    def __init__(self, comments=(), current=None):
        self.calls = []
        self._comments = list(comments)
        self._current = current

    def comments(self, number):
        return self._comments

    def issue(self, number):
        self.calls.append(('issue', number))
        return self._current

    def __getattr__(self, name):
        def record(*args):
            self.calls.append((name,) + args)
            return {'number': 1}
        return record

    def named(self, name):
        return [call for call in self.calls if call[0] == name]


def series_analysis(changes=(('M', CONSOLE_PATH),)):
    files = {'old': CONSOLE_BEFORE, 'new': CONSOLE_AFTER}
    index = watch.ModIndex({'Client/Patches/ConsolePatches.cs': PATCHES})
    return watch.analyze(CONFIG, index, list(changes),
                         lambda side, path: files[side] if path == CONSOLE_PATH else '')


def build(label, revision, parent, branch='alternate-beta', impact=None):
    item = watch.Build(branch, revision, parent, '2026-12-0' + label[-1], label, '0.4.8')
    item.analysis = impact if impact is not None else series_analysis()
    item.counts = watch._impact_counts(item.analysis)
    item.context = watch.Context(CONFIG['repository'], branch, revision, parent, 'owner/mod', 'c' * 40)
    return item


def quiet_build(label, revision, parent, branch='alternate-beta'):
    return build(label, revision, parent, branch, watch.Analysis([], [], [], watch.Counter()))


def update(new, tracked=(), announced=(), superseded=(), legacy=()):
    return watch.SeriesUpdate('0.4.8', list(new), list(tracked), series_analysis(),
                              watch.Context(CONFIG['repository'], 'alternate-beta', 'f' * 40, 'e' * 40,
                                            'owner/mod', 'c' * 40),
                              '0.4.7f12', announced=set(announced), superseded=list(superseded),
                              legacy=list(legacy))


def issue_for(series_update, state='open', number=7):
    return {'number': number, 'state': state, 'user': BOT,
            'body': watch.render_issue(CONFIG, series_update),
            'labels': [{'name': 'game-update'}, {'name': 'game-update: breaking'}]}


def legacy_issue(number, revision, state='open'):
    marker = f'<!-- s1ds-archive-watch:{CONFIG["repository"]}:alternate-beta:{revision} -->'
    return {'number': number, 'id': 1000 + number, 'state': state, 'user': BOT,
            'body': marker + '\nold report\n- [x] Inspected\n- [ ] Live validation'}


class VersionIssueTests(unittest.TestCase):
    def setUp(self):
        output = patch('builtins.print')
        output.start()
        self.addCleanup(output.stop)
        self.quiet = lambda *args: None
        self.f3 = build('0.4.8f3', 'a3' * 20, 'a2' * 20)
        self.f4 = quiet_build('0.4.8f4', 'a4' * 20, 'a3' * 20)

    def test_first_build_creates_one_issue(self):
        github = FakeGitHub()
        self.assertEqual('created', watch.sync_series(CONFIG, update([self.f3]), None, github, False,
                                                      self.quiet))
        (_, item), = github.named('create_issue')
        self.assertTrue(item['title'].startswith('Game update 0.4.8: 1 likely breaking'))
        self.assertEqual(['game-update', 'game-update: breaking'], item['labels'])
        body = item['body']
        self.assertTrue(body.startswith('<!-- s1ds-game-update:k073l/s1-codearchiver:0.4.8 -->'))
        self.assertIn('S1DS porting tracker', body)
        self.assertIn('patched by S1DS', body)
        self.assertIn('Harmony patch target', body)
        self.assertIn('custom `console.open` group', body)
        self.assertIn('the dedicated server should support', body)
        self.assertNotIn('port branch', body)
        self.assertNotIn('S1API', body)
        self.assertNotIn('Port branch', body)

    def test_fbump_comments_on_the_same_issue(self):
        issue = issue_for(update([self.f3]))
        github = FakeGitHub()
        result = watch.sync_series(CONFIG, update([self.f4], watch.parse_state(issue['body'])), issue,
                                   github, False, self.quiet)
        self.assertEqual('updated', result)
        self.assertEqual([], github.named('create_issue'))
        (_, number, body), = github.named('comment')
        self.assertEqual(7, number)
        self.assertIn('New build: `0.4.8f4`', body)
        fields = github.named('update_issue')[0][2]
        self.assertEqual(['0.4.8f3', '0.4.8f4'], [b.label for b in watch.parse_state(fields['body'])])

    def test_closed_issue_reopens_only_for_breaking_builds(self):
        issue = issue_for(update([self.f3]), state='closed')
        tracked = watch.parse_state(issue['body'])
        github = FakeGitHub()
        watch.sync_series(CONFIG, update([self.f4], tracked), issue, github, False, self.quiet)
        self.assertNotIn('state', github.named('update_issue')[0][2])
        github = FakeGitHub()
        self.assertEqual('reopened', watch.sync_series(
            CONFIG, update([build('0.4.8f5', 'a5' * 20, 'a4' * 20)], tracked), issue, github, False,
            self.quiet))

    def test_checked_items_and_notes_survive_a_refresh(self):
        issue = issue_for(update([self.f3]))
        item = CONFIG['checklist'][0]
        issue['body'] = (issue['body'].replace(f'- [ ] {item}', f'- [x] {item}')
                         .replace(watch.DEFAULT_NOTES, 'Console patch retargeted in #92.'))
        github = FakeGitHub()
        watch.sync_series(CONFIG, update([self.f4], watch.parse_state(issue['body'])), issue, github,
                          False, self.quiet)
        body = github.named('update_issue')[0][2]['body']
        self.assertIn(f'- [x] {item}', body)
        self.assertIn('Console patch retargeted in #92.', body)

    def test_comment_markers_from_untrusted_authors_are_ignored(self):
        issue = issue_for(update([self.f3]))
        forged = {'user': {'login': 'someone'}, 'body': watch.build_marker('alternate-beta', 'a4' * 20)}
        github = FakeGitHub([forged])
        watch.sync_series(CONFIG, update([self.f4], watch.parse_state(issue['body'])), issue, github,
                          False, self.quiet)
        self.assertEqual(1, len(github.named('comment')))

    def test_first_build_on_the_default_branch_names_this_project(self):
        issue = issue_for(update([self.f3]))
        live = build('0.4.8f7', 'b7' * 20, 'b6' * 20, branch='alternate')
        github = FakeGitHub()
        watch.sync_series(CONFIG, update([live], watch.parse_state(issue['body'])), issue, github,
                          False, self.quiet)
        self.assertIn('Plan the stable S1DS release', github.named('comment')[0][2])
        self.assertIn('Plan the stable S1DS release', github.named('update_issue')[0][2]['body'])

    def test_dry_run_writes_nothing(self):
        class Refuse:
            def __getattr__(self, name):
                raise AssertionError(f'dry run called {name}')
        watch.sync_series(CONFIG, update([self.f3]), None, Refuse(), True, self.quiet)


class LegacyAdoptionTests(unittest.TestCase):
    def setUp(self):
        output = patch('builtins.print')
        output.start()
        self.addCleanup(output.stop)
        self.legacy = [legacy_issue(87, 'a3' * 20), legacy_issue(88, 'a4' * 20),
                       legacy_issue(90, 'a5' * 20), legacy_issue(91, 'a6' * 20),
                       legacy_issue(80, 'b1' * 20, state='closed')]
        self.legacy.append({'number': 95, 'state': 'open', 'user': {'login': 'someone'},
                            'body': self.legacy[0]['body']})

    def test_per_build_issues_are_found_from_trusted_authors_only(self):
        found = watch.legacy_issues(CONFIG, self.legacy)
        self.assertEqual([80, 87, 88, 90, 91], [issue['number'] for issue, _, _ in found])
        self.assertEqual({}, watch.series_issues(CONFIG, self.legacy))

    def test_oldest_open_issue_is_adopted_and_the_rest_superseded(self):
        keys = {f'alternate-beta:{r * 20}' for r in ('a3', 'a4', 'a5', 'a6')}
        keep, announced, others = watch.adopt_legacy(watch.legacy_issues(CONFIG, self.legacy), keys)
        self.assertEqual(87, keep['number'])
        self.assertEqual(keys, announced)
        self.assertEqual([88, 90, 91], [issue['number'] for issue in others])
        self.assertEqual((None, set(), []), watch.adopt_legacy(watch.legacy_issues(CONFIG, self.legacy),
                                                               {'alternate:zz'}))

    def test_adoption_rewrites_the_kept_issue_and_closes_the_others(self):
        builds = [build('0.4.8f3', 'a3' * 20, 'a2' * 20), quiet_build('0.4.8f4', 'a4' * 20, 'a3' * 20),
                  build('0.4.8f7', 'a7' * 20, 'a6' * 20)]
        keep = self.legacy[0]
        others = [self.legacy[1], self.legacy[2], self.legacy[3]]
        announced = {builds[0].key, builds[1].key}
        github = FakeGitHub()
        result = watch.sync_series(CONFIG, update(builds, announced=announced, superseded=others), keep,
                                   github, False, lambda *args: None)
        self.assertEqual('adopted', result)
        self.assertEqual([], github.named('create_issue'))
        comments = github.named('comment')
        self.assertEqual([87, 88, 90, 91], [call[1] for call in comments])
        self.assertIn('New build: `0.4.8f7`', comments[0][2])
        self.assertTrue(all('Consolidated into #87' in call[2] for call in comments[1:]))
        updates = {call[1]: call[2] for call in github.named('update_issue')}
        self.assertEqual(3, len(watch.parse_state(updates[87]['body'])))
        self.assertTrue(updates[87]['body'].startswith('<!-- s1ds-game-update:'))
        self.assertEqual({87}, set(updates))
        self.assertEqual([('close_as_duplicate', 88, 1087), ('close_as_duplicate', 90, 1087),
                          ('close_as_duplicate', 91, 1087)], github.named('close_as_duplicate'))
        # Each legacy issue is closed before its redirect comment, so a retry never repeats it.
        names = [(call[0], call[1]) for call in github.calls if call[0] in ('comment', 'close_as_duplicate')]
        self.assertLess(names.index(('close_as_duplicate', 88)), names.index(('comment', 88)))

    def test_closed_legacy_issue_does_not_reopen_for_an_announced_build(self):
        keep = legacy_issue(88, 'a4' * 20, state='closed')
        breaking = build('0.4.8f4', 'a4' * 20, 'a3' * 20)
        self.assertGreater(breaking.counts[0], 0)
        github = FakeGitHub()
        watch.sync_series(CONFIG, update([breaking], announced={breaking.key}), keep, github, False,
                          lambda *args: None)
        self.assertNotIn('state', github.named('update_issue')[0][2])
        self.assertEqual([], github.named('comment'))
        fresh = build('0.4.8f5', 'a5' * 20, 'a4' * 20)
        github = FakeGitHub()
        watch.sync_series(CONFIG, update([breaking, fresh], announced={breaking.key}), keep, github,
                          False, lambda *args: None)
        self.assertEqual('open', github.named('update_issue')[0][2]['state'])

    def test_version_issue_links_every_earlier_issue(self):
        earlier = [self.legacy[1], dict(self.legacy[2], state='closed')]
        body = watch.render_issue(CONFIG, update([build('0.4.8f3', 'a3' * 20, 'a2' * 20)],
                                                 legacy=earlier))
        self.assertIn('### Earlier per-build issues', body)
        self.assertIn('- #88: 1 of 2 checklist items unticked', body)
        self.assertIn('- #90: 1 of 2 checklist items unticked', body)
        self.assertNotIn('Earlier per-build issues', watch.render_issue(
            CONFIG, update([build('0.4.8f3', 'a3' * 20, 'a2' * 20)])))

    def test_duplicate_close_falls_back_to_a_plain_close(self):
        calls = []

        def api(*args, **kwargs):
            calls.append(_json.loads(kwargs['data']))
            if 'state_reason' in calls[-1]:
                raise subprocess.CalledProcessError(1, args)
            return ''
        watch.GitHub('owner/mod', api).close_as_duplicate(88, 1087)
        self.assertEqual([{'state': 'closed', 'state_reason': 'duplicate', 'duplicate_issue_id': 1087},
                          {'state': 'closed'}], calls)


def run_main(issues, histories, pending, refresh=False):
    """Run a dry-run ``main`` against fakes and return the logged actions."""
    actions, original = [], watch.sync_series

    def record(text):
        actions.append(_json.loads(text))
    with tempfile.TemporaryDirectory() as reports, \
            patch.dict(os.environ, {'GH_REPO': 'owner/mod', 'WATCH_DRY_RUN': 'true',
                                    'WATCH_BRANCH': '', 'WATCH_FROM': '', 'WATCH_MOD_REF': '',
                                    'WATCH_REFRESH': 'true' if refresh else 'false',
                                    'WATCH_REPORT_DIR': reports}), \
            patch('builtins.print'),             patch.object(watch, 'sync_series', side_effect=lambda *args: original(*args, log=record)), \
            patch.object(watch.GitHub, 'issues', return_value=issues), \
            patch.object(watch.GitHub, 'pull_for', return_value=None), \
            patch.object(watch, 'ModSources'), \
            patch.object(watch, 'run', return_value=''), \
            patch.object(watch, 'history', side_effect=lambda branch, *_: histories.get(branch, [])), \
            patch.object(watch, 'analyze_range', return_value=series_analysis()), \
            patch.object(watch, 'pending_builds',
                         side_effect=lambda directory, branch, *_: pending.get(branch, [])):
        watch.main()
    return actions


class MainRunTests(unittest.TestCase):
    def setUp(self):
        self.f3 = watch.Build('alternate-beta', 'a3' * 20, 'a2' * 20, '2026-12-03', '0.4.8f3', '0.4.8')
        self.f4 = watch.Build('alternate-beta', 'a4' * 20, 'a3' * 20, '2026-12-04', '0.4.8f4', '0.4.8')
        self.histories = {'alternate-beta': [self.f3, self.f4]}
        tracked = build('0.4.8f3', 'a3' * 20, 'a2' * 20)
        self.issue = dict(issue_for(update([tracked])), id=1007)

    def test_refresh_rewrites_the_body_without_build_comments(self):
        actions = run_main([self.issue], self.histories, {'alternate-beta': [self.f4]}, refresh=True)
        self.assertEqual(['update'], [action['action'] for action in actions])
        self.assertIn('latest 0.4.8f3', actions[0]['title'])

    def test_failed_legacy_close_is_retried_on_a_later_run(self):
        still_open = legacy_issue(88, 'a4' * 20)
        closed = legacy_issue(90, 'a3' * 20, state='closed')
        actions = run_main([self.issue, still_open, closed], self.histories, {})
        self.assertEqual([('update', 7), ('close superseded', 88)],
                         [(action['action'], action['issue']) for action in actions])

    def test_refresh_cannot_be_combined_with_replay(self):
        with patch.dict(os.environ, {'GH_REPO': 'owner/mod', 'WATCH_DRY_RUN': 'true',
                                     'WATCH_BRANCH': 'alternate-beta', 'WATCH_FROM': 'abc1234',
                                     'WATCH_REFRESH': 'true', 'WATCH_MOD_REF': ''}), \
                patch.object(watch, 'GitHub') as github, self.assertRaises(SystemExit):
            watch.main()
        github.assert_not_called()


class WorkflowTests(unittest.TestCase):
    def test_watcher_runs_only_upstream(self):
        workflow = (ROOT / '.github/workflows/archive-watch.yml').read_text(encoding='utf-8')
        self.assertIn("github.repository == 'ifBars/S1DedicatedServers'", workflow)
        self.assertIn('python scripts/ci/game_update_watch.py', workflow)
        self.assertIn('persist-credentials: false', workflow)

    def test_baseline_overrides_are_validated(self):
        with patch.dict(os.environ, {'WATCH_BRANCH': 'alternate', 'WATCH_FROM': 'abc1234'}):
            self.assertEqual({'alternate': 'abc1234'}, watch._baselines(CONFIG))
        for env in ({'WATCH_BRANCH': '', 'WATCH_FROM': 'abc1234'},
                    {'WATCH_BRANCH': 'alternate', 'WATCH_FROM': 'main; rm'}):
            with patch.dict(os.environ, env), self.assertRaises(SystemExit):
                watch._baselines(CONFIG)

    def test_release_and_pr_build_share_mandatory_regression_gate(self):
        build = (ROOT / '.github/workflows/build.yml').read_text()
        release = (ROOT / '.github/workflows/auto-release.yml').read_text()
        self.assertIn('uses: ./.github/workflows/regression-tests.yml', build)
        self.assertIn('uses: ./.github/workflows/regression-tests.yml', release)
        self.assertIn('build:\n    needs: regression', build)
        self.assertIn('create-release:\n    needs: [check-version, regression]', release)
        self.assertIn('      - create-release', release)
        self.assertNotIn('continue-on-error', (ROOT / '.github/workflows/regression-tests.yml').read_text())


if __name__ == '__main__':
    unittest.main()
