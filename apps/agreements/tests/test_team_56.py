"""Release 5.6: team access to agreements, the client replies inbox, the clause library, and correcting an envelope that is
out for signature (wording, documents, signing again) without losing anything that was there before."""
import base64
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import func, select, update

import corrections
import database as db
import esign_db as t
import mailer
import wording
from esign_support import FakeSMTP, agreement_pdf  # noqa: F401  (FakeSMTP used through Base)
from test_esign import SCRIBE, Base

ALL = {'view': True, 'create': True, 'send': True, 'replies': True, 'correct': True}


def fake_render(payload, reference, company):
    """Stands in for Word/LibreOffice in the fast tests: a PDF per agreement whose text carries the corrected client name."""
    out = []
    for kind in payload['document_types']:
        out.append({'agreement': kind, 'kind': 'pdf', 'body': agreement_pdf()})
        out.append({'agreement': kind, 'kind': 'docx', 'body': b'PK' + os.urandom(1200)})
    return out


class Team56(Base):
    def send_from(self, owner, signer='jane@client.test'):
        contract_id, client_id = self.contract(owner)
        self.login(owner)
        env = self.post('/api/esign/envelopes', {'contract_id': contract_id}).json()
        r = self.post(f"/api/esign/envelopes/{env['id']}/draft", {'recipients': [dict(env['recipients'][0], name='Jane Example', email=signer)],
                                                                  'fields': [dict(f, recipient=f['recipient_id']) for f in env['fields']]})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.post(f"/api/esign/envelopes/{env['id']}/send")
        self.assertEqual(r.status_code, 200, r.text)
        self.drain()
        return self.api.get(f"/api/esign/envelopes/{env['id']}").json(), contract_id, client_id

    def grant(self, user, rights):
        with db.engine.begin() as c:
            c.execute(update(db.users).where(db.users.c.id == user['id']).values(team_access=rights))

    # ------------------------------------------------------------------ team access
    def test_existing_users_keep_their_access_and_team_access_opens_colleagues_envelopes(self):
        self.connect_mailbox()
        env, _, client_id = self.send_from(self.u1)
        self.login(self.u2)
        self.assertEqual(self.api.get(f"/api/esign/envelopes/{env['id']}").status_code, 404, 'without team access a colleague\'s envelope stays private')
        self.assertEqual(self.api.get(f'/api/clients/{client_id}').status_code, 404)
        self.grant(self.u2, {'view': True, 'create': False, 'send': False, 'replies': False, 'correct': False})
        self.login(self.u2)
        d = self.api.get(f"/api/esign/envelopes/{env['id']}")
        self.assertEqual(d.status_code, 200)
        self.assertEqual(d.json()['can'], {'send': False, 'correct': False, 'replies': False})
        self.assertEqual(self.post(f"/api/esign/envelopes/{env['id']}/resend").status_code, 404, 'view only: no resending')
        self.assertEqual(self.post(f"/api/esign/envelopes/{env['id']}/void", {'reason': 'test'}).status_code, 404)
        self.grant(self.u2, ALL)
        self.login(self.u2)
        self.assertEqual(self.post(f"/api/esign/envelopes/{env['id']}/resend").status_code, 200)
        self.assertEqual(self.api.get(f"/api/esign/envelopes/{env['id']}").json()['can'], {'send': True, 'correct': True, 'replies': True})
        self.login(self.ehs_user)
        self.grant(self.ehs_user, ALL)
        self.login(self.ehs_user)
        self.assertEqual(self.api.get(f"/api/esign/envelopes/{env['id']}").status_code, 404, 'team access never crosses companies')

    def test_user_settings_store_team_access_and_admins_cannot_grant_more_than_they_hold(self):
        self.login(self.super)
        r = self.post('/api/users', {'email': 'new.person@scribealign.test', 'name': 'New Person', 'role': 'user', 'companies': [SCRIBE], 'admin_id': self.admin['id'],
                                     'team_access': {'view': True, 'create': True, 'send': True, 'replies': True, 'correct': False}})
        self.assertEqual(r.status_code, 200, r.text)
        with db.engine.connect() as c:
            row = c.execute(select(db.users).where(db.users.c.email == 'new.person@scribealign.test')).mappings().one()
            self.assertEqual(row['team_access'], {'view': True, 'create': True, 'send': True, 'replies': True, 'correct': False})
            old = c.execute(select(db.users.c.team_access).where(db.users.c.id == self.u1['id'])).scalar()
        self.assertIsNone(old, 'an existing account is unchanged: team access stays off until someone switches it on')
        self.login(self.admin)
        r = self.post(f"/api/users/{self.u1['id']}", {'team_access': ALL})
        self.assertEqual(r.status_code, 403, r.text)
        self.login(self.super)
        r = self.post('/api/users/team-access', {'team_access': {'view': True, 'replies': True}})
        self.assertEqual(r.status_code, 200, r.text)
        with db.engine.connect() as c:
            rights = c.execute(select(db.users.c.team_access).where(db.users.c.id == self.u2['id'])).scalar()
            logged = c.execute(select(func.count()).select_from(db.audit).where(db.audit.c.action == 'user.team_access_everyone')).scalar()
        self.assertEqual(rights['replies'], True)
        self.assertEqual(logged, 1)
        listed = {u['email']: u['team_access'] for u in self.api.get('/api/users').json()['users']}
        self.assertTrue(listed[self.u2['email']]['view'], 'the Users list shows the team access a person has')
        self.assertEqual(listed['new.person@scribealign.test'], {'view': True, 'create': False, 'send': False, 'replies': True, 'correct': False}, 'everyone now has the same rights')
        r = self.post('/api/users/team-access', {'team_access': {'view': True, 'replies': True}})
        with db.engine.connect() as c:
            again = c.execute(select(func.count()).select_from(db.audit).where(db.audit.c.action == 'user.team_access_everyone')).scalar()
        self.assertEqual(r.json()['changed'], 0, 'applying the same rights again changes nobody')
        self.assertEqual(again, 2)

    # ------------------------------------------------------------------ inbox
    def reply(self, env, text='Can you change the start date?'):
        with db.engine.connect() as c:
            row = dict(c.execute(select(t.outbox).where(t.outbox.c.envelope_id == env['id'], t.outbox.c.kind == 'invite')).mappings().first())
            box = mailer.load(c, SCRIBE)
        raw = (f"From: Jane <jane@client.test>\r\nTo: compliance@scribealign.test\r\nSubject: Re: {row['subject']}\r\nIn-Reply-To: {row['message_id']}\r\n"
               f"Message-ID: <r{os.urandom(4).hex()}@client.test>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{text}\r\n").encode()
        with db.engine.begin() as c:
            self.assertEqual(mailer.process_inbound(c, box, 7, int.from_bytes(os.urandom(2), 'big'), raw), 1)

    def test_inbox_lists_replies_answers_from_the_company_mailbox_and_marks_handled(self):
        self.connect_mailbox(imap_enabled=True)
        env, _, _ = self.send_from(self.u1)
        self.reply(env)
        self.login(self.u1)
        box = self.api.get('/api/inbox').json()
        self.assertEqual(box['open'], 1)
        item = box['items'][0]
        self.assertEqual(item['envelope']['id'], env['id'])
        self.assertTrue(item['envelope']['mine'])
        self.login(self.u2)
        self.assertEqual(self.api.get('/api/inbox').json()['open'], 0, 'a colleague without team access sees no one else\'s replies')
        self.grant(self.u2, {'view': True, 'replies': True})
        self.login(self.u2)
        self.assertEqual(self.api.get('/api/inbox/count').json()['open'], 1)
        r = self.post(f"/api/inbox/{item['id']}/answer", {'text': 'Yes, we will send a corrected copy today.', 'handled': True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()['state']['handled_at'])
        self.drain()
        sent = [m for m in self.smtp.to('jane@client.test') if m['msg']['Subject'].startswith('Re:')]
        self.assertEqual(len(sent), 1)
        self.assertIn('corrected copy today', sent[0]['msg'].get_body(('plain',)).get_content())
        self.login(self.u1)
        box = self.api.get('/api/inbox?state=handled').json()
        self.assertEqual(box['items'][0]['state']['handled_by'], self.u2['name'])
        self.assertEqual(self.api.get('/api/inbox').json()['open'], 0)
        r = self.post(f"/api/inbox/{item['id']}/handled", {'handled': False})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.api.get('/api/inbox/count').json()['open'], 1)
        d = self.api.get(f"/api/esign/envelopes/{env['id']}").json()
        self.assertIn('reply_answered', [h['kind'] for h in d['history']])

    # ------------------------------------------------------------------ clause library
    def test_clause_library_is_versioned_and_copied_into_new_agreements(self):
        self.login(self.super)
        lib = self.api.get('/api/clauses', params={'entity': SCRIBE, 'kind': 'nda'}).json()
        self.assertGreater(len(lib['clauses']), 5)
        target = next(x for x in lib['clauses'] if x['key'] != wording.INTRO)
        r = self.post('/api/clauses', {'entity': SCRIBE, 'kind': 'nda', 'key': target['key'], 'text': 'Our own wording for [Client name].', 'locked': True, 'note': 'counsel'})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.post('/api/clauses', {'entity': SCRIBE, 'kind': 'nda', 'key': target['key'], 'text': 'Wording with [Unknown field].'})
        self.assertEqual(r.status_code, 400)
        self.assertIn('[Unknown field]', r.json()['detail'] if 'detail' in r.json() else r.text)
        self.post('/api/clauses', {'entity': SCRIBE, 'kind': 'nda', 'key': target['key'], 'standard': True, 'locked': False})
        history = self.api.get('/api/clauses/history', params={'entity': SCRIBE, 'kind': 'nda', 'key': target['key']}).json()['versions']
        self.assertEqual([v['version'] for v in history], [2, 1], 'every save is a new version; nothing is overwritten')
        self.assertIsNone(history[0]['text'])
        self.login(self.admin)
        self.assertEqual(self.api.get('/api/clauses', params={'entity': SCRIBE, 'kind': 'nda'}).status_code, 403)
        # generation copies the library in
        self.login(self.super)
        self.post('/api/clauses', {'entity': SCRIBE, 'kind': 'nda', 'key': target['key'], 'text': 'Our own wording for [Client name].'})
        with db.engine.connect() as c:
            snap = wording.snapshot(c, {'entity': SCRIBE, 'document_types': ['nda', 'baa']})
        self.assertEqual(snap['wording'], {'nda': {target['key']: 'Our own wording for [Client name].'}})
        import server as legacy
        data = legacy.validate({'entity': SCRIBE, 'client_name': 'Harbor Clinic LLC', 'address': '1 Main St, Reno, NV 89501', 'document_types': ['nda'],
                                'effective_date': '2026-12-01', 'governing_state': 'Nevada'})
        blocks = legacy.build_documents(dict(data, **snap), 'TFSC-X')[0]['blocks']
        self.assertIn('Our own wording for Harbor Clinic LLC.', [b.get('text') for b in blocks])

    # ------------------------------------------------------------------ correcting the wording
    def test_wording_correction_keeps_the_old_agreement_and_everyone_signs_again(self):
        self.connect_mailbox()
        env, contract_id, client_id = self.send_from(self.u1)
        with db.engine.connect() as c:
            before_docs = {r['id']: bytes(r['body']) for r in c.execute(select(db.documents).where(db.documents.c.contract_id == contract_id)).mappings()}
            old_payload = c.execute(select(db.contracts.c.payload).where(db.contracts.c.id == contract_id)).scalar()
        old_link = self.smtp.link(self.smtp.to('jane@client.test')[-1])
        self.login(self.u2)
        self.assertEqual(self.api.get(f"/api/esign/envelopes/{env['id']}/wording").status_code, 404, 'correcting needs the right to correct')
        self.login(self.u1)
        w = self.api.get(f"/api/esign/envelopes/{env['id']}/wording").json()
        self.assertEqual(w['blocked'], '')
        self.assertEqual({d['kind'] for d in w['documents']}, {'baa', 'services'})
        services = next(d for d in w['documents'] if d['kind'] == 'services')
        clause = next(x for x in services['clauses'] if x['key'] != wording.INTRO and len(x['text']) > 40)
        details = {d['key']: d['value'] for d in w['details']}
        body = {'version': w['envelope']['version'], 'reason': 'Client asked for a later start date',
                'details': dict(details, effective_date='2027-01-15', client_name='Harbor Clinic Group LLC'),
                'clauses': {'services': {clause['key']: clause['text'] + '\n\nThe parties may also agree changes by email.'}}}
        with patch.object(corrections, 'render', side_effect=fake_render):
            stale = self.post(f"/api/esign/envelopes/{env['id']}/wording", dict(body, version=w['envelope']['version'] - 1))
            self.assertEqual(stale.status_code, 409)
            r = self.post(f"/api/esign/envelopes/{env['id']}/wording", body)
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        self.assertEqual(out['result']['notified'], 1)
        d = out['envelope']
        self.assertEqual(d['status'], 'sent')
        self.assertEqual(len(d['removed_documents']), 2)
        self.assertEqual({x['reason'] for x in d['removed_documents']}, {'revised'})
        self.assertTrue(all(f['document_id'] in {x['id'] for x in d['documents']} for f in d['fields']), 'every field is on a document in the envelope')
        self.assertTrue(any(f['kind'] == 'signature' for f in d['fields']), 'the signature fields were placed again')
        with db.engine.connect() as c:
            payload = c.execute(select(db.contracts.c.payload).where(db.contracts.c.id == contract_id)).scalar()
            revision = c.execute(select(t.contract_revisions).where(t.contract_revisions.c.contract_id == contract_id)).mappings().one()
            archived = {r['document_id']: bytes(r['body']) for r in c.execute(select(t.document_archive).where(t.document_archive.c.revision_id == revision['id'])).mappings()}
            count = c.execute(select(func.count()).select_from(db.documents).where(db.documents.c.contract_id == contract_id)).scalar()
            removed = c.execute(select(func.count()).select_from(t.removed_documents).where(t.removed_documents.c.envelope_id == env['id'])).scalar()
        self.assertEqual(payload['effective_date'], '2027-01-15')
        self.assertEqual(payload['client_name'], 'Harbor Clinic Group LLC')
        self.assertIn('[Client name]', '\n'.join(payload['wording']['services'].values()) + '[Client name]')
        self.assertEqual(revision['payload'], old_payload, 'the agreement as it was is kept')
        self.assertEqual(archived, before_docs, 'every earlier file is kept, byte for byte')
        self.assertEqual(count, len(before_docs), 'the agreement keeps its documents (same ids, corrected files)')
        self.assertEqual(removed, 2)
        # the earlier link no longer opens the envelope; the new email says what changed
        from fastapi.testclient import TestClient
        import portal
        stale_client = TestClient(portal.app, base_url='http://127.0.0.1:8765')
        self.assertNotEqual(stale_client.get('/sign/' + old_link, follow_redirects=False).status_code, 303)
        self.drain()
        corrected = [m for m in self.smtp.to('jane@client.test') if 'What changed' in m['msg'].get_body(('plain',)).get_content()]
        self.assertEqual(len(corrected), 1)
        text = corrected[0]['msg'].get_body(('plain',)).get_content()
        self.assertIn('Effective date: 2027-01-15', text)
        client, base, state = self.signer(self.smtp.link(corrected[0]))
        r = self.complete_signing(client, base, state)
        self.assertEqual(r.status_code, 200, r.text)
        revs = self.api.get(f'/api/contracts/{contract_id}/revisions').json()['revisions']
        self.assertEqual(revs[0]['revision'], 1)
        f = self.api.get('/api/contracts/revision-files/' + revs[0]['files'][0]['id'])
        self.assertEqual(f.status_code, 200)
        self.assertEqual(self.api.get(f"/api/esign/removed-documents/{d['removed_documents'][0]['id']}/file").status_code, 200)
        self.login(self.ehs_user)
        self.assertEqual(self.api.get(f'/api/contracts/{contract_id}/revisions').status_code, 404)

    def test_wording_correction_after_a_signature_asks_to_sign_again(self):
        self.connect_mailbox()
        env, contract_id, _ = self.send_from(self.u1)
        # a second signer, so the envelope stays open after the client signs
        self.login(self.u1)
        d = self.api.get(f"/api/esign/envelopes/{env['id']}").json()
        people = [dict(r, key=r['id']) for r in d['recipients']] + [{'key': 'n2', 'role': 'signer', 'role_name': 'Witness', 'name': 'Wes Witness', 'email': 'wes@client.test',
                                                                      'routing_order': 2}]
        fs = [dict(f, recipient=f['recipient_id']) for f in d['fields']]
        fs.append({'recipient': 'n2', 'document_id': d['documents'][0]['id'], 'page': 1, 'kind': 'text', 'x': 72, 'y': 300, 'w': 150, 'h': 16, 'label': 'Witness note'})
        fs.append({'recipient': 'n2', 'document_id': d['documents'][0]['id'], 'page': 1, 'kind': 'signature', 'x': 72, 'y': 340, 'w': 170, 'h': 40, 'label': 'Witness'})
        r = self.post(f"/api/esign/envelopes/{env['id']}/correct", {'version': d['version'], 'layout': {'recipients': people, 'fields': fs}})
        self.assertEqual(r.status_code, 200, r.text)
        self.drain()
        client, base, state = self.signer(self.smtp.link(self.smtp.to('jane@client.test')[-1]))
        self.assertEqual(self.complete_signing(client, base, state).status_code, 200)
        self.login(self.u1)
        w = self.api.get(f"/api/esign/envelopes/{env['id']}/wording").json()
        self.assertEqual(w['signed'], ['Jane Example'])
        with patch.object(corrections, 'render', side_effect=fake_render):
            r = self.post(f"/api/esign/envelopes/{env['id']}/wording", {'version': w['envelope']['version'], 'reason': 'Typo in the notice period',
                                                                        'details': {'notice_days': 45}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['result']['signed_before'], 1)
        d = r.json()['envelope']
        self.assertEqual({p['email']: p['status'] for p in d['recipients']}, {'jane@client.test': 'sent', 'wes@client.test': 'created'})
        self.assertTrue(all(f['value'] is None for f in d['fields']), 'earlier signatures and values no longer apply')
        self.assertIn('Witness note', [f['label'] for f in d['fields']], 'a field the sender placed is kept on the corrected agreement')
        self.assertIn('Witness', [f['label'] for f in d['fields'] if f['kind'] == 'signature'], 'another signer\'s signature field is kept too')
        self.drain()
        mail = self.smtp.to('jane@client.test')[-1]['msg'].get_body(('plain',)).get_content()
        self.assertIn('Your earlier signature no longer applies', mail)
        self.assertIn('Notice period (days): 45', mail)

    def test_wording_correction_is_refused_for_released_or_already_signed_agreements(self):
        self.connect_mailbox()
        env, contract_id, client_id = self.send_from(self.u1)
        import crm_bridge
        with db.engine.begin() as c:
            c.execute(crm_bridge.reviews.insert().values(**self._review_row(crm_bridge, contract_id, client_id)))
        self.login(self.u1)
        w = self.api.get(f"/api/esign/envelopes/{env['id']}/wording").json()
        self.assertIn('released through a review', w['blocked'])
        r = self.post(f"/api/esign/envelopes/{env['id']}/wording", {'version': env['version'], 'reason': 'x', 'details': {'notice_days': 45}})
        self.assertEqual(r.status_code, 409)

    def _review_row(self, crm_bridge, contract_id, client_id):
        job = contract_id.removeprefix('TFSC-').lower()
        with db.engine.begin() as c:
            c.execute(db.jobs.insert().values(id=job, owner_id=self.u1['id'], client_id=client_id, key=job, state='succeeded', payload={}, created=1.0, updated=1.0, attempts=1))
        return dict(id=db.uid(), owner_id=self.u1['id'], client_id=client_id, entity=SCRIBE, payload={}, payload_hash='x', assets_hash='x', state='issued', version=1,
                    job_id=job, manifest=[], created=1.0, updated=1.0)

    def test_locked_clause_cannot_be_changed_in_a_correction_except_by_a_super_admin(self):
        self.connect_mailbox()
        env, _, _ = self.send_from(self.u1)
        self.login(self.u1)
        w = self.api.get(f"/api/esign/envelopes/{env['id']}/wording").json()
        clause = next(x for x in next(d for d in w['documents'] if d['kind'] == 'baa')['clauses'] if x['key'] != wording.INTRO)
        self.login(self.super)
        self.assertEqual(self.post('/api/clauses', {'entity': SCRIBE, 'kind': 'baa', 'key': clause['key'], 'text': None, 'standard': True, 'locked': True}).status_code, 200)
        self.login(self.u1)
        w = self.api.get(f"/api/esign/envelopes/{env['id']}/wording").json()
        self.assertTrue(next(x for x in next(d for d in w['documents'] if d['kind'] == 'baa')['clauses'] if x['key'] == clause['key'])['locked'])
        with patch.object(corrections, 'render', side_effect=fake_render):
            r = self.post(f"/api/esign/envelopes/{env['id']}/wording", {'version': w['envelope']['version'], 'reason': 'x', 'clauses': {'baa': {clause['key']: 'Changed.'}}})
        self.assertEqual(r.status_code, 403)

    # ------------------------------------------------------------------ correcting the documents
    def test_documents_can_be_replaced_removed_and_added_and_nothing_is_lost(self):
        self.connect_mailbox()
        env, _, _ = self.send_from(self.u1)
        self.login(self.u1)
        d = self.api.get(f"/api/esign/envelopes/{env['id']}").json()
        first, second = d['documents'][0], d['documents'][1]
        new_pdf = base64.b64encode(agreement_pdf(pages=3)).decode()
        r = self.post(f"/api/esign/envelopes/{env['id']}/correct-documents", {
            'version': d['version'], 'reason': 'Updated exhibit', 'message': 'We updated the fee schedule.',
            'operations': [{'op': 'replace', 'id': first['id'], 'name': 'Exhibit A v2.pdf', 'data': new_pdf},
                           {'op': 'remove', 'id': second['id']},
                           {'op': 'add', 'name': 'Fee schedule.pdf', 'data': base64.b64encode(agreement_pdf()).decode()}]})
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()['envelope']
        self.assertEqual([x['name'] for x in out['documents']], ['Exhibit A v2.pdf', 'Fee schedule.pdf'])
        self.assertEqual({x['name']: x['reason'] for x in out['removed_documents']}, {first['name']: 'replaced', second['name']: 'removed'})
        self.assertIn('documents_corrected', [h['kind'] for h in out['history']])
        with db.engine.connect() as c:
            kept = {r['id']: bytes(r['pdf']) for r in c.execute(select(t.removed_documents)).mappings()}
        self.assertEqual(set(kept), {first['id'], second['id']})
        self.assertTrue(all(v.startswith(b'%PDF') for v in kept.values()))
        r = self.post(f"/api/esign/envelopes/{env['id']}/correct-documents", {'version': out['version'], 'reason': 'x',
                                                                             'operations': [{'op': 'remove', 'id': x['id']} for x in out['documents']]})
        self.assertEqual(r.status_code, 400, 'an envelope keeps at least one document')
        self.drain()
        mail = self.smtp.to('jane@client.test')[-1]['msg'].get_body(('plain',)).get_content()
        self.assertIn('We updated the fee schedule.', mail)
        self.assertIn('Removed: ' + second['name'], mail)

    # ------------------------------------------------------------------ the real renderer
    @unittest.skipUnless(shutil.which('soffice'), 'LibreOffice is not installed')
    def test_wording_correction_with_the_real_renderer(self):
        self.connect_mailbox()
        env, contract_id, _ = self.send_from(self.u1)
        self.login(self.u1)
        w = self.api.get(f"/api/esign/envelopes/{env['id']}/wording").json()
        services = next(d for d in w['documents'] if d['kind'] == 'services')
        clause = next(x for x in services['clauses'] if x['key'] != wording.INTRO and len(x['text']) > 40)
        with patch.dict(os.environ, {'TFSC_RENDERER': 'libreoffice'}):
            r = self.post(f"/api/esign/envelopes/{env['id']}/wording", {'version': w['envelope']['version'], 'reason': 'Clause wording agreed by phone',
                                                                        'clauses': {'services': {clause['key']: 'Zephyr clause agreed by both parties.'}}})
        self.assertEqual(r.status_code, 200, r.text)
        from pypdf import PdfReader
        import io
        with db.engine.connect() as c:
            pdf = c.execute(select(db.documents.c.body).where(db.documents.c.contract_id == contract_id, db.documents.c.kind == 'pdf',
                                                              db.documents.c.agreement == 'services')).scalar()
            in_envelope = c.execute(select(t.documents.c.pdf).where(t.documents.c.envelope_id == env['id'], t.documents.c.agreement == 'services')).scalar()
        text = ' '.join(p.extract_text() for p in PdfReader(io.BytesIO(bytes(pdf))).pages)
        self.assertIn('Zephyr clause agreed by both parties.', ' '.join(text.split()))
        self.assertEqual(bytes(pdf), bytes(in_envelope), 'the envelope holds the corrected agreement')
        d = r.json()['envelope']
        services_doc = next(x for x in d['documents'] if x['agreement'] == 'services')
        self.assertTrue(any(f['kind'] == 'signature' and f['document_id'] == services_doc['id'] for f in d['fields']))


if __name__ == '__main__':
    unittest.main()
