"""Correct an envelope that is out for signature (release 5.6), like DocuSign's Correct, and more:

* Edit the wording: change the agreement's details (dates, the client's name and address, the signatory, governing state,
  notice, payment and cure days, additional terms) and the wording of any clause. The agreement is generated again with the
  same reference, the new copy takes the old one's place in the envelope, and everyone signs again.
* Documents: replace a document with another file, take one out, or add one.

Nothing is thrown away. The agreement as it was before each correction (its details and its files) is kept in
contract_revisions and document_archive; a document taken out of the envelope is kept in esign_removed_documents. The links
in earlier emails stop working at once, everyone who already signed is asked to sign again, and the envelope's activity
shows who changed what and when.

A correction is refused when it would change something already settled: an agreement released by a CRM review (its files
must match the released copies), or one already signed in another envelope.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import tempfile
import time
from copy import deepcopy
from pathlib import Path

from fastapi import Body, HTTPException, Request
from sqlalchemy import delete, func, select, update

import database as db
import esign
import esign_pdf
import references
import security as sec
import wording
from esign_db import contract_revisions, document_archive, document_facts, documents, envelopes, fields, recipients, removed_documents, sign_sessions, tokens

log = logging.getLogger('tfsc.corrections')

# The details of an agreement that can be corrected: key, label, kind, limit, required.
DETAILS = (
    ('client_name', 'Client legal name', 'text', 200, True),
    ('address', 'Client legal address', 'text', 500, True),
    ('client_signatory', 'Client signatory', 'text', 150, False),
    ('client_title', 'Client title', 'text', 150, False),
    ('client_email', 'Client notice email', 'email', 200, False),
    ('effective_date', 'Effective date', 'date', 10, True),
    ('baa_effective_date', 'BAA effective date', 'date', 10, True),
    ('governing_state', 'Governing state', 'state', 50, True),
    ('notice_days', 'Notice period (days)', 'days', 3, True),
    ('payment_days', 'Payment due (days)', 'days', 3, True),
    ('cure_days', 'Cure period (days)', 'days', 3, True),
    ('special_terms', 'Additional agreed terms', 'long', 6000, False),
)
DEFAULT_FIELDS = ('initials', 'signature', 'name', 'title', 'date_signed')
MAX_FILE = 15_000_000


# ------------------------------------------------------------------ what may be corrected
def _contract(c, envelope: dict) -> dict | None:
    if not envelope.get('contract_id'):
        return None
    row = c.execute(select(db.contracts).where(db.contracts.c.id == envelope['contract_id'])).mappings().first()
    return dict(row) if row else None


def blocked(c, envelope: dict, contract: dict | None) -> str:
    """Why the wording of this envelope's agreement cannot be corrected here ('' when it can)."""
    if envelope['status'] != 'sent':
        return 'Only an envelope that is waiting for signatures can be corrected.'
    if not contract:
        return 'This envelope was not made from an agreement generated here, so there is no wording to edit. Use Replace, remove or add documents instead.'
    import crm_bridge
    if c.execute(select(crm_bridge.reviews.c.id).where(crm_bridge.reviews.c.job_id == (references.job_of(contract['id']) or contract['id'].lower()))).first():
        return ('This agreement was released through a review in the CRM, so its files must stay exactly as released. '
                'Generate a corrected agreement and send it in a new envelope.')
    other = c.execute(select(envelopes.c.ref).where(envelopes.c.contract_id == contract['id'], envelopes.c.id != envelope['id'],
                                                    envelopes.c.status.in_(('completing', 'completed')))).scalar()
    if other:
        return f'This agreement was already signed in envelope {other}, so it is not changed. Generate a corrected agreement and send it in a new envelope.'
    if not generated_docs(c, envelope, contract):
        return 'The agreement generated here is no longer in this envelope (it was replaced by an uploaded copy). Use Replace, remove or add documents instead.'
    return ''


def generated_docs(c, envelope: dict, contract: dict) -> list[dict]:
    """The envelope's documents that are this agreement's generated PDFs (a BAA, Services Agreement or NDA)."""
    pdf_ids = {r[0]: r[1] for r in c.execute(select(db.documents.c.id, db.documents.c.agreement).where(db.documents.c.contract_id == contract['id'],
                                                                                                       db.documents.c.kind == 'pdf'))}
    rows = c.execute(select(documents.c.id, documents.c.name, documents.c.agreement, documents.c.source_document_id, documents.c.position)
                     .where(documents.c.envelope_id == envelope['id'], documents.c.source == 'generated').order_by(documents.c.position)).mappings().all()
    return [dict(r) for r in rows if r['source_document_id'] in pdf_ids and r['agreement'] in wording.KINDS]


def _signed(c, envelope: dict) -> list[dict]:
    return [dict(r) for r in c.execute(select(recipients.c.id, recipients.c.name, recipients.c.email).where(
        recipients.c.envelope_id == envelope['id'], recipients.c.status.in_(esign.DONE_STATUSES))).mappings()]


# ------------------------------------------------------------------ the wording screen
def complete(payload: dict) -> dict:
    """What the document builders need, for agreements stored before every value was filled in by validation."""
    import server as legacy
    out = dict(payload)
    out.setdefault('baa_effective_date', out.get('effective_date'))
    for key in ('notice_days', 'payment_days', 'cure_days', 'nda_term_years', 'nda_survival_years', 'nda_purpose', 'provider_address'):
        if not out.get(key) and key in legacy.DEFAULTS:
            out[key] = legacy.DEFAULTS[key]
    return out


def _blocks(c, payload: dict, kind: str, reference: str) -> list[dict]:
    import companies
    import server as legacy
    legacy.DATA_DIR = db.DATA
    return legacy.build_documents(dict(complete(payload), document_types=[kind]), reference, companies.profile(c, payload['entity'], with_image=False))[0]['blocks']


def detail_value(payload: dict, key: str):
    value = payload.get(key)
    if key == 'governing_state' and not value:
        from entities import get_entity
        value = get_entity(payload['entity'])['governing_state']
    if key == 'baa_effective_date':
        value = value or payload.get('effective_date')
    if key in ('notice_days', 'payment_days', 'cure_days'):
        import server as legacy
        value = value or legacy.DEFAULTS[key]
    return '' if value is None else value


def view(c, actor: dict, envelope: dict) -> dict:
    contract = _contract(c, envelope)
    reason = blocked(c, envelope, contract)
    out = {'envelope': {'id': envelope['id'], 'ref': envelope['ref'], 'version': envelope['version'], 'subject': envelope['subject']},
           'blocked': reason, 'signed': [r['name'] or r['email'] for r in _signed(c, envelope)], 'documents': [], 'details': [],
           'fields': [{'token': wording.TOKEN[k], 'label': label} for k, label in wording.FIELDS]}
    if reason:
        return out
    payload = contract['payload']
    kinds = set(payload.get('document_types') or [])
    for key, label, kind, limit, required in DETAILS:
        if key == 'baa_effective_date' and 'baa' not in kinds:
            continue
        out['details'].append({'key': key, 'label': label, 'type': kind, 'limit': limit, 'required': required, 'value': detail_value(payload, key)})
    import server as legacy
    out['states'] = sorted(legacy.STATES)
    stored = payload.get('wording') or {}
    for doc in generated_docs(c, envelope, contract):
        kind = doc['agreement']
        locks = {k: bool(r['locked']) for k, r in wording.library(c, contract['entity'], kind).items()}
        items = []
        for x in wording.clauses(_blocks(c, payload, kind, contract['id'])):
            items.append({'key': x['key'], 'heading': x['heading'], 'level': x['level'], 'text': x['text'],
                          'changed': x['key'] in (stored.get(kind) or {}), 'locked': locks.get(x['key'], False) and actor['role'] != 'super_admin'})
        out['documents'].append({'id': doc['id'], 'name': doc['name'], 'kind': kind, 'title': wording.KINDS[kind], 'clauses': items})
    return out


# ------------------------------------------------------------------ the corrected agreement
def _detail(key: str, label: str, kind: str, limit: int, required: bool, raw):
    import server as legacy
    if kind == 'date':
        return legacy.date_value(raw, label)
    if kind == 'days':
        return legacy.whole(raw, label, legacy.DEFAULTS[key], 1, 180)
    value = legacy.clean(raw, label, required, limit, typography=kind == 'long')
    if kind == 'email' and value and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
        raise ValueError('Enter a valid client notice email address or leave it blank.')
    if kind == 'state':
        value = next((x for x in legacy.STATES if x.casefold() == value.casefold()), value)
        if value not in legacy.STATES:
            raise ValueError('Use the full name of a US state or District of Columbia for governing law.')
    return value


def _same(a: str, b: str) -> bool:
    return re.sub(r'\s+', ' ', str(a or '')).strip() == re.sub(r'\s+', ' ', str(b or '')).strip()


def corrected_payload(c, actor: dict, contract: dict, body: dict) -> tuple[dict, dict]:
    """The agreement's payload with the submitted details and clauses, and the list of what changed."""
    old = contract['payload']
    new = deepcopy(old)
    changes = {'details': [], 'clauses': []}
    given = body.get('details') if isinstance(body.get('details'), dict) else {}
    for key, label, kind, limit, required in DETAILS:
        if key not in given:
            continue
        value = _detail(key, label, kind, limit, required, given[key])
        before = detail_value(old, key)
        if str(value) != str(before):
            new[key] = value
            changes['details'].append({'key': key, 'label': label, 'before': str(before)[:300], 'after': str(value)[:300]})
    texts = body.get('clauses') if isinstance(body.get('clauses'), dict) else {}
    kinds = set(old.get('document_types') or [])
    stored = deepcopy(new.get('wording') or {})
    for kind, items in texts.items():
        if kind not in wording.KINDS or kind not in kinds or not isinstance(items, dict):
            raise HTTPException(400, 'Edit the clauses of an agreement in this envelope.')
        current = {x['key']: x for x in wording.clauses(_blocks(c, old, kind, contract['id']))}
        locks = {k for k, r in wording.library(c, contract['entity'], kind).items() if r['locked']}
        data = dict(new, effective_date=new.get('baa_effective_date') or new.get('effective_date')) if kind == 'baa' else new
        for key, text in items.items():
            if key not in current:
                raise HTTPException(400, 'A clause you edited is no longer in the agreement. Reload and try again.')
            heading = current[key]['heading'] or 'The opening'
            if key in locks and actor['role'] != 'super_admin':
                raise HTTPException(403, f'"{heading}" is locked in the clause library. Only a Super Admin can change it.')
            if text is None:                                   # put back the standard (or library) wording
                if key in (stored.get(kind) or {}):
                    stored[kind].pop(key)
                    changes['clauses'].append({'agreement': kind, 'key': key, 'heading': heading[:200], 'standard': True})
                continue
            value = wording.check_text(text, heading, strict=False)
            if _same(value, current[key]['text']):
                continue
            stored.setdefault(kind, {})[key] = wording.unfill(value, data, kind, contract['id'])
            changes['clauses'].append({'agreement': kind, 'key': key, 'heading': heading[:200], 'before': current[key]['text'][:4000], 'after': value[:4000]})
    stored = {k: v for k, v in stored.items() if v}
    if stored:
        new['wording'] = stored
    else:
        new.pop('wording', None)
    return new, changes


def summary_text(changes: dict) -> str:
    """'What changed' in the email to the client: plain words, no internal names."""
    lines = []
    for x in changes.get('details', []):
        lines.append(f"{x['label']}: {x['after'] or '(removed)'}")
    for x in changes.get('clauses', []):
        title = wording.KINDS.get(x['agreement'], 'Agreement')
        lines.append(f"{title}, {x['heading']}: " + ('standard wording restored' if x.get('standard') else 'wording updated'))
    for x in changes.get('documents', []):
        lines.append(x)
    return '\n'.join(lines[:30])


def render(payload: dict, reference: str, company: dict) -> list[dict]:
    """Every agreement of the payload as Word and PDF, like the generation worker: [{agreement, kind, body}]."""
    import server as legacy
    from document_engine import convert_to_pdf, generate_docx
    legacy.DATA_DIR = db.DATA
    out = []
    with tempfile.TemporaryDirectory(prefix='tfsc-correct-') as temporary:
        temp = Path(temporary)
        for i, doc in enumerate(legacy.build_documents(complete(payload), reference, company)):
            stem = doc.get('stem', legacy.DOCUMENT_STEMS.get(doc['type'], 'DOC')) + ' ' + reference
            folder = temp / str(i)
            folder.mkdir()
            word, pdf = folder / (stem + '.docx'), folder / (stem + '.pdf')
            generate_docx(doc['blocks'], doc['data'], reference, word)
            convert_to_pdf(word, pdf)
            for path, kind in ((word, 'docx'), (pdf, 'pdf')):
                body = path.read_bytes()
                if len(body) < 1000:
                    raise ValueError('The corrected document could not be created completely. Please try again.')
                out.append({'agreement': doc['type'], 'kind': kind, 'body': body})
    return out


def archive_contract(c, actor: dict, contract: dict, reason: str, changes: dict, envelope_id: str) -> str:
    """The agreement as it is now (details and every file) kept before it is corrected. Returns the revision id."""
    number = (c.execute(select(func.max(contract_revisions.c.revision)).where(contract_revisions.c.contract_id == contract['id'])).scalar() or 0) + 1
    rid = db.uid()
    c.execute(contract_revisions.insert().values(id=rid, contract_id=contract['id'], revision=number, payload=contract['payload'], reason=reason, changes=changes,
                                                 envelope_id=envelope_id, created=time.time(), created_by=actor['id']))
    for d in c.execute(select(db.documents).where(db.documents.c.contract_id == contract['id'])).mappings():
        c.execute(document_archive.insert().values(id=db.uid(), revision_id=rid, document_id=d['id'], name=d['name'], kind=d['kind'], agreement=d['agreement'],
                                                   path=d['path'], sha256=d['sha256'], size=d['size'], body=d['body']))
    return rid


def take_out(c, actor: dict, envelope: dict, doc: dict, reason: str, replaced_by: str | None = None) -> dict:
    """A document leaves the envelope: kept in esign_removed_documents with its file, its fields and facts go."""
    row = c.execute(select(documents).where(documents.c.id == doc['id'], documents.c.envelope_id == envelope['id'])).mappings().first()
    if not row:
        raise HTTPException(404, 'Document not found.')
    row = dict(row)
    c.execute(removed_documents.insert().values(id=row['id'], envelope_id=envelope['id'], name=row['name'], source=row['source'], source_document_id=row['source_document_id'],
                                                agreement=row['agreement'], pdf=row['pdf'], sha256=row['sha256'], pages=row['pages'], reason=reason,
                                                replaced_by=replaced_by, removed_at=time.time(), removed_by=actor['id']))
    old_fields = [dict(f) for f in c.execute(select(fields).where(fields.c.document_id == row['id'], fields.c.envelope_id == envelope['id'])).mappings()]
    c.execute(delete(fields).where(fields.c.document_id == row['id'], fields.c.envelope_id == envelope['id']))
    c.execute(delete(document_facts).where(document_facts.c.document_id == row['id']))
    c.execute(delete(documents).where(documents.c.id == row['id']))
    row['fields'] = old_fields
    return row


def put_in(c, envelope: dict, name: str, pdf: bytes, source: str, position: int, source_document_id=None, agreement=None) -> dict:
    sizes = esign_pdf.inspect(pdf)
    row = dict(id=db.uid(), envelope_id=envelope['id'], position=position, name=esign.clean(name, 'Document name', 200, True), source=source,
               source_document_id=source_document_id, agreement=agreement, pdf=pdf, sha256=esign_pdf.sha256(pdf), pages=len(sizes), page_sizes=sizes,
               created=esign.now(), recipient_id=None)
    c.execute(documents.insert().values(**row))
    return row


def _sides(old: dict, people: dict) -> tuple[str | None, str | None]:
    """Who signed the client's column and who the company's on the document taken out (from its fields)."""
    sigs = [f for f in old['fields'] if f['kind'] == 'signature' and f['recipient_id'] in people]
    client = company = None
    anchors = esign.anchors_of(bytes(old['pdf']), old['sha256']) if sigs else None
    if anchors:
        spot = {side: esign_pdf.placement(anchors[side]['signature'], 'signature') for side in ('client', 'company') if anchors.get(side, {}).get('signature')}
        far = float('inf')

        def distance(f, side):
            # a signature placed elsewhere (another page, a witness line) is not the signature column's
            if side not in spot or f['page'] != anchors['page']:
                return far
            d = abs(spot[side]['x'] - f['x']) + abs(spot[side]['y'] - f['y'])
            return d if d <= 150 else far
        near_client = [f for f in sigs if distance(f, 'client') < far and distance(f, 'client') <= distance(f, 'company')]
        near_company = [f for f in sigs if distance(f, 'company') < distance(f, 'client')]
        if near_client:
            client = min(near_client, key=lambda f: distance(f, 'client'))['recipient_id']
        if near_company:
            company = min(near_company, key=lambda f: distance(f, 'company'))['recipient_id']
            company = None if company == client else company
    if not client:
        counted = {}
        for f in old['fields']:
            if f['recipient_id'] in people and people[f['recipient_id']]['id'] != company:
                counted[f['recipient_id']] = counted.get(f['recipient_id'], 0) + 1
        client = max(counted, key=counted.get) if counted else None
    if not client:
        signers = sorted((r for r in people.values() if r['role'] in esign.SIGNING_ROLES and r['role_name'] != 'Company signer'), key=lambda r: r['routing_order'])
        client = signers[0]['id'] if signers else None
    return client, company


def _keep_fields(c, envelope: dict, old: dict, new: dict, people: dict, placed: set) -> int:
    """Fields the sender placed on the document taken out, kept on the same page of the new one (on a corrected agreement the
    automatic ones of the people in placed are placed again instead). Returns how many were kept."""
    rows, ids = [], {}
    for f in old['fields']:
        if f['recipient_id'] not in people or f['page'] > new['pages']:
            continue
        if f['recipient_id'] in placed and (f['kind'] in DEFAULT_FIELDS or str(f['label'] or '').startswith('Fee option for')):
            continue
        width, height = new['page_sizes'][f['page'] - 1][:2]
        w, h = min(f['w'], width), min(f['h'], height)
        row = dict(id=db.uid(), envelope_id=envelope['id'], document_id=new['id'], recipient_id=f['recipient_id'], page=f['page'], kind=f['kind'],
                   x=round(min(max(0.0, f['x']), width - w), 2), y=round(min(max(0.0, f['y']), height - h), 2), w=w, h=h, required=f['required'],
                   label=f['label'], options=dict(f['options'] or {}), value=None, filled_at=None)
        ids[f['id']] = row['id']
        rows.append(row)
    for row in rows:
        condition = row['options'].get('condition')
        if condition:
            if condition.get('field') in ids:
                row['options']['condition'] = dict(condition, field=ids[condition['field']])
            else:
                row['options'].pop('condition')
        c.execute(fields.insert().values(**row))
    return len(rows)


def restart_signing(c, actor: dict, envelope: dict, text: str) -> dict:
    """Everyone signs the corrected documents again: earlier links and sessions stop working at once, every value filled in
    is cleared, and each person gets an email saying what changed (and that their earlier signature no longer applies)."""
    people = [dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope['id'])).mappings()]
    again = [r for r in people if r['status'] not in esign.INACTIVE + ('declined',)]
    signed = [r['id'] for r in again if r['status'] in esign.DONE_STATUSES]
    for r in again:
        c.execute(delete(tokens).where(tokens.c.recipient_id == r['id']))
        c.execute(delete(sign_sessions).where(sign_sessions.c.recipient_id == r['id']))
    c.execute(update(fields).where(fields.c.envelope_id == envelope['id'], fields.c.recipient_id.in_([r['id'] for r in again] or [''])).values(value=None, filled_at=None))
    if again:
        c.execute(update(recipients).where(recipients.c.id.in_([r['id'] for r in again])).values(
            status='created', sent_at=None, delivered_at=None, signed_at=None, consent_at=None, progress=None, auth_failures=0, delivery='pending', delivery_error=None,
            reminders_sent=0, last_reminder_at=None, reminder_anchor=None, reminder_final_notice_at=None))
    settings = dict(envelope['settings'] or {}, correction={'text': text[:2000], 'to': [r['id'] for r in again], 'signed': signed, 'at': esign.now()})
    c.execute(update(envelopes).where(envelopes.c.id == envelope['id']).values(settings=settings, updated=esign.now(), version=envelope['version'] + 1))
    fresh = dict(envelope, settings=settings, version=envelope['version'] + 1)
    esign.advance(c, fresh)
    return {'signed_before': len(signed), 'notified': len(again)}


def _check_version(body: dict, envelope: dict) -> None:
    if body.get('version') is not None and str(body['version']) != str(envelope['version']):
        raise HTTPException(409, 'Someone else changed this envelope while you had it open. Reload the envelope, check their change, then make yours.')


def _reason(body: dict) -> str:
    return esign.clean(body.get('reason'), 'Reason for the correction', 500, True)


def revise(request: Request, envelope_id: str, body: dict) -> dict:
    """Correct the wording: regenerate the agreement, put the new copy in the envelope, everyone signs again."""
    import companies
    ip, ua = esign._actor_info(request)
    with db.engine.connect() as c:
        actor = sec.get_actor(request, c)
        envelope = esign.get_envelope(c, actor, envelope_id, right='correct')
        _check_version(body, envelope)
        contract = _contract(c, envelope)
        reason_blocked = blocked(c, envelope, contract)
        if reason_blocked:
            raise HTTPException(409, reason_blocked)
        reason = _reason(body)
        payload, changes = corrected_payload(c, actor, contract, body)
        if not changes['details'] and not changes['clauses']:
            raise HTTPException(400, 'Nothing was changed.')
        company = companies.profile(c, contract['entity'])
        before = contract['payload']
    files = render(payload, contract['id'], company)   # LibreOffice: outside any transaction
    payload = dict(payload, company_signatory={'name': company['signatory'], 'title': company['title'], 'signature': company['source'] or 'none'})
    written = []
    with esign.write_tx() as c:
        actor = sec.get_actor(request, c)
        esign.get_envelope(c, actor, envelope_id, right='correct')
        envelope = esign.lock(c, envelope_id)
        _check_version(body, envelope)
        contract = _contract(c, envelope)
        if blocked(c, envelope, contract) or contract['payload'] != before:
            raise HTTPException(409, 'The envelope or its agreement changed while the correction was being prepared. Reload it and try again.')
        revision = archive_contract(c, actor, contract, reason, changes, envelope_id)
        new_body = {}
        for d in c.execute(select(db.documents).where(db.documents.c.contract_id == contract['id'])).mappings():
            made = next((f for f in files if f['agreement'] == d['agreement'] and f['kind'] == d['kind']), None)
            if not made:
                continue
            sha = hashlib.sha256(made['body']).hexdigest()
            c.execute(update(db.documents).where(db.documents.c.id == d['id']).values(body=made['body'], sha256=sha, size=len(made['body'])))
            new_body[d['id']] = made['body']
            written.append((d['path'], made['body']))
        c.execute(update(db.contracts).where(db.contracts.c.id == contract['id']).values(payload=payload))
        people = {r['id']: dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope_id, recipients.c.status.notin_(esign.INACTIVE))).mappings()}
        swapped, kept = [], 0
        for doc in generated_docs(c, envelope, contract):
            pdf = new_body.get(doc['source_document_id'])
            if not pdf:
                continue
            old = take_out(c, actor, envelope, doc, 'revised')
            new = put_in(c, envelope, old['name'], pdf, 'generated', old['position'], old['source_document_id'], old['agreement'])
            c.execute(update(removed_documents).where(removed_documents.c.id == old['id']).values(replaced_by=new['id']))
            client_id, company_id = _sides(old, people)
            if client_id:
                esign.place_default_fields(c, envelope, new, client_id, company_id, payload)
            kept += _keep_fields(c, envelope, old, new, people, {client_id, company_id} - {None})
            swapped.append(old['name'])
        text = summary_text(changes)
        result = restart_signing(c, actor, envelope, text)
        esign.record(c, envelope_id, 'wording_corrected', actor['name'], ip=ip, ua=ua,
                     detail={'reason': reason, 'documents': swapped, 'details': [x['label'] for x in changes['details']],
                             'clauses': [x['heading'] for x in changes['clauses']], 'revision': revision})
        db.log(c, actor, 'esign.wording_corrected', envelope['client_id'], {'envelope': envelope['ref'], 'contract_id': contract['id'], 'reason': reason,
                                                                            'details': changes['details'], 'clauses': [{k: x[k] for k in ('agreement', 'heading')} for x in changes['clauses']]})
        out = esign.detail(c, actor, esign.get_envelope(c, actor, envelope_id, right='view'))
    _write_files(written)
    return {'ok': True, 'envelope': out, 'result': dict(result, documents=swapped, kept_fields=kept)}


def _write_files(written: list[tuple[str, bytes]]) -> None:
    """The client's folder copy follows the record (best effort: the record and the archive are what count)."""
    for path, body in written:
        try:
            dest = Path(path).resolve()
            if not db.LOCAL and not dest.is_relative_to(db.OUTPUT.resolve()):
                continue
            if not dest.parent.is_dir():
                continue
            temp = dest.with_name('.' + dest.name + '.tmp')
            temp.write_bytes(body)
            os.replace(temp, dest)
        except OSError:
            log.warning('corrected file could not be written to %s', path, exc_info=True)


# ------------------------------------------------------------------ documents: replace, remove, add
def _upload(item: dict) -> tuple[str, bytes]:
    try:
        raw = base64.b64decode(str(item.get('data', '')), validate=True)
    except (ValueError, TypeError):
        raise HTTPException(400, 'A file could not be read.') from None
    if not 100 <= len(raw) <= MAX_FILE:
        raise HTTPException(400, 'Upload files smaller than 15 MB.')
    name = re.sub(r'[^\w .()&,-]', '_', esign.clean(item.get('name'), 'File name', 200, True))
    esign_pdf.kind_of(name, raw)
    esign.scan_upload(raw)
    pdf, name = esign_pdf.to_pdf(name, raw)
    return name, pdf


def correct_documents(request: Request, envelope_id: str, body: dict) -> dict:
    """{"version", "reason", "message"?, "operations": [{"op": "remove"|"replace", "id", ...}, {"op": "add", "name", "data"}]}"""
    ip, ua = esign._actor_info(request)
    ops = body.get('operations')
    if not isinstance(ops, list) or not 1 <= len(ops) <= 20 or not all(isinstance(x, dict) for x in ops):
        raise HTTPException(400, 'Choose what to change: replace, remove or add a document.')
    with db.engine.connect() as c:
        actor = sec.get_actor(request, c)
        envelope = esign.get_envelope(c, actor, envelope_id, right='correct')
        _check_version(body, envelope)
        if envelope['status'] != 'sent':
            raise HTTPException(409, 'Only an envelope that is waiting for signatures can be corrected.')
    reason = _reason(body)
    files = {}
    for i, op in enumerate(ops):                         # files are checked and converted before anything changes
        if op.get('op') not in ('remove', 'replace', 'add'):
            raise HTTPException(400, 'Choose replace, remove or add.')
        if op['op'] in ('replace', 'add'):
            files[i] = _upload(op)
    with esign.write_tx() as c:
        actor = sec.get_actor(request, c)
        esign.get_envelope(c, actor, envelope_id, right='correct')
        envelope = esign.lock(c, envelope_id)
        _check_version(body, envelope)
        if envelope['status'] != 'sent':
            raise HTTPException(409, 'Only an envelope that is waiting for signatures can be corrected.')
        people = {r['id']: dict(r) for r in c.execute(select(recipients).where(recipients.c.envelope_id == envelope_id, recipients.c.status.notin_(esign.INACTIVE))).mappings()}
        done, lines, kept = [], [], 0
        import agreement_reader
        for i, op in enumerate(ops):
            if op['op'] in ('remove', 'replace'):
                doc = c.execute(select(documents.c.id, documents.c.name, documents.c.position, documents.c.source).where(
                    documents.c.id == str(op.get('id') or ''), documents.c.envelope_id == envelope_id)).mappings().first()
                if not doc or doc['source'] == 'attachment':
                    raise HTTPException(404, 'A document you chose is no longer in the envelope. Reload it and try again.')
            if op['op'] == 'remove':
                take_out(c, actor, envelope, dict(doc), 'removed')
                done.append({'op': 'remove', 'name': doc['name']})
                lines.append(f"Removed: {doc['name']}")
            elif op['op'] == 'replace':
                name, pdf = files[i]
                old = take_out(c, actor, envelope, dict(doc), 'replaced')
                found = agreement_reader.recognise(c, actor, envelope, pdf)
                new = put_in(c, envelope, name, pdf, 'upload', old['position'], found['source_document_id'] or old['source_document_id'],
                             found['agreement'] or old['agreement'])
                agreement_reader.save(c, actor, new['id'], found)
                c.execute(update(removed_documents).where(removed_documents.c.id == old['id']).values(replaced_by=new['id']))
                kept += _keep_fields(c, envelope, old, new, people, set())
                done.append({'op': 'replace', 'name': old['name'], 'with': name})
                lines.append(f"Replaced: {old['name']} with {name}")
            else:
                name, pdf = files[i]
                position = c.execute(select(func.max(documents.c.position) + 1).where(documents.c.envelope_id == envelope_id)).scalar() or 0
                count = c.execute(select(func.count()).select_from(documents).where(documents.c.envelope_id == envelope_id, documents.c.source != 'attachment')).scalar()
                if count >= 20:
                    raise HTTPException(400, 'An envelope can hold up to 20 documents.')
                found = agreement_reader.recognise(c, actor, envelope, pdf)
                new = put_in(c, envelope, name, pdf, 'upload', position, found['source_document_id'], found['agreement'])
                agreement_reader.save(c, actor, new['id'], found)
                done.append({'op': 'add', 'name': name})
                lines.append(f'Added: {name}')
        left = c.execute(select(func.count()).select_from(documents).where(documents.c.envelope_id == envelope_id, documents.c.source != 'attachment')).scalar()
        if not left:
            raise HTTPException(400, 'An envelope needs at least one document. To stop it altogether, void it.')
        for i, d in enumerate(c.execute(select(documents.c.id).where(documents.c.envelope_id == envelope_id).order_by(documents.c.position)).all()):
            c.execute(update(documents).where(documents.c.id == d[0]).values(position=i))
        message = esign.clean(body.get('message'), 'Message', 1000)
        text = '\n'.join(([message] if message else []) + lines)
        result = restart_signing(c, actor, envelope, text)
        esign.record(c, envelope_id, 'documents_corrected', actor['name'], ip=ip, ua=ua, detail={'reason': reason, 'changes': done})
        db.log(c, actor, 'esign.documents_corrected', envelope['client_id'], {'envelope': envelope['ref'], 'reason': reason, 'changes': done})
        out = esign.detail(c, actor, esign.get_envelope(c, actor, envelope_id, right='view'))
    needs_fields = [x['with'] if x['op'] == 'replace' else x['name'] for x in done if x['op'] in ('add', 'replace')]
    return {'ok': True, 'envelope': out, 'result': dict(result, changes=done, kept_fields=kept, check_fields=needs_fields)}


def removed_file(c, actor: dict, document_id: str) -> tuple[str, bytes]:
    row = c.execute(select(removed_documents).where(removed_documents.c.id == document_id)).mappings().first()
    if not row:
        raise HTTPException(404, 'Document not found.')
    esign.get_envelope(c, actor, row['envelope_id'], hosting=True, right='view')
    return row['name'], bytes(row['pdf'])


def revisions(c, actor: dict, contract_id: str) -> list[dict]:
    contract = c.execute(select(db.contracts).where(db.contracts.c.id == contract_id, sec.scope(actor, db.contracts.c.owner_id, 'view'),
                                                    sec.company_scope(actor, db.contracts.c.entity))).mappings().first()
    if not contract:
        raise HTTPException(404, 'Contract not found.')
    names = {}
    out = []
    for r in c.execute(select(contract_revisions).where(contract_revisions.c.contract_id == contract_id).order_by(contract_revisions.c.revision.desc())).mappings():
        by = r['created_by']
        if by and by not in names:
            names[by] = c.execute(select(db.users.c.name).where(db.users.c.id == by)).scalar() or ''
        files = [dict(f) for f in c.execute(select(document_archive.c.id, document_archive.c.name, document_archive.c.kind, document_archive.c.agreement,
                                                   document_archive.c.size).where(document_archive.c.revision_id == r['id'])).mappings()]
        out.append({'revision': r['revision'], 'reason': r['reason'], 'changes': r['changes'], 'created': r['created'], 'by': names.get(by, ''), 'files': files})
    return out


def install(app) -> None:
    from fastapi.responses import Response

    @app.get('/api/esign/envelopes/{envelope_id}/wording')
    def api_wording(envelope_id: str, request: Request):
        with db.engine.connect() as c:
            a = sec.get_actor(request, c)
            return view(c, a, esign.get_envelope(c, a, envelope_id, right='correct'))

    @app.post('/api/esign/envelopes/{envelope_id}/wording')
    def api_revise(envelope_id: str, request: Request, payload: dict = Body(...)):
        return revise(request, envelope_id, payload)

    @app.post('/api/esign/envelopes/{envelope_id}/correct-documents')
    def api_correct_documents(envelope_id: str, request: Request, payload: dict = Body(...)):
        return correct_documents(request, envelope_id, payload)

    @app.get('/api/esign/removed-documents/{document_id}/file')
    def api_removed_file(document_id: str, request: Request):
        with db.engine.connect() as c:
            a = sec.get_actor(request, c)
            name, pdf = removed_file(c, a, document_id)
        safe = re.sub(r'[^\w .()&,-]', '_', name)[:150] or 'document.pdf'
        return Response(pdf, media_type='application/pdf', headers={'Content-Disposition': f'attachment; filename="{safe}"', 'Cache-Control': 'no-store',
                                                                    'X-Content-Type-Options': 'nosniff'})

    @app.get('/api/contracts/{contract_id}/revisions')
    def api_revisions(contract_id: str, request: Request):
        with db.engine.connect() as c:
            return {'revisions': revisions(c, sec.get_actor(request, c), contract_id)}

    @app.get('/api/contracts/revision-files/{file_id}')
    def api_revision_file(file_id: str, request: Request):
        with db.engine.connect() as c:
            a = sec.get_actor(request, c)
            row = c.execute(select(document_archive, contract_revisions.c.contract_id).select_from(
                document_archive.join(contract_revisions, contract_revisions.c.id == document_archive.c.revision_id)).where(document_archive.c.id == file_id)).mappings().first()
            if not row:
                raise HTTPException(404, 'File not found.')
            revisions(c, a, row['contract_id'])      # the same access as the agreement itself
        media = 'application/pdf' if row['kind'] == 'pdf' else 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        safe = re.sub(r'[^\w .()&,-]', '_', row['name'])[:150]
        return Response(bytes(row['body']), media_type=media, headers={'Content-Disposition': f'attachment; filename="{safe}"', 'Cache-Control': 'no-store',
                                                                        'X-Content-Type-Options': 'nosniff'})
