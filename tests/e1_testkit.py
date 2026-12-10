"""Synthetic mail + a recording fake IMAP client for the E-1 tool tests (no network)."""

import base64
import email

DSN_TMPL = """\
From: Mail Delivery Subsystem <{sender}>
To: orvion@example.com
Subject: Delivery Status Notification ({kind})
Message-ID: <{dsn_id}>
Date: {date}
MIME-Version: 1.0
Content-Type: multipart/report; report-type=delivery-status; boundary="BND"

--BND
Content-Type: text/plain; charset="UTF-8"

Delivery to {rcpt} {outcome}.

--BND
Content-Type: message/delivery-status

Reporting-MTA: dns; googlemail.com

Final-Recipient: rfc822; {rcpt}
Action: {action}
Status: {status}
Diagnostic-Code: smtp; 550 5.1.1 The email account does not exist

--BND
Content-Type: text/rfc822-headers

Received: by 2002:a05:6520:1 with SMTP id x;
        Mon, 17 Nov 2026 01:00:00 -0800 (PST)
Message-ID: <{orig_id}>
Subject: original subject
From: Orvion <orvion@example.com>
To: {rcpt}

--BND--
"""


def make_dsn(action, orig_id, rcpt, status="5.1.1", sender="mailer-daemon@googlemail.com",
             dsn_id=None, date="Tue, 17 Nov 2026 11:30:00 +0530"):
    kind = {"failed": "Failure", "delayed": "Delay"}.get(action, action)
    outcome = "was rejected" if action == "failed" else "is delayed"
    raw = DSN_TMPL.format(sender=sender, kind=kind, dsn_id=dsn_id or f"dsn-{action}-{orig_id}@googlemail.com",
                          date=date, rcpt=rcpt, outcome=outcome, action=action, status=status, orig_id=orig_id)
    return email.message_from_string(raw)


def make_mail(from_, to, subject="Hello", msgid="m1@x", body="Thanks", in_reply_to=None, references=None,
              date="Tue, 17 Nov 2026 12:00:00 +0530", extra=None):
    hdr = [f"From: {from_}", f"To: {to}", f"Subject: {subject}", f"Message-ID: <{msgid}>", f"Date: {date}",
           "MIME-Version: 1.0", 'Content-Type: text/plain; charset="utf-8"', "Content-Transfer-Encoding: base64"]
    if in_reply_to:
        hdr.append(f"In-Reply-To: <{in_reply_to}>")
    if references:
        hdr.append("References: " + " ".join(f"<{r}>" for r in references))
    for k, v in (extra or {}).items():
        hdr.append(f"{k}: {v}")
    payload = base64.encodebytes(body.encode("utf-8")).decode()
    return email.message_from_string("\n".join(hdr) + "\n\n" + payload)


class FakeImap:
    """Mimics imaplib.IMAP4 for the commands ImapSource uses, and records every command."""

    def __init__(self, folders):
        self.folders = {k: [m.as_bytes() for m in v] for k, v in folders.items()}
        self.log = []
        self._sel = None

    def select(self, mailbox, readonly=False):
        self.log.append(("SELECT", mailbox, readonly))
        name = mailbox.strip('"')
        if name not in self.folders:
            return "NO", [b"no such mailbox"]
        self._sel = name
        return "OK", [str(len(self.folders[name])).encode()]

    def search(self, charset, *criteria):
        self.log.append(("SEARCH", criteria))
        n = len(self.folders[self._sel])
        return "OK", [b" ".join(str(i + 1).encode() for i in range(n))]

    def fetch(self, num, spec):
        self.log.append(("FETCH", num, spec))
        raw = self.folders[self._sel][int(num) - 1]
        if "HEADER.FIELDS" in spec:
            m = email.message_from_bytes(raw)
            names = spec.split("(", 2)[2].split(")")[0].split()
            raw = "".join(f"{k}: {v}\n" for k, v in m.items() if k.upper() in names).encode() + b"\n"
        return "OK", [(b"1 (BODY[] {%d}" % len(raw), raw), b")"]

    def logout(self):
        self.log.append(("LOGOUT",))
        return "BYE", []

    def __getattr__(self, name):  # any other IMAP method is a test failure
        raise AssertionError(f"unexpected IMAP call: {name}")
