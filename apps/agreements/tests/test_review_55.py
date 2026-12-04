"""Release 5.5: the owner's review of December 3.

1. An agreement generated here, changed in Word and uploaded as a PDF is recognized (by the reference printed on it): it counts
   as that agreement for the client (a BAA and a Services Agreement sent together both show "out for signature"), what was
   changed is listed, and a changed fee reaches Client Success as signed.
2. Initials are never placed on a letterhead footer drawn as artwork.
3. A signed BAA is never generated again by accident; a signed agreement always shows as signed.
4. The Create user dialog keeps Save user in view (markup checked here; the layout in a browser).
"""
import base64
import io
import time
import unittest

import database as db
import esign_db as t
import esign_pdf
import integration_v1
from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas
from sqlalchemy import select, update
from test_client_records import Records
from test_esign import EHS, SCRIBE

REF = 'TFSC-' + '0A1B2C3D4E5F60718293A4B5C6D7E8F9'
SERVICES = [{'id': 'medical_billing', 'name': 'Medical Billing, Including Coding', 'model': 'percentage', 'rate': 5}]


def agreement(title: str, ref: str = REF, fee: str = '5%', effective: str = 'October 5, 2026', footer_art: bool = True, pages: int = 3) -> bytes:
    """A PDF laid out like an agreement generated here: title, reference, body, a fee table, a footer band drawn as artwork."""
    out = io.BytesIO()
    c = canvas.Canvas(out, pagesize=LETTER)
    for n in range(1, pages + 1):
        if footer_art:       # the letterhead footer: a coloured band with no text in it
            c.setFillColorRGB(0, 0.68, 0.94)
            c.rect(0, 0, 612, 46, stroke=0, fill=1)
            c.setFillColorRGB(0, 0, 0)
        c.setFont('Times-Roman', 9)
        c.drawString(250, 60, f'{title} · {ref}')
        c.drawString(520, 60, f'Page {n} of {pages}')
        c.setFont('Times-Roman', 11)
        y = 720
        if n == 1:
            c.setFont('Times-Bold', 16)
            c.drawString(200, y, title.upper())
            c.setFont('Times-Roman', 10)
            c.drawString(120, y - 18, f'Agreement Reference {ref} · Effective Date {effective}')
            y -= 50
        for i in range(18):
            c.drawString(54, y - i * 16, f'Clause {n}.{i} The Parties agree to the terms set out in this section of the agreement.')
        if n == 2:
            c.drawString(54, 380, 'Service Fee (USD, unless stated as a percentage)')
            c.drawString(54, 362, f'Medical Billing, Including Coding {fee}')
        if n == pages:
            for i, (left, right) in enumerate((('Signature: ________', 'Signature: ________'), ('Name: Naeem Abbas', 'Name: ________'),
                                               ('Title: Chief Executive Officer', 'Title: ________'), ('Date: October 5, 2026', 'Date: ________'))):
                c.drawString(54, 300 - i * 30, left)
                c.drawString(320, 300 - i * 30, right)
        c.showPage()
    c.save()
    return out.getvalue()


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


class Review55(Records):
    def make_contract(self, owner, client_id, entity=SCRIBE, ref=REF, kinds=('baa', 'services')):
        payload = {'client_name': 'Coastal Heart & Vascular Partners PLLC', 'entity': entity, 'effective_date': '2026-10-05', 'baa_effective_date': '2026-10-05',
                   'client_signatory': 'Elena Ruiz', 'client_title': 'Managing Partner', 'client_email': 'elena@coastal.test', 'services': SERVICES,
                   'document_types': list(kinds), 'governing_state': 'Florida'}
        with db.engine.begin() as c:
            c.execute(db.contracts.insert().values(id=ref, client_id=client_id, owner_id=owner['id'], entity=entity, created=time.time(), payload=payload,
                                                   folder=str(self.root), version='5.4.0', legacy=False))
            for kind in kinds:
                body = agreement({'baa': 'Business Associate Agreement', 'services': 'Services Agreement'}[kind], ref)
                c.execute(db.documents.insert().values(id=db.uid(), contract_id=ref, name=f'{kind} {ref}.pdf', kind='pdf', agreement=kind, path=str(self.root / 'x.pdf'),
                                                       sha256=esign_pdf.sha256(body), size=len(body), body=body))
        return ref

    def start(self):
        self.connect_mailbox()
        self.login(self.u1)
        client_id = self.client(self.u1, 'Coastal Heart & Vascular Partners PLLC', address='1200 Harbor Point Dr, Venice, FL 34293')
        self.make_contract(self.u1, client_id)
        env = self.post('/api/esign/envelopes', {'contract_id': REF})
        self.assertEqual(env.status_code, 200, env.text)
        return client_id, env.json()

    def add_pdf(self, env, raw, name):
        r = self.post(f"/api/esign/envelopes/{env['id']}/documents", {'name': name, 'data': b64(raw)})
        return r

    def docs_state(self, client_id):
        row = next(x for x in self.register()['clients'] if x['id'] == client_id)
        return row['docs']

    # ---------------------------------------------------------------- 1. uploads are recognized
    def test_a_revised_services_agreement_is_recognized_counted_and_replaces_the_generated_one(self):
        client_id, env = self.start()
        self.assertEqual([d['agreement'] for d in env['documents']], ['baa', 'services'])
        r = self.add_pdf(env, agreement('Services Agreement', fee='4.5%'), f'Services {REF}.pdf')     # the file name says nothing useful
        self.assertEqual(r.status_code, 200, r.text)
        env = r.json()
        self.assertIn('replaced', env['notice'])
        self.assertIn('Recognized as the Services Agreement', env['notice'])
        self.assertEqual(sorted((d['source'], d['agreement']) for d in env['documents']), [('generated', 'baa'), ('upload', 'services')])
        up = next(d for d in env['documents'] if d['source'] == 'upload')
        self.assertEqual(up['recognized']['how'], 'reference')
        self.assertEqual(up['recognized']['contract_id'], REF)
        fee = [x for x in up['recognized']['changes'] if x['applied']]
        self.assertEqual((fee[0]['before'], fee[0]['after']), ('5%', '4.5%'))
        # placed like an agreement generated here: the client's column, initials above the footer
        sug = self.api.get(f"/api/esign/envelopes/{env['id']}/suggestions?signers=1").json()['documents'][up['id']]
        self.assertTrue(sug['generated'])
        for spot in sug['initials'][0]:
            self.assertLess(spot['y'] + spot['h'], 792 - 46, 'initials above the footer band')
        # sent: both agreements are out for signature
        signer = next(p for p in env['recipients'] if p['role'] == 'signer')
        fields = [dict(f, recipient=f['recipient_id']) for f in env['fields']]
        fields += [dict(f, kind=f['kind'], recipient=signer['id'], document_id=up['id'], page=b['page'], required=True, label='', options={})
                   for b in sug['blocks'] for f in b['fields']]
        people = [dict(p, key=p['id']) for p in env['recipients']]
        self.assertEqual(self.post(f"/api/esign/envelopes/{env['id']}/draft", {'version': env['version'], 'recipients': people, 'fields': fields}).status_code, 200)
        r = self.post(f"/api/esign/envelopes/{env['id']}/send")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.docs_state(client_id), {'baa': 'out', 'services': 'out', 'nda': 'none'})
        # signed: Client Success gets a Services Agreement with the fee as signed (4.5%), not as generated (5%)
        with db.engine.begin() as c:
            c.execute(update(t.envelopes).where(t.envelopes.c.id == env['id']).values(status='completed', completed_at=time.time()))
            c.execute(update(t.documents).where(t.documents.c.envelope_id == env['id']).values(final_pdf=b'%PDF-final', final_sha256='f' * 64))
            feed = integration_v1._portal_agreements(c, client_id)
        services = next(a for a in feed if a['kind'] == 'services')
        self.assertEqual(services['services'][0]['pricing']['rate'], '4.5')
        self.assertEqual(services['effective_on'], '2026-10-05')
        self.assertEqual(sorted(a['kind'] for a in feed), ['baa', 'services'])
        self.assertEqual(self.docs_state(client_id), {'baa': 'signed', 'services': 'signed', 'nda': 'none'})

    def test_a_changed_effective_date_is_taken_from_the_copy(self):
        client_id, env = self.start()
        env = self.add_pdf(env, agreement('Services Agreement', effective='January 1, 2027'), 'revised.pdf').json()
        up = next(d for d in env['documents'] if d['source'] == 'upload')
        dates = [x for x in up['recognized']['changes'] if x['applied'] == 'effective date']
        self.assertEqual((dates[0]['before'], dates[0]['after']), ('October 5, 2026', 'January 1, 2027'))
        with db.engine.connect() as c:
            facts = c.execute(select(t.document_facts.c['values']).where(t.document_facts.c.document_id == up['id'])).scalar()
        self.assertEqual(facts, {'effective_date': '2027-01-01'})

    def test_another_clients_agreement_is_refused(self):
        client_id, env = self.start()
        other = self.client(self.u1, 'Pinecrest Therapeutic Services PLLC')
        self.make_contract(self.u1, other, ref='TFSC-' + 'F' * 32)
        r = self.add_pdf(env, agreement('Services Agreement', ref='TFSC-' + 'F' * 32), 'services.pdf')
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn('Pinecrest Therapeutic Services PLLC', r.json()['error'])
        self.assertIn('not of this envelope', r.json()['error'])

    def test_other_pdfs_are_read_by_title_or_chosen_by_the_sender(self):
        client_id, env = self.start()
        for d in env['documents']:
            env = self.post(f"/api/esign/envelopes/{env['id']}/documents/{d['id']}/remove").json()
        env = self.add_pdf(env, agreement('Business Associate Agreement', ref='', footer_art=False), 'scan.pdf').json()
        self.assertEqual(env['documents'][0]['agreement'], 'baa')
        self.assertEqual(env['documents'][0]['recognized']['how'], 'title')
        env = self.add_pdf(env, agreement('Fee Schedule Addendum', ref='', footer_art=False), 'addendum.pdf').json()
        addendum = next(d for d in env['documents'] if d['name'] == 'addendum.pdf')
        self.assertIsNone(addendum['agreement'])
        self.assertIn('Choose what this document is', env['notice'])
        r = self.post(f"/api/esign/envelopes/{env['id']}/documents/{addendum['id']}/agreement", {'agreement': 'services'})
        self.assertEqual(r.status_code, 200, r.text)
        doc = next(d for d in r.json()['documents'] if d['id'] == addendum['id'])
        self.assertEqual((doc['agreement'], doc['recognized']['how']), ('services', 'chosen'))
        self.assertEqual(self.post(f"/api/esign/envelopes/{env['id']}/documents/{addendum['id']}/agreement", {'agreement': 'lease'}).status_code, 400)
        # removing the document removes what was recognized
        env = self.post(f"/api/esign/envelopes/{env['id']}/documents/{addendum['id']}/remove").json()
        with db.engine.connect() as c:
            self.assertIsNone(c.execute(select(t.document_facts).where(t.document_facts.c.document_id == addendum['id'])).first())

    def test_a_copy_from_the_client_profile_is_recognized_too(self):
        client_id, env = self.start()
        file_id = self.upload(client_id, agreement('Services Agreement', fee='4%'), name='Services revised.pdf')
        r = self.post(f"/api/esign/envelopes/{env['id']}/library", {'source': 'file', 'id': file_id})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(sorted((d['source'], d['agreement']) for d in r.json()['documents']), [('generated', 'baa'), ('upload', 'services')])

    # ---------------------------------------------------------------- 2. initials never on the letterhead footer
    def test_initials_avoid_footer_artwork_on_any_pdf(self):
        raw = agreement('Consent Form', ref='', pages=2)
        s = esign_pdf.suggest(raw, False, 2)
        for slot in s['initials']:
            for spot in slot:
                self.assertLess(spot['y'] + spot['h'], 792 - 46, spot)      # above the drawn band
        # a plain page without artwork keeps the usual bottom-right corner
        plain = esign_pdf.suggest(agreement('Consent Form', ref='', footer_art=False, pages=1), False, 1)['initials'][0][0]
        self.assertEqual((plain['x'], plain['y']), (612 - 28 - 52, 792 - 30 - 24))

    # ---------------------------------------------------------------- 3. a signed BAA stays signed and is not generated again
    def generate(self, client_id, kinds, **extra):
        from test_contract_studio import data
        body = dict(data(), id=client_id, entity=SCRIBE, client_name='Summit Orthopedic Group', document_types=kinds, output_root=str(db.OUTPUT), **extra)
        return self.api.post('/api/generate', json=body, headers={'X-CSRF-Token': self.csrf, 'Idempotency-Key': db.uid()})

    def test_a_signed_baa_is_not_generated_again(self):
        with db.engine.begin() as c:
            c.execute(db.companies.update().where(db.companies.c.name == SCRIBE).values(signatory='Naeem Abbas', title='Chief Executive Officer'))
        import entities
        entities.invalidate()
        self.login(self.u1)
        client_id = self.client(self.u1, 'Summit Orthopedic Group')
        self.envelope(self.u2, client_id, 'completed', kinds=('baa',))       # signed through a colleague's envelope
        on_file = self.api.get(f'/api/clients/{client_id}/on-file', params={'entity': SCRIBE}).json()['signed']
        self.assertEqual(on_file['baa']['source'], 'portal')
        r = self.generate(client_id, ['baa', 'services'])
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn('already signed a Business Associate Agreement with Scribe Align', r.json()['error'])
        self.assertEqual(self.generate(client_id, ['services']).status_code, 202)
        self.assertEqual(self.generate(client_id, ['baa', 'services'], replace_signed_baa='ok').status_code, 409, 'a reason of a few words')
        self.assertEqual(self.generate(client_id, ['baa', 'services'], replace_signed_baa='New owner since November').status_code, 202)
        with db.engine.connect() as c:
            logged = c.execute(select(db.audit.c.detail).where(db.audit.c.action == 'contract.baa_replaced')).scalar()
        self.assertEqual(logged['reason'], 'New owner since November')
        # another company has no signed BAA: generated as usual
        self.assertEqual(self.api.get(f'/api/clients/{client_id}/on-file', params={'entity': EHS}).status_code, 403, 'the user has no access to EHS')

    def test_status_rules(self):
        """What the client shows for the BAA and the Services Agreement with one company."""
        self.login(self.super)
        cases = [
            ('sent together', [('sent', ('baa', 'services'))], {'baa': 'out', 'services': 'out'}),
            ('both signed', [('completed', ('baa', 'services'))], {'baa': 'signed', 'services': 'signed'}),
            ('signed BAA, new BAA sent later', [('completed', ('baa',)), ('sent', ('baa',))], {'baa': 'signed', 'services': 'none'}),
            ('signed BAA, later BAA voided', [('completed', ('baa',)), ('voided', ('baa',))], {'baa': 'signed', 'services': 'none'}),
            ('signed BAA, SA out', [('completed', ('baa',)), ('sent', ('services',))], {'baa': 'signed', 'services': 'out'}),
            ('voided before signing', [('voided', ('baa', 'services'))], {'baa': 'none', 'services': 'none'}),
            ('SA declined', [('declined', ('services',))], {'baa': 'none', 'services': 'none'}),
            ('draft only', [('draft', ('baa', 'services'))], {'baa': 'none', 'services': 'none'}),
        ]
        for name, envelopes, want in cases:
            with self.subTest(name):
                client_id = self.client(self.u1, f'Status {name}')
                for status, kinds in envelopes:
                    self.envelope(self.u1, client_id, status, kinds=kinds)
                got = self.docs_state(client_id)
                self.assertEqual({k: got[k] for k in want}, want)

    # ---------------------------------------------------------------- 4. the Create user dialog
    def test_user_dialog_has_a_scrolling_body_and_a_footer_with_save(self):
        page = (db.APP / 'index.html').read_text(encoding='utf-8')
        dialog = page[page.index('<dialog id="user-dialog"'):page.index('</dialog>', page.index('<dialog id="user-dialog"'))]
        self.assertIn('<form id="user-form" class="dialog-form"><div class="dialog-body">', dialog)
        footer = dialog[dialog.index('<div class="dialog-footer">'):]
        self.assertIn('id="user-save"', footer)
        css = (db.APP / 'ui.css').read_text(encoding='utf-8')
        self.assertIn('dialog.portal-dialog .dialog-form>.dialog-body{flex:1 1 auto;min-height:0;overflow:auto', css)


if __name__ == '__main__':
    unittest.main()
