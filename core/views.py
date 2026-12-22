"""
API endpoints. Every rule the front end shows is enforced again here — the browser is never
trusted: prices come from the menu, balances are recalculated, and each action checks the
caller's role.

A change returns just the records it touched plus the new change counter for that area, so the
device that made the change is up to date without another request.
"""
import base64
import re
import secrets
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import F

from . import cardterm, state
from .api import ApiError, as_uuid, choice, client_ip, endpoint, issue_token, number, revoke_token, text, throttle, token_key
from .models import (
    DEFAULT_BOOKING, DEFAULT_ORDERING, DEFAULT_ROLES, DEFAULT_SETTINGS, PERMISSIONS, PROVIDERS, SCREENS, Attendance, AuditLog, AuthToken, Customer, InventoryItem, MenuItem, MenuPhoto, Message, MessageRecipient, Order,
    PayrollRun, Reservation, Restaurant, Role, Table, User, WaitlistEntry, new_join_code,
)
from .tax import PROVINCES, applied, balance_due, calc_totals, round2, tax_code

ORDER_TYPES = ('dine-in', 'takeout', 'delivery')
PAY_METHODS = ('Interac Debit', 'Visa', 'Mastercard', 'Amex', 'Cash', 'Gift Card')
# a delivery app collects the money itself: its name is the tender on the cheque
CHANNEL_SOURCES = tuple(PROVIDERS.values())
KITCHEN = ('none', 'new', 'preparing', 'ready', 'served')
TABLE_STATUS = ('available', 'occupied', 'reserved', 'dirty')
ZONES = ('Dining Room', 'Patio', 'Bar')
STATIONS = ('Grill', 'Fry', 'Cold', 'Pastry', 'Bar')
MANAGER_DISCOUNT_PCT = 25
FLOOR = ('pos', 'tables', 'orders')


# ---- helpers ---------------------------------------------------------------------------------

def lock(user):
    """The caller's restaurant, locked for this transaction: changes to one restaurant apply one at a time."""
    return Restaurant.objects.select_for_update().get(pk=user.restaurant_id)


def bump(r, *domains):
    """Advance the change counters so other devices know to refresh these areas."""
    fields = []
    for d in domains:
        setattr(r, f'v_{d}', getattr(r, f'v_{d}') + 1)
        fields.append(f'v_{d}')
    r.save(update_fields=fields)
    return {d: getattr(r, f'v_{d}') for d in domains}


def audit(r, user, action, **detail):
    AuditLog.objects.create(restaurant_id=r.id, user=user, action=action, detail=detail)


def row(obj):
    return obj.__dict__


def release_tables(r, order_id):
    # the party has left: phones they unlocked at this table can no longer order to it
    Table.objects.filter(restaurant_id=r.id, order_id=order_id).update(status='dirty', order_id=None, seated_at=None, qr_epoch=F('qr_epoch') + 1)


def clean_email(body):
    email = text(body, 'email', 254, required=True).lower()
    try:
        validate_email(email)
    except ValidationError:
        raise ApiError(400, 'Enter a valid email address')
    return email


def clean_password(body, user=None, key='password'):
    password = body.get(key)
    if not isinstance(password, str) or len(password) > 128:
        raise ApiError(400, 'Enter a password')
    try:
        validate_password(password, user)
    except ValidationError as e:
        raise ApiError(400, ' '.join(e.messages))
    return password


def session(user):
    return {'token': issue_token(user), **state.bootstrap(user)}


# ---- sign-up, join, sign-in ------------------------------------------------------------------

def install_starter(r):
    """Give a new restaurant a working menu, floor plan and stock list to edit, instead of empty screens."""
    data = state.starter()
    MenuItem.objects.bulk_create([
        MenuItem(
            restaurant=r, name=m['name'], category=m['category'], price=m['price'], cost=m['cost'], emoji=m['emoji'], tax_class=m['taxClass'], station=m['station'],
            description=m['description'], modifier_groups=m['modifierGroups'], allergens=m['allergens'], dietary=m['dietary'], available=m['available'], popular=m['popular'], sort=i,
        )
        for i, m in enumerate(data['menu'])
    ])
    Table.objects.bulk_create([Table(restaurant=r, code=t['id'], seats=t['seats'], zone=t['zone'], shape=t['shape'], sort=i) for i, t in enumerate(data['tables'])])
    today = state.today_of(r)
    InventoryItem.objects.bulk_create([
        InventoryItem(restaurant=r, name=x['name'], category=x['category'], unit=x['unit'], on_hand=0, par=x['par'], unit_cost=x['unitCost'], supplier=x['supplier'], last_count=today, sort=i)
        for i, x in enumerate(data['inventory'])
    ])


def create_restaurant(name, timezone, province='ON'):
    r = Restaurant.objects.create(name=name, timezone=timezone, settings={**DEFAULT_SETTINGS, 'restaurantName': name, 'province': province})
    roles = Role.objects.bulk_create([
        Role(restaurant=r, name=d['name'], is_owner=d.get('is_owner', False), screens=list(d['screens']), permissions=list(d['permissions']), sort=i) for i, d in enumerate(DEFAULT_ROLES)
    ])
    return r, {x.name: x for x in roles}


@endpoint('POST', auth=False)
def register_restaurant(request, user, body):
    throttle(f'signup:{client_ip(request)}', 10, 3600)
    restaurant_name = text(body, 'restaurantName', 120, required=True)
    name = text(body, 'name', 80, required=True)
    email = clean_email(body)
    password = clean_password(body, User(email=email, name=name))
    tz = text(body, 'timezone', 64) or 'America/Toronto'
    try:
        ZoneInfo(tz)
    except Exception:
        tz = 'America/Toronto'
    province = body.get('province') if body.get('province') in PROVINCES else 'ON'
    if User.objects.filter(email=email).exists():
        raise ApiError(409, 'An account with this email already exists — sign in instead', 'email_taken')
    try:
        with transaction.atomic():
            r, roles = create_restaurant(restaurant_name, tz, province)
            owner = User.objects.create_user(email, password, name=name, restaurant=r, role=roles['Owner'], status='active', pay_type='salary', hire_date=state.today_of(r), tour_seen=True)
            install_starter(r)
    except IntegrityError:
        raise ApiError(409, 'An account with this email already exists — sign in instead', 'email_taken')
    owner = User.objects.select_related('role', 'restaurant').get(pk=owner.pk)
    return session(owner)


@endpoint('POST', auth=False)
def join_restaurant(request, user, body):
    """Staff sign-up with the restaurant ID. The account waits for the owner to give it a role."""
    throttle(f'join:{client_ip(request)}', 20, 3600)
    code = text(body, 'restaurantId', 30, required=True).upper().replace(' ', '')
    name = text(body, 'name', 80, required=True)
    email = clean_email(body)
    password = clean_password(body, User(email=email, name=name))
    r = Restaurant.objects.filter(join_code=code, is_active=True).first()
    if r is None:
        raise ApiError(404, 'No restaurant has this ID — check it with your manager', 'bad_code')
    with transaction.atomic():
        r = Restaurant.objects.select_for_update().get(pk=r.pk)
        existing = User.objects.filter(email=email).first()
        if existing:
            # someone removed from a previous restaurant may join a new one with the same sign-in
            if existing.status != 'removed' or existing.is_superuser or not check_password(password, existing.password):
                raise ApiError(409, 'An account with this email already exists — sign in instead', 'email_taken')
            existing.name, existing.restaurant, existing.role, existing.status = name, r, None, 'pending'
            existing.hire_date = state.today_of(r)
            existing.save()
            member = existing
        else:
            member = User.objects.create_user(email, password, name=name, restaurant=r, status='pending', hire_date=state.today_of(r), hue=(sum(map(ord, email)) * 47) % 360)
        bump(r, 'team')
    member = User.objects.select_related('role', 'restaurant').get(pk=member.pk)
    return session(member)


_DUMMY_HASH = make_password('not-a-real-password')


@endpoint('POST', auth=False)
def login(request, user, body):
    email = text(body, 'email', 254, required=True).lower()
    password = body.get('password')
    if not isinstance(password, str):
        raise ApiError(400, 'Enter your password')
    throttle(f'login:{client_ip(request)}:{email}', 10, 300)
    member = User.objects.select_related('role', 'restaurant').filter(email=email).first()
    # check a hash even when the email is unknown, so the reply takes the same time either way
    ok = check_password(password, member.password if member else _DUMMY_HASH)
    if not member or not ok or not member.is_active:
        raise ApiError(401, 'Email or password is incorrect', 'bad_login')
    if not member.is_superuser:
        if member.status == 'removed' or member.restaurant_id is None:
            raise ApiError(403, 'This account is no longer part of a restaurant. Ask for the restaurant ID to join again.', 'removed')
        if not member.restaurant.is_active:
            raise ApiError(403, 'This restaurant has been suspended. Contact support.', 'suspended')
    return session(member)


@endpoint('POST', active=False)
def logout(request, user, body):
    revoke_token(request)
    return {'ok': True}


@endpoint('GET', active=False)
def bootstrap(request, user, body):
    return state.bootstrap(user)


@endpoint('GET')
def sync(request, user, body):
    """
    Called every few seconds by each device with the change counters it has. Answers 204 when
    nothing moved (the usual case — one query, no body), otherwise only the areas that changed.
    """
    r = user.restaurant
    today = state.today_of(r)
    if request.GET.get('day') != state.iso(today):
        return {'reload': True}
    have = {}
    for part in request.GET.get('v', '').split(','):
        k, _, v = part.partition(':')
        if v.lstrip('-').isdigit():
            have[k] = int(v)
    out = {}
    for d in state.DOMAINS:
        if have.get(d) != getattr(r, f'v_{d}'):
            out.update(state.domain_payload(d, r, user, today, since=have.get(d) if d == 'service' else None))
    if have.get('mail') != user.v_mail:
        out.update(state.mail_payload(user))
    if not out:
        return None
    out['versions'] = state.versions_of(r, user)
    return out


# ---- cheques ---------------------------------------------------------------------------------

def clean_discount(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ApiError(400, 'Invalid discount')
    kind = choice(raw, 'type', ('pct', 'amt'))
    value = number(raw, 'value', 0, 100 if kind == 'pct' else 100000)
    return {'type': kind, 'value': value, 'reason': text(raw, 'reason', 80)}


def price_of(item, modifiers, groups):
    """Menu price plus the chosen options — the same sum the till shows (src/pages/Pos.tsx)."""
    extra = 0.0
    valid = []
    for g in groups:
        if g['id'] not in item.modifier_groups:
            continue
        a = 0.0
        for o in g['options']:
            if o['name'] in modifiers:
                a += o['price']
                valid.append(o['name'])
        extra += a
    return round2(item.price + extra), valid


def build_lines(r, raw_lines, existing):
    """
    Turn what the till sent into the lines that are stored. Names, tax class and prices are taken
    from the menu (or from the line already on the cheque), never from the request.
    Returns (lines, has_new) — has_new means the kitchen has something it has not seen.
    """
    if not isinstance(raw_lines, list) or not 1 <= len(raw_lines) <= 200:
        raise ApiError(400, 'A cheque needs at least one item')
    stored = {line['id']: line for line in existing.lines} if existing else {}
    wanted = set()
    for raw in raw_lines:
        if not isinstance(raw, dict):
            raise ApiError(400, 'Invalid line')
        try:
            wanted.add(as_uuid(raw.get('itemId')))
        except ApiError:
            pass
    items = {str(m.id): m for m in MenuItem.objects.filter(restaurant_id=r.id, id__in=wanted)}
    lines, seen, has_new = [], set(), False
    groups = state.groups_of(r)
    for raw in raw_lines:
        lid = text(raw, 'id', 40, required=True)
        if lid in seen:
            raise ApiError(400, 'Duplicate line')
        seen.add(lid)
        qty = number(raw, 'qty', 1, 999, integer=True)
        mods = raw.get('modifiers') or []
        if not isinstance(mods, list) or len(mods) > 20 or not all(isinstance(m, str) and len(m) <= 60 for m in mods):
            raise ApiError(400, 'Invalid modifiers')
        note = text(raw, 'note', 200)
        old = stored.get(lid)
        item = items.get(str(raw.get('itemId')))
        if old and old['modifiers'] == mods and old['itemId'] == raw.get('itemId'):
            base = old  # already on the cheque: keep the price it was sold at
        elif item:
            if not old and not item.available:
                raise ApiError(409, f"{item.name} is 86'd", 'unavailable')
            price, mods = price_of(item, mods, groups)
            base = {'itemId': str(item.id), 'name': item.name, 'emoji': item.emoji, 'unitPrice': price, 'taxClass': item.tax_class, 'station': item.station}
        elif old:
            base, mods = old, old['modifiers']
        else:
            raise ApiError(409, 'An item on this cheque is no longer on the menu', 'unavailable')
        if not old:
            has_new = True
        lines.append({
            'id': lid, 'itemId': base['itemId'], 'name': base['name'], 'emoji': base['emoji'], 'unitPrice': base['unitPrice'], 'qty': qty,
            'modifiers': mods, 'note': note, 'taxClass': base['taxClass'], 'station': base['station'], 'sent': True,
        })
    return lines, has_new


def service_reply(r, order, tables=True):
    out = {'orders': [state.order_json(row(order))], 'nextNumber': r.next_number, 'versions': {'service': r.v_service}}
    if tables:
        out['tables'] = state.tables_of(r)
    return out


@endpoint('PUT', screens=FLOOR)
def commit_order(request, user, body, oid):
    """Send a cheque to the kitchen: create it, or save changes to one that is still open."""
    oid = as_uuid(oid)
    kind = choice(body, 'type', ORDER_TYPES)
    guests = number(body, 'guests', 1, 99, default=1, integer=True)
    customer = text(body, 'customerName', 80)
    discount = clean_discount(body.get('discount'))
    customer_id = as_uuid(body['customerId'], 'guest') if body.get('customerId') else None
    table_code = body.get('tableId') if kind == 'dine-in' else None
    if table_code is not None and not isinstance(table_code, str):
        raise ApiError(400, 'Invalid table')
    with transaction.atomic():
        r = lock(user)
        existing = Order.objects.filter(pk=oid).first()
        if existing and existing.restaurant_id != r.id:
            raise ApiError(404, 'Cheque not found')
        if existing and existing.status != 'open':
            raise ApiError(409, 'That cheque was closed on another screen', 'closed')
        if existing and existing.ext_id:
            raise ApiError(409, f'An order from {existing.source} cannot be changed at the till', 'channel')
        tables = list(Table.objects.filter(restaurant_id=r.id))
        target = next((t for t in tables if t.code == table_code), None)
        if table_code and target is None:
            raise ApiError(400, 'That table no longer exists')
        if target and target.order_id and target.order_id != oid:
            raise ApiError(409, f'Table {target.code} already has an open cheque', 'table_busy')
        if discount and discount['type'] == 'pct' and discount['value'] > MANAGER_DISCOUNT_PCT and not user.can('comp') and (not existing or existing.discount != discount):
            raise ApiError(403, 'A manager must sign in to apply that discount', 'forbidden')
        if customer_id and not Customer.objects.filter(pk=customer_id, restaurant_id=r.id).exists():
            customer_id = None
        lines, has_new = build_lines(r, body.get('lines'), existing)
        now = state.now_ms()
        r.v_service += 1
        if existing:
            o = existing
            o.type, o.table_code, o.guests, o.customer_name, o.customer_id, o.lines, o.discount = kind, table_code, guests, customer, customer_id, lines, discount
            if has_new:
                o.kitchen, o.sent_at = 'new', now
        else:
            o = Order(
                id=oid, restaurant_id=r.id, number=r.next_number, type=kind, source='POS', table_code=table_code, guests=guests, server=user, customer_name=customer, customer_id=customer_id,
                lines=lines, status='open', kitchen='new', created_at=now, sent_at=now, discount=discount, payments=[], tip=0, business_day=state.today_of(r),
            )
            r.next_number += 1
        o.net = calc_totals(lines, discount, o.province or tax_code(r.settings))['net']
        o.seq = r.v_service
        o.save()
        changed = []
        for t in tables:
            if t.code == table_code:
                if t.order_id != oid or t.status != 'occupied':
                    t.status, t.order_id, t.seated_at = 'occupied', oid, t.seated_at or now
                    changed.append(t)
            elif t.order_id == oid:
                # the party moved, or the cheque became takeout: release the table it used to hold
                t.status, t.order_id, t.seated_at, t.qr_epoch = 'dirty', None, None, t.qr_epoch + 1
                changed.append(t)
        if changed:
            Table.objects.bulk_update(changed, ['status', 'order_id', 'seated_at', 'qr_epoch'])
        r.save(update_fields=['v_service', 'next_number'])
        return service_reply(r, o)


def credit_guest(r, o, sign):
    """A paid cheque counts toward its guest's visits, spend and points; a refund takes it back."""
    if not o.customer_id:
        return False
    guest = Customer.objects.filter(pk=o.customer_id, restaurant_id=r.id).first()
    if guest is None:
        return False
    guest.visits = max(0, guest.visits + sign)
    guest.spend = max(0, round2(guest.spend + sign * o.net))
    guest.points = max(0, guest.points + sign * int(o.net))
    if sign > 0:
        guest.last_visit = state.today_of(r)
    guest.save(update_fields=['visits', 'spend', 'points', 'last_visit'])
    r.v_guests += 1
    return True


def open_order(r, oid):
    o = Order.objects.filter(pk=as_uuid(oid), restaurant_id=r.id).first()
    if o is None:
        raise ApiError(404, 'Cheque not found')
    return o


@endpoint('POST', screens=FLOOR)
def add_payment(request, user, body, oid):
    """Take one payment. The cheque closes when its balance reaches zero; the first payment fixes tip and tax province."""
    raw = body.get('payment')
    if not isinstance(raw, dict):
        raise ApiError(400, 'Invalid payment')
    method = choice(raw, 'method', PAY_METHODS)
    payment = {'method': method, 'amount': round2(number(raw, 'amount', 0, 1000000))}
    if raw.get('rounding') is not None:
        # cash is rounded to the nearest 5 cents; the difference is recorded so the drawer reconciles
        rounding = round2(number(raw, 'rounding', -0.03, 0.03))
        if method != 'Cash' and rounding:
            raise ApiError(400, 'Only cash payments are rounded')
        payment['rounding'] = rounding
    tip = round2(number(body, 'tip', 0, 100000, default=0))
    with transaction.atomic():
        r = lock(user)
        o = open_order(r, oid)
        if o.ext_id:
            raise ApiError(409, f'{o.source} collects the payment for this order', 'channel')
        settled = apply_payment(r, o, payment, tip)
        return {**service_reply(r, o, tables=settled), 'settled': settled}


def apply_payment(r, o, payment, tip, taken=False):
    """
    Put one payment on a cheque (the restaurant row is already locked). `taken` means the money
    has already left the guest's card, so the payment is recorded whatever state the cheque is in.
    Returns True when the cheque is now paid in full.
    """
    if o.status != 'open' and not taken:
        raise ApiError(409, f'Order #{o.number} is no longer open', 'closed')
    province = o.province or tax_code(r.settings)
    if o.payments:
        tip = o.tip
    if not taken and applied(payment) > balance_due(o.lines, o.discount, o.payments, tip, province) + 0.005:
        raise ApiError(409, 'That is more than the balance on this cheque', 'overpaid')
    o.payments = [*o.payments, payment]
    o.tip, o.province = tip, province
    settled = o.status == 'open' and balance_due(o.lines, o.discount, o.payments, tip, province) <= 0
    if settled:
        o.status, o.paid_at, o.business_day = 'paid', state.now_ms(), state.today_of(r)
        # food already on the pass leaves with the guest; anything still cooking stays on the kitchen display
        if o.kitchen == 'ready':
            o.kitchen = 'served'
        release_tables(r, o.id)
    o.net = calc_totals(o.lines, o.discount, province)['net']
    r.v_service += 1
    o.seq = r.v_service
    o.save()
    if settled:
        credit_guest(r, o, 1)
    r.save(update_fields=['v_service', 'v_guests'])
    return settled


@endpoint('POST', screens=FLOOR)
def set_order_status(request, user, body, oid):
    """open → void and paid → refunded. Nothing else, and only for roles allowed to."""
    status = choice(body, 'status', ('void', 'refunded'))
    if not user.can('void' if status == 'void' else 'refund'):
        raise ApiError(403, 'Manager approval required', 'forbidden')
    with transaction.atomic():
        r = lock(user)
        o = open_order(r, oid)
        if (status == 'void' and o.status != 'open') or (status == 'refunded' and o.status != 'paid'):
            raise ApiError(409, f'Order #{o.number} cannot be {"voided" if status == "void" else "refunded"}', 'closed')
        if status == 'refunded':
            # card payments taken through the terminal go back to the card; if the processor refuses, nothing changes here
            for p in o.payments:
                driver = cardterm.DRIVERS.get(p.get('via'))
                if driver and p.get('ref'):
                    key = driver.key_for(r)
                    if not key:
                        raise ApiError(409, f'Connect {driver.label} again to refund this card payment', 'terminal')
                    driver.refund(key, p['ref'], int(round(p['amount'] * 100)))
        today = state.today_of(r)
        paid_day = o.business_day
        o.status = status
        if status == 'void':
            o.business_day = today
            release_tables(r, o.id)
        r.v_service += 1
        o.seq = r.v_service
        o.save()
        if status == 'refunded':
            credit_guest(r, o, -1)
        r.save(update_fields=['v_service', 'v_guests'])
        audit(r, user, f'order.{status}', order=str(o.id), number=o.number, net=o.net)
        if status == 'refunded' and paid_day < today:
            state.rollup_day(r, paid_day)  # the day was already closed: correct its figures
        return service_reply(r, o)


@endpoint('POST', screens=('kitchen', *FLOOR))
def set_kitchen(request, user, body, oid):
    status = choice(body, 'kitchen', KITCHEN)
    with transaction.atomic():
        r = lock(user)
        o = open_order(r, oid)
        o.kitchen = status
        r.v_service += 1
        o.seq = r.v_service
        o.save(update_fields=['kitchen', 'seq'])
        r.save(update_fields=['v_service'])
        return service_reply(r, o, tables=False)


# ---- tables ----------------------------------------------------------------------------------

@endpoint('POST', screens=('tables', 'pos', 'reservations'))
def set_table_status(request, user, body, code):
    status = choice(body, 'status', TABLE_STATUS)
    with transaction.atomic():
        r = lock(user)
        t = Table.objects.filter(restaurant_id=r.id, code=code).first()
        if t is None:
            raise ApiError(404, 'Table not found')
        # a table with an open cheque is only ever released by paying, voiding or moving that cheque
        if t.order_id:
            raise ApiError(409, f'Table {t.code} has an open cheque', 'table_busy')
        t.status = status
        if status == 'occupied':
            t.seated_at = state.now_ms()
        elif status == 'available':
            t.seated_at = None
        if status in ('available', 'dirty'):
            t.qr_epoch += 1  # cleared: guests who were here can no longer order to it
        t.save(update_fields=['status', 'seated_at', 'qr_epoch'])
        return {'tables': state.tables_of(r), 'versions': bump(r, 'service')}


_TABLE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 \-]{0,11}$')


@endpoint('PUT', 'DELETE', screens=('tables',), perm='manageSettings')
def edit_table(request, user, body, code):
    """Add, change or remove a table on the floor plan."""
    code = code.strip()
    if not _TABLE_NAME.match(code):
        raise ApiError(400, 'A table name is 1 to 12 letters or numbers')
    with transaction.atomic():
        r = lock(user)
        t = Table.objects.filter(restaurant_id=r.id, code=code).first()
        if request.method == 'DELETE':
            if t is None:
                raise ApiError(404, 'Table not found')
            if t.order_id:
                raise ApiError(409, f'Table {t.code} has an open cheque', 'table_busy')
            t.delete()
        else:
            seats = number(body, 'seats', 1, 40, integer=True)
            zone = choice(body, 'zone', ZONES)
            shape = choice(body, 'shape', ('round', 'square', 'rect'))
            if t is None:
                if Table.objects.filter(restaurant_id=r.id).count() >= 300:
                    raise ApiError(409, 'The floor plan is full')
                Table.objects.create(restaurant_id=r.id, code=code, seats=seats, zone=zone, shape=shape, sort=Table.objects.filter(restaurant_id=r.id).count())
            else:
                t.seats, t.zone, t.shape = seats, zone, shape
                t.save(update_fields=['seats', 'zone', 'shape'])
        return {'tables': state.tables_of(r), 'versions': bump(r, 'service')}


# ---- reservations and waitlist ---------------------------------------------------------------

def floor_reply(r, **extra):
    return {**state.floor_payload(r, state.today_of(r)), **extra}


@endpoint('POST', screens=('reservations', 'tables'))
def add_reservation(request, user, body):
    rid = as_uuid(body.get('id'))
    name = text(body, 'name', 80, required=True)
    phone = text(body, 'phone', 30)
    table_code = body.get('tableId') or None
    with transaction.atomic():
        r = lock(user)
        if Reservation.objects.filter(pk=rid).exists():
            raise ApiError(409, 'This reservation was already saved')
        if table_code and not Table.objects.filter(restaurant_id=r.id, code=table_code).exists():
            raise ApiError(400, 'That table no longer exists')
        Reservation.objects.create(
            id=rid, restaurant_id=r.id, name=name, phone=phone, party=number(body, 'party', 1, 30, integer=True), time=number(body, 'time', 0, 4102444800000, integer=True),
            table_code=table_code, status='confirmed', note=text(body, 'note', 200), channel=choice(body, 'channel', ('Phone', 'Website', 'Walk-in', 'Google'), 'Phone'), created_at=state.now_ms(),
        )
        domains = ['floor']
        # a phone number on a booking starts (or finds) the guest's profile
        if phone and not Customer.objects.filter(restaurant_id=r.id, phone=phone).exists():
            Customer.objects.create(restaurant_id=r.id, name=name, phone=phone)
            domains.append('guests')
        return floor_reply(r, versions=bump(r, *domains))


@endpoint('POST', screens=('reservations', 'tables'))
def set_reservation_status(request, user, body, rid):
    status = choice(body, 'status', ('confirmed', 'pending', 'cancelled', 'no-show'))
    with transaction.atomic():
        r = lock(user)
        if not Reservation.objects.filter(pk=as_uuid(rid), restaurant_id=r.id).update(status=status):
            raise ApiError(404, 'Reservation not found')
        return floor_reply(r, versions=bump(r, 'floor'))


@endpoint('POST', screens=('reservations', 'tables'))
def seat_reservation(request, user, body, rid):
    with transaction.atomic():
        r = lock(user)
        res = Reservation.objects.filter(pk=as_uuid(rid), restaurant_id=r.id).first()
        if res is None:
            raise ApiError(404, 'Reservation not found')
        t = Table.objects.filter(restaurant_id=r.id, code=res.table_code).first() if res.table_code else None
        if t and (t.order_id or t.status in ('occupied', 'dirty')):
            raise ApiError(409, f'Table {t.code} is not free yet — clear it or seat the party elsewhere', 'table_busy')
        res.status = 'seated'
        res.save(update_fields=['status'])
        domains = ['floor']
        if t:
            t.status, t.seated_at = 'occupied', state.now_ms()
            t.save(update_fields=['status', 'seated_at'])
            domains.append('service')
        if res.phone:
            guest = Customer.objects.filter(restaurant_id=r.id, phone=res.phone).first()
            if guest:
                guest.visits, guest.last_visit = guest.visits + 1, state.today_of(r)
                guest.save(update_fields=['visits', 'last_visit'])
                domains.append('guests')
        return floor_reply(r, tables=state.tables_of(r), versions=bump(r, *domains))


@endpoint('POST', screens=('reservations', 'tables'))
def add_waitlist(request, user, body):
    wid = as_uuid(body.get('id'))
    with transaction.atomic():
        r = lock(user)
        if WaitlistEntry.objects.filter(pk=wid).exists():
            raise ApiError(409, 'Already on the waitlist')
        WaitlistEntry.objects.create(
            id=wid, restaurant_id=r.id, name=text(body, 'name', 80, required=True), party=number(body, 'party', 1, 30, default=2, integer=True),
            added_at=state.now_ms(), quoted=number(body, 'quoted', 0, 600, default=15, integer=True), phone=text(body, 'phone', 30),
        )
        return floor_reply(r, versions=bump(r, 'floor'))


@endpoint('DELETE', screens=('reservations', 'tables'))
def remove_waitlist(request, user, body, wid):
    with transaction.atomic():
        r = lock(user)
        WaitlistEntry.objects.filter(pk=as_uuid(wid), restaurant_id=r.id).delete()
        return floor_reply(r, versions=bump(r, 'floor'))


# ---- menu ------------------------------------------------------------------------------------

def _str_list(body, key, max_items=20):
    v = body.get(key) or []
    if not isinstance(v, list) or len(v) > max_items or not all(isinstance(x, str) and len(x) <= 40 for x in v):
        raise ApiError(400, f'{key} is not valid')
    return v


PHOTO_MAX_BYTES = 600_000
# what each allowed picture type starts with
_PHOTO_TYPES = {'image/jpeg': (b'\xff\xd8\xff',), 'image/png': (b'\x89PNG\r\n\x1a\n',), 'image/webp': (b'RIFF',)}


def _photo_upload(value):
    """A picture sent as a data URL → (mime, bytes). The browser has already shrunk it."""
    m = re.fullmatch(r'data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/=\s]+)', value) if isinstance(value, str) and len(value) < PHOTO_MAX_BYTES * 2 else None
    if m is None:
        raise ApiError(400, 'Choose a JPEG, PNG or WebP picture')
    try:
        data = base64.b64decode(m.group(2), validate=False)
    except ValueError:
        raise ApiError(400, 'That picture could not be read')
    if not 100 <= len(data) <= PHOTO_MAX_BYTES:
        raise ApiError(400, 'That picture is too large')
    if not data.startswith(_PHOTO_TYPES[m.group(1)]) or (m.group(1) == 'image/webp' and data[8:12] != b'WEBP'):
        raise ApiError(400, 'That file is not a picture')
    return m.group(1), data


def menu_reply(r):
    return {**state.menu_payload(r), 'versions': bump(r, 'menu')}


@endpoint('PUT', perm='editMenu')
def save_categories(request, user, body):
    """
    The whole category list, in display order. An entry may carry `was`, its name before a rename:
    the items move with it. A category that still holds items cannot be left out.
    """
    raw = body.get('categories')
    if not isinstance(raw, list) or not 1 <= len(raw) <= 40 or not all(isinstance(c, dict) for c in raw):
        raise ApiError(400, 'Keep at least one category')
    names, renames = [], {}
    for c in raw:
        name = text(c, 'name', 40, required=True)
        if name.lower() in (n.lower() for n in names) or name in ('All', 'Popular'):
            raise ApiError(400, f'"{name}" is used twice or is a reserved name')
        names.append(name)
        was = text(c, 'was', 40)
        if was and was != name:
            renames[was] = name
    with transaction.atomic():
        r = lock(user)
        for was, name in renames.items():
            MenuItem.objects.filter(restaurant_id=r.id, category=was).update(category=name)
        left = MenuItem.objects.filter(restaurant_id=r.id).exclude(category__in=names).values_list('category', flat=True)
        if left:
            first = left[0]
            raise ApiError(409, f'"{first}" still has {sum(1 for c in left if c == first)} item(s) — move or delete them first')
        r.menu_setup = {**r.menu_setup, 'categories': names}
        r.save(update_fields=['menu_setup'])
        audit(r, user, 'menu.categories', categories=names)
        return menu_reply(r)


@endpoint('PUT', 'DELETE', perm='editMenu')
def save_group(request, user, body, gid):
    """An option group (size, doneness, add-ons…): made, changed or removed. Removing it takes it off every item."""
    if not 1 <= len(gid) <= 40:
        raise ApiError(400, 'Invalid option group')
    with transaction.atomic():
        r = lock(user)
        groups = [dict(g) for g in state.groups_of(r)]
        if request.method == 'DELETE':
            groups = [g for g in groups if g['id'] != gid]
            for m in MenuItem.objects.filter(restaurant_id=r.id):
                if gid in m.modifier_groups:
                    m.modifier_groups = [x for x in m.modifier_groups if x != gid]
                    m.save(update_fields=['modifier_groups'])
        else:
            opts = body.get('options')
            if not isinstance(opts, list) or not 1 <= len(opts) <= 30 or not all(isinstance(o, dict) for o in opts):
                raise ApiError(400, 'Add at least one choice')
            clean = []
            for o in opts:
                name = text(o, 'name', 60, required=True)
                if name.lower() in (c['name'].lower() for c in clean):
                    raise ApiError(400, f'"{name}" is listed twice')
                clean.append({'name': name, 'price': round2(number(o, 'price', 0, 10000, default=0))})
            g = {'id': gid, 'name': text(body, 'name', 40, required=True), 'required': body.get('required') is True, 'multi': body.get('multi') is True, 'options': clean}
            if any(x['id'] != gid and x['name'].lower() == g['name'].lower() for x in groups):
                raise ApiError(400, f'There is already a group called "{g["name"]}"')
            if any(x['id'] == gid for x in groups):
                groups = [g if x['id'] == gid else x for x in groups]
            elif len(groups) >= 60:
                raise ApiError(400, 'Too many option groups')
            else:
                groups.append(g)
        r.menu_setup = {**r.menu_setup, 'groups': groups}
        r.save(update_fields=['menu_setup'])
        return menu_reply(r)


@endpoint('PUT', 'DELETE', perm='editMenu')
def save_menu_item(request, user, body, mid):
    mid = as_uuid(mid)
    if request.method == 'DELETE':
        # cheques already rung keep their own copy of the line, so nothing on them changes
        with transaction.atomic():
            r = lock(user)
            m = MenuItem.objects.filter(pk=mid, restaurant_id=r.id).first()
            if m is not None:
                audit(r, user, 'menu.delete', name=m.name)
                if m.photo:
                    MenuPhoto.objects.filter(pk=m.photo, restaurant_id=r.id).delete()
                m.delete()
            return menu_reply(r)
    fields = dict(
        name=text(body, 'name', 80, required=True), category=text(body, 'category', 40, required=True), price=round2(number(body, 'price', 0, 100000)),
        cost=round2(number(body, 'cost', 0, 100000, default=0)), emoji=text(body, 'emoji', 16), tax_class=choice(body, 'taxClass', ('food', 'alcohol')),
        station=choice(body, 'station', STATIONS), description=text(body, 'description', 300), modifier_groups=_str_list(body, 'modifierGroups'),
        allergens=_str_list(body, 'allergens'), dietary=_str_list(body, 'dietary'), available=bool(body.get('available', True)), popular=bool(body.get('popular', False)),
    )
    picture = _photo_upload(body.get('photoData')) if body.get('photoData') else None
    with transaction.atomic():
        r = lock(user)
        m = MenuItem.objects.filter(pk=mid).first()
        if m and m.restaurant_id != r.id:
            raise ApiError(404, 'Menu item not found')
        if m is None:
            m = MenuItem(id=mid, restaurant_id=r.id, sort=MenuItem.objects.filter(restaurant_id=r.id).count())
        if fields['category'] not in state.categories_of(r):
            raise ApiError(400, f'There is no category called "{fields["category"]}"')
        known = {g['id'] for g in state.groups_of(r)}
        fields['modifier_groups'] = [g for g in fields['modifier_groups'] if g in known]
        for k, v in fields.items():
            setattr(m, k, v)
        # a new picture replaces the old one; sending the item without its photo key takes the picture off
        if picture or not body.get('photo'):
            if m.photo:
                MenuPhoto.objects.filter(pk=m.photo, restaurant_id=r.id).delete()
            m.photo = ''
        if picture:
            m.photo = secrets.token_urlsafe(12)
            MenuPhoto.objects.create(key=m.photo, restaurant_id=r.id, mime=picture[0], data=picture[1], created_at=state.now_ms())
        m.save()
        return {'menuItem': state.menu_json(row(m)), 'versions': bump(r, 'menu')}


@endpoint('POST', perm='editMenu')
def set_available(request, user, body, mid):
    with transaction.atomic():
        r = lock(user)
        m = MenuItem.objects.filter(pk=as_uuid(mid), restaurant_id=r.id).first()
        if m is None:
            raise ApiError(404, 'Menu item not found')
        m.available = bool(body.get('available'))
        m.save(update_fields=['available'])
        return {'menuItem': state.menu_json(row(m)), 'versions': bump(r, 'menu')}


# ---- inventory -------------------------------------------------------------------------------

@endpoint('POST', screens=('inventory',))
def adjust_stock(request, user, body, iid):
    on_hand = number(body, 'onHand', 0, 10000000)
    with transaction.atomic():
        r = lock(user)
        if not InventoryItem.objects.filter(pk=as_uuid(iid), restaurant_id=r.id).update(on_hand=on_hand, last_count=state.today_of(r)):
            raise ApiError(404, 'Stock item not found')
        return {**state.inventory_payload(r, user), 'versions': bump(r, 'inventory')}


@endpoint('PUT', 'DELETE', screens=('inventory',))
def edit_stock_item(request, user, body, iid):
    iid = as_uuid(iid)
    with transaction.atomic():
        r = lock(user)
        item = InventoryItem.objects.filter(pk=iid).first()
        if item and item.restaurant_id != r.id:
            raise ApiError(404, 'Stock item not found')
        if request.method == 'DELETE':
            if item:
                item.delete()
        else:
            if item is None:
                item = InventoryItem(id=iid, restaurant_id=r.id, sort=InventoryItem.objects.filter(restaurant_id=r.id).count(), last_count=state.today_of(r))
            item.name = text(body, 'name', 80, required=True)
            item.category = text(body, 'category', 40) or 'Pantry'
            item.unit = text(body, 'unit', 16) or 'each'
            item.on_hand = number(body, 'onHand', 0, 10000000, default=0)
            item.par = number(body, 'par', 0, 10000000, default=0)
            item.unit_cost = round2(number(body, 'unitCost', 0, 1000000, default=0))
            item.supplier = text(body, 'supplier', 80)
            item.save()
        return {**state.inventory_payload(r, user), 'versions': bump(r, 'inventory')}


# ---- guests ----------------------------------------------------------------------------------

@endpoint('PUT', screens=('guests', 'pos', 'tables', 'orders', 'reservations'))
def save_customer(request, user, body, cid):
    """Add a guest profile (anyone taking orders or bookings may), or change one (the Guests screen only)."""
    cid = as_uuid(cid)
    with transaction.atomic():
        r = lock(user)
        c = Customer.objects.filter(pk=cid).first()
        if c and c.restaurant_id != r.id:
            raise ApiError(404, 'Guest not found')
        if c and not user.sees('guests'):
            raise ApiError(403, 'Your role cannot change guest profiles', 'forbidden')
        if c is None:
            c = Customer(id=cid, restaurant_id=r.id)
        c.name = text(body, 'name', 80, required=True)
        c.phone = text(body, 'phone', 30)
        c.email = text(body, 'email', 120)
        c.note = text(body, 'note', 300)
        c.save()
        return {**state.guests_payload(r, user), 'versions': bump(r, 'guests')}


# ---- settings --------------------------------------------------------------------------------

_SETTING_TEXT = {'restaurantName': 120, 'address': 200, 'phone': 30, 'taxNumber': 40, 'receiptFooter': 200, 'networkName': 32}
_SETTING_NUM = {
    'autoGratuityParty': (2, 50, True), 'autoGratuityPct': (0, 30, False), 'otThreshold': (1, 168, False), 'otMultiplier': (1, 3, False), 'vacationPct': (0, 20, False),
    'lateGraceMin': (0, 120, True), 'unpaidBreakMin': (0, 120, True), 'labourTargetPct': (1, 100, False), 'cashFloat': (0, 100000, False),
    'payWeekStart': (0, 6, True), 'payDelayDays': (0, 31, True), 'workDaysPerWeek': (1, 7, True), 'otDailyThreshold': (1, 24, False),
}
_SETTING_CHOICE = {
    'payFrequency': tuple(state.PAY_FREQUENCIES), 'otRule': ('weekly', 'daily', 'both', 'none'),
    'salaryBasis': tuple(state.SALARY_PER), 'salaryDeduction': ('working', 'calendar', 'none'),
}
_SETTING_BOOL = ('salaryProrate', 'paidLeave')
# figure -> largest value accepted (rates are fractions, amounts are dollars a year)
_PAYROLL_TAX = {'cppRate': 0.2, 'cppExemption': 20000, 'ympe': 500000, 'cpp2Rate': 0.2, 'yampe': 500000, 'eiRate': 0.2, 'mie': 500000, 'fedBpa': 100000, 'provBpa': 100000}
_BOOKING_NUM = {'durationMin': (30, 300), 'maxParty': (1, 30), 'maxCovers': (0, 2000), 'minNoticeMin': (0, 10080), 'maxDaysAhead': (1, 365)}


def clean_ordering(raw, current):
    """How guests order from their own phones. Anything not sent keeps its value."""
    if not isinstance(raw, dict):
        raise ApiError(400, 'ordering is not valid')
    o = {**DEFAULT_ORDERING, **current}
    for key in ('qr', 'takeout', 'requireCode', 'requireLocation', 'autoAccept'):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ApiError(400, f'{key} must be true or false')
            o[key] = raw[key]
    if 'limitHours' in raw:
        if not isinstance(raw['limitHours'], bool):
            raise ApiError(400, 'limitHours must be true or false')
        o['limitHours'] = raw['limitHours']
    if 'hours' in raw:
        hours = raw['hours']
        if not isinstance(hours, list) or len(hours) != 7 or not all(isinstance(h, dict) for h in hours):
            raise ApiError(400, 'Takeout hours need one entry per weekday')
        clean = []
        for h in hours:
            start, end = number(h, 'open', 0, 1439, integer=True), number(h, 'close', 0, 1440, integer=True)
            if start == end:
                raise ApiError(400, 'Opening and closing time cannot be the same')
            clean.append({'open': start, 'close': end, 'closed': h.get('closed') is True})
        o['hours'] = clean
    if 'closedDates' in raw:
        days = raw['closedDates']
        if not isinstance(days, list) or len(days) > 60:
            raise ApiError(400, 'closedDates is not valid')
        try:
            o['closedDates'] = sorted({date.fromisoformat(d).isoformat() for d in days})
        except (ValueError, TypeError):
            raise ApiError(400, 'closedDates is not valid')
    if o['limitHours'] and o['takeout'] and all(h['closed'] for h in o['hours']):
        raise ApiError(400, 'Every day is closed — open at least one day, or switch takeout orders off')
    for key, lo, hi in (('radiusM', 30, 2000), ('passHours', 1, 12), ('prepMin', 1, 180)):
        if key in raw:
            o[key] = number(raw, key, lo, hi, integer=True)
    if 'note' in raw:
        o['note'] = text(raw, 'note', 300)
    if 'lat' in raw or 'lng' in raw:
        if raw.get('lat') is None or raw.get('lng') is None:
            o['lat'] = o['lng'] = None
        else:
            o['lat'], o['lng'] = round(number(raw, 'lat', -90, 90), 6), round(number(raw, 'lng', -180, 180), 6)
    if o['requireLocation'] and o['lat'] is None:
        raise ApiError(400, "Set the restaurant's location before turning the location check on")
    return o


def clean_booking(raw, current):
    """Rules of the public booking page. Anything not sent keeps its value."""
    if not isinstance(raw, dict):
        raise ApiError(400, 'booking is not valid')
    b = {**DEFAULT_BOOKING, **current}
    for key in ('enabled', 'autoConfirm'):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ApiError(400, f'{key} must be true or false')
            b[key] = raw[key]
    for key, (lo, hi) in _BOOKING_NUM.items():
        if key in raw:
            b[key] = number(raw, key, lo, hi, integer=True)
    if 'slotMin' in raw:
        b['slotMin'] = choice(raw, 'slotMin', (15, 20, 30, 45, 60))
    if 'note' in raw:
        b['note'] = text(raw, 'note', 300)
    if 'hours' in raw:
        hours = raw['hours']
        if not isinstance(hours, list) or len(hours) != 7 or not all(isinstance(h, dict) for h in hours):
            raise ApiError(400, 'Opening hours need one entry per weekday')
        clean = []
        for h in hours:
            start, end = number(h, 'open', 0, 1439, integer=True), number(h, 'close', 1, 1440, integer=True)
            if end <= start:
                raise ApiError(400, 'Closing time must be after opening time')
            clean.append({'open': start, 'close': end, 'closed': h.get('closed') is True})
        b['hours'] = clean
    if 'closedDates' in raw:
        days = raw['closedDates']
        if not isinstance(days, list) or len(days) > 60:
            raise ApiError(400, 'closedDates is not valid')
        try:
            b['closedDates'] = sorted({date.fromisoformat(d).isoformat() for d in days})
        except (ValueError, TypeError):
            raise ApiError(400, 'closedDates is not valid')
    return b


@endpoint('PATCH', perm='manageSettings')
def update_settings(request, user, body):
    patch = {}
    for key in body:
        if key in _SETTING_TEXT:
            patch[key] = text(body, key, _SETTING_TEXT[key], required=key == 'restaurantName')
        elif key in _SETTING_NUM:
            lo, hi, whole = _SETTING_NUM[key]
            patch[key] = number(body, key, lo, hi, integer=whole)
        elif key == 'province':
            patch[key] = choice(body, key, PROVINCES)
        elif key in _SETTING_CHOICE:
            patch[key] = choice(body, key, _SETTING_CHOICE[key])
        elif key in _SETTING_BOOL:
            if not isinstance(body[key], bool):
                raise ApiError(400, f'{key} must be true or false')
            patch[key] = body[key]
        elif key == 'payrollOn':
            v = body[key]
            if not isinstance(v, dict) or set(v) != {'cpp', 'ei', 'tax'} or not all(isinstance(x, bool) for x in v.values()):
                raise ApiError(400, 'payrollOn is not valid')
            patch[key] = v
        elif key == 'salesTax':
            v = body[key]
            if not isinstance(v, dict):
                raise ApiError(400, 'salesTax is not valid')
            mode = choice(v, 'mode', ('province', 'custom', 'none'))
            raw = v.get('taxes') or []
            if not isinstance(raw, list) or len(raw) > 5 or not all(isinstance(t, dict) for t in raw):
                raise ApiError(400, 'A restaurant can charge up to five taxes')
            taxes = []
            for t in raw:
                name = text(t, 'name', 24, required=True)
                if any(c in name for c in '|;:') or name.lower() in (x['name'].lower() for x in taxes):
                    raise ApiError(400, f'"{name}" is used twice or holds a character that is not allowed (| ; :)')
                taxes.append({'name': name, 'rate': round(number(t, 'rate', 0, 100), 3), 'appliesTo': choice(t, 'appliesTo', ('all', 'food', 'alcohol'))})
            if mode == 'custom' and not taxes:
                raise ApiError(400, 'Add at least one tax, or choose "No sales tax"')
            patch[key] = {'mode': mode, 'taxes': taxes}
        elif key == 'payrollTax':
            # only the figures the restaurant changed; anything absent uses the built-in table
            v = body[key]
            if not isinstance(v, dict) or not set(v) <= set(_PAYROLL_TAX):
                raise ApiError(400, 'payrollTax is not valid')
            patch[key] = {k: number(v, k, 0, _PAYROLL_TAX[k]) for k in v if v[k] is not None}
        elif key == 'booking':
            patch[key] = clean_booking(body[key], state.booking_of(user.restaurant))
        elif key == 'ordering':
            patch[key] = clean_ordering(body[key], state.ordering_of(user.restaurant))
        elif key == 'terminal':
            if not isinstance(body[key], dict):
                raise ApiError(400, 'terminal is not valid')
            patch[key] = {'mode': choice(body[key], 'mode', ('standalone', *cardterm.DRIVERS, 'bridge', 'simulated'))}
        elif key == 'tipPresets':
            v = body[key]
            if not isinstance(v, list) or len(v) != 3:
                raise ApiError(400, 'tipPresets is not valid')
            patch[key] = [number({'x': x}, 'x', 0, 50) for x in v]
        else:
            raise ApiError(400, f'Unknown setting: {key}')
    with transaction.atomic():
        r = lock(user)
        r.settings = {**DEFAULT_SETTINGS, **r.settings, **patch}
        r.name = r.settings['restaurantName']
        r.save(update_fields=['settings', 'name'])
        return {**state.settings_payload(r, user), 'versions': bump(r, 'settings')}


# ---- staff and roles -------------------------------------------------------------------------

def team_reply(r, user, **extra):
    user = User.objects.select_related('role', 'restaurant').get(pk=user.pk)
    return {**state.team_payload(r, user, state.today_of(r)), **extra}


def other_active_owner(r, member):
    return User.objects.filter(restaurant_id=r.id, role__is_owner=True, status='active').exclude(pk=member.pk).exists()


@endpoint('PATCH', 'DELETE', perm='manageStaff')
def edit_staff(request, user, body, uid):
    """
    Approve someone who joined with the restaurant ID by giving them a role, change a role, pay
    or status, or remove a person from the restaurant.
    """
    with transaction.atomic():
        r = lock(user)
        member = User.objects.select_related('role').filter(pk=uid, restaurant_id=r.id).exclude(status='removed').first() if str(uid).isdigit() else None
        if member is None:
            raise ApiError(404, 'Team member not found')
        if member.is_owner and not user.is_owner:
            raise ApiError(403, 'Only an owner can change an owner', 'forbidden')

        if request.method == 'DELETE':
            if member.pk == user.pk:
                raise ApiError(409, 'You cannot remove yourself')
            if member.is_owner and member.status == 'active' and not other_active_owner(r, member):
                raise ApiError(409, 'The only active owner cannot be removed', 'last_owner')
            AuthToken.objects.filter(user=member).delete()
            if member.status == 'pending':
                member.delete()  # a declined request leaves nothing behind
            else:
                member.status, member.role = 'removed', None
                member.save(update_fields=['status', 'role'])
            audit(r, user, 'staff.remove', member=member.email)
            return team_reply(r, user, versions=bump(r, 'team'))

        role = member.role
        if 'roleId' in body:
            role = Role.objects.filter(pk=body['roleId'], restaurant_id=r.id).first() if isinstance(body['roleId'], int) else None
            if role is None:
                raise ApiError(400, 'Choose a role')
            if role.is_owner and not user.is_owner:
                raise ApiError(403, 'Only an owner can make someone an owner', 'forbidden')
        status = choice(body, 'status', ('active', 'on_leave'), 'active' if member.status == 'pending' else member.status)
        if role is None:
            raise ApiError(400, 'Choose a role to give this person access')
        # the business must always keep one person who can sign in to everything
        if member.is_owner and member.status == 'active' and (not role.is_owner or status != 'active') and not other_active_owner(r, member):
            raise ApiError(409, 'The only active owner cannot be changed', 'last_owner')
        before = {'role': member.role.name if member.role_id else '', 'status': member.status, 'rate': member.rate}
        member.role, member.status = role, status
        if 'name' in body:
            member.name = text(body, 'name', 80, required=True)
        if 'payType' in body:
            member.pay_type = choice(body, 'payType', ('hourly', 'salary'))
        if 'salaryPer' in body:
            member.salary_per = choice(body, 'salaryPer', tuple(state.SALARY_PER))
        if 'rate' in body:
            member.rate = number(body, 'rate', 0, 10000000)
        if 'phone' in body:
            member.phone = text(body, 'phone', 30)
        for key, field in (('taxClaimFed', 'tax_claim_fed'), ('taxClaimProv', 'tax_claim_prov')):
            if key in body:
                setattr(member, field, None if body[key] is None else number(body, key, 0, 1000000))
        if 'extraTax' in body:
            member.extra_tax = number(body, 'extraTax', 0, 100000)
        for key, field in (('cppExempt', 'cpp_exempt'), ('eiExempt', 'ei_exempt')):
            if key in body:
                setattr(member, field, body[key] is True)
        if 'hue' in body:
            member.hue = number(body, 'hue', 0, 360, integer=True)
        if body.get('hireDate'):
            try:
                member.hire_date = date.fromisoformat(body['hireDate'])
            except (ValueError, TypeError):
                raise ApiError(400, 'Invalid hire date')
        member.save()
        if status != 'active':
            AuthToken.objects.filter(user=member).delete()
        audit(r, user, 'staff.update', member=member.email, before=before, after={'role': role.name, 'status': status, 'rate': member.rate})
        return team_reply(r, user, versions=bump(r, 'team'))


def _role_fields(body):
    screens = body.get('screens')
    perms = body.get('permissions')
    if not isinstance(screens, list) or not isinstance(perms, list):
        raise ApiError(400, 'Invalid role')
    return [s for s in SCREENS if s in screens], [p for p in PERMISSIONS if p in perms]


@endpoint('POST')
def create_role(request, user, body):
    if not user.is_owner:
        raise ApiError(403, 'Only the owner can define roles', 'forbidden')
    name = text(body, 'name', 40, required=True)
    screens, perms = _role_fields(body)
    with transaction.atomic():
        r = lock(user)
        if Role.objects.filter(restaurant_id=r.id, name__iexact=name).exists():
            raise ApiError(409, 'A role with this name already exists')
        Role.objects.create(restaurant_id=r.id, name=name, screens=screens, permissions=perms, sort=Role.objects.filter(restaurant_id=r.id).count())
        audit(r, user, 'role.create', role=name)
        return team_reply(r, user, versions=bump(r, 'team'))


@endpoint('PUT', 'DELETE')
def edit_role(request, user, body, rid):
    if not user.is_owner:
        raise ApiError(403, 'Only the owner can define roles', 'forbidden')
    with transaction.atomic():
        r = lock(user)
        role = Role.objects.filter(pk=rid, restaurant_id=r.id).first()
        if role is None:
            raise ApiError(404, 'Role not found')
        if role.is_owner:
            raise ApiError(409, 'The owner role always has full access and cannot be changed')
        if request.method == 'DELETE':
            if User.objects.filter(role=role).exclude(status='removed').exists():
                raise ApiError(409, 'Move the people who hold this role to another role first', 'in_use')
            role.delete()
            audit(r, user, 'role.delete', role=role.name)
        else:
            name = text(body, 'name', 40, required=True)
            if Role.objects.filter(restaurant_id=r.id, name__iexact=name).exclude(pk=role.pk).exists():
                raise ApiError(409, 'A role with this name already exists')
            role.name = name
            role.screens, role.permissions = _role_fields(body)
            role.save()
            audit(r, user, 'role.update', role=name, screens=role.screens, permissions=role.permissions)
        return team_reply(r, user, versions=bump(r, 'team'))


@endpoint('POST')
def regenerate_join_code(request, user, body):
    """Replace the restaurant ID, e.g. after it was shared with the wrong person. The old one stops working."""
    if not user.is_owner:
        raise ApiError(403, 'Only the owner can change the restaurant ID', 'forbidden')
    with transaction.atomic():
        r = lock(user)
        r.join_code = new_join_code()
        r.save(update_fields=['join_code'])
        audit(r, user, 'restaurant.new_join_code')
        return team_reply(r, user, versions=bump(r, 'team'))


# ---- passwords -------------------------------------------------------------------------------

# no 0/O, 1/l/I — a temporary password is read out or copied by hand
_TEMP_ALPHABET = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789'


@endpoint('POST', perm='resetPasswords')
def reset_password(request, user, body, uid):
    """
    An owner or manager sets a team member's password: one they type, or (when none is sent) a
    generated one shown once on the manager's screen. The person is signed out everywhere and,
    unless `mustChange` is false, must choose their own password at next sign-in.
    """
    throttle(f'pwreset:{user.id}', 30, 600)
    with transaction.atomic():
        r = lock(user)
        member = User.objects.select_related('role').filter(pk=uid, restaurant_id=r.id).exclude(status='removed').first() if str(uid).isdigit() else None
        if member is None:
            raise ApiError(404, 'Team member not found')
        if member.pk == user.pk:
            raise ApiError(409, 'Use "Change password" for your own account')
        if member.is_owner and not user.is_owner:
            raise ApiError(403, "Only an owner can reset an owner's password", 'forbidden')
        if body.get('password') is None:
            password = ''.join(secrets.choice(_TEMP_ALPHABET) for _ in range(12))
        else:
            password = clean_password(body, member)
        member.set_password(password)
        member.must_change_password = body.get('mustChange', True) is not False
        member.save(update_fields=['password', 'must_change_password'])
        AuthToken.objects.filter(user=member).delete()
        audit(r, user, 'staff.password_reset', member=member.email, typed=body.get('password') is not None)
    return {'password': password}


@endpoint('POST', active=False)
def change_password(request, user, body):
    """Anyone signed in changes their own password. Other devices signed in to the account are signed out."""
    throttle(f'pw:{user.id}', 10, 300)
    current = body.get('current')
    if not isinstance(current, str) or not check_password(current, user.password):
        raise ApiError(400, 'Your current password is incorrect', 'bad_password')
    new = clean_password(body, user)
    if new == current:
        raise ApiError(400, 'Choose a password different from the current one')
    user.set_password(new)
    user.must_change_password = False
    user.save(update_fields=['password', 'must_change_password'])
    AuthToken.objects.filter(user=user).exclude(key=token_key(request)).delete()
    return {'user': state.me_json(user)}


@endpoint('POST', active=False)
def tour_done(request, user, body):
    """The new-staff walk-through was finished or skipped: do not show it again on any device."""
    if not user.tour_seen:
        user.tour_seen = True
        user.save(update_fields=['tour_seen'])
    return {'user': state.me_json(user)}


# ---- messages --------------------------------------------------------------------------------

def mail_reply(user, touched=()):
    """Advance the message-box counter of everyone whose box changed, and answer with the caller's box."""
    User.objects.filter(pk__in={user.pk, *touched}).update(v_mail=F('v_mail') + 1)
    user.refresh_from_db(fields=['v_mail'])
    return {**state.mail_payload(user), 'versions': {'mail': user.v_mail}}


@endpoint('POST')
def send_message(request, user, body):
    """Send a note to one or more colleagues in the same restaurant."""
    throttle(f'mail:{user.id}', 30, 60)
    mid = as_uuid(body.get('id'))
    subject = text(body, 'subject', 120, required=True)
    content = text(body, 'body', 5000, required=True)
    to = body.get('to')
    if not isinstance(to, list) or not 1 <= len(to) <= 500 or not all(str(x).isdigit() for x in to):
        raise ApiError(400, 'Choose who to send this to')
    wanted = {int(x) for x in to}
    people = set(User.objects.filter(restaurant_id=user.restaurant_id, id__in=wanted, status__in=('active', 'on_leave')).values_list('id', flat=True))
    if people != wanted:
        raise ApiError(400, 'Someone you chose is no longer on the team')
    now = state.now_ms()
    try:
        with transaction.atomic():
            m = Message.objects.create(id=mid, restaurant_id=user.restaurant_id, sender=user, subject=subject, body=content, created_at=now)
            MessageRecipient.objects.bulk_create([MessageRecipient(message=m, user_id=uid, at=now) for uid in sorted(people)])
            return mail_reply(user, people)
    except IntegrityError:
        raise ApiError(409, 'This message was already sent')


@endpoint('POST')
def read_message(request, user, body, mid):
    with transaction.atomic():
        if not MessageRecipient.objects.filter(message_id=as_uuid(mid), user=user, read_at__isnull=True).update(read_at=state.now_ms()):
            return state.mail_payload(user)
        return mail_reply(user)


@endpoint('DELETE')
def delete_message(request, user, body, mid):
    """Remove a message from the caller's own box. Other people keep their copy."""
    mid = as_uuid(mid)
    with transaction.atomic():
        MessageRecipient.objects.filter(message_id=mid, user=user).update(deleted=True)
        Message.objects.filter(pk=mid, sender=user).update(sender_deleted=True)
        # nobody has it any more: drop the row
        if not MessageRecipient.objects.filter(message_id=mid, deleted=False).exists():
            Message.objects.filter(pk=mid, sender_deleted=True, restaurant_id=user.restaurant_id).delete()
        return mail_reply(user)


# ---- attendance ------------------------------------------------------------------------------

def period_locked(r, day):
    """Has the pay period this day falls in been approved? (Keys are ISO dates, so they sort as dates.)"""
    run = PayrollRun.objects.filter(restaurant_id=r.id, period_key__lte=state.iso(day)).order_by('-period_key').values_list('period_key', 'period_end').first()
    return bool(run) and day <= state.run_end(*run)


@endpoint('POST', perm='markAttendance')
def mark_attendance(request, user, body):
    """
    A manager records a team member's attendance when they arrive or leave. Staff cannot clock
    themselves in: there is no PIN pad, only this manager action.
    """
    action = choice(body, 'action', ('in', 'out', 'absent', 'leave'))
    with transaction.atomic():
        r = lock(user)
        emp = User.objects.filter(pk=body.get('employeeId'), restaurant_id=r.id, status='active').first() if str(body.get('employeeId', '')).isdigit() else None
        if emp is None:
            raise ApiError(404, 'Team member not found')
        now = state.local_now(r)
        today, now_min = now.date(), now.hour * 60 + now.minute
        if period_locked(r, today):
            raise ApiError(409, 'This pay period has been approved. Its timesheets are locked.', 'locked')
        mine = list(Attendance.objects.filter(restaurant_id=r.id, employee=emp, date__gte=today - timedelta(days=1)))
        # the shift to close: one opened today, or last night's still running past midnight
        running = next(
            (a for a in mine if a.clock_in is not None and a.clock_out is None
             and (a.date == today or (now_min < a.clock_in and now_min + 1440 - a.clock_in <= state.MAX_SHIFT_MIN))),
            None,
        )
        first = emp.name.split(' ')[0]
        if action == 'out':
            if running is None:
                raise ApiError(409, f'{first} is not clocked in', 'not_in')
            running.clock_out, running.marked_by = now_min, user
            running.save(update_fields=['clock_out', 'marked_by'])
        elif action == 'in':
            if running:
                raise ApiError(409, f'{first} is already clocked in', 'already_in')
            planned = next((a for a in mine if a.date == today and a.clock_in is None and a.status == 'scheduled'), None)
            if planned:
                late = now_min > planned.sched_start + r.settings.get('lateGraceMin', 5)
                planned.clock_in, planned.status, planned.marked_by = now_min, 'late' if late else 'present', user
                planned.save(update_fields=['clock_in', 'status', 'marked_by'])
            else:
                again = any(a.date == today and a.clock_in is not None for a in mine)
                Attendance.objects.create(
                    restaurant_id=r.id, employee=emp, date=today, sched_start=now_min, sched_end=min(now_min + 480, 1439), clock_in=now_min,
                    status='present', note='Second shift' if again else '', marked_by=user,
                )
        else:
            if any(a.date == today and a.clock_in is not None for a in mine):
                raise ApiError(409, f'{first} has already worked today — edit the shift instead', 'already_in')
            rec = next((a for a in mine if a.date == today), None) or Attendance(restaurant_id=r.id, employee=emp, date=today, sched_start=540, sched_end=1020)
            rec.status, rec.clock_in, rec.clock_out, rec.marked_by = action, None, None, user
            rec.save()
        audit(r, user, f'attendance.{action}', employee=emp.email, at=now_min)
        return team_reply(r, user, versions=bump(r, 'team'))


@endpoint('POST', perm='editAttendance')
def approve_attendance(request, user, body):
    ids = body.get('ids')
    if not isinstance(ids, list) or len(ids) > 2000:
        raise ApiError(400, 'Invalid list')
    ids = [as_uuid(i) for i in ids]
    with transaction.atomic():
        r = lock(user)
        Attendance.objects.filter(restaurant_id=r.id, id__in=ids).update(approved=True)
        audit(r, user, 'attendance.approve', count=len(ids))
        return team_reply(r, user, versions=bump(r, 'team'))


@endpoint('PATCH', perm='editAttendance')
def edit_attendance(request, user, body, aid):
    """Correct a shift. Refused once the pay period it belongs to has been approved."""
    status = choice(body, 'status', ('present', 'late', 'absent', 'leave', 'scheduled'))

    def minute(key):
        return None if body.get(key) is None else number(body, key, 0, 1439, integer=True)

    clock_in, clock_out = minute('clockIn'), minute('clockOut')
    with transaction.atomic():
        r = lock(user)
        rec = Attendance.objects.filter(pk=as_uuid(aid), restaurant_id=r.id).first()
        if rec is None:
            raise ApiError(404, 'Shift not found')
        if period_locked(r, rec.date):
            raise ApiError(409, 'This pay period has been approved. Its timesheets are locked.', 'locked')
        before = {'status': rec.status, 'in': rec.clock_in, 'out': rec.clock_out}
        if status in ('present', 'late'):
            if clock_in is None:
                raise ApiError(400, 'Enter the clock-in time.')
            if clock_out is None and rec.date < state.today_of(r):
                raise ApiError(400, 'Enter the clock-out time.')
            if clock_out is not None:
                span = (clock_out - clock_in + 1440) % 1440
                if span == 0 or span > state.MAX_SHIFT_MIN:
                    raise ApiError(400, f'A shift must be between 1 minute and {state.MAX_SHIFT_MIN // 60} hours long.')
            # on time or late is worked out from the punch, so it can never disagree with the clock-in
            status = 'late' if clock_in > rec.sched_start + r.settings.get('lateGraceMin', 5) else 'present'
        else:
            clock_in = clock_out = None
        rec.status, rec.clock_in, rec.clock_out = status, clock_in, clock_out
        rec.note = text(body, 'note', 200)
        rec.approved = status != 'scheduled'
        rec.marked_by = user
        rec.save()
        audit(r, user, 'attendance.edit', shift=str(rec.id), before=before, after={'status': status, 'in': clock_in, 'out': clock_out})
        return team_reply(r, user, versions=bump(r, 'team'))


@endpoint('PUT', screens=('payroll',), perm='viewAllPay')
def set_payroll_run(request, user, body, key):
    """Approve a finished pay period (storing its figures and locking its timesheets), then mark it paid."""
    status = choice(body, 'status', ('approved', 'paid'))
    try:
        start = date.fromisoformat(key)
    except ValueError:
        raise ApiError(400, 'Invalid pay period')
    with transaction.atomic():
        r = lock(user)
        run = PayrollRun.objects.filter(restaurant_id=r.id, period_key=key).first()
        if run is None:
            # a new run must be a whole, finished period under the pay frequency in force today
            first, last = state.period_of(r, start)
            if first != start:
                raise ApiError(400, 'Invalid pay period')
            if last >= state.today_of(r):
                raise ApiError(409, 'This pay period has not ended yet')
            # after a change of pay frequency a new period may reach into days that were already paid
            for k, e in PayrollRun.objects.filter(restaurant_id=r.id, period_key__lte=state.iso(last)).values_list('period_key', 'period_end'):
                if state.run_end(k, e) >= first:
                    raise ApiError(409, 'Part of this period was already approved under the previous pay schedule', 'overlap')
            lines = body.get('lines')
            if not isinstance(lines, list) or not lines or len(lines) > 1000:
                raise ApiError(400, 'A pay run needs its pay lines')
            run = PayrollRun(restaurant_id=r.id, period_key=key, period_end=last, lines=lines)
        elif run.status == 'paid' or status == 'approved':
            raise ApiError(409, 'This pay period has already been ' + run.status)
        run.status, run.at, run.approved_by = status, state.now_ms(), user
        run.save()
        audit(r, user, f'payroll.{status}', period=key)
        return team_reply(r, user, versions=bump(r, 'team'))
