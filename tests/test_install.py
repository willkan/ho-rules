"""Exercise `ho-rules install` against isolated home directories."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]


class InstallRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ho-rules-install-test-')
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / '.config'))

    def run_cli(self, *args, expected=0):
        result = subprocess.run([str(REPO / 'ho-rules'), *args],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout

    def test_codex_install_includes_agents_dir(self):
        self.run_cli('install', 'codex')
        for rel in ('.codex/AGENTS.md', '.agents/AGENTS.md'):
            dest = self.home / rel
            self.assertTrue(dest.is_symlink(), rel)
            self.assertEqual(dest.resolve(), REPO / 'AGENTS.md')


if __name__ == '__main__':
    unittest.main()
