"""
Everything that connects the restaurant to the outside world:

* delivery apps — orders arrive over the web at /api/hooks/<provider>/<key>
* the public booking page — guests see free times and book without an account
* card terminals — a payment is sent to the reader and added to the cheque once it succeeds
* the cash drawer — opening it without a sale is recorded

The public endpoints (hooks and booking) take no sign-in, so each one is rate limited and
validates everything it is sent.
"""
import hashlib
import hmac
import secrets
import uuid
from datetime import date, datetime, time, timedelta

from django.core.cache import cache
from django.db import transaction

from . import cardterm, state
from .api import ApiError, as_uuid, choice, client_ip, endpoint, number, text, throttle
from .models import PROVIDERS, Channel, Customer, MenuItem, Order, Reservation, Restaurant, Table, TerminalCharge
from .tax import balance_due, calc_totals, round2, tax_code
from .views import FLOOR, apply_payment, audit, bump, floor_reply, lock, open_order, service_reply

# ==== delivery apps ============================================================================

def _provider(provider):
    if provider not in PROVIDERS:
        raise ApiError(404, 'Unknown delivery app')
    return provider


@endpoint('PUT', perm='manageSettings')
def save_channel(request, user, body, provider):
    """Connect a delivery app, change how its orders are handled, or replace its address and signing secret."""
    _provider(provider)
    with transaction.atomic():
        r = lock(user)
        ch = Channel.objects.filter(restaurant_id=r.id, provider=provider).first() or Channel(restaurant_id=r.id, provider=provider, key=secrets.token_urlsafe(24))
        if 'enabled' in body:
            ch.enabled = body['enabled'] is True
        if 'autoAccept' in body:
            ch.auto_accept = body['autoAccept'] is True
        if 'storeId' in body:
            ch.store_id = text(body, 'storeId', 80)
        if 'prepMin' in body:
            ch.prep_min = number(body, 'prepMin', 1, 180, integer=True)
        if 'secret' in body:
            ch.secret = text(body, 'secret', 128)
            if ch.secret and len(ch.secret) < 16:
                raise ApiError(400, 'A signing secret needs at least 16 characters')
        if body.get('newAddress') is True:
            ch.key = secrets.token_urlsafe(24)  # the old address stops working at once
        ch.save()
        audit(r, user, 'channel.update', provider=provider, enabled=ch.enabled)
        return {**state.settings_payload(r, user), 'versions': bump(r, 'settings')}


def _menu_by_name(r):
    return {m.name.strip().lower(): m for m in MenuItem.objects.filter(restaurant_id=r.id)}


def ingest(r, ch, data, test=False):
    """
    Turn an order a delivery app sent into a cheque (the restaurant row is already locked).
    Prices are the app's own — the guest has already paid them there. Items are matched to the
    menu by name so they reach the right kitchen station; anything unknown still prints.
    Returns (order, created): sending the same order twice gives back the first cheque.
    """
    source = PROVIDERS[ch.provider]
    ext_id = text(data, 'id', 80, required=True)
    existing = Order.objects.filter(restaurant_id=r.id, source=source, ext_id=ext_id).first()
    if existing:
        return existing, False
    items = data.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 100 or not all(isinstance(i, dict) for i in items):
        raise ApiError(400, 'An order needs between 1 and 100 items')
    menu = _menu_by_name(r)
    lines = []
    for it in items:
        name = text(it, 'name', 80, required=True)
        mods = it.get('modifiers') or []
        if not isinstance(mods, list) or len(mods) > 20 or not all(isinstance(m, dict) for m in mods):
            raise ApiError(400, 'Invalid modifiers')
        price = number(it, 'price', 0, 100000)
        for m in mods:
            price += number(m, 'price', 0, 100000, default=0)
        found = menu.get(name.lower())
        lines.append({
            'id': uuid.uuid4().hex[:10], 'itemId': str(found.id) if found else '', 'name': name, 'emoji': found.emoji if found else '',
            'unitPrice': round2(price), 'qty': number(it, 'quantity', 1, 99, default=1, integer=True),
            'modifiers': [text(m, 'name', 60, required=True) for m in mods], 'note': text(it, 'note', 200),
            'taxClass': found.tax_class if found else 'food', 'station': found.station if found else 'Grill', 'sent': True,
        })
    customer = data.get('customer') if isinstance(data.get('customer'), dict) else {}
    accepted = ch.auto_accept
    now = state.now_ms()
    ext = {'state': 'accepted' if accepted else 'pending', 'display': text(data, 'displayId', 24), 'note': text(data, 'note', 300), 'prepMin': ch.prep_min}
    if data.get('pickupAt') is not None:
        ext['pickupAt'] = number(data, 'pickupAt', 0, 4102444800000, integer=True)
    if test:
        ext['test'] = True
    r.v_service += 1
    o = Order(
        id=uuid.uuid4(), restaurant_id=r.id, number=r.next_number, type='takeout' if data.get('type') in ('pickup', 'takeout') else 'delivery', source=source,
        table_code=None, guests=1, server=None, customer_name=text(customer, 'name', 80), lines=lines, status='open', kitchen='new' if accepted else 'none',
        created_at=now, sent_at=now if accepted else None, discount=None, payments=[], tip=0, business_day=state.today_of(r), seq=r.v_service, ext_id=ext_id, ext=ext,
    )
    o.net = calc_totals(lines, None, tax_code(r.settings))['net']
    o.save()
    r.next_number += 1
    r.save(update_fields=['v_service', 'next_number'])
    return o, True


def hook_status(o):
    """Where an order stands, in the words the delivery app is told."""
    state_ = (o.ext or {}).get('state')
    if o.status == 'void':
        return 'rejected' if state_ == 'rejected' else 'cancelled'
    if o.status in ('paid', 'refunded'):
        return 'completed' if o.status == 'paid' else 'refunded'
    if state_ == 'pending':
        return 'pending'
    return {'preparing': 'preparing', 'ready': 'ready', 'served': 'ready'}.get(o.kitchen, 'accepted')


def _hook_reply(o, ch):
    return {'id': o.ext_id, 'orderNumber': o.number, 'status': hook_status(o), 'prepMinutes': ch.prep_min}


def _channel_for(request, provider, key):
    """The connection an incoming request belongs to. The key in the address is the credential; a signing secret adds a second check."""
    _provider(provider)
    throttle(f'hook:{key[:64]}', 240, 60)
    ch = Channel.objects.select_related('restaurant').filter(provider=provider, key=key).first()
    if ch is None or not ch.restaurant.is_active:
        throttle(f'hookmiss:{client_ip(request)}', 20, 600)
        raise ApiError(404, 'Unknown address')
    if ch.secret:
        sent = request.headers.get('X-Signature', '').removeprefix('sha256=').strip().lower()
        good = hmac.new(ch.secret.encode(), request.body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sent, good):
            raise ApiError(401, 'Signature does not match', 'signature')
    return ch


@endpoint('POST', auth=False)
def hook_order(request, user, body, provider, key):
    """A delivery app (or the service that relays its orders) sends a new order."""
    ch = _channel_for(request, provider, key)
    if not ch.enabled:
        raise ApiError(409, 'This restaurant is not taking orders from this app right now', 'paused')
    with transaction.atomic():
        r = Restaurant.objects.select_for_update().get(pk=ch.restaurant_id)
        o, _ = ingest(r, ch, body)
        return _hook_reply(o, ch)


@endpoint('GET', auth=False)
def hook_order_status(request, user, body, provider, key, ext_id):
    ch = _channel_for(request, provider, key)
    o = Order.objects.filter(restaurant_id=ch.restaurant_id, source=PROVIDERS[provider], ext_id=ext_id).first()
    if o is None:
        raise ApiError(404, 'Order not found')
    return _hook_reply(o, ch)


@endpoint('POST', auth=False)
def hook_order_cancel(request, user, body, provider, key, ext_id):
    """The guest or the app cancelled. An order that is still open is voided; one already handed over is left alone."""
    ch = _channel_for(request, provider, key)
    with transaction.atomic():
        r = Restaurant.objects.select_for_update().get(pk=ch.restaurant_id)
        o = Order.objects.filter(restaurant_id=r.id, source=PROVIDERS[provider], ext_id=ext_id).first()
        if o is None:
            raise ApiError(404, 'Order not found')
        if o.status == 'open':
            r.v_service += 1
            o.status, o.business_day, o.seq = 'void', state.today_of(r), r.v_service
            o.ext = {**(o.ext or {}), 'state': 'cancelled'}
            o.save()
            r.save(update_fields=['v_service'])
            audit(r, None, 'channel.cancelled', order=str(o.id), number=o.number, source=o.source)
        return _hook_reply(o, ch)


@endpoint('POST', perm='manageSettings')
def test_channel(request, user, body, provider):
    """Send a sample order through the same path a real one takes, so the team can see what happens."""
    _provider(provider)
    with transaction.atomic():
        r = lock(user)
        ch = Channel.objects.filter(restaurant_id=r.id, provider=provider).first()
        if ch is None or not ch.enabled:
            raise ApiError(409, f'Turn {PROVIDERS[provider]} on first')
        menu = list(MenuItem.objects.filter(restaurant_id=r.id, available=True)[:40])
        if not menu:
            raise ApiError(409, 'Add something to the menu first')
        picks = [menu[secrets.randbelow(len(menu))] for _ in range(min(2, len(menu)))]
        code = secrets.token_hex(3).upper()
        o, _ = ingest(r, ch, {
            'id': f'TEST-{code}', 'displayId': code, 'type': 'delivery', 'customer': {'name': 'Test order'}, 'note': 'Sample order — nothing to cook',
            'items': [{'name': m.name, 'quantity': 1, 'price': m.price} for m in picks],
        }, test=True)
        return service_reply(r, o, tables=False)


@endpoint('POST', screens=FLOOR)
def channel_action(request, user, body, oid):
    """Accept or reject an order from a delivery app, or hand it to the courier (which closes it: the app holds the money)."""
    action = choice(body, 'action', ('accept', 'reject', 'complete'))
    with transaction.atomic():
        r = lock(user)
        o = open_order(r, oid)
        if not o.ext_id:
            raise ApiError(409, 'This is not a delivery-app order')
        if o.status != 'open':
            raise ApiError(409, f'Order #{o.number} is no longer open', 'closed')
        was = (o.ext or {}).get('state')
        if action == 'complete':
            if was != 'accepted':
                raise ApiError(409, 'Accept the order first')
            province = o.province or tax_code(r.settings)
            due = balance_due(o.lines, o.discount, o.payments, 0, province)
            o.kitchen = 'served'
            apply_payment(r, o, {'method': o.source, 'amount': max(0, due)}, 0)
        else:
            r.v_service += 1
            o.seq = r.v_service
            if action == 'accept':
                if was != 'pending':
                    raise ApiError(409, 'This order was already answered')
                o.ext = {**o.ext, 'state': 'accepted'}
                o.kitchen, o.sent_at = 'new', state.now_ms()
            else:
                o.ext = {**(o.ext or {}), 'state': 'rejected'}
                o.status, o.business_day = 'void', state.today_of(r)
                audit(r, user, 'channel.reject', order=str(o.id), number=o.number, source=o.source)
            o.save()
            r.save(update_fields=['v_service'])
        return service_reply(r, o, tables=False)


# ==== public booking page ======================================================================

ACTIVE_BOOKING = ('confirmed', 'pending', 'seated')


def _booking_restaurant(code, for_update=False):
    q = Restaurant.objects.select_for_update() if for_update else Restaurant.objects
    r = q.filter(booking_code=code, is_active=True).first()
    if r is None or not state.booking_of(r)['enabled']:
        raise ApiError(404, 'Online booking is not available for this restaurant', 'closed')
    return r


def _free_table(tables, overlapping, party):
    """
    The smallest free table that seats the party while the overlapping bookings are in the room.
    Returns its code, '' when no single table could ever seat a party this large (the host joins
    tables), or None when everything that fits is taken.
    """
    taken = set()
    for res in sorted(overlapping, key=lambda x: -x['party']):
        if res['table_code'] and res['table_code'] not in taken and any(t['code'] == res['table_code'] for t in tables):
            taken.add(res['table_code'])
            continue
        fit = next((t for t in tables if t['code'] not in taken and t['seats'] >= res['party']), None)
        if fit:
            taken.add(fit['code'])
    fit = next((t for t in tables if t['code'] not in taken and t['seats'] >= party), None)
    if fit:
        return fit['code']
    return '' if not tables or party > tables[-1]['seats'] else None


def slots_for(r, b, day, party):
    """Every bookable time on a day, each with whether a party of this size still fits and at which table."""
    hours = b['hours'][(day.weekday() + 1) % 7]
    if hours['closed'] or day.isoformat() in b['closedDates']:
        return []
    zone = state._zone(r.timezone)
    duration = b['durationMin'] * 60000
    midnight = int(datetime.combine(day, time.min, zone).timestamp() * 1000)
    booked = list(Reservation.objects.filter(restaurant_id=r.id, status__in=ACTIVE_BOOKING, time__gt=midnight - duration, time__lt=midnight + 86400000 + duration).values('time', 'party', 'table_code'))
    tables = sorted(Table.objects.filter(restaurant_id=r.id).values('code', 'seats'), key=lambda t: (t['seats'], t['code']))
    capacity = b['maxCovers'] or sum(t['seats'] for t in tables) or 10000
    earliest = state.now_ms() + b['minNoticeMin'] * 60000
    out = []
    minute = hours['open']
    while minute + b['durationMin'] <= hours['close']:
        at = int(datetime.combine(day, time(minute // 60, minute % 60), zone).timestamp() * 1000)
        overlapping = [x for x in booked if abs(x['time'] - at) < duration]
        table = None
        if at >= earliest and sum(x['party'] for x in overlapping) + party <= capacity:
            table = _free_table(tables, overlapping, party)
        out.append({'min': minute, 'at': at, 'free': table is not None, 'table': table})
        minute += b['slotMin']
    return out


def _booking_day(r, b, raw):
    today = state.today_of(r)
    try:
        day = date.fromisoformat(raw) if raw else today
    except (ValueError, TypeError):
        raise ApiError(400, 'Invalid date')
    if not today <= day <= today + timedelta(days=b['maxDaysAhead']):
        raise ApiError(400, f'Bookings are open up to {b["maxDaysAhead"]} days ahead')
    return day


def _public_booking(res, r):
    local = state.local_of_ms(r, res.time)
    return {'id': str(res.id), 'status': res.status, 'name': res.name, 'party': res.party, 'at': res.time, 'date': local.date().isoformat(), 'min': local.hour * 60 + local.minute}


@endpoint('GET', 'POST', auth=False)
def public_booking(request, user, body, code):
    """GET: the restaurant's booking page and the free times on one day. POST: book one of them."""
    ip = client_ip(request)
    throttle(f'bookview:{ip}', 240, 60)
    if request.method == 'GET':
        r = _booking_restaurant(code)
        b = state.booking_of(r)
        today = state.today_of(r)
        try:
            party = max(1, min(b['maxParty'], int(request.GET.get('party', 2))))
        except ValueError:
            party = 2
        day = _booking_day(r, b, request.GET.get('date'))
        return {
            'restaurant': {'name': r.name, 'address': r.settings.get('address', ''), 'phone': r.settings.get('phone', '')},
            'rules': {
                'maxParty': b['maxParty'], 'maxDaysAhead': b['maxDaysAhead'], 'durationMin': b['durationMin'], 'autoConfirm': b['autoConfirm'], 'note': b['note'],
                'closedWeekdays': [i for i, h in enumerate(b['hours']) if h['closed']], 'closedDates': b['closedDates'],
            },
            'today': today.isoformat(), 'date': day.isoformat(), 'party': party,
            'slots': [{'min': s['min'], 'at': s['at'], 'free': s['free']} for s in slots_for(r, b, day, party)],
        }
    throttle(f'book:{ip}', 8, 3600)
    name = text(body, 'name', 80, required=True)
    phone = text(body, 'phone', 30, required=True)
    if sum(c.isdigit() for c in phone) < 7:
        raise ApiError(400, 'Enter a phone number the restaurant can reach you on')
    email = text(body, 'email', 120)
    note = text(body, 'note', 200)
    at = number(body, 'at', 0, 4102444800000, integer=True)
    with transaction.atomic():
        r = _booking_restaurant(code, for_update=True)
        b = state.booking_of(r)
        party = number(body, 'party', 1, b['maxParty'], integer=True)
        day = _booking_day(r, b, state.local_of_ms(r, at).date().isoformat())
        slot = next((s for s in slots_for(r, b, day, party) if s['at'] == at), None)
        if slot is None or not slot['free']:
            raise ApiError(409, 'That time was just taken — please choose another', 'taken')
        res = Reservation.objects.create(
            id=uuid.uuid4(), restaurant_id=r.id, name=name, phone=phone, email=email, party=party, time=at, table_code=slot['table'] or None,
            status='confirmed' if b['autoConfirm'] else 'pending', note=note, channel='Online', created_at=state.now_ms(),
        )
        domains = ['floor']
        if not Customer.objects.filter(restaurant_id=r.id, phone=phone).exists():
            Customer.objects.create(restaurant_id=r.id, name=name, phone=phone, email=email)
            domains.append('guests')
        bump(r, *domains)
        return _public_booking(res, r)


@endpoint('GET', 'POST', auth=False)
def public_booking_one(request, user, body, code, rid):
    """A guest looks at their booking (GET) or cancels it (POST). The long random id in their link is what lets them."""
    throttle(f'bookone:{client_ip(request)}', 60, 60)
    rid = as_uuid(rid, 'booking')
    with transaction.atomic():
        r = _booking_restaurant(code, for_update=request.method == 'POST')
        res = Reservation.objects.filter(pk=rid, restaurant_id=r.id, channel='Online').first()
        if res is None:
            raise ApiError(404, 'Booking not found')
        if request.method == 'POST':
            if res.status not in ('pending', 'confirmed') or res.time < state.now_ms():
                raise ApiError(409, 'This booking can no longer be cancelled here — please call the restaurant')
            res.status = 'cancelled'
            res.save(update_fields=['status'])
            bump(r, 'floor')
        return _public_booking(res, r)


@endpoint('POST', perm='manageSettings')
def new_booking_link(request, user, body):
    """Replace the public booking link. The old one stops working."""
    with transaction.atomic():
        r = lock(user)
        r.booking_code = None
        r.save(update_fields=['booking_code'])
        state.booking_code_of(r)
        audit(r, user, 'booking.new_link')
        return {**state.settings_payload(r, user), 'versions': bump(r, 'settings')}


@endpoint('POST', screens=('reservations', 'tables'))
def set_reservation_table(request, user, body, rid):
    """Give a booking a table, or take it off one."""
    code = body.get('tableId') or None
    with transaction.atomic():
        r = lock(user)
        if code and not Table.objects.filter(restaurant_id=r.id, code=code).exists():
            raise ApiError(400, 'That table no longer exists')
        if not Reservation.objects.filter(pk=as_uuid(rid), restaurant_id=r.id).update(table_code=code):
            raise ApiError(404, 'Reservation not found')
        return floor_reply(r, versions=bump(r, 'floor'))


# ==== card terminal ============================================================================
#
# Three ways a card payment reaches a machine:
#   standalone — nothing is sent; the cashier keys the amount and confirms on the till
#   a driver   — this server talks to the processor's own service (cardterm.DRIVERS): Stripe, Square, Clover
#   bridge     — any other machine: a small adapter on the restaurant's network asks this server
#                for payments to take, drives the machine in its own language and reports back
# Whichever it is, a payment is added to the cheque only once it is reported as approved.

SIMULATED_MS = 3000        # a demo terminal "approves" after this long
BRIDGE_WAIT_MS = 20000     # a payment no adapter picked up in this time is given up
BRIDGE_SEEN_S = 15         # the adapter counts as running if it asked within this many seconds


def _terminal(r):
    """(mode, credential) — the credential is '' for modes that have none or when it is not connected yet."""
    mode = (r.settings.get('terminal') or {}).get('mode', 'standalone')
    driver = cardterm.DRIVERS.get(mode)
    return mode, driver.key_for(r) if driver else ''


@endpoint('PUT', 'DELETE')
def connect_terminal(request, user, body, provider):
    """
    The owner connects or disconnects a card processor. A processor key is checked against the
    processor before it is kept; for the bridge a new private address is made instead.
    """
    if not user.is_owner:
        raise ApiError(403, 'Only the owner can connect the card processor', 'forbidden')
    driver = cardterm.DRIVERS.get(provider)
    if driver is None and provider != 'bridge':
        raise ApiError(404, 'Unknown card processor')
    name = driver.secret if driver else 'bridgeKey'
    key, extra = '', {}
    if request.method == 'PUT':
        if driver is None:
            key = secrets.token_urlsafe(24)
        elif provider == 'clover':
            # the owner signed in at Clover, which sent the browser back with a one-time code
            if not cardterm.clover_ready():
                raise ApiError(409, 'Clover is not set up on this system yet — it needs the Clover app details (CLOVER_APP_ID, CLOVER_APP_SECRET, CLOVER_RAID)', 'terminal')
            code, merchant = text(body, 'code', 200, required=True), text(body, 'merchantId', 40, required=True)
            tokens = cardterm.clover_exchange(code)
            key = f"{merchant}|{tokens['access_token']}"
            driver.readers(key)  # proves the code belongs to this Clover account
            extra = {'cloverAuth': cardterm.clover_auth(merchant, tokens)}
        else:
            key = body.get('key')
            key = ('sandbox:' if provider == 'square' and body.get('sandbox') is True else '') + key.strip() if isinstance(key, str) else ''
            if not driver.valid(key):
                raise ApiError(400, f'Paste the key from your {driver.label} dashboard')
            driver.readers(key)  # refuses a wrong key before anything is saved
    with transaction.atomic():
        r = lock(user)
        held = {**(r.secrets or {})}
        held.pop(name, None)
        if provider == 'clover':
            held.pop('cloverAuth', None)
        if key:
            held[name] = key
            held.update(extra)
        r.secrets = held
        r.save(update_fields=['secrets'])
        audit(r, user, 'terminal.connect', provider=provider, connected=bool(key))
        return {**state.settings_payload(r, user), 'versions': bump(r, 'settings')}


@endpoint('GET', screens=(*FLOOR, 'settings'))
def terminal_readers(request, user, body):
    """Card readers registered with the connected processor, for a till to choose its own."""
    mode, key = _terminal(user.restaurant)
    if mode not in cardterm.DRIVERS:
        return {'readers': []}
    if not key:
        raise ApiError(409, 'The card processor is not connected yet — the owner does this in Settings', 'terminal')
    return {'readers': cardterm.DRIVERS[mode].readers(key)}


@endpoint('POST', 'GET', perm='manageSettings')
def square_pairing(request, user, body, code=''):
    """
    POST: make a code that pairs a Square Terminal with this POS (typed on the terminal within five
    minutes). GET with the code's id: whether the terminal has been paired yet.
    """
    r = user.restaurant
    key = (r.secrets or {}).get('squareKey', '')
    if not key:
        raise ApiError(409, 'Connect the Square account first', 'terminal')
    if request.method == 'GET':
        return {'pairing': cardterm.square_pairing(key, code)}
    throttle(f'squarepair:{r.id}', 20, 600)
    name = text(body, 'name', 60) or 'Till'
    made = cardterm.square_pair(key, name, str(uuid.uuid4()))
    audit(r, user, 'terminal.pair', provider='square', name=name)
    return {'pairing': made}


def _charge_reply(r, c, o=None):
    out = {'charge': {'id': str(c.id), 'status': c.status, 'message': c.message, 'amount': c.amount}}
    if o is not None:
        out.update(service_reply(r, o))
        out['settled'] = o.status == 'paid'
    return out


def _finish(restaurant_id, cid, status, detail='', ref='', late=False):
    """Record what the machine reported. An approval is put on the cheque exactly once, however many times it is reported."""
    with transaction.atomic():
        r = Restaurant.objects.select_for_update().get(pk=restaurant_id)
        c = TerminalCharge.objects.get(pk=cid, restaurant_id=r.id)
        o = Order.objects.filter(pk=c.order_id, restaurant_id=r.id).first()
        if status == 'succeeded' and c.status in ('cancelled', 'failed') and late and o is not None and o.status == 'open':
            # the machine approved the card after the till had stopped waiting: the money was taken, so it goes on the cheque
            c.status = 'pending'
        if c.status == 'pending':
            if status == 'succeeded' and o is not None:
                payment = {'method': detail if detail in CARD_TENDERS else c.method, 'amount': c.amount}
                if c.provider != 'simulated':
                    payment['via'] = c.provider
                if ref or c.intent:
                    payment['ref'] = (ref or c.intent)[:80]
                apply_payment(r, o, payment, c.tip, taken=True)
                audit(r, c.user, 'terminal.paid', order=str(o.id), number=o.number, amount=c.amount, provider=c.provider)
            c.status = status
            c.message = '' if status == 'succeeded' else (detail or '')[:200]
            c.save(update_fields=['status', 'message'])
        return _charge_reply(r, c, o if c.status == 'succeeded' else None)


CARD_TENDERS = ('Interac Debit', 'Visa', 'Mastercard', 'Amex')


def _settle_stale(user, oid):
    """A payment left on the terminal by a till that was closed or reloaded is settled before another is sent."""
    r = user.restaurant
    for stale in TerminalCharge.objects.filter(restaurant_id=r.id, order_id=oid, status='pending'):
        driver = cardterm.DRIVERS.get(stale.provider)
        key = driver.key_for(r) if driver else ''
        if driver and stale.intent and key:
            driver.cancel(key, stale.intent, stale.reader)
            status, detail, ref = driver.check(key, stale.intent, '')
            if status == 'succeeded':
                _finish(r.id, stale.id, status, detail, ref)
                raise ApiError(409, 'An earlier card payment for this cheque went through — check the balance and try again', 'busy')
        _finish(r.id, stale.id, 'cancelled')


@endpoint('POST', screens=FLOOR)
def start_charge(request, user, body, oid):
    """Send a card payment for part or all of a cheque to the payment terminal."""
    amount = round2(number(body, 'amount', 0.5, 1000000))
    tip = round2(number(body, 'tip', 0, 100000, default=0))
    method = choice(body, 'method', CARD_TENDERS)
    reader = text(body, 'reader', 80)
    _settle_stale(user, as_uuid(oid))
    with transaction.atomic():
        r = lock(user)
        mode, key = _terminal(r)
        if mode == 'standalone':
            raise ApiError(409, 'This restaurant keys card payments on the machine by hand', 'terminal')
        if mode == 'bridge' and not (r.secrets or {}).get('bridgeKey'):
            raise ApiError(409, 'The terminal bridge is not set up yet — the owner does this in Settings', 'terminal')
        o = open_order(r, oid)
        if o.status != 'open':
            raise ApiError(409, f'Order #{o.number} is no longer open', 'closed')
        if o.ext_id:
            raise ApiError(409, f'{o.source} collects the payment for this order', 'channel')
        if o.payments:
            tip = o.tip
        if amount > balance_due(o.lines, o.discount, o.payments, tip, o.province or tax_code(r.settings)) + 0.005:
            raise ApiError(409, 'That is more than the balance on this cheque', 'overpaid')
        if TerminalCharge.objects.filter(restaurant_id=r.id, order_id=o.id, status='pending').exists():
            raise ApiError(409, 'A card payment for this cheque is already on the terminal', 'busy')
        c = TerminalCharge.objects.create(restaurant_id=r.id, order_id=o.id, user=user, amount=amount, tip=tip, method=method, provider=mode, reader=reader, created_at=state.now_ms())
        number_ = o.number
    driver = cardterm.DRIVERS.get(mode)
    if driver:
        # talk to the processor outside the transaction, so other tills are not held up while it answers
        try:
            if not key:
                raise ApiError(409, 'The card processor is not connected yet — the owner does this in Settings', 'terminal')
            if not reader:
                raise ApiError(409, 'Choose the card reader for this till in Settings', 'terminal')
            c.intent = driver.start(key, reader, str(c.id), int(round(amount * 100)), number_)
            c.save(update_fields=['intent'])
        except ApiError as e:
            c.status, c.message = 'failed', e.message[:200]
            c.save(update_fields=['status', 'message'])
            raise
    return _charge_reply(user.restaurant, c)


def _charge(user, cid):
    c = TerminalCharge.objects.filter(pk=as_uuid(cid, 'payment'), restaurant_id=user.restaurant_id).first()
    if c is None:
        raise ApiError(404, 'Payment not found')
    return c


@endpoint('GET', screens=FLOOR)
def charge_status(request, user, body, cid):
    """Asked every second by the till while the guest is at the terminal."""
    c = _charge(user, cid)
    r = user.restaurant
    if c.status != 'pending':
        return _finish(r.id, c.id, c.status, c.message)
    waited = state.now_ms() - c.created_at
    if c.provider == 'simulated':
        return _finish(r.id, c.id, 'succeeded') if waited >= SIMULATED_MS else _charge_reply(r, c)
    if c.provider == 'bridge':
        # the adapter reports the result itself; all the till can tell is that nothing picked the payment up
        if c.claimed_at is None and waited >= BRIDGE_WAIT_MS:
            return _finish(r.id, c.id, 'failed', 'The terminal bridge is not answering — check that it is running')
        return _charge_reply(r, c)
    driver = cardterm.DRIVERS.get(c.provider)
    key = driver.key_for(r) if driver else ''
    if not key or not c.intent:
        return _finish(r.id, c.id, 'failed', 'The card processor is not connected')
    if driver.pay:
        return _long_payment(r, c, driver, key, waited)
    status, detail, ref = driver.check(key, c.intent, c.reader)
    return _charge_reply(r, c) if status == 'pending' else _finish(r.id, c.id, status, detail, ref)


LONG_LOOKUP_MS = 170000     # a long payment request that has not reported by now is looked up instead
LONG_GIVE_UP_MS = 600000    # ...and if the machine cannot be asked for this long, the till stops waiting


def _long_payment(r, c, driver, key, waited):
    """
    A processor that answers only when the guest has finished (Clover). The first time the till
    asks, this request itself carries the payment to the machine and waits there; any other
    request meanwhile is told "still waiting". If the long request is lost, the payment is looked
    up at the processor rather than guessed at.
    """
    cents = int(round(c.amount * 100))
    if TerminalCharge.objects.filter(pk=c.id, status='pending', claimed_at__isnull=True).update(claimed_at=state.now_ms()):
        status, detail, ref, taken = driver.pay(key, c.intent, cents)
    elif waited >= LONG_LOOKUP_MS and state.now_ms() - (c.claimed_at or c.created_at) >= LONG_LOOKUP_MS:
        status, detail, ref, taken = cardterm.clover_lookup(key, c.intent)
        if status == 'pending' and waited >= LONG_GIVE_UP_MS:
            return _finish(r.id, c.id, 'failed', 'Could not confirm this payment with the card machine — check on the machine whether it went through before charging again')
    else:
        return _charge_reply(r, c)
    if status == 'pending':
        return _charge_reply(r, c)
    if status == 'succeeded' and 0 < taken < cents:
        # the card covered only part of the amount (a prepaid card, say): what was really taken goes on the cheque
        TerminalCharge.objects.filter(pk=c.id).update(amount=round2(taken / 100))
    return _finish(r.id, c.id, status, detail, ref, late=True)


@endpoint('POST', screens=FLOOR)
def cancel_charge(request, user, body, cid):
    """Stop waiting for the card. If the payment went through in the meantime it is kept, not lost."""
    c = _charge(user, cid)
    r = user.restaurant
    if c.status != 'pending':
        return _finish(r.id, c.id, c.status, c.message)
    if c.provider == 'bridge':
        # once the adapter has the payment only it knows whether the card was charged: ask it to stop and keep waiting
        if TerminalCharge.objects.filter(pk=c.id, status='pending', claimed_at__isnull=False).update(cancel_requested=True):
            return _charge_reply(r, c)
        return _finish(r.id, c.id, 'cancelled')
    driver = cardterm.DRIVERS.get(c.provider)
    key = driver.key_for(r) if driver else ''
    if driver and driver.pay and key and c.intent:
        # not yet sent to the machine: nothing to undo. Once it is there, only the machine knows whether
        # the card was charged — it is told to stop, and the long request reports how it really ended
        if TerminalCharge.objects.filter(pk=c.id, status='pending', claimed_at__isnull=True).update(status='cancelled'):
            c.refresh_from_db()
            return _charge_reply(r, c)
        TerminalCharge.objects.filter(pk=c.id, status='pending').update(cancel_requested=True)
        driver.cancel(key, c.intent, c.reader)
        c.refresh_from_db()
        return _charge_reply(r, c)
    if key and c.intent:
        driver.cancel(key, c.intent, c.reader)
        status, detail, ref = driver.check(key, c.intent, '')
        if status == 'succeeded':
            return _finish(r.id, c.id, status, detail, ref)
    return _finish(r.id, c.id, 'cancelled')


# ---- terminal bridge: the adapter's side ------------------------------------------------------

def _bridge_restaurant(request, key):
    throttle(f'bridge:{key[:64]}', 600, 60)
    r = Restaurant.objects.filter(secrets__bridgeKey=key, is_active=True).first() if len(key) >= 20 else None
    if r is None:
        throttle(f'bridgemiss:{client_ip(request)}', 20, 600)
        raise ApiError(404, 'Unknown address')
    cache.set(f'bridge:{r.id}', 1, BRIDGE_SEEN_S)
    return r


@endpoint('GET', auth=False)
def bridge_next(request, user, body, key):
    """
    The adapter asks (about once a second) what to do. The answer is the next payment to take,
    payments the till asked to stop, or nothing. `?terminal=` limits it to payments meant for
    one machine, for restaurants that run an adapter per till.
    """
    r = _bridge_restaurant(request, key)
    terminal = request.GET.get('terminal', '')
    out = {'cancel': [str(i) for i in TerminalCharge.objects.filter(restaurant_id=r.id, provider='bridge', status='pending', cancel_requested=True).values_list('id', flat=True)]}
    with transaction.atomic():
        q = TerminalCharge.objects.select_for_update().filter(restaurant_id=r.id, provider='bridge', status='pending', claimed_at__isnull=True, cancel_requested=False)
        if terminal:
            q = q.filter(reader__in=('', terminal))
        c = q.order_by('created_at').first()
        if c is not None:
            c.claimed_at = state.now_ms()
            c.save(update_fields=['claimed_at'])
            number_ = Order.objects.filter(pk=c.order_id).values_list('number', flat=True).first()
            out['charge'] = {'id': str(c.id), 'amount': int(round(c.amount * 100)), 'currency': 'CAD', 'orderNumber': number_, 'terminal': c.reader, 'tender': c.method}
    return out if out['cancel'] or 'charge' in out else None


@endpoint('POST', auth=False)
def bridge_result(request, user, body, key, cid):
    """The adapter reports how a payment ended: approved, declined or cancelled."""
    r = _bridge_restaurant(request, key)
    status = choice(body, 'status', ('approved', 'declined', 'cancelled'))
    c = TerminalCharge.objects.filter(pk=as_uuid(cid, 'payment'), restaurant_id=r.id, provider='bridge').first()
    if c is None:
        raise ApiError(404, 'Payment not found')
    brand = cardterm.BRANDS.get(text(body, 'brand', 30).lower().replace(' ', '_'), '')
    if status == 'approved':
        return _finish(r.id, c.id, 'succeeded', brand, text(body, 'reference', 80))['charge']
    return _finish(r.id, c.id, 'failed' if status == 'declined' else 'cancelled', text(body, 'message', 200) or ('The card was declined' if status == 'declined' else ''))['charge']


# ==== cash drawer ==============================================================================

@endpoint('POST', perm='openDrawer')
def drawer_opened(request, user, body):
    """The drawer itself is opened by the till it is plugged into; opening it without a sale is written down here."""
    audit(user.restaurant, user, 'drawer.open', reason=text(body, 'reason', 80) or 'No sale')
    return {'ok': True}
