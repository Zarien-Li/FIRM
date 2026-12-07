#!/usr/bin/env python3
"""Regression tests for evidence-lineage invalidation and stale-reference scans."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "evidence_lineage.py"
FIXTURE = HERE / "evidence_registry_fixture.json"
STALE = HERE / "stale_handoff.md"


def entry(depends_on, status="valid", supports=None):
    return {
        "status": status,
        "depends_on": depends_on,
        "artifacts": [],
        "supports": supports or [],
        "reason": None,
        "superseded_by": None,
    }


class EvidenceLineageTest(unittest.TestCase):
    def run_tool(self, *args: str) -> tuple[int, dict]:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode, json.loads(result.stdout)

    def test_dry_run_scans_pending_invalidation_closure(self) -> None:
        code, result = self.run_tool(
            str(FIXTURE),
            "--invalidate",
            "anchor.eval.v1",
            "--scan",
            str(STALE),
        )
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["impacted_evidence"],
            ["anchor.eval.v1", "result.main.v1", "run.seed0.v1"],
        )
        self.assertEqual(result["impacted_claims"], ["C1", "Table1"])
        self.assertTrue(
            any(
                finding["evidence_id"] == "result.main.v1"
                for finding in result["stale_references"]
            )
        )
        self.assertFalse(result["written"])

    def test_write_persists_transitive_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "registry.json"
            registry.write_bytes(FIXTURE.read_bytes())
            code, result = self.run_tool(
                str(registry),
                "--invalidate",
                "anchor.eval.v1",
                "--write",
            )
            self.assertEqual(code, 0)
            self.assertTrue(result["ok"])
            self.assertTrue(result["written"])
            data = json.loads(registry.read_text(encoding="utf-8"))
            self.assertTrue(
                all(
                    data["evidence"][evidence_id]["status"] == "invalidated"
                    for evidence_id in data["evidence"]
                )
            )


    def write_registry(self, tmp: str, evidence: dict) -> Path:
        path = Path(tmp) / "registry.json"
        path.write_text(
            json.dumps({"schema_version": 1, "evidence": evidence}, indent=2),
            encoding="utf-8",
        )
        return path

    def test_diamond_dependency_invalidates_all_supports(self) -> None:
        evidence = {
            "D": entry([]),
            "B": entry(["D"]),
            "C": entry(["D"]),
            "A": entry(["B", "C"], supports=["C1"]),
        }
        with tempfile.TemporaryDirectory() as tmp:
            registry = self.write_registry(tmp, evidence)
            code, result = self.run_tool(str(registry), "--invalidate", "D")
        self.assertEqual(code, 0)
        self.assertEqual(result["impacted_evidence"], ["A", "B", "C", "D"])
        self.assertEqual(result["impacted_claims"], ["C1"])
        self.assertEqual(result["weakened_evidence"], {})

    def test_independent_path_preserves_downstream(self) -> None:
        evidence = {
            "B": entry([]),
            "C": entry([]),
            "A": entry(["B", "C"], supports=["C1"]),
        }
        with tempfile.TemporaryDirectory() as tmp:
            registry = self.write_registry(tmp, evidence)
            code, result = self.run_tool(str(registry), "--invalidate", "B")
        self.assertEqual(code, 0)
        self.assertEqual(result["impacted_evidence"], ["B"])
        self.assertEqual(result["impacted_claims"], [])
        self.assertEqual(result["weakened_evidence"], {"A": ["C"]})
        self.assertEqual(result["weakened_claims"], ["C1"])

    def test_write_records_weakened_support(self) -> None:
        evidence = {
            "B": entry([]),
            "C": entry([]),
            "A": entry(["B", "C"], supports=["C1"]),
        }
        with tempfile.TemporaryDirectory() as tmp:
            registry = self.write_registry(tmp, evidence)
            code, result = self.run_tool(str(registry), "--invalidate", "B", "--write")
            data = json.loads(registry.read_text(encoding="utf-8"))
        self.assertEqual(code, 0)
        self.assertTrue(result["written"])
        self.assertEqual(data["evidence"]["B"]["status"], "invalidated")
        self.assertEqual(data["evidence"]["A"]["status"], "valid")
        self.assertIn("weakened", data["evidence"]["A"]["reason"])
        self.assertIn("C", data["evidence"]["A"]["reason"])

    def test_superseded_support_does_not_preserve_downstream(self) -> None:
        evidence = {
            "B": entry([]),
            "C": entry([], status="superseded"),
            "A": entry(["B", "C"]),
        }
        with tempfile.TemporaryDirectory() as tmp:
            registry = self.write_registry(tmp, evidence)
            code, result = self.run_tool(str(registry), "--invalidate", "B")
        self.assertEqual(code, 0)
        self.assertEqual(result["impacted_evidence"], ["A", "B"])
        self.assertEqual(result["weakened_evidence"], {})

if __name__ == "__main__":
    unittest.main()
