"""Electronic signature: envelopes, recipients, fields, signing, routing, completion and the audit trail.

Lifecycle of an envelope: draft -> sent -> completing -> completed, or sent -> declined / voided / expired.
Recipients are notified in routing order; recipients with the same order act in parallel. Signers place their
signature, initials and other fields; "needs to view" recipients acknowledge; "receives a copy" recipients get copies.
When every signer and viewer is done, the worker stamps the fields onto the documents, writes the Certificate of
Completion and emails everyone their copy.

Integrity: documents are frozen (SHA-256) when the envelope is sent; every event is appended to a per-envelope
SHA-256 hash chain; completed documents and the certificate are hashed and can be checked at /verify.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import secrets
import time
import zoneinfo

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import and_, delete, func, or_, select, text, update

import companies
import client_trash
import database as db
import esign_pdf
import mailer
import marks
import security as sec
import static_assets
from entities import ENTITIES, get_entity
from esign_db import (client_contacts, document_facts, documents, envelopes, events, fields, inbound, inbound_files, outbox, recipients, removed_documents,
                      sign_sessions, tokens)

log = logging.getLogger('tfsc.esign')
ROLES = ('signer', 'in_person', 'viewer', 'cc')
ROLE_LABELS = {'signer': 'Needs to sign', 'in_person': 'Signs in person', 'viewer': 'Needs to view', 'cc': 'Receives a copy'}
SIGNING_ROLES = ('signer', 'in_person')
KINDS = {'signature': (170, 40), 'initials': (64, 24), 'date_signed': (110, 16), 'name': (150, 16), 'first_name': (110, 16), 'last_name': (110, 16),
         'email': (170, 16), 'company': (150, 16), 'title': (150, 16), 'text': (150, 16), 'number': (90, 16), 'date': (100, 16), 'checkbox': (14, 14),
         'radio': (13, 13), 'dropdown': (150, 16), 'attachment': (130, 26), 'note': (170, 34)}
AUTO_KINDS = ('date_signed', 'name', 'first_name', 'last_name', 'email')   # filled from the recipient and the signing time
TEXT_KINDS = ('company', 'title', 'text', 'number', 'date')
# Text validation the sender can require (the signing page checks as the signer types; the server checks again at Finish).
VALIDATIONS = {
    'letters': (re.compile(r"[A-Za-z][A-Za-z .,'-]*"), 'letters only'),
    'number': (re.compile(r'-?\d{1,15}(\.\d{1,6})?'), 'a number'),
    'email': (re.compile(r'[^\s@<>]+@[^\s@<>]+\.[A-Za-z]{2,}'), 'an email address'),
    'phone': (re.compile(r'\+?1?[ .-]?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}'), 'a 10-digit phone number'),
    'zip': (re.compile(r'\d{5}(-\d{4})?'), 'a ZIP code (12345 or 12345-6789)'),
    'date': (re.compile(r'(0[1-9]|1[0-2])/(0[1-9]|[12]\d|3[01])/(19|20)\d{2}'), 'a date as MM/DD/YYYY'),
}
# expire_days 0: the envelope never expires (the default); the sender may set an expiration.
SETTINGS = {'reminder_delay': (2, 1, 30), 'reminder_every': (3, 0, 30), 'expire_days': (0, 0, 365), 'warn_days': (3, 0, 30)}
# ordered: the sender set a signing order, so people who only view also wait for their turn and hold up those after them.
FLAGS = {'attach_completed': True, 'allow_reassign': True, 'ordered': False}
OPEN_STATUSES = ('sent', 'delivered')
DONE_STATUSES = ('signed', 'completed')
INACTIVE = ('reassigned',)                     # replaced by someone else; no longer part of the routing
PAGE_DPI = 120
PAGE_AHEAD = 5                 # pages drawn together with a requested page that is not in the cache yet
SESSION_SECONDS = 4 * 3600                     # a signing session never lasts longer than this
# ... and ends after this long without any activity (automatic logoff); the signing page keeps it alive while the person
# reads, scrolls or types, and warns before it ends. The link in the email opens a new session and saved answers are kept.
SIGNER_IDLE = max(5, int(os.getenv('TFSC_SIGNER_IDLE_MINUTES', '15'))) * 60
OLD_LINK_GRACE_DAYS = 30
# Limits per internet address are high on purpose: a clinic or an office shares one address. Each link, access code and
# account has its own, much lower limit.
LINKS_PER_ADDRESS = int(os.getenv('TFSC_SIGN_LINKS_PER_ADDRESS', '1000'))
LABELS = {
    'created': 'Envelope created', 'sent': 'Envelope sent', 'routed': 'Sent to recipient', 'delivered': 'Viewed by recipient',
    'consent': 'Accepted electronic record and signature disclosure', 'auth_passed': 'Access code verified', 'auth_failed': 'Wrong access code entered',
    'locked': 'Access locked after repeated wrong access codes', 'adopted': 'Signature adopted', 'signed': 'Signed', 'reviewed': 'Review completed',
    'declined': 'Declined to sign', 'voided': 'Envelope voided', 'corrected': 'Envelope corrected', 'resent': 'Envelope resent',
    'reminder': 'Reminder sent', 'expiring': 'Expiration warning sent', 'expired': 'Envelope expired', 'completed': 'Envelope completed',
    'bounced': 'Email undeliverable', 'mail_failed': 'Email could not be sent', 'replied': 'Reply received by email', 'portal_session': 'Opened from a TFSC Agreements account',
    'saved': 'Saved to finish later', 'reassigned': 'Assigned to someone else', 'host_session': 'In-person signing started by the host',
    'attachment': 'Attachment uploaded', 'removed': 'Recipient removed', 'downloaded': 'Downloaded the documents', 'printed': 'Printed the documents', 'links_off': 'Recipient links turned off',
    'reply_handled': 'Client reply marked handled', 'reply_reopened': 'Client reply reopened', 'reply_answered': 'Client reply answered from the portal',
    'documents_corrected': 'Documents corrected', 'wording_corrected': 'Agreement wording corrected',
    'links_on': 'Recipient links turned back on', 'marked_test': 'Marked as a test envelope', 'marked_real': 'Marked as a real envelope',
    # 5.4 reminders and email delivery
    'mail_uncertain': 'Email accepted by the mail server, delivery not confirmed', 'reminders_off': 'Reminders switched off',
    'reminders_on': 'Reminders switched back on', 'reminders_paused': 'Reminders paused', 'reminders_resumed': 'Reminders resumed',
    'reminder_skipped': 'Next reminder skipped', 'reminders_stopped': 'Reminders stopped by the recipient', 'reminder_rule': 'Reminder rule changed',
    'reminders_exhausted': 'Sender told: not signed after the last reminder', 'mail_resolved': 'Unconfirmed email resolved',
}


def now() -> float:
    return time.time()


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def clean(value, label: str, limit: int, required=False) -> str:
    if value is None:
        value = ''
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise ValueError(f'{label} must be text.')
    value = ''.join(ch for ch in str(value).strip() if ch in '\n\t' or ord(ch) >= 32)
    if required and not value:
        raise ValueError(f'{label} is required.')
    if len(value) > limit:
        raise ValueError(f'{label} must be {limit} characters or fewer.')
    return value


def write_tx():
    """A write transaction that takes SQLite's write lock up front (PostgreSQL uses row locks instead)."""
    class _Tx:
        def __enter__(self):
            self.cm = db.engine.begin()
            self.c = self.cm.__enter__()
            if self.c.dialect.name == 'sqlite':
                self.c.execute(text('BEGIN IMMEDIATE'))
            return self.c

        def __exit__(self, *exc):
            return self.cm.__exit__(*exc)
    return _Tx()


def lock(c, envelope_id: str) -> dict:
    q = select(envelopes).where(envelopes.c.id == envelope_id)
    if c.dialect.name == 'postgresql':
        q = q.with_for_update()
    row = c.execute(q).mappings().first()
    if not row:
        raise HTTPException(404, 'Envelope not found.')
    return dict(row)


# ------------------------------------------------------------------ audit trail (hash chain)
def canonical(row: dict) -> str:
    keep = {k: row[k] for k in ('id', 'envelope_id', 'seq', 'recipient_id', 'at', 'kind', 'actor', 'ip', 'user_agent', 'detail')}
    return json.dumps(keep, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)


def build_event(c, envelope_id: str, kind: str, actor: str, *, recipient_id=None, ip='', ua='', detail=None, at=None) -> dict:
    last = c.execute(select(events.c.seq, events.c.hash).where(events.c.envelope_id == envelope_id).order_by(events.c.seq.desc()).limit(1)).first()
    row = dict(id=db.uid(), envelope_id=envelope_id, seq=(last[0] + 1) if last else 1, recipient_id=recipient_id, at=at or now(), kind=kind,
               actor=(actor or '')[:250], ip=(ip or '')[:64], user_agent=(ua or '')[:300], detail=detail or {}, prev_hash=last[1] if last else '0' * 64)
    row['hash'] = hashlib.sha256((row['prev_hash'] + canonical(row)).encode()).hexdigest()
    row['seal'] = seal_of(row)
    return row


def _seal_key() -> bytes | None:
    key = os.getenv('TFSC_SECRET_KEY', '')
    return hashlib.sha256(('tfsc-esign-history-seal:' + key).encode()).digest() if len(key) >= 16 else None


def seal_of(row: dict) -> str | None:
    """A keyed seal of one history entry.

    The hash chain proves that entries fit together, but anyone able to write to the database could change an entry and
    recompute every hash after it. The seal is made with the installation's secret key (never stored in the database), so a
    changed entry cannot be given a matching seal. The database also refuses changes to the history outright (migration 0012).
    """
    key = _seal_key()
    if not key:
        return None
    import hmac
    return hmac.new(key, f"{row['envelope_id']}:{row['seq']}:{row['hash']}".encode(), hashlib.sha256).hexdigest()


def verify_seals(rows: list[dict], sealed_since: float | None) -> bool | None:
    """True: every entry carries a valid seal. False: an entry has a wrong seal, or lacks one although it should have one.
    None: this installation cannot check (no secret key), or entries from before sealing have not been sealed yet."""
    if not _seal_key():
        return None
    pending = False
    for row in rows:
        if row.get('seal'):
            if row['seal'] != seal_of(row):
                return False
        else:
            # no seal: written before sealing, or by an earlier release that was put back for a while. Not proof of a change
            # (a seal, once set, can never be removed: the database refuses it), so it is reported as "not sealed", not as broken.
            pending = True
    return None if pending else True


def seal_backfill(limit: int = 3000) -> int:
    """Seal the history written before sealing existed (once). After that, an entry without a seal is reported."""
    if not _seal_key():
        return 0
    with db.engine.begin() as c:
        if c.execute(select(db.settings.c.value).where(db.settings.c.key == 'esign_events_sealed')).scalar():
            return 0
        rows = [dict(r) for r in c.execute(select(events.c.id, events.c.envelope_id, events.c.seq, events.c.hash).where(events.c.seal.is_(None)).limit(limit)).mappings()]
        for row in rows:
            c.execute(update(events).where(events.c.id == row['id'], events.c.seal.is_(None)).values(seal=seal_of(row)))
        if len(rows) < limit:
            c.execute(db.settings.insert().values(key='esign_events_sealed', value={'at': now()}))
    return len(rows)


def record(c, envelope_id: str, kind: str, actor: str, **kw) -> dict:
    row = build_event(c, envelope_id, kind, actor, **kw)
    c.execute(events.insert().values(**row))
    return row


def verify_chain(rows: list[dict]) -> bool:
    previous = '0' * 64
    for i, row in enumerate(sorted(rows, key=lambda r: r['seq']), start=1):
        if row['seq'] != i or row['prev_hash'] != previous:
            return False
        if hashlib.sha256((previous + canonical(row)).encode()).hexdigest() != row['hash']:
            return False
        previous = row['hash']
    return True


# ------------------------------------------------------------------ access
def visible(actor: dict, right: str = 'view'):
    return and_(sec.scope(actor, envelopes.c.owner_id, right), sec.company_scope(actor, envelopes.c.entity))


def may(c, actor: dict, envelope_id: str, right: str) -> bool:
    """May the person do this to the envelope: their own (or their users'), or anyone's with that team right."""
    return c.execute(select(envelopes.c.id).where(envelopes.c.id == envelope_id, visible(actor, right))).first() is not None


def get_envelope(c, actor: dict, envelope_id: str, hosting: bool = False, right: str = 'send') -> dict:
    """An envelope the actor may act on (right: send, correct; or view to only look at it); with hosting, also one where
    they host an in-person signing (view only)."""
    allowed = visible(actor, right)
    if hosting:
        hosted = select(recipients.c.envelope_id).where(recipients.c.role == 'in_person', recipients.c.host_id == actor['id'])
        allowed = or_(allowed, and_(envelopes.c.id.in_(hosted), sec.company_scope(actor, envelopes.c.entity)))
    row = c.execute(select(envelopes).where(envelopes.c.id == envelope_id, allowed)).mappings().first()
    if not row:
        raise HTTPException(404, 'Envelope not found.')
    return dict(row)


def settings_value(payload: dict | None, current: dict | None = None) -> dict:
    out = dict(FLAGS) | dict(current or {key: spec[0] for key, spec in SETTINGS.items()})
    for key, (_, low, high) in SETTINGS.items():
        if payload and key in payload:
            try:
                value = int(payload[key])
            except (TypeError, ValueError):
                raise ValueError('Enter whole numbers for reminders and expiration.') from None
            if not low <= value <= high:
                raise ValueError(f'{key.replace("_", " ").capitalize()} must be between {low} and {high}.')
            out[key] = value
    for key in FLAGS:
        if payload and key in payload:
            out[key] = payload[key] is True
    if payload and 'reminder_rule' in payload:
        rule = str(payload['reminder_rule'] or '')
        if rule and not re.fullmatch(r'[a-z0-9_-]{1,40}', rule):
            raise ValueError('Choose a reminder rule from the list.')
        out['reminder_rule'] = rule
    # the warning comes before the expiration: a warning period as long as the expiry would email "expires soon" at once
    if out.get('expire_days') and out.get('warn_days', 0) >= out['expire_days']:
        out['warn_days'] = max(0, out['expire_days'] - 1)
    return out


def new_ref(c, entity_name: str = '') -> str:
    """A new envelope reference: the company's prefix, then 8 and 4 random characters (HORM-1A2B3C4D-5E6F). An existing
    envelope keeps the reference it has (references.py)."""
    import references
    prefix = references.prefix_for(c, entity_name) if entity_name else ''
    while True:
        ref = secrets.token_hex(4).upper() + '-' + secrets.token_hex(2).upper()
        ref = f'{prefix}-{ref}' if prefix else ref
        if not c.execute(select(envelopes.c.id).where(envelopes.c.ref == ref)).first():
            return ref


def user_row(c, user_id: str) -> dict:
    return dict(c.execute(select(db.users).where(db.users.c.id == user_id)).mappings().one())


# ------------------------------------------------------------------ documents
def add_document(c, envelope: dict, name: str, raw: bytes, source: str, source_document_id=None, agreement=None, recipient_id=None) -> dict:
    sizes = esign_pdf.inspect(raw)
    position = c.execute(select(func.max(documents.c.position) + 1).where(documents.c.envelope_id == envelope['id'])).scalar() or 0
    count = c.execute(select(func.count()).select_from(documents).where(documents.c.envelope_id == envelope['id'], documents.c.source != 'attachment')).scalar()
    if source != 'attachment' and count >= 20:
        raise ValueError('An envelope can hold up to 20 documents.')
    if source == 'attachment' and position >= 60:
        raise ValueError('This envelope cannot hold more attachments.')
    row = dict(id=db.uid(), envelope_id=envelope['id'], position=position, name=clean(name, 'Document name', 200, True), source=source,
               source_document_id=source_document_id, agreement=agreement, pdf=raw, sha256=esign_pdf.sha256(raw), pages=len(sizes),
               page_sizes=sizes, created=now(), recipient_id=recipient_id)
    c.execute(documents.insert().values(**row))
    return row


def add_upload(c, actor: dict, envelope: dict, name: str, pdf: bytes) -> tuple[dict, str]:
    """An uploaded PDF, recognised (agreement_reader): an agreement generated here and changed in Word is that agreement again
    (type, client, contract, what changed). A revised copy replaces the generated one already in the envelope. Returns
    (document, a sentence for the sender)."""
    import agreement_reader
    found = agreement_reader.recognise(c, actor, envelope, pdf)
    notice = ''
    if found['source_document_id']:
        old = c.execute(select(documents.c.id, documents.c.name).where(documents.c.envelope_id == envelope['id'], documents.c.source_document_id == found['source_document_id'],
                                                                     documents.c.source != 'attachment')).mappings().first()
        if old:
            c.execute(delete(fields).where(fields.c.document_id == old['id'], fields.c.envelope_id == envelope['id']))
            c.execute(delete(document_facts).where(document_facts.c.document_id == old['id']))
            c.execute(delete(documents).where(documents.c.id == old['id']))
            notice = f"Your revised copy replaced {old['name']}. "
    if found['client_id'] and not envelope['client_id']:
        c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(client_id=found['client_id']))
        envelope = dict(envelope, client_id=found['client_id'])
    row = add_document(c, envelope, name, pdf, 'upload', found['source_document_id'], found['agreement'])
    agreement_reader.save(c, actor, row['id'], found)
    title = AGREEMENT_TITLES.get(found['agreement'] or '', '')
    if found['how'] == 'reference':
        changed = [x for x in found['changes'] if x.get('applied')]
        notice += f"Recognized as the {title or 'agreement'} {found['contract_id']}" + (
            f"; {len(found['changes'])} change{'s' if len(found['changes']) != 1 else ''} from the generated agreement" if found['changes'] else ', unchanged') + (
            f" ({', '.join(x['applied'] for x in changed)} taken from your copy)" if changed else '') + '.'
    elif found['how'] == 'title':
        notice += f'Recognized as a {title} from its title.'
    else:
        notice += 'Choose what this document is (BAA, Services Agreement, NDA or other) so the client\'s status shows it.'
    return row, notice


def create(c, actor: dict, payload: dict) -> dict:
    import crm_bridge
    contract = None
    if payload.get('contract_id'):
        contract = c.execute(select(db.contracts).where(db.contracts.c.id == str(payload['contract_id']), sec.scope(actor, db.contracts.c.owner_id, 'send'),
                                                        sec.company_scope(actor, db.contracts.c.entity))).mappings().first()
        if not contract:
            raise HTTPException(404, 'Contract not found.')
        entity_name, client_id = contract['entity'], contract['client_id']
    else:
        entity_name = payload.get('entity') or ''
        client_id = payload.get('client_id') or None
    sec.ensure_company(actor, entity_name)
    client = None
    if client_id:
        client = c.execute(select(db.clients).where(db.clients.c.id == client_id, sec.scope(actor, db.clients.c.owner_id, 'send'))).mappings().first()
        client_trash.refuse_if_trashed(client)
        if not client:
            raise HTTPException(404, 'Client not found.')
    entity = get_entity(entity_name)
    t = now()
    # A test agreement (or a test client) makes a test envelope; the send wizard can still switch it.
    test = payload['test'] if isinstance(payload.get('test'), bool) else bool((contract or {}).get('test') or (client or {}).get('test'))
    envelope = dict(id=db.uid(), ref=new_ref(c, entity_name), owner_id=actor['id'], entity=entity_name, client_id=client_id, contract_id=contract['id'] if contract else None,
                    subject='', message='', status='draft', template_name=None, settings=settings_value(None), version=1, created=t, updated=t,
                    expiry_warned=False, completion_attempts=0, test=test)
    c.execute(envelopes.insert().values(**envelope))
    box = mailer.load(c, entity_name)
    titles = []
    if contract:
        rows = c.execute(select(db.documents).where(db.documents.c.contract_id == contract['id'], db.documents.c.kind == 'pdf')
                         .order_by(db.documents.c.agreement)).mappings().all()
        order = {'baa': 0, 'services': 1, 'nda': 2}
        names = {'baa': 'Business Associate Agreement', 'services': 'Services Agreement', 'nda': 'Mutual NDA'}
        client_label = re.sub(r'[\\/:*?"<>|]+', '', client['name'] if client else '').strip()
        for row in sorted(rows, key=lambda r: order.get(r['agreement'], 9)):
            crm_bridge.check_download(c, row)
            title = names.get(row['agreement'], re.sub(r'\.pdf$', '', row['name'], flags=re.I))
            friendly = (f'{title} - {client_label}' if client_label else title)[:180] + '.pdf'
            add_document(c, envelope, friendly, bytes(row['body']), 'generated', row['id'], row['agreement'])
            titles.append(title)
        if not rows:
            raise HTTPException(400, 'This contract has no PDF documents to send.')
        _default_setup(c, envelope, contract, box)
    elif client:
        _client_signer(c, envelope, client)
    client_name = (client['name'] if client else '') or ''
    listed = ', '.join(titles[:-1]) + ' and ' + titles[-1] if len(titles) > 1 else (titles[0] if titles else 'documents')
    subject = f'Please Sign: {listed}' + (f' - {client_name}' if client_name else '')
    signatory = (contract['payload'].get('client_signatory') if contract else '') or ''
    message = (f"Hello{' ' + signatory if signatory else ''},\n\nPlease review and sign the {'documents' if not titles else 'agreements' if len(titles) > 1 else 'agreement'} from "
               f"{entity['display'].rstrip('.')}. If you have any questions, reply to this email" + (f" or write to {box['address']}" if box['address'] else '') + '.')
    typed = clean(payload.get('subject'), 'Subject', 200)
    c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(subject=typed or subject[:200], message=clean(payload.get('message') or message, 'Message', 4000),
                                                                               settings=dict(envelope['settings'] or {}, subject_auto=not typed)))
    record(c, envelope['id'], 'created', actor['name'], detail={'documents': titles})
    db.log(c, actor, 'esign.created', client_id, {'envelope': envelope['ref'], 'contract_id': envelope['contract_id']})
    return envelope


def _default_setup(c, envelope: dict, contract: dict, box: dict) -> None:
    """Default recipients and fields for agreements generated here: the client signs beside the client column."""
    payload = contract['payload']
    entity = get_entity(envelope['entity'])
    t = now()
    client = dict(id=db.uid(), envelope_id=envelope['id'], role='signer', role_name='Client', routing_order=1, name=(payload.get('client_signatory') or '')[:150],
                  email=(payload.get('client_email') or '')[:200], access_code=None, note='', status='created', auth_failures=0, delivery='pending',
                  reminders_sent=0, created=t)
    c.execute(recipients.insert().values(**client))
    company = None
    if payload.get('include_signature') is False:
        company = dict(client, id=db.uid(), role_name='Company signer', routing_order=2, name=entity['signatory'], email=box.get('signer_email') or '')
        c.execute(recipients.insert().values(**company))
    for doc in c.execute(select(documents).where(documents.c.envelope_id == envelope['id'])).mappings():
        place_default_fields(c, envelope, dict(doc), client['id'], company['id'] if company else None, payload)


def place_default_fields(c, envelope: dict, doc: dict, client_id: str, company_id: str | None, payload: dict) -> int:
    """The fields of a generated agreement: the client initials every page and signs beside the client column (name, title
    and date where the page leaves them blank); the company signer, if any, signs beside the company column; a service with
    several fee options gets a required choice. Returns how many fields were placed."""
    placed = 0
    # The client initials every page, in the free band above the footer.
    for page, spot in enumerate(suggestion(bytes(doc['pdf']), doc['sha256'], True, 1)['initials'][0], start=1):
        add_field(c, envelope['id'], doc['id'], client_id, page, 'initials', spot, True)
        placed += 1
    anchors = anchors_of(bytes(doc['pdf']), doc['sha256'])
    if not anchors:
        return placed
    side = anchors['client']
    plan = [('signature', side['signature'], True)]
    if side.get('name', {}).get('blank'):
        plan.append(('name', side['name'], True))
    if side.get('title', {}).get('blank'):
        plan.append(('title', side['title'], True))
    plan.append(('date_signed', side['date'], True))
    for kind, anchor, required in plan:
        add_field(c, envelope['id'], doc['id'], client_id, anchors['page'], kind, esign_pdf.placement(anchor, kind), required)
        placed += 1
    if company_id:
        add_field(c, envelope['id'], doc['id'], company_id, anchors['page'], 'signature', esign_pdf.placement(anchors['company']['signature'], 'signature'), True)
        placed += 1
    # A service offered with several fee options: the client marks the option they accept (required to finish).
    import revised_content
    offered = {revised_content.service_name(s): s['options'] for s in payload.get('services', []) if len(s.get('options') or []) > 1}
    if offered and (doc['agreement'] == 'services' or str(doc['agreement']).startswith('x_')):
        for spot in esign_pdf.fee_option_spots(bytes(doc['pdf'])):
            name = spot['service'] if spot['service'] in offered else (next(iter(offered)) if len(offered) == 1 else None)
            if name:
                add_field(c, envelope['id'], doc['id'], client_id, spot['page'], 'dropdown', spot['box'], True, label=f'Fee option for {name}'[:100],
                          options={'choices': [f'Option {revised_content.LETTERS[i]}' for i in range(len(offered[name]))]})
                placed += 1
    return placed


def _client_signer(c, envelope: dict, client: dict) -> None:
    """An envelope started from a client: the client's signatory signs (from their latest agreement, else their signatory contact)."""
    draft = client['draft'] or {}
    name, email = (draft.get('client_signatory') or '').strip(), (draft.get('client_email') or '').strip()
    if not email:
        contact = c.execute(select(client_contacts.c.name, client_contacts.c.email).where(client_contacts.c.client_id == client['id'], client_contacts.c.role == 'signatory',
                                                                                        client_contacts.c.email != '').order_by(client_contacts.c.updated.desc()).limit(1)).first()
        if contact:
            name, email = contact[0], contact[1]
    if not (name and email):
        return
    c.execute(recipients.insert().values(id=db.uid(), envelope_id=envelope['id'], role='signer', role_name='Client', routing_order=1, name=name[:150], email=email[:200].lower(),
                                         access_code=None, note='', status='created', auth_failures=0, delivery='pending', reminders_sent=0, created=now()))


def add_field(c, envelope_id, document_id, recipient_id, page, kind, box, required=True, label='', options=None):
    c.execute(fields.insert().values(id=db.uid(), envelope_id=envelope_id, document_id=document_id, recipient_id=recipient_id, page=page, kind=kind,
                                     x=box['x'], y=box['y'], w=box['w'], h=box['h'], required=required, label=label, options=options or {}))


# ------------------------------------------------------------------ draft editing
def save_draft(c, actor: dict, envelope: dict, payload: dict) -> None:
    if envelope['status'] not in ('draft', 'template'):
        raise HTTPException(409, 'Only a draft can be edited. Use Correct for an envelope in progress.')
    values = {'updated': now(), 'version': envelope['version'] + 1}
    subject_auto = None
    if payload.get('subject_auto') is True and envelope['status'] == 'draft':
        values['subject'], subject_auto = auto_subject(c, envelope), True
    elif 'subject' in payload:
        typed = clean(payload['subject'], 'Subject', 200)
        if typed != (envelope['subject'] or ''):
            values['subject'], subject_auto = typed, False
    if 'message' in payload:
        values['message'] = clean(payload['message'], 'Message', 4000)
    if 'settings' in payload:
        values['settings'] = settings_value(payload['settings'], envelope['settings'])
    if subject_auto is not None:
        values['settings'] = dict(values.get('settings') or envelope['settings'] or {}, subject_auto=subject_auto)
    if envelope['status'] == 'template' and 'template_name' in payload:
        values['template_name'] = clean(payload['template_name'], 'Template name', 150, True)
    if envelope['status'] == 'draft' and isinstance(payload.get('test'), bool) and payload['test'] != bool(envelope.get('test')):
        values['test'] = payload['test']
        record(c, envelope['id'], 'marked_test' if payload['test'] else 'marked_real', actor['name'])
        db.log(c, actor, 'esign.marked_test' if payload['test'] else 'esign.marked_real', envelope['client_id'], {'envelope': envelope['ref'], 'subject': envelope['subject']})
    if 'client_id' in payload and payload['client_id'] != envelope['client_id']:
        client_id = payload['client_id'] or None
        if client_id and not c.execute(select(db.clients.c.id).where(db.clients.c.id == client_id, sec.scope(actor, db.clients.c.owner_id, 'send'), db.clients.c.deleted_at.is_(None))).first():
            raise HTTPException(404, 'Client not found.')
        values['client_id'] = client_id
    if 'recipients' in payload:
        _replace_recipients(c, envelope, payload)
    c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(**values))


def host_for(c, envelope: dict, value) -> str:
    """The user who hosts an in-person signing: by default the sender; always an active user of the envelope's company."""
    host = str(value or envelope['owner_id'])
    row = c.execute(select(db.users.c.active, db.users.c.role, db.users.c.companies).where(db.users.c.id == host)).mappings().first()
    if not row or not row['active'] or (row['role'] != 'super_admin' and envelope['entity'] not in row['companies']):
        raise ValueError('Choose an active user of this company to host the in-person signing.')
    return host


def recipient_row(c, envelope: dict, item: dict, i: int, existing: dict) -> dict:
    if not isinstance(item, dict):
        raise ValueError('Invalid recipient.')
    role = item.get('role')
    if role not in ROLES:
        raise ValueError('Choose what each recipient does.')
    try:
        order = int(item.get('routing_order', 1))
    except (TypeError, ValueError):
        order = 0
    if not 1 <= order <= 20:
        raise ValueError('Signing order must be between 1 and 20.')
    name = clean(item.get('name'), 'Recipient name', 150)
    address = clean(item.get('email'), 'Recipient email', 200)
    if address:
        address = mailer.valid_email(address)
    old = existing.get(item.get('id'))
    code = old['access_code'] if old else None
    if 'access_code' in item and item['access_code'] is not None:
        raw = str(item['access_code'])
        if raw and not 4 <= len(raw) <= 50:
            raise ValueError('An access code must have 4 to 50 characters.')
        code = sec.hasher.hash(raw) if raw else None
    return dict(id=old['id'] if old else db.uid(), envelope_id=envelope['id'], role=role, role_name=clean(item.get('role_name'), 'Role', 60) or f'Recipient {i + 1}',
                routing_order=order, name=name, email=address, access_code=None if role == 'in_person' else code, note=clean(item.get('note'), 'Private message', 1000),
                status='created', auth_failures=0, delivery='pending', reminders_sent=0, created=old['created'] if old else now(),
                host_id=host_for(c, envelope, item.get('host_id')) if role == 'in_person' else None,
                reminders_off=(item['reminders_off'] is True) if 'reminders_off' in item else bool(old and old.get('reminders_off')),
                reminders_off_source=('sender' if item.get('reminders_off') is True else None) if 'reminders_off' in item else (old or {}).get('reminders_off_source'))


def field_options(kind: str, raw) -> tuple[dict, dict | None]:
    """Validated options for a field, and its condition (resolved to a field id once every field is known)."""
    raw = raw if isinstance(raw, dict) else {}
    options = {}
    tooltip = clean(raw.get('tooltip'), 'Help text', 200)
    if tooltip:
        options['tooltip'] = tooltip
    if kind == 'dropdown':
        choices = raw.get('choices')
        if not isinstance(choices, list) or not 1 <= len(choices) <= 50:
            raise ValueError('A dropdown needs between 1 and 50 choices.')
        options['choices'] = list(dict.fromkeys(clean(x, 'Choice', 100, True) for x in choices))
    elif kind == 'radio':
        options['group'] = clean(raw.get('group'), 'Radio group name', 60, True)
        options['choice'] = clean(raw.get('choice'), 'Radio button value', 100, True)
    elif kind == 'note':
        options['text'] = clean(raw.get('text'), 'Note', 1000, True)
    elif kind in TEXT_KINDS:
        validation = {'number': 'number', 'date': 'date'}.get(kind) or (raw.get('validation') or '')
        if validation:
            if validation not in VALIDATIONS:
                raise ValueError('Unknown text validation.')
            options['validation'] = validation
        if raw.get('max_length') not in (None, '', 0):
            try:
                limit = int(raw['max_length'])
            except (TypeError, ValueError):
                limit = 0
            if not 1 <= limit <= 4000:
                raise ValueError('The character limit must be between 1 and 4000.')
            options['max_length'] = limit
        prefill = clean(raw.get('prefill'), 'Pre-filled value', 500)
        if raw.get('readonly') is True and not prefill:
            raise ValueError('A read-only field needs the value the sender fills in.')
        if prefill:
            check_text(prefill, options, 'Pre-filled value')
            options['prefill'] = prefill
            options['readonly'] = raw.get('readonly') is True
    condition = raw.get('condition')
    if condition is not None and condition != {}:
        if not isinstance(condition, dict) or not condition.get('field'):
            raise ValueError('A conditional field must name the field it depends on.')
        condition = {'field': str(condition['field']), 'equals': clean(condition.get('equals'), 'Condition value', 100, True)}
    else:
        condition = None
    return options, condition


def check_text(value: str, options: dict, label: str) -> str | None:
    """None when the value is acceptable, otherwise the reason."""
    if options.get('max_length') and len(value) > options['max_length']:
        return f"{label}: use at most {options['max_length']} characters."
    rule = VALIDATIONS.get(options.get('validation', ''))
    if rule and value and not rule[0].fullmatch(value.strip()):
        return f'{label}: enter {rule[1]}.'
    if rule and value and options.get('validation') == 'date':
        try:
            dt.datetime.strptime(value.strip(), '%m/%d/%Y')
        except ValueError:
            return f'{label}: {value.strip()} is not a real date. Enter a date as MM/DD/YYYY.'
    return None


def visibility(field_rows: list[dict], values: dict) -> dict[str, bool]:
    """Which fields are shown, given the values entered so far (conditional fields depend on a checkbox, radio group or dropdown)."""
    by_id = {f['id']: f for f in field_rows}
    chosen = {}
    for f in field_rows:
        if f['kind'] == 'radio' and values.get(f['id']) in (True, 'true'):
            chosen[(f['recipient_id'], f['options'].get('group'))] = f['options'].get('choice')
    memo: dict[str, bool] = {}

    def shown(fid: str, depth: int = 0) -> bool:
        if fid in memo:
            return memo[fid]
        f = by_id[fid]
        condition = (f['options'] or {}).get('condition')
        target = by_id.get(condition['field']) if condition else None
        if not target or depth > 25:
            result = True
        elif not shown(target['id'], depth + 1):
            result = False
        else:
            if target['kind'] == 'checkbox':
                current = 'checked' if values.get(target['id']) in (True, 'true') else 'unchecked'
            elif target['kind'] == 'radio':
                current = chosen.get((target['recipient_id'], target['options'].get('group')), '')
            else:
                current = str(values.get(target['id']) or '')
            result = current == condition['equals']
        memo[fid] = result
        return result
    return {f['id']: shown(f['id']) for f in field_rows}


def build_fields(envelope: dict, field_items: list, keys: dict, roles: dict, sizes: dict) -> list[dict]:
    """Validate the editor's fields. keys maps the editor's recipient keys to recipient ids; roles maps ids to roles."""
    rows, fkeys, conditions = [], {}, []
    for item in field_items:
        if not isinstance(item, dict):
            raise ValueError('Invalid field.')
        rid = keys.get(str(item.get('recipient') or item.get('recipient_id') or ''))
        if not rid:
            raise ValueError('Each field must belong to a recipient.')
        if roles[rid] not in SIGNING_ROLES:
            raise ValueError('Only recipients who sign can have fields.')
        kind = item.get('kind')
        if kind not in KINDS:
            raise ValueError('Unknown field type.')
        doc = item.get('document_id')
        if doc not in sizes:
            raise ValueError('A field refers to a document that is not in this envelope.')
        try:
            page = int(item.get('page'))
            x, y, w, h = (float(item.get(k)) for k in ('x', 'y', 'w', 'h'))
        except (TypeError, ValueError):
            raise ValueError('A field has an invalid position.') from None
        if not 1 <= page <= len(sizes[doc]):
            raise ValueError('A field is on a page that does not exist.')
        width, height = sizes[doc][page - 1][:2]
        if not (6 <= w <= width and 6 <= h <= height and -1 <= x <= width - w + 1 and -1 <= y <= height - h + 1):
            raise ValueError('A field is outside its page.')
        options, condition = field_options(kind, item.get('options'))
        required = item.get('required', kind not in ('checkbox', 'note')) is True and kind != 'note' and not options.get('readonly')
        row = dict(id=db.uid(), envelope_id=envelope['id'], document_id=doc, recipient_id=rid, page=page, kind=kind, x=round(x, 2), y=round(y, 2),
                   w=round(w, 2), h=round(h, 2), required=required, label=clean(item.get('label'), 'Field label', 100), options=options, value=None, filled_at=None)
        for key in (item.get('key'), item.get('id')):
            if key:
                fkeys[str(key)] = row['id']
        rows.append(row)
        if condition:
            conditions.append((row, condition))
    by_id = {r['id']: r for r in rows}
    for row, condition in conditions:
        target = by_id.get(fkeys.get(condition['field'], ''))
        if not target or target['id'] == row['id']:
            raise ValueError('A conditional field depends on a field that is not in this envelope.')
        if target['recipient_id'] != row['recipient_id']:
            raise ValueError('A conditional field must depend on a field of the same recipient.')
        if target['kind'] not in ('checkbox', 'radio', 'dropdown'):
            raise ValueError('A field can depend only on a checkbox, a radio button group or a dropdown.')
        if target['kind'] == 'checkbox' and condition['equals'] not in ('checked', 'unchecked'):
            raise ValueError('A field that depends on a checkbox is shown when it is checked or unchecked.')
        row['options']['condition'] = {'field': target['id'], 'equals': condition['equals']}
    for row in rows:                               # no circular conditions
        seen, current = set(), row
        while current['options'].get('condition'):
            if current['id'] in seen:
                raise ValueError('Conditional fields cannot depend on each other in a circle.')
            seen.add(current['id'])
            current = by_id[current['options']['condition']['field']]
    groups: dict = {}
    for row in rows:
        if row['kind'] == 'radio':
            groups.setdefault(row['options']['group'], set()).add(row['recipient_id'])
    if any(len(owners) > 1 for owners in groups.values()):
        raise ValueError('Each radio button group belongs to one recipient. Give the groups of different recipients different names.')
    return rows


def _replace_recipients(c, envelope: dict, payload: dict) -> None:
    items, field_items = payload.get('recipients'), payload.get('fields', [])
    if not isinstance(items, list) or len(items) > 20 or not isinstance(field_items, list) or len(field_items) > 3000:
        raise ValueError('An envelope can have up to 20 recipients.')
    existing = {r['id']: dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope['id'])).mappings()}
    keys, rows = {}, []
    for i, item in enumerate(items):
        row = recipient_row(c, envelope, item, i, existing)
        rows.append(row)
        keys[str(item.get('id') or '')] = row['id']
        if item.get('key'):
            keys[str(item['key'])] = row['id']
    sizes = {d['id']: d['page_sizes'] for d in c.execute(select(documents.c.id, documents.c.page_sizes).where(documents.c.envelope_id == envelope['id'])).mappings()}
    field_rows = build_fields(envelope, field_items, keys, {r['id']: r['role'] for r in rows}, sizes)
    c.execute(delete(fields).where(fields.c.envelope_id == envelope['id']))
    c.execute(delete(tokens).where(tokens.c.recipient_id.in_(list(existing))))
    c.execute(delete(recipients).where(recipients.c.envelope_id == envelope['id']))
    for row in rows:
        c.execute(recipients.insert().values(**row))
    for row in field_rows:
        c.execute(fields.insert().values(**row))


# ------------------------------------------------------------------ sending and routing
def issue_token(c, recipient_id: str, via='email') -> str:
    token = secrets.token_urlsafe(32)
    t = now()
    if via in ('portal', 'in_person'):
        expires = t + 300
    else:
        # The link in the newest email keeps working (completed documents stay available from it). When a newer email is
        # sent (a reminder, a resend, the completed copy), the links in the earlier emails stop working a month later, so
        # an old forwarded email does not open the documents for ever.
        expires = None
        grace = t + OLD_LINK_GRACE_DAYS * 86400
        c.execute(update(tokens).where(tokens.c.recipient_id == recipient_id, tokens.c.via == 'email', or_(tokens.c.expires.is_(None), tokens.c.expires > grace)).values(expires=grace))
    c.execute(tokens.insert().values(id=digest(token), recipient_id=recipient_id, via=via, created=t, expires=expires))
    return token


def sign_url(token: str) -> str:
    return f'{mailer.origin()}/sign/{token}'


def portal_url(envelope: dict) -> str:
    return f"{mailer.origin()}/?envelope={envelope['id']}"


def expires_label(envelope: dict) -> str:
    if not envelope.get('expires_at'):
        return ''
    tz = zoneinfo.ZoneInfo(get_entity(envelope['entity'])['timezone'])
    return dt.datetime.fromtimestamp(envelope['expires_at'], tz).strftime('%B %d, %Y').replace(' 0', ' ')


def recipient_email(c, envelope: dict, r: dict, kind: str, extra: dict | None = None) -> None:
    entity = get_entity(envelope['entity'])
    box = mailer.load(c, envelope['entity'])
    owner = user_row(c, envelope['owner_id'])
    docs = [d['name'] for d in c.execute(select(documents.c.name).where(documents.c.envelope_id == envelope['id']).order_by(documents.c.position)).mappings()]
    ctx = dict(entity=entity, box=box, subject=envelope['subject'], message=envelope['message'], note=r['note'], role=r['role'], recipient_name=r['name'] or r['email'],
               sender_name=entity['display'], sender_email=box['address'] or owner['email'], documents=docs, access_code=bool(r['access_code']),
               expires=expires_label(envelope), url=sign_url(issue_token(c, r['id'])))
    ctx.update(extra or {})
    subject, body, html_body = mailer.compose(kind, ctx)
    mailer.enqueue(c, envelope['entity'], kind, [r['email']], subject, body, html_body, envelope_id=envelope['id'], recipient_id=r['id'])


def host_email(c, envelope: dict, r: dict) -> None:
    """In-person signing: the host (a user of this workspace) is told it is time; they start it from their account."""
    host = user_row(c, r['host_id'] or envelope['owner_id'])
    if not host['active']:
        return
    box = mailer.load(c, envelope['entity'])
    ctx = dict(entity=get_entity(envelope['entity']), box=box, subject=envelope['subject'], ref=envelope['ref'], actor=r['name'], detail='',
               url=portal_url(envelope))
    subject, body, html_body = mailer.compose('host', ctx)
    mailer.enqueue(c, envelope['entity'], 'host', [host['email']], subject, body, html_body, envelope_id=envelope['id'], recipient_id=r['id'])


def notify(c, envelope: dict, event: str, actor: str, detail: str = '', attach: bool = False) -> None:
    """Tell the sender and the company's compliance mailbox (as configured) about an envelope event."""
    box = mailer.load(c, envelope['entity'])
    if event not in box['notify'] or not mailer.ready(box):
        return
    owner = user_row(c, envelope['owner_id'])
    refs, attached = completion_attachments(c, envelope) if attach else ([], False)
    ctx = dict(entity=get_entity(envelope['entity']), box=box, subject=envelope['subject'], ref=envelope['ref'], actor=actor, detail=detail,
               url=portal_url(envelope), attached=attached)
    subject, body, html_body = mailer.compose('notify_' + event, ctx)
    to = [owner['email']] if owner['active'] else []
    mailer.enqueue(c, envelope['entity'], 'notify_' + event, to, subject, body, html_body, envelope_id=envelope['id'], bcc=[box['address']],
                   attachments=refs if attached else [])


def completion_attachments(c, envelope: dict) -> tuple[list[dict], bool]:
    if not envelope['settings'].get('attach_completed', True):
        return [], False
    rows = c.execute(select(documents.c.id, documents.c.name, func.length(documents.c.final_pdf)).where(documents.c.envelope_id == envelope['id'])
                     .order_by(documents.c.position)).all()
    size = sum(r[2] or 0 for r in rows) + len(envelope.get('certificate') or b'')
    if size > mailer.ATTACHMENT_LIMIT:
        return [], False
    return [{'kind': 'final', 'id': r[0], 'name': r[1]} for r in rows] + [{'kind': 'certificate', 'id': envelope['id']}], True


def readiness(envelope: dict, docs: list, rs: list[dict], fs: list[dict]) -> list[str]:
    problems = []
    if not envelope['subject'].strip():
        problems.append('Enter an email subject.')
    if not docs:
        problems.append('Add at least one document.')
    active = [r for r in rs if r['status'] not in INACTIVE]
    if not any(r['role'] != 'cc' for r in active):
        problems.append('Add at least one recipient who signs or views.')
    for r in active:
        who = r['name'] or r['role_name']
        if r['role'] == 'in_person':
            if not r['name']:
                problems.append(f'Enter the name of {who}, who signs in person.')
        elif not r['name'] or not r['email']:
            problems.append(f'Enter the name and email of {who}.')
        if r['role'] in SIGNING_ROLES and not any(f['recipient_id'] == r['id'] and f['kind'] == 'signature' for f in fs):
            problems.append(f'Add a signature field for {who}.')
    return list(dict.fromkeys(problems))


def send(c, actor: dict, envelope: dict, ip: str, ua: str) -> None:
    if envelope['status'] != 'draft':
        raise HTTPException(409, 'This envelope has already been sent.')
    docs = c.execute(select(documents.c.id).where(documents.c.envelope_id == envelope['id'])).all()
    rs = [dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope['id'])).mappings()]
    fs = [dict(f) for f in c.execute(select(fields).where(fields.c.envelope_id == envelope['id'])).mappings()]
    problems = readiness(envelope, docs, rs, fs)
    if problems:
        raise HTTPException(400, ' '.join(problems))
    try:
        mailer.transport(c, envelope['entity'])
    except mailer.MailboxNotReady as exc:
        raise HTTPException(409, str(exc)) from None
    t = now()
    days = envelope['settings'].get('expire_days') or 0
    expires = t + days * 86400 if days else None
    c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(status='sent', sent_at=t, expires_at=expires, updated=t, version=envelope['version'] + 1))
    envelope.update(status='sent', sent_at=t, expires_at=expires)
    record(c, envelope['id'], 'sent', actor['name'], ip=ip, ua=ua, detail={'recipients': len(rs), 'documents': len(docs)})
    advance(c, envelope)
    import clients
    clients.remember_contacts(c, envelope)
    db.log(c, actor, 'esign.sent', envelope['client_id'], {'envelope': envelope['ref'], 'subject': envelope['subject']})
    if not envelope.get('test'):
        marks.real_activity(c, actor, envelope['client_id'], 'a real envelope was sent')


def advance(c, envelope: dict) -> None:
    """Notify everyone whose turn has come; start completion when every signer has signed.

    People who only view never hold up completion of an envelope that has signers (they receive the completed documents
    like everyone else). With a signing order they still wait for their turn, and those after them wait for them. An
    envelope that only asks people to view completes when they have all viewed it.
    """
    rs = [dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope['id'])).mappings()]
    active = [r for r in rs if r['status'] not in INACTIVE and r['role'] != 'cc']
    deciders = [r for r in active if r['role'] in SIGNING_ROLES] or active
    settings = envelope.get('settings') or {}
    ordered = settings['ordered'] if 'ordered' in settings else len({r['routing_order'] for r in active}) > 1
    pending = [r for r in active if r['status'] not in DONE_STATUSES and (r in deciders or ordered)]
    if all(r['status'] in DONE_STATUSES for r in deciders):
        t = now()
        c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(status='completing', completion_next=t, updated=t))
        envelope['status'] = 'completing'
        mailer.wake.set()
        return
    turn = min(r['routing_order'] for r in pending)
    t = now()
    for r in sorted(rs, key=lambda x: x['routing_order']):
        if r['status'] == 'created' and r['routing_order'] <= turn:
            c.execute(update(recipients).where(recipients.c.id == r['id']).values(status='sent', sent_at=t))
            record(c, envelope['id'], 'routed', 'TFSC Agreements', recipient_id=r['id'], detail={'to': r['email'], 'role': r['role']})
            if r['role'] == 'in_person':
                host_email(c, envelope, r)
            else:
                # after a correction of the documents (corrections.py) each person's next email says what changed, and whether
                # their earlier signature no longer applies
                note = settings.get('correction') or {}
                if r['role'] != 'cc' and r['id'] in (note.get('to') or []):
                    recipient_email(c, envelope, dict(r, status='sent'), 'corrected', {'correction': note.get('text') or '', 'sign_again': r['id'] in (note.get('signed') or [])})
                else:
                    recipient_email(c, envelope, dict(r, status='sent'), 'copy' if r['role'] == 'cc' else 'invite')


# ------------------------------------------------------------------ sender actions on an envelope in progress
def void(c, actor: dict, envelope: dict, reason: str, ip: str, ua: str) -> None:
    if envelope['status'] != 'sent':
        raise HTTPException(409, 'Only an envelope that is waiting for signatures can be voided.')
    reason = clean(reason, 'Reason for voiding', 500, True)
    t = now()
    c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(status='voided', closed_at=t, close_reason=reason, updated=t, version=envelope['version'] + 1))
    record(c, envelope['id'], 'voided', actor['name'], ip=ip, ua=ua, detail={'reason': reason})
    _closing_emails(c, envelope, 'voided', reason, exclude=None)
    notify(c, dict(envelope, status='voided'), 'voided', actor['name'], f'Reason: {reason}')
    db.log(c, actor, 'esign.voided', envelope['client_id'], {'envelope': envelope['ref'], 'reason': reason})


def _closing_emails(c, envelope: dict, kind: str, reason: str, exclude: str | None) -> None:
    entity, box = get_entity(envelope['entity']), mailer.load(c, envelope['entity'])
    for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope['id'], recipients.c.status != 'created')).mappings():
        if r['id'] == exclude:
            continue
        subject, body, html_body = mailer.compose('voided' if kind == 'voided' else 'declined_info', dict(
            entity=entity, box=box, subject=envelope['subject'], recipient_name=r['name'] or r['email'], reason=reason if kind == 'voided' else '', sender_name=entity['display']))
        mailer.enqueue(c, envelope['entity'], kind, [r['email']], subject, body, html_body, envelope_id=envelope['id'], recipient_id=r['id'])


def resend(c, actor: dict, envelope: dict, recipient_id: str | None) -> int:
    if envelope['status'] != 'sent':
        raise HTTPException(409, 'Only an envelope that is waiting for signatures can be resent.')
    count = 0
    for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope['id'], recipients.c.status.in_(OPEN_STATUSES), recipients.c.role != 'cc')).mappings():
        if recipient_id and r['id'] != recipient_id:
            continue
        if r['role'] == 'in_person':
            host_email(c, envelope, dict(r))
        else:
            recipient_email(c, envelope, dict(r), 'invite')
        record(c, envelope['id'], 'resent', actor['name'], recipient_id=r['id'], detail={'to': r['email']})
        db.log(c, actor, 'esign.resent', envelope['client_id'], {'envelope': envelope['ref'], 'to': r['email']})
        count += 1
    if not count:
        raise HTTPException(400, 'Nobody is waiting to act on this envelope. Correct a recipient who could not be reached.')
    return count


def correct(c, actor: dict, envelope: dict, payload: dict, ip: str, ua: str) -> None:
    if envelope['status'] != 'sent':
        raise HTTPException(409, 'Only an envelope that is waiting for signatures can be corrected.')
    # The screen sends the version it loaded. If someone else changed the envelope since, saving would silently undo their
    # change (and could send the signing link to an address they had just corrected), so the person is asked to reload.
    if payload.get('version') is not None and str(payload['version']) != str(envelope['version']):
        raise HTTPException(409, 'Someone else changed this envelope while you had it open. Reload the envelope, check their change, then make yours.')
    if isinstance(payload.get('layout'), dict):
        return correct_layout(c, actor, envelope, payload['layout'], ip, ua)
    changed, log_changes = [], []
    current = {r['id']: dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope['id'])).mappings()}
    for item in payload.get('recipients', []) or []:
        r = current.get(item.get('id') if isinstance(item, dict) else None)
        if not r:
            raise ValueError('Unknown recipient.')
        if r['status'] in DONE_STATUSES + ('declined',):
            raise ValueError(f"{r['name']} has already finished and cannot be corrected.")
        values = {}
        if 'name' in item and clean(item['name'], 'Recipient name', 150, True) != r['name']:
            values['name'] = clean(item['name'], 'Recipient name', 150, True)
        if 'email' in item and mailer.valid_email(item['email']) != r['email']:
            values['email'] = mailer.valid_email(item['email'])
        if 'note' in item:
            values['note'] = clean(item['note'], 'Private message', 1000)
        if item.get('access_code') is not None:
            raw = str(item['access_code'])
            if raw and not 4 <= len(raw) <= 50:
                raise ValueError('An access code must have 4 to 50 characters.')
            values['access_code'] = sec.hasher.hash(raw) if raw else None
        if r['status'] == 'auth_failed' and item.get('unlock'):
            values.update(status='sent', auth_failures=0)
        if not values:
            continue
        logged = {'recipient': r['name'], 'fields': sorted(k for k in values if k not in ('auth_failures',))}
        if 'email' in values:
            logged.update(email_from=mask_email(r['email']), email_to=mask_email(values['email']))
        if 'name' in values:
            logged.update(name_to=values['name'])
        log_changes.append(logged)
        if 'email' in values or 'access_code' in values or 'status' in values:
            c.execute(delete(tokens).where(tokens.c.recipient_id == r['id']))
            c.execute(delete(sign_sessions).where(sign_sessions.c.recipient_id == r['id']))
            values.setdefault('auth_failures', 0)
        if 'email' in values:
            values.update(delivery='pending', delivery_error=None)
        c.execute(update(recipients).where(recipients.c.id == r['id']).values(**values))
        changed.append({'recipient': r['id'], 'fields': sorted(k for k in values if k not in ('auth_failures', 'delivery', 'delivery_error'))})
        r.update(values)
        if r['status'] in OPEN_STATUSES or (r['role'] == 'cc' and r['status'] == 'sent'):
            recipient_email(c, envelope, r, 'corrected')
    env_values = {}
    if payload.get('expire_days') is not None:
        days = settings_value({'expire_days': payload['expire_days']})['expire_days']
        env_values.update(expires_at=now() + days * 86400 if days else None, expiry_warned=False,
                          settings=dict(envelope['settings'], expire_days=days))
        changed.append({'expiration_days': days})
        log_changes.append({'expiration_days': days})
    if payload.get('settings'):
        settings = settings_value({k: v for k, v in payload['settings'].items() if k != 'expire_days'}, env_values.get('settings', envelope['settings']))
        env_values['settings'] = settings
        changed.append({'settings': True})
    if not changed:
        raise HTTPException(400, 'Nothing was changed.')
    c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(updated=now(), version=envelope['version'] + 1, **env_values))
    record(c, envelope['id'], 'corrected', actor['name'], ip=ip, ua=ua, detail={'changes': changed})
    db.log(c, actor, 'esign.corrected', envelope['client_id'], {'envelope': envelope['ref'], 'changes': log_changes or [{'settings': True}]})


def mask_email(address: str) -> str:
    """j***@clinic.test: enough to recognise an address in the Activity log without repeating it in full."""
    local, _, domain = (address or '').partition('@')
    return (local[:1] + '***@' + domain) if domain else (address or '')


LOCKED_STATUSES = DONE_STATUSES + INACTIVE + ('declined',)
KEEP_ON_CORRECT = ('status', 'sent_at', 'delivered_at', 'consent_at', 'signature_png', 'initials_png', 'signature_kind', 'delivery', 'delivery_error',
                   'reminders_sent', 'last_reminder_at', 'progress', 'auth_failures', 'routing_order', 'created',
                   'reminders_paused_until', 'reminder_anchor', 'reminder_final_notice_at')


def correct_layout(c, actor: dict, envelope: dict, layout: dict, ip: str, ua: str) -> None:
    """Change recipients and fields while the envelope is out: whoever has not finished can be changed, removed or added.

    Recipients who already signed (or were reassigned) and their fields stay exactly as they are.
    """
    items, field_items = layout.get('recipients'), layout.get('fields', [])
    if not isinstance(items, list) or not 1 <= len(items) <= 20 or not isinstance(field_items, list) or len(field_items) > 3000:
        raise ValueError('An envelope can have up to 20 recipients.')
    current = {r['id']: dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope['id'])).mappings()}
    locked = {rid for rid, r in current.items() if r['status'] in LOCKED_STATUSES}
    keys, rows, seen = {}, [], set()
    for i, item in enumerate(items):
        rid = item.get('id') if isinstance(item, dict) else None
        if rid in locked:
            keys[str(rid)] = rid
            seen.add(rid)
            continue
        row = recipient_row(c, envelope, item, i, current)
        old = current.get(row['id'])
        if old:
            seen.add(old['id'])
            if old['status'] != 'created':
                if row['role'] != old['role']:
                    raise ValueError(f"{old['name'] or old['email']} has already received the envelope, so their role cannot change. Remove them and add a new recipient.")
                row.update({k: old[k] for k in KEEP_ON_CORRECT})
        rows.append((row, old))
        keys[str(item.get('id') or '')] = row['id']
        if item.get('key'):
            keys[str(item['key'])] = row['id']
    if locked - seen:
        raise ValueError('Recipients who have already finished cannot be removed.')
    editable_keys = {k: v for k, v in keys.items() if v not in locked}
    submitted = [f for f in field_items if isinstance(f, dict) and keys.get(str(f.get('recipient') or f.get('recipient_id') or '')) not in locked]
    sizes = {d['id']: d['page_sizes'] for d in c.execute(select(documents.c.id, documents.c.page_sizes).where(documents.c.envelope_id == envelope['id'])).mappings()}
    field_rows = build_fields(envelope, submitted, editable_keys, {row['id']: row['role'] for row, _ in rows}, sizes)
    kept = [dict(f) for f in c.execute(select(fields).where(fields.c.envelope_id == envelope['id'], fields.c.recipient_id.in_(locked or {''}))).mappings()]
    final_people = [current[rid] for rid in locked] + [row for row, _ in rows]
    problems = readiness(envelope, [1], final_people, kept + field_rows)
    if problems:
        raise ValueError(' '.join(problems))
    removed = [r for rid, r in current.items() if rid not in seen]
    changes = {'added': [], 'removed': [], 'changed': []}
    c.execute(delete(fields).where(fields.c.envelope_id == envelope['id'], fields.c.recipient_id.notin_(locked or {''})))
    for r in removed:
        c.execute(delete(tokens).where(tokens.c.recipient_id == r['id']))
        c.execute(delete(sign_sessions).where(sign_sessions.c.recipient_id == r['id']))
        c.execute(delete(recipients).where(recipients.c.id == r['id']))
        record(c, envelope['id'], 'removed', actor['name'], ip=ip, ua=ua, detail={'name': r['name'], 'email': r['email'], 'role': r['role']})
        changes['removed'].append(r['email'] or r['name'])
        if r['status'] in OPEN_STATUSES and r['email'] and r['role'] != 'in_person':
            subject, body, html_body = mailer.compose('removed', dict(entity=get_entity(envelope['entity']), box=mailer.load(c, envelope['entity']),
                                                                     subject=envelope['subject'], recipient_name=r['name'] or r['email'],
                                                                     sender_name=get_entity(envelope['entity'])['display']))
            mailer.enqueue(c, envelope['entity'], 'removed', [r['email']], subject, body, html_body, envelope_id=envelope['id'])
    for row, old in rows:
        if not old:
            c.execute(recipients.insert().values(**row))
            changes['added'].append(row['email'] or row['name'])
            continue
        values = {k: row[k] for k in ('role_name', 'name', 'email', 'note', 'access_code', 'host_id', 'routing_order')}
        if values['email'] != old['email'] or values['access_code'] != old['access_code']:
            c.execute(delete(tokens).where(tokens.c.recipient_id == old['id']))
            c.execute(delete(sign_sessions).where(sign_sessions.c.recipient_id == old['id']))
            values.update(auth_failures=0, delivery='pending', delivery_error=None)
            if old['status'] == 'auth_failed':
                values['status'] = 'sent'
        c.execute(update(recipients).where(recipients.c.id == old['id']).values(**values))
        changes['changed'].append(row['email'] or row['name'])
    for row in field_rows:
        c.execute(fields.insert().values(**row))
    for _, old in rows:
        if old and old['status'] in OPEN_STATUSES + ('auth_failed',):
            fresh = dict(c.execute(select(recipients).where(recipients.c.id == old['id'])).mappings().one())
            if fresh['role'] == 'in_person':
                host_email(c, envelope, fresh)
            elif fresh['role'] != 'cc':
                recipient_email(c, envelope, fresh, 'corrected')
    c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(updated=now(), version=envelope['version'] + 1))
    record(c, envelope['id'], 'corrected', actor['name'], ip=ip, ua=ua, detail={'layout': True, 'added': changes['added'], 'removed': changes['removed'],
                                                                               'recipients_changed': changes['changed'], 'fields': len(field_rows)})
    advance(c, envelope)
    db.log(c, actor, 'esign.corrected', envelope['client_id'], {'envelope': envelope['ref'], 'added': len(changes['added']), 'removed': len(changes['removed'])})


def delete_draft(c, envelope: dict) -> None:
    if envelope['status'] not in ('draft', 'template'):
        raise HTTPException(409, 'Only drafts and templates can be deleted. Void an envelope that was sent.')
    rid = [r[0] for r in c.execute(select(recipients.c.id).where(recipients.c.envelope_id == envelope['id']))]
    c.execute(delete(document_facts).where(document_facts.c.document_id.in_(select(documents.c.id).where(documents.c.envelope_id == envelope['id']))))
    for statement in (delete(fields).where(fields.c.envelope_id == envelope['id']), delete(tokens).where(tokens.c.recipient_id.in_(rid)),
                      delete(sign_sessions).where(sign_sessions.c.recipient_id.in_(rid)), delete(recipients).where(recipients.c.envelope_id == envelope['id']),
                      delete(documents).where(documents.c.envelope_id == envelope['id']), delete(events).where(events.c.envelope_id == envelope['id']),
                      delete(outbox).where(outbox.c.envelope_id == envelope['id']), delete(envelopes).where(envelopes.c.id == envelope['id'])):
        c.execute(statement)


def copy(c, actor: dict, source: dict, *, as_template: str | None = None, client_id=None, keep_people=False) -> dict:
    """New draft (or template) with the same documents, recipients and field layout, without any signing data."""
    sec.ensure_company(actor, source['entity'])
    t = now()
    target = dict(id=db.uid(), ref=new_ref(c, source['entity']), owner_id=actor['id'], entity=source['entity'], client_id=client_id if client_id is not None else (None if as_template else source['client_id']),
                  contract_id=None if as_template else source['contract_id'], subject=source['subject'], message=source['message'],
                  status='template' if as_template else 'draft', template_name=as_template, settings=settings_value(None, {k: source['settings'][k] for k in source['settings']}),
                  version=1, created=t, updated=t, expiry_warned=False, completion_attempts=0,
                  test=False if as_template or source['status'] == 'template' else bool(source.get('test')))  # templates are never tests
    c.execute(envelopes.insert().values(**target))
    doc_map, rcpt_map = {}, {}
    for d in c.execute(select(documents).where(documents.c.envelope_id == source['id'], documents.c.source != 'attachment').order_by(documents.c.position)).mappings():
        new = dict(d, id=db.uid(), envelope_id=target['id'], source='template' if as_template else d['source'], final_pdf=None, final_sha256=None, created=t,
                   recipient_id=None)
        c.execute(documents.insert().values(**new))
        doc_map[d['id']] = new['id']
        known = c.execute(select(document_facts).where(document_facts.c.document_id == d['id'])).mappings().first()
        if known:
            c.execute(document_facts.insert().values(**dict(known, document_id=new['id'], created=t)))
    for r in c.execute(select(recipients).where(recipients.c.envelope_id == source['id'], recipients.c.status.notin_(INACTIVE))).mappings():
        # A template keeps each recipient's role, order and fields, not the person: the next client must never be pre-filled
        # with the previous client's signer (unless the person saving it asks to keep the people, e.g. an internal approver).
        person = not as_template or source['status'] == 'template' or keep_people is True or (isinstance(keep_people, list) and r['id'] in keep_people)
        new = dict(id=db.uid(), envelope_id=target['id'], role=r['role'], role_name=r['role_name'], routing_order=r['routing_order'], name=r['name'] if person else '',
                   email=r['email'] if person else '', access_code=None, note=r['note'] if person else '', status='created', auth_failures=0, delivery='pending', reminders_sent=0, created=t,
                   host_id=r['host_id'] if r['role'] == 'in_person' else None)
        if new['host_id']:
            try:
                new['host_id'] = host_for(c, target, actor['id'] if r['host_id'] == source['owner_id'] else r['host_id'])
            except ValueError:
                new['host_id'] = actor['id']
        c.execute(recipients.insert().values(**new))
        rcpt_map[r['id']] = new['id']
    source_fields = [dict(f) for f in c.execute(select(fields).where(fields.c.envelope_id == source['id'])).mappings() if f['recipient_id'] in rcpt_map
                     and f['document_id'] in doc_map]
    field_map = {f['id']: db.uid() for f in source_fields}
    for f in source_fields:
        options = dict(f['options'] or {})
        if options.get('condition'):
            options['condition'] = dict(options['condition'], field=field_map.get(options['condition']['field'], ''))
        c.execute(fields.insert().values(**dict(f, id=field_map[f['id']], envelope_id=target['id'], document_id=doc_map[f['document_id']],
                                                recipient_id=rcpt_map[f['recipient_id']], value=None, filled_at=None, options=options)))
    record(c, target['id'], 'created', actor['name'], detail={'copied_from': source['ref'], 'template': bool(as_template)})
    return target


# ------------------------------------------------------------------ signing (recipient side)
def ersd(entity: dict, address: str) -> str:
    contact = address or 'the sender'
    return (f"ELECTRONIC RECORD AND SIGNATURE DISCLOSURE\n\n"
            f"From time to time, {entity['name']} (\"we\", \"us\") may be required by law to provide you with certain written notices or disclosures. "
            f"This disclosure describes the terms for receiving such notices, disclosures and documents electronically through TFSC Agreements, and for "
            f"signing documents electronically.\n\n"
            f"Paper copies. You may request a paper copy of any document we provide to you electronically, free of charge, by emailing {contact}. "
            f"You may also download and print the documents while you review them and after everyone has signed.\n\n"
            f"Withdrawing your consent. You may withdraw your consent to receive documents electronically at any time by choosing \"Decline to sign\" "
            f"on the signing page or by emailing {contact}. Withdrawing consent does not affect the validity of documents you signed electronically "
            f"before you withdrew it. If you withdraw consent, completing the transaction may take longer because paper documents must be exchanged.\n\n"
            f"Scope. Your consent applies to the notices, disclosures, authorizations, acknowledgements and documents provided to you through TFSC "
            f"Agreements for the transaction described in the email you received.\n\n"
            f"Updating your contact information. To change the email address at which you receive documents, email {contact}.\n\n"
            f"Hardware and software. You need a current version of a web browser (Chrome, Edge, Firefox or Safari) with JavaScript enabled, an email "
            f"account, and the ability to open, save or print PDF files.\n\n"
            f"Your consent. By checking the box, you confirm that you can access and read this disclosure, that you can print it or save it for your "
            f"records, and that you agree to receive notices, disclosures and documents electronically and to sign them electronically, with the same "
            f"effect as a handwritten signature.")


def _cookie_path(recipient_id: str) -> str:
    return f'/sign/r/{recipient_id}/'


def open_link(token: str, request: Request):
    ip = request.client.host if request.client else ''
    ua = request.headers.get('user-agent', '')[:300]
    with write_tx() as c:
        if not sec.rate_limit(c, 'sign-link:' + ip, LINKS_PER_ADDRESS):
            return _message_page('Too many attempts', 'Please wait a few minutes and open the link from your email again.', 429)
        row = c.execute(select(tokens).where(tokens.c.id == digest(token))).mappings().first() if re.fullmatch(r'[A-Za-z0-9_-]{30,60}', token or '') else None
        if not row or (row['expires'] and row['expires'] < now()):
            return _message_page('This link is not valid', 'The link may have been replaced by a newer email, or the sender corrected your details. '
                                 'Open the most recent email you received, or contact the sender.', 404)
        if row['via'] in ('portal', 'in_person'):
            c.execute(delete(tokens).where(tokens.c.id == row['id']))
        r = dict(c.execute(select(recipients).where(recipients.c.id == row['recipient_id'])).mappings().one())
        envelope = dict(c.execute(select(envelopes).where(envelopes.c.id == r['envelope_id'])).mappings().one())
        if (envelope['settings'] or {}).get('links_off'):
            return _message_page('This link is no longer active', f"The sender turned off links to these documents. Contact {mailer.load(c, envelope['entity'])['address'] or 'the sender'} for a copy.", 410)
        key = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        c.execute(delete(sign_sessions).where(sign_sessions.c.expires < now()))
        c.execute(sign_sessions.insert().values(id=digest(key), csrf=csrf, recipient_id=r['id'], verified=not r['access_code'] or row['via'] in ('portal', 'in_person'),
                                                via=row['via'], expires=now() + SIGNER_IDLE, created=now()))
        if row['via'] == 'portal':
            record(c, envelope['id'], 'portal_session', r['name'], recipient_id=r['id'], ip=ip, ua=ua)
        elif row['via'] == 'in_person':
            host = user_row(c, r['host_id'] or envelope['owner_id'])
            record(c, envelope['id'], 'host_session', host['name'], recipient_id=r['id'], ip=ip, ua=ua, detail={'host': host['email'], 'signer': r['name']})
    response = RedirectResponse(_cookie_path(r['id']), status_code=303)
    response.set_cookie('tfsc_sign', key, max_age=SESSION_SECONDS, path=_cookie_path(r['id']), httponly=True, secure=not db.LOCAL, samesite='lax')
    return response


def _message_page(title: str, body: str, status: int = 200):
    import html as h
    page = static_assets.page('sign.html').replace('__CSRF__', '').replace('__MESSAGE_TITLE__', h.escape(title)).replace('__MESSAGE_BODY__', h.escape(body))
    return HTMLResponse(page, status_code=status)


def signer_session(c, request: Request, recipient_id: str, write: bool = False, need_verified: bool = True):
    key = request.cookies.get('tfsc_sign', '')
    row = c.execute(select(sign_sessions).where(sign_sessions.c.id == digest(key), sign_sessions.c.recipient_id == recipient_id,
                                                sign_sessions.c.expires > now())).mappings().first() if key else None
    if not row:
        raise HTTPException(401, 'Your signing session has ended. Open the link from your email again.')
    started = row.get('created')
    if started and row['expires'] - now() < SIGNER_IDLE - 60 and now() < started + SESSION_SECONDS:
        request.state.touch_session = ('signer', row['id'], min(now() + SIGNER_IDLE, started + SESSION_SECONDS))
    if write and not secrets.compare_digest(request.headers.get('x-csrf-token', ''), row['csrf']):
        raise HTTPException(403, 'Reload the page and try again.')
    r = dict(c.execute(select(recipients).where(recipients.c.id == recipient_id)).mappings().one())
    envelope = lock(c, r['envelope_id']) if write else dict(c.execute(select(envelopes).where(envelopes.c.id == r['envelope_id'])).mappings().one())
    if need_verified and not row['verified']:
        raise HTTPException(403, 'Enter the access code first.')
    return dict(row), r, envelope


def _actor_info(request: Request) -> tuple[str, str]:
    return (request.client.host if request.client else ''), request.headers.get('user-agent', '')[:300]


def _brand_logo(entity: dict) -> str:
    """The logo a signer can load. Logos shipped with the application are public assets; a logo uploaded in the app (a new
    company, or a new logo for a built-in one) stays behind the sign-in, so it is embedded as a data URL (signers have no account)."""
    if (entity.get('logo_url') or '').startswith('/assets/'):
        return entity['logo_url']
    from pathlib import Path
    try:
        path = Path(entity['logo_path']) if entity.get('logo_path') else None
        if path and path.is_file() and path.stat().st_size <= 600_000:
            kind = 'jpeg' if path.suffix.lower() in ('.jpg', '.jpeg') else 'png'
            return f'data:image/{kind};base64,' + base64.b64encode(path.read_bytes()).decode()
    except Exception:  # noqa: BLE001  (a missing or unreadable logo never blocks signing)
        pass
    return ''


def signer_state(c, session: dict, r: dict, envelope: dict, request: Request) -> dict:
    entity = get_entity(envelope['entity'])
    box = mailer.load(c, envelope['entity'])
    owner = user_row(c, envelope['owner_id'])
    docs = [dict(d) for d in c.execute(select(documents.c.id, documents.c.name, documents.c.pages, documents.c.page_sizes, documents.c.source)
                                       .where(documents.c.envelope_id == envelope['id']).order_by(documents.c.position)).mappings()]
    status = envelope['status']
    in_person = session['via'] == 'in_person'
    can_act = status == 'sent' and r['status'] in OPEN_STATUSES and r['role'] != 'cc' and (r['role'] != 'in_person' or in_person)
    out = dict(subject=envelope['subject'], message=envelope['message'], ref=envelope['ref'], envelope_status=status, sender=get_entity(envelope['entity'])['display'],
               sender_email=box['address'] or owner['email'], company=entity['name'], company_short=entity['short'],
               brand=dict(logo=_brand_logo(entity), color=entity['color'], accent=entity['accent'], dark=entity.get('dark') or entity['color']),
               signature_ref=signature_id(envelope, r)[:16].upper(), fit=esign_pdf.fit_constants(),
               recipient=dict(name=r['name'], email=r['email'], role=r['role'], status=r['status'], note=r['note']),
               verified=bool(session['verified']), consent=bool(r['consent_at']), ersd=ersd(entity, box['address']), can_act=can_act,
               adopted=dict(signature=_data_url(r['signature_png']), initials=_data_url(r['initials_png'])), csrf=session['csrf'],
               timezone=entity['timezone'], expires_at=envelope['expires_at'], role_label=ROLE_LABELS[r['role']],
               allow_reassign=can_act and envelope['settings'].get('allow_reassign', True) and r['role'] in ('signer', 'viewer') and session['via'] == 'email',
               progress=(r['progress'] or {}).get('values', {}) if can_act else {}, in_person=in_person,
               host=user_row(c, r['host_id'] or envelope['owner_id'])['name'] if r['role'] == 'in_person' else '',
               company_display=entity['display'], company_address=entity['address'], portal=companies.public_workspace(c), test=bool(envelope.get('test')))
    if r['status'] == 'reassigned' and r['reassigned_to']:
        other = c.execute(select(recipients.c.name, recipients.c.email).where(recipients.c.id == r['reassigned_to'])).first()
        out['reassigned_to'] = f'{other[0]} ({other[1]})' if other else ''
    if not session['verified']:
        return out
    out['documents'] = docs
    if r['consent_at'] or r['role'] == 'cc' or not can_act:
        mine = [dict(f) for f in c.execute(select(fields).where(fields.c.recipient_id == r['id'])).mappings()]
        out['fields'] = [{k: f[k] for k in ('id', 'document_id', 'page', 'kind', 'x', 'y', 'w', 'h', 'required', 'label', 'options', 'value')} for f in mine]
        others = c.execute(select(fields.c.document_id, fields.c.page, fields.c.x, fields.c.y, fields.c.w, fields.c.h, fields.c.kind, recipients.c.name, recipients.c.status)
                           .join(recipients, recipients.c.id == fields.c.recipient_id).where(fields.c.envelope_id == envelope['id'], fields.c.recipient_id != r['id'],
                                                                                             fields.c.kind != 'note')).mappings()
        out['others'] = [dict(o, done=o['status'] in DONE_STATUSES) for o in others]
        names = {d['id']: d['name'] for d in docs}
        for f in out['fields']:
            if f['kind'] == 'attachment' and f['value']:
                f['attachment_name'] = names.get(f['value'], '')
    out['completed'] = status == 'completed'
    return out


def _data_url(png) -> str:
    return 'data:image/png;base64,' + base64.b64encode(bytes(png)).decode() if png else ''


def mark_delivered(c, r: dict, envelope: dict, request: Request) -> None:
    if r['status'] == 'sent' and envelope['status'] == 'sent':
        ip, ua = _actor_info(request)
        c.execute(update(recipients).where(recipients.c.id == r['id'], recipients.c.status == 'sent').values(status='delivered', delivered_at=now()))
        record(c, envelope['id'], 'delivered', r['name'], recipient_id=r['id'], ip=ip, ua=ua)
        if r['role'] != 'cc':
            notify(c, envelope, 'viewed', f"{r['name']} ({r['email']})")


def verify_code(c, session: dict, r: dict, envelope: dict, code: str, request: Request) -> HTTPException | None:
    """Check the access code. A failure is returned (not raised) so that the attempt is committed before reporting it."""
    ip, ua = _actor_info(request)
    locked = HTTPException(423, 'Access is locked after too many wrong access codes. Contact the sender to unlock it.')
    if r['status'] == 'auth_failed':
        return locked
    if sec.rate_blocked(c, 'sign-code-ip:' + ip, 300):
        return HTTPException(429, 'Too many attempts. Try again later.')
    if r['access_code'] and sec.verify(r['access_code'], str(code or '')[:60]):
        c.execute(update(sign_sessions).where(sign_sessions.c.id == session['id']).values(verified=True))
        c.execute(update(recipients).where(recipients.c.id == r['id']).values(auth_failures=0))
        record(c, envelope['id'], 'auth_passed', r['name'], recipient_id=r['id'], ip=ip, ua=ua)
        return None
    failures = r['auth_failures'] + 1
    sec.rate_limit(c, 'sign-code-ip:' + ip, 300)
    record(c, envelope['id'], 'auth_failed', r['name'], recipient_id=r['id'], ip=ip, ua=ua, detail={'attempt': failures})
    if failures >= 5:
        c.execute(update(recipients).where(recipients.c.id == r['id']).values(auth_failures=failures, status='auth_failed'))
        record(c, envelope['id'], 'locked', 'TFSC Agreements', recipient_id=r['id'], ip=ip, ua=ua)
        notify(c, envelope, 'auth_failed', f"{r['name']} ({r['email']})", 'Correct the envelope to unlock access or give the recipient the right code.')
        return locked
    c.execute(update(recipients).where(recipients.c.id == r['id']).values(auth_failures=failures))
    return HTTPException(403, f'That access code is not correct. {5 - failures} attempt{"s" if 5 - failures != 1 else ""} left.')


def _active(r: dict, envelope: dict) -> None:
    if envelope['status'] in ('voided', 'declined', 'expired'):
        raise HTTPException(409, f"This envelope was {envelope['status']}. No action is needed.")
    if envelope['status'] != 'sent' or envelope['expires_at'] and envelope['expires_at'] < now():
        raise HTTPException(409, 'This envelope is no longer waiting for signatures.')
    if r['status'] not in OPEN_STATUSES:
        raise HTTPException(409, 'You have already completed your part.' if r['status'] in DONE_STATUSES else 'This document is not waiting for you.')


def consent(c, session: dict, r: dict, envelope: dict, request: Request) -> None:
    _active(r, envelope)
    if not r['consent_at']:
        ip, ua = _actor_info(request)
        c.execute(update(recipients).where(recipients.c.id == r['id']).values(consent_at=now()))
        record(c, envelope['id'], 'consent', r['name'], recipient_id=r['id'], ip=ip, ua=ua)


def clean_image(value: str, label: str) -> bytes:
    """Decode and re-encode a signature image (PNG), dropping metadata and anything that is not pixels."""
    from PIL import Image as PILImage
    try:
        raw = base64.b64decode(str(value).split(',', 1)[-1], validate=True)
    except (ValueError, TypeError):
        raise ValueError(f'The {label} image could not be read.') from None
    if not 50 <= len(raw) <= 1_500_000:
        raise ValueError(f'The {label} image is too large or empty.')
    try:
        with PILImage.open(io.BytesIO(raw)) as image:
            if image.format not in ('PNG', 'JPEG') or image.width > 3000 or image.height > 1500:
                raise ValueError(f'Use a PNG or JPEG {label} image of at most 3000 x 1500 pixels.')
        # Paper made transparent and trimmed to the ink, so the stamp sizes the mark itself, not the margins around it.
        try:
            cleaned = companies.clean_signature(raw)
        except ValueError:
            raise ValueError(f'The {label} is empty.') from None
        with PILImage.open(io.BytesIO(cleaned)) as image:
            image.thumbnail((900, 300))
            out = io.BytesIO()
            image.save(out, format='PNG', optimize=True)
            return out.getvalue()
    except ValueError:
        raise
    except Exception:  # noqa: BLE001  (Pillow raises many kinds of errors for broken images)
        raise ValueError(f'The {label} image could not be read.') from None


def adopt(c, session: dict, r: dict, envelope: dict, payload: dict, request: Request) -> None:
    _active(r, envelope)
    if not r['consent_at']:
        raise HTTPException(403, 'Agree to use electronic records and signatures first.')
    kind = payload.get('kind')
    if kind not in ('typed', 'drawn', 'uploaded'):
        raise ValueError('Choose how to create your signature.')
    values = {'signature_png': clean_image(payload.get('signature', ''), 'signature'), 'signature_kind': kind}
    if payload.get('initials'):
        values['initials_png'] = clean_image(payload['initials'], 'initials')
    c.execute(update(recipients).where(recipients.c.id == r['id']).values(**values))
    ip, ua = _actor_info(request)
    record(c, envelope['id'], 'adopted', r['name'], recipient_id=r['id'], ip=ip, ua=ua,
           detail={'kind': kind, 'signature_sha256': hashlib.sha256(values['signature_png']).hexdigest()})


def date_signed(envelope: dict, at: float) -> str:
    return dt.datetime.fromtimestamp(at, zoneinfo.ZoneInfo(get_entity(envelope['entity'])['timezone'])).strftime('%m/%d/%Y')


HONORIFICS = {'dr', 'mr', 'mrs', 'ms', 'miss', 'mx', 'prof'}
CREDENTIALS = {'md', 'do', 'phd', 'np', 'pa', 'pa-c', 'dds', 'dmd', 'dpm', 'dc', 'od', 'rn', 'lcsw', 'psyd', 'jr', 'sr', 'ii', 'iii', 'iv', 'esq', 'cpa', 'mba'}


def split_name(name: str) -> tuple[str, str]:
    """First and last name for the First name / Last name fields and greetings: "Dr. Rebecca Moore, MD" -> ("Rebecca", "Moore")."""
    parts = (name or '').replace(',', ' ').split()
    key = lambda w: w.strip('.').lower()
    while len(parts) > 1 and key(parts[0]) in HONORIFICS:
        parts = parts[1:]
    while len(parts) > 1 and key(parts[-1]) in CREDENTIALS:
        parts = parts[:-1]
    return (parts[0] if parts else ''), (parts[-1] if len(parts) > 1 else '')


def _signing(session: dict, r: dict, envelope: dict) -> None:
    _active(r, envelope)
    if r['role'] not in SIGNING_ROLES:
        raise HTTPException(400, 'Only signers finish by signing.')
    if r['role'] == 'in_person' and session['via'] != 'in_person':
        raise HTTPException(403, 'This signer signs in person, on a device their host opens for them.')
    if not r['consent_at']:
        raise HTTPException(403, 'Agree to use electronic records and signatures first.')


def finish(c, session: dict, r: dict, envelope: dict, values: dict, request: Request) -> None:
    _signing(session, r, envelope)
    if not isinstance(values, dict):
        raise ValueError('Invalid field values.')
    t = now()
    mine = [dict(f) for f in c.execute(select(fields).where(fields.c.recipient_id == r['id'])).mappings()]
    entered = {}
    for f in mine:
        options = f['options'] or {}
        entered[f['id']] = options.get('prefill') if options.get('readonly') else values.get(f['id'])
    shown = visibility(mine, entered)
    first, last = split_name(r['name'])
    updates, groups, problems, missing = {}, {}, [], 0
    for f in mine:
        kind, raw, options = f['kind'], entered[f['id']], f['options'] or {}
        label = f['label'] or options.get('tooltip') or kind.replace('_', ' ').capitalize()
        if not shown[f['id']] or kind == 'note':
            updates[f['id']] = None
            continue
        if kind == 'radio':
            groups.setdefault(options.get('group'), []).append(f)
            continue
        if kind == 'signature':
            value = 'signed' if raw and r['signature_png'] else None
        elif kind == 'initials':
            value = 'initialed' if raw and r['initials_png'] else None
        elif kind == 'date_signed':
            value = date_signed(envelope, t)
        elif kind in ('name', 'first_name', 'last_name', 'email'):
            value = {'name': r['name'], 'first_name': first, 'last_name': last, 'email': r['email']}[kind] or None
        elif kind == 'checkbox':
            value = 'true' if raw is True or raw == 'true' else 'false'
            if f['required'] and value != 'true':
                value = None
        elif kind == 'dropdown':
            value = raw if raw in options.get('choices', []) else None
        elif kind == 'attachment':
            value = None
            if isinstance(raw, str) and raw and raw == f['value'] and c.execute(select(documents.c.id).where(
                    documents.c.id == raw, documents.c.envelope_id == envelope['id'], documents.c.source == 'attachment', documents.c.recipient_id == r['id'])).first():
                value = raw
        else:
            value = clean(raw, label, 4000) or None
            reason = check_text(value, options, label) if value else None
            if reason:
                problems.append(reason)
                continue
        if value is None and (f['required'] or kind in ('signature', 'initials') and raw):
            missing += 1
            continue
        updates[f['id']] = value
    for members in groups.values():
        selected = [m for m in members if entered.get(m['id']) in (True, 'true')]
        if len(selected) > 1:
            problems.append('Choose only one option in each group of radio buttons.')
        if not selected and any(m['required'] for m in members):
            missing += 1
        for m in members:
            updates[m['id']] = 'true' if selected and m['id'] == selected[0]['id'] else 'false'
    if problems:
        raise HTTPException(400, problems[0])
    if missing:
        raise HTTPException(400, f"Complete the {missing} required field{'s' if missing != 1 else ''} before finishing.")
    for fid, value in updates.items():
        c.execute(update(fields).where(fields.c.id == fid).values(value=value, filled_at=t if value is not None else None))
    kept = [v for f in mine if f['kind'] == 'attachment' and (v := updates.get(f['id']))]
    c.execute(delete(documents).where(documents.c.envelope_id == envelope['id'], documents.c.source == 'attachment', documents.c.recipient_id == r['id'],
                                      documents.c.id.notin_(kept or [''])))
    ip, ua = _actor_info(request)
    if session['via'] == 'in_person':
        method = 'In person, hosted'
    else:
        method = 'TFSC Agreements account' if session['via'] == 'portal' else 'Email link' + (' and access code' if r['access_code'] else '')
    c.execute(update(recipients).where(recipients.c.id == r['id']).values(status='signed', signed_at=t, ip=ip, user_agent=ua, auth_method=method, progress=None))
    record(c, envelope['id'], 'signed', r['name'], recipient_id=r['id'], ip=ip, ua=ua, at=t,
           detail={'fields': len(mine), 'signature_sha256': hashlib.sha256(r['signature_png'] or b'').hexdigest() if r['signature_png'] else '',
                   **({'hosted_by': user_row(c, r['host_id'] or envelope['owner_id'])['email']} if session['via'] == 'in_person' else {})})
    notify(c, envelope, 'signed', f"{r['name']} ({r['email']})" if r['email'] else r['name'])
    advance(c, envelope)


def save_progress(c, session: dict, r: dict, envelope: dict, values: dict, request: Request) -> None:
    """Finish later: keep what the signer entered so far; the link in their email brings it back."""
    _signing(session, r, envelope)
    if not isinstance(values, dict) or len(values) > 3000:
        raise ValueError('Invalid field values.')
    mine = {f[0] for f in c.execute(select(fields.c.id).where(fields.c.recipient_id == r['id']))}
    kept = {k: v for k, v in values.items() if k in mine and (isinstance(v, bool) or isinstance(v, str) and len(v) <= 4000)}
    c.execute(update(recipients).where(recipients.c.id == r['id']).values(progress={'values': kept, 'saved_at': now()}))
    ip, ua = _actor_info(request)
    record(c, envelope['id'], 'saved', r['name'], recipient_id=r['id'], ip=ip, ua=ua, detail={'fields': len(kept)})


def reassign(c, session: dict, r: dict, envelope: dict, payload: dict, request: Request) -> None:
    """Assign to someone else: the recipient hands their part (and their fields) to another person, who gets their own email."""
    _active(r, envelope)
    if not envelope['settings'].get('allow_reassign', True):
        raise HTTPException(403, 'The sender does not allow these documents to be assigned to someone else.')
    if r['role'] not in ('signer', 'viewer') or session['via'] != 'email':
        raise HTTPException(400, 'Only a recipient who received the documents by email can assign them to someone else.')
    if not isinstance(payload, dict):
        raise ValueError('Invalid request.')
    name = clean(payload.get('name'), 'Name', 150, True)
    address = mailer.valid_email(payload.get('email'))
    reason = clean(payload.get('reason'), 'Reason', 500, True)
    if address.casefold() == (r['email'] or '').casefold():
        raise ValueError('Enter the email address of the person who should take over.')
    t = now()
    note = f"{r['name']} assigned these documents to you. Their message: {reason}" + (f"\n\n{r['note']}" if r['note'] else '')
    new = dict(id=db.uid(), envelope_id=envelope['id'], role=r['role'], role_name=r['role_name'], routing_order=r['routing_order'], name=name, email=address,
               access_code=None, note=note[:1000], status='created', auth_failures=0, delivery='pending', reminders_sent=0, created=t)
    c.execute(recipients.insert().values(**new))
    c.execute(update(recipients).where(recipients.c.id == r['id']).values(status='reassigned', reassigned_to=new['id'], progress=None))
    c.execute(update(fields).where(fields.c.recipient_id == r['id']).values(recipient_id=new['id'], value=None, filled_at=None))
    c.execute(delete(documents).where(documents.c.envelope_id == envelope['id'], documents.c.source == 'attachment', documents.c.recipient_id == r['id']))
    ip, ua = _actor_info(request)
    record(c, envelope['id'], 'reassigned', r['name'], recipient_id=r['id'], ip=ip, ua=ua, detail={'to': address, 'name': name, 'reason': reason})
    code_note = ' The access code did not move to the new person: use Correct to set one for them if you want one.' if r['access_code'] else ''
    notify(c, envelope, 'reassigned', f"{r['name']} ({r['email']})", f'Assigned to {name} ({address}). Reason: {reason}.{code_note}')
    db.log(c, None, 'esign.reassigned', envelope['client_id'], {'envelope': envelope['ref'], 'from': r['email'], 'to': address}, who=f"{r['name']} (signer)")
    advance(c, envelope)


ATTACHMENT_LIMIT = 10_000_000


def scan_upload(raw: bytes) -> str:
    """Virus-scan an uploaded file (when a scanner is configured). Infected files and an unreachable scanner are refused."""
    try:
        verdict = mailer.scan(raw)
    except (OSError, RuntimeError):
        raise HTTPException(503, 'The virus scanner is not reachable right now. Try again in a minute.') from None
    if verdict == 'infected':
        raise HTTPException(400, 'The file was blocked by the virus scanner.')
    return verdict


def prepare_attachment(payload: dict) -> dict:
    """Decode, convert and virus-scan a signer's attachment before any database lock is taken."""
    if not isinstance(payload, dict):
        raise ValueError('Invalid request.')
    try:
        raw = base64.b64decode(str(payload.get('data', '')), validate=True)
    except (ValueError, TypeError):
        raise ValueError('The file could not be read.') from None
    if not 100 <= len(raw) <= ATTACHMENT_LIMIT:
        raise ValueError('Attach a file smaller than 10 MB.')
    name = re.sub(r'[^\w .()&,-]', '_', clean(payload.get('name'), 'File name', 150, True))
    if esign_pdf.kind_of(name, raw) == 'office':
        raise ValueError('Attach a PDF or a photo (PNG or JPEG).')
    verdict = scan_upload(raw)
    pdf, pdf_name = esign_pdf.to_pdf(name, raw)
    return {'field_id': str(payload.get('field_id', '')), 'name': pdf_name, 'pdf': pdf, 'scan': verdict, 'original': name}


def attach(c, session: dict, r: dict, envelope: dict, upload: dict, request: Request) -> None:
    _signing(session, r, envelope)
    f = c.execute(select(fields).where(fields.c.id == upload['field_id'], fields.c.recipient_id == r['id'], fields.c.kind == 'attachment')).mappings().first()
    if not f:
        raise HTTPException(404, 'Attachment field not found.')
    if f['value']:
        c.execute(delete(documents).where(documents.c.id == f['value'], documents.c.source == 'attachment', documents.c.recipient_id == r['id']))
    label = (f['label'] or 'Attachment').strip()
    doc = add_document(c, envelope, f"{label} - {r['name']} - {upload['name']}"[:200], upload['pdf'], 'attachment', recipient_id=r['id'])
    c.execute(update(fields).where(fields.c.id == f['id']).values(value=doc['id']))
    ip, ua = _actor_info(request)
    record(c, envelope['id'], 'attachment', r['name'], recipient_id=r['id'], ip=ip, ua=ua,
           detail={'name': upload['original'], 'sha256': doc['sha256'], 'scan': upload['scan']})


def acknowledge(c, session: dict, r: dict, envelope: dict, request: Request) -> None:
    _active(r, envelope)
    if r['role'] != 'viewer':
        raise HTTPException(400, 'Only recipients who need to view can acknowledge.')
    if not r['consent_at']:
        raise HTTPException(403, 'Agree to use electronic records first.')
    ip, ua = _actor_info(request)
    c.execute(update(recipients).where(recipients.c.id == r['id']).values(status='completed', signed_at=now(), ip=ip, user_agent=ua, auth_method='Email link'))
    record(c, envelope['id'], 'reviewed', r['name'], recipient_id=r['id'], ip=ip, ua=ua)
    advance(c, envelope)


def decline(c, session: dict, r: dict, envelope: dict, reason: str, request: Request) -> None:
    _active(r, envelope)
    if r['role'] == 'cc':
        raise HTTPException(400, 'You received a copy; there is nothing to decline.')
    reason = clean(reason, 'Reason for declining', 1000, True)
    ip, ua = _actor_info(request)
    t = now()
    c.execute(update(recipients).where(recipients.c.id == r['id']).values(status='declined', declined_at=t, decline_reason=reason, ip=ip, user_agent=ua))
    c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(status='declined', closed_at=t, close_reason=reason, updated=t, version=envelope['version'] + 1))
    record(c, envelope['id'], 'declined', r['name'], recipient_id=r['id'], ip=ip, ua=ua, detail={'reason': reason})
    _closing_emails(c, envelope, 'declined', reason, exclude=r['id'])
    notify(c, dict(envelope, status='declined'), 'declined', f"{r['name']} ({r['email']})", f'Reason: {reason}')
    db.log(c, None, 'esign.declined', envelope['client_id'], {'envelope': envelope['ref'], 'by': r['email']}, who=f"{r['name']} (signer)")


# ------------------------------------------------------------------ completion (worker)
COMPLETE_BATCH = int(os.getenv('TFSC_COMPLETE_BATCH', '10'))
COMPLETE_LEASE = 180            # seconds one worker may hold an envelope; another takes over after that (a crash, a restart)
COMPLETE_ALERT = 5              # failed tries after which the envelope is reported as needing attention


def complete_due() -> int:
    """Prepare the signed copies and certificates of envelopes everyone has signed. Safe to run in several processes at once:
    each envelope is claimed by one of them (row lock, then a short lease)."""
    done = 0
    t = now()
    with db.engine.begin() as c:
        q = select(envelopes.c.id).where(envelopes.c.status == 'completing', envelopes.c.completion_next <= t,
                                         or_(envelopes.c.lease_until.is_(None), envelopes.c.lease_until < t)).order_by(envelopes.c.completion_next).limit(COMPLETE_BATCH)
        if c.dialect.name == 'postgresql':
            q = q.with_for_update(skip_locked=True)
        ids = [x[0] for x in c.execute(q)]
        if ids:
            c.execute(update(envelopes).where(envelopes.c.id.in_(ids)).values(lease_until=t + COMPLETE_LEASE))
    for envelope_id in ids:
        try:
            finalize(envelope_id)
            done += 1
        except Exception as exc:  # noqa: BLE001
            log.exception('completing envelope %s failed', envelope_id)
            with db.engine.begin() as c:
                attempts = (c.execute(select(envelopes.c.completion_attempts).where(envelopes.c.id == envelope_id)).scalar() or 0) + 1
                # keeps trying (a minute, two, four ... at most every six hours); after a few failures it is shown on the
                # System status strip so a person looks at it
                c.execute(update(envelopes).where(envelopes.c.id == envelope_id).values(
                    completion_attempts=attempts, completion_error=friendly_error(exc)[:1000], lease_until=None, completion_next=now() + min(6 * 3600, 60 * 2 ** min(attempts, 10))))
    return done


def friendly_error(exc: Exception) -> str:
    """A sentence for the screen; the technical detail is in the server log."""
    if isinstance(exc, ValueError | HTTPException):
        return str(getattr(exc, 'detail', exc))
    return f'The signed copies could not be prepared ({exc.__class__.__name__}). The system keeps trying; details are in the server log.'


def signature_id(envelope: dict, r: dict) -> str:
    """One ID per signer and envelope: shown under "Signed by:" while signing, stamped on the PDF, listed on the certificate.
    (The signing time is recorded separately on the certificate; completed envelopes keep the copies issued at the time.)"""
    return hashlib.sha256(f"{envelope['id']}:{r['id']}".encode()).hexdigest()


def finalize(envelope_id: str) -> None:
    with db.engine.connect() as c:
        envelope = dict(c.execute(select(envelopes).where(envelopes.c.id == envelope_id)).mappings().one())
        docs = [dict(d) for d in c.execute(select(documents).where(documents.c.envelope_id == envelope_id).order_by(documents.c.position)).mappings()]
        rs = [dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope_id).order_by(recipients.c.routing_order, recipients.c.created)).mappings()]
        fs = [dict(f) for f in c.execute(select(fields).where(fields.c.envelope_id == envelope_id)).mappings()]
        sender = user_row(c, envelope['owner_id'])
        box = mailer.load(c, envelope['entity'])
    signers = {r['id']: dict(r, signature_id=signature_id(envelope, r)) for r in rs}
    names = {d['id']: d['name'] for d in docs}
    for f in fs:
        if f['kind'] == 'attachment' and f['value']:
            f['value'] = 'Attached: ' + re.sub(r'\.pdf$', '', names.get(f['value'], 'file'), flags=re.I)
    people = {r['id']: r['name'] for r in rs}
    with db.engine.connect() as c:
        for r in rs:
            if r['status'] == 'reassigned':
                r['reassigned_name'] = people.get(r['reassigned_to'], '')
            if r['role'] == 'in_person' and r['auth_method']:
                r['auth_method'] = hosted_by(c, r, envelope)
    finals = {}
    for d in docs:
        finals[d['id']] = esign_pdf.stamp(bytes(d['pdf']), envelope['ref'], [f for f in fs if f['document_id'] == d['id']], signers)
    if envelope.get('test'):
        # A test envelope's signed copies are marked like its generated documents (those from a test agreement already are).
        with db.engine.connect() as c:
            marked = set(c.execute(select(db.documents.c.id).join(db.contracts, db.contracts.c.id == db.documents.c.contract_id).where(
                db.documents.c.id.in_([d['source_document_id'] for d in docs if d['source_document_id']] or ['']), db.contracts.c.test.is_(True))).scalars())
        for d in docs:
            if d['source_document_id'] not in marked:
                finals[d['id']] = marks.watermark_pdf(finals[d['id']])
    t = now()
    entity = get_entity(envelope['entity'])
    with write_tx() as c:
        current = lock(c, envelope_id)
        if current['status'] != 'completing':
            return
        completed_event = build_event(c, envelope_id, 'completed', 'TFSC Agreements', at=t, detail={'documents': [{'name': d['name'], 'sha256': esign_pdf.sha256(finals[d['id']])} for d in docs]})
        trail = [dict(e) for e in c.execute(select(events).where(events.c.envelope_id == envelope_id).order_by(events.c.seq)).mappings()] + [completed_event]
        names = {r['id']: r['name'] for r in rs}
        people = set(names.values())
        team = set(c.execute(select(db.users.c.name)).scalars()) - people
        for e in trail:
            e['label'] = LABELS.get(e['kind'], e['kind']) + (f" ({names[e['recipient_id']]})" if e.get('recipient_id') in names and e['kind'] in ('routed',) else '')
            if not e.get('recipient_id') and e.get('actor') in team:
                e['actor'] = entity['display']
        sender = {'name': entity['display'], 'email': box['address'] or sender['email']}
        cert = esign_pdf.certificate(dict(envelope, status='completed', completed_at=t), entity,
                                     [dict(d, final_sha256=esign_pdf.sha256(finals[d['id']])) for d in docs],
                                     [dict(r, signature_id=signers[r['id']]['signature_id']) for r in rs], trail, sender, ersd(entity, box['address']), mailer.origin())
        if envelope.get('test'):
            cert = marks.watermark_pdf(cert)
        for d in docs:
            c.execute(update(documents).where(documents.c.id == d['id']).values(final_pdf=finals[d['id']], final_sha256=esign_pdf.sha256(finals[d['id']])))
        c.execute(update(envelopes).where(envelopes.c.id == envelope_id).values(status='completed', completed_at=t, updated=t, certificate=cert,
                                                                                certificate_sha256=esign_pdf.sha256(cert), lease_until=None, completion_error=None,
                                                                                version=current['version'] + 1))
        c.execute(events.insert().values(**{k: v for k, v in completed_event.items() if k != 'label'}))
        # people who only receive a copy get it with the completed email: they are done too, wherever they stood in the order
        c.execute(update(recipients).where(recipients.c.envelope_id == envelope_id, recipients.c.role == 'cc', recipients.c.status.in_(('created', 'sent', 'delivered')))
                  .values(status='completed'))
        envelope = dict(current, status='completed', completed_at=t, certificate=cert)
        refs, attached = completion_attachments(c, envelope)
        docs_names = [d['name'] for d in docs]
        for r in rs:
            if r['status'] in ('declined',) + INACTIVE or not r['email']:
                continue
            ctx = dict(entity=entity, box=box, subject=envelope['subject'], recipient_name=r['name'] or r['email'], documents=docs_names, attached=attached,
                       url=sign_url(issue_token(c, r['id'])))
            subject, body, html_body = mailer.compose('completed', ctx)
            mailer.enqueue(c, envelope['entity'], 'completed', [r['email']], subject, body, html_body, envelope_id=envelope_id, recipient_id=r['id'],
                           attachments=refs if attached else [])
        notify(c, envelope, 'completed', '', attach=True)
        db.log(c, None, 'esign.completed', envelope['client_id'], {'envelope': envelope['ref'], 'documents': [{'name': d['name'], 'sha256': esign_pdf.sha256(finals[d['id']])} for d in docs]})


# ------------------------------------------------------------------ reminders, expiration warnings and expiry (worker)
def _due(envelope: dict, pending: list[dict], t: float) -> bool:
    s = envelope['settings']
    if envelope['expires_at'] and envelope['expires_at'] <= t:
        return True
    if s.get('warn_days') and not envelope['expiry_warned'] and envelope['expires_at'] and envelope['expires_at'] - s['warn_days'] * 86400 <= t and pending:
        return True
    return False        # reminders: reminders.run() (release 5.4)


def settle() -> int:
    """Complete envelopes in which every signer has signed but someone who only views has not (the completion rule changed
    in 5.0: viewers no longer hold up completion)."""
    open_signer = select(recipients.c.id).where(recipients.c.envelope_id == envelopes.c.id, recipients.c.role.in_(SIGNING_ROLES),
                                                recipients.c.status.notin_(DONE_STATUSES + INACTIVE))
    has_signer = select(recipients.c.id).where(recipients.c.envelope_id == envelopes.c.id, recipients.c.role.in_(SIGNING_ROLES),
                                               recipients.c.status.notin_(INACTIVE))
    with db.engine.connect() as c:
        ids = [r[0] for r in c.execute(select(envelopes.c.id).where(envelopes.c.status == 'sent', ~open_signer.exists(), has_signer.exists()))]
    for envelope_id in ids:
        with write_tx() as c:
            envelope = lock(c, envelope_id)
            if envelope['status'] == 'sent':
                advance(c, envelope)
    return len(ids)


def sweep() -> int:
    t = now()
    count = settle()
    with db.engine.connect() as c:
        open_envelopes = {e['id']: dict(e) for e in c.execute(select(envelopes.c.id, envelopes.c.settings, envelopes.c.expires_at, envelopes.c.expiry_warned,
                                                                     envelopes.c.sent_at).where(envelopes.c.status == 'sent')).mappings()}
        waiting: dict[str, list] = {}
        if open_envelopes:
            for r in c.execute(select(recipients.c.envelope_id, recipients.c.sent_at, recipients.c.last_reminder_at, recipients.c.reminders_sent)
                               .join(envelopes, envelopes.c.id == recipients.c.envelope_id)
                               .where(envelopes.c.status == 'sent', recipients.c.status.in_(OPEN_STATUSES), recipients.c.role.notin_(('cc', 'in_person')))).mappings():
                waiting.setdefault(r['envelope_id'], []).append(dict(r))
    due = [e for e in open_envelopes.values() if _due(e, waiting.get(e['id'], []), t)]
    for e in due:
        with write_tx() as c:
            envelope = lock(c, e['id'])
            if envelope['status'] != 'sent':
                continue
            if envelope['expires_at'] and envelope['expires_at'] <= t:
                c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(status='expired', closed_at=t, close_reason='Expired', updated=t))
                record(c, envelope['id'], 'expired', 'TFSC Agreements')
                notify(c, dict(envelope, status='expired'), 'expired', '')
                db.log(c, None, 'esign.expired', envelope['client_id'], {'envelope': envelope['ref']})
                count += 1
                continue
            s = envelope['settings']
            pending = [dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope['id'], recipients.c.status.in_(OPEN_STATUSES),
                                                                           recipients.c.role.notin_(('cc', 'in_person')))).mappings()]
            if s.get('warn_days') and not envelope['expiry_warned'] and envelope['expires_at'] and envelope['expires_at'] - s['warn_days'] * 86400 <= t:
                import reminders
                for r in pending:
                    if not reminders.may_email(c, envelope, r):     # switched off, paused, on the do-not-remind list, undeliverable
                        continue
                    recipient_email(c, envelope, r, 'expiring')
                    record(c, envelope['id'], 'expiring', 'TFSC Agreements', recipient_id=r['id'], detail={'to': r['email']})
                c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(expiry_warned=True))
                count += 1
                continue
    import reminders
    count += reminders.run(t)
    return count


# ------------------------------------------------------------------ mail callbacks (bounces, failures, replies)
def _envelope_row(c, envelope_id: str) -> dict:
    return dict(c.execute(select(envelopes).where(envelopes.c.id == envelope_id)).mappings().one())


def mail_failed(c, row: dict, reason: str) -> None:
    if not row['envelope_id']:
        return
    envelope = lock(c, row['envelope_id'])
    to = ', '.join(row['to_addrs'])
    record(c, envelope['id'], 'mail_failed', 'TFSC Agreements', recipient_id=row['recipient_id'], detail={'to': to, 'kind': row['kind'], 'reason': reason[:300]})


def mail_bounced(c, row: dict, info: dict) -> None:
    envelope = lock(c, row['envelope_id'])
    to = ', '.join(row['to_addrs'])
    record(c, envelope['id'], 'bounced', 'TFSC Agreements', recipient_id=row['recipient_id'], detail={'to': to, 'kind': row['kind'], 'reason': info['snippet'][:300]})
    if row['recipient_id'] and not row['kind'].startswith('notify_'):
        notify(c, envelope, 'bounced', to, f"{info['snippet'][:300]}\nCorrect the recipient's email address on the envelope and it will be sent again.")


def mail_replied(c, row: dict, info: dict, files: list[str], skipped: list[str]) -> None:
    envelope = lock(c, row['envelope_id'])
    record(c, envelope['id'], 'replied', info['from_addr'], recipient_id=row['recipient_id'],
           detail={'from': info['from_addr'], 'subject': info['subject'][:200], 'attachments': files, 'not_saved': skipped})
    note = info['snippet'][:600] + (f"\n\nAttachments saved: {', '.join(files)}" if files else '') + (f"\nNot saved: {', '.join(skipped)}" if skipped else '')
    box = mailer.load(c, envelope['entity'])
    if 'replied' in box['notify'] and mailer.ready(box):
        owner = user_row(c, envelope['owner_id'])
        subject, body, html_body = mailer.compose('notify_replied', dict(entity=get_entity(envelope['entity']), box=box, subject=envelope['subject'], ref=envelope['ref'],
                                                                         actor=info['from_addr'], detail=note, url=portal_url(envelope)))
        if owner['active']:
            mailer.enqueue(c, envelope['entity'], 'notify_replied', [owner['email']], subject, body, html_body, envelope_id=envelope['id'])


# ------------------------------------------------------------------ views for the portal
def summary(c, rows: list[dict]) -> list[dict]:
    ids = [r['id'] for r in rows]
    people: dict[str, list] = {}
    if ids:
        for r in c.execute(select(recipients.c.envelope_id, recipients.c.name, recipients.c.email, recipients.c.role, recipients.c.status, recipients.c.delivery,
                                  recipients.c.routing_order, recipients.c.delivery_error).where(recipients.c.envelope_id.in_(ids)).order_by(recipients.c.routing_order)).mappings():
            people.setdefault(r['envelope_id'], []).append({k: r[k] for k in ('name', 'email', 'role', 'status', 'delivery', 'routing_order', 'delivery_error')})
    clients = {}
    client_ids = [r['client_id'] for r in rows if r['client_id']]
    if client_ids:
        clients = dict(c.execute(select(db.clients.c.id, db.clients.c.name).where(db.clients.c.id.in_(client_ids))).all())
    owners = dict(c.execute(select(db.users.c.id, db.users.c.name).where(db.users.c.id.in_({r['owner_id'] for r in rows} or {''}))).all())
    out = []
    for r in rows:
        ps = people.get(r['id'], [])
        acting = [p for p in ps if p['role'] != 'cc' and p['status'] not in INACTIVE]
        acting = [p for p in acting if p['role'] in SIGNING_ROLES] or acting     # progress counts signers: viewers never hold up completion
        out.append({k: r[k] for k in ('id', 'ref', 'subject', 'status', 'entity', 'client_id', 'sent_at', 'updated', 'completed_at', 'expires_at', 'template_name', 'created')}
                   | {'test': bool(r.get('test')), 'client': clients.get(r['client_id'], ''), 'sender': owners.get(r['owner_id'], ''), 'recipients': ps,
                      'progress': [sum(p['status'] in DONE_STATUSES for p in acting), len(acting)],
                      'attention': any(p['delivery'] in ('bounced', 'failed') or p['status'] == 'auth_failed' or (p['delivery'] == 'pending' and p.get('delivery_error')) for p in ps)})
    return out


def hosted_by(c, r: dict, envelope: dict) -> str:
    host = user_row(c, r['host_id'] or envelope['owner_id'])
    return f"In person, hosted by {host['name']} ({host['email']})"


def detail(c, actor: dict, envelope: dict) -> dict:
    entity = get_entity(envelope['entity'])
    docs = [dict(d) for d in c.execute(select(documents.c.id, documents.c.name, documents.c.pages, documents.c.page_sizes, documents.c.sha256, documents.c.final_sha256,
                                              documents.c.source, documents.c.agreement, documents.c.recipient_id, documents.c.source_document_id)
                                       .where(documents.c.envelope_id == envelope['id'])
                                       .order_by(documents.c.position)).mappings()]
    bottom = entity['bottom'] / 20
    for d in docs:
        d['initials_spot'] = [esign_pdf.initials_box(size, bottom if d['source'] == 'generated' or d['source_document_id'] else None) for size in d['page_sizes']]
    import agreement_reader
    known = agreement_reader.facts_of(c, [d['id'] for d in docs if d['source'] in ('upload', 'template')])
    for d in docs:
        f = known.get(d['id'])
        d['recognized'] = {'how': f['how'], 'contract_id': f['contract_id'], 'changes': f['changes'], 'note': f['note']} if f else None
    rs = [dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope['id']).order_by(recipients.c.routing_order, recipients.c.created)).mappings()]
    people = []
    for r in rs:
        item = {k: r[k] for k in ('id', 'role', 'role_name', 'routing_order', 'name', 'email', 'note', 'status', 'sent_at', 'delivered_at', 'signed_at', 'declined_at',
                                  'decline_reason', 'delivery', 'delivery_error', 'reminders_sent', 'auth_method', 'host_id', 'reassigned_to', 'reminders_off')}
        item['has_access_code'] = bool(r['access_code'])
        item['saved_progress'] = bool(r['progress'])
        if r['role'] == 'in_person' and r['auth_method']:
            item['auth_method'] = hosted_by(c, r, envelope)
        people.append(item)
    fs = [{k: f[k] for k in ('id', 'document_id', 'recipient_id', 'page', 'kind', 'x', 'y', 'w', 'h', 'required', 'label', 'options', 'value')}
          for f in c.execute(select(fields).where(fields.c.envelope_id == envelope['id'])).mappings()]
    trail = [dict(e) for e in c.execute(select(events).where(events.c.envelope_id == envelope['id']).order_by(events.c.seq)).mappings()]
    names = {r['id']: r['name'] for r in rs}
    history = [{'at': e['at'], 'kind': e['kind'], 'label': LABELS.get(e['kind'], e['kind']), 'actor': e['actor'], 'ip': e['ip'], 'recipient': names.get(e['recipient_id'], ''),
                'detail': e['detail']} for e in trail]
    mails = [{k: m[k] for k in ('kind', 'to_addrs', 'cc_addrs', 'bcc_addrs', 'state', 'last_error', 'sent_at', 'created', 'attempts')}
             for m in c.execute(select(outbox).where(outbox.c.envelope_id == envelope['id']).order_by(outbox.c.created)).mappings()]
    replies = []
    for m in c.execute(select(inbound).where(inbound.c.envelope_id == envelope['id']).order_by(inbound.c.received)).mappings():
        files = [dict(f) for f in c.execute(select(inbound_files.c.id, inbound_files.c.name, inbound_files.c.size, inbound_files.c.scan)
                                            .where(inbound_files.c.inbound_id == m['id'])).mappings()]
        replies.append({k: m[k] for k in ('id', 'kind', 'from_addr', 'subject', 'received', 'snippet')} | {'files': files})
    import inbox
    states = inbox.states(c, [m['id'] for m in replies])
    for m in replies:
        m['state'] = states.get(m['id'], inbox.EMPTY)
    removed = [{k: d[k] for k in ('id', 'name', 'reason', 'removed_at')} | {'by': (c.execute(select(db.users.c.name).where(db.users.c.id == d['removed_by'])).scalar() or '')}
               for d in c.execute(select(removed_documents.c.id, removed_documents.c.name, removed_documents.c.reason, removed_documents.c.removed_at, removed_documents.c.removed_by)
                                  .where(removed_documents.c.envelope_id == envelope['id']).order_by(removed_documents.c.removed_at)).mappings()]
    owner = user_row(c, envelope['owner_id'])
    client = c.execute(select(db.clients.c.name).where(db.clients.c.id == envelope['client_id'])).scalar() if envelope['client_id'] else ''
    box = mailer.load(c, envelope['entity'])
    mine = next((r for r in rs if r['email'].casefold() == actor['email'].casefold() and r['status'] in OPEN_STATUSES and envelope['status'] == 'sent'
                 and r['role'] in ('signer', 'viewer')), None)
    hosting = [r['id'] for r in rs if r['role'] == 'in_person' and r['status'] in OPEN_STATUSES and envelope['status'] == 'sent'
               and (r['host_id'] == actor['id'] or envelope['owner_id'] == actor['id'])]
    return {k: envelope[k] for k in ('id', 'ref', 'entity', 'client_id', 'contract_id', 'subject', 'message', 'status', 'template_name', 'settings', 'version', 'created',
                                     'updated', 'sent_at', 'expires_at', 'completed_at', 'closed_at', 'close_reason', 'completion_error', 'certificate_sha256')} | {
        'client': client or '', 'sender': {'name': owner['name'], 'email': owner['email']}, 'documents': docs, 'recipients': people, 'fields': fs, 'history': history,
        'chain_ok': verify_chain(trail), 'sealed_ok': verify_seals(trail, ((c.execute(select(db.settings.c.value).where(db.settings.c.key == 'esign_events_sealed')).scalar() or {}).get('at'))),
        'completion_problem': (envelope.get('completion_error') or '') if envelope['status'] == 'completing' and (envelope.get('completion_attempts') or 0) >= 2 else '',
        'mails': mails, 'replies': replies, 'entity_short': entity['short'],
        'mailbox': {'ready': mailer.ready(box), 'address': box['address'], 'signer_email': box['signer_email']},
        'can_sign_now': mine['id'] if mine else None, 'can_host': hosting, 'is_owner': envelope['owner_id'] == actor['id'], 'bulk_id': envelope.get('bulk_id'),
        'hosts': hosts_for(c, envelope['entity']), 'test': bool(envelope.get('test')), 'removed_documents': removed,
        'can': {right: may(c, actor, envelope['id'], right) for right in ('send', 'correct', 'replies')},
        'wording': [d['id'] for d in docs if d['source'] == 'generated' and d['source_document_id'] and d['agreement'] in ('baa', 'services', 'nda')] if envelope['contract_id'] else []}


def waiting_for(actor: dict):
    """Envelopes waiting for this user: to sign or view (by email), or to host an in-person signing."""
    return select(recipients.c.envelope_id).where(recipients.c.status.in_(OPEN_STATUSES), or_(
        and_(func.lower(recipients.c.email) == actor['email'].lower(), recipients.c.role.in_(('signer', 'viewer'))),
        and_(recipients.c.role == 'in_person', recipients.c.host_id == actor['id'])))


def hosts_for(c, entity: str) -> list[dict]:
    """Users who can host an in-person signing for this company."""
    rows = c.execute(select(db.users.c.id, db.users.c.name, db.users.c.email, db.users.c.role, db.users.c.companies).where(db.users.c.active == True)  # noqa: E712
                     .order_by(db.users.c.name).limit(500)).mappings()
    return [{'id': u['id'], 'name': u['name'], 'email': u['email']} for u in rows if u['role'] == 'super_admin' or entity in (u['companies'] or [])]


def list_envelopes(c, actor: dict, box: str, q: str, page: int, entity: str = '', client_id: str = '', since: float | None = None,
                   until: float | None = None, test: str = 'all') -> dict:
    """test: 'real' (real clients only), 'test' (test envelopes only) or 'all'. The 'test' box lists every test envelope."""
    page = max(0, min(int(page or 0), 10000))
    test = test if test in ('real', 'test') else 'all'
    if box == 'test':
        cond = and_(visible(actor), envelopes.c.status != 'template', envelopes.c.test.is_(True))
    elif box == 'expiring':
        cond = and_(visible(actor), envelopes.c.status == 'sent', envelopes.c.expires_at <= now() + 7 * 86400)
    elif box == 'action':
        cond = and_(envelopes.c.status == 'sent', sec.company_scope(actor, envelopes.c.entity), envelopes.c.id.in_(waiting_for(actor)))
    else:
        statuses = {'waiting': ('sent', 'completing'), 'completed': ('completed',), 'drafts': ('draft',), 'declined': ('declined',), 'voided': ('voided',),
                    'expired': ('expired',), 'templates': ('template',), 'sent': ('sent', 'completing', 'completed', 'declined', 'voided', 'expired')}.get(box)
        cond = visible(actor)
        cond = and_(cond, envelopes.c.status.in_(statuses)) if statuses else and_(cond, envelopes.c.status != 'template')
    if entity:
        cond = and_(cond, envelopes.c.entity == entity)
    if client_id:
        cond = and_(cond, envelopes.c.client_id == client_id)
    if since:
        cond = and_(cond, envelopes.c.created >= since)
    if until:
        cond = and_(cond, envelopes.c.created < until)
    if q:
        term = q.strip()[:100].lower()
        cond = and_(cond, or_(func.lower(envelopes.c.subject).contains(term, autoescape=True), func.lower(envelopes.c.ref).contains(term, autoescape=True),
                              func.lower(envelopes.c.template_name).contains(term, autoescape=True),
                              envelopes.c.id.in_(select(recipients.c.envelope_id).where(or_(func.lower(recipients.c.email).contains(term, autoescape=True),
                                                                                            func.lower(recipients.c.name).contains(term, autoescape=True))))))
    split = {bool(k): v for k, v in c.execute(select(envelopes.c.test, func.count()).where(cond).group_by(envelopes.c.test)).all()}
    filter_counts = {'real': split.get(False, 0), 'test': split.get(True, 0)}
    filter_counts['all'] = filter_counts['real'] + filter_counts['test']
    if test != 'all':
        cond = and_(cond, envelopes.c.test.is_(test == 'test'))
    rows = [dict(r) for r in c.execute(select(envelopes.c.id, envelopes.c.ref, envelopes.c.subject, envelopes.c.status, envelopes.c.entity, envelopes.c.client_id,
                                              envelopes.c.owner_id, envelopes.c.sent_at, envelopes.c.updated, envelopes.c.completed_at, envelopes.c.expires_at,
                                              envelopes.c.template_name, envelopes.c.created, envelopes.c.test)
                                       .where(cond).order_by(envelopes.c.updated.desc(), envelopes.c.id).limit(51).offset(page * 50)).mappings()]
    counts = {}
    for name, statuses in (('waiting', ('sent', 'completing')), ('drafts', ('draft',))):
        counts[name] = c.execute(select(func.count()).select_from(envelopes).where(visible(actor), envelopes.c.status.in_(statuses))).scalar()
    counts['expiring'] = c.execute(select(func.count()).select_from(envelopes).where(visible(actor), envelopes.c.status == 'sent',
                                                                                    envelopes.c.expires_at <= now() + 7 * 86400)).scalar()
    counts['action'] = c.execute(select(func.count()).select_from(envelopes).where(envelopes.c.status == 'sent', sec.company_scope(actor, envelopes.c.entity),
                                                                                  envelopes.c.id.in_(waiting_for(actor)))).scalar()
    counts['test'] = c.execute(select(func.count()).select_from(envelopes).where(visible(actor), envelopes.c.status != 'template', envelopes.c.test.is_(True))).scalar()
    out = summary(c, rows[:50])
    import followups
    notes = followups.latest_for_envelopes(c, [e['id'] for e in out])
    for e in out:
        e['followups'] = notes.get(e['id'], {'count': 0, 'latest': None})
    if box == 'action' and out:
        hosting = {x[0] for x in c.execute(select(recipients.c.envelope_id).where(recipients.c.envelope_id.in_([e['id'] for e in out]), recipients.c.role == 'in_person',
                                                                                 recipients.c.host_id == actor['id'], recipients.c.status.in_(OPEN_STATUSES)))}
        for e in out:
            e['hosting'] = e['id'] in hosting
    return {'envelopes': out, 'has_more': len(rows) > 50, 'page': page, 'counts': counts, 'filter_counts': filter_counts, 'test': test}


# ------------------------------------------------------------------ preparing a draft: suggested fields, the client's documents
_SUGGESTED: dict = {}
AGREEMENT_TITLES = {'baa': 'Business Associate Agreement', 'services': 'Services Agreement', 'nda': 'Mutual NDA'}


def auto_subject(c, envelope: dict) -> str:
    """The subject written from the envelope's documents: "Please Sign: Business Associate Agreement and Services Agreement - Client"."""
    titles = []
    for name, agreement in c.execute(select(documents.c.name, documents.c.agreement).where(documents.c.envelope_id == envelope['id'],
                                                                                          documents.c.source != 'attachment').order_by(documents.c.position)).all():
        title = AGREEMENT_TITLES.get(agreement or '') or re.sub(r'\.pdf$', '', name or '', flags=re.I).strip()
        if title and title not in titles:
            titles.append(title)
    listed = ', '.join(titles[:-1]) + ' and ' + titles[-1] if len(titles) > 1 else (titles[0] if titles else 'documents')
    client = c.execute(select(db.clients.c.name).where(db.clients.c.id == envelope['client_id'])).scalar() if envelope.get('client_id') else ''
    return (f'Please Sign: {listed}' + (f' - {client}' if client else ''))[:200]


def subject_is_auto(c, envelope: dict) -> bool:
    """Whether the subject still follows the documents (it does until the sender types their own)."""
    if envelope['status'] != 'draft':
        return False
    settings = envelope.get('settings') or {}
    if 'subject_auto' in settings:
        return settings['subject_auto'] is True
    subject = (envelope.get('subject') or '').strip()     # a draft from before this setting: automatic if it reads as the automatic one
    return not subject or subject.lower().startswith('please sign: documents') or subject.lower() == auto_subject(c, envelope).lower()


def follow_documents(c, envelope: dict, was_auto: bool) -> dict:
    """After documents are added, removed or reordered: the automatic subject names them all; a typed subject stays."""
    if not was_auto:
        return {}
    return {'subject': auto_subject(c, envelope), 'settings': dict(envelope.get('settings') or {}, subject_auto=True)}
SENDABLE = ('.pdf', '.docx', '.doc', '.odt', '.rtf', '.txt', '.png', '.jpg', '.jpeg')


def _analysis(name: str, compute):
    """The result of analysing a PDF, worked out once per document and kept on disk for every process (a PDF never changes:
    it is identified by its SHA-256). Without this, each web process analysed each new agreement again inside a request."""
    path = db.DATA / 'esign-analysis' / f'{name}.json'
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        pass
    value = compute()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(f'.{os.getpid()}.tmp')
        temp.write_text(json.dumps(value), encoding='utf-8')
        temp.replace(path)
    except (OSError, TypeError, ValueError):
        pass          # not cacheable: computed again next time
    return value


def suggestion(raw: bytes, sha: str, generated: bool, signers: int) -> dict:
    key = (sha, generated, signers)
    if key not in _SUGGESTED:
        if len(_SUGGESTED) > 300:
            _SUGGESTED.clear()
        # 's2': release 5.5 also avoids drawn letterhead artwork; layouts worked out by earlier releases are not reused
        _SUGGESTED[key] = _analysis(f'{sha}-s2-{int(generated)}-{signers}', lambda: esign_pdf.suggest(raw, generated, signers))
    return _SUGGESTED[key]


def anchors_of(raw: bytes, sha: str):
    return _analysis(f'{sha}-a', lambda: esign_pdf.execution_anchors(raw))


def library_items(c, actor: dict, envelope: dict) -> list[dict]:
    """The client's documents that can go into this envelope: generated agreements (newest first) and files on the profile."""
    if not envelope['client_id']:
        return []
    import clients
    client = clients.client_for(c, actor, envelope['client_id'])
    items, seen = [], set()
    rows = c.execute(select(db.documents.c.id, db.documents.c.name, db.documents.c.agreement, db.documents.c.size, db.contracts.c.id.label('contract_id'),
                            db.contracts.c.created, db.contracts.c.entity).join(db.contracts, db.contracts.c.id == db.documents.c.contract_id)
                     .where(db.contracts.c.client_id == client['id'], db.documents.c.kind == 'pdf', sec.scope(actor, db.contracts.c.owner_id, 'send'),
                            sec.company_scope(actor, db.contracts.c.entity)).order_by(db.contracts.c.created.desc()).limit(60)).mappings().all()
    for r in rows:
        latest = (r['agreement'], r['entity']) not in seen
        seen.add((r['agreement'], r['entity']))
        items.append({'id': r['id'], 'source': 'generated', 'title': AGREEMENT_TITLES.get(r['agreement'], r['name']), 'name': r['name'], 'agreement': r['agreement'],
                      'created': r['created'], 'entity': r['entity'], 'contract_id': r['contract_id'], 'size': r['size'], 'latest': latest,
                      'usable': r['entity'] == envelope['entity']})
    import esign_db
    for f in c.execute(select(esign_db.client_files.c.id, esign_db.client_files.c.name, esign_db.client_files.c.size, esign_db.client_files.c.created,
                              esign_db.client_files.c.category, esign_db.client_files.c.scan).where(esign_db.client_files.c.client_id == client['id'])
                       .order_by(esign_db.client_files.c.created.desc()).limit(60)).mappings():
        if f['name'].lower().endswith(SENDABLE):
            items.append({'id': f['id'], 'source': 'file', 'title': f['name'], 'name': f['name'], 'created': f['created'], 'size': f['size'],
                          'category': f['category'], 'scan': f['scan'], 'usable': f['scan'] != 'infected'})
    return items


def library_document(c, actor: dict, envelope: dict, source: str, item_id: str) -> tuple[str, bytes, str, str | None, str | None]:
    """(name, bytes, kind, generated document id, agreement) of a library item, after checking it belongs to the envelope's client."""
    import clients
    import crm_bridge
    if not envelope['client_id']:
        raise HTTPException(400, 'Choose a client for this envelope first.')
    if source == 'generated':
        row = c.execute(select(db.documents, db.contracts.c.client_id, db.contracts.c.entity).join(db.contracts, db.contracts.c.id == db.documents.c.contract_id)
                        .where(db.documents.c.id == item_id, db.documents.c.kind == 'pdf', sec.scope(actor, db.contracts.c.owner_id, 'send'),
                               sec.company_scope(actor, db.contracts.c.entity))).mappings().first()
        if not row or row['client_id'] != envelope['client_id']:
            raise HTTPException(404, 'Agreement not found.')
        if row['entity'] != envelope['entity']:
            raise HTTPException(400, f"This agreement belongs to {row['entity']}. Send it from an envelope of that company.")
        crm_bridge.check_download(c, row)
        client = c.execute(select(db.clients.c.name).where(db.clients.c.id == envelope['client_id'])).scalar() or ''
        label = re.sub(r'[\\/:*?"<>|]+', '', client).strip()
        title = AGREEMENT_TITLES.get(row['agreement'], re.sub(r'\.pdf$', '', row['name'], flags=re.I))
        return (f'{title} - {label}' if label else title)[:180] + '.pdf', bytes(row['body']), 'generated', row['id'], row['agreement']
    if source == 'file':
        f = clients.file_for(c, actor, item_id)
        if f['client_id'] != envelope['client_id']:
            raise HTTPException(404, 'File not found.')
        if f['scan'] == 'infected':
            raise HTTPException(400, 'This file failed the virus scan and cannot be sent.')
        return f['name'], bytes(f['body']), 'upload', None, None
    raise ValueError('Choose a document.')


# ------------------------------------------------------------------ routes
def page_png(c, document_id: str, page: int, pages: int) -> bytes:
    """The image of one page. Served from the page cache; when it is missing, this page and the next few are drawn in one go
    (people read on), and only then is the PDF itself read from the database."""
    folder = db.DATA / 'esign-cache' / document_id
    cached = folder / f'{page}.png'
    if cached.is_file():
        try:
            os.utime(folder)          # the tidy-up job removes the folders nobody opened for longest
        except OSError:
            pass
        return cached.read_bytes()
    raw = c.execute(select(documents.c.pdf).where(documents.c.id == document_id)).scalar()
    return esign_pdf.render_pages(bytes(raw), page, min(pages, page + PAGE_AHEAD), PAGE_DPI, folder)


def install(app) -> None:  # noqa: C901  (route table)
    from fastapi import Body

    def actor_of(request, c, write=False):
        return sec.get_actor(request, c)

    @app.get('/api/esign/envelopes')
    def api_list(request: Request, box: str = 'waiting', q: str = '', page: int = 0, entity: str = '', client_id: str = '', since: float = 0, until: float = 0,
                 test: str = 'all'):
        with db.engine.connect() as c:
            return list_envelopes(c, actor_of(request, c), box, q, page, entity[:100], client_id[:32], since or None, until or None, test[:8])

    @app.post('/api/esign/envelopes/mark-test')
    def api_mark_test(request: Request, payload: dict = Body(...)):
        """Mark envelopes as test (test: true) or real (test: false): {"ids": [...], "test": bool}."""
        ids, flag = marks.ids_of(payload), marks.flag_of(payload)
        with write_tx() as c:
            a = actor_of(request, c)
            changed = marks.mark_envelopes(c, a, ids, flag)
            return {'ok': True, 'changed': changed, 'test': flag}

    @app.post('/api/esign/envelopes')
    def api_create(request: Request, payload: dict = Body(...)):
        with write_tx() as c:
            a = actor_of(request, c)
            envelope = create(c, a, payload)
            return detail(c, a, get_envelope(c, a, envelope['id'], right='view'))

    @app.get('/api/esign/envelopes/{envelope_id}')
    def api_detail(envelope_id: str, request: Request):
        with db.engine.begin() as c:
            a = actor_of(request, c)
            envelope = get_envelope(c, a, envelope_id, hosting=True, right='view')
            if envelope['status'] not in ('draft', 'template'):
                db.log(c, a, 'esign.viewed', envelope['client_id'], {'envelope': envelope['ref'], 'subject': envelope['subject']})
            return detail(c, a, envelope)

    @app.get('/api/esign/envelopes/{envelope_id}/suggestions')
    def api_suggestions(envelope_id: str, request: Request, signers: int = 1):
        with db.engine.connect() as c:
            a = actor_of(request, c)
            get_envelope(c, a, envelope_id)
            docs = c.execute(select(documents.c.id, documents.c.sha256, documents.c.source, documents.c.agreement, documents.c.source_document_id, documents.c.pdf)
                             .where(documents.c.envelope_id == envelope_id, documents.c.source != 'attachment')).mappings().all()
        signers = max(1, min(int(signers), 10))
        return {'documents': {d['id']: suggestion(bytes(d['pdf']), d['sha256'], d['source'] == 'generated' or bool(d['source_document_id']), signers) for d in docs}}

    @app.get('/api/esign/envelopes/{envelope_id}/library')
    def api_library(envelope_id: str, request: Request):
        with db.engine.connect() as c:
            a = actor_of(request, c)
            return {'items': library_items(c, a, get_envelope(c, a, envelope_id))}

    @app.post('/api/esign/envelopes/{envelope_id}/library')
    def api_library_add(envelope_id: str, request: Request, payload: dict = Body(...)):
        with db.engine.connect() as c:
            a = actor_of(request, c)
            name, raw, kind, source_id, agreement = library_document(c, a, get_envelope(c, a, envelope_id), str(payload.get('source', '')), str(payload.get('id', '')))
        if kind == 'upload':
            raw, name = esign_pdf.to_pdf(name, raw)
        with write_tx() as c:
            a = actor_of(request, c)
            get_envelope(c, a, envelope_id)
            envelope = lock(c, envelope_id)
            if envelope['status'] not in ('draft', 'template'):
                raise HTTPException(409, 'Documents can be added only to a draft.')
            if source_id and c.execute(select(documents.c.id).where(documents.c.envelope_id == envelope_id, documents.c.source_document_id == source_id)).first():
                raise HTTPException(409, 'This agreement is already in the envelope.')
            was_auto = subject_is_auto(c, envelope)
            notice = ''
            if kind == 'upload':
                _, notice = add_upload(c, a, envelope, name, raw)
            else:
                add_document(c, envelope, name, raw, kind, source_id, agreement)
            values = {'updated': now(), 'version': envelope['version'] + 1} | follow_documents(c, envelope, was_auto)
            c.execute(update(envelopes).where(envelopes.c.id == envelope_id).values(**values))
            db.log(c, a, 'esign.document_added', envelope['client_id'], {'envelope': envelope['ref'], 'document': name})
            return detail(c, a, get_envelope(c, a, envelope_id, right='view')) | {'notice': notice}

    @app.post('/api/esign/envelopes/{envelope_id}/links')
    def api_links(envelope_id: str, request: Request, payload: dict = Body(...)):
        ip, ua = _actor_info(request)
        with write_tx() as c:
            a = actor_of(request, c)
            get_envelope(c, a, envelope_id)
            envelope = lock(c, envelope_id)
            if envelope['status'] != 'completed':
                raise HTTPException(409, 'Links can be turned off once the envelope is completed. To stop an envelope in progress, void it.')
            off = payload.get('active') is False
            c.execute(update(envelopes).where(envelopes.c.id == envelope_id).values(settings=dict(envelope['settings'], links_off=off), updated=now(),
                                                                                    version=envelope['version'] + 1))
            record(c, envelope_id, 'links_off' if off else 'links_on', a['name'], ip=ip, ua=ua)
            db.log(c, a, 'esign.links_off' if off else 'esign.links_on', envelope['client_id'], {'envelope': envelope['ref']})
            return detail(c, a, get_envelope(c, a, envelope_id, right='view'))

    @app.post('/api/esign/envelopes/{envelope_id}/draft')
    def api_save(envelope_id: str, request: Request, payload: dict = Body(...)):
        with write_tx() as c:
            a = actor_of(request, c)
            get_envelope(c, a, envelope_id)
            envelope = lock(c, envelope_id)
            if payload.get('version') is not None and payload['version'] != envelope['version']:
                raise HTTPException(409, 'Someone else changed this envelope. Reload it before saving.')
            save_draft(c, a, envelope, payload)
            return detail(c, a, get_envelope(c, a, envelope_id, right='view'))

    @app.post('/api/esign/envelopes/{envelope_id}/documents')
    def api_upload(envelope_id: str, request: Request, payload: dict = Body(...)):
        try:
            raw = base64.b64decode(str(payload.get('data', '')), validate=True)
        except (ValueError, TypeError):
            raise HTTPException(400, 'The file could not be read.') from None
        if not 100 <= len(raw) <= 15_000_000:
            raise HTTPException(400, 'Upload a file smaller than 15 MB.')
        name = re.sub(r'[^\w .()&,-]', '_', clean(payload.get('name'), 'File name', 200, True))
        with db.engine.connect() as c:          # check access before spending time on conversion
            get_envelope(c, actor_of(request, c), envelope_id)
        esign_pdf.kind_of(name, raw)
        scan_upload(raw)
        pdf, name = esign_pdf.to_pdf(name, raw)
        with write_tx() as c:
            a = actor_of(request, c)
            get_envelope(c, a, envelope_id)
            envelope = lock(c, envelope_id)
            if envelope['status'] not in ('draft', 'template'):
                raise HTTPException(409, 'Documents can be added only to a draft.')
            was_auto = subject_is_auto(c, envelope)
            _, notice = add_upload(c, a, envelope, name, pdf)
            c.execute(update(envelopes).where(envelopes.c.id == envelope_id).values(updated=now(), version=envelope['version'] + 1, **follow_documents(c, envelope, was_auto)))
            return detail(c, a, get_envelope(c, a, envelope_id, right='view')) | {'notice': notice}

    @app.post('/api/esign/envelopes/{envelope_id}/documents/{document_id}/agreement')
    def api_document_agreement(envelope_id: str, document_id: str, request: Request, payload: dict = Body(...)):
        """What an uploaded document is (BAA, Services Agreement, NDA, other): counted for the client from then on."""
        choice = str(payload.get('agreement') or '')
        if choice not in ('baa', 'services', 'nda', 'other'):
            raise HTTPException(400, 'Choose BAA, Services Agreement, NDA or Other.')
        with write_tx() as c:
            a = actor_of(request, c)
            get_envelope(c, a, envelope_id)
            envelope = lock(c, envelope_id)
            if envelope['status'] not in ('draft', 'template'):
                raise HTTPException(409, 'The type can be changed only before sending.')
            doc = c.execute(select(documents.c.id, documents.c.source, documents.c.name).where(documents.c.id == document_id, documents.c.envelope_id == envelope_id)).mappings().first()
            if not doc or doc['source'] not in ('upload', 'template'):
                raise HTTPException(404, 'Document not found.')
            c.execute(update(documents).where(documents.c.id == document_id).values(agreement=None if choice == 'other' else choice))
            if not c.execute(select(document_facts.c.document_id).where(document_facts.c.document_id == document_id)).first():
                c.execute(document_facts.insert().values(document_id=document_id, contract_id=None, how='chosen', changes=[], values={}, note='', created=now(), created_by=a['id']))
            c.execute(update(envelopes).where(envelopes.c.id == envelope_id).values(updated=now(), version=envelope['version'] + 1))
            db.log(c, a, 'esign.document_type', envelope['client_id'], {'envelope': envelope['ref'], 'document': doc['name'], 'agreement': choice})
            return detail(c, a, get_envelope(c, a, envelope_id, right='view'))

    @app.post('/api/esign/envelopes/{envelope_id}/documents/{document_id}/remove')
    def api_remove_document(envelope_id: str, document_id: str, request: Request):
        with write_tx() as c:
            a = actor_of(request, c)
            get_envelope(c, a, envelope_id)
            envelope = lock(c, envelope_id)
            if envelope['status'] not in ('draft', 'template'):
                raise HTTPException(409, 'Documents can be removed only from a draft.')
            was_auto = subject_is_auto(c, envelope)
            c.execute(delete(fields).where(fields.c.document_id == document_id, fields.c.envelope_id == envelope_id))
            if c.execute(delete(documents).where(documents.c.id == document_id, documents.c.envelope_id == envelope_id)).rowcount != 1:
                raise HTTPException(404, 'Document not found.')
            c.execute(delete(document_facts).where(document_facts.c.document_id == document_id))
            for i, d in enumerate(c.execute(select(documents.c.id).where(documents.c.envelope_id == envelope_id).order_by(documents.c.position)).all()):
                c.execute(update(documents).where(documents.c.id == d[0]).values(position=i))
            c.execute(update(envelopes).where(envelopes.c.id == envelope_id).values(updated=now(), version=envelope['version'] + 1, **follow_documents(c, envelope, was_auto)))
            return detail(c, a, get_envelope(c, a, envelope_id, right='view'))

    def _doc_for_sender(c, a, document_id, light=False):
        # light: without the PDF bodies (a page image comes from the cache; the file is read only when a page is missing)
        columns = [col for col in documents.c if col.name not in ('pdf', 'final_pdf')] if light else [documents]
        row = c.execute(select(*columns).where(documents.c.id == document_id)).mappings().first()
        if not row:
            raise HTTPException(404, 'Document not found.')
        row = dict(row)
        row['_envelope'] = get_envelope(c, a, row['envelope_id'], hosting=True, right='view')
        return row

    @app.get('/api/esign/documents/{document_id}/page/{page}.png')
    def api_page(document_id: str, page: int, request: Request):
        with db.engine.connect() as c:
            a = actor_of(request, c)
            row = _doc_for_sender(c, a, document_id, light=True)
            pages = row['pages']
            if not 1 <= page <= pages:
                raise HTTPException(404, 'Page not found.')
            png = page_png(c, document_id, page, pages)
        # A document's pages never change (documents are immutable once added), so the browser may keep them.
        return Response(png, media_type='image/png', headers={'Cache-Control': 'private, max-age=86400, immutable'})

    @app.get('/api/esign/documents/{document_id}/file')
    def api_document(document_id: str, request: Request, final: int = 0):
        with db.engine.begin() as c:
            a = actor_of(request, c)
            row = _doc_for_sender(c, a, document_id)
            body = row['final_pdf'] if final else row['pdf']
            if not body:
                raise HTTPException(404, 'The completed document is not ready yet.')
            name = row['name'] if not final else re.sub(r'\.pdf$', '', row['name'], flags=re.I) + ' (completed).pdf'
            db.log(c, a, 'esign.document_downloaded', row['_envelope']['client_id'], {'envelope': row['_envelope']['ref'], 'document': name,
                                                                                       'version': 'completed' if final else 'original'})
        return Response(bytes(body), media_type='application/pdf', headers={'Content-Disposition': 'attachment; filename="' + name.replace('"', '') + '"'})

    @app.get('/api/esign/envelopes/{envelope_id}/certificate')
    def api_certificate(envelope_id: str, request: Request):
        with db.engine.begin() as c:
            a = actor_of(request, c)
            envelope = get_envelope(c, a, envelope_id, right='view')
            if not envelope['certificate']:
                raise HTTPException(404, 'The certificate is created when the envelope is completed.')
            db.log(c, a, 'esign.certificate_downloaded', envelope['client_id'], {'envelope': envelope['ref']})
        return Response(bytes(envelope['certificate']), media_type='application/pdf',
                        headers={'Content-Disposition': f'attachment; filename="Certificate of Completion {envelope["ref"]}.pdf"'})

    @app.get('/api/esign/envelopes/{envelope_id}/combined')
    def api_combined(envelope_id: str, request: Request):
        with db.engine.begin() as c:
            a = actor_of(request, c)
            envelope = get_envelope(c, a, envelope_id, right='view')
            parts = [bytes(r[0]) for r in c.execute(select(documents.c.final_pdf).where(documents.c.envelope_id == envelope_id).order_by(documents.c.position)) if r[0]]
            if envelope['status'] != 'completed' or not parts:
                raise HTTPException(404, 'The envelope is not completed yet.')
            db.log(c, a, 'esign.completed_downloaded', envelope['client_id'], {'envelope': envelope['ref']})
        return Response(esign_pdf.combine(parts + [bytes(envelope['certificate'])]), media_type='application/pdf',
                        headers={'Content-Disposition': f'attachment; filename="Completed {envelope["ref"]}.pdf"'})

    @app.get('/api/esign/attachments/{file_id}')
    def api_reply_file(file_id: str, request: Request):
        with db.engine.begin() as c:
            a = actor_of(request, c)
            row = c.execute(select(inbound_files, inbound.c.envelope_id).join(inbound, inbound.c.id == inbound_files.c.inbound_id).where(inbound_files.c.id == file_id)).mappings().first()
            if not row or not row['envelope_id']:
                raise HTTPException(404, 'Attachment not found.')
            envelope = get_envelope(c, a, row['envelope_id'], right='view')
            db.log(c, a, 'esign.attachment_downloaded', envelope['client_id'], {'envelope': envelope['ref'], 'file': row['name']})
        return Response(bytes(row['body']), media_type='application/octet-stream',
                        headers={'Content-Disposition': 'attachment; filename="' + row['name'].replace('"', '') + '"', 'X-Content-Type-Options': 'nosniff'})

    def _action(envelope_id, request, fn, *args):
        ip, ua = _actor_info(request)
        with write_tx() as c:
            a = actor_of(request, c)
            get_envelope(c, a, envelope_id, right='correct' if fn in (void, correct) else 'send')
            envelope = lock(c, envelope_id)
            result = fn(c, a, envelope, *args, ip, ua) if fn in (send, void, correct) else fn(c, a, envelope, *args)
            return {'ok': True, 'result': result, 'envelope': detail(c, a, get_envelope(c, a, envelope_id, right='view'))}

    @app.post('/api/esign/envelopes/{envelope_id}/send')
    def api_send(envelope_id: str, request: Request):
        return _action(envelope_id, request, send)

    @app.post('/api/esign/envelopes/{envelope_id}/void')
    def api_void(envelope_id: str, request: Request, payload: dict = Body(...)):
        return _action(envelope_id, request, void, payload.get('reason'))

    @app.post('/api/esign/envelopes/{envelope_id}/resend')
    def api_resend(envelope_id: str, request: Request, payload: dict = Body(default={})):
        return _action(envelope_id, request, resend, payload.get('recipient_id'))

    @app.post('/api/esign/envelopes/{envelope_id}/correct')
    def api_correct(envelope_id: str, request: Request, payload: dict = Body(...)):
        return _action(envelope_id, request, correct, payload)

    @app.post('/api/esign/envelopes/{envelope_id}/delete')
    def api_delete(envelope_id: str, request: Request):
        with write_tx() as c:
            a = actor_of(request, c)
            get_envelope(c, a, envelope_id, right='correct')
            envelope = lock(c, envelope_id)
            delete_draft(c, envelope)
            db.log(c, a, 'esign.deleted', envelope['client_id'], {'envelope': envelope['ref'], 'template': envelope['status'] == 'template'})
            return {'ok': True}

    @app.post('/api/esign/envelopes/{envelope_id}/copy')
    def api_copy(envelope_id: str, request: Request, payload: dict = Body(default={})):
        with write_tx() as c:
            a = actor_of(request, c)
            source = get_envelope(c, a, envelope_id, right='view')
            template_name = clean(payload.get('template_name'), 'Template name', 150) or None
            client_id = payload.get('client_id') or None
            if client_id and not c.execute(select(db.clients.c.id).where(db.clients.c.id == client_id, sec.scope(a, db.clients.c.owner_id, 'send'), db.clients.c.deleted_at.is_(None))).first():
                raise HTTPException(404, 'Client not found.')
            target = copy(c, a, source, as_template=template_name, client_id=client_id if source['status'] == 'template' else None,
                          keep_people=payload.get('keep_people') if isinstance(payload.get('keep_people'), list) else payload.get('keep_people') is True)
            db.log(c, a, 'esign.template_saved' if template_name else 'esign.copied', target['client_id'],
                   {'envelope': source['ref'], 'new': target['ref'], 'template': template_name or ''})
            return detail(c, a, get_envelope(c, a, target['id'], right='view'))

    @app.post('/api/esign/envelopes/{envelope_id}/sign-now')
    def api_sign_now(envelope_id: str, request: Request):
        with write_tx() as c:
            a = actor_of(request, c)
            envelope = c.execute(select(envelopes).where(envelopes.c.id == envelope_id, envelopes.c.status == 'sent', sec.company_scope(a, envelopes.c.entity))).mappings().first()
            r = c.execute(select(recipients).where(recipients.c.envelope_id == envelope_id, func.lower(recipients.c.email) == a['email'].lower(),
                                                   recipients.c.status.in_(OPEN_STATUSES), recipients.c.role.in_(('signer', 'viewer')))
                          .order_by(recipients.c.routing_order)).mappings().first() if envelope else None
            if not r:
                raise HTTPException(404, 'Nothing is waiting for your signature on this envelope.')
            return {'url': '/sign/' + issue_token(c, r['id'], 'portal')}

    @app.post('/api/esign/envelopes/{envelope_id}/host/{recipient_id}')
    def api_host(envelope_id: str, recipient_id: str, request: Request):
        """Start an in-person signing on this device: only the host (or the sender) can, and only when it is that signer's turn."""
        with write_tx() as c:
            a = actor_of(request, c)
            envelope = c.execute(select(envelopes).where(envelopes.c.id == envelope_id, sec.company_scope(a, envelopes.c.entity))).mappings().first()
            r = c.execute(select(recipients).where(recipients.c.id == recipient_id, recipients.c.envelope_id == envelope_id, recipients.c.role == 'in_person')
                          ).mappings().first() if envelope else None
            if not r or (r['host_id'] != a['id'] and envelope['owner_id'] != a['id']):
                raise HTTPException(404, 'No in-person signing for you to host on this envelope.')
            if envelope['status'] != 'sent' or r['status'] not in OPEN_STATUSES:
                raise HTTPException(409, 'This in-person signing is not ready: it is not this signer\'s turn, or they have finished.')
            return {'url': '/sign/' + issue_token(c, r['id'], 'in_person')}

    # ---- company mailboxes
    @app.get('/api/esign/mailboxes')
    def api_mailboxes(request: Request):
        with db.engine.connect() as c:
            a = actor_of(request, c)
            full = a['role'] == 'super_admin'
            names = [n for n in ENTITIES if full or n in a['companies']]
            return {'mailboxes': [mailer.public(mailer.load(c, n), full) for n in names], 'can_manage': full}

    def _super(c, request):
        a = actor_of(request, c)
        if a['role'] != 'super_admin':
            raise HTTPException(403, 'Only a Super Admin can manage company mailboxes.')
        return a

    @app.post('/api/esign/mailboxes/{index}')
    def api_mailbox_save(index: int, request: Request, payload: dict = Body(...)):
        with write_tx() as c:
            a = _super(c, request)
            name = list(ENTITIES)[index] if 0 <= index < len(ENTITIES) else ''
            try:
                box = mailer.save(c, a, name, payload)
            except mailer.secretbox.SecretKeyMissing as exc:
                raise HTTPException(503, str(exc)) from None
            return mailer.public(box, True)

    @app.post('/api/esign/mailboxes/{index}/test')
    def api_mailbox_test(index: int, request: Request, payload: dict = Body(...)):
        with db.engine.connect() as c:
            a = _super(c, request)
            name = list(ENTITIES)[index] if 0 <= index < len(ENTITIES) else ''
            get_entity(name)
            what = payload.get('what')
            result = {'at': now(), 'what': what}
            resumed = False
            try:  # network work happens outside any write transaction
                if what == 'send':
                    mailer.send_test(c, name, payload.get('to') or a['email'])
                    resumed = True
                    result.update(ok=True, message=f"Test email sent to {payload.get('to') or a['email']}. Check that inbox (and its spam folder).")
                elif what == 'inbox':
                    count = mailer.check_inbox(c, name)
                    result.update(ok=True, message=f'Signed in to the inbox. It holds {count} message{"s" if count != 1 else ""}. Replies and bounces will be read from now on.')
                else:
                    raise ValueError('Choose a test.')
            except (ValueError, mailer.MailboxNotReady) as exc:
                result.update(ok=False, message=str(exc))
            except Exception as exc:  # noqa: BLE001  (the real reason is shown to the Super Admin)
                result.update(ok=False, message=mailer._describe(exc))
        with write_tx() as c:
            if resumed:
                mailer.resume(c, name)      # the mailbox works again: queued email goes out now
            box = mailer.load(c, name)
            tests = dict(box['last_test'] or {})
            tests[what or 'unknown'] = result
            if c.execute(select(mailer.mailboxes.c.entity).where(mailer.mailboxes.c.entity == name)).first():
                c.execute(update(mailer.mailboxes).where(mailer.mailboxes.c.entity == name).values(last_test=tests))
            db.log(c, a, 'mailbox.tested', detail={'entity': name, 'what': what, 'ok': result['ok']})
            return result

    # ---- public verification of completed documents
    @app.get('/api/verify/{sha256}')
    def api_verify(sha256: str, request: Request):
        if not re.fullmatch(r'[0-9a-f]{64}', sha256):
            raise HTTPException(400, 'Invalid fingerprint.')
        with write_tx() as c:
            if not sec.rate_limit(c, 'verify:' + (request.client.host if request.client else ''), 60):
                raise HTTPException(429, 'Too many checks. Try again later.')
            doc = c.execute(select(documents.c.name, envelopes.c.ref, envelopes.c.entity, envelopes.c.completed_at).join(envelopes, envelopes.c.id == documents.c.envelope_id)
                            .where(documents.c.final_sha256 == sha256, envelopes.c.status == 'completed')).mappings().first()
            if not doc:
                cert = c.execute(select(envelopes.c.ref, envelopes.c.entity, envelopes.c.completed_at).where(envelopes.c.certificate_sha256 == sha256)).mappings().first()
                doc = dict(cert, name='Certificate of Completion') if cert else None
        if not doc:
            return {'match': False}
        return {'match': True, 'document': doc['name'], 'envelope': doc['ref'], 'company': doc['entity'], 'completed_at': doc['completed_at']}

    @app.get('/verify')
    def verify_page():
        return HTMLResponse(static_assets.page('verify.html'))

    # ---- signer pages and API
    @app.get('/sign/{token}')
    def sign_link(token: str, request: Request):
        return open_link(token, request)

    @app.get('/sign/r/{recipient_id}/')
    def sign_page(recipient_id: str, request: Request):
        with db.engine.connect() as c:
            try:
                session, r, envelope = signer_session(c, request, recipient_id, need_verified=False)
            except HTTPException:
                return _message_page('Open the link from your email', 'For your security, documents open only from the link in the email you received.', 401)
        page = static_assets.page('sign.html').replace('__CSRF__', session['csrf']).replace('__MESSAGE_TITLE__', '').replace('__MESSAGE_BODY__', '')
        return HTMLResponse(page)

    @app.get('/sign/r/{recipient_id}/api/state')
    def sign_state(recipient_id: str, request: Request):
        with write_tx() as c:
            session, r, envelope = signer_session(c, request, recipient_id, need_verified=False)
            if session['verified']:
                mark_delivered(c, r, envelope, request)
                r = dict(c.execute(select(recipients).where(recipients.c.id == recipient_id)).mappings().one())
            return signer_state(c, session, r, envelope, request)

    def _sign_write(recipient_id, request, fn, *args, need_verified=True):
        with write_tx() as c:
            session, r, envelope = signer_session(c, request, recipient_id, write=True, need_verified=need_verified)
            failure = fn(c, session, r, envelope, *args, request)
            r = dict(c.execute(select(recipients).where(recipients.c.id == recipient_id)).mappings().one())
            envelope = dict(c.execute(select(envelopes).where(envelopes.c.id == r['envelope_id'])).mappings().one())
            session = dict(c.execute(select(sign_sessions).where(sign_sessions.c.id == session['id'])).mappings().one())
            state = signer_state(c, session, r, envelope, request)
        if failure is not None:
            raise failure
        return state

    @app.post('/sign/r/{recipient_id}/api/verify')
    def sign_verify(recipient_id: str, request: Request, payload: dict = Body(...)):
        return _sign_write(recipient_id, request, verify_code, payload.get('code', ''), need_verified=False)

    @app.post('/sign/r/{recipient_id}/api/consent')
    def sign_consent(recipient_id: str, request: Request):
        return _sign_write(recipient_id, request, consent)

    @app.post('/sign/r/{recipient_id}/api/adopt')
    def sign_adopt(recipient_id: str, request: Request, payload: dict = Body(...)):
        return _sign_write(recipient_id, request, adopt, payload)

    @app.post('/sign/r/{recipient_id}/api/finish')
    def sign_finish(recipient_id: str, request: Request, payload: dict = Body(...)):
        return _sign_write(recipient_id, request, finish, payload.get('values', {}))

    @app.post('/sign/r/{recipient_id}/api/save')
    def sign_save(recipient_id: str, request: Request, payload: dict = Body(...)):
        return _sign_write(recipient_id, request, save_progress, payload.get('values', {}))

    @app.post('/sign/r/{recipient_id}/api/reassign')
    def sign_reassign(recipient_id: str, request: Request, payload: dict = Body(...)):
        return _sign_write(recipient_id, request, reassign, payload)

    @app.post('/sign/r/{recipient_id}/api/attachment')
    def sign_attachment(recipient_id: str, request: Request, payload: dict = Body(...)):
        with db.engine.connect() as c:          # the session must be valid before the file is processed
            signer_session(c, request, recipient_id)
        return _sign_write(recipient_id, request, attach, prepare_attachment(payload))

    @app.post('/sign/r/{recipient_id}/api/acknowledge')
    def sign_ack(recipient_id: str, request: Request):
        return _sign_write(recipient_id, request, acknowledge)

    @app.post('/sign/r/{recipient_id}/api/decline')
    def sign_decline(recipient_id: str, request: Request, payload: dict = Body(...)):
        return _sign_write(recipient_id, request, decline, payload.get('reason', ''))

    def _signer_doc(c, request, recipient_id, document_id, light=False):
        session, r, envelope = signer_session(c, request, recipient_id)
        columns = [col for col in documents.c if col.name not in ('pdf', 'final_pdf')] if light else [documents]
        row = c.execute(select(*columns).where(documents.c.id == document_id, documents.c.envelope_id == envelope['id'])).mappings().first()
        if not row:
            raise HTTPException(404, 'Document not found.')
        if r['role'] != 'cc' and r['status'] in OPEN_STATUSES and envelope['status'] == 'sent' and not r['consent_at']:
            raise HTTPException(403, 'Agree to use electronic records and signatures first.')
        return session, r, envelope, row

    @app.get('/sign/r/{recipient_id}/page/{document_id}/{page}.png')
    def sign_page_image(recipient_id: str, document_id: str, page: int, request: Request):
        with db.engine.connect() as c:
            _, _, _, row = _signer_doc(c, request, recipient_id, document_id, light=True)
            pages = row['pages']
            if not 1 <= page <= pages:
                raise HTTPException(404, 'Page not found.')
            png = page_png(c, document_id, page, pages)
        return Response(png, media_type='image/png', headers={'Cache-Control': 'private, max-age=86400, immutable'})

    @app.get('/sign/r/{recipient_id}/document/{document_id}')
    def sign_document(recipient_id: str, document_id: str, request: Request, inline: int = 0):
        ip, ua = _actor_info(request)
        with write_tx() as c:
            _, r, envelope, row = _signer_doc(c, request, recipient_id, document_id)
            completed = envelope['status'] == 'completed' and row['final_pdf']
            body = bytes(row['final_pdf'] if completed else row['pdf'])
            name = re.sub(r'\.pdf$', '', row['name'], flags=re.I) + (' (completed)' if completed else '') + '.pdf'
            record(c, envelope['id'], 'downloaded', r['name'], recipient_id=r['id'], ip=ip, ua=ua, detail={'document': name})
        return Response(body, media_type='application/pdf', headers=_pdf_headers(name, inline))

    def _pdf_headers(name: str, inline) -> dict:
        """inline=1: shown inside the signing page to print it (only this site may frame it); otherwise a download."""
        safe = name.replace('"', '')
        return {'Content-Disposition': f'inline; filename="{safe}"', 'X-TFSC-Frame': 'self'} if inline else {'Content-Disposition': f'attachment; filename="{safe}"'}

    @app.get('/sign/r/{recipient_id}/print-all')
    def sign_print_all(recipient_id: str, request: Request):
        """Every document of the envelope in one PDF, for printing; with the Certificate of Completion at the end once everyone
        has signed. Before that, the documents as they stand (the signed copies are prepared when the last person signs)."""
        ip, ua = _actor_info(request)
        with write_tx() as c:
            _, r, envelope = signer_session(c, request, recipient_id)
            completed = envelope['status'] == 'completed'
            parts = [bytes(x[1] if completed and x[1] else x[0]) for x in c.execute(select(documents.c.pdf, documents.c.final_pdf).where(
                documents.c.envelope_id == envelope['id'], documents.c.source != 'attachment').order_by(documents.c.position))]
            if not parts:
                raise HTTPException(404, 'There is nothing to print.')
            if completed and envelope['certificate']:
                parts.append(bytes(envelope['certificate']))
            record(c, envelope['id'], 'printed', r['name'], recipient_id=r['id'], ip=ip, ua=ua, detail={'documents': len(parts)})
        return Response(esign_pdf.combine(parts), media_type='application/pdf', headers=_pdf_headers(f"Documents {envelope['ref']}.pdf", 1))

    @app.get('/sign/r/{recipient_id}/completed')
    def sign_completed(recipient_id: str, request: Request):
        ip, ua = _actor_info(request)
        with write_tx() as c:
            _, r, envelope = signer_session(c, request, recipient_id)
            if envelope['status'] != 'completed' or r['status'] == 'declined':
                raise HTTPException(404, 'The documents are not completed yet.')
            parts = [bytes(x[0]) for x in c.execute(select(documents.c.final_pdf).where(documents.c.envelope_id == envelope['id']).order_by(documents.c.position))]
            record(c, envelope['id'], 'downloaded', r['name'], recipient_id=r['id'], ip=ip, ua=ua, detail={'document': f"Completed {envelope['ref']}.pdf"})
        return Response(esign_pdf.combine(parts + [bytes(envelope['certificate'])]), media_type='application/pdf',
                        headers={'Content-Disposition': f'attachment; filename="Completed {envelope["ref"]}.pdf"'})

    @app.exception_handler(mailer.secretbox.SecretKeyMissing)
    async def _missing_key(request, exc):
        return JSONResponse({'error': str(exc)}, 503)
