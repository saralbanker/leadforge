"""Interpret matched delivery evidence without changing SMTP acceptance history."""
import json
import re


def classify_failure(status, diagnostic):
    text = diagnostic.lower()
    if re.search(r"rate[ -]?limit|too many (messages|connections)|sending quota|throttl", text):
        return "rate_limit"
    if status.startswith("4.") or re.search(r"\b4[0-9]{2}[ -]", text):
        return "temporary_deferral"
    if status == "5.1.1" or re.search(r"user doesn't exist|unknown user|no such (user|mailbox)", text):
        return "invalid_mailbox"
    if "relay access denied" in text or "unable to relay" in text or status.startswith("5.4."):
        return "routing_refusal"
    if status in ("5.7.26", "5.7.30") or re.search(r"unauthenticated|sender authentication (failed|required)|"
                 r"\b(?:dkim|spf|dmarc)\b.{0,40}(?:fail|required|reject|did not pass)|"
                 r"requires? .{0,50}\b(?:dkim|spf|dmarc)\b", text):
        return "authentication_rejection"
    if status == "5.7.1" or "policy" in text:
        return "policy_rejection"
    return "unknown_failure"


def sender_state(db):
    """Include older DSNs that predate automatic STOP. A review never resumes a batch."""
    for row in db.execute("""SELECT kind,details FROM operational_events
            WHERE kind IN ('OWNER_DSN','OWNER_AUTH_REVIEW','ATTEMPT_CANCELLED','TRANSMISSION_RESULT')
            ORDER BY revision DESC"""):
        data = json.loads(row["details"])
        if row["kind"] == "OWNER_AUTH_REVIEW":
            return "reviewed", ""
        if data.get("duplicate") or data.get("state") in ("accepted", "ambiguous"):
            continue
        diagnostic = data.get("diagnostic") or data.get("evidence", "")
        if data.get("failure_class") == "authentication_rejection" or (
                "failure_class" not in data and classify_failure("", diagnostic) == "authentication_rejection"):
            return "rejected", diagnostic
    row = db.execute("""SELECT details FROM operational_events
                        WHERE revision=1 AND kind='OWNER_INITIALIZED'""").fetchone()
    if row:
        settings = json.loads(row["details"])
        sender = settings["sender"]
        if (settings["smtp_host"] == "smtp.gmail.com" and sender == settings["login"]
                and sender.endswith("@gmail.com")):
            return "smtp_login", ""
    return "unverified", ""


def sender_ready(state):
    return state in ("reviewed", "smtp_login")


def delivery_summary(db):
    failures = {}
    for row in db.execute("""SELECT matched_message_id,dsn_status,note,event_type FROM mailbox_events
                             WHERE event_type IN ('DSN_FAILED','DSN_DELAYED') ORDER BY ts_utc"""):
        mid = row["matched_message_id"]
        if not mid or failures.get(mid, {}).get("permanent"):
            continue
        diagnostic = json.loads(row["note"]).get("diagnostic", "")
        status = row["dsn_status"]
        failures[mid] = dict(category=classify_failure(status, diagnostic), diagnostic=diagnostic,
                             permanent=row["event_type"] == "DSN_FAILED" and status.startswith("5."))
    suppressed = dict(db.execute("SELECT kind,count(DISTINCT value) FROM permanent_suppressions GROUP BY kind"))
    auth, reason = sender_state(db)
    stop = db.execute("SELECT details FROM operational_events WHERE kind='STOP' ORDER BY revision DESC LIMIT 1").fetchone()
    return dict(authentication=auth, authentication_ready=sender_ready(auth), authentication_issue=reason,
                last_stop=json.loads(stop[0])["decision"] if stop else "",
                suppressed_addresses=suppressed.get("email", 0), suppressed_domains=suppressed.get("domain", 0),
                permanent_bounces=sum(f["permanent"] for f in failures.values()), failures=failures,
                accepted=db.execute("SELECT count(*) FROM acceptances").fetchone()[0])
