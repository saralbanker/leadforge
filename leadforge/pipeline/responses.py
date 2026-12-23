"""Campaign response classification and durable prospect/suppression updates.

Reuses `scripts.e1_reply_classifier` without altering its E1 contract.
Never negotiates scope, promises delivery dates, or sends automatic replies.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Dict, Optional

from scripts import e1_reply_classifier as e1_classifier

from leadforge.operational.store import OperationalStore
from .workspace import WorkspaceStore

INTERESTED_FREE_WEBSITE = "INTERESTED_FREE_WEBSITE"
INFO_REQUEST = "INFO_REQUEST"
NOT_INTERESTED = "NOT_INTERESTED"
OPT_OUT = "OPT_OUT"
DELIVERY_FAILURE = "DELIVERY_FAILURE"
UNRELATED_OR_UNCERTAIN = "UNRELATED_OR_UNCERTAIN"

RESPONSE_CATEGORIES = (
    INTERESTED_FREE_WEBSITE,
    INFO_REQUEST,
    NOT_INTERESTED,
    OPT_OUT,
    DELIVERY_FAILURE,
    UNRELATED_OR_UNCERTAIN,
)

_INFO_REQUEST_RE = re.compile(
    r"\b(?:more\s+(?:info|information|details?)|tell\s+(?:me|us)\s+more|"
    r"how\s+(?:does|do|would)\s+(?:this|it|that)\s+work|"
    r"what(?:'s|\s+is|\s+are)\s+(?:included|covered|the\s+catch|the\s+process|required)|"
    r"portfolio|examples?|samples?|case\s+stud(?:y|ies)|"
    r"domain|hosting|timeline|time\s+frame|cost|catch|terms|conditions|"
    r"can\s+you\s+(?:share|send|explain))\b|\?",
    re.IGNORECASE,
)

_INTEREST_RE = re.compile(
    r"\b(?:yes|yeah|yep|sure|interested|would\s+love|sounds?\s+good|sounds?\s+great|"
    r"let(?:'s|\s+us)\s+(?:talk|discuss|connect|chat|proceed|do\s+it|meet)|"
    r"happy\s+to|gladly|go\s+ahead|open\s+to|would\s+like\s+(?:a|to|this)|"
    r"sign\s+us\s+up|count\s+us\s+in|please\s+proceed|we\s+accept)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ResponseVerdict:
    category: str
    rule_id: str
    reason: str
    requires_suppression: bool = False
    notify_founder: bool = False


def classify_campaign_response(
    subject: str,
    body: str,
    headers: Any = None,
    *,
    is_dsn: bool = False,
) -> ResponseVerdict:
    """Classify an incoming message into the six portfolio-campaign response buckets."""
    if is_dsn:
        return ResponseVerdict(
            category=DELIVERY_FAILURE,
            rule_id="C_DSN_FAILURE",
            reason="delivery failure notification (bounce / DSN)",
        )

    base = e1_classifier.classify_reply(subject, body, headers)
    if base.category == e1_classifier.UNSUBSCRIBE:
        return ResponseVerdict(
            category=OPT_OUT,
            rule_id=base.rule_id,
            reason=base.reason,
            requires_suppression=True,
        )
    if base.category == e1_classifier.NEGATIVE_REPLY:
        return ResponseVerdict(
            category=NOT_INTERESTED,
            rule_id=base.rule_id,
            reason=base.reason,
        )
    if base.category == e1_classifier.AMBIGUOUS_REPLY:
        return ResponseVerdict(
            category=UNRELATED_OR_UNCERTAIN,
            rule_id=base.rule_id,
            reason=base.reason,
        )

    # base.category == HUMAN_REPLY — distinguish interest vs info request vs unrelated chatter.
    sender_text = e1_classifier.strip_quoted(e1_classifier._normalise(body))
    has_interest = bool(_INTEREST_RE.search(sender_text))
    has_info = bool(_INFO_REQUEST_RE.search(sender_text))

    if has_interest and not (has_info and not re.search(r"\b(?:yes|interested|would\s+love|sounds?\s+good|sounds?\s+great|go\s+ahead|open\s+to)\b", sender_text)):
        return ResponseVerdict(
            category=INTERESTED_FREE_WEBSITE,
            rule_id="C_INTERESTED",
            reason="business expressed interest in the free website offer",
            notify_founder=True,
        )
    if has_info:
        return ResponseVerdict(
            category=INFO_REQUEST,
            rule_id="C_INFO_REQUEST",
            reason="business requested additional information before deciding",
            notify_founder=True,
        )
    return ResponseVerdict(
        category=UNRELATED_OR_UNCERTAIN,
        rule_id="C_UNCERTAIN_HUMAN",
        reason="human reply without clear interest or information request; review manually",
    )


def apply_response_event(
    workspace: WorkspaceStore,
    *,
    sender_email: str,
    subject: str,
    body: str,
    is_dsn: bool = False,
    operational_store: Optional[OperationalStore] = None,
    evidence_ref: str = "",
    at_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Classify one incoming response and update workspace + suppression state safely.

    Never sends automatic replies, negotiates scope, or promises delivery dates.
    """
    verdict = classify_campaign_response(subject, body, is_dsn=is_dsn)
    summary = f"[{verdict.category}/{verdict.rule_id}] {verdict.reason}"
    prospect = workspace.record_prospect_response(
        sender_email,
        verdict.category,
        summary,
        at_utc=at_utc,
    )
    suppressed_in_op = False
    if verdict.requires_suppression and operational_store is not None and "@" in (sender_email or ""):
        op_status = operational_store.status()
        if op_status.get("mode") in ("sandbox", "owner"):
            proof = evidence_ref or f"opt_out:{sender_email}:{verdict.rule_id}"
            operational_store.suppress("email", sender_email.strip().lower(), "UNSUBSCRIBE", evidence=proof)
            suppressed_in_op = True
    return {
        "sender_email": sender_email,
        "category": verdict.category,
        "rule_id": verdict.rule_id,
        "reason": verdict.reason,
        "notify_founder": verdict.notify_founder,
        "requires_suppression": verdict.requires_suppression,
        "suppressed_in_operational": suppressed_in_op,
        "prospect_updated": prospect is not None,
        "prospect_id": prospect["id"] if prospect else None,
        "capacity": workspace.campaign_capacity_status(),
    }
