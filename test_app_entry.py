"""Contracts of the supported Streamlit entry point (offline, no live payroll)."""
import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).parent
SOURCE = (ROOT / 'app.py').read_text(encoding='utf-8')
TREE = ast.parse(SOURCE)

def calls(node, owner, name):
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name)
            and n.func.value.id == owner and n.func.attr == name]

class SingleEntryTests(unittest.TestCase):
    def test_only_one_streamlit_entry(self):
        self.assertEqual(sorted(p.name for p in ROOT.glob('app*.py')), ['app.py'])
        self.assertEqual(len(calls(TREE, 'st', 'set_page_config')), 1)
        self.assertTrue(any(isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
                            and isinstance(n.value.func, ast.Name) and n.value.func.id == 'access'
                            for n in TREE.body))

    def test_preview_and_approval_use_complete_csv(self):
        builds = calls(TREE, 'ge', 'build')
        self.assertEqual(len(builds), 2)
        for build in builds:
            self.assertTrue(any(k.arg == 'complete_csv' and isinstance(k.value, ast.Constant)
                                and k.value.value is True for k in build.keywords))

    def test_csv_downloads_only_under_release_gate(self):
        guards = [n for n in ast.walk(TREE) if isinstance(n, ast.If)
                  and ast.unparse(n.test) == 'not reasons']
        self.assertEqual(len(guards), 1)
        downloads = calls(TREE, 'st', 'download_button')
        csv_downloads = [n for n in downloads if calls(n, 'delivery', 'delivery_zip')]
        self.assertEqual(len(csv_downloads), 1)
        self.assertIn(csv_downloads[0], calls(guards[0], 'st', 'download_button'))
        self.assertFalse(any(k.arg == 'mime' and isinstance(k.value, ast.Constant) and k.value.value == 'text/csv' for n in downloads for k in n.keywords))
        gate = calls(TREE, 'w', 'release_reasons')
        self.assertEqual(len(gate), 1)
        self.assertTrue(any(k.arg == 'complete_csv' and isinstance(k.value, ast.Constant)
                            and k.value.value is True for k in gate[0].keywords))
        self.assertTrue(any(k.arg == 'with_warnings' and isinstance(k.value, ast.Constant) and k.value.value is True for k in gate[0].keywords))
        self.assertLess(gate[0].lineno, guards[0].lineno)

    def test_processed_payroll_stops_before_csv_release(self):
        history = next(n for n in ast.walk(TREE) if isinstance(n, ast.If)
                       and ast.unparse(n.test) == "all((v['state'] == 'processed' for v in states.values()))")
        self.assertTrue(calls(history, 'st', 'stop'))
        self.assertLess(history.lineno, calls(TREE, 'w', 'release_reasons')[0].lineno)

    def test_identity_and_job_controls_remain_in_main(self):
        panel = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == 'person_panel')
        self.assertTrue(calls(panel, 'guided', 'identity_options'))
        self.assertTrue(calls(panel, 'guided', 'job_options'))
        self.assertTrue(calls(panel, 'st', 'selectbox'))
