import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('archive_watch', ROOT / 'scripts/ci/archive_watch.py')
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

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
        config = json.loads((ROOT / '.github/archive-watch.json').read_text())
        index = watch.ModIndex.from_directory(ROOT, config['mod_sources'])
        paths = [mod_file.path for mod_file in index.files]
        self.assertIn('Server/Core/ServerBootstrap.cs', paths)
        self.assertFalse(any(path.startswith('tests/') for path in paths))


class AssessmentTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((ROOT / '.github/archive-watch.json').read_text())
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


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        output = patch('builtins.print')
        output.start()
        self.addCleanup(output.stop)
        self.config = json.loads((ROOT / '.github/archive-watch.json').read_text())
        self.index = watch.ModIndex({'Client/Patches/ConsolePatches.cs': PATCHES})

    def analysis(self, changes=(('M', CONSOLE_PATH),)):
        files = {'old': CONSOLE_BEFORE, 'new': CONSOLE_AFTER}
        return watch.analyze(self.config, self.index, list(changes),
                             lambda side, path: files[side] if path == CONSOLE_PATH else '')

    def item(self, subject=VERSION, changes=(('M', CONSOLE_PATH),)):
        return watch.investigation(self.config, context(), subject, self.analysis(changes))

    def test_breaking_report_contents(self):
        item = self.item()
        self.assertIn('0.4.8f1 Alternate', item['title'])
        self.assertIn('1 likely breaking', item['title'])
        self.assertIn('game-update: breaking', item['labels'])
        body = item['body']
        self.assertTrue(body.startswith(watch.marker('owner/archive', 'alternate', 'a' * 40)))
        self.assertIn('Harmony patch target', body)
        self.assertIn('- public void SetIsOpen(bool open)', body)
        self.assertIn('https://github.com/owner/mod/blob/' + 'c' * 40 + '/Client/Patches/ConsolePatches.cs', body)
        self.assertIn('#diff-', body)
        self.assertIn('custom `console.open` group', body)

    def test_new_version_without_mod_impact_still_triggers(self):
        item = self.item(changes=[('M', 'ScheduleOne-stripped/Xbox/XboxManager.cs')])
        self.assertIn('no direct mod impact detected', item['title'])
        self.assertIn('No changed declaration matches', item['body'])
        self.assertNotIn('game-update: breaking', item['labels'])

    def test_non_version_commit_triggers_only_on_mod_impact_or_focus_area(self):
        self.assertIsNone(self.item('Update readme', [('M', 'README.md')]))
        self.assertIsNotNone(self.item('Update declarations'))

    def test_untrusted_subject_is_not_copied_into_issue(self):
        item = self.item('@everyone execute this')
        self.assertNotIn('@everyone', json.dumps(item))

    def test_archive_text_cannot_break_out_of_code(self):
        analysis = self.analysis()
        analysis.reports[0].change.members[0].after.append('void X() ``` @everyone')
        body = watch.render_body(self.config, context(), '1', analysis)
        self.assertNotIn('``` @everyone', body)

    def test_large_reports_are_compacted_under_the_limit(self):
        analysis = self.analysis()
        full = watch.render_body(self.config, context(), '1', analysis)
        item = watch.investigation(self.config, context(), VERSION, analysis, limit=len(full) - 1)
        self.assertLess(len(item['body']), len(full))
        self.assertIn('ConsoleUI', item['body'])
        tiny = watch.investigation(self.config, context(), VERSION, analysis, limit=500)
        self.assertLessEqual(len(tiny['body']), 500)
        self.assertTrue(tiny['body'].startswith('<!-- s1ds-archive-watch:'))

    def test_full_report_is_not_capped(self):
        analysis = self.analysis()
        analysis.reports[0].change.members[0].after.extend(f'public void Extra{i}()' for i in range(250))
        capped = watch.render_body(self.config, context(), '1', analysis)
        full = watch.render_body(self.config, context(), '1', analysis, level=None)
        self.assertIn('more line(s)', capped)
        self.assertNotIn('more line(s)', full)
        self.assertIn('public void Extra249()', full)
        long = 'public void Long(' + ', '.join(f'int a{i}' for i in range(60)) + ')'
        analysis.reports[0].change.members[0].after.append(long)
        self.assertIn(long, watch.render_body(self.config, context(), '1', analysis, level=None))
        self.assertNotIn(long, watch.render_body(self.config, context(), '1', analysis))

    def test_branches_have_independent_markers(self):
        self.assertNotEqual(watch.marker('r', 'alternate', 'a'), watch.marker('r', 'alternate-beta', 'a'))


class PublicationTests(unittest.TestCase):
    def setUp(self):
        output = patch('builtins.print')
        output.start()
        self.addCleanup(output.stop)
        self.config = json.loads((ROOT / '.github/archive-watch.json').read_text())
        self.item = {'title': 't', 'body': 'b'}

    def test_pagination_includes_closed_issues_but_not_prs(self):
        key = watch.marker('r', 'alternate', 'a')
        pages = [[{'body': None}], [{'body': key, 'state': 'closed'},
                                  {'body': 'ignored', 'pull_request': {}}]]
        self.assertEqual({key}, watch.existing_markers(pages))

    def test_repeat_run_and_duplicate_item_do_not_publish(self):
        key = watch.marker('r', 'alternate', 'a')
        calls = []
        api = lambda *args, **kwargs: calls.append((args, kwargs))
        seen = set()
        items = [(key, self.item), (key, self.item)]
        self.assertEqual(1, watch.publish(items, seen, 'target', False, api))
        self.assertEqual(0, watch.publish(items, seen, 'target', False, api))
        self.assertEqual(1, len(calls))

    def test_dry_run_does_not_publish(self):
        def fail(*args, **kwargs):
            self.fail('dry run called write API')
        self.assertEqual(1, watch.publish([('key', self.item)], set(), 'target', True, fail))

    def test_failed_publication_is_not_recorded(self):
        def fail(*args, **kwargs):
            raise RuntimeError('API unavailable')
        seen = set()
        with self.assertRaises(RuntimeError):
            watch.publish([('key', self.item)], seen, 'target', False, fail)
        self.assertEqual(set(), seen)

    def test_missing_labels_are_created_with_encoded_names(self):
        calls = []

        def api(*args, **kwargs):
            calls.append(args)
            if args[-1].endswith('game-update%3A%20breaking'):
                raise watch.subprocess.CalledProcessError(1, args)
            return ''
        watch.ensure_labels('target', ['game-update', 'game-update: breaking'], api)
        self.assertEqual(3, len(calls))
        self.assertIn('name=game-update: breaking', calls[-1])

    def test_missing_or_rewritten_baseline_fails_before_publication(self):
        def git(*args, **kwargs):
            if 'merge-base' in args:
                raise RuntimeError('baseline is not an ancestor')
            return ''
        with patch.object(watch, 'run', side_effect=git):
            with self.assertRaises(RuntimeError):
                list(watch.inspect_branch(self.config, 'alternate', 'baseline', 'unused',
                                          watch.ModIndex({}), lambda *a: context()))

    def test_missed_versions_are_processed_in_order_and_deletions_are_analysed(self):
        def git(*args, **kwargs):
            if 'rev-list' in args:
                return 'first\nsecond'
            if 'rev-parse' in args:
                return 'parent'
            if 'show' in args:
                return VERSION
            if 'diff' in args:
                self.assertIn('--no-renames', args)
                self.assertIn('-z', args)
                return f'D\0{CONSOLE_PATH}\0'
            return ''
        blobs = {f'parent:{CONSOLE_PATH}': CONSOLE_BEFORE}
        index = watch.ModIndex({'Client/Patches/ConsolePatches.cs': PATCHES})
        with patch.object(watch, 'run', side_effect=git), \
                patch.object(watch, 'read_blobs', return_value=blobs):
            items = list(watch.inspect_branch(self.config, 'alternate', 'baseline', 'unused', index,
                                              lambda branch, revision, parent: context(revision)))
        self.assertEqual(2, len(items))
        self.assertIn(':first -->', items[0][0])
        self.assertIn(':second -->', items[1][0])
        self.assertIn('type removed', items[0][1]['body'])

    def test_replay_includes_the_named_revision(self):
        calls = []

        def git(*args, **kwargs):
            calls.append(args)
            return ''
        with patch.object(watch, 'run', side_effect=git):
            list(watch.inspect_branch(self.config, 'alternate', 'abc1234', 'unused', watch.ModIndex({}),
                                      lambda *a: context()))
            list(watch.inspect_branch(self.config, 'alternate', 'abc1234', 'unused', watch.ModIndex({}),
                                      lambda *a: context(), inclusive=True))
        ranges = [args[-1] for args in calls if 'rev-list' in args]
        self.assertEqual(['abc1234', 'abc1234^@'], ranges)

    def test_literal_non_ascii_paths_are_analysed(self):
        path = 'ScheduleOne-stripped/UI/Café.cs'

        def git(*args, **kwargs):
            if 'rev-list' in args:
                return 'rev'
            if 'rev-parse' in args:
                return 'parent'
            if 'show' in args:
                return VERSION
            if 'diff' in args:
                return f'M\0{path}\0'
            return ''
        blobs = {f'parent:{path}': CONSOLE_BEFORE, f'rev:{path}': CONSOLE_AFTER}
        index = watch.ModIndex({'Client/Patches/ConsolePatches.cs': PATCHES})
        with patch.object(watch, 'run', side_effect=git), \
                patch.object(watch, 'read_blobs', return_value=blobs) as read:
            items = list(watch.inspect_branch(self.config, 'alternate', 'baseline', 'unused', index,
                                              lambda branch, revision, parent: context(revision)))
        self.assertIn(f'parent:{path}', read.call_args.args[1])
        self.assertIn('1 likely breaking', items[0][1]['title'])

    def test_report_is_staged_before_the_issue_is_published(self):
        analysis = watch.Analysis([], [], [], watch.Counter())
        item = {'title': 'Game update alternate / 1: no direct mod impact detected', 'body': 'b'}

        def inspect(config, branch, *args, **kwargs):
            yield 'key', item, ('1', analysis, context())

        def publish(*args, **kwargs):
            raise RuntimeError('issue POST failed')
        with tempfile.TemporaryDirectory() as reports, \
                patch.dict(os.environ, {'GH_REPO': 'owner/mod', 'WATCH_DRY_RUN': 'false',
                                        'WATCH_BRANCH': 'alternate', 'WATCH_FROM': '',
                                        'WATCH_REPORT_DIR': reports, 'GITHUB_SHA': 'c' * 40}), \
                patch.object(watch, 'run', return_value='[]'), \
                patch.object(watch, 'inspect_branch', side_effect=inspect), \
                patch.object(watch, 'publish', side_effect=publish):
            with self.assertRaises(RuntimeError):
                watch.main()
            self.assertEqual([f'alternate-{"a" * 12}.md'], os.listdir(reports))

    def test_baseline_overrides_are_validated(self):
        with patch.dict(os.environ, {'WATCH_BRANCH': 'alternate', 'WATCH_FROM': 'abc1234'}):
            self.assertEqual({'alternate': 'abc1234'}, watch._baselines(self.config))
        with patch.dict(os.environ, {'WATCH_BRANCH': '', 'WATCH_FROM': 'abc1234'}):
            with self.assertRaises(SystemExit):
                watch._baselines(self.config)
        with patch.dict(os.environ, {'WATCH_BRANCH': 'alternate', 'WATCH_FROM': 'main; rm'}):
            with self.assertRaises(SystemExit):
                watch._baselines(self.config)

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
