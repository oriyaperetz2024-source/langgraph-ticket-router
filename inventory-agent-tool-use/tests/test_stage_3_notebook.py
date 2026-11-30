import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import nbformat

from build_stage_3_notebook import OUTPUT, ROOT, build_notebook


class StandaloneNotebookTests(unittest.TestCase):
    def test_notebook_schema_syntax_and_reproducibility(self):
        notebook = nbformat.read(OUTPUT, as_version=4)
        nbformat.validate(notebook)
        self.assertEqual(json.loads(OUTPUT.read_text(encoding="utf-8")), build_notebook())
        self.assertEqual(next(cell for cell in notebook.cells if cell.cell_type == "code").id, "setup")
        repo_modules = {"inventory_service", "inventory_agent", "inventory_notebook_cells"}
        for cell in notebook.cells:
            if cell.cell_type != "code":
                continue
            self.assertIsNone(cell.execution_count)
            self.assertFalse(cell.outputs)
            for node in ast.walk(ast.parse(cell.source)):
                if isinstance(node, ast.ImportFrom):
                    self.assertNotIn(node.module, repo_modules)
                elif isinstance(node, ast.Import):
                    self.assertTrue(repo_modules.isdisjoint(alias.name for alias in node.names))

    def _run_inline(self, mode):
        paths = []
        for entry in sys.path:
            if not entry:
                continue
            path = Path(entry).resolve()
            if not path.is_relative_to(ROOT) or path.name in {
                ".stage3-test-deps", ".stage4-test-deps", ".evidence-test-deps", ".supplier-test-deps",
            }:
                paths.append(str(path))
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.run([
                sys.executable, "-I", "-B", "-X", "utf8", str(ROOT / "tests" / "stage3_inline_harness.py"),
                str(OUTPUT), mode, *paths,
            ], cwd=cwd, capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Inline notebook {mode} passed.", result.stdout)

    def test_inline_graph_with_scripted_model(self):
        self._run_inline("scripted")

    def test_inline_disruption_recovers_from_invalid_lead_evidence(self):
        self._run_inline("lead-evidence")

    def test_inline_consolidation_accepts_supplier_display_name(self):
        self._run_inline("supplier-name")

    @unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL to an empty disposable database.")
    def test_inline_graph_postgres_reconnection(self):
        self._run_inline("reconnect")
