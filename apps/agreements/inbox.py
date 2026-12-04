"""Client replies inbox (release 5.6): every email a client sent back to an envelope, in one list for the team.

A reply arrives by IMAP (mailer.py) and is kept with its envelope (mail_inbound). Here the people who may see it (the
envelope's sender and their Admin, a Super Admin, or anyone with team access to replies) read it, answer it from the
company mailbox, and mark it handled. Nothing here changes the reply itself or the envelope's signing.
"""
from __future__ import annotations

import time

from fastapi import Body, HTTPException, Request
from sqlalchemy import and_, func, or_, select, update

import database as db
import mailer
import security as sec
from entities import get_entity
from esign_db import envelopes, inbound, inbound_files, inbound_state, recipients

EMPTY = {'handled_at': None, 'handled_by': '', 'answers': []}
PAGE = 30


def states(c, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    out = {}
    names = {}
    for row in c.execute(select(inbound_state).where(inbound_state.c.inbound_id.in_(ids))).mappings():
        by = row['handled_by']
        if by and by not in names:
            names[by] = c.execute(select(db.users.c.name).where(db.users.c.id == by)).scalar() or ''
        out[row['inbound_id']] = {'handled_at': row['handled_at'], 'handled_by': names.get(by, '') if by else '', 'answers': row['answers'] or []}
    return out


def _visible(actor: dict):
    """Replies on envelopes the person may answer for: their own (and their users'), or everyone's with team access to replies.
    Replies that could not be tied to an envelope are for Super Admins."""
    on_envelope = and_(inbound.c.envelope_id.isnot(None), inbound.c.envelope_id.in_(
        select(envelopes.c.id).where(sec.scope(actor, envelopes.c.owner_id, 'replies'), sec.company_scope(actor, envelopes.c.entity))))
    return or_(on_envelope, inbound.c.envelope_id.is_(None)) if actor['role'] == 'super_admin' else on_envelope


def _row(c, actor: dict, inbound_id: str) -> dict:
    row = c.execute(select(inbound).where(inbound.c.id == inbound_id, inbound.c.kind == 'reply', _visible(actor))).mappings().first()
    if not row:
        raise HTTPException(404, 'Reply not found.')
    return dict(row)


def _state_row(c, inbound_id: str) -> dict:
    row = c.execute(select(inbound_state).where(inbound_state.c.inbound_id == inbound_id)).mappings().first()
    if row:
        return dict(row)
    fresh = {'inbound_id': inbound_id, 'handled_at': None, 'handled_by': None, 'answers': [], 'updated': time.time()}
    c.execute(inbound_state.insert().values(**fresh))
    return fresh


def listing(c, actor: dict, state: str, q: str, page: int) -> dict:
    handled = select(inbound_state.c.inbound_id).where(inbound_state.c.handled_at.isnot(None))
    cond = [inbound.c.kind == 'reply', _visible(actor)]
    base = list(cond)
    if state == 'open':
        cond.append(inbound.c.id.notin_(handled))
    elif state == 'handled':
        cond.append(inbound.c.id.in_(handled))
    if q:
        like = q[:120]
        cond.append(or_(inbound.c.from_addr.contains(like, autoescape=True), inbound.c.subject.contains(like, autoescape=True),
                        inbound.c.snippet.contains(like, autoescape=True)))
    rows = [dict(r) for r in c.execute(select(inbound).where(*cond).order_by(inbound.c.received.desc(), inbound.c.id).limit(PAGE + 1).offset(max(0, page) * PAGE)).mappings()]
    more = len(rows) > PAGE
    rows = rows[:PAGE]
    env_ids = list({r['envelope_id'] for r in rows if r['envelope_id']})
    envs = {}
    if env_ids:
        for e in c.execute(select(envelopes.c.id, envelopes.c.ref, envelopes.c.subject, envelopes.c.status, envelopes.c.entity, envelopes.c.client_id, envelopes.c.owner_id,
                                  db.clients.c.name.label('client'), db.users.c.name.label('sender'))
                           .select_from(envelopes.outerjoin(db.clients, db.clients.c.id == envelopes.c.client_id).join(db.users, db.users.c.id == envelopes.c.owner_id))
                           .where(envelopes.c.id.in_(env_ids))).mappings():
            envs[e['id']] = dict(e)
    files = {}
    if rows:
        for f in c.execute(select(inbound_files.c.id, inbound_files.c.inbound_id, inbound_files.c.name, inbound_files.c.size, inbound_files.c.scan)
                           .where(inbound_files.c.inbound_id.in_([r['id'] for r in rows]))).mappings():
            files.setdefault(f['inbound_id'], []).append({k: f[k] for k in ('id', 'name', 'size', 'scan')})
    known = states(c, [r['id'] for r in rows])
    items = []
    for r in rows:
        e = envs.get(r['envelope_id'])
        who = ''
        if r['recipient_id']:
            who = c.execute(select(recipients.c.name).where(recipients.c.id == r['recipient_id'])).scalar() or ''
        items.append({'id': r['id'], 'from_addr': r['from_addr'], 'from_name': who, 'subject': r['subject'], 'received': r['received'], 'snippet': r['snippet'],
                      'files': files.get(r['id'], []), 'state': known.get(r['id'], EMPTY),
                      'envelope': {k: e[k] for k in ('id', 'ref', 'subject', 'status', 'client', 'sender')} | {'entity_short': get_entity(e['entity'])['short'],
                                                                                                         'mine': e['owner_id'] == actor['id']} if e else None})
    open_count = c.execute(select(func.count()).select_from(inbound).where(*base, inbound.c.id.notin_(handled))).scalar()
    return {'items': items, 'has_more': more, 'open': open_count}


def set_handled(c, actor: dict, inbound_id: str, handled: bool) -> dict:
    row = _row(c, actor, inbound_id)
    _state_row(c, inbound_id)
    t = time.time()
    c.execute(update(inbound_state).where(inbound_state.c.inbound_id == inbound_id).values(
        handled_at=t if handled else None, handled_by=actor['id'] if handled else None, updated=t))
    if row['envelope_id']:
        import esign
        esign.record(c, row['envelope_id'], 'reply_handled' if handled else 'reply_reopened', actor['name'], detail={'from': row['from_addr']})
    db.log(c, actor, 'inbox.handled' if handled else 'inbox.reopened', _client_of(c, row), {'reply': inbound_id, 'from': row['from_addr']})
    return states(c, [inbound_id]).get(inbound_id, EMPTY)


def _client_of(c, row: dict):
    if not row['envelope_id']:
        return None
    return c.execute(select(envelopes.c.client_id).where(envelopes.c.id == row['envelope_id'])).scalar()


def answer(c, actor: dict, inbound_id: str, text: str, handled: bool) -> dict:
    row = _row(c, actor, inbound_id)
    message = str(text or '').replace('\r', '').strip()
    if len(message) < 2:
        raise HTTPException(400, 'Write your answer first.')
    if len(message) > 8000:
        raise HTTPException(400, 'Keep the answer under 8,000 characters.')
    if not row['envelope_id']:
        raise HTTPException(409, 'This reply is not tied to an envelope, so the portal cannot tell which company mailbox to answer from. Answer it from your email.')
    envelope = c.execute(select(envelopes).where(envelopes.c.id == row['envelope_id'])).mappings().one()
    box = mailer.load(c, envelope['entity'])
    if not mailer.ready(box):
        raise HTTPException(409, f"The {get_entity(envelope['entity'])['short']} mailbox is not connected, so the answer cannot be sent. A Super Admin can connect it under Admin › Company mailboxes.")
    address = mailer.valid_email(row['from_addr'])
    name = c.execute(select(recipients.c.name).where(recipients.c.id == row['recipient_id'])).scalar() if row['recipient_id'] else ''
    entity = get_entity(envelope['entity'])
    subject, body, html_body = mailer.compose('answer', dict(entity=entity, box=box, subject=row['subject'] or envelope['subject'], message=message,
                                                             recipient_name=name or address, sender_name=entity['display'], by_name=actor['name'],
                                                             quoted=row['snippet'][:1500], quoted_from=name or address))
    oid = mailer.enqueue(c, envelope['entity'], 'answer', [address], subject, body, html_body, envelope_id=envelope['id'], recipient_id=row['recipient_id'])
    state = _state_row(c, inbound_id)
    t = time.time()
    answers = list(state['answers'] or []) + [{'at': t, 'by': actor['id'], 'by_name': actor['name'], 'text': message, 'outbox_id': oid}]
    values = {'answers': answers, 'updated': t}
    if handled:
        values.update(handled_at=t, handled_by=actor['id'])
    c.execute(update(inbound_state).where(inbound_state.c.inbound_id == inbound_id).values(**values))
    import esign
    esign.record(c, envelope['id'], 'reply_answered', actor['name'], detail={'to': address})
    db.log(c, actor, 'inbox.answered', envelope['client_id'], {'reply': inbound_id, 'envelope': envelope['ref'], 'to': esign.mask_email(address)})
    return states(c, [inbound_id]).get(inbound_id, EMPTY)


def install(app) -> None:
    @app.get('/api/inbox')
    def api_inbox(request: Request, state: str = 'open', q: str = '', page: int = 0):
        with db.engine.connect() as c:
            a = sec.get_actor(request, c)
            return listing(c, a, state if state in ('open', 'handled', 'all') else 'open', q.strip(), page)

    @app.get('/api/inbox/count')
    def api_inbox_count(request: Request):
        handled = select(inbound_state.c.inbound_id).where(inbound_state.c.handled_at.isnot(None))
        with db.engine.connect() as c:
            a = sec.get_actor(request, c)
            return {'open': c.execute(select(func.count()).select_from(inbound).where(inbound.c.kind == 'reply', _visible(a), inbound.c.id.notin_(handled))).scalar()}

    @app.post('/api/inbox/{inbound_id}/handled')
    def api_handled(inbound_id: str, request: Request, payload: dict = Body(...)):
        with db.engine.begin() as c:
            a = sec.get_actor(request, c)
            return {'state': set_handled(c, a, inbound_id, payload.get('handled') is not False)}

    @app.post('/api/inbox/{inbound_id}/answer')
    def api_answer(inbound_id: str, request: Request, payload: dict = Body(...)):
        with db.engine.begin() as c:
            a = sec.get_actor(request, c)
            return {'state': answer(c, a, inbound_id, payload.get('text'), payload.get('handled') is True)}
