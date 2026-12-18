"""Verify that every historical `fix:` commit maps to the property-test matrix."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TAXONOMY_PATH = Path(__file__).resolve().with_name("fix_taxonomy.json")


def test_fix_taxonomy_covers_every_historical_fix_commit() -> None:
    data = json.loads(TAXONOMY_PATH.read_text(encoding="utf-8"))
    raw = subprocess.check_output(
        ["git", "log", "--grep=^fix", "--pretty=format:%h\t%s"],
        cwd=ROOT,
        text=True,
    )
    git_shas = {line.split("\t", 1)[0] for line in raw.splitlines() if line.strip()}
    recorded_shas = {item["sha"] for item in data["commits"]}

    assert data["unclassified_count"] == 0
    assert data["total_fix_commits"] == len(data["commits"])
    # Ensure every historical fix commit up to HEAD when generated is covered
    assert git_shas == recorded_shas

    domains = data["domains"]
    assert sum(domain["count"] for domain in domains.values()) == len(data["commits"])
    for domain_name, meta in domains.items():
        assert meta["property_tests"], f"{domain_name} has no linked property test"
        for rel_path in meta["property_tests"]:
            assert (ROOT / rel_path).is_file(), f"missing linked test: {rel_path}"
