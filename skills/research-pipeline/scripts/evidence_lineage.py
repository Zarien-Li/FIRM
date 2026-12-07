#!/usr/bin/env python3
"""Validate claim-bearing evidence lineage and compute invalidation impact."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


ALLOWED_STATUSES = {"provisional", "valid", "invalidated", "superseded"}


def load_registry(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if data.get("schema_version") != 1 or not isinstance(data.get("evidence"), dict):
        raise ValueError("registry must have schema_version=1 and an evidence object")
    return data


def validate_registry(data: dict) -> list[str]:
    errors: list[str] = []
    evidence = data["evidence"]
    for evidence_id, item in evidence.items():
        if not isinstance(item, dict):
            errors.append(f"{evidence_id}: entry is not an object")
            continue
        if item.get("status") not in ALLOWED_STATUSES:
            errors.append(f"{evidence_id}: invalid status {item.get('status')!r}")
        for field in ("depends_on", "artifacts", "supports"):
            if not isinstance(item.get(field, []), list):
                errors.append(f"{evidence_id}: {field} must be a list")
        for dependency in item.get("depends_on", []):
            if dependency not in evidence:
                errors.append(f"{evidence_id}: unknown dependency {dependency!r}")
    return errors


INVALID_SUPPORT_STATUSES = {"invalidated", "superseded"}


def is_invalid_support(data: dict, evidence_id: str, impacted: set[str]) -> bool:
    item = data["evidence"][evidence_id]
    return evidence_id in impacted or item.get("status") in INVALID_SUPPORT_STATUSES


def descendants(data: dict, roots: set[str]) -> set[str]:
    """Return evidence whose every support path is invalidated.

    ``depends_on`` lists independent support paths. A node stays valid when at
    least one dependency remains valid; it is impacted only when all of its
    supports are invalidated or themselves impacted. This preserves the
    independent-path case instead of invalidating every transitive descendant.
    """
    evidence = data["evidence"]
    impacted = set(roots)
    changed = True
    while changed:
        changed = False
        for evidence_id, item in evidence.items():
            if evidence_id in impacted:
                continue
            dependencies = item.get("depends_on", [])
            if not dependencies:
                continue
            if all(is_invalid_support(data, dep, impacted) for dep in dependencies):
                impacted.add(evidence_id)
                changed = True
    return impacted


def weakened(data: dict, impacted: set[str]) -> dict[str, list[str]]:
    """Return valid evidence that lost some, but not all, of its support."""
    result: dict[str, list[str]] = {}
    for evidence_id, item in data["evidence"].items():
        if evidence_id in impacted:
            continue
        dependencies = item.get("depends_on", [])
        if not dependencies:
            continue
        valid = [dep for dep in dependencies if not is_invalid_support(data, dep, impacted)]
        invalid = [dep for dep in dependencies if is_invalid_support(data, dep, impacted)]
        if valid and invalid:
            result[evidence_id] = valid
    return result


def scan_assets(
    data: dict, paths: list[Path], pending_invalidations: set[str] | None = None
) -> list[dict]:
    invalidated = {
        evidence_id
        for evidence_id, item in data["evidence"].items()
        if item.get("status") == "invalidated"
    }
    invalidated.update(pending_invalidations or set())

    needles: dict[str, str] = {}
    for evidence_id, item in data["evidence"].items():
        if evidence_id not in invalidated:
            continue
        needles[evidence_id] = evidence_id
        for artifact in item.get("artifacts", []):
            needles[artifact] = evidence_id

    findings: list[dict] = []
    for path in paths:
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for needle, evidence_id in needles.items():
                if needle and needle in line:
                    findings.append(
                        {
                            "file": str(path),
                            "line": lineno,
                            "evidence_id": evidence_id,
                            "matched": needle,
                        }
                    )
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path)
    parser.add_argument("--invalidate", action="append", default=[])
    parser.add_argument("--reason", default="material validity failure")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--scan", action="append", default=[], type=Path)
    args = parser.parse_args()

    try:
        data = load_registry(args.registry)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2))
        return 2

    errors = validate_registry(data)
    missing_roots = sorted(set(args.invalidate) - set(data["evidence"]))
    errors.extend(f"unknown invalidation root {root!r}" for root in missing_roots)
    if errors:
        print(json.dumps({"ok": False, "errors": errors}, indent=2))
        return 2

    impacted = descendants(data, set(args.invalidate)) if args.invalidate else set()
    weakened_evidence = weakened(data, impacted)
    if args.write and (impacted or weakened_evidence):
        for evidence_id in impacted:
            item = data["evidence"][evidence_id]
            item["status"] = "invalidated"
            item["reason"] = args.reason
        for evidence_id, remaining in weakened_evidence.items():
            item = data["evidence"][evidence_id]
            note = "support weakened; independent path remains via " + ", ".join(remaining)
            item["reason"] = f"{item['reason']}; {note}" if item.get("reason") else note
        args.registry.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    # Dry-run scans must use the computed invalidation closure. Otherwise the tool
    # reports a false green until --write mutates the registry.
    findings = scan_assets(data, args.scan, impacted)
    result = {
        "ok": not findings,
        "registry": str(args.registry),
        "invalidation_roots": sorted(args.invalidate),
        "impacted_evidence": sorted(impacted),
        "impacted_claims": sorted(
            {
                claim
                for evidence_id in impacted
                for claim in data["evidence"][evidence_id].get("supports", [])
            }
        ),
        "weakened_evidence": {
            evidence_id: sorted(remaining)
            for evidence_id, remaining in sorted(weakened_evidence.items())
        },
        "weakened_claims": sorted(
            {
                claim
                for evidence_id in weakened_evidence
                for claim in data["evidence"][evidence_id].get("supports", [])
            }
        ),
        "stale_references": findings,
        "written": bool(args.write and (impacted or weakened_evidence)),
    }
    print(json.dumps(result, indent=2))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
