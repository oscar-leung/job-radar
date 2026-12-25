import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

LABELS = ROOT / "evals" / "labels.jsonl"
SNAPSHOT = ROOT / "evals" / "postings_snapshot.jsonl"


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()] if path.exists() else []


def load_labels(labels_path: Path = LABELS, snapshot_path: Path = SNAPSHOT) -> list[dict]:
    """Labels may be full rows, or compact {external_id, label, lane} rows that are
    joined to the public postings snapshot (keeps hand labels out of the public repo)."""
    snap = {p["external_id"]: p for p in _read_jsonl(snapshot_path)}
    out = []
    for row in _read_jsonl(labels_path):
        if "description" not in row:
            if row["external_id"] not in snap:
                continue
            row = {**snap[row["external_id"]], **row}
        out.append(row)
    return out


@pytest.fixture(scope="session")
def labels():
    rows = load_labels()
    if not rows:
        pytest.skip("evals/labels.jsonl not found — label postings first (see evals/README.md)")
    return rows


@pytest.fixture(scope="session")
def live_client():
    if not os.getenv("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY not set")
    import anthropic
    return anthropic.Anthropic()


@pytest.fixture(autouse=True)
def no_network(request, monkeypatch):
    """Offline tests are hermetic: any attempt to open a connection fails the test, even when the
    code under test swallows the error. Live evals (`-m live`) are exempt."""
    if request.node.get_closest_marker("live"):
        yield None
        return
    import socket
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(args[-1] if args else kwargs)
        raise OSError("network is blocked in offline tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    yield attempts
    assert not attempts, f"offline test tried to reach the network: {attempts}"


@pytest.fixture(autouse=True)
def local_logs(request, monkeypatch):
    """Log lines hide names when the run is in GitHub Actions (job_radar.privacy). CI runs these
    tests there too, so start every offline test from the local setting; a test that wants the
    public one sets GITHUB_ACTIONS itself. Live evals keep whatever the runner set."""
    if not request.node.get_closest_marker("live"):
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        monkeypatch.delenv("CI", raising=False)
