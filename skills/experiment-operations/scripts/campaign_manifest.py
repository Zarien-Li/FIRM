#!/usr/bin/env python3
"""Atomic mechanical bookkeeping for multi-run research campaigns.

The manifest records execution facts only: cell identity, fingerprints,
dependencies, leases, attempts, artifacts, and mechanical status. Scientific
interpretation stays in PROJECT_STATE.json and the comparison contract.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid


STATUSES = {
    "planned",
    "ready",
    "claimed",
    "running",
    "output_written",
    "validated",
    "completed",
    "failed",
    "unknown",
    "invalidated",
    "cancelled",
}

ACTIVE_STATUSES = {"claimed", "running", "output_written", "validated"}
CLAIMABLE_STATUSES = {"planned", "ready"}
RELATION_FIELDS = ("retry_of", "reproduction_of", "invalidates")


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def load(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def parse_labels(values: list[str]) -> dict[str, str]:
    labels: dict[str, str] = {}
    for value in values:
        if "=" not in value:
            raise ValueError(f"label must be KEY=VALUE: {value}")
        key, label_value = value.split("=", 1)
        if not key or not label_value:
            raise ValueError(f"label must be KEY=VALUE: {value}")
        labels[key] = label_value
    return labels


def requirement_matches(required, provided) -> bool:
    if isinstance(required, list):
        return provided in required
    return provided == required


def labels_satisfied(cell: dict, labels: dict[str, str]) -> bool:
    requires = cell.get("requires") or {}
    if not isinstance(requires, dict):
        return False
    return all(
        requirement_matches(value, labels.get(key))
        for key, value in requires.items()
    )


def validate(data: dict, *, allow_pending_relations: bool = False) -> list[str]:
    errors: list[str] = []
    if data.get("schemaVersion") != 1:
        errors.append("schemaVersion must be 1")
    if not data.get("campaignId"):
        errors.append("campaignId is required")
    if not isinstance(data.get("protocol"), dict):
        errors.append("protocol must be an object")
    snapshot = data.get("comparison_contract_snapshot")
    if snapshot is not None:
        if not isinstance(snapshot, dict):
            errors.append("comparison_contract_snapshot must be an object")
        elif not snapshot.get("path") or not snapshot.get("sha256"):
            errors.append("comparison_contract_snapshot must contain path and sha256")

    cells = data.get("cells")
    if not isinstance(cells, list) or not cells:
        errors.append("cells must be a non-empty array")
        return errors

    ids: set[str] = set()
    by_id: dict[str, dict] = {}
    for index, cell in enumerate(cells):
        prefix = f"cells[{index}]"
        cell_id = cell.get("cellId")
        if not cell_id:
            errors.append(f"{prefix}.cellId is required")
        elif cell_id in ids:
            errors.append(f"duplicate cellId: {cell_id}")
        else:
            ids.add(cell_id)
            by_id[cell_id] = cell
        if not cell.get("fingerprint"):
            errors.append(f"{prefix}.fingerprint is required")
        if cell.get("status") not in STATUSES:
            errors.append(f"{prefix}.status must be one of {sorted(STATUSES)}")
        if not isinstance(cell.get("dependencies", []), list):
            errors.append(f"{prefix}.dependencies must be an array")
        if not isinstance(cell.get("attempts", []), list):
            errors.append(f"{prefix}.attempts must be an array")
        requires = cell.get("requires")
        if requires is not None and not isinstance(requires, dict):
            errors.append(f"{prefix}.requires must be an object")

    for cell in cells:
        cell_id = cell.get("cellId") or "<unknown>"
        for dependency in cell.get("dependencies", []):
            if dependency not in ids:
                errors.append(f"{cell_id} has unknown dependency {dependency}")
        for field in RELATION_FIELDS:
            target = cell.get(field)
            if target is not None and target not in ids:
                errors.append(f"{cell_id}.{field} references unknown cell {target}")

    if not allow_pending_relations:
        by_fingerprint: dict[str, list[str]] = {}
        for cell in cells:
            fingerprint = cell.get("fingerprint")
            cell_id = cell.get("cellId")
            if fingerprint and cell_id:
                by_fingerprint.setdefault(fingerprint, []).append(cell_id)
        for fingerprint, cell_ids in by_fingerprint.items():
            if len(cell_ids) < 2:
                continue
            for index, left_id in enumerate(cell_ids):
                for right_id in cell_ids[index + 1 :]:
                    left = by_id[left_id]
                    right = by_id[right_id]
                    related = any(
                        left.get(field) == right_id or right.get(field) == left_id
                        for field in RELATION_FIELDS
                    )
                    inactive = (
                        left.get("status") in {"invalidated", "cancelled"}
                        or right.get("status") in {"invalidated", "cancelled"}
                    )
                    if not (related or inactive):
                        errors.append(
                            f"duplicate fingerprint: {fingerprint} in {left_id} and {right_id}; "
                            "declare retry_of, reproduction_of, or invalidates"
                        )
    return errors


def atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp_name)


@contextlib.contextmanager
def locked(path: Path, *, allow_pending_relations: bool = False):
    lock_path = Path(f"{path}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        data = load(path)
        errors = validate(data, allow_pending_relations=allow_pending_relations)
        if errors:
            raise ValueError("; ".join(errors))
        yield data


def find_cell(data: dict, cell_id: str) -> dict:
    for cell in data["cells"]:
        if cell["cellId"] == cell_id:
            return cell
    raise ValueError(f"unknown cellId: {cell_id}")


def missing_dependencies(data: dict, cell: dict) -> list[str]:
    by_id = {item["cellId"]: item for item in data["cells"]}
    return [
        dependency
        for dependency in cell.get("dependencies", [])
        if by_id[dependency]["status"] != "completed"
    ]


def dependencies_complete(data: dict, cell: dict) -> bool:
    return not missing_dependencies(data, cell)


def cmd_validate(args: argparse.Namespace) -> dict:
    data = load(args.manifest)
    errors = validate(data)
    if errors:
        raise ValueError("; ".join(errors))
    return {"valid": True, "cells": len(data["cells"])}


def cmd_summary(args: argparse.Namespace) -> dict:
    data = load(args.manifest)
    errors = validate(data)
    if errors:
        raise ValueError("; ".join(errors))
    counts = {status: 0 for status in sorted(STATUSES)}
    expired: list[dict] = []
    current = dt.datetime.now(dt.timezone.utc)
    for cell in data["cells"]:
        counts[cell["status"]] += 1
        claim = cell.get("claim") or {}
        expires = claim.get("leaseExpiresAt")
        if expires and cell["status"] in ACTIVE_STATUSES:
            try:
                expired_at = dt.datetime.fromisoformat(expires)
            except ValueError:
                expired.append(
                    {
                        "cellId": cell["cellId"],
                        "worker": claim.get("worker"),
                        "error": "invalid leaseExpiresAt",
                    }
                )
                continue
            if expired_at < current:
                expired.append(
                    {
                        "cellId": cell["cellId"],
                        "worker": claim.get("worker"),
                        "leaseExpiresAt": expires,
                    }
                )
    return {
        "campaignId": data["campaignId"],
        "total": len(data["cells"]),
        "counts": counts,
        "expiredLeases": expired,
    }


def cmd_promote(args: argparse.Namespace) -> dict:
    with locked(args.manifest) as data:
        promoted: list[str] = []
        for cell in data["cells"]:
            if cell["status"] == "planned" and dependencies_complete(data, cell):
                cell["status"] = "ready"
                cell["readyAt"] = now()
                promoted.append(cell["cellId"])
        atomic_write(args.manifest, data)
        return {"promoted": promoted}


def cmd_claim(args: argparse.Namespace) -> dict:
    worker_labels = parse_labels(args.label)
    relation_args = {
        field: getattr(args, field)
        for field in RELATION_FIELDS
        if getattr(args, field)
    }
    with locked(
        args.manifest, allow_pending_relations=bool(relation_args)
    ) as data:
        if args.cell:
            cell = find_cell(data, args.cell)
            if cell["status"] in ACTIVE_STATUSES:
                owner = (cell.get("claim") or {}).get("worker", "another worker")
                raise ValueError(f"cell {args.cell} is already claimed by {owner}")
            if cell["status"] == "completed":
                raise ValueError(f"cell {args.cell} is already completed")
            if cell["status"] not in CLAIMABLE_STATUSES:
                raise ValueError(
                    f"cell {args.cell} is {cell['status']}, not claimable; requeue it first"
                )
            missing = missing_dependencies(data, cell)
            if missing:
                raise ValueError(
                    f"cell {args.cell} has incomplete dependencies: {', '.join(missing)}"
                )
            if not labels_satisfied(cell, worker_labels):
                raise ValueError(
                    f"cell {args.cell} requires labels {cell.get('requires')}; "
                    f"worker {args.worker} provides {worker_labels}"
                )
            candidate = cell
        else:
            candidates = [
                item
                for item in data["cells"]
                if item["status"] in CLAIMABLE_STATUSES
                and dependencies_complete(data, item)
                and labels_satisfied(item, worker_labels)
            ]
            if not candidates:
                blocked = []
                for item in data["cells"]:
                    if item["status"] not in CLAIMABLE_STATUSES:
                        continue
                    missing = missing_dependencies(data, item)
                    if missing:
                        blocked.append(f"{item['cellId']}: dependencies {', '.join(missing)}")
                    elif not labels_satisfied(item, worker_labels):
                        blocked.append(f"{item['cellId']}: labels {item.get('requires')}")
                detail = f" ({'; '.join(blocked)})" if blocked else ""
                raise ValueError(f"no claimable cell{detail}")
            candidate = candidates[0]

        known_ids = {item["cellId"] for item in data["cells"]}
        for field, value in relation_args.items():
            existing = candidate.get(field)
            if existing and existing != value:
                raise ValueError(
                    f"cell {candidate['cellId']} already declares {field}={existing}"
                )
            if value not in known_ids:
                raise ValueError(f"{field} references unknown cell {value}")
            candidate[field] = value

        if candidate["status"] == "planned":
            candidate["readyAt"] = now()
        token = uuid.uuid4().hex
        attempt_number = len(candidate.setdefault("attempts", [])) + 1
        attempt_id = f"{candidate['cellId']}#{attempt_number}"
        claim = {
            "worker": args.worker,
            "token": token,
            "claimedAt": now(),
            "attemptId": attempt_id,
            "labels": worker_labels,
        }
        if args.lease_seconds is not None:
            if args.lease_seconds <= 0:
                raise ValueError("--lease-seconds must be positive")
            claim["leaseExpiresAt"] = (
                dt.datetime.now(dt.timezone.utc)
                + dt.timedelta(seconds=args.lease_seconds)
            ).isoformat()
        candidate["status"] = "claimed"
        candidate["claim"] = claim
        pending_retry = candidate.pop("pending_retry_of", None)
        attempt = {
            "attempt": attempt_number,
            "attemptId": attempt_id,
            "worker": args.worker,
            "status": "claimed",
            "claimedAt": claim["claimedAt"],
        }
        if pending_retry:
            attempt["retry_of_attempt"] = pending_retry
        for field, value in relation_args.items():
            attempt[field] = value
        candidate["attempts"].append(attempt)

        errors = validate(data)
        if errors:
            raise ValueError("; ".join(errors))
        atomic_write(args.manifest, data)
        return {"cell": candidate, "leaseToken": token, "attemptId": attempt_id}


def require_claim(cell: dict, token: str) -> None:
    if cell.get("claim", {}).get("token") != token:
        raise ValueError("lease token does not own this cell")


def current_attempt(cell: dict) -> dict:
    attempts = cell.get("attempts", [])
    if not attempts:
        raise ValueError("cell has no started attempt")
    return attempts[-1]


def cmd_start(args: argparse.Namespace) -> dict:
    with locked(args.manifest) as data:
        cell = find_cell(data, args.cell)
        require_claim(cell, args.token)
        if cell["status"] != "claimed":
            raise ValueError(f"cell is {cell['status']}, expected claimed")
        attempts = cell.setdefault("attempts", [])
        if (
            attempts
            and attempts[-1].get("status") == "claimed"
            and not attempts[-1].get("attemptPath")
        ):
            attempt = attempts[-1]
        else:
            attempt_number = len(attempts) + 1
            attempt = {
                "attempt": attempt_number,
                "attemptId": f"{cell['cellId']}#{attempt_number}",
                "worker": cell["claim"]["worker"],
                "status": "claimed",
                "claimedAt": cell["claim"].get("claimedAt", now()),
            }
            attempts.append(attempt)
        attempt_path = Path(args.attempt_path)
        attempt_path.mkdir(parents=True, exist_ok=False)
        attempt.update(
            runId=args.run_id,
            attemptPath=str(attempt_path),
            startedAt=now(),
            status="running",
        )
        cell["status"] = "running"
        atomic_write(args.manifest, data)
        return {"cellId": cell["cellId"], "attempt": attempt}


def parse_artifacts(values: list[str]) -> dict[str, str]:
    artifacts: dict[str, str] = {}
    for value in values:
        if "=" not in value:
            raise ValueError(f"artifact must be NAME=PATH: {value}")
        name, path = value.split("=", 1)
        if not name or not path:
            raise ValueError(f"artifact must be NAME=PATH: {value}")
        if not Path(path).exists():
            raise ValueError(f"artifact does not exist: {path}")
        artifacts[name] = path
    return artifacts


def require_within_attempt(path: Path, attempt: dict, label: str) -> None:
    attempt_root = Path(attempt["attemptPath"]).resolve()
    resolved = path.resolve()
    try:
        resolved.relative_to(attempt_root)
    except ValueError as error:
        raise ValueError(f"{label} must be inside active attempt path: {resolved}") from error


def same_path(left: str, right: str) -> bool:
    return Path(left).resolve() == Path(right).resolve()


def artifacts_match(left: dict[str, str], right: dict[str, str]) -> bool:
    if set(left) != set(right):
        return False
    return all(same_path(left[key], right[key]) for key in left)


def completed_attempt(cell: dict, run_id: str) -> dict | None:
    for attempt in reversed(cell.get("attempts", [])):
        if attempt.get("status") == "completed" and attempt.get("runId") == run_id:
            return attempt
    return None


def cmd_output(args: argparse.Namespace) -> dict:
    artifacts = parse_artifacts(args.artifact)
    with locked(args.manifest) as data:
        cell = find_cell(data, args.cell)
        require_claim(cell, args.token)
        attempt = current_attempt(cell)
        if cell["status"] != "running" or attempt.get("runId") != args.run_id:
            raise ValueError("run identity does not match the active attempt")
        for name, artifact in artifacts.items():
            require_within_attempt(Path(artifact), attempt, f"artifact {name}")
        attempt["outputs"] = artifacts
        attempt["outputWrittenAt"] = now()
        attempt["status"] = "output_written"
        cell["status"] = "output_written"
        atomic_write(args.manifest, data)
        return {"cellId": cell["cellId"], "attempt": attempt}


def cmd_validate_cell(args: argparse.Namespace) -> dict:
    if not args.marker.exists():
        raise ValueError(f"completion marker does not exist: {args.marker}")
    artifacts = parse_artifacts(args.artifact)
    with locked(args.manifest) as data:
        cell = find_cell(data, args.cell)
        require_claim(cell, args.token)
        attempt = current_attempt(cell)
        if attempt.get("runId") != args.run_id:
            raise ValueError("run identity does not match the active attempt")
        if cell["status"] not in {"running", "output_written"}:
            raise ValueError(
                f"cell is {cell['status']}, expected running or output_written"
            )
        require_within_attempt(args.marker, attempt, "completion marker")
        for name, artifact in artifacts.items():
            require_within_attempt(Path(artifact), attempt, f"artifact {name}")
        if cell["status"] == "running":
            attempt["outputWrittenAt"] = now()
        attempt.update(
            completionMarker=str(args.marker),
            artifacts=artifacts,
            validatedAt=now(),
            status="validated",
        )
        cell["status"] = "validated"
        atomic_write(args.manifest, data)
        return {"cellId": cell["cellId"], "attempt": attempt}


def cmd_complete(args: argparse.Namespace) -> dict:
    if not args.marker.exists():
        raise ValueError(f"completion marker does not exist: {args.marker}")
    artifacts = parse_artifacts(args.artifact)
    with locked(args.manifest) as data:
        cell = find_cell(data, args.cell)
        if cell["status"] == "completed":
            attempt = completed_attempt(cell, args.run_id)
            if attempt is None:
                raise ValueError(
                    f"cell {args.cell} is already completed by a different run"
                )
            marker_matches = attempt.get("completionMarker") and same_path(
                attempt["completionMarker"], str(args.marker)
            )
            artifact_matches = attempt.get("artifacts") and artifacts_match(
                attempt["artifacts"], artifacts
            )
            if not (marker_matches and artifact_matches):
                raise ValueError(
                    f"cell {args.cell} is already completed with different evidence"
                )
            return {
                "cellId": cell["cellId"],
                "attempt": attempt,
                "idempotent": True,
            }

        require_claim(cell, args.token)
        attempt = current_attempt(cell)
        if attempt.get("runId") != args.run_id:
            raise ValueError("run identity does not match the active attempt")
        if cell["status"] not in {"running", "output_written", "validated"}:
            raise ValueError(
                f"cell is {cell['status']}, expected running, output_written, or validated"
            )
        require_within_attempt(args.marker, attempt, "completion marker")
        for name, artifact in artifacts.items():
            require_within_attempt(Path(artifact), attempt, f"artifact {name}")
        if cell["status"] == "validated":
            if attempt.get("completionMarker") and not same_path(
                attempt["completionMarker"], str(args.marker)
            ):
                raise ValueError("completion marker differs from validated evidence")
            if attempt.get("artifacts") and not artifacts_match(
                attempt["artifacts"], artifacts
            ):
                raise ValueError("completion artifacts differ from validated evidence")
        if cell["status"] == "running":
            attempt["outputWrittenAt"] = now()
        if cell["status"] in {"running", "output_written"}:
            attempt["validatedAt"] = now()
        attempt.update(
            status="completed",
            completedAt=now(),
            completionMarker=str(args.marker),
            artifacts=artifacts,
        )
        cell["status"] = "completed"
        cell.pop("claim", None)
        atomic_write(args.manifest, data)
        return {"cellId": cell["cellId"], "attempt": attempt}


def cmd_fail(args: argparse.Namespace) -> dict:
    with locked(args.manifest) as data:
        cell = find_cell(data, args.cell)
        require_claim(cell, args.token)
        attempt = current_attempt(cell)
        if attempt.get("runId") != args.run_id:
            raise ValueError("run identity does not match the active attempt")
        if cell["status"] not in {"running", "output_written", "validated"}:
            raise ValueError(f"cell is {cell['status']}, expected an active attempt")
        attempt.update(status="failed", finishedAt=now(), failure=args.reason)
        cell["status"] = "failed"
        cell.pop("claim", None)
        atomic_write(args.manifest, data)
        return {"cellId": cell["cellId"], "attempt": attempt}


def cmd_mark_unknown(args: argparse.Namespace) -> dict:
    with locked(args.manifest) as data:
        cell = find_cell(data, args.cell)
        require_claim(cell, args.token)
        if cell["status"] not in {"claimed", "running", "output_written"}:
            raise ValueError(
                f"cell is {cell['status']}, expected claimed, running, or output_written"
            )
        attempt = current_attempt(cell)
        attempt.update(status="unknown", unknownAt=now(), unknownReason=args.reason)
        cell["status"] = "unknown"
        cell["unknownReason"] = args.reason
        atomic_write(args.manifest, data)
        return {"cellId": cell["cellId"], "attempt": attempt}


def cmd_requeue(args: argparse.Namespace) -> dict:
    with locked(args.manifest) as data:
        cell = find_cell(data, args.cell)
        if cell["status"] not in {
            "planned",
            "ready",
            "claimed",
            "running",
            "output_written",
            "validated",
            "failed",
            "unknown",
        }:
            raise ValueError(f"cannot requeue cell in status {cell['status']}")
        pending_retry = None
        if cell["status"] == "claimed":
            attempt = current_attempt(cell)
            attempt.update(
                status="abandoned", finishedAt=now(), interruption=args.reason
            )
            pending_retry = attempt.get("attemptId")
        elif cell["status"] in {"running", "output_written", "validated", "unknown"}:
            attempt = current_attempt(cell)
            attempt.update(
                status="interrupted", finishedAt=now(), interruption=args.reason
            )
            pending_retry = attempt.get("attemptId")
        elif cell["status"] == "failed":
            pending_retry = current_attempt(cell).get("attemptId")
        cell["status"] = "planned"
        if pending_retry:
            cell["pending_retry_of"] = pending_retry
        cell.pop("claim", None)
        cell["requeueReason"] = args.reason
        cell["requeuedAt"] = now()
        atomic_write(args.manifest, data)
        return {"cellId": cell["cellId"], "status": "planned"}


def cmd_invalidate(args: argparse.Namespace) -> dict:
    with locked(args.manifest) as data:
        cell = find_cell(data, args.cell)
        if cell["status"] == "invalidated":
            return {
                "cellId": cell["cellId"],
                "status": "invalidated",
                "idempotent": True,
            }
        if cell["status"] == "cancelled":
            raise ValueError(f"cell {args.cell} is cancelled")
        cell["status"] = "invalidated"
        cell["invalidatedAt"] = now()
        cell["invalidationReason"] = args.reason
        cell.pop("claim", None)
        atomic_write(args.manifest, data)
        return {"cellId": cell["cellId"], "status": "invalidated"}


def cmd_cancel(args: argparse.Namespace) -> dict:
    with locked(args.manifest) as data:
        cell = find_cell(data, args.cell)
        if cell["status"] == "cancelled":
            return {
                "cellId": cell["cellId"],
                "status": "cancelled",
                "idempotent": True,
            }
        if cell["status"] in {"completed", "invalidated"}:
            raise ValueError(f"cannot cancel cell in status {cell['status']}")
        if cell["status"] == "claimed":
            attempt = current_attempt(cell)
            attempt.update(
                status="abandoned", finishedAt=now(), cancellation=args.reason
            )
        cell["status"] = "cancelled"
        cell["cancelledAt"] = now()
        cell["cancelReason"] = args.reason
        cell.pop("claim", None)
        atomic_write(args.manifest, data)
        return {"cellId": cell["cellId"], "status": "cancelled"}


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    sub = root.add_subparsers(dest="command", required=True)
    for name in ("validate", "summary", "promote"):
        command = sub.add_parser(name)
        command.add_argument("manifest", type=Path)

    claim = sub.add_parser("claim")
    claim.add_argument("manifest", type=Path)
    claim.add_argument("--worker", required=True)
    claim.add_argument("--cell")
    claim.add_argument("--label", action="append", default=[])
    claim.add_argument("--lease-seconds", type=int)
    claim.add_argument("--retry-of")
    claim.add_argument("--reproduction-of")
    claim.add_argument("--invalidates")

    start = sub.add_parser("start")
    start.add_argument("manifest", type=Path)
    start.add_argument("--cell", required=True)
    start.add_argument("--token", required=True)
    start.add_argument("--run-id", required=True)
    start.add_argument("--attempt-path", required=True, type=Path)

    output = sub.add_parser("output")
    output.add_argument("manifest", type=Path)
    output.add_argument("--cell", required=True)
    output.add_argument("--token", required=True)
    output.add_argument("--run-id", required=True)
    output.add_argument("--artifact", action="append", default=[], required=True)

    validate_cell = sub.add_parser("validate-cell")
    validate_cell.add_argument("manifest", type=Path)
    validate_cell.add_argument("--cell", required=True)
    validate_cell.add_argument("--token", required=True)
    validate_cell.add_argument("--run-id", required=True)
    validate_cell.add_argument("--marker", required=True, type=Path)
    validate_cell.add_argument("--artifact", action="append", default=[])

    complete = sub.add_parser("complete")
    complete.add_argument("manifest", type=Path)
    complete.add_argument("--cell", required=True)
    complete.add_argument("--token", required=True)
    complete.add_argument("--run-id", required=True)
    complete.add_argument("--marker", required=True, type=Path)
    complete.add_argument("--artifact", action="append", default=[])

    fail = sub.add_parser("fail")
    fail.add_argument("manifest", type=Path)
    fail.add_argument("--cell", required=True)
    fail.add_argument("--token", required=True)
    fail.add_argument("--run-id", required=True)
    fail.add_argument("--reason", required=True)

    unknown = sub.add_parser("mark-unknown")
    unknown.add_argument("manifest", type=Path)
    unknown.add_argument("--cell", required=True)
    unknown.add_argument("--token", required=True)
    unknown.add_argument("--reason", required=True)

    requeue = sub.add_parser("requeue")
    requeue.add_argument("manifest", type=Path)
    requeue.add_argument("--cell", required=True)
    requeue.add_argument("--reason", required=True)

    invalidate = sub.add_parser("invalidate")
    invalidate.add_argument("manifest", type=Path)
    invalidate.add_argument("--cell", required=True)
    invalidate.add_argument("--reason", required=True)

    cancel = sub.add_parser("cancel")
    cancel.add_argument("manifest", type=Path)
    cancel.add_argument("--cell", required=True)
    cancel.add_argument("--reason", required=True)

    return root


def main() -> int:
    args = parser().parse_args()
    commands = {
        "validate": cmd_validate,
        "summary": cmd_summary,
        "promote": cmd_promote,
        "claim": cmd_claim,
        "start": cmd_start,
        "output": cmd_output,
        "validate-cell": cmd_validate_cell,
        "complete": cmd_complete,
        "fail": cmd_fail,
        "mark-unknown": cmd_mark_unknown,
        "requeue": cmd_requeue,
        "invalidate": cmd_invalidate,
        "cancel": cmd_cancel,
    }
    try:
        result = commands[args.command](args)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(json.dumps({"ok": False, "error": str(error)}), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, **result}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
