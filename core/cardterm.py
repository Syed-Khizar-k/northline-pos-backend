"""
Card terminals the server talks to directly (Stripe Terminal, Square Terminal, Clover). For Stripe
("server-driven" integration) the till asks this server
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

SQUARE_VERSION = '2026-12-16'
# Square's test system has no real terminals: these fixed ids each act out one ending
SQUARE_TEST_DEVICES = [
    ('9fa747a2-25ff-48ee-b078-04381f7c828f', 'Test terminal: card approved (up to $25)'),
    ('388b5a08-a77c-48ef-ad2a-4a790e6f2789', 'Test terminal: Interac approved'),
    ('841100b9-ee60-4537-9bcf-e30b2ba5e215', 'Test terminal: guest cancels'),
    ('0a956d49-619a-4530-8e5e-8eac603ffc5e', 'Test terminal: times out'),
]


def _square(key, method, path, body=None):
    sandbox = key.startswith('sandbox:')
    host = 'connect.squareupsandbox.com' if sandbox else 'connect.squareup.com'
    req = urllib.request.Request(
        f'https://{host}/v2/{path}', method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={'Authorization': f'Bearer {key.removeprefix("sandbox:")}', 'Content-Type': 'application/json', 'Square-Version': SQUARE_VERSION},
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
    if key.startswith('sandbox:'):
        _square(key, 'GET', 'locations')  # refuses a wrong token
        return [{'id': i, 'label': label, 'status': 'test', 'type': 'square_terminal'} for i, label in SQUARE_TEST_DEVICES]
    rows = _square(key, 'GET', 'devices/codes?status=PAIRED&product_type=TERMINAL_API').get('device_codes', [])
    seen, out = set(), []
    for x in rows:
        # a terminal paired more than once is listed once, under its newest name
        if x.get('device_id') and x['device_id'] not in seen:
            seen.add(x['device_id'])
            out.append({'id': x['device_id'], 'label': x.get('name') or x['device_id'], 'status': 'paired', 'type': 'square_terminal'})
    return out


def square_pair(key, name, idem):
    """
    Ask Square for a code that signs a Square Terminal in for use by this POS. Only a code made
    this way works: one from the Square dashboard does not. It is typed on the terminal's sign-in
    screen within five minutes.
    """
    if key.startswith('sandbox:'):
        raise ApiError(409, "Square's test system has no real terminals to pair — press Find readers to use its test terminals", 'terminal')
    places = [x for x in _square(key, 'GET', 'locations').get('locations', []) if x.get('status') == 'ACTIVE']
    if not places:
        raise ApiError(409, 'This Square account has no active location', 'terminal')
    place = next((x for x in places if x.get('currency') == 'CAD'), places[0])
    code = _square(key, 'POST', 'devices/codes', {'idempotency_key': idem, 'device_code': {'name': name, 'product_type': 'TERMINAL_API', 'location_id': place['id']}}).get('device_code') or {}
    if not code.get('id') or not code.get('code'):
        raise ApiError(502, 'Square did not return a pairing code — try again', 'terminal')
    return {'id': code['id'], 'code': code['code'], 'pairBy': code.get('pair_by') or '', 'location': place.get('name') or ''}


def square_pairing(key, code_id):
    """Whether the code has been typed on a terminal yet → waiting | paired (with the terminal's id) | expired."""
    try:
        code = _square(key, 'GET', f'devices/codes/{urllib.parse.quote(code_id, safe="")}').get('device_code') or {}
    except ApiError:
        return {'status': 'expired'}  # Square no longer returns a code that ran out
    if code.get('status') == 'PAIRED' and code.get('device_id'):
        return {'status': 'paired', 'reader': code['device_id'], 'label': code.get('name') or code['device_id']}
    return {'status': 'waiting' if code.get('status') == 'UNPAIRED' else 'expired'}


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
        # the terminal's id is kept with the payment: an Interac refund has to be sent to a terminal
        device = (checkout.get('device_options') or {}).get('device_id') or reader
        return 'succeeded', brand, f'{payment_id}@{device}' if payment_id and device else payment_id or ref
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


SQUARE_REFUND_WAIT_S = 90


def square_refund(key, ref, cents):
    """
    Credit cards are refunded straight away. Interac needs the card again: the refund is sent to the
    terminal the payment was taken on, and this waits while the guest inserts or taps it.
    """
    import time
    payment_id, _, device = ref.partition('@')
    money = {'amount': cents, 'currency': 'CAD'}
    details = (_square(key, 'GET', f'payments/{urllib.parse.quote(payment_id, safe="")}').get('payment') or {}).get('card_details') or {}
    if not (details.get('refund_requires_card_presence') or (details.get('card') or {}).get('card_brand') == 'INTERAC'):
        _square(key, 'POST', 'refunds', {'idempotency_key': f'rf-{payment_id}'[:45], 'payment_id': payment_id, 'amount_money': money})
        return
    if not device:
        raise ApiError(409, 'An Interac refund needs the card: refund this payment on the Square Terminal', 'terminal')
    refund = _square(key, 'POST', 'terminals/refunds', {
        'idempotency_key': f'trf-{payment_id}'[:45],
        'refund': {'payment_id': payment_id, 'amount_money': money, 'reason': 'Refund from the point of sale', 'device_id': device},
    }).get('refund') or {}
    path = f"terminals/refunds/{urllib.parse.quote(refund.get('id', ''), safe='')}"
    until = time.monotonic() + SQUARE_REFUND_WAIT_S
    while refund.get('status') in ('PENDING', 'IN_PROGRESS', 'CANCEL_REQUESTED') and time.monotonic() < until:
        time.sleep(SQUARE_REFUND_POLL_S)
        refund = _square(key, 'GET', path).get('refund') or {}
    if refund.get('status') == 'COMPLETED':
        return
    if refund.get('status') == 'PENDING':
        try:
            _square(key, 'POST', path + '/cancel')
        except ApiError:
            pass
    raise ApiError(502, 'The Interac refund was not completed on the Square Terminal — the guest inserts or taps the same card when the terminal asks. Nothing was refunded.', 'terminal')


SQUARE_REFUND_POLL_S = 2


# ==== Clover ===================================================================================
# Clover machines (Flex, Mini, Compact) through Clover's own "REST Pay Display" cloud service: this
# server asks Clover's cloud, Clover passes the payment to the machine over the internet. No cable
# and no other company in between. The machine must be running Clover's "Cloud Pay Display" app.
#
# One Clover developer app serves every restaurant on this system (CLOVER_APP_ID, CLOVER_APP_SECRET
# and CLOVER_RAID in the environment). Each restaurant signs in to Clover once; what is kept for it:
#   secrets['cloverKey']  = "<merchant id>|<access token>"
#   secrets['cloverAuth'] = {merchant, refresh, accessExp, refreshExp}   (times in seconds)
# Unlike Stripe and Square, Clover answers a payment request only when the guest has finished at
# the machine, so the payment is one long request (clover_pay) instead of start-then-ask.

CLOVER_BRANDS = {'VISA': 'Visa', 'MC': 'Mastercard', 'AMEX': 'Amex', 'INTERAC': 'Interac Debit'}
CLOVER_PAY_WAIT_S = 150    # Clover gives up on its own after about 135 seconds


def clover_config():
    from django.conf import settings
    return settings.CLOVER


def clover_ready():
    c = clover_config()
    return bool(c['app_id'] and c['secret'] and c['raid'])


def _clover_hosts():
    sandbox = clover_config()['sandbox']
    return ('https://apisandbox.dev.clover.com', 'https://sandbox.dev.clover.com') if sandbox else ('https://api.clover.com', 'https://www.clover.com')


def clover_authorize_url():
    return _clover_hosts()[1] + '/oauth/v2/authorize'


def _clover_http(method, path, body=None, token='', serial='', idem=None, timeout=25):
    """
    One request to Clover → (status, data). Clover's error answers are returned, not raised, because
    after a payment request several of them mean "look the payment up", not "it failed". Status 0
    means no answer was received at all.
    """
    headers = {'Accept': 'application/json', 'User-Agent': 'NorthlinePOS/1.0 (restaurant point of sale)'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    if path.startswith('/connect/'):
        headers['X-Clover-Device-Id'] = serial
        headers['X-POS-Id'] = clover_config()['raid']
    if idem:
        headers['Idempotency-Key'] = idem
    data = None
    if method != 'GET':
        data = json.dumps(body or {}).encode()
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(_clover_hosts()[0] + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw, status = res.read(), res.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, {}
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, (dict, list)) else {}


def _clover_said(data, fallback):
    message = data.get('message') if isinstance(data, dict) else None
    return message[:180] if isinstance(message, str) and message else fallback


def _clover_split(key):
    merchant, _, token = (key or '').partition('|')
    return merchant, token


def _seconds(v):
    """Clover's expiry times, in seconds whichever unit they arrive in. 0 when there is none."""
    try:
        v = int(v)
    except (TypeError, ValueError):
        return 0
    return v // 1000 if v > 10 ** 11 else v


def clover_exchange(code):
    """The code Clover hands back after the owner signs in → that restaurant's tokens."""
    c = clover_config()
    status, data = _clover_http('POST', '/oauth/v2/token', {'client_id': c['app_id'], 'client_secret': c['secret'], 'code': code})
    if status != 200 or not isinstance(data, dict) or not data.get('access_token'):
        raise ApiError(400, _clover_said(data, 'Clover did not accept the sign-in — start the connection again'), 'terminal')
    return data


def clover_auth(merchant, tokens):
    return {'merchant': merchant, 'refresh': tokens.get('refresh_token') or '', 'accessExp': _seconds(tokens.get('access_token_expiration')), 'refreshExp': _seconds(tokens.get('refresh_token_expiration'))}


def clover_fresh_key(r):
    """
    The restaurant's Clover key, renewed first when it is about to run out. Clover's renewal token
    works once only, so the renewal happens with the restaurant's row locked: two tills never both
    spend it.
    """
    import time

    from django.db import transaction

    from .models import Restaurant
    held = r.secrets or {}
    key, auth = held.get('cloverKey', ''), held.get('cloverAuth') or {}
    if not key or not auth.get('refresh') or not auth.get('accessExp') or auth['accessExp'] - time.time() > 300:
        return key
    with transaction.atomic():
        fresh = Restaurant.objects.select_for_update().get(pk=r.id)
        held = fresh.secrets or {}
        key, auth = held.get('cloverKey', ''), held.get('cloverAuth') or {}
        if key and auth.get('refresh') and auth.get('accessExp') and auth['accessExp'] - time.time() <= 300:
            status, data = _clover_http('POST', '/oauth/v2/refresh', {'client_id': clover_config()['app_id'], 'refresh_token': auth['refresh']})
            if status == 200 and isinstance(data, dict) and data.get('access_token'):
                key = f"{auth.get('merchant') or _clover_split(key)[0]}|{data['access_token']}"
                fresh.secrets = {**held, 'cloverKey': key, 'cloverAuth': clover_auth(auth.get('merchant') or _clover_split(key)[0], {**data, 'refresh_token': data.get('refresh_token') or auth['refresh']})}
                fresh.save(update_fields=['secrets'])
        r.secrets = fresh.secrets
    return key


def clover_readers(key):
    merchant, token = _clover_split(key)
    status, data = _clover_http('GET', f'/v3/merchants/{urllib.parse.quote(merchant, safe="")}/devices', token=token)
    if status in (401, 403):
        raise ApiError(409, 'Clover no longer accepts this connection — disconnect and connect Clover again', 'terminal')
    if status != 200:
        raise ApiError(502, _clover_said(data, 'Cannot reach Clover — check the internet connection'), 'terminal')
    rows = data.get('elements', []) if isinstance(data, dict) else data
    out = []
    for x in rows if isinstance(rows, list) else []:
        serial = x.get('serial') if isinstance(x, dict) else None
        if serial:
            model = x.get('productName') or x.get('model') or 'Clover'
            out.append({'id': serial, 'label': f'{model} · {serial}', 'status': '', 'type': 'clover'})
    return out


def clover_start(key, reader, charge_id, cents, order_number):
    """Check the machine is listening before the till starts waiting. Returns "<serial>:<our payment id>"."""
    status, data = _clover_http('POST', '/connect/v1/device/ping', token=_clover_split(key)[1], serial=reader, timeout=25)
    if status in (401, 403):
        raise ApiError(409, 'Clover no longer accepts this connection — the owner connects Clover again in Settings', 'terminal')
    if status != 200 or not (isinstance(data, dict) and data.get('connected')):
        raise ApiError(409, 'The Clover machine is not answering — open the "Cloud Pay Display" app on it and check its internet connection', 'terminal')
    return f'{reader}:{charge_id.replace("-", "")[:32]}'


def _clover_outcome(status, data, serial):
    """What an answer about a payment means → (pending | succeeded | failed | cancelled, tender or reason, reference, cents)."""
    payment = data.get('payment') if isinstance(data, dict) else None
    if status == 200 and isinstance(payment, dict):
        result = payment.get('result')
        if result == 'SUCCESS':
            card = (payment.get('cardTransaction') or {}).get('cardType') or ''
            return 'succeeded', CLOVER_BRANDS.get(card, ''), f"{serial}:{payment.get('id', '')}", int(payment.get('amount') or 0)
        if result in ('INITIATED', 'AUTH', 'AUTH_COMPLETED', 'VOIDING'):
            return 'pending', '', '', 0
        if payment.get('voidReason') in ('USER_CANCEL', 'USER_CUSTOMER_CANCEL'):
            return 'cancelled', '', '', 0
        return 'failed', 'The card was declined', '', 0
    said = _clover_said(data, '')
    if status == 209 or 'cancel' in said.lower():
        return 'cancelled', '', '', 0
    if status in (401, 403):
        return 'failed', 'Clover no longer accepts this connection — the owner connects Clover again in Settings', '', 0
    if status == 503:
        return 'failed', 'The Clover machine is busy with something else — finish or cancel it on the machine and try again', '', 0
    if status in (0, 500, 502, 504):
        # no clear answer: the card may or may not have been charged, so the payment is looked up before anything is decided
        return 'pending', '', '', 0
    return 'failed', said or 'The Clover machine could not take the payment', '', 0


def clover_pay(key, ref, cents):
    """Send the sale to the machine and wait for the guest. This is the long request."""
    serial, _, ext = ref.partition(':')
    status, data = _clover_http('POST', '/connect/v1/payments', {'amount': cents, 'externalPaymentId': ext, 'final': True}, token=_clover_split(key)[1], serial=serial, idem=ext, timeout=CLOVER_PAY_WAIT_S)
    return _clover_outcome(status, data, serial)


def clover_lookup(key, ref):
    """Ask Clover what became of a payment, by the id this system gave it."""
    serial, _, ext = ref.partition(':')
    status, data = _clover_http('GET', f'/connect/v1/payments/external/{urllib.parse.quote(ext, safe="")}', token=_clover_split(key)[1], serial=serial, timeout=25)
    if status in (400, 404):
        return 'failed', 'The payment was not completed on the Clover machine', '', 0
    return _clover_outcome(status, data, serial)


def clover_check(key, ref, reader):
    status, detail, final, _ = clover_lookup(key, ref)
    return status, detail, final or ref


def clover_cancel(key, ref, reader):
    serial = ref.partition(':')[0] or reader
    _clover_http('POST', '/connect/v1/device/cancel', token=_clover_split(key)[1], serial=serial, timeout=20)


def clover_refund(key, ref, cents):
    serial, _, payment = ref.partition(':')
    if not payment:
        raise ApiError(409, 'This payment has no Clover reference — refund it on the machine', 'terminal')
    status, data = _clover_http('POST', f'/connect/v1/payments/{urllib.parse.quote(payment, safe="")}/refunds', {'amount': cents}, token=_clover_split(key)[1], serial=serial, idem=f'rf{payment}{cents}'[:40], timeout=90)
    if status == 200 and isinstance(data, dict) and data.get('refund'):
        return
    if status == 0:
        raise ApiError(502, 'Clover did not answer — check on the machine whether the refund went through before trying again', 'terminal')
    raise ApiError(502, _clover_said(data, 'Clover refused the refund. For Interac, the guest inserts the card in the machine when it asks.'), 'terminal')


# ==== drivers ==================================================================================
# One entry per processor the server talks to directly. Each offers the same operations, so the
# rest of the code never names a processor:
#   readers(key) → [{id, label, status, type}]
#   start(key, reader, charge_id, cents, order_number) → reference
#   check(key, reference, reader) → (pending | succeeded | failed | cancelled, tender or reason, final reference)
#   cancel(key, reference, reader) · refund(key, final reference, cents)
# A machine with no entry here is attached through the terminal bridge (see connect.py).

class Driver:
    def __init__(self, label, secret, valid, live, readers, start, check, cancel, refund, pay=None, fresh=None):
        self.label, self.secret, self.valid, self.live = label, secret, valid, live
        self.readers, self.start, self.check, self.cancel, self.refund = readers, start, check, cancel, refund
        # pay(key, reference, cents): set for a processor that answers only when the guest has finished (one long request)
        # fresh(restaurant): set for a processor whose key runs out and is renewed
        self.pay, self.fresh = pay, fresh

    def key_for(self, r):
        """The restaurant's credential for this processor, renewed first if it needs to be. '' when not connected."""
        return self.fresh(r) if self.fresh else (r.secrets or {}).get(self.secret, '')


def _stripe_check(key, ref, reader):
    status, detail = check(key, ref, reader)
    return status, detail, ref


DRIVERS = {
    'stripe': Driver('Stripe', 'stripeKey', valid_key, is_live, readers, start, _stripe_check, cancel, lambda key, ref, cents: refund(key, ref)),
    'square': Driver('Square', 'squareKey', square_valid, lambda k: not k.startswith('sandbox:'), square_readers, square_start, square_check, square_cancel, square_refund),
    'clover': Driver('Clover', 'cloverKey', lambda k: isinstance(k, str) and '|' in k, lambda k: not clover_config()['sandbox'], clover_readers, clover_start, clover_check, clover_cancel, clover_refund, pay=clover_pay, fresh=clover_fresh_key),
}
