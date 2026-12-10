"""Interrupted truth publications must roll forward or stop without losing evidence."""
import json
import os

import pytest

from test_reconcile_readonly import L


@pytest.mark.parametrize("fail_target", ["events.csv", "dnc.csv", "reconcile_state.json"])
def test_interrupted_publication_recovers_at_each_replace_boundary(tmp_path, monkeypatch, fail_target):
    truth = tmp_path / "truth"
    truth.mkdir()
    before = {"events.csv": b"old events", "dnc.csv": b"old suppressions", "reconcile_state.json": b"old state"}
    after = {"events.csv": b"old events\nnew event", "dnc.csv": b"old suppressions\nnew suppression", "reconcile_state.json": b"new state"}
    for name, data in before.items():
        (truth / name).write_bytes(data)
    replace = os.replace

    def interrupt(source, destination, *args, **kwargs):
        if destination == truth / fail_target:
            raise KeyboardInterrupt("simulated power loss")
        return replace(source, destination, *args, **kwargs)

    with L.truth_lock(truth), monkeypatch.context() as faults:
        faults.setattr(os, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            L.atomic_publish_files(truth, after)
    assert (truth / L.TRANSACTION_MARKER).exists()
    with L.truth_lock(truth):
        assert L.recover_truth_publication(truth)
        assert not L.recover_truth_publication(truth)
    assert not (truth / L.TRANSACTION_MARKER).exists()
    assert {name: (truth / name).read_bytes() for name in after} == after


def test_recovery_preserves_unexpected_evidence_and_refuses_overwrite(tmp_path, monkeypatch):
    truth = tmp_path / "truth"
    truth.mkdir()
    (truth / "events.csv").write_bytes(b"old")
    (truth / "dnc.csv").write_bytes(b"old")
    replace = os.replace

    def interrupt(source, destination, *args, **kwargs):
        if destination == truth / "dnc.csv":
            raise KeyboardInterrupt()
        return replace(source, destination, *args, **kwargs)

    with L.truth_lock(truth), monkeypatch.context() as faults:
        faults.setattr(os, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            L.atomic_publish_files(truth, {"events.csv": b"new", "dnc.csv": b"new"})
    (truth / "dnc.csv").write_bytes(b"independent suppression evidence")
    with L.truth_lock(truth), pytest.raises(RuntimeError, match="conflict"):
        L.recover_truth_publication(truth)
    assert (truth / "dnc.csv").read_bytes() == b"independent suppression evidence"
    assert (truth / L.TRANSACTION_MARKER).exists()


def test_staged_corruption_refuses_recovery_without_changing_targets(tmp_path, monkeypatch):
    truth = tmp_path / "truth"
    truth.mkdir()
    (truth / "events.csv").write_bytes(b"old")
    replace = os.replace

    def interrupt(source, destination, *args, **kwargs):
        if destination == truth / "events.csv":
            raise KeyboardInterrupt()
        return replace(source, destination, *args, **kwargs)

    with L.truth_lock(truth), monkeypatch.context() as faults:
        faults.setattr(os, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            L.atomic_publish_files(truth, {"events.csv": b"new"})
    record = json.loads((truth / L.TRANSACTION_MARKER).read_text())
    (truth / L.TRANSACTION_STAGING / record["generation"] / "events.csv").write_bytes(b"corrupt")
    with L.truth_lock(truth), pytest.raises(RuntimeError, match="corrupt"):
        L.recover_truth_publication(truth)
    assert (truth / "events.csv").read_bytes() == b"old"
    assert (truth / L.TRANSACTION_MARKER).exists()


def test_publication_requires_shared_lock(tmp_path):
    with pytest.raises(RuntimeError, match="truth_lock"):
        L.atomic_publish_files(tmp_path, {"events.csv": b"event"})
    with pytest.raises(RuntimeError, match="truth_lock"):
        L.recover_truth_publication(tmp_path)


@pytest.mark.parametrize("marker_written", [False, True])
def test_interruption_around_marker_preserves_or_recovers_files(tmp_path, monkeypatch, marker_written):
    truth = tmp_path / "truth"
    truth.mkdir()
    target = truth / "events.csv"
    target.write_bytes(b"old")
    replace = os.replace

    def interrupt(source, destination, *args, **kwargs):
        if destination == truth / L.TRANSACTION_MARKER:
            if marker_written:
                replace(source, destination, *args, **kwargs)
            raise KeyboardInterrupt()
        return replace(source, destination, *args, **kwargs)

    with L.truth_lock(truth), monkeypatch.context() as faults:
        faults.setattr(os, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            L.atomic_publish_files(truth, {"events.csv": b"new"})
    assert target.read_bytes() == b"old"
    assert (truth / L.TRANSACTION_MARKER).exists() is marker_written
    with L.truth_lock(truth):
        assert L.recover_truth_publication(truth) is marker_written
    assert target.read_bytes() == (b"new" if marker_written else b"old")
