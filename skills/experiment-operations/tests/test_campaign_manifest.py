import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).parents[1] / "scripts" / "campaign_manifest.py"


def run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        check=False,
        capture_output=True,
        text=True,
    )


def cell(cell_id, fingerprint=None, status="planned", **extra):
    payload = {
        "cellId": cell_id,
        "fingerprint": fingerprint or f"f-{cell_id}",
        "status": status,
        "dependencies": [],
        "attempts": [],
    }
    payload.update(extra)
    return payload


class CampaignManifestTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.manifest = self.root / "CAMPAIGN_MANIFEST.json"

    def tearDown(self):
        self.temp.cleanup()

    def write(self, cells, **extra):
        payload = {
            "schemaVersion": 1,
            "campaignId": "c1",
            "protocol": {},
            "cells": cells,
        }
        payload.update(extra)
        self.manifest.write_text(json.dumps(payload), encoding="utf-8")

    def read(self):
        return json.loads(self.manifest.read_text(encoding="utf-8"))

    def claim(self, worker="w1", *extra):
        result = run("claim", self.manifest, "--worker", worker, *extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def start(self, token, attempt_name="attempt-1", run_id="r1", cell_id="a"):
        attempt_dir = self.root / attempt_name
        result = run(
            "start",
            self.manifest,
            "--cell",
            cell_id,
            "--token",
            token,
            "--run-id",
            run_id,
            "--attempt-path",
            attempt_dir,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return attempt_dir

    def test_claim_start_complete_and_no_duplicate_claim(self):
        self.write([cell("a")])

        payload = self.claim()
        token = payload["leaseToken"]
        self.assertEqual(run("claim", self.manifest, "--worker", "w2").returncode, 2)

        attempt_dir = self.start(token)
        result = attempt_dir / "result.json"
        marker = attempt_dir / "DONE"
        result.write_text("{}", encoding="utf-8")
        marker.write_text("ok\n", encoding="utf-8")
        completed = run(
            "complete",
            self.manifest,
            "--cell",
            "a",
            "--token",
            token,
            "--run-id",
            "r1",
            "--marker",
            marker,
            "--artifact",
            f"result={result}",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.read()["cells"][0]["status"], "completed")

    def test_duplicate_fingerprint_is_rejected(self):
        self.write([cell("a", fingerprint="same"), cell("b", fingerprint="same")])
        self.assertEqual(run("validate", self.manifest).returncode, 2)

    def test_duplicate_fingerprint_allowed_with_retry_relationship(self):
        self.write(
            [
                cell("a", fingerprint="same", status="completed"),
                cell("b", fingerprint="same", retry_of="a"),
            ]
        )
        self.assertEqual(run("validate", self.manifest).returncode, 0)

    def test_requeue_closes_running_attempt_before_new_claim(self):
        self.write(
            [
                cell(
                    "a",
                    status="running",
                    claim={"worker": "w1", "token": "t1"},
                    attempts=[
                        {
                            "attempt": 1,
                            "runId": "r1",
                            "status": "running",
                            "attemptPath": str(self.root / "attempt-1"),
                        }
                    ],
                )
            ]
        )
        result = run("requeue", self.manifest, "--cell", "a", "--reason", "host interruption")
        self.assertEqual(result.returncode, 0, result.stderr)
        cell_payload = self.read()["cells"][0]
        self.assertEqual(cell_payload["status"], "planned")
        self.assertEqual(cell_payload["attempts"][0]["status"], "interrupted")
        self.assertNotIn("claim", cell_payload)

    def test_completion_cannot_borrow_marker_from_another_attempt(self):
        attempt_dir = self.root / "attempt-1"
        attempt_dir.mkdir()
        self.write(
            [
                cell(
                    "a",
                    status="running",
                    claim={"worker": "w1", "token": "t1"},
                    attempts=[
                        {
                            "attempt": 1,
                            "runId": "r1",
                            "status": "running",
                            "attemptPath": str(attempt_dir),
                        }
                    ],
                )
            ]
        )
        foreign = self.root / "foreign"
        foreign.mkdir()
        marker = foreign / "DONE"
        result = foreign / "result.json"
        marker.write_text("ok\n", encoding="utf-8")
        result.write_text("{}", encoding="utf-8")
        completed = run(
            "complete",
            self.manifest,
            "--cell",
            "a",
            "--token",
            "t1",
            "--run-id",
            "r1",
            "--marker",
            marker,
            "--artifact",
            f"result={result}",
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("inside active attempt path", completed.stderr)

    def test_claim_respects_resource_labels(self):
        self.write([cell("a", requires={"gpu": "A100"})])
        denied = run(
            "claim", self.manifest, "--worker", "w1", "--cell", "a", "--label", "gpu=H100"
        )
        self.assertEqual(denied.returncode, 2)
        self.assertIn("requires labels", denied.stderr)
        self.assertEqual(
            run("claim", self.manifest, "--worker", "w1", "--label", "gpu=H100").returncode,
            2,
        )
        allowed = run("claim", self.manifest, "--worker", "w2", "--label", "gpu=A100")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_second_worker_gets_explicit_already_claimed(self):
        self.write([cell("a")])
        self.claim("w1", "--cell", "a")
        second = run("claim", self.manifest, "--worker", "w2", "--cell", "a")
        self.assertEqual(second.returncode, 2)
        self.assertIn("already claimed", second.stderr)

    def test_complete_is_idempotent(self):
        self.write([cell("a")])
        token = self.claim()["leaseToken"]
        attempt_dir = self.start(token)
        marker = attempt_dir / "DONE"
        result = attempt_dir / "result.json"
        marker.write_text("ok\n", encoding="utf-8")
        result.write_text("{}", encoding="utf-8")
        args = (
            "complete",
            self.manifest,
            "--cell",
            "a",
            "--token",
            token,
            "--run-id",
            "r1",
            "--marker",
            marker,
            "--artifact",
            f"result={result}",
        )
        first = run(*args)
        self.assertEqual(first.returncode, 0, first.stderr)
        second = run(*args)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertTrue(json.loads(second.stdout)["idempotent"])
        self.assertEqual(len(self.read()["cells"][0]["attempts"]), 1)

    def test_output_validate_complete_stages(self):
        self.write([cell("a")])
        token = self.claim()["leaseToken"]
        attempt_dir = self.start(token)
        result = attempt_dir / "result.json"
        result.write_text("{}", encoding="utf-8")
        output = run(
            "output",
            self.manifest,
            "--cell",
            "a",
            "--token",
            token,
            "--run-id",
            "r1",
            "--artifact",
            f"result={result}",
        )
        self.assertEqual(output.returncode, 0, output.stderr)
        self.assertEqual(self.read()["cells"][0]["status"], "output_written")

        marker = attempt_dir / "DONE"
        marker.write_text("ok\n", encoding="utf-8")
        validated = run(
            "validate-cell",
            self.manifest,
            "--cell",
            "a",
            "--token",
            token,
            "--run-id",
            "r1",
            "--marker",
            marker,
            "--artifact",
            f"result={result}",
        )
        self.assertEqual(validated.returncode, 0, validated.stderr)
        self.assertEqual(self.read()["cells"][0]["status"], "validated")

        completed = run(
            "complete",
            self.manifest,
            "--cell",
            "a",
            "--token",
            token,
            "--run-id",
            "r1",
            "--marker",
            marker,
            "--artifact",
            f"result={result}",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.read()["cells"][0]["status"], "completed")

    def test_unknown_blocks_reclaim_until_requeue(self):
        self.write([cell("a")])
        token = self.claim()["leaseToken"]
        self.start(token)
        unknown = run(
            "mark-unknown",
            self.manifest,
            "--cell",
            "a",
            "--token",
            token,
            "--reason",
            "marker write failed",
        )
        self.assertEqual(unknown.returncode, 0, unknown.stderr)
        blocked = run("claim", self.manifest, "--worker", "w2", "--cell", "a")
        self.assertEqual(blocked.returncode, 2)
        requeue = run("requeue", self.manifest, "--cell", "a", "--reason", "reconciled")
        self.assertEqual(requeue.returncode, 0, requeue.stderr)
        reclaimed = run("claim", self.manifest, "--worker", "w2", "--cell", "a")
        self.assertEqual(reclaimed.returncode, 0, reclaimed.stderr)

    def test_expired_lease_is_reported_not_auto_reclaimed(self):
        self.write([cell("a")])
        self.claim("w1", "--lease-seconds", "60")
        data = self.read()
        data["cells"][0]["claim"]["leaseExpiresAt"] = "2000-01-01T00:00:00+00:00"
        self.manifest.write_text(json.dumps(data), encoding="utf-8")
        summary = run("summary", self.manifest)
        self.assertEqual(summary.returncode, 0, summary.stderr)
        payload = json.loads(summary.stdout)
        self.assertEqual(payload["expiredLeases"][0]["cellId"], "a")
        self.assertEqual(self.read()["cells"][0]["status"], "claimed")
        blocked = run("claim", self.manifest, "--worker", "w2", "--cell", "a")
        self.assertEqual(blocked.returncode, 2)

    def test_complete_rejects_missing_artifact(self):
        self.write([cell("a")])
        token = self.claim()["leaseToken"]
        attempt_dir = self.start(token)
        marker = attempt_dir / "DONE"
        marker.write_text("ok\n", encoding="utf-8")
        missing = attempt_dir / "missing.json"
        completed = run(
            "complete",
            self.manifest,
            "--cell",
            "a",
            "--token",
            token,
            "--run-id",
            "r1",
            "--marker",
            marker,
            "--artifact",
            f"result={missing}",
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("artifact does not exist", completed.stderr)
        self.assertEqual(self.read()["cells"][0]["status"], "running")

    def test_promote_moves_dependency_ready_cells(self):
        self.write([cell("a"), cell("b", dependencies=["a"])])
        promoted = run("promote", self.manifest)
        self.assertEqual(promoted.returncode, 0, promoted.stderr)
        statuses = {item["cellId"]: item["status"] for item in self.read()["cells"]}
        self.assertEqual(statuses["a"], "ready")
        self.assertEqual(statuses["b"], "planned")

    def test_requeue_links_next_attempt_to_interrupted_one(self):
        self.write([cell("a")])
        token = self.claim()["leaseToken"]
        self.start(token)
        requeue = run(
            "requeue", self.manifest, "--cell", "a", "--reason", "checkpoint incompatible"
        )
        self.assertEqual(requeue.returncode, 0, requeue.stderr)
        second = self.claim("w2")
        self.assertEqual(second["attemptId"], "a#2")
        attempts = self.read()["cells"][0]["attempts"]
        self.assertEqual(attempts[0]["status"], "interrupted")
        self.assertEqual(attempts[1]["retry_of_attempt"], "a#1")

    def test_invalidate_completed_cell_allows_retry_fingerprint(self):
        self.write([cell("a", status="completed", fingerprint="same")])
        invalidated = run("invalidate", self.manifest, "--cell", "a", "--reason", "population was wrong")
        self.assertEqual(invalidated.returncode, 0, invalidated.stderr)
        data = self.read()
        data["cells"].append(cell("b", fingerprint="same"))
        self.manifest.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(run("validate", self.manifest).returncode, 0)


if __name__ == "__main__":
    unittest.main()
