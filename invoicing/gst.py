"""
GST reference data: state codes and the helpers that read them.

The first two digits of a GSTIN and the "place of supply" on an invoice are
both these codes, and whether a sale is intra-state (CGST + SGST) or
inter-state (IGST) is decided by comparing the buyer's code with the seller's.
"""

import re

#: (code, name) for every state and union territory, as GSTN publishes them.
STATE_CHOICES = (
    ('01', 'Jammu and Kashmir'),
    ('02', 'Himachal Pradesh'),
    ('03', 'Punjab'),
    ('04', 'Chandigarh'),
    ('05', 'Uttarakhand'),
    ('06', 'Haryana'),
    ('07', 'Delhi'),
    ('08', 'Rajasthan'),
    ('09', 'Uttar Pradesh'),
    ('10', 'Bihar'),
    ('11', 'Sikkim'),
    ('12', 'Arunachal Pradesh'),
    ('13', 'Nagaland'),
    ('14', 'Manipur'),
    ('15', 'Mizoram'),
    ('16', 'Tripura'),
    ('17', 'Meghalaya'),
    ('18', 'Assam'),
    ('19', 'West Bengal'),
    ('20', 'Jharkhand'),
    ('21', 'Odisha'),
    ('22', 'Chhattisgarh'),
    ('23', 'Madhya Pradesh'),
    ('24', 'Gujarat'),
    ('26', 'Dadra and Nagar Haveli and Daman and Diu'),
    ('27', 'Maharashtra'),
    ('29', 'Karnataka'),
    ('30', 'Goa'),
    ('31', 'Lakshadweep'),
    ('32', 'Kerala'),
    ('33', 'Tamil Nadu'),
    ('34', 'Puducherry'),
    ('35', 'Andaman and Nicobar Islands'),
    ('36', 'Telangana'),
    ('37', 'Andhra Pradesh'),
    ('38', 'Ladakh'),
)

STATE_NAMES = dict(STATE_CHOICES)

#: Spellings customers actually type into the address form.
_ALIASES = {
    'mp': '23', 'm.p': '23', 'madhyapradesh': '23',
    'up': '09', 'u.p': '09', 'uttarpradesh': '09',
    'uk': '05', 'uttaranchal': '05',
    'newdelhi': '07', 'delhincr': '07', 'nctofdelhi': '07', 'nctdelhi': '07',
    'jk': '01', 'j&k': '01', 'jammuandkashmir': '01', 'jammukashmir': '01',
    'hp': '02', 'orissa': '21', 'pondicherry': '34', 'tamilnadu': '33', 'tn': '33',
    'westbengal': '19', 'wb': '19', 'ap': '37', 'andhrapradesh': '37',
    'telengana': '36', 'ts': '36', 'mh': '27', 'maharastra': '27',
    'gj': '24', 'gujrat': '24', 'rj': '08', 'chattisgarh': '22', 'chhatisgarh': '22',
    'cg': '22', 'andamanandnicobar': '35', 'andaman': '35',
    'damananddiu': '26', 'dadraandnagarhaveli': '26', 'dnhdd': '26',
}

_BY_KEY = {re.sub(r'[^a-z&.]', '', name.lower()).replace('.', ''): code for code, name in STATE_CHOICES}


def _key(value):
    return re.sub(r'[^a-z&.]', '', (value or '').lower())


def state_code_from_name(value):
    """Best-effort GST state code for a free-text state name, or ''."""
    raw = (value or '').strip()
    if re.fullmatch(r'\d{2}', raw) and raw in STATE_NAMES:
        return raw
    key = _key(raw)
    if not key:
        return ''
    if key in _ALIASES:
        return _ALIASES[key]
    key = key.replace('.', '')
    return _BY_KEY.get(key) or _ALIASES.get(key, '')


def state_label(code):
    """'Madhya Pradesh (23)' for display on invoices."""
    name = STATE_NAMES.get(code or '')
    return f'{name} ({code})' if name else ''


GSTIN_RE = re.compile(r'^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$')


def normalise_gstin(value):
    return (value or '').strip().upper().replace(' ', '')


def is_valid_gstin(value):
    """Format check plus the GSTN check digit."""
    gstin = normalise_gstin(value)
    if not GSTIN_RE.match(gstin) or gstin[:2] not in STATE_NAMES:
        return False
    chars = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'
    total = 0
    for index, char in enumerate(gstin[:14]):
        value = chars.index(char) * (2 if index % 2 else 1)
        total += value // 36 + value % 36
    check = chars[(36 - total % 36) % 36]
    return gstin[14] == check
