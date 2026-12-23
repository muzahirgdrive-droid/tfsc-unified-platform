"""What an uploaded agreement is, read from the PDF itself.

People generate an agreement here, download it in Word, change it (a fee, a date, a sentence) and upload the PDF they saved
from Word. Before release 5.5 such an upload had no agreement type: a Services Agreement sent that way counted as "other",
so the client stayed "Services Agreement: not sent", and Client Success received nothing for it.

Every agreement generated here prints its reference ("Agreement Reference TFSC-…", or the company's own prefix such as
"HORM-…" from package 5.6.0-legal.4) on the first page and in the running footer, so the PDF tells us which generated
agreement it came from (the 32 characters after the prefix identify it, whatever the prefix):

  * reference found, same client and company: the upload is that agreement (type, client, contract). Its text is compared
    word by word with the generated PDF; what changed is listed for the sender, and a changed fee or effective date is what
    the record and Client Success get ("as signed", not as generated);
  * no reference: the type is read from the title on the first page (Business Associate Agreement, Services Agreement, NDA);
  * neither: the sender chooses the type before sending (or leaves it "Other", which never changes a client's status).

Only the PDF's text layer is read (pypdf); nothing in the file is run.
"""
from __future__ import annotations

import copy
import datetime as dt
import difflib
import io
import re
import time
from decimal import Decimal, InvalidOperation

import database as db
import pdf_facts
import security as sec
from esign_db import document_facts
from sqlalchemy import select

KINDS = ('baa', 'services', 'nda')
REFERENCE = re.compile(r'[A-Z0-9]-\s?([0-9A-F]{32})\b')   # any company prefix (TFSC-, HORM-, SA-…) then the 32 characters
PAGE_COUNTER = re.compile(r'^\s*page\s+\d+\s+of\s+\d+\s*$', re.I)
MAX_CHANGES = 40
NUMBER = re.compile(r'(?<![\w.])\$?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*%?')
FIELD_WORDS = {'rate': 'fee', 'government_rate': 'government payer rate', 'commercial_rate': 'commercial payer rate', 'installment_percent': 'first installment',
               'quantity': 'quantity', 'hours': 'hours'}
SERVICE_NUMBERS = ('rate', 'government_rate', 'commercial_rate', 'quantity', 'hours', 'installment_percent', 'setup_fee', 'minimum', 'monthly_minimum',
                   'per_provider', 'per_claim', 'flat_fee', 'amount')


# ------------------------------------------------------------------ reading the PDF
def pages_text(raw: bytes, limit: int = 60) -> list[str]:
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(raw), strict=False)
        if reader.is_encrypted:
            reader.decrypt('')
        return [(p.extract_text() or '') for p in reader.pages[:limit]]
    except Exception:
        return []


def kind_from_title(pages: list[str]) -> str | None:
    """The agreement type its title names: the first matching title near the top of the first page."""
    if not pages:
        return None
    head = ' '.join(pages[0].split())[:600]
    found = []
    for kind, pattern in pdf_facts.KIND_PATTERNS:
        m = pattern.search(head)
        if m:
            found.append((m.start(), kind))
    return min(found)[1] if found else None


def references(pages: list[str]) -> list[str]:
    """The 32-character identities of the agreement references printed in the PDF (prefix left out), first seen first."""
    seen = []
    for text in pages[:3] + pages[-1:]:
        for m in REFERENCE.finditer(text.upper()):
            if m.group(1) not in seen:
                seen.append(m.group(1))
    return seen


def contract_of(c, ident: str) -> str | None:
    """The agreement whose reference ends in these 32 characters, whatever its company prefix (None if there is none)."""
    return c.execute(select(db.contracts.c.id).where(db.contracts.c.id.like('%-' + ident))).scalars().first()


def _furniture(pages: list[str]) -> set[str]:
    """Lines repeated on many pages (letterhead, running header and footer): not part of the agreement's wording."""
    counts: dict[str, int] = {}
    for text in pages:
        for line in {re.sub(r'\d+', '#', ' '.join(x.split())) for x in text.splitlines() if x.strip()}:
            counts[line] = counts.get(line, 0) + 1
    need = max(2, (len(pages) + 1) // 2)
    return {line for line, n in counts.items() if n >= need}


def words(pages: list[str]) -> list[str]:
    skip = _furniture(pages)
    kept = []
    for text in pages:
        for line in text.splitlines():
            flat = ' '.join(line.split())
            if not flat or PAGE_COUNTER.match(flat) or re.sub(r'\d+', '#', flat) in skip:
                continue
            kept.append(flat)
    joined = '\n'.join(kept)
    joined = re.sub(r'(\w)-\n(\w)', r'\1\2', joined)          # a word broken at the end of a line
    joined = joined.replace('’', "'").replace('‘', "'").replace('“', '"').replace('”', '"').replace(' ', ' ')
    return joined.split()


def compare(generated: list[str], uploaded: list[str]) -> list[dict]:
    """The places where the uploaded wording differs from the generated one: before, after and the words just before."""
    matcher = difflib.SequenceMatcher(None, generated, uploaded, autojunk=False)
    out = []
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == 'equal':
            continue
        out.append({'op': op, 'context': ' '.join(generated[max(0, i1 - 8):i1]), 'before': ' '.join(generated[i1:i2]), 'after': ' '.join(uploaded[j1:j2]),
                    'window_before': ' '.join(generated[max(0, i1 - 3):i2 + 3]), 'window_after': ' '.join(uploaded[max(0, j1 - 3):j2 + 3])})
        if len(out) > MAX_CHANGES:
            break
    return out


# ------------------------------------------------------------------ what a change means for the record
def _number(text: str) -> Decimal | None:
    m = NUMBER.search(text or '')
    if not m:
        return None
    try:
        return Decimal(m.group(1).replace(',', '') + ('.' + m.group(2) if m.group(2) else ''))
    except InvalidOperation:
        return None


def _as_decimal(value) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        return Decimal(str(value).replace(',', '').strip()) if str(value).strip() != '' else None
    except InvalidOperation:
        return None


def _plain(value: Decimal):
    return int(value) if value == value.to_integral_value() else float(value)


def _date(text: str) -> dt.date | None:
    m = pdf_facts.DATE.search(text or '')
    return pdf_facts._date(m) if m else None


def _service_name(service: dict) -> str:
    try:
        import revised_content
        return revised_content.service_name(service)
    except Exception:
        return str(service.get('name') or service.get('id') or '')


def interpret(changes: list[dict], payload: dict | None, kind: str) -> tuple[list[dict], dict]:
    """Each change in plain words, and the values the record takes from the uploaded PDF: {'effective_date': ..., 'services': {i: {field: v}}}."""
    payload = payload or {}
    values: dict = {}
    shown = []
    services = payload.get('services') or []
    for ch in changes:
        item = {'before': ch['before'][:300], 'after': ch['after'][:300], 'context': ch['context'][-160:], 'applied': ''}
        old_day, new_day = _date(ch['window_before']), _date(ch['window_after'])
        if old_day and new_day and old_day != new_day:
            was = old_day.isoformat()
            key = None
            if kind == 'baa' and was in (payload.get('baa_effective_date'), payload.get('effective_date')):
                key = 'baa_effective_date'           # the BAA's own date (it may have followed the agreement date)
            elif kind != 'baa' and was == payload.get('effective_date'):
                key = 'effective_date'
            if key:
                values[key] = new_day.isoformat()
                item['applied'] = 'effective date'
            item['before'], item['after'] = old_day.strftime('%B %-d, %Y'), new_day.strftime('%B %-d, %Y')
            shown.append(item)
            continue
        old, new = _number(ch['before']), _number(ch['after'])
        if ch['op'] == 'replace' and old is not None and new is not None and old != new and len(ch['before']) < 40 and len(ch['after']) < 40:
            # the service whose name the change follows (the fee table row) and whose value it was
            near = pdf_facts.norm(ch['context'])
            candidates = []
            for i, s in enumerate(services):
                for field in SERVICE_NUMBERS:
                    if _as_decimal(s.get(field)) == old:
                        named = pdf_facts.norm(_service_name(s))
                        candidates.append((bool(named) and named in near, i, field))
            named = [x for x in candidates if x[0]]
            pick = named[0] if len(named) == 1 else (candidates[0] if len(candidates) == 1 else None)
            if pick:
                _, i, field = pick
                values.setdefault('services', {}).setdefault(str(i), {})[field] = _plain(new)
                item['applied'] = f'{_service_name(services[i])} {FIELD_WORDS.get(field, field.replace("_", " "))}'
        shown.append(item)
    return shown, values


def apply(payload: dict | None, values: dict | None) -> dict | None:
    """The contract's values with what the uploaded (signed) PDF says instead."""
    if not payload or not values:
        return payload
    out = copy.deepcopy(payload)
    for key in ('effective_date', 'baa_effective_date'):
        if values.get(key):
            out[key] = values[key]
    for index, fields in (values.get('services') or {}).items():
        try:
            service = out['services'][int(index)]
        except (KeyError, IndexError, ValueError, TypeError):
            continue
        service.update(fields)
    return out


# ------------------------------------------------------------------ recognising an upload for an envelope
def recognise(c, actor: dict, envelope: dict, raw: bytes) -> dict:
    """{'agreement', 'source_document_id', 'contract_id', 'client_id', 'how', 'changes', 'values', 'note'} for an uploaded PDF."""
    pages = pages_text(raw)
    out = {'agreement': None, 'source_document_id': None, 'contract_id': None, 'client_id': None, 'how': None, 'changes': [], 'values': {}, 'note': ''}
    if not pages:
        return out
    title_kind = kind_from_title(pages)
    for ident in references(pages):
        ref = contract_of(c, ident)
        if not ref:
            continue
        contract = c.execute(select(db.contracts.c.id, db.contracts.c.client_id, db.contracts.c.entity, db.contracts.c.payload)
                             .where(db.contracts.c.id == ref)).mappings().first()
        if not contract:
            continue
        visible = c.execute(select(db.contracts.c.id).where(db.contracts.c.id == ref, sec.scope(actor, db.contracts.c.owner_id, 'send'),
                                                            sec.company_scope(actor, db.contracts.c.entity))).first()
        if not visible:
            raise ValueError(f'This PDF is agreement {ref}, which you cannot see. Upload an agreement of this client.')
        if envelope['client_id'] and contract['client_id'] != envelope['client_id']:
            name = c.execute(select(db.clients.c.name, db.clients.c.client_number).where(db.clients.c.id == contract['client_id'])).first()
            who = f'{name[1] + " " if name and name[1] else ""}{name[0] if name else "another client"}'
            raise ValueError(f'This PDF is agreement {ref} of {who}, not of this envelope\'s client. Check the file before sending it.')
        if contract['entity'] != envelope['entity']:
            raise ValueError(f'This PDF is agreement {ref} of {contract["entity"]}. Send it from an envelope of that company.')
        generated = [dict(r) for r in c.execute(select(db.documents.c.id, db.documents.c.agreement, db.documents.c.body)
                                                .where(db.documents.c.contract_id == ref, db.documents.c.kind == 'pdf')).mappings()]
        kinds = {g['agreement'] for g in generated}
        kind = title_kind if title_kind in kinds else (next(iter(kinds)) if len(kinds) == 1 else title_kind)
        source = next((g for g in generated if g['agreement'] == kind), None)
        out.update(agreement=kind if kind in KINDS or str(kind or '').startswith('x_') else None, contract_id=ref, client_id=contract['client_id'], how='reference',
                   source_document_id=source['id'] if source else None)
        if source and source['body']:
            changes = compare(words(pages_text(bytes(source['body']))), words(pages))
            if len(changes) > MAX_CHANGES:
                out['note'] = 'Much of the wording differs from the generated agreement. Read it through before sending.'
                changes = changes[:MAX_CHANGES]
            out['changes'], out['values'] = interpret(changes, contract['payload'] if isinstance(contract['payload'], dict) else {}, kind or '')
        return out
    if title_kind:
        out.update(agreement=title_kind, how='title')
    return out


def save(c, actor: dict, document_id: str, found: dict) -> None:
    if not found.get('how'):
        return
    c.execute(document_facts.insert().values(document_id=document_id, contract_id=found.get('contract_id'), how=found['how'], changes=found.get('changes') or [],
                                             values=found.get('values') or {}, note=(found.get('note') or '')[:300], created=time.time(), created_by=actor['id']))


def facts_of(c, document_ids: list[str]) -> dict[str, dict]:
    if not document_ids:
        return {}
    return {r['document_id']: dict(r) for r in c.execute(select(document_facts).where(document_facts.c.document_id.in_(document_ids))).mappings()}
