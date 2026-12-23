"""Reference prefixes: every company's agreements and envelopes carry that company's own initials (package 5.6.0-legal.4).

Before this, every generated agreement was "TFSC-<32 characters>" whichever company it was for, and every envelope a bare
"1A2B3C4D-5E6F". From now on a NEW agreement or envelope starts with its company's prefix:

    House of RCM            HORM-<32 characters>     envelope HORM-1A2B3C4D-5E6F
    24-7 Consultancy        TFSC-<32 characters>     envelope TFSC-1A2B3C4D-5E6F   (24-7's agreements look as before)
    Scribe Align            SA-<32 characters>       envelope SA-1A2B3C4D-5E6F
    Extended Health Svcs    EHS-<32 characters>      envelope EHS-1A2B3C4D-5E6F
    any other company       its initials (Super Admin can set it in Admin > Company settings)

A reference is given once and never changes: existing agreements and envelopes keep exactly the reference they have
(printed on their PDFs, in emails, certificates, the OCS feed and the CRM). Changing a prefix later only affects
agreements and envelopes made after the change.

The 32 characters after the prefix are still the generation job's id, so an agreement is found from its reference
whatever its prefix (``job_of``), and an uploaded PDF is recognised by those 32 characters (agreement_reader).

Prefixes chosen by a Super Admin are kept in the settings table under "reference_prefixes" ({company key: prefix}); no
table or column is added. A company without a saved prefix uses its default, derived from its legal name (which never
changes), so the default is stable.
"""
from __future__ import annotations

import re

from sqlalchemy import select

import database as db

SETTING = 'reference_prefixes'
PREFIX = re.compile(r'(?=[A-Z0-9]*[A-Z])[A-Z0-9]{2,6}')         # 2 to 6 letters or digits, at least one letter (envelope refs stay within 20)
CONTRACT_ID = re.compile(r'([A-Z0-9]{1,8})-([0-9A-F]{32})')
RESERVED = {'PREVIEW', 'TEST', 'CL'}
BUILTIN = {'24-7': 'TFSC', 'scribe': 'SA', 'ehs': 'EHS'}       # by company key
NAMED = ((re.compile(r'HOUSE\s+OF\s+RCM\b'), 'HORM'),)        # the owner's choice for House of RCM (any legal form)
SUFFIXES = {'LLC', 'L.L.C.', 'INC', 'INC.', 'INCORPORATED', 'CORP', 'CORP.', 'CORPORATION', 'CO', 'CO.', 'COMPANY', 'LTD',
            'LTD.', 'LIMITED', 'LLP', 'LP', 'PLLC', 'PC', 'P.C.', 'PA', 'P.A.', '&', 'AND'}


def _entities():
    import entities
    return entities


def default_prefix(name: str, key: str = '') -> str:
    """The prefix a company has when none was saved: fixed for the built-ins, else its initials."""
    if key in BUILTIN:
        return BUILTIN[key]
    upper = ' '.join(str(name or '').upper().split())
    for pattern, prefix in NAMED:
        if pattern.match(upper):
            return prefix
    words = [re.sub(r'[^A-Z0-9]', '', w) for w in re.split(r'[\s,]+', upper) if w and w not in SUFFIXES]
    words = [w for w in words if w]
    # the first letter of each word; a word that starts with a digit is kept whole (3E MEDICAL BILLING: 3EMB)
    letters = ''.join(w if w[0].isdigit() else w[0] for w in words)
    if len(words) == 1 or len(letters) < 2:
        letters = ''.join(words)[:3]
    letters = letters[:6]
    if not re.search(r'[A-Z]', letters):
        letters = ('C' + letters)[:6]
    return letters if len(letters) >= 2 else (letters + 'X')


def saved(c) -> dict:
    value = c.execute(select(db.settings.c.value).where(db.settings.c.key == SETTING)).scalar()
    return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str) and PREFIX.fullmatch(v)} if isinstance(value, dict) else {}


def prefixes(c, ents: dict | None = None) -> dict:
    """{legal name: prefix} for every company. A saved prefix wins; defaults never repeat another company's prefix
    (built-ins first, then the other companies in the order they were added, a digit appended on a clash)."""
    ents = dict(ents if ents is not None else _entities().ENTITIES)
    mine = saved(c)
    out, used = {}, set()
    for name, e in ents.items():
        if e.get('key') in mine:
            out[name] = mine[e['key']]
            used.add(out[name])
    for name, e in ents.items():
        if name in out:
            continue
        base = default_prefix(name, e.get('key', ''))
        prefix, n = base, 2
        while prefix in used or prefix in RESERVED:
            prefix = base[:6 - len(str(n))] + str(n)
            n += 1
        out[name] = prefix
        used.add(prefix)
    return out


def prefix_for(c, entity_name: str) -> str:
    try:
        ents = _entities().ENTITIES
        if entity_name not in ents:
            return default_prefix(entity_name)
        return prefixes(c, ents)[entity_name]
    except Exception:  # noqa: BLE001  (a reference is never refused: the derived default is always available)
        return default_prefix(entity_name)


def contract_id(c, job_id: str, entity_name: str) -> str:
    return f'{prefix_for(c, entity_name)}-{job_id.upper()}'


def preview_id(c, entity_name: str) -> str:
    return f'{prefix_for(c, entity_name)}-PREVIEW'


def envelope_ref(c, entity_name: str, random_part: str) -> str:
    return f'{prefix_for(c, entity_name)}-{random_part}'


def job_of(contract_id: str | None) -> str:
    """The generation job's id inside an agreement reference, whatever its prefix ('' if it is not one)."""
    m = CONTRACT_ID.fullmatch(str(contract_id or '').strip().upper())
    return m.group(2).lower() if m else ''


def validate(value, name: str, key: str, c) -> str:
    """A prefix a Super Admin typed: 2 to 6 letters or digits, starting with a letter, used by no other company."""
    prefix = re.sub(r'\s+', '', str(value or '')).upper().rstrip('-')
    if not PREFIX.fullmatch(prefix):
        raise ValueError('Reference prefix: 2 to 6 letters or digits, with at least one letter (for example HORM).')
    if prefix in RESERVED:
        raise ValueError(f'Reference prefix: {prefix} is reserved. Choose another.')
    for other, p in prefixes(c).items():
        if other != name and p == prefix:
            raise ValueError(f'Reference prefix: {prefix} is already used by {other}. Choose another.')
    return prefix


def save(c, key: str, prefix: str) -> None:
    value = c.execute(select(db.settings.c.value).where(db.settings.c.key == SETTING)).scalar()
    current = dict(value) if isinstance(value, dict) else {}
    current[key] = prefix
    if c.execute(db.settings.update().where(db.settings.c.key == SETTING).values(value=current)).rowcount == 0:
        c.execute(db.settings.insert().values(key=SETTING, value=current))
