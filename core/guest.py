"""
Guests ordering on their own phones.

* A table's printed QR code opens /t/<key>. The key never changes, so the print is made once.
  A photo of it is not enough to order:
    - today's code: four digits that change by themselves every midnight; staff tell the guest
    - location: the phone must be at the restaurant (optional)
    - a pass: what the phone holds after passing those checks. It runs out after a few hours and
      dies the moment the table is cleared, so the party that left cannot order to the next one
    - acceptance: unless the restaurant turns it off, someone accepts each order before it is cooked
* The menu link (/m/<code>) shows the menu to anyone and takes takeout orders only — never dine-in.

What a guest sends is a request (WebOrder). Accepting it makes a cheque, or adds to the one the
table already has. Prices always come from the menu, never from the phone.
"""
import hashlib
import hmac
import math
import uuid
from datetime import date

from django.db import transaction

from . import state
from .api import ApiError, as_uuid, choice, client_ip, endpoint, number, text, throttle
from django.http import HttpResponse

from .models import MenuItem, MenuPhoto, Order, Restaurant, Table, WebOrder, new_qr_key
from .tax import calc_totals, tax_code
from .views import FLOOR, audit, bump, lock, price_of, row

MAX_WAITING_PER_TABLE = 4
MAX_WAITING_TAKEOUT = 40


# ---- what a guest sees -------------------------------------------------------------------------

def _menu(r):
    items = MenuItem.objects.filter(restaurant_id=r.id).values('id', 'name', 'category', 'price', 'emoji', 'tax_class', 'description', 'modifier_groups', 'allergens', 'dietary', 'available', 'popular', 'photo')
    return {
        'restaurant': {'name': r.name, 'address': r.settings.get('address', ''), 'phone': r.settings.get('phone', ''), 'province': tax_code(r.settings)},
        'menu': [
            {
                'id': str(m['id']), 'name': m['name'], 'category': m['category'], 'price': m['price'], 'emoji': m['emoji'], 'photo': m['photo'] or None, 'taxClass': m['tax_class'], 'description': m['description'],
                'modifierGroups': m['modifier_groups'], 'allergens': m['allergens'], 'dietary': m['dietary'], 'available': m['available'], 'popular': m['popular'],
            }
            for m in items
        ],
        'groups': state.groups_of(r), 'categories': state.categories_of(r),
    }


def _public(w):
    """Where a guest's request stands — all they are ever told."""
    out = {
        'id': str(w.id), 'kind': w.kind, 'status': w.status, 'table': w.table_code or None, 'createdAt': w.created_at, 'reason': w.reason,
        'items': sum(line['qty'] for line in w.lines), 'lines': [{'name': line['name'], 'qty': line['qty'], 'modifiers': line['modifiers']} for line in w.lines],
    }
    if w.status == 'pending' and w.created_at < state.now_ms() - state.WEB_ORDER_WAIT_MS:
        out['status'] = 'expired'
    if w.order_id:
        o = Order.objects.filter(pk=w.order_id).values('number', 'kitchen', 'status').first()
        if o:
            out.update(number=o['number'], kitchen=o['kitchen'], closed=o['status'] != 'open')
    return out


def priced_lines(r, raw_lines, note=''):
    """The guest's basket as cheque lines, priced from the menu. Anything off the menu or 86'd is refused."""
    if not isinstance(raw_lines, list) or not 1 <= len(raw_lines) <= 40 or not all(isinstance(x, dict) for x in raw_lines):
        raise ApiError(400, 'Add something to your order first')
    wanted = set()
    for raw in raw_lines:
        wanted.add(as_uuid(raw.get('itemId'), 'item'))
    items = {str(m.id): m for m in MenuItem.objects.filter(restaurant_id=r.id, id__in=wanted)}
    groups = state.groups_of(r)
    lines = []
    for raw in raw_lines:
        item = items.get(str(raw.get('itemId')))
        if item is None:
            raise ApiError(409, 'Something in your order is no longer on the menu', 'unavailable')
        if not item.available:
            raise ApiError(409, f'{item.name} is not available right now', 'unavailable')
        mods = raw.get('modifiers') or []
        if not isinstance(mods, list) or len(mods) > 20 or not all(isinstance(m, str) and len(m) <= 60 for m in mods):
            raise ApiError(400, 'Invalid options')
        for g in groups:
            if g['id'] in item.modifier_groups and g['required'] and not any(o['name'] in mods for o in g['options']):
                raise ApiError(400, f'Choose {g["name"].lower()} for {item.name}')
        price, mods = price_of(item, mods, groups)
        lines.append({
            'id': uuid.uuid4().hex[:10], 'itemId': str(item.id), 'name': item.name, 'emoji': item.emoji, 'unitPrice': price, 'qty': number(raw, 'qty', 1, 20, integer=True),
            'modifiers': mods, 'note': text(raw, 'note', 120), 'taxClass': item.tax_class, 'station': item.station, 'sent': True,
        })
    if note:
        first = lines[0]
        first['note'] = f'{first["note"]} · {note}'[:200] if first['note'] else note[:200]
    return lines


# ---- the pass a phone holds after it is let in -------------------------------------------------

def _sign(r, t, exp):
    msg = f'pass|{t.id}|{t.qr_key}|{t.qr_epoch}|{exp}'
    return hmac.new(state.qr_secret(r).encode(), msg.encode(), hashlib.sha256).hexdigest()[:40]


def make_pass(r, t, exp):
    return f'{exp}.{_sign(r, t, exp)}'


def pass_ok(r, t, raw):
    exp, _, sig = (raw or '').partition('.')
    if not exp.isdigit() or len(exp) > 15 or int(exp) < state.now_ms():
        return False
    return hmac.compare_digest(sig, _sign(r, t, int(exp)))


def metres_between(lat1, lng1, lat2, lng2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return 6371000 * 2 * math.asin(min(1, math.sqrt(a)))


def _table(request, key, for_update=False):
    """The table a printed code belongs to, with its restaurant (locked when something is about to change)."""
    ip = client_ip(request)
    t = Table.objects.filter(qr_key=key).first() if key and len(key) <= 24 else None
    r = Restaurant.objects.filter(pk=t.restaurant_id, is_active=True).first() if t else None
    if r is None:
        throttle(f'qrmiss:{ip}', 30, 600)
        raise ApiError(404, 'This code is not in use — ask your server for help', 'unknown')
    if for_update:
        r = Restaurant.objects.select_for_update().get(pk=r.id)
        t = Table.objects.filter(pk=t.id, qr_key=key).first()
        if t is None:
            raise ApiError(404, 'This code is not in use — ask your server for help', 'unknown')
    return r, t


# ---- public: a table's QR code -----------------------------------------------------------------

@endpoint('GET', auth=False)
def table_page(request, user, body, key):
    """What the phone shows after scanning: the menu, and whether this phone may order yet."""
    throttle(f'qrview:{client_ip(request)}', 600, 60)
    r, t = _table(request, key)
    o = state.ordering_of(r)
    return {
        **_menu(r), 'table': t.code, 'ordering': o['qr'], 'autoAccept': o['autoAccept'],
        'needs': {'code': o['requireCode'], 'location': o['requireLocation'] and o['lat'] is not None},
        'unlocked': o['qr'] and pass_ok(r, t, request.GET.get('pass')),
    }


@endpoint('POST', auth=False)
def table_unlock(request, user, body, key):
    """Let this phone order to the table: today's code and, where the restaurant asks for it, being on the premises."""
    r, t = _table(request, key)
    o = state.ordering_of(r)
    if not o['qr']:
        raise ApiError(409, 'Ordering from the table is switched off — please order with your server', 'closed')
    # four digits are only safe while guesses are scarce: a table gets a handful of tries, then waits
    throttle(f'qrtry:{t.id}', 15, 600)
    throttle(f'qrtryip:{client_ip(request)}', 60, 600)
    if o['requireCode'] and not hmac.compare_digest(text(body, 'code', 8).encode(), state.table_code_of(r).encode()):
        raise ApiError(403, "That is not today's code — ask your server for it", 'code')
    if o['requireLocation'] and o['lat'] is not None:
        if body.get('lat') is None or body.get('lng') is None:
            raise ApiError(403, 'Allow this page to use your location, so we know you are at the restaurant', 'location')
        away = metres_between(o['lat'], o['lng'], number(body, 'lat', -90, 90), number(body, 'lng', -180, 180))
        # a phone indoors is often unsure of its position by a street's width
        if away - min(number(body, 'accuracy', 0, 1000000, default=0), 150) > o['radiusM']:
            raise ApiError(403, 'Ordering from this table only works at the restaurant', 'far')
    exp = state.now_ms() + o['passHours'] * 3600000
    return {'pass': make_pass(r, t, exp), 'expiresAt': exp}


@endpoint('POST', auth=False)
def table_order(request, user, body, key):
    throttle(f'qrorder:{client_ip(request)}', 60, 600)
    name = text(body, 'name', 40)
    note = text(body, 'note', 200)
    with transaction.atomic():
        r, t = _table(request, key, for_update=True)
        o = state.ordering_of(r)
        if not o['qr']:
            raise ApiError(409, 'Ordering from the table is switched off — please order with your server', 'closed')
        if not pass_ok(r, t, body.get('pass') if isinstance(body.get('pass'), str) else ''):
            raise ApiError(403, "Enter today's code again to keep ordering", 'pass')
        if WebOrder.objects.filter(restaurant_id=r.id, kind='table', table_code=t.code, status='pending', created_at__gt=state.now_ms() - state.WEB_ORDER_WAIT_MS).count() >= MAX_WAITING_PER_TABLE:
            raise ApiError(409, 'Your earlier orders are still waiting for the restaurant — give them a moment', 'waiting')
        w = WebOrder.objects.create(restaurant_id=r.id, kind='table', table_code=t.code, name=name, note=note, lines=priced_lines(r, body.get('lines'), note), created_at=state.now_ms())
        if o['autoAccept']:
            fulfil(r, w, None)
        else:
            bump(r, 'service')
        return _public(w)


# ---- public: the menu link ---------------------------------------------------------------------

def _menu_restaurant(code, for_update=False):
    q = Restaurant.objects.select_for_update() if for_update else Restaurant.objects
    r = q.filter(order_code=code, is_active=True).first() if code and len(code) <= 16 else None
    if r is None:
        raise ApiError(404, 'This menu link is no longer in use', 'unknown')
    return r


@endpoint('GET', auth=False)
def menu_page(request, user, body, code):
    throttle(f'menuview:{client_ip(request)}', 240, 60)
    r = _menu_restaurant(code)
    o = state.ordering_of(r)
    now = state.takeout_now(r, o)
    return {
        **_menu(r), 'takeout': o['takeout'], 'prepMin': o['prepMin'], 'note': o['note'], **now,
        'hours': o['hours'] if o['takeout'] and o['limitHours'] else None, 'today': (state.local_now(r).weekday() + 1) % 7,
        'closedDates': [d for d in o['closedDates'] if d >= state.today_of(r).isoformat()][:12] if o['takeout'] else [],
    }


_DAYS = ('Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')


def _clock(minute):
    h, m = divmod(minute % 1440, 60)
    return f"{h % 12 or 12}{f':{m:02d}' if m else ''} {'a.m.' if h < 12 else 'p.m.'}"


def _opens(r, nxt):
    if not nxt:
        return ''
    d = date.fromisoformat(nxt['date'])
    day = 'today' if nxt['inDays'] == 0 else 'tomorrow' if nxt['inDays'] == 1 else f"on {_DAYS[(d.weekday() + 1) % 7]}" + (f", {d.strftime('%B')} {d.day}," if nxt['inDays'] > 6 else '')
    return f" Ordering opens {day} at {_clock(nxt['at'])}" if nxt['at'] else f" Ordering opens {day.rstrip(',')}."


@endpoint('POST', auth=False)
def menu_order(request, user, body, code):
    """A takeout order from the menu link. There is no way to send a dine-in order here."""
    throttle(f'takeout:{client_ip(request)}', 12, 3600)
    name = text(body, 'name', 60, required=True)
    phone = text(body, 'phone', 30, required=True)
    if sum(c.isdigit() for c in phone) < 7:
        raise ApiError(400, 'Enter a phone number the restaurant can reach you on')
    note = text(body, 'note', 200)
    with transaction.atomic():
        r = _menu_restaurant(code, for_update=True)
        o = state.ordering_of(r)
        if not o['takeout']:
            raise ApiError(409, 'This restaurant is not taking online orders right now — please call', 'closed')
        now = state.takeout_now(r, o)
        if not now['open']:
            raise ApiError(409, ('Online ordering is closed today.' if now['closedToday'] else 'Online ordering is closed right now.') + _opens(r, now['next']), 'closed')
        waiting = WebOrder.objects.filter(restaurant_id=r.id, kind='takeout', status='pending', created_at__gt=state.now_ms() - state.WEB_ORDER_WAIT_MS)
        if waiting.count() >= MAX_WAITING_TAKEOUT or waiting.filter(phone=phone).count() >= 2:
            raise ApiError(409, 'The restaurant has not answered your earlier order yet — please call them', 'waiting')
        w = WebOrder.objects.create(restaurant_id=r.id, kind='takeout', name=name, phone=phone, note=note, lines=priced_lines(r, body.get('lines'), note), created_at=state.now_ms())
        bump(r, 'service')
        return _public(w)


@endpoint('GET', 'POST', auth=False)
def web_order_one(request, user, body, wid):
    """A guest follows their order (GET) or takes it back while nobody has answered (POST). The long random id is what lets them."""
    throttle(f'weborder:{client_ip(request)}', 900, 60)
    wid = as_uuid(wid, 'order')
    if request.method == 'GET':
        w = WebOrder.objects.filter(pk=wid).first()
        if w is None:
            raise ApiError(404, 'Order not found')
        return _public(w)
    with transaction.atomic():
        w = WebOrder.objects.filter(pk=wid).first()
        if w is None:
            raise ApiError(404, 'Order not found')
        r = Restaurant.objects.select_for_update().get(pk=w.restaurant_id)
        w.refresh_from_db()
        if w.status != 'pending':
            raise ApiError(409, 'The restaurant has already answered this order — please speak to them', 'answered')
        w.status, w.answered_at = 'cancelled', state.now_ms()
        w.save(update_fields=['status', 'answered_at'])
        bump(r, 'service')
        return _public(w)


# ---- the restaurant answers --------------------------------------------------------------------

def fulfil(r, w, user):
    """
    Accept a request (the restaurant row is locked): a table's order joins the cheque the table
    already has, or opens one and seats the table; a takeout order opens a takeout cheque.
    """
    now = state.now_ms()
    lines = [{**line, 'id': uuid.uuid4().hex[:10]} for line in w.lines]
    o = t = None
    if w.kind == 'table':
        t = Table.objects.filter(restaurant_id=r.id, code=w.table_code).first()
        if t is None:
            raise ApiError(409, f'Table {w.table_code} is no longer on the floor plan — reject this order', 'gone')
        o = Order.objects.filter(pk=t.order_id, restaurant_id=r.id, status='open').first() if t.order_id else None
    r.v_service += 1
    if o:
        o.lines = [*o.lines, *lines]
        o.kitchen, o.sent_at = 'new', now
        if w.name and not o.customer_name:
            o.customer_name = w.name
    else:
        o = Order(
            id=uuid.uuid4(), restaurant_id=r.id, number=r.next_number, type='dine-in' if t else 'takeout', source='QR' if t else 'Online', table_code=t.code if t else None, guests=1, server=user,
            customer_name=(w.name if t else f'{w.name} · {w.phone}')[:80], lines=lines, status='open', kitchen='new', created_at=now, sent_at=now, discount=None, payments=[], tip=0,
            business_day=state.today_of(r),
        )
        r.next_number += 1
        if t:
            t.status, t.order_id, t.seated_at = 'occupied', o.id, t.seated_at or now
            t.save(update_fields=['status', 'order_id', 'seated_at'])
    o.net = calc_totals(o.lines, o.discount, o.province or tax_code(r.settings))['net']
    o.seq = r.v_service
    o.save()
    w.status, w.order_id, w.answered_at = 'accepted', o.id, now
    w.save(update_fields=['status', 'order_id', 'answered_at'])
    r.save(update_fields=['v_service', 'next_number'])
    return o


def _reply(r, order=None):
    out = {'tables': state.tables_of(r), 'webOrders': state.web_orders_of(r), 'nextNumber': r.next_number, 'versions': {'service': r.v_service}}
    if order is not None:
        out['orders'] = [state.order_json(row(order))]
    return out


@endpoint('POST', screens=FLOOR)
def answer_web_order(request, user, body, wid):
    """Accept a guest's request (it goes to the kitchen) or turn it down."""
    action = choice(body, 'action', ('accept', 'reject'))
    reason = text(body, 'reason', 120)
    with transaction.atomic():
        r = lock(user)
        w = WebOrder.objects.filter(pk=as_uuid(wid, 'order'), restaurant_id=r.id).first()
        if w is None:
            raise ApiError(404, 'Order not found')
        if w.status != 'pending':
            raise ApiError(409, 'This order was already answered' if w.status != 'cancelled' else 'The guest took this order back', 'answered')
        if action == 'accept':
            return _reply(r, fulfil(r, w, user))
        w.status, w.reason, w.answered_at = 'rejected', reason, state.now_ms()
        w.save(update_fields=['status', 'reason', 'answered_at'])
        audit(r, user, 'weborder.reject', kind=w.kind, table=w.table_code, name=w.name)
        r.v_service += 1
        r.save(update_fields=['v_service'])
        return _reply(r)


# ---- set-up ------------------------------------------------------------------------------------

@endpoint('POST', perm='manageSettings')
def new_table_code(request, user, body):
    """Change today's code now (someone outside got hold of it). Phones already let in keep working until their pass runs out."""
    with transaction.atomic():
        r = lock(user)
        state.qr_secret(r)
        r.secrets = {**r.secrets, 'qrSalt': int(r.secrets.get('qrSalt', 0)) + 1}
        r.save(update_fields=['secrets'])
        audit(r, user, 'ordering.new_code')
        return {'tableCode': state.table_code_of(r), 'versions': bump(r, 'service')}


@endpoint('POST', perm='manageSettings')
def new_menu_link(request, user, body):
    """Replace the public menu link. The old one stops working."""
    with transaction.atomic():
        r = lock(user)
        r.order_code = None
        r.save(update_fields=['order_code'])
        state.order_code_of(r)
        audit(r, user, 'ordering.new_link')
        return {**state.settings_payload(r, user), 'versions': bump(r, 'settings')}


@endpoint('POST', perm='manageSettings')
def new_table_qr(request, user, body, code):
    """Give one table a new QR code — the old print stops working and has to be replaced."""
    with transaction.atomic():
        r = lock(user)
        t = Table.objects.filter(restaurant_id=r.id, code=code).first()
        if t is None:
            raise ApiError(404, 'Table not found')
        t.qr_key, t.qr_epoch = new_qr_key(), t.qr_epoch + 1
        t.save(update_fields=['qr_key', 'qr_epoch'])
        audit(r, user, 'ordering.new_table_qr', table=t.code)
        return {'tables': state.tables_of(r), 'versions': bump(r, 'service')}


# ---- dish photos --------------------------------------------------------------------------------

@endpoint('GET', auth=False)
def menu_photo(request, user, body, key):
    """A dish photo. Open to anyone (the guest menu shows it); the key is random and never reused."""
    p = MenuPhoto.objects.filter(pk=key).values('mime', 'data').first() if 8 <= len(key) <= 40 else None
    if p is None:
        raise ApiError(404, 'Photo not found')
    res = HttpResponse(bytes(p['data']), content_type=p['mime'])
    res['Cache-Control'] = 'public, max-age=31536000, immutable'
    res['X-Content-Type-Options'] = 'nosniff'
    return res
