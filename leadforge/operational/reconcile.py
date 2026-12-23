"""Inspect mailbox evidence, review effects, and apply exact approved bytes."""

from base64 import b64decode
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
import re
import time

from scripts import e1_reply_classifier as classifier

from . import imap, store as persistence
from .database import connect, require_schema
from .provider import Provider, account_address, folder_names
from .sent_evidence import correlate
from .store import Denied, MAX_INSPECTION_AGE, canonical_json, require
from .synthetic import MAX_ARTIFACT, MAX_PAYLOAD, address_header, check_deadline, decode, digest, encode, header
from .synthetic import message_id, parse_mail, synthetic_address, wire_address
from .validation import DOMAIN, HEX

SCAN_TIMEOUT = 10.0
MAX_UID = 2**32 - 1
TCP_CAPTURE = "leadforge-imap-capture-v2"
DSN_STATUS = re.compile(r'[45]\.\d{1,3}\.\d{1,3}')
DSN_PARTS = {'message/delivery-status', 'message/global-delivery-status'}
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
    production_shape = manifest['format'] == TCP_CAPTURE
    require(production_shape or manifest['format'] == 'leadforge-imap-capture-v1', 'Unknown IMAP capture format')
    account = account_address(manifest['account']) if production_shape else synthetic_address(manifest['account'])
    folders = manifest['folders']
    require(isinstance(folders, dict) and folders.keys() == imap.FOLDERS.keys(), 'Missing or unknown folder role')
    if production_shape:
        account_address(manifest.get('login', account))
        folder_names({role: folder['id'] for role, folder in folders.items()})
        require(isinstance(manifest['tls_hostname'], str) and DOMAIN.fullmatch(manifest['tls_hostname']),
                'Missing verified TLS hostname')
    coverage = {}
    observations = []
    for role, folder in sorted(folders.items()):
        folder_id, validity, uidnext = folder['id'], folder.get('uidvalidity'), folder.get('uidnext')
        complete = folder['complete']
        require((production_shape or folder_id == imap.FOLDERS[role]) and type(complete) is bool
                and isinstance(folder['messages'], list) and isinstance(folder['unavailable'], str)
                and bool(folder['unavailable']) != complete, 'Invalid or aliased folder coverage')
        coverage[role] = complete
        if complete or folder['messages']:
            require(_uint(validity) and _uint(uidnext), 'Missing captured UID metadata')
        if production_shape and complete:
            require(type(folder['exists']) is int and type(folder['uid_scanned_through']) is int
                    and folder['uid_scanned_through'] == uidnext - 1
                    and folder['exists'] == len(folder['messages']) < uidnext,
                    'Complete provider folder requires the full captured UID window')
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
    require(not (observations or all(coverage.values())) or (isinstance(peer, str) and HEX.fullmatch(peer)),
            'Verified TLS peer missing from complete IMAP evidence')
    return account, coverage, sorted(observations, key=lambda item: item.key)


def _previous_folders(db, account):
    previous = {}
    for role in imap.FOLDERS:
        row = db.execute("""
            SELECT json_extract(evidence, '$.mailbox_hostname') AS hostname,
                   COALESCE(json_extract(evidence, '$.mailbox_login'), ?) AS login,
                   json_extract(evidence, ?) AS folder
            FROM reconciliations WHERE status IN ('clean','blocked') AND id LIKE 'phase2-%'
              AND json_extract(evidence, '$.account') = ?
              AND json_extract(evidence, '$.mailbox_format') = ?
              AND json_extract(evidence, ?) = 1
            ORDER BY start_revision DESC LIMIT 1
        """, (account, f'$.mailbox_folders.{role}', account, TCP_CAPTURE, f'$.coverage.{role}')).fetchone()
        if row:
            previous[role] = (row['hostname'], row['login'], decode(row['folder'].encode()))
    return previous


def _changed_folders(manifest, previous):
    """Compare with the last applied complete capture in each role for this account."""
    for role, (hostname, login, prior) in previous.items():
        current = manifest['folders'][role]
        if current['complete'] and (manifest['tls_hostname'] != hostname or current['id'] != prior['id']
                                     or manifest.get('login', manifest['account']) != login
                                     or current['uidvalidity'] != prior['uidvalidity']
                                     or current['uidnext'] < prior['uidnext']):
            yield role


def inspect(store, *, fixture_socket=None, fixture_ca=None, account=None, provider=None):
    """Capture provider IMAP bytes and bind them to the pre-scan SQLite revision."""
    require((provider is None and fixture_socket is not None and fixture_ca is not None and account is not None)
            or (type(provider) is Provider and provider.protocol == 'imap'
                and fixture_socket is None and fixture_ca is None and account is None), 'Choose one IMAP transport')
    deadline = time.monotonic() + (SCAN_TIMEOUT if provider is None else provider.deadlines.total)
    account = synthetic_address(account) if provider is None else provider.account
    with _view(store) as (db, ctl, identity):
        base = ctl['revision']
        previous = _previous_folders(db, account) if provider is not None else {}
    capture = imap.scan(store, fixture_socket=fixture_socket, fixture_ca=fixture_ca, account=account,
                        deadline=deadline, provider=provider)
    for role in _changed_folders(capture, previous):
        capture['folders'][role].update(complete=False, unavailable='Mailbox folder identity or UID epoch changed')
    captured = persistence._now()
    for folder in capture['folders'].values():
        if any(not 0 < item['internaldate'] <= captured for item in folder['messages']):
            folder.update(complete=False, unavailable='INTERNALDATE falls outside the inspection interval')
    coverage = {role: folder['complete'] for role, folder in capture['folders'].items()}
    return encode(dict(format='leadforge-inspection-v1', database=identity, base_revision=base,
                       captured_at=captured, mailbox=capture, coverage=coverage))


def inspect_history(store, *, provider, since, before, authorization):
    """Gather date-scoped evidence for manual review while a scratch database is stopped."""
    require(type(provider) is Provider and provider.protocol == 'imap', 'IMAP provider required')
    control = store.status()
    require(control['mode'] == 'sandbox' and control['stopped'], 'Stopped scratch database required')
    require(isinstance(authorization, str) and 0 < len(authorization.strip()) <= 1024,
            'Explicit read-only inspection authorization reference required')
    start, end = date.fromisoformat(since), date.fromisoformat(before)
    require(0 < (end - start).days <= 31, 'Historical inspection requires a date window of up to 31 days')
    deadline = time.monotonic() + provider.deadlines.total
    capture = imap.scan(store, account=provider.account, provider=provider, deadline=deadline,
                        date_window=(start, end))
    capture.update(authorization=authorization, captured_at=persistence._now())
    return encode(capture)


def _evidence(observation, **facts):
    return canonical_json(dict(observation=observation.key, role=observation.role, **observation.evidence, **facts))


def _sent_identity(mail, account, *, synthetic):
    require(not any(part.defects for part in mail.walk())
            and not any(key.lower() in {'cc', 'bcc'} or key.lower().startswith('resent-') for key in mail.keys()),
            'Malformed or ambiguous Sent headers')
    sender = address_header(mail, 'From', synthetic=synthetic)
    recipient = address_header(mail, 'To', synthetic=synthetic)
    mid = message_id(mail)
    require(sender == account and (not synthetic or mid.endswith('.test')), 'Sent identity differs from mailbox')
    return mid, sender, recipient


def _is_dsn(mail):
    return (mail.get_content_type() == 'multipart/report'
            and mail.get_param('report-type') == 'delivery-status') or any(
        part.get_content_type() in DSN_PARTS for part in mail.walk()
    ) or str(mail.get('From', '')).lower().lstrip('<').startswith(('mailer-daemon@', 'postmaster@'))


def _dsn_original(parts):
    originals = list(classifier.dsn_original_messages(parts, parse_mail))
    require(len(originals) == 1 and not originals[0].defects, 'DSN must contain one exact original header block')
    return originals[0]


def _dsn_effect(mail, accepted, sent_proofs, *, synthetic):
    require(mail.get_content_type() == 'multipart/report' and mail.get_param('report-type') == 'delivery-status'
            and not any(part.defects for part in mail.walk()), 'Malformed delivery-status report')
    parts = list(mail.iter_parts())
    reports = [part for part in parts if part.get_content_type() in DSN_PARTS]
    require(len(reports) == 1, 'DSN must contain one delivery-status part')
    original = _dsn_original(parts)
    mid = message_id(original)
    identity = accepted.get(mid)
    require(identity and (sent_proofs is None or mid in sent_proofs), 'DSN lacks an exact accepted Sent identity')
    if original.get_all('From'):
        require(address_header(original, 'From', synthetic=synthetic) == identity['sender'], 'DSN original sender conflicts with Sent')
    if original.get_all('To'):
        require(address_header(original, 'To', synthetic=synthetic) == identity['recipient'], 'DSN original recipient conflicts with Sent')
    entries = []
    blocks = reports[0].get_payload()
    require(isinstance(blocks, list), 'Invalid delivery-status blocks')
    if reports[0].get_content_type() == 'message/global-delivery-status':
        # Python's email parser can leave the UTF-8 recipient blocks in the first block's body.
        payload = blocks[0].get_payload() if blocks else None
        if isinstance(payload, str) and payload.strip():
            blocks = blocks + [parse_mail(block.encode('utf-8'))
                               for block in re.split(r'\r?\n\r?\n', payload.strip())]
    for block in blocks:
        named = set()
        for name in ('Final-Recipient', 'Original-Recipient'):
            value = header(block, name, optional=True)
            if value is not None:
                kind, _, address = value.partition(';')
                require(kind.strip().lower() == 'rfc822' and address.strip(), 'Invalid named DSN recipient')
                named.add(synthetic_address(address.strip()) if synthetic else wire_address(address.strip()))
        if identity['recipient'] in named:
            require(len(named) == 1, 'Conflicting names in the recipient DSN block')
            action = str(header(block, 'Action')).strip().lower()
            status = str(header(block, 'Status')).strip()
            diagnostic = str(header(block, 'Diagnostic-Code', optional=True) or '')
            remote = str(header(block, 'Remote-MTA', optional=True) or '')
            entries.append((action, status, diagnostic, remote))
    require(entries and len(set(entries)) == 1, 'Missing or conflicting recipient-specific DSN blocks')
    action, status, diagnostic, remote = entries[0]
    require(DSN_STATUS.fullmatch(status) and (action == 'failed' or (action == 'delayed' and status[0] == '4')),
            'Unclassified recipient-specific DSN status')
    return mid, identity, action, status, diagnostic, remote


def _accepted_index(db, account):
    return {row['id']: dict(row) for row in db.execute('''
        SELECT m.id, m.sender, m.recipient, m.campaign, m.business, a.evidence AS acceptance_evidence
        FROM messages m JOIN acceptances a ON m.id=a.message_id WHERE m.sender=?
    ''', (account,))}


class _Review:
    def __init__(self, db, account, *, synthetic):
        self.db = db
        self.synthetic = synthetic
        self.accepted = _accepted_index(db, account)
        self.sent_proofs = {}
        self.conflicts = set()
        self.open_quarantine = {row['id']: dict(row) for row in db.execute('''
            SELECT id, detail, source FROM quarantine WHERE resolution IS NULL ORDER BY id
        ''')}
        self.effects = dict(observations=[], quarantines=[], dispositions={}, resolutions=[], adoptions=[],
                            suppressions=[], sequence_blocks=[], mailbox_events=[])

    def quarantine(self, item, reason, **facts):
        self.effects['quarantines'].append((item.key, str(reason), _evidence(item, **facts)))

    def sent(self, mid, sender, recipient, item, *, copies):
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
            require(known['attempt'] and not known['historical_attempt'] and known['approval']
                    and (known['recipient'], known['business']) == (known['attempt_recipient'], known['attempt_business'])
                    and known['campaign'] == known['attempt_campaign'] == known['launch_campaign']
                    and known['step'] == known['attempt_step'] == known['launch_step']
                    and known['consumed_at'] is not None
                    and known['issued_at'] <= known['created_at'] == known['started_at']
                    <= known['consumed_at'] < known['expires_at'] and known['consumed_at'] <= timestamp,
                    'Sent conflicts with reserved bytes, identity, authorization or consumed reservation')
            if self.synthetic:
                require(known['payload_sha256'] == item.evidence['raw_sha256'],
                        'Sent conflicts with reserved bytes, identity, authorization or consumed reservation')
            else:
                matches = []
                for copy_sender, copy_recipient, copy in copies:
                    require((copy_sender, copy_recipient) == (sender, recipient), 'Conflicting Sent copy identity')
                    representation = correlate(copy.raw, known['payload_sha256'], sender)
                    matches.append(dict(observation=copy.key, raw_sha256=copy.evidence['raw_sha256'],
                                        representation=representation))
                proof = _evidence(item, message_id=mid, sender=sender, recipient=recipient,
                                  submitted_sha256=known['payload_sha256'], matching_copies=matches)
        else:
            require(len({copy.evidence['raw_sha256'] for _, _, copy in copies}) == 1
                    and mid in self.accepted and known['subject'] and known['body_sha256']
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

    def record_inbound(self, item, mail, mid, identity, category, *, action='', status='', note=None):
        inbound_mid = message_id(mail, optional=True)
        event_id = inbound_mid or 'operational:' + item.evidence['raw_sha256']
        # Legacy Message-IDs were normalized to lowercase on import.
        if inbound_mid and self.db.execute(
                'SELECT 1 FROM mailbox_events WHERE event_id=? AND matched_message_id=?',
                (inbound_mid.lower(), mid)).fetchone():
            return
        self.effects['mailbox_events'].append(dict(
            event_id=event_id,
            timestamp=item.evidence['internaldate'], event_type=category,
            business_id=identity['business'] or '', recipient=identity['recipient'],
            matched_message_id=mid, dsn_action=action, dsn_status=status,
            subject=str(mail.get('Subject', '')), note=note or item.key,
        ))

    def inbound(self, item, mail):
        if _is_dsn(mail):
            mid, identity, action, status, diagnostic, remote = _dsn_effect(
                mail, self.accepted, self.sent_proofs, synthetic=self.synthetic)
            recipient = identity['recipient']
            proof = _evidence(item, original_message_id=mid, recipient=recipient, action=action, status=status,
                              diagnostic=diagnostic, remote_mta=remote,
                              sent_source=self.sent_proofs[mid], accepted_source=identity['acceptance_evidence'])
            self.record_inbound(item, mail, mid, identity, f'DSN_{action.upper()}', action=action, status=status,
                                note=proof)
            if action == 'failed' and status.startswith('5.'):
                self.effects['suppressions'].append(('email', recipient, 'HARD_BOUNCE_5XX', proof))
            if identity['campaign'] is not None:
                self.effects['sequence_blocks'].append((identity['campaign'], identity['business'], recipient, proof))
            if item.key in self.open_quarantine:
                self.effects['dispositions'][item.key] = proof
        elif mail.get('In-Reply-To') or mail.get('References'):
            mid = message_id(mail, 'In-Reply-To')
            identity = self.accepted.get(mid)
            sender = address_header(mail, 'From', synthetic=self.synthetic)
            require(identity and mid not in self.conflicts and sender == identity['recipient'],
                    'Reply lacks an exact accepted message and sender')
            body = mail.get_body(preferencelist=('plain', 'html'))
            text = body.get_content() if body else ''
            if body and body.get_content_type() == 'text/html':
                text = classifier.html_to_text(text)
            verdict = classifier.classify_reply(str(mail.get('Subject', '')), text, mail)
            require(verdict.category != classifier.AMBIGUOUS_REPLY, 'Reply requires evidence review')
            proof = _evidence(item, original_message_id=mid, recipient=sender, verdict=verdict.category)
            self.record_inbound(item, mail, mid, identity, verdict.category)
            if verdict.category in {classifier.UNSUBSCRIBE, classifier.NEGATIVE_REPLY}:
                self.effects['suppressions'].append(('email', sender, verdict.category, proof))
            if identity['campaign'] is not None:
                self.effects['sequence_blocks'].append((identity['campaign'], identity['business'], sender, proof))
        elif str(mail.get('Subject', '')).lower().startswith('re:'):
            self.quarantine(item, 'Reply evidence has no exact message identity')


def _plan(db, manifest, captured, deadline):
    account, coverage, observations = _mailbox(manifest, deadline)
    synthetic = manifest['format'] != TCP_CAPTURE
    if not synthetic:
        require(next(_changed_folders(manifest, _previous_folders(db, account)), None) is None,
                'Complete coverage conflicts with prior mailbox identity or UID epoch')
    plan = _Review(db, account, synthetic=synthetic)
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
                    outbound = address_header(mail, 'From', synthetic=synthetic) == account
                except ValueError:
                    # A malformed apparent reply or DSN is handled by its stricter correlation below.
                    pass
            if outbound:
                mid, sender, recipient = _sent_identity(mail, account, synthetic=synthetic)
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
                        and (not synthetic or len({item.evidence['raw_sha256'] for _, _, item in candidates}) == 1),
                        'Conflicting Sent Message-ID evidence or Sent copy unavailable')
                plan.sent(mid, *sent_copies[0], copies=candidates)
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
        for key in ('resolutions', 'adoptions', 'suppressions', 'sequence_blocks', 'mailbox_events'):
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
