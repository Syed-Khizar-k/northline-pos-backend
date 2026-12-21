"""
Sales tax and cheque balances — a line-for-line port of the front end's src/lib/tax.ts.

The till works a cheque out locally so the screen never waits, and the server works it out again
before accepting a payment. Both use IEEE doubles with the same operations in the same order, so
they always agree to the cent.
"""
import math

_EPS = 2.220446049250313e-16  # Number.EPSILON


def round2(n):
    """JavaScript's Math.round((n + Number.EPSILON) * 100) / 100."""
    return math.floor((n + _EPS) * 100 + 0.5) / 100


PROVINCES = {
    'AB': [('GST', 5, 'all')],
    'BC': [('GST', 5, 'all'), ('PST (liquor)', 10, 'alcohol')],
    'MB': [('GST', 5, 'all'), ('RST', 7, 'all')],
    'NB': [('HST', 15, 'all')],
    'NL': [('HST', 15, 'all')],
    'NS': [('HST', 14, 'all')],
    'ON': [('HST', 13, 'all')],
    'PE': [('HST', 15, 'all')],
    'QC': [('GST / TPS', 5, 'all'), ('QST / TVQ', 9.975, 'all')],
    'SK': [('GST', 5, 'all'), ('PST', 6, 'food'), ('Liquor tax', 10, 'alcohol')],
    'YT': [('GST', 5, 'all')],
    'NT': [('GST', 5, 'all')],
    'NU': [('GST', 5, 'all')],
}


def tax_code(settings):
    """
    The sales tax a restaurant charges, as one short text: a province code, 'NONE', or the
    restaurant's own taxes spelled out ('C:GST|5|all;Liquor|10|alcohol'). A cheque keeps the code
    it was first paid under, so changing the set-up later never rewrites an old receipt.
    """
    sales = settings.get('salesTax') or {}
    mode = sales.get('mode')
    if mode == 'none':
        return 'NONE'
    if mode == 'custom' and sales.get('taxes'):
        return 'C:' + ';'.join(f"{t['name']}|{t['rate']:g}|{t['appliesTo']}" for t in sales['taxes'])
    return settings.get('province') or 'ON'


def taxes_for(code):
    if code == 'NONE':
        return []
    if code and code.startswith('C:'):
        out = []
        for part in code[2:].split(';'):
            bits = part.split('|')
            if len(bits) == 3 and bits[2] in ('all', 'food', 'alcohol'):
                try:
                    out.append((bits[0], float(bits[1]), bits[2]))
                except ValueError:
                    pass
        return out
    return PROVINCES.get(code) or PROVINCES['ON']


def calc_totals(lines, discount, province):
    taxes_def = taxes_for(province)
    sub = {'food': 0.0, 'alcohol': 0.0}
    items = 0
    for line in lines:
        sub[line['taxClass']] += line['unitPrice'] * line['qty']
        items += line['qty']
    subtotal = round2(sub['food'] + sub['alcohol'])
    disc = 0.0
    if discount and subtotal > 0 and math.isfinite(discount['value']):
        disc = (subtotal * discount['value']) / 100 if discount['type'] == 'pct' else discount['value']
    # a discount can take a cheque to zero but never below, and never adds to it
    disc = round2(min(max(disc, 0), subtotal))
    factor = (subtotal - disc) / subtotal if subtotal > 0 else 1
    base = {'food': sub['food'] * factor, 'alcohol': sub['alcohol'] * factor}
    taxes = []
    for name, rate, applies in taxes_def:
        amount = round2(((base['food'] + base['alcohol'] if applies == 'all' else base[applies]) * rate) / 100)
        if amount > 0 or name == taxes_def[0][0]:  # the first tax always shows, even at $0.00
            taxes.append({'name': name, 'rate': int(rate) if float(rate).is_integer() else rate, 'amount': amount})
    tax_total = 0.0
    for t in taxes:
        tax_total += t['amount']
    tax_total = round2(tax_total)
    net = round2(subtotal - disc)
    return {'subtotal': subtotal, 'discount': disc, 'net': net, 'taxes': taxes, 'taxTotal': tax_total, 'total': round2(net + tax_total), 'items': items}


def applied(p):
    """Portion of a payment that counts against the cheque (cash is rounded, the cheque is not)."""
    return round2(p['amount'] - (p.get('rounding') or 0))


def applied_total(payments):
    s = 0.0
    for p in payments:
        s += applied(p)
    return round2(s)


def balance_due(lines, discount, payments, tip, province):
    """What is still owed: total + tip, less what has been applied so far."""
    return round2(calc_totals(lines, discount, province)['total'] + tip - applied_total(payments))
