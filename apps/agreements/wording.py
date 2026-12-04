"""Agreement wording (release 5.6): the clauses of a generated agreement, the company clause library, and corrected wording.

An agreement is generated as a list of blocks (title, headings h1/h2/h3, paragraphs, tables, the signature page). A clause is
a heading and the paragraphs right after it; the paragraphs before the first heading are the opening. A clause is known by
its key: the heading path without numbers ("general provisions › notices"), so the same clause is found again whatever its
number in this agreement.

Two kinds of wording replace the standard paragraphs of a clause:

* the clause library: a company's own wording for a clause of a type of agreement, for every new agreement. It may use
  fields in square brackets ([Client name], [Effective date] …) that are filled in from each agreement. It is copied into
  the agreement when the agreement is generated, so a later library change never changes an agreement already made.
* a correction: wording changed for one agreement only (Correct › Edit the wording), kept in the agreement's record.

Both are stored in the agreement's payload as {"wording": {"baa": {key: text}, ...}} and applied every time its documents
are built. Tables (fees), the signature page and anything the builders compute stay as the builders make them.
"""
from __future__ import annotations

import re
import time
from copy import deepcopy
from datetime import date

from fastapi import Body, HTTPException, Request
from sqlalchemy import func, select

import database as db
import security as sec
from esign_db import clause_library

HEADS = ('h1', 'h2', 'h3')
BODY = ('p', 'lead', 'bullet', 'number')
KINDS = {'baa': 'Business Associate Agreement', 'services': 'Services Agreement', 'nda': 'Mutual Nondisclosure Agreement'}
INTRO = 'opening'
LIMIT = 20000                      # characters in one clause
_NUMBER = re.compile(r'^\s*(?:(?:section|article)\s+)?(?:\d+(?:\.\d+)*\.?|\([a-z0-9]{1,4}\)|[ivxlc]+\.|[A-Z]\.)\s+', re.I)
BULLET = re.compile(r'^\s*(?:[•·\-–]\s+)')

# Fields a clause of the library may use. The agreement's own values replace them when it is generated.
FIELDS = (('client_name', 'Client name'), ('effective_date', 'Effective date'), ('client_address', 'Client address'),
          ('client_signatory', 'Client signatory'), ('client_title', 'Client title'), ('client_email', 'Client email'),
          ('governing_state', 'Governing state'), ('notice_days', 'Notice days'), ('payment_days', 'Payment days'),
          ('cure_days', 'Cure days'), ('reference', 'Agreement reference'))
TOKEN = {key: f'[{label}]' for key, label in FIELDS}


# ------------------------------------------------------------------ clauses of a list of blocks
def norm(heading: str) -> str:
    return re.sub(r'\s+', ' ', _NUMBER.sub('', str(heading or ''))).strip().rstrip('.:').casefold()


def segments(blocks: list[dict]) -> list[dict]:
    """Every editable clause: {key, heading, level, start, end} where blocks[start:end] are its paragraphs."""
    out, path, seen = [], ['', '', ''], {}
    n = len(blocks)
    first = next((i for i, b in enumerate(blocks) if b.get('type') in HEADS), n)
    start = next((i + 1 for i, b in enumerate(blocks[:first]) if b.get('type') == 'title'), 0)
    end = start
    while end < first and blocks[end].get('type') in BODY:
        end += 1
    if end > start:
        out.append({'key': INTRO, 'heading': 'Opening', 'level': 0, 'start': start, 'end': end})
    for i, b in enumerate(blocks):
        if b.get('type') not in HEADS:
            continue
        level = HEADS.index(b['type'])
        path[level] = norm(b.get('text'))
        for deeper in range(level + 1, 3):
            path[deeper] = ''
        j = i + 1
        while j < n and blocks[j].get('type') in BODY:
            j += 1
        if j == i + 1:
            continue                                  # a heading with a table or another heading under it: nothing to edit
        key = ' › '.join(p for p in path[:level + 1] if p) or f'clause {i}'
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            key = f'{key} #{seen[key]}'
        out.append({'key': key, 'heading': str(b.get('text') or ''), 'level': level + 1, 'start': i + 1, 'end': j})
    return out


def block_text(b: dict) -> str:
    text = str(b.get('text') or '').strip()
    return ('• ' + text) if b.get('type') == 'bullet' else text


def clause_text(blocks: list[dict], seg: dict) -> str:
    return '\n\n'.join(block_text(b) for b in blocks[seg['start']:seg['end']])


def clauses(blocks: list[dict]) -> list[dict]:
    return [{'key': s['key'], 'heading': s['heading'], 'level': s['level'], 'text': clause_text(blocks, s)} for s in segments(blocks)]


def paragraphs(text: str) -> list[str]:
    return [line.strip() for line in str(text or '').replace('\r', '').split('\n') if line.strip()]


def _new_block(line: str, old: list[dict], k: int) -> dict:
    bullet = bool(BULLET.match(line))
    plain = BULLET.sub('', line).strip() if bullet else line
    for b in old:                                   # an unchanged paragraph keeps its own formatting (bold labels, list style)
        if str(b.get('text') or '').strip() == plain and (b.get('type') == 'bullet') == bullet:
            return deepcopy(b)
    model = old[k] if k < len(old) else (old[-1] if old else {'type': 'p'})
    kind = 'bullet' if bullet else (model.get('type') if model.get('type') in ('p', 'lead') else 'p')
    block = {'type': kind, 'text': plain}
    if kind == 'bullet' and model.get('type') == 'bullet':
        block.update({x: model[x] for x in ('style',) if x in model})
    runs = model.get('runs') or []
    if runs and runs[0].get('bold') and runs[0].get('text', '').strip() and plain.startswith(runs[0]['text'].strip()):
        label = runs[0]['text']
        if plain.startswith(label):                   # keep a bold label such as "1.1 Definitions." when it is still there
            block['runs'] = [{'text': label, 'bold': True}, {'text': plain[len(label):], 'bold': False}]
    return block


def apply(blocks: list[dict], overrides: dict) -> list[dict]:
    """The blocks with the given clauses' paragraphs replaced ({key: text}). Unknown keys are ignored."""
    if not overrides:
        return blocks
    out = list(blocks)
    for seg in sorted(segments(blocks), key=lambda s: -s['start']):
        text = overrides.get(seg['key'])
        if text is None:
            continue
        lines = paragraphs(text)
        if not lines:
            continue
        old = blocks[seg['start']:seg['end']]
        out[seg['start']:seg['end']] = [_new_block(line, old, k) for k, line in enumerate(lines)]
    return out


# ------------------------------------------------------------------ fields ([Client name] …)
def _long_date(value: str) -> str:
    d = date.fromisoformat(str(value)[:10])
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def _short_date(value: str) -> str:
    d = date.fromisoformat(str(value)[:10])
    return f'{d.month}/{d.day}/{d.year}'


def values(data: dict, kind: str, reference: str) -> dict:
    """The agreement's value for each field, as this type of agreement prints it."""
    eff = data.get('effective_date') or ''
    out = {'client_name': data.get('client_name') or '', 'client_address': data.get('address') or '', 'client_signatory': data.get('client_signatory') or '',
           'client_title': data.get('client_title') or '', 'client_email': data.get('client_email') or '', 'governing_state': data.get('governing_state') or '',
           'notice_days': str(data.get('notice_days') or 30), 'payment_days': str(data.get('payment_days') or 15), 'cure_days': str(data.get('cure_days') or 30),
           'reference': reference or ''}
    try:
        out['effective_date'] = _short_date(eff) if kind == 'baa' else _long_date(eff)
    except ValueError:
        out['effective_date'] = str(eff)
    return out


def fill(text: str, data: dict, kind: str, reference: str) -> str:
    v = values(data, kind, reference)
    for key, token in TOKEN.items():
        text = text.replace(token, v[key])
    return text


def unfill(text: str, data: dict, kind: str, reference: str) -> str:
    """Typed wording with the agreement's own distinctive values turned back into fields, so a later change of that value
    (a corrected effective date, say) still reaches this clause."""
    v = values(data, kind, reference)
    other = 'services' if kind == 'baa' else 'baa'
    alt = values(data, other, reference)['effective_date']
    pairs = [(v[k], TOKEN[k]) for k in ('client_name', 'client_address', 'client_email', 'client_signatory', 'reference', 'effective_date') if len(v[k]) >= 6]
    if len(alt) >= 6:
        pairs.append((alt, TOKEN['effective_date']))
    for value, token in sorted(pairs, key=lambda p: -len(p[0])):
        text = text.replace(value, token)
    return text


def for_payload(kind: str, blocks: list[dict], data: dict, reference: str) -> list[dict]:
    """Blocks of one agreement with its stored wording (library and corrections) applied."""
    stored = (data.get('wording') or {}).get(kind) or {}
    if not stored:
        return blocks
    return apply(blocks, {k: fill(t, data, kind, reference) for k, t in stored.items() if isinstance(t, str)})


# ------------------------------------------------------------------ the clause library
def library(c, entity: str, kind: str) -> dict:
    """{key: latest version row} of a company's clause library for one type of agreement."""
    rows = c.execute(select(clause_library).where(clause_library.c.entity == entity, clause_library.c.doc_type == kind)
                     .order_by(clause_library.c.clause_key, clause_library.c.version)).mappings().all()
    out = {}
    for r in rows:
        out[r['clause_key']] = dict(r)
    return out


def snapshot(c, payload: dict) -> dict:
    """At generation: the company's library wording for each type in the agreement, copied into it (with versions)."""
    wording, meta = {}, {}
    for kind in payload.get('document_types', []):
        if kind not in KINDS:
            continue
        for key, row in library(c, payload['entity'], kind).items():
            if row['text']:
                wording.setdefault(kind, {})[key] = row['text']
                meta.setdefault(kind, {})[key] = row['version']
    return {'wording': wording, 'wording_library': meta}


MARK = {'client_name': 'Zqclientname Marker', 'address': 'Zqclientaddress Marker', 'client_signatory': 'Zqsignatory Marker', 'client_title': 'Zqtitle Marker',
        'client_email': 'zqemail@marker.test', 'governing_state': 'Zqstate', 'notice_days': 9701, 'payment_days': 9702, 'cure_days': 9703,
        'effective_date': '1901-02-03', 'baa_effective_date': '1901-02-03'}
REF = 'ZQREF-0000'


def _tokens_from_marks(text: str, kind: str) -> str:
    swaps = [(MARK['client_name'], TOKEN['client_name']), (MARK['address'], TOKEN['client_address']), (MARK['client_signatory'], TOKEN['client_signatory']),
             (MARK['client_title'], TOKEN['client_title']), (MARK['client_email'], TOKEN['client_email']), (MARK['governing_state'], TOKEN['governing_state']),
             ('9701', TOKEN['notice_days']), ('9702', TOKEN['payment_days']), ('9703', TOKEN['cure_days']), (REF, TOKEN['reference']),
             ('February 3, 1901', TOKEN['effective_date']), ('2/3/1901', TOKEN['effective_date'])]
    for a, b in swaps:
        text = text.replace(a, b)
    return text


def standard(entity: str, kind: str) -> list[dict]:
    """The standard clauses of a type of agreement for a company, with fields in place of an agreement's own values."""
    import server as legacy
    raw = {'entity': entity, 'client_name': 'Placeholder', 'address': 'Placeholder', 'document_types': [kind], 'effective_date': '2030-01-02',
           'client_signatory': 'Placeholder', 'client_title': 'Placeholder', 'client_email': 'placeholder@example.test',
           'services': [{'id': 'medical_billing', 'model': 'percentage', 'rate': 5},
                        {'id': 'credentialing', 'model': 'one_time', 'rate': 1000, 'quantity': 1}] if kind == 'services' else []}
    try:
        data = legacy.validate(raw)
    except ValueError:
        # a company with its own services: its first service, priced with its first model
        from entities import get_entity
        offered = get_entity(entity).get('services') or []
        first = offered[0] if offered else {'id': 'other', 'models': [{'id': 'one_time'}]}
        model = (first.get('models') or [{'id': 'one_time'}])[0]
        raw['services'] = [{'id': first['id'], 'model': model['id'] if isinstance(model, dict) else model, 'rate': 1000, 'quantity': 1}] if kind == 'services' else []
        data = legacy.validate(raw)
    data.update({k: v for k, v in MARK.items()})
    data['include_signature'] = False
    data.pop('wording', None)
    doc = legacy.build_documents(dict(data, document_types=[kind]), REF)[0]
    return [dict(x, text=_tokens_from_marks(x['text'], kind), heading=_tokens_from_marks(x['heading'], kind)) for x in clauses(doc['blocks'])]


def library_view(c, entity: str, kind: str) -> dict:
    current = library(c, entity, kind)
    counts = dict(c.execute(select(clause_library.c.clause_key, func.count()).where(clause_library.c.entity == entity, clause_library.c.doc_type == kind)
                            .group_by(clause_library.c.clause_key)).all())
    names = {}
    items = []
    for x in standard(entity, kind):
        row = current.get(x['key'])
        by = row['created_by'] if row else None
        if by and by not in names:
            names[by] = c.execute(select(db.users.c.name).where(db.users.c.id == by)).scalar() or ''
        items.append({'key': x['key'], 'heading': x['heading'], 'level': x['level'], 'standard': x['text'],
                      'text': (row['text'] if row and row['text'] else None), 'locked': bool(row and row['locked']),
                      'version': row['version'] if row else 0, 'versions': counts.get(x['key'], 0),
                      'changed_at': row['created'] if row else None, 'changed_by': names.get(by, '') if by else '', 'note': row['note'] if row else ''})
    return {'entity': entity, 'kind': kind, 'title': KINDS[kind], 'clauses': items, 'fields': [{'key': k, 'token': TOKEN[k], 'label': label} for k, label in FIELDS]}


def history(c, entity: str, kind: str, key: str) -> list[dict]:
    rows = c.execute(select(clause_library).where(clause_library.c.entity == entity, clause_library.c.doc_type == kind, clause_library.c.clause_key == key)
                     .order_by(clause_library.c.version.desc())).mappings().all()
    names = {}
    out = []
    for r in rows:
        by = r['created_by']
        if by and by not in names:
            names[by] = c.execute(select(db.users.c.name).where(db.users.c.id == by)).scalar() or ''
        out.append({'version': r['version'], 'text': r['text'], 'locked': r['locked'], 'note': r['note'], 'created': r['created'], 'by': names.get(by, '')})
    return out


def check_text(text: str, label: str, strict: bool = True) -> str:
    """strict (the clause library): every [Name] must be a field. A correction of one agreement may print brackets as typed."""
    text = str(text or '').replace('\r', '')
    if not paragraphs(text):
        raise HTTPException(400, f'{label}: write the wording, or put the standard wording back.')
    if len(text) > LIMIT:
        raise HTTPException(400, f'{label} is too long (at most {LIMIT:,} characters).')
    unknown = sorted(set(re.findall(r'\[[A-Za-z][A-Za-z ]{1,40}\]', text)) - set(TOKEN.values()))
    if unknown and strict:
        raise HTTPException(400, f"{label}: {', '.join(unknown)} is not a field. Use one of: {', '.join(TOKEN.values())}.")
    return '\n\n'.join(paragraphs(text))


def save_clause(c, actor: dict, entity: str, kind: str, key: str, text, locked: bool, note: str) -> dict:
    if actor['role'] != 'super_admin':
        raise HTTPException(403, 'Only a Super Admin can change the clause library.')
    sec.ensure_company(actor, entity)
    if kind not in KINDS:
        raise HTTPException(400, 'Choose the BAA, the Services Agreement or the NDA.')
    known = {x['key']: x for x in standard(entity, kind)}
    if key not in known:
        raise HTTPException(404, 'This clause is not in the standard agreement.')
    value = None
    if text is not None:
        value = check_text(text, known[key]['heading'] or 'The clause')
        if re.sub(r'\s+', ' ', value).strip() == re.sub(r'\s+', ' ', known[key]['text']).strip():
            value = None                                   # the same as the standard wording: nothing to keep
    current = library(c, entity, kind).get(key)
    if current and (current['text'] or None) == value and bool(current['locked']) == bool(locked):
        raise HTTPException(400, 'Nothing was changed.')
    if not current and value is None and not locked:
        raise HTTPException(400, 'Nothing was changed.')
    version = (current['version'] if current else 0) + 1
    row = {'id': db.uid(), 'entity': entity, 'doc_type': kind, 'clause_key': key, 'heading': known[key]['heading'][:300], 'version': version, 'text': value,
           'locked': bool(locked), 'note': str(note or '').strip()[:300], 'created': time.time(), 'created_by': actor['id']}
    c.execute(clause_library.insert().values(**row))
    db.log(c, actor, 'clauses.saved', None, {'company': entity, 'agreement': kind, 'clause': known[key]['heading'][:120], 'version': version,
                                             'standard': value is None, 'locked': bool(locked), 'note': row['note']})
    return row


def install(app) -> None:
    @app.get('/api/clauses')
    def api_clauses(request: Request, entity: str, kind: str = 'services'):
        with db.engine.connect() as c:
            a = sec.get_actor(request, c)
            if a['role'] != 'super_admin':
                raise HTTPException(403, 'Only a Super Admin can open the clause library.')
            sec.ensure_company(a, entity)
            if kind not in KINDS:
                raise HTTPException(400, 'Choose the BAA, the Services Agreement or the NDA.')
            return library_view(c, entity, kind)

    @app.get('/api/clauses/history')
    def api_history(request: Request, entity: str, kind: str, key: str):
        with db.engine.connect() as c:
            a = sec.get_actor(request, c)
            if a['role'] != 'super_admin':
                raise HTTPException(403, 'Only a Super Admin can open the clause library.')
            sec.ensure_company(a, entity)
            return {'versions': history(c, entity, kind, key)}

    @app.post('/api/clauses')
    def api_save(request: Request, payload: dict = Body(...)):
        with db.engine.begin() as c:
            a = sec.get_actor(request, c)
            text = payload.get('text') if payload.get('standard') is not True else None
            save_clause(c, a, str(payload.get('entity') or ''), str(payload.get('kind') or ''), str(payload.get('key') or ''), text,
                        payload.get('locked') is True, payload.get('note') or '')
            return library_view(c, str(payload['entity']), str(payload['kind']))
