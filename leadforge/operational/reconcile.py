"""Inspect synthetic mailbox evidence, review effects, and apply exact approved bytes."""

from base64 import b64decode
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
import re
import time

from scripts import e1_reply_classifier as classifier
from scripts.e1_lib import dsn_original_messages

from . import imap, store as persistence
from .database import connect, require_schema
from .store import Denied, MAX_INSPECTION_AGE, canonical_json, require
from .synthetic import MAX_ARTIFACT, MAX_PAYLOAD, address_header, check_deadline, decode, digest, encode, header
from .synthetic import message_id, parse_mail, synthetic_address
from .validation import HEX

SCAN_TIMEOUT = 10.0
MAX_UID = 2**32 - 1
DSN_STATUS = re.compile(r'[45]\.\d{1,3}\.\d{1,3}')
UNRESOLVED = frozenset({'reserved', 'armed', 'ambiguous', 'quarantined'})


@dataclass(frozen=True)
class _Observation:
    key: str
    role: str
    evidence: dict
    raw: bytes


@contextmanager
def _view(store):
    metadata = store.path.stat()
    identity = [str(store.path), metadata.st_dev, metadata.st_ino]
    with closing(connect(store.path, readonly=True)) as db:
        require_schema(db)
        db.execute('BEGIN')
        ctl = db.execute('SELECT * FROM control WHERE id=1').fetchone()
        require(ctl['mode'] == 'sandbox', 'Candidate is held inactive')
        yield db, ctl, identity


def _uint(value):
    return type(value) is int and 0 < value <= MAX_UID


def _mailbox(manifest, deadline):
    require(manifest['format'] == 'leadforge-imap-capture-v1', 'Synthetic IMAP capture required')
    account = synthetic_address(manifest['account'])
    folders = manifest['folders']
    require(isinstance(folders, dict) and folders.keys() == imap.FOLDERS.keys(), 'Missing or unknown folder role')
    coverage = {}
    observations = []
    for role, folder in sorted(folders.items()):
        folder_id, validity, uidnext = folder['id'], folder.get('uidvalidity'), folder.get('uidnext')
        complete = folder['complete']
        require(folder_id == imap.FOLDERS[role] and type(complete) is bool
                and isinstance(folder['messages'], list) and isinstance(folder['unavailable'], str)
                and bool(folder['unavailable']) != complete, 'Invalid or aliased folder coverage')
        coverage[role] = complete
        if complete or folder['messages']:
            require(_uint(validity) and _uint(uidnext), 'Missing captured UID metadata')
        uids = set()
        for item in folder['messages']:
            check_deadline(deadline)
            uid, timestamp = item['uid'], item['internaldate']
            require(_uint(uid) and uid < uidnext and uid not in uids and type(timestamp) is int,
                    'Invalid UID or INTERNALDATE evidence')
            uids.add(uid)
            mail = b64decode(item['raw_b64'], validate=True)
            require(0 < len(mail) <= MAX_PAYLOAD, 'Invalid mailbox message size')
            locator = [account, folder_id, validity, uid]
            key = f'mailbox:{digest(encode(locator))}'
            evidence = dict(account=account, folder_id=folder_id, uidvalidity=validity, uid=uid,
                            internaldate=timestamp, raw_sha256=digest(mail))
            observations.append(_Observation(key, role, evidence, mail))
    check_deadline(deadline)
    peer = manifest['peer_certificate_sha256']
    require(not all(coverage.values()) or (isinstance(peer, str) and HEX.fullmatch(peer)),
            'Verified TLS peer missing from complete IMAP evidence')
    return account, coverage, sorted(observations, key=lambda item: item.key)


def inspect(store, *, fixture_socket, fixture_ca, account):
    """Capture a local provider's original IMAP bytes and the pre-scan SQLite revision."""
    deadline = time.monotonic() + SCAN_TIMEOUT
    account = synthetic_address(account)
    with _view(store) as (_, ctl, identity):
        base = ctl['revision']
    capture = imap.scan(store, fixture_socket=fixture_socket, fixture_ca=fixture_ca, account=account,
                        deadline=deadline)
    captured = persistence._now()
    for folder in capture['folders'].values():
        if any(not 0 < item['internaldate'] <= captured for item in folder['messages']):
            folder.update(complete=False, unavailable='INTERNALDATE falls outside the inspection interval')
    coverage = {role: folder['complete'] for role, folder in capture['folders'].items()}
    return encode(dict(format='leadforge-inspection-v1', database=identity, base_revision=base,
                       captured_at=captured, mailbox=capture, coverage=coverage))


def _evidence(observation, **facts):
    return canonical_json(dict(observation=observation.key, role=observation.role, **observation.evidence, **facts))


def _sent_identity(mail, account):
    require(not any(part.defects for part in mail.walk())
            and not any(key.lower() in {'cc', 'bcc'} or key.lower().startswith('resent-') for key in mail.keys()),
            'Malformed or ambiguous Sent headers')
    sender, recipient = address_header(mail, 'From'), address_header(mail, 'To')
    mid = message_id(mail)
    require(sender == account and mid.endswith('.test'), 'Sent identity differs from synthetic mailbox')
    return mid, sender, recipient


def _is_dsn(mail):
    return (mail.get_content_type() == 'multipart/report'
            and mail.get_param('report-type') == 'delivery-status') or any(
        part.get_content_type() == 'message/delivery-status' for part in mail.walk()
    ) or str(mail.get('From', '')).lower().lstrip('<').startswith(('mailer-daemon@', 'postmaster@'))


def _dsn_original(parts):
    originals = list(dsn_original_messages(parts, parse_mail))
    require(len(originals) == 1 and not originals[0].defects, 'DSN must contain one exact original header block')
    return originals[0]


def _dsn_effect(mail, accepted, sent_proofs):
    require(mail.get_content_type() == 'multipart/report' and mail.get_param('report-type') == 'delivery-status'
            and not any(part.defects for part in mail.walk()), 'Malformed delivery-status report')
    parts = list(mail.iter_parts())
    reports = [part for part in parts if part.get_content_type() == 'message/delivery-status']
    require(len(reports) == 1, 'DSN must contain one delivery-status part')
    original = _dsn_original(parts)
    mid = message_id(original)
    identity = accepted.get(mid)
    require(identity and mid in sent_proofs, 'DSN lacks an exact accepted Sent identity')
    if original.get_all('From'):
        require(address_header(original, 'From') == identity['sender'], 'DSN original sender conflicts with Sent')
    if original.get_all('To'):
        require(address_header(original, 'To') == identity['recipient'], 'DSN original recipient conflicts with Sent')
    entries = []
    for block in reports[0].get_payload():
        named = set()
        for name in ('Final-Recipient', 'Original-Recipient'):
            value = header(block, name, optional=True)
            if value is not None:
                kind, _, address = value.partition(';')
                require(kind.strip().lower() == 'rfc822' and address.strip(), 'Invalid named DSN recipient')
                named.add(synthetic_address(address.strip()))
        if identity['recipient'] in named:
            require(len(named) == 1, 'Conflicting names in the recipient DSN block')
            action = str(header(block, 'Action')).strip().lower()
            status = str(header(block, 'Status')).strip()
            entries.append((action, status))
    require(entries and len(set(entries)) == 1, 'Missing or conflicting recipient-specific DSN blocks')
    action, status = entries[0]
    require(DSN_STATUS.fullmatch(status) and (action == 'failed' or (action == 'delayed' and status[0] == '4')),
            'Unclassified recipient-specific DSN status')
    return mid, identity, action, status


def _accepted_index(db, account):
    return {row['id']: dict(row) for row in db.execute('''
        SELECT m.id, m.sender, m.recipient, m.campaign, m.business, a.evidence AS acceptance_evidence
        FROM messages m JOIN acceptances a ON m.id=a.message_id WHERE m.sender=?
    ''', (account,))}


class _Review:
    def __init__(self, db, account):
        self.db = db
        self.accepted = _accepted_index(db, account)
        self.sent_proofs = {}
        self.conflicts = set()
        self.open_quarantine = {row['id']: dict(row) for row in db.execute('''
            SELECT id, detail, source FROM quarantine WHERE resolution IS NULL ORDER BY id
        ''')}
        self.effects = dict(observations=[], quarantines=[], dispositions={}, resolutions=[], adoptions=[],
                            suppressions=[], sequence_blocks=[])

    def quarantine(self, item, reason, **facts):
        self.effects['quarantines'].append((item.key, str(reason), _evidence(item, **facts)))

    def sent(self, mid, sender, recipient, item):
        proof = _evidence(item, message_id=mid, sender=sender, recipient=recipient)
        timestamp = item.evidence['internaldate']
        known = self.db.execute('''
            SELECT m.*, a.id AS attempt, a.state, a.started_at, a.historical AS historical_attempt,
                   a.recipient AS attempt_recipient, a.business AS attempt_business,
                   a.cohort AS attempt_campaign, a.step AS attempt_step,
                   r.created_at, r.consumed_at, l.id AS launch, l.campaign AS launch_campaign,
                   l.step AS launch_step, l.issued_at, l.expires_at, l.approval
            FROM messages m LEFT JOIN attempts a ON a.message_id=m.id
            LEFT JOIN reservations r ON a.id=r.attempt_id
            LEFT JOIN launch_authorizations l ON l.id=r.launch_id WHERE m.id=?
        ''', (mid,)).fetchone()
        require(known and (known['sender'], known['recipient']) == (sender, recipient),
                'Sent lacks an exact known sender and recipient')
        if not known['historical']:
            require(known['payload_sha256'] == item.evidence['raw_sha256']
                    and known['attempt'] and not known['historical_attempt'] and known['approval']
                    and (known['recipient'], known['business']) == (known['attempt_recipient'], known['attempt_business'])
                    and known['campaign'] == known['attempt_campaign'] == known['launch_campaign']
                    and known['step'] == known['attempt_step'] == known['launch_step']
                    and known['consumed_at'] is not None
                    and known['issued_at'] <= known['created_at'] == known['started_at']
                    <= known['consumed_at'] < known['expires_at'] and known['consumed_at'] <= timestamp,
                    'Sent conflicts with reserved bytes, identity, authorization or consumed reservation')
        else:
            require(mid in self.accepted and known['subject'] and known['body_sha256']
                    and str(header(parse_mail(item.raw), 'Subject')) == known['subject']
                    and known['body_sha256'] == digest(item.raw.partition(b'\r\n\r\n')[2]),
                    'Historical Sent copy lacks exact confirmed body and subject evidence')
        if mid not in self.accepted:
            require(known['state'] in {'armed', 'ambiguous', 'quarantined'},
                    'Sent evidence conflicts with the recorded attempt state')
            self.effects['resolutions'].append((known['attempt'], 'accepted', proof, timestamp))
        self.accepted.setdefault(mid, dict(sender=sender, recipient=recipient, acceptance_evidence=proof,
                                           campaign=known['campaign'] if known else None,
                                           business=known['business'] if known else None))
        self.sent_proofs[mid] = proof
        if item.key in self.open_quarantine:
            self.effects['dispositions'][item.key] = proof

    def inbound(self, item, mail):
        if _is_dsn(mail):
            mid, identity, action, status = _dsn_effect(mail, self.accepted, self.sent_proofs)
            recipient = identity['recipient']
            proof = _evidence(item, original_message_id=mid, recipient=recipient, action=action, status=status,
                              sent_source=self.sent_proofs[mid], accepted_source=identity['acceptance_evidence'])
            if action == 'failed' and status.startswith('5.'):
                self.effects['suppressions'].append(('email', recipient, 'HARD_BOUNCE_5XX', proof))
            if identity['campaign'] is not None:
                self.effects['sequence_blocks'].append((identity['campaign'], identity['business'], recipient, proof))
            if item.key in self.open_quarantine:
                self.effects['dispositions'][item.key] = proof
        elif mail.get('In-Reply-To') or mail.get('References'):
            mid = message_id(mail, 'In-Reply-To')
            identity = self.accepted.get(mid)
            sender = address_header(mail, 'From')
            require(identity and mid not in self.conflicts and sender == identity['recipient'],
                    'Reply lacks an exact accepted message and sender')
            body = mail.get_body(preferencelist=('plain', 'html'))
            text = body.get_content() if body else ''
            if body and body.get_content_type() == 'text/html':
                text = classifier.html_to_text(text)
            verdict = classifier.classify_reply(str(mail.get('Subject', '')), text, mail)
            require(verdict.category != classifier.AMBIGUOUS_REPLY, 'Reply requires evidence review')
            proof = _evidence(item, original_message_id=mid, recipient=sender, verdict=verdict.category)
            if verdict.category in {classifier.UNSUBSCRIBE, classifier.NEGATIVE_REPLY}:
                self.effects['suppressions'].append(('email', sender, verdict.category, proof))
            if identity['campaign'] is not None:
                self.effects['sequence_blocks'].append((identity['campaign'], identity['business'], sender, proof))
        elif str(mail.get('Subject', '')).lower().startswith('re:'):
            self.quarantine(item, 'Reply evidence has no exact message identity')


def _plan(db, manifest, captured, deadline):
    account, coverage, observations = _mailbox(manifest, deadline)
    plan = _Review(db, account)
    sent = defaultdict(list)
    inbound = defaultdict(list)
    stable = True
    for item in observations:
        check_deadline(deadline)
        existing = db.execute('SELECT evidence FROM reconciliation_observations WHERE id=?', (item.key,)).fetchone()
        if existing and existing['evidence'] != canonical_json(item.evidence):
            stable = False
            plan.quarantine(item, 'Previously recorded UID has conflicting immutable evidence')
            continue
        plan.effects['observations'].append((item.key, item.evidence))
        if not 0 < item.evidence['internaldate'] <= captured:
            stable = False
            plan.quarantine(item, 'Invalid INTERNALDATE for the inspected mailbox')
            continue
        mail = None
        outbound = item.role == 'sent'
        try:
            mail = parse_mail(item.raw)
            if not outbound:
                try:
                    outbound = address_header(mail, 'From') == account
                except ValueError:
                    # A malformed apparent reply or DSN is handled by its stricter correlation below.
                    pass
            if outbound:
                mid, sender, recipient = _sent_identity(mail, account)
                sent[mid].append((sender, recipient, item))
            else:
                mid = message_id(mail, optional=True)
                inbound[mid or item.evidence['raw_sha256']].append((item, mail))
        except (ValueError, TypeError, RecursionError) as exc:
            plan.quarantine(item, exc)
            if outbound and mail is not None:
                try:
                    plan.conflicts.add(message_id(mail))
                except Denied:
                    # No unique Message-ID is available to identify affected dispositions.
                    stable = False
            elif outbound:
                stable = False

    if stable:
        sent_hashes = {item.evidence['raw_sha256'] for copies in sent.values() for _, _, item in copies}
        plan.conflicts.update(sent.keys() & inbound.keys())
        for mid, candidates in sorted(sent.items()):
            check_deadline(deadline)
            try:
                sent_copies = [entry for entry in candidates if entry[2].role == 'sent']
                require(len(sent_copies) == 1 and mid not in plan.conflicts
                        and len({item.evidence['raw_sha256'] for _, _, item in candidates}) == 1,
                        'Conflicting Sent Message-ID evidence or Sent copy unavailable')
                plan.sent(mid, *sent_copies[0])
            except Denied as exc:
                plan.conflicts.add(mid)
                for _, _, item in candidates:
                    plan.quarantine(item, exc, message_id=mid)
        for mid, copies in inbound.items():
            check_deadline(deadline)
            if mid in sent or len({item.evidence['raw_sha256'] for item, _ in copies}) > 1:
                for item, _ in copies:
                    plan.quarantine(item, 'Conflicting inbound Message-ID evidence')
                continue
            item, mail = copies[0]
            if item.evidence['raw_sha256'] in sent_hashes:
                continue
            try:
                plan.inbound(item, mail)
            except (ValueError, TypeError, LookupError, RecursionError) as exc:
                plan.quarantine(item, exc)
    if not stable or not all(coverage.values()):
        for key in ('resolutions', 'adoptions', 'suppressions', 'sequence_blocks'):
            plan.effects[key].clear()
        plan.effects['dispositions'].clear()
    resolved = {entry[0] for entry in plan.effects['resolutions']}
    for attempt in db.execute('SELECT id,message_id,state FROM attempts ORDER BY id'):
        check_deadline(deadline)
        key = f"attempt:{attempt['id']}"
        if attempt['state'] in UNRESOLVED and attempt['id'] not in resolved and key not in plan.open_quarantine:
            plan.effects['quarantines'].append((key, 'Attempt lacks exact transmission evidence', canonical_json(dict(attempt))))
    resolved_keys = {f'attempt:{attempt}' for attempt in resolved} | plan.effects['dispositions'].keys()
    pending = {key: entry for key, entry in plan.open_quarantine.items() if key not in resolved_keys}
    pending.update({key: dict(id=key, detail=detail, source=source) for key, detail, source in plan.effects['quarantines']})
    check_deadline(deadline)
    return coverage, plan.effects, list(pending.values())


def _review(store, inspection, *, approval=None):
    deadline = time.monotonic() + SCAN_TIMEOUT
    require(type(inspection) is bytes and len(inspection) <= MAX_ARTIFACT, 'Invalid inspection bytes')
    inspected = decode(inspection)
    require(inspection == encode(inspected) and inspected['format'] == 'leadforge-inspection-v1',
            'Invalid inspection artifact')
    with _view(store) as (db, ctl, identity):
        require(type(inspected['captured_at']) is int
                and 0 <= persistence._now() - inspected['captured_at'] <= MAX_INSPECTION_AGE,
                'Invalid or expired inspection time')
        base = inspected['base_revision']
        require(type(base) is int and inspected['database'] == identity
                and ctl['revision'] == (base if approval is None else approval),
                'Stale inspection or wrong scratch database')
        coverage, effects, blockers = _plan(db, inspected['mailbox'], inspected['captured_at'], deadline)
        require(inspected['coverage'] == coverage, 'Inspection coverage differs from mailbox evidence')
        result = encode(dict(format='leadforge-review-v1', inspection=inspected, inspection_sha256=digest(inspection),
                             coverage=coverage, effects=effects, remaining_blockers=blockers))
        check_deadline(deadline)
        return result


def review(store, inspection):
    """Compute exact reviewable effects from pinned evidence and the inspection's revision."""
    return _review(store, inspection)


def _reviewed(raw, approved_sha256, expected_revision):
    require(type(raw) is bytes and len(raw) <= MAX_ARTIFACT
            and isinstance(approved_sha256, str) and HEX.fullmatch(approved_sha256)
            and digest(raw) == approved_sha256, 'Reviewed digest missing or mismatched')
    reviewed = decode(raw)
    require(reviewed['format'] == 'leadforge-review-v1' and type(expected_revision) is int
            and expected_revision == reviewed['inspection']['base_revision'], 'Invalid review revision or format')
    return reviewed


def approve(store, raw, *, approved_sha256, expected_revision, decision):
    reviewed = _reviewed(raw, approved_sha256, expected_revision)
    inspected = reviewed['inspection']
    require(review(store, encode(inspected)) == raw, 'Approved bytes differ from the evidence-derived review')
    return store.approve_reconciliation(expected_revision=expected_revision, approved_sha256=approved_sha256,
                                        inspected_at=inspected['captured_at'], decision=decision)


def _applied(store, scan, raw, reviewed, approval):
    with _view(store) as (db, ctl, identity):
        inspected = reviewed['inspection']
        require(inspected['database'] == identity, 'Wrong scratch database')
        grant = store._reconciliation_approval(db, inspected['base_revision'], digest(raw), approval)
        row = db.execute('SELECT status,snapshot_bytes,start_revision FROM reconciliations WHERE id=?', (scan,)).fetchone()
        if row is not None:
            require(row['status'] in {'clean', 'blocked'}, 'Interrupted or superseded apply requires fresh review')
            require(row['snapshot_bytes'] == raw and row['start_revision'] == approval + 1,
                    'Approval does not match the recorded apply')
            return row['status'], grant
        require(ctl['revision'] == approval, 'Stale reconciliation approval')
    return None, grant


def apply(store, raw, *, approved_sha256, expected_revision, approval):
    """Apply only the byte-exact proposal authorized in SQLite by the local scratch operator."""
    reviewed = _reviewed(raw, approved_sha256, expected_revision)
    scan = f'phase2-{approved_sha256}'
    result, grant = _applied(store, scan, raw, reviewed, approval)
    if result is not None:
        return result
    try:
        expected = _review(store, encode(reviewed['inspection']), approval=approval)
        require(expected == raw, 'Approved bytes differ from the evidence-derived review')
        marker, revision = store.begin_reconciliation(expected_revision=expected_revision,
                                                      approved_sha256=approved_sha256, approval=approval)
    except Denied:
        result, _ = _applied(store, scan, raw, reviewed, approval)
        if result is not None:
            return result
        raise
    return store.finish_reconciliation(marker, revision, snapshot=raw, snapshot_sha256=approved_sha256,
                                       coverage=reviewed['coverage'], review=grant['decision'], **reviewed['effects'])
