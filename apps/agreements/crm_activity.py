"""TFS Agreements: agreement activity for the TFSC CRM, read only (package 5.6.0-legal.3).

The TFSC CRM runs on another server. It reads the signed-client feed that OCS reads (/api/integration/v1, unchanged)
and, with this module, the agreements as they go out: prepared, sent, viewed, declined, voided, expired, completed.
So a follow-up in the CRM shows "Agreement sent" the moment the envelope is sent here, with nothing typed twice.

Additive and read only:
* two GET routes under /api/integration/crm/v1/, behind the same bearer tokens as the OCS feed (Admin > Integrations)
  and the same check, integration_v1.authorize (failed tries are limited per address as for the feed);
* no table, no migration, no write of any kind, no change to the OCS feed or its contract, no change to any screen;
* test envelopes, test clients and templates are never shown; nothing of a purged client's details is shown; message
  bodies, private notes, decline reasons, access codes, signatures, IP addresses and documents are never shown.

GET /api/integration/crm/v1/meta
GET /api/integration/crm/v1/envelopes?since=<epoch seconds>&after=<envelope id>&limit=<1..200>
    Envelopes whose activity changed at or after `since`, oldest change first, with a keyset cursor (since, after):
    pass back the `next` object of the answer to read on. `changed` is the latest of the envelope's own `updated` and
    its recipients' sent / viewed / signed / declined times (viewing an envelope does not touch `updated`).
"""
from __future__ import annotations

import re

from fastapi import Request
from sqlalchemy import or_, select

import database as db
import integration_v1 as feed
from esign_db import documents, envelopes, recipients

PREFIX = '/api/integration/crm/v1'
CONTRACT = 'tfsc.agreements.crm-activity/1'
RELEASE = '5.6.0-legal.3'
MAX_LIMIT = 200
SHOWN = ('draft', 'sent', 'completing', 'completed', 'declined', 'voided', 'expired')


def _float(value: str | None) -> float | None:
    if value in (None, ''):
        return 0.0
    if not re.fullmatch(r'[0-9]{1,12}(\.[0-9]{1,9})?', value):
        return None
    return float(value)


def _changed(env: dict, recs: list[dict]) -> float:
    times = [env.get('updated') or 0.0]
    for r in recs:
        times += [r.get('sent_at') or 0.0, r.get('delivered_at') or 0.0, r.get('signed_at') or 0.0, r.get('declined_at') or 0.0]
    return float(max(times))


def activity(c, since: float, after: str, limit: int) -> dict:
    touched = select(recipients.c.envelope_id).where(or_(recipients.c.sent_at >= since, recipients.c.delivered_at >= since,
                                                         recipients.c.signed_at >= since, recipients.c.declined_at >= since))
    cols = (envelopes.c.id, envelopes.c.ref, envelopes.c.status, envelopes.c.entity, envelopes.c.client_id,
            envelopes.c.updated, envelopes.c.sent_at, envelopes.c.completed_at, envelopes.c.closed_at, envelopes.c.created)
    rows = [dict(r) for r in c.execute(select(*cols).where(envelopes.c.test.is_(False), envelopes.c.status.in_(SHOWN),
                                                            or_(envelopes.c.updated >= since, envelopes.c.id.in_(touched)))).mappings()]
    ids = [r['id'] for r in rows]
    recs: dict[str, list[dict]] = {}
    if ids:
        for i in range(0, len(ids), 500):
            for r in c.execute(select(recipients.c.envelope_id, recipients.c.role, recipients.c.role_name, recipients.c.routing_order,
                                      recipients.c.name, recipients.c.email, recipients.c.status, recipients.c.sent_at,
                                      recipients.c.delivered_at, recipients.c.signed_at, recipients.c.declined_at)
                               .where(recipients.c.envelope_id.in_(ids[i:i + 500]))).mappings():
                recs.setdefault(r['envelope_id'], []).append(dict(r))
    for r in rows:
        r['changed'] = _changed(r, recs.get(r['id'], []))
    rows = [r for r in rows if (r['changed'], r['id']) > (since, after)]
    rows.sort(key=lambda r: (r['changed'], r['id']))
    page, more = rows[:limit], len(rows) > limit
    clients = {}
    cids = sorted({r['client_id'] for r in page if r['client_id']})
    if cids:
        for k in c.execute(select(db.clients.c.id, db.clients.c.client_number, db.clients.c.name, db.clients.c.profile,
                                  db.clients.c.test, db.clients.c.purged_at).where(db.clients.c.id.in_(cids))).mappings():
            clients[k['id']] = dict(k)
    kinds: dict[str, set] = {}
    pids = [r['id'] for r in page]
    if pids:
        for d in c.execute(select(documents.c.envelope_id, documents.c.agreement, documents.c.source)
                           .where(documents.c.envelope_id.in_(pids))).mappings():
            if d['source'] != 'attachment':
                kinds.setdefault(d['envelope_id'], set()).add(d['agreement'] or 'other')
    out = []
    for r in page:
        k = clients.get(r['client_id']) if r['client_id'] else None
        if k and k['test']:
            continue  # a practice client never leaves TFS Agreements
        purged = bool(k and k['purged_at'] is not None)
        profile = k['profile'] if k and isinstance(k['profile'], dict) and not purged else {}
        people = sorted(recs.get(r['id'], []), key=lambda x: (x['routing_order'] or 0))
        signers = [x for x in people if x['role'] in ('signer', 'in_person')]
        viewed = [x['delivered_at'] for x in signers if x['delivered_at']]
        out.append({
            'ref': r['ref'], 'status': 'delivered' if r['status'] == 'sent' and viewed and not any(x['signed_at'] for x in signers) else r['status'],
            'company': feed.company_of(r['entity']) if hasattr(feed, 'company_of') else r['entity'],
            'client_ref': r['client_id'], 'client_number': None if purged else ((k or {}).get('client_number') or None),
            'client_name': None if purged else ((k or {}).get('name') or None),
            'client_phone': str(profile.get('phone') or '')[:60] or None, 'client_email': str(profile.get('email') or '')[:200] or None,
            'kinds': sorted(kinds.get(r['id'], set())),
            'created_at': feed.iso(r['created']), 'sent_at': feed.iso(r['sent_at']),
            'viewed_at': feed.iso(min(viewed)) if viewed else None, 'completed_at': feed.iso(r['completed_at']),
            'closed_at': feed.iso(r['closed_at']) if r['status'] in ('declined', 'voided', 'expired') else None,
            'changed': r['changed'],
            'recipients': [] if purged else [
                {'role': x['role'], 'company_signer': 'company' in (x['role_name'] or '').lower(),
                 'name': (x['name'] or '')[:150], 'email': (x['email'] or '')[:200], 'status': x['status'],
                 'sent_at': feed.iso(x['sent_at']), 'viewed_at': feed.iso(x['delivered_at']),
                 'signed_at': feed.iso(x['signed_at']), 'declined_at': feed.iso(x['declined_at'])} for x in signers],
        })
    last = page[-1] if page else None
    nxt = {'since': last['changed'], 'after': last['id']} if last else {'since': since, 'after': after}
    return {'contract': CONTRACT, 'release': RELEASE, 'envelopes': out, 'has_more': more, 'next': nxt,
            'generated_at': feed.iso(feed.utcnow())}


def install(app) -> None:
    @app.get(PREFIX + '/meta')
    def crm_meta(request: Request):
        refused = feed.authorize(request)
        if refused:
            return refused
        return {'contract': CONTRACT, 'release': RELEASE, 'generated_at': feed.iso(feed.utcnow())}

    @app.get(PREFIX + '/envelopes')
    def crm_envelopes(request: Request):
        refused = feed.authorize(request)
        if refused:
            return refused
        since = _float(request.query_params.get('since'))
        after = request.query_params.get('after') or ''
        limit = feed._as_int(request.query_params.get('limit'), 100)
        if since is None:
            return feed._error(400, 'bad_request', '"since" must be a number of seconds of 0 or more.')
        if after and not re.fullmatch(r'[a-f0-9]{32}', after):
            return feed._error(400, 'bad_request', '"after" must be an envelope id.')
        if limit is None or not 1 <= limit <= MAX_LIMIT:
            return feed._error(400, 'bad_request', f'"limit" must be a whole number from 1 to {MAX_LIMIT}.')
        with db.engine.connect() as c:
            return activity(c, since, after, limit)

    @app.get(PREFIX + '/{rest:path}')
    def crm_unknown(rest: str, request: Request):
        refused = feed.authorize(request)
        if refused:
            return refused
        return feed._error(404, 'not_found', 'There is no such route in the CRM activity API.')
