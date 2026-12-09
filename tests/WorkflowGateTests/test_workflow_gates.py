"""Checks on this repository's workflow wiring. The archive watcher's own tests live in
ifBars/s1-game-update-watcher."""

import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]


def workflow(name):
    return (ROOT / '.github/workflows' / name).read_text(encoding='utf-8')


class ArchiveWatcherWiringTests(unittest.TestCase):
    def test_watcher_runs_only_upstream_through_the_shared_action(self):
        text = workflow('archive-watch.yml')
        self.assertIn("github.repository == 'ifBars/S1DedicatedServers'", text)
        self.assertIn('uses: ifBars/s1-game-update-watcher@v1', text)
        self.assertIn('persist-credentials: false', text)
        self.assertNotIn('pull_request_target', text)

    def test_config_names_this_project(self):
        config = json.loads((ROOT / '.github/game-update-watch.json').read_text(encoding='utf-8'))
        self.assertEqual('s1ds-game-update', config['marker_prefix'])
        for source in config['mod_sources']:
            self.assertTrue(any((ROOT / source).rglob('*.cs')), source)


class PublicationGateTests(unittest.TestCase):
    def test_release_and_pr_build_share_mandatory_regression_gate(self):
        build = workflow('build.yml')
        release = workflow('auto-release.yml')
        self.assertIn('uses: ./.github/workflows/regression-tests.yml', build)
        self.assertIn('uses: ./.github/workflows/regression-tests.yml', release)
        self.assertIn('build:\n    needs: regression', build)
        self.assertIn('create-release:\n    needs: [check-version, regression]', release)
        self.assertIn('      - create-release', release)
        self.assertNotIn('continue-on-error', workflow('regression-tests.yml'))


if __name__ == '__main__':
    unittest.main()
