"""Synthetic regression cases for conservative reconciliation evidence."""
import json
from datetime import UTC, datetime, timedelta
from email import message_from_bytes

import pytest

from test_reconcile_readonly import L, R, _make_sent_msg

NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)
IDENTITY = "orvionstudio.co@gmail.com"


def evidence():
    attempt = dict(attempt_id="a", ts_utc="2026-12-10T09:00:00Z", cohort="E1",
                   business_id="b", recipient="buyer@example.test", step="1",
                   status="initiated", message_id="<m@example.test>", error_class="", error_detail="")
    reservation = dict(attempt_id="a", cohort_id="E1", business_id="b", step=1,
                       recipient="buyer@example.test", sender=IDENTITY, subject="Hello",
                       message_id="<m@example.test>", body_sha256=L.body_sha256("Body\n"))
    msg = message_from_bytes(_make_sent_msg("m@example.test", "buyer@example.test", "Hello", "Body\n",
                                           "Thu, 10 Dec 2026 09:00:00 +0000"))
    return attempt, reservation, msg


def scan(attempts, reservations, messages):
    return R.reconcile([], [], messages, [], NOW - timedelta(days=1), IDENTITY, NOW,
                       attempts=attempts, reservations=reservations)


def test_matching_evidence_promotes_once():
    att, resv, msg = evidence()
    result = scan([att], {"a": resv}, [msg])
    assert len(result.new_sends) == 1
    assert result.new_attempts[0]["status"] == "reconciled_sent"


@pytest.mark.parametrize("field", ["subject", "sender", "body_sha256", "recipient", "message_id", "cohort_id", "business_id", "step"])
def test_incomplete_or_conflicting_reservation_never_promotes(field):
    att, resv, msg = evidence()
    resv[field] = ""
    result = scan([att], {"a": resv}, [msg])
    assert not result.new_sends
    assert "a" in result.unresolved_attempts


def test_duplicate_attempt_message_id_does_not_choose_a_winner():
    att, resv, msg = evidence()
    another = dict(att, attempt_id="b")
    result = scan([att, another], {"a": resv, "b": dict(resv, attempt_id="b")}, [msg])
    assert not result.new_sends
    assert set(result.unresolved_attempts) == {"a", "b"}
    assert any(item["code"] == "DUPLICATE_ATTEMPT_MESSAGE_ID" for item in result.mismatches)


def test_duplicate_reservation_identity_is_not_overwritten(tmp_path):
    _, resv, _ = evidence()
    (tmp_path / L.RESERVATIONS_FILE).write_text(json.dumps(resv) + "\n" + json.dumps(resv) + "\n")
    with pytest.raises(ValueError, match="duplicate attempt_id"):
        L.load_reservations(tmp_path)


def test_accepted_attempt_cannot_match_another_recipient_by_message_id():
    att, resv, msg = evidence()
    accepted = dict(att, status="accepted")
    send = dict(ts_utc=att["ts_utc"], cohort="E1", business_id="b", recipient="other@example.test",
                step="1", message_id=att["message_id"], in_reply_to="", subject="Hello",
                sender=IDENTITY, template_sha256="", body_sha256=resv["body_sha256"])
    result = R.reconcile([send], [], [msg], [], NOW - timedelta(days=1), IDENTITY, NOW,
                         attempts=[att, accepted], reservations={"a": resv})
    assert "a" in result.unresolved_attempts
