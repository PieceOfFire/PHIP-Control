"""Pure classification and port ordering; no ports are opened on import."""

import re

SUBSCRIPTS = str.maketrans('₀₁₂₃₄₅₆₇₈₉', '0123456789')
AUTO_PORT = 'Автоматически'
HYDROCARBONS = {
    'METHANE', 'ETHANE', 'ETHYLENE', 'ETHENE', 'ACETYLENE', 'ETHYNE',
    'PROPANE', 'PROPYLENE', 'PROPENE', 'BUTANE', 'ISOBUTANE', 'BUTENE',
    'BUTADIENE', '1,3-BUTADIENE', 'МЕТАН', 'ЭТАН', 'ЭТИЛЕН', 'АЦЕТИЛЕН',
    'ПРОПАН', 'ПРОПИЛЕН', 'БУТАН', 'ИЗОБУТАН', 'БУТЕН', 'БУТАДИЕН',
}


def infer_gas_role(gas):
    text = str(gas or '').translate(SUBSCRIPTS).strip().upper()
    # Instrument names may include a profile suffix (e.g. "C3H6 #3").
    # Ignore only a trailing number, leaving blends and other text intact.
    text = re.sub(r'\s*#\s*\d+\s*$', '', text).strip()
    if text in ('', 'UNKNOWN', 'НЕИЗВЕСТНО'):
        return 'Unassigned'
    if text in ('H2', 'HYDROGEN', 'ВОДОРОД', 'PARAHYDROGEN', 'PARA-H2', 'P-H2', 'PH2'):
        return 'H2'
    # Only pure C/H formulae, not CO2, alcohols, blends or arbitrary prefixes.
    formula = text.split(' (', 1)[0].replace('_', '')
    if re.fullmatch(r'C(?:[1-9]\d*|X)?H(?:[1-9]\d*|Y)?', formula) or text in HYDROCARBONS:
        return 'Alkene'
    return 'Other'


def port_hint(item):
    description = ' '.join(str(getattr(item, key, '') or '') for key in ('description', 'manufacturer', 'product')).lower()
    if getattr(item, 'vid', None) in (0x2341, 0x2A03) or 'arduino' in description:
        return 'arduino'
    if getattr(item, 'vid', None) == 0x1A86 or 'ch340' in description or 'ch341' in description:
        return 'compatible'
    return 'unknown'


def candidate_ports(items, *, exclude=(), include_non_usb=False, arduino=False, preferred=''):
    excluded = set(exclude)
    candidates = []
    for item in items:
        if item.device in excluded or (not include_non_usb and getattr(item, 'vid', None) is None):
            continue
        hint = port_hint(item)
        if not arduino and hint == 'arduino':
            continue
        rank = -1 if item.device == preferred else {'arduino': 0, 'compatible': 1, 'unknown': 2}[hint]
        candidates.append((rank if arduino else 0, item.device))
    return list(dict.fromkeys(port for _, port in sorted(candidates)))
