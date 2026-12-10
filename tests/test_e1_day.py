import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import e1_day as D  # noqa: E402
import e1_lib as L  # noqa: E402
from test_dispatch_safety import _init_truth_repo  # noqa: E402


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake_run(args, stdin=None):
        seen.append((Path(args[0]).name, args[1:], stdin))
        return seen_rc.get(Path(args[0]).name, 0)
    seen_rc = {}
    monkeypatch.setattr(D, "run", fake_run)
    return seen, seen_rc


def test_reconcile_failure_sends_nothing(calls, monkeypatch):
    seen, rc = calls
    rc["e1_reconcile.py"] = 1
    monkeypatch.setattr(D, "check_plan", lambda *a: pytest.fail("must not plan after a failed reconcile"))
    assert D.main(["--cohort", "E1P1", "--expect", "10"]) == 2
    assert [s[0] for s in seen] == ["e1_reconcile.py"]


def test_failed_check_sends_nothing(calls, monkeypatch):
    seen, _ = calls
    monkeypatch.setattr(D, "check_plan", lambda *a: (9, ["expected exactly 10 first touches"]))
    assert D.main(["--cohort", "E1P1", "--expect", "10"]) == 2
    assert "e1_send.py" not in [s[0] for s in seen]


def test_nothing_due_sends_nothing(calls, monkeypatch):
    seen, _ = calls
    monkeypatch.setattr(D, "check_plan", lambda *a: (0, []))
    assert D.main(["--cohort", "E1P1"]) == 0
    assert "e1_send.py" not in [s[0] for s in seen]


def test_passing_checks_send_with_matching_confirmation_then_reconcile(calls, monkeypatch):
    seen, _ = calls
    monkeypatch.setattr(D, "check_plan", lambda *a: (10, []))
    assert D.main(["--cohort", "E1P1", "--expect", "10"]) == 0
    assert [s[0] for s in seen] == ["e1_reconcile.py", "e1_send.py", "e1_reconcile.py"]
    assert seen[1][1] == ["--cohort", "E1P1", "--live"] and seen[1][2] == "SEND 10\n"


def test_reconcile_only_never_sends(calls):
    seen, _ = calls
    assert D.main(["--cohort", "E1P1", "--reconcile-only"]) == 0
    assert [s[0] for s in seen] == ["e1_reconcile.py"]


# check_plan against a real scratch truth repo (gate kept closed: no LEADFORGE_SEND_MODE in the environment)

@pytest.mark.real_send_gate
def test_check_plan_first_day_exact_count(tmp_path, monkeypatch):
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    truth, app_root = _init_truth_repo(tmp_path, now=now)
    monkeypatch.setattr(L, "APP_ROOT", app_root)
    assert D.check_plan("E1_TEST", 1, truth, now) == (1, [])
    _, problems = D.check_plan("E1_TEST", 5, truth, now)
    assert problems and "expected exactly 5" in problems[0]


@pytest.mark.real_send_gate
def test_check_plan_refuses_without_valid_launch_auth(tmp_path, monkeypatch):
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    truth, app_root = _init_truth_repo(tmp_path, now=now, include_valid_auth=False)
    monkeypatch.setattr(L, "APP_ROOT", app_root)
    _, problems = D.check_plan("E1_TEST", 1, truth, now)
    assert any("launch authorization failed" in p for p in problems)
