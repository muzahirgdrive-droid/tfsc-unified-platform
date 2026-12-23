"""Package 5.6.0-legal.3 (kept in legal.4): the read-only agreement activity the TFSC CRM reads (/api/integration/crm/v1).

The CRM links on the envelope reference, the client number, phone and email; from legal.4 a new envelope's reference
carries its company's prefix (HORM-..., SA-...) and is passed through unchanged. Older references are listed as they are.
"""
import time

import database as db
import esign_db as t
import test_integration_v1
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

import portal

CRM = '/api/integration/crm/v1'


class CrmActivity(test_integration_v1.Base):
    # the OCS feed fixtures, without running the OCS feed's own tests again here
    make_token, client = test_integration_v1.Feed.make_token, test_integration_v1.Feed.client
    services_payload, signed_envelope = test_integration_v1.Feed.services_payload, test_integration_v1.Feed.signed_envelope

    def setUp(self):
        super().setUp()
        self.feed_api = TestClient(portal.app, base_url='http://127.0.0.1:8765')
        self.token = self.make_token('CRM')

    def tearDown(self):
        self.feed_api.close()
        super().tearDown()

    def crm(self, path, token=None, **params):
        token = self.token if token is None else token
        return self.feed_api.get(CRM + path, params=params, headers={'Authorization': f'Bearer {token}'} if token else {})

    def counts(self):
        with db.engine.connect() as c:
            return {name: c.execute(select(func.count()).select_from(table)).scalar()
                    for name, table in (('envelopes', t.envelopes), ('recipients', t.recipients), ('clients', db.clients), ('contracts', db.contracts),
                                        ('documents', t.documents), ('settings', db.settings))}

    def test_only_a_valid_token_reads_it_and_nothing_is_written(self):
        self.assertEqual(self.crm('/meta', token='').status_code, 401)
        self.assertEqual(self.crm('/meta', token='wrong-token').status_code, 401)
        before = self.counts()
        meta = self.crm('/meta')
        self.assertEqual(meta.status_code, 200, meta.text)
        self.assertEqual(meta.json()['contract'], 'tfsc.agreements.crm-activity/1')
        self.assertEqual(self.crm('/envelopes').status_code, 200)
        self.assertEqual(self.crm('/nothing-here').status_code, 404)
        for bad in ({'since': 'x'}, {'after': 'not-an-id'}, {'limit': 0}, {'limit': 201}):
            self.assertEqual(self.crm('/envelopes', **bad).status_code, 400, bad)
        self.assertEqual(self.counts(), before, 'reading the CRM activity changes nothing')
        self.assertEqual(self.feed_api.get('/api/integration/v1/meta', headers={'Authorization': f'Bearer {self.token}'}).status_code, 200,
                         'the OCS feed answers the same token as before')

    def test_envelopes_are_listed_with_their_reference_as_it_is_and_practice_ones_never(self):
        client_id = self.client()
        old = self.signed_envelope(client_id)
        new = self.signed_envelope(client_id, status='sent')
        practice = self.signed_envelope(client_id, test=True)
        refs = {}
        with db.engine.begin() as c:
            for env, ref in ((old, 'A1B2C3D4E5F6'), (new, 'HORM-1A2B3C4D-5E6F'), (practice, 'SA-0000AAAA-BBBB')):
                env_id = env[0]
                c.execute(update(t.envelopes).where(t.envelopes.c.id == env_id).values(ref=ref, updated=time.time()))
                refs[ref] = env_id
        r = self.crm('/envelopes', since=0, limit=200)
        self.assertEqual(r.status_code, 200, r.text)
        listed = {e['ref']: e for e in r.json()['envelopes']}
        self.assertIn('A1B2C3D4E5F6', listed, 'an older reference is listed unchanged')
        self.assertIn('HORM-1A2B3C4D-5E6F', listed, "a new reference keeps its company's prefix")
        self.assertNotIn('SA-0000AAAA-BBBB', listed, 'a practice envelope never leaves TFS Agreements')
        self.assertEqual(listed['A1B2C3D4E5F6']['status'], 'completed')
        self.assertEqual(listed['HORM-1A2B3C4D-5E6F']['status'], 'sent')
        with db.engine.connect() as c:
            number = c.execute(select(db.clients.c.client_number).where(db.clients.c.id == client_id)).scalar()
        self.assertTrue(all(e['client_number'] == number for e in listed.values()), 'the CL number the CRM matches on is unchanged')
        for e in listed.values():
            for hidden in ('message', 'note', 'access_code', 'ip', 'signature'):
                self.assertNotIn(hidden, e)
