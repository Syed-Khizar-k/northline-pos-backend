"""
Card terminals through Stripe Terminal ("server-driven" integration): the till asks this server
to take a payment, the server tells Stripe which reader to wake, the guest taps or inserts their
card on the reader, and the till polls until Stripe reports the result.

Only api.stripe.com is ever called, with the restaurant's own secret key. Uses the standard
library so the backend needs no extra package.
"""
import json
import urllib.error
import urllib.parse
import urllib.request

from .api import ApiError

API = 'https://api.stripe.com/v1/'
# card brands as Stripe names them → the tenders the POS reports on
BRANDS = {'visa': 'Visa', 'mastercard': 'Mastercard', 'amex': 'Amex', 'american_express': 'Amex', 'interac': 'Interac Debit'}


def valid_key(key):
    return isinstance(key, str) and key.startswith(('sk_test_', 'sk_live_', 'rk_test_', 'rk_live_')) and 20 <= len(key) <= 200 and key.isascii() and ' ' not in key


def is_live(key):
    return key.startswith(('sk_live_', 'rk_live_'))


def call(key, method, path, params=None, idem=None):
    """One request to Stripe. `params` is a list of (name, value) pairs. Raises ApiError(502) with Stripe's own message."""
    data = urllib.parse.urlencode(params).encode() if params and method != 'GET' else None
    url = API + path + ('?' + urllib.parse.urlencode(params) if params and method == 'GET' else '')
    headers = {'Authorization': f'Bearer {key}'}
    if data is not None:
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
    if idem:
        headers['Idempotency-Key'] = idem
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return json.load(res)
    except urllib.error.HTTPError as e:
        try:
            message = json.load(e)['error']['message']
        except Exception:
            message = f'The card processor answered with an error ({e.code})'
        raise ApiError(502, message, 'terminal')
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ApiError(502, 'Cannot reach the card processor — check the internet connection', 'terminal')


def readers(key):
    rows = call(key, 'GET', 'terminal/readers', [('limit', 100)]).get('data', [])
    return [{'id': x['id'], 'label': x.get('label') or x.get('serial_number') or x['id'], 'status': x.get('status') or '', 'type': x.get('device_type') or ''} for x in rows]


def start(key, reader, charge_id, cents, order_number):
    """Create the payment and hand it to the reader. Returns the payment intent id."""
    intent = call(key, 'POST', 'payment_intents', [
        ('amount', cents), ('currency', 'cad'), ('capture_method', 'automatic'),
        ('payment_method_types[]', 'card_present'), ('payment_method_types[]', 'interac_present'),
        ('description', f'Order #{order_number}'), ('metadata[charge]', charge_id),
    ], idem=f'pi-{charge_id}')
    try:
        call(key, 'POST', f'terminal/readers/{urllib.parse.quote(reader, safe="")}/process_payment_intent', [('payment_intent', intent['id'])])
    except ApiError:
        cancel_intent(key, intent['id'])
        raise
    return intent['id']


def cancel_intent(key, intent):
    try:
        call(key, 'POST', f'payment_intents/{intent}/cancel')
    except ApiError:
        pass  # already cancelled, or already paid — the caller checks the status next


def check(key, intent, reader):
    """Where a payment stands: ('succeeded', tender) | ('failed', why) | ('cancelled', '') | ('pending', '')."""
    pi = call(key, 'GET', f'payment_intents/{intent}', [('expand[]', 'latest_charge')])
    status = pi.get('status')
    if status == 'succeeded':
        details = ((pi.get('latest_charge') or {}).get('payment_method_details') or {}) if isinstance(pi.get('latest_charge'), dict) else {}
        if 'interac_present' in details:
            return 'succeeded', 'Interac Debit'
        return 'succeeded', BRANDS.get((details.get('card_present') or {}).get('brand') or '', '')
    if status == 'canceled':
        return 'cancelled', ''
    if status in ('requires_payment_method', 'requires_confirmation', 'requires_action') and reader:
        action = call(key, 'GET', f'terminal/readers/{urllib.parse.quote(reader, safe="")}').get('action') or {}
        if action.get('status') == 'failed' and (action.get('process_payment_intent') or {}).get('payment_intent') == intent:
            return 'failed', action.get('failure_message') or 'The card was declined'
        err = pi.get('last_payment_error') or {}
        if err and not action:
            return 'failed', err.get('message') or 'The card was declined'
    return 'pending', ''


def cancel(key, intent, reader):
    """Stop waiting for a card. The reader goes back to idle; a payment that already went through stays paid."""
    if reader:
        try:
            call(key, 'POST', f'terminal/readers/{urllib.parse.quote(reader, safe="")}/cancel_action')
        except ApiError:
            pass
    cancel_intent(key, intent)


def refund(key, intent):
    call(key, 'POST', 'refunds', [('payment_intent', intent)], idem=f'rf-{intent}')


# ==== Square Terminal ==========================================================================
# The same four steps through Square's Terminal API. The credential is an access token from the
# Square developer dashboard; a sandbox token is stored with a "sandbox:" prefix.

def _square(key, method, path, body=None):
    sandbox = key.startswith('sandbox:')
    host = 'connect.squareupsandbox.com' if sandbox else 'connect.squareup.com'
    req = urllib.request.Request(
        f'https://{host}/v2/{path}', method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={'Authorization': f'Bearer {key.removeprefix("sandbox:")}', 'Content-Type': 'application/json'},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return json.load(res)
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e)['errors'][0]
            message = err.get('detail') or err.get('code') or ''
        except Exception:
            message = ''
        raise ApiError(502, message or f'The card processor answered with an error ({e.code})', 'terminal')
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ApiError(502, 'Cannot reach the card processor — check the internet connection', 'terminal')


def square_valid(key):
    token = key.removeprefix('sandbox:') if isinstance(key, str) else ''
    return 20 <= len(token) <= 300 and token.isascii() and not any(c.isspace() for c in token)


def square_readers(key):
    rows = _square(key, 'GET', 'devices/codes?status=PAIRED&product_type=TERMINAL_API').get('device_codes', [])
    return [{'id': x['device_id'], 'label': x.get('name') or x['device_id'], 'status': 'paired', 'type': 'square_terminal'} for x in rows if x.get('device_id')]


def square_start(key, reader, charge_id, cents, order_number):
    checkout = _square(key, 'POST', 'terminals/checkouts', {
        'idempotency_key': charge_id,
        'checkout': {
            'amount_money': {'amount': cents, 'currency': 'CAD'}, 'reference_id': charge_id[:40], 'note': f'Order #{order_number}',
            'device_options': {'device_id': reader, 'skip_receipt_screen': True},
        },
    })['checkout']
    return checkout['id']


def square_check(key, ref, reader):
    checkout = _square(key, 'GET', f'terminals/checkouts/{urllib.parse.quote(ref, safe="")}')['checkout']
    status = checkout.get('status')
    if status == 'COMPLETED':
        payment_id = (checkout.get('payment_ids') or [''])[0]
        brand = ''
        if payment_id:
            card = (_square(key, 'GET', f'payments/{urllib.parse.quote(payment_id, safe="")}').get('payment', {}).get('card_details') or {}).get('card') or {}
            brand = BRANDS.get((card.get('card_brand') or '').lower(), '')
        return 'succeeded', brand, payment_id or ref
    if status == 'CANCELED':
        reason = checkout.get('cancel_reason')
        if reason == 'SELLER_CANCELED':
            return 'cancelled', '', ref
        return 'failed', 'The guest cancelled on the terminal' if reason == 'BUYER_CANCELED' else 'The terminal timed out waiting for a card', ref
    return 'pending', '', ref


def square_cancel(key, ref, reader):
    try:
        _square(key, 'POST', f'terminals/checkouts/{urllib.parse.quote(ref, safe="")}/cancel')
    except ApiError:
        pass  # already finished — the caller checks the status next


def square_refund(key, ref, cents):
    _square(key, 'POST', 'refunds', {'idempotency_key': f'rf-{ref}'[:45], 'payment_id': ref, 'amount_money': {'amount': cents, 'currency': 'CAD'}})


# ==== drivers ==================================================================================
# One entry per processor the server talks to directly. Each offers the same operations, so the
# rest of the code never names a processor:
#   readers(key) → [{id, label, status, type}]
#   start(key, reader, charge_id, cents, order_number) → reference
#   check(key, reference, reader) → (pending | succeeded | failed | cancelled, tender or reason, final reference)
#   cancel(key, reference, reader) · refund(key, final reference, cents)
# A machine with no entry here is attached through the terminal bridge (see connect.py).

class Driver:
    def __init__(self, label, secret, valid, live, readers, start, check, cancel, refund):
        self.label, self.secret, self.valid, self.live = label, secret, valid, live
        self.readers, self.start, self.check, self.cancel, self.refund = readers, start, check, cancel, refund


def _stripe_check(key, ref, reader):
    status, detail = check(key, ref, reader)
    return status, detail, ref


DRIVERS = {
    'stripe': Driver('Stripe', 'stripeKey', valid_key, is_live, readers, start, _stripe_check, cancel, lambda key, ref, cents: refund(key, ref)),
    'square': Driver('Square', 'squareKey', square_valid, lambda k: not k.startswith('sandbox:'), square_readers, square_start, square_check, square_cancel, square_refund),
}
