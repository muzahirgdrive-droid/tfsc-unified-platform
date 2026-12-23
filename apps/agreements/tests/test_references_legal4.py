"""Package 5.6.0-legal.4: every company's NEW agreements and envelopes carry the company's own prefix (HORM-..., SA-...).

Existing agreements and envelopes keep their reference exactly; an uploaded copy is recognised whatever its prefix; a Super
Admin can change a company's prefix (unique, 2 to 6 characters) and only later agreements take it.
"""
import os
import shutil
import time
import unittest
from unittest.mock import patch

import database as db
import entities as entmod
import esign_db as t
import references
from sqlalchemy import select, update
from test_contract_studio import data
from test_esign import SCRIBE, Base
import test_client_records
import test_review_55
from test_review_55 import REF, agreement   # helpers only: importing a test class here would run its tests again

HOR = 'HOUSE OF RCM, LLC'
EXPECTED = {'HOUSE OF RCM, LLC': 'HORM', 'QUANTUM MEDICAL SERVICES': 'QMS', 'MEDEQUITY SOLUTIONS, INC.': 'MS', '3E MEDICAL BILLING, LLC': '3EMB',
            'BILLING NEST, LLC': 'BN', 'SCRIBE ALIGN LLC': 'SA', 'EXTENDED HEALTH SERVICES INC.': 'EHS', '24-7 CONSULTANCY LLC': 'TFSC'}


class Prefixes(unittest.TestCase):
    def test_defaults_are_the_companies_initials(self):
        for name, prefix in EXPECTED.items():
            key = {'SCRIBE ALIGN LLC': 'scribe', 'EXTENDED HEALTH SERVICES INC.': 'ehs', '24-7 CONSULTANCY LLC': '24-7'}.get(name, '')
            self.assertEqual(references.default_prefix(name, key), prefix, name)

    def test_job_of_reads_any_prefix_and_nothing_else(self):
        job = '0a1b2c3d4e5f60718293a4b5c6d7e8f9'
        for prefix in ('TFSC', 'HORM', 'SA', '3EMB'):
            self.assertEqual(references.job_of(f'{prefix}-{job.upper()}'), job)
        for other in ('SA-20240101-120000-ABCD', 'TFSC-PREVIEW', '', None, 'HORM-' + 'G' * 32):
            self.assertEqual(references.job_of(other), '')


class ReferencesInTheApp(Base):
    client = test_client_records.Records.client
    make_contract, start, add_pdf = test_review_55.Review55.make_contract, test_review_55.Review55.start, test_review_55.Review55.add_pdf   # the 5.5 helpers, not its tests

    def tearDown(self):
        entmod.invalidate()
        super().tearDown()

    @unittest.skipUnless(shutil.which('soffice'), 'LibreOffice is needed to generate an agreement')
    def generate(self, entity):
        import worker
        with db.engine.begin() as c:   # the signatory guard: a seeded company generates once its signatory is set
            c.execute(db.companies.update().where(db.companies.c.name == entity).values(signatory='Owner Example', title='Member'))
        entmod.invalidate()
        self.login(self.super)
        payload = dict(data(), entity=entity, output_root=str(db.OUTPUT), include_signature=False, document_types=['baa'],
                       governing_state=entmod.get_entity(entity)['governing_state'])
        r = self.api.post('/api/generate', json=payload, headers={'X-CSRF-Token': self.csrf, 'Idempotency-Key': db.uid()})
        self.assertEqual(r.status_code, 202, r.text)
        job = worker.claim()
        with patch.dict(os.environ, {'TFSC_RENDERER': 'libreoffice'}):   # the server's renderer (Word is only on Windows)
            result = worker.process(job)
        self.assertTrue(result and result['ok'], result)
        return job, result['contract_id']

    def test_house_of_rcm_agreements_and_envelopes_start_with_horm_and_older_ones_are_unchanged(self):
        # an agreement and an envelope from before this package: TFSC-... and a bare reference
        self.connect_mailbox()
        self.login(self.u1)
        old_client = self.client(self.u1, 'Coastal Heart & Vascular Partners PLLC')
        self.make_contract(self.u1, old_client)
        old_env = self.post('/api/esign/envelopes', {'contract_id': REF}).json()
        with db.engine.begin() as c:
            c.execute(update(t.envelopes).where(t.envelopes.c.id == old_env['id']).values(ref='1A2B3C4D-5E6F'))
        # a new House of RCM agreement
        job, contract_id = self.generate(HOR)
        self.assertEqual(contract_id, 'HORM-' + job['id'].upper())
        with db.engine.connect() as c:
            docs = c.execute(select(db.documents.c.name, db.documents.c.body).where(db.documents.c.contract_id == contract_id)).all()
        self.assertTrue(docs and all(contract_id in name for name, _ in docs), 'the file names carry the new reference')
        import agreement_reader
        pdf = next(bytes(body) for name, body in docs if name.endswith('.pdf'))
        self.assertIn(contract_id, ' '.join(agreement_reader.pages_text(pdf)).replace('\n', ' '), 'printed on the agreement itself')
        # its envelope starts with HORM- too
        env = self.post('/api/esign/envelopes', {'contract_id': contract_id}).json()
        self.assertRegex(env['ref'], r'^HORM-[0-9A-F]{8}-[0-9A-F]{4}$')
        # a Scribe Align envelope (no agreement) starts with SA-
        self.login(self.u1)
        sa = self.post('/api/esign/envelopes', {'entity': SCRIBE}).json()
        self.assertRegex(sa['ref'], r'^SA-[0-9A-F]{8}-[0-9A-F]{4}$')
        # the older agreement and envelope keep their references
        with db.engine.connect() as c:
            self.assertEqual(c.execute(select(t.envelopes.c.ref).where(t.envelopes.c.id == old_env['id'])).scalar(), '1A2B3C4D-5E6F')
            self.assertIsNotNone(c.execute(select(db.contracts.c.id).where(db.contracts.c.id == REF)).first())

    def test_an_uploaded_copy_is_recognised_with_its_company_prefix_and_with_the_old_one(self):
        self.connect_mailbox()
        self.login(self.u1)
        client_id = self.client(self.u1, 'Lakeview Pediatrics PLLC')
        new_ref = 'SA-' + 'ABCDEF0123456789ABCDEF0123456789'
        self.make_contract(self.u1, client_id, ref=new_ref)
        env = self.post('/api/esign/envelopes', {'contract_id': new_ref}).json()
        r = self.add_pdf(env, agreement('Services Agreement', ref=new_ref, fee='4.5%'), 'revised.pdf')
        self.assertEqual(r.status_code, 200, r.text)
        up = next(d for d in r.json()['documents'] if d['source'] == 'upload')
        self.assertEqual((up['recognized']['how'], up['recognized']['contract_id']), ('reference', new_ref))
        self.assertIn(f'Recognized as the Services Agreement {new_ref}', r.json()['notice'])
        # the earlier TFSC- reference is recognised exactly as before
        client_2, env_2 = self.start()
        r = self.add_pdf(env_2, agreement('Services Agreement', fee='4.5%'), 'revised.pdf')
        up = next(d for d in r.json()['documents'] if d['source'] == 'upload')
        self.assertEqual((up['recognized']['how'], up['recognized']['contract_id']), ('reference', REF))

    def test_a_super_admin_sets_a_prefix_it_must_be_unique_and_only_new_references_take_it(self):
        self.login(self.super)
        cards = {c['entity']: c['reference_prefix'] for c in self.api.get('/api/admin/companies').json()['companies']}
        for name, prefix in EXPECTED.items():
            self.assertEqual(cards[name], prefix)
        current = self.api.get('/api/admin/companies/details/house_of_rcm').json()['company']
        self.assertEqual(current['reference_prefix'], 'HORM')
        sent = ('name', 'short', 'display', 'email', 'address', 'governing_state', 'timezone', 'color', 'accent', 'margins')
        form = {k: v for k, v in current.items() if k in sent} | {'signatory': 'Owner Example', 'title': 'Member'}
        for bad, why in (('SA', 'already used'), ('H', '2 to 6'), ('HOUSEOFR', '2 to 6'), ('12', 'at least one letter'), ('PREVIEW', '2 to 6'), ('H-R', '2 to 6')):
            r = self.post('/api/admin/companies/details/house_of_rcm', form | {'reference_prefix': bad})
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn(why, r.json()['error'], bad)
        with db.engine.connect() as c:
            self.assertEqual(references.saved(c), {}, 'a refused prefix saves nothing')
        r = self.post('/api/admin/companies/details/house_of_rcm', form | {'reference_prefix': 'hor'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['company']['reference_prefix'], 'HOR')
        r = self.post('/api/admin/companies/details/scribe', {k: v for k, v in self.api.get('/api/admin/companies/details/scribe').json()['company'].items() if k in sent}
                      | {'reference_prefix': 'SAL'})
        self.assertEqual(r.status_code, 200, r.text)
        with db.engine.connect() as c:
            self.assertEqual(references.saved(c), {'house_of_rcm': 'HOR', 'scribe': 'SAL'})
            logged = [row.detail for row in c.execute(select(db.audit).where(db.audit.c.action == 'company.updated')).all()]
        self.assertTrue(any(isinstance(d, dict) and d.get('reference_prefix') == 'HOR' for d in logged), 'the change is in the activity log')
        job, contract_id = self.generate(HOR)
        self.assertEqual(contract_id, 'HOR-' + job['id'].upper())
        # leaving the field empty, or sending the same prefix, changes nothing
        self.assertEqual(self.post('/api/admin/companies/details/house_of_rcm', form | {'reference_prefix': ''}).status_code, 200)
        with db.engine.connect() as c:
            self.assertEqual(references.saved(c)['house_of_rcm'], 'HOR')

    def test_trash_and_review_links_still_find_the_job_of_a_prefixed_agreement(self):
        import client_trash
        import corrections
        import crm_bridge
        self.connect_mailbox()
        self.login(self.u1)
        client_id = self.client(self.u1, 'Coastal Heart & Vascular Partners PLLC')
        signed_job, unsigned_job, failed_job = 'ab' * 16, 'cd' * 16, 'ef' * 16
        signed, unsigned = 'HORM-' + signed_job.upper(), 'HORM-' + unsigned_job.upper()
        self.make_contract(self.u1, client_id, ref=signed)
        self.make_contract(self.u1, client_id, ref=unsigned)
        env = self.post('/api/esign/envelopes', {'contract_id': signed}).json()
        with db.engine.begin() as c:
            c.execute(update(t.envelopes).where(t.envelopes.c.id == env['id']).values(status='completed', completed_at=time.time()))
            for j in (signed_job, unsigned_job, failed_job):
                c.execute(db.jobs.insert().values(id=j, owner_id=self.u1['id'], client_id=client_id, key=j, state='succeeded',
                                                  payload={'entity': SCRIBE, 'client_name': 'Coastal'}, created=1.0, updated=1.0, attempts=1))
        with db.engine.begin() as c:
            self.assertEqual(client_trash.purge_generated(c, client_id), 1)
            payloads = dict(c.execute(select(db.jobs.c.id, db.jobs.c.payload).where(db.jobs.c.client_id == client_id)).all())
        self.assertEqual(payloads[signed_job]['client_name'], 'Coastal', 'the job of the signed HORM- agreement is kept')
        self.assertEqual(payloads[unsigned_job], {'entity': SCRIBE, 'purged': True})
        self.assertEqual(payloads[failed_job], {'entity': SCRIBE, 'purged': True})
        # an agreement released through a CRM review is found from its HORM- reference (its wording cannot be corrected)
        with db.engine.begin() as c:
            c.execute(crm_bridge.reviews.insert().values(id=db.uid(), owner_id=self.u1['id'], client_id=client_id, entity=SCRIBE, payload={}, payload_hash='x',
                                                          assets_hash='x', state='issued', version=1, job_id=unsigned_job, manifest=[], created=1.0, updated=1.0))
            self.assertIn('released through a review', corrections.blocked(c, {'status': 'sent', 'id': 'e' * 32}, {'id': unsigned}))


if __name__ == '__main__':
    unittest.main()
