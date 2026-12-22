"""
What a device is sent: the JSON shape of every record, the per-area payloads used by both the
first load and the live sync, and the daily sales roll-up.

Lists are read with .values() and mapped straight to dicts — no model instances are built on
the hot path.
"""
import calendar
import hashlib
import hmac
import json
import secrets
import time
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q, Sum

from . import cardterm

from .models import (
    DEFAULT_BOOKING, DEFAULT_ORDERING, DEFAULT_SETTINGS, PROVIDERS, Attendance, Channel, Customer, DailySales, InventoryItem, MenuItem, Message, MessageRecipient, Order, PayrollRun, Reservation, Restaurant, Role, Table, User, WaitlistEntry, WebOrder,
)
from .models import new_key
from .tax import calc_totals, round2, tax_code

DOMAINS = ('service', 'floor', 'menu', 'inventory', 'team', 'guests', 'settings')
ACTIVE_KITCHEN = ('new', 'preparing', 'ready')
BREAK_AFTER_MIN = 5 * 60
MAX_SHIFT_MIN = 16 * 60
ATTENDANCE_DAYS = 62  # four bi-weekly pay periods and a little more
HISTORY_DAYS = 90
MAIL_LIMIT = 200  # newest messages kept on a device, per box
_PAY_ANCHOR = date(2026, 1, 5)  # a Monday; pay periods are the two weeks from it (src/lib/payroll.ts)


# ---- time ------------------------------------------------------------------------------------

@lru_cache(maxsize=64)
def _zone(name):
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo('America/Toronto')


def now_ms():
    return int(time.time() * 1000)


def local_now(r):
    return datetime.now(_zone(r.timezone))


def today_of(r):
    return local_now(r).date()


def local_of_ms(r, ms):
    return datetime.fromtimestamp(ms / 1000, _zone(r.timezone))


PAY_FREQUENCIES = {'Weekly': 52, 'Bi-weekly': 26, 'Semi-monthly': 24, 'Monthly': 12}
SALARY_PER = {'year': 1, 'month': 12, 'week': 52}


def period_of(r, d):
    """(first day, last day) of the pay period a date belongs to, under the restaurant's pay frequency (src/lib/payroll.ts)."""
    freq = r.settings.get('payFrequency', 'Bi-weekly')
    if freq == 'Monthly':
        return d.replace(day=1), d.replace(day=calendar.monthrange(d.year, d.month)[1])
    if freq == 'Semi-monthly':
        if d.day <= 15:
            return d.replace(day=1), d.replace(day=15)
        return d.replace(day=16), d.replace(day=calendar.monthrange(d.year, d.month)[1])
    length = 7 if freq == 'Weekly' else 14
    anchor = _PAY_ANCHOR + timedelta(days=(int(r.settings.get('payWeekStart', 1)) - 1) % 7)
    start = anchor + timedelta(days=((d - anchor).days // length) * length)
    return start, start + timedelta(days=length - 1)


def run_end(key, end):
    """Last day of an approved run; runs stored before periods could vary were always two weeks."""
    return end or date.fromisoformat(key) + timedelta(days=13)


def daily_salary(r, pay_type_rate, salary_per):
    """What one working day of a salaried person costs."""
    work_days = max(1, min(7, int(r.settings.get('workDaysPerWeek', 5))))
    return pay_type_rate * SALARY_PER.get(salary_per, 1) / (work_days * 52)


def versions_of(r, user):
    """Change counters a device compares against: one per area of the restaurant, plus this person's message box."""
    return {**{d: getattr(r, f'v_{d}') for d in DOMAINS}, 'mail': user.v_mail}


@lru_cache(maxsize=1)
def starter():
    """Sample menu, floor plan and stock list a new restaurant starts with, plus the modifier catalogue."""
    return json.loads((Path(__file__).parent / 'data' / 'starter.json').read_text(encoding='utf-8'))


# ---- record shapes (keys match src/types.ts) -------------------------------------------------

def iso(d):
    return d.isoformat() if d else ''


def order_json(o):
    out = {
        'id': str(o['id']),
        'number': o['number'],
        'type': o['type'],
        'source': o['source'],
        'tableId': o['table_code'],
        'guests': o['guests'],
        'serverId': str(o['server_id']) if o['server_id'] else '',
        'customerName': o['customer_name'],
        'customerId': str(o['customer_id']) if o['customer_id'] else None,
        'lines': o['lines'],
        'status': o['status'],
        'kitchen': o['kitchen'],
        'createdAt': o['created_at'],
        'sentAt': o['sent_at'],
        'paidAt': o['paid_at'],
        'discount': o['discount'],
        'payments': o['payments'],
        'tip': o['tip'],
    }
    if o['province']:
        out['province'] = o['province']
    if o.get('ext'):
        out['ext'] = o['ext']
    return out


def table_json(t):
    return {
        'id': t['code'],
        'name': t['code'],
        'seats': t['seats'],
        'zone': t['zone'],
        'shape': t['shape'],
        'status': t['status'],
        'orderId': str(t['order_id']) if t['order_id'] else None,
        'seatedAt': t['seated_at'],
        # what the table's printed QR code holds (/t/<qr>)
        'qr': t['qr_key'],
    }


def menu_json(m):
    return {
        'id': str(m['id']),
        'name': m['name'],
        'category': m['category'],
        'price': m['price'],
        'cost': m['cost'],
        'emoji': m['emoji'],
        'photo': m.get('photo') or None,
        'taxClass': m['tax_class'],
        'station': m['station'],
        'description': m['description'],
        'modifierGroups': m['modifier_groups'],
        'allergens': m['allergens'],
        'dietary': m['dietary'],
        'available': m['available'],
        'popular': m['popular'],
    }


def attendance_json(a):
    return {
        'id': str(a['id']),
        'employeeId': str(a['employee_id']),
        'date': iso(a['date']),
        'schedStart': a['sched_start'],
        'schedEnd': a['sched_end'],
        'clockIn': a['clock_in'],
        'clockOut': a['clock_out'],
        'status': a['status'],
        'approved': a['approved'],
        'note': a['note'],
    }


def inventory_json(i):
    return {
        'id': str(i['id']),
        'name': i['name'],
        'category': i['category'],
        'unit': i['unit'],
        'onHand': i['on_hand'],
        'par': i['par'],
        'unitCost': i['unit_cost'],
        'supplier': i['supplier'],
        'lastCount': iso(i['last_count']),
    }


def customer_json(c):
    return {
        'id': str(c['id']),
        'name': c['name'],
        'phone': c['phone'],
        'email': c['email'],
        'visits': c['visits'],
        'spend': c['spend'],
        'points': c['points'],
        'lastVisit': iso(c['last_visit']),
        'note': c['note'],
    }


def reservation_json(x):
    return {
        'id': str(x['id']),
        'name': x['name'],
        'phone': x['phone'],
        'party': x['party'],
        'time': x['time'],
        'tableId': x['table_code'],
        'status': x['status'],
        'note': x['note'],
        'channel': x['channel'],
        'createdAt': x['created_at'],
    }


def waitlist_json(w):
    return {'id': str(w['id']), 'name': w['name'], 'party': w['party'], 'addedAt': w['added_at'], 'quoted': w['quoted'], 'phone': w['phone']}


def role_json(x):
    return {'id': x['id'], 'name': x['name'], 'isOwner': x['is_owner'], 'screens': x['screens'], 'permissions': x['permissions']}


def employee_json(u, role_names, full):
    """`full` is False for people who may not see pay or contact details of their colleagues."""
    return {
        'id': str(u['id']),
        'name': u['name'],
        'role': role_names.get(u['role_id'], ''),
        'roleId': u['role_id'],
        'payType': u['pay_type'],
        'salaryPer': u['salary_per'],
        'rate': u['rate'] if full else 0,
        'taxClaimFed': u['tax_claim_fed'] if full else None,
        'taxClaimProv': u['tax_claim_prov'] if full else None,
        'extraTax': u['extra_tax'] if full else 0,
        'cppExempt': u['cpp_exempt'] if full else False,
        'eiExempt': u['ei_exempt'] if full else False,
        'email': u['email'] if full else '',
        'phone': u['phone'] if full else '',
        'hireDate': iso(u['hire_date']),
        'status': u['status'],
        'hue': u['hue'],
    }


def me_json(user):
    return {
        'id': str(user.id),
        'name': user.name,
        'email': user.email,
        'role': user.role.name if user.role_id else '',
        'status': user.status,
        'isOwner': user.is_owner,
        'isPlatformOwner': user.is_superuser,
        'screens': user.screens(),
        'permissions': user.perms(),
        'hue': user.hue,
        'mustChangePassword': user.must_change_password,
        'tourSeen': user.tour_seen or user.is_owner or user.is_superuser,
    }


# ---- payload per area ------------------------------------------------------------------------

_ORDER_FIELDS = ('id', 'number', 'type', 'source', 'table_code', 'guests', 'server_id', 'customer_name', 'customer_id', 'lines', 'status', 'kitchen', 'created_at', 'sent_at', 'paid_at', 'discount', 'payments', 'tip', 'province', 'ext')


def tables_of(r):
    return [table_json(t) for t in Table.objects.filter(restaurant_id=r.id).values('code', 'seats', 'zone', 'shape', 'status', 'order_id', 'seated_at', 'qr_key')]


def service_payload(r, today, since=None):
    """Cheques and tables. First load: today's cheques and anything still open. After that: only what changed."""
    q = Order.objects.filter(restaurant_id=r.id)
    if since is None:
        # a ticket paid late last night may still be cooking
        q = q.filter(Q(business_day=today) | Q(status='open') | Q(business_day=today - timedelta(days=1), kitchen__in=ACTIVE_KITCHEN))
    else:
        q = q.filter(seq__gt=since)
    return {
        'orders': [order_json(o) for o in q.order_by('created_at').values(*_ORDER_FIELDS)],
        'tables': tables_of(r),
        'nextNumber': r.next_number,
        'webOrders': web_orders_of(r),
        'tableCode': table_code_of(r) if shows_table_code(r) else None,
    }


def floor_payload(r, today):
    start = int(datetime.combine(today - timedelta(days=1), datetime.min.time(), _zone(r.timezone)).timestamp() * 1000)
    return {
        'reservations': [reservation_json(x) for x in Reservation.objects.filter(restaurant_id=r.id, time__gte=start).order_by('time').values()],
        'waitlist': [waitlist_json(w) for w in WaitlistEntry.objects.filter(restaurant_id=r.id).values()],
    }


@lru_cache(maxsize=1)
def starter_categories():
    return list(dict.fromkeys(m['category'] for m in starter()['menu']))


def groups_of(r):
    """Option groups an item can offer (doneness, size, add-ons…): the restaurant's own once edited."""
    g = r.menu_setup.get('groups')
    return g if g is not None else starter()['modifierGroups']


def categories_of(r, items=None):
    """Menu categories in display order; a category an item still uses is never left out."""
    cats = list(r.menu_setup.get('categories') or starter_categories())
    used = items if items is not None else MenuItem.objects.filter(restaurant_id=r.id).values_list('category', flat=True).distinct()
    return cats + sorted(set(used) - set(cats))


def menu_payload(r):
    menu = [menu_json(m) for m in MenuItem.objects.filter(restaurant_id=r.id).order_by('sort', 'name').values()]
    return {'menu': menu, 'categories': categories_of(r, [m['category'] for m in menu]), 'modifierGroups': groups_of(r)}


def inventory_payload(r, user):
    if not user.sees('inventory', 'dashboard'):
        return {'inventory': [], 'purchaseOrders': [], 'supplierEmails': {}}
    from .extras import email_ready, po_json
    from .models import PurchaseOrder
    return {
        'inventory': [inventory_json(i) for i in InventoryItem.objects.filter(restaurant_id=r.id).values()],
        'purchaseOrders': [po_json(p) for p in PurchaseOrder.objects.filter(restaurant_id=r.id).values()[:60]],
        'supplierEmails': r.settings.get('supplierEmails') or {}, 'emailReady': email_ready(),
    }


def guests_payload(r, user):
    """Guest profiles. The floor sees who a guest is (to put them on a cheque), not what they have spent."""
    rows = Customer.objects.filter(restaurant_id=r.id).values()
    if user.sees('guests'):
        return {'customers': [customer_json(c) for c in rows]}
    if user.sees('pos', 'tables', 'orders', 'reservations'):
        return {'customers': [{**customer_json(c), 'email': '', 'spend': 0, 'points': 0} for c in rows]}
    return {'customers': []}


# ---- guests ordering on their own phones --------------------------------------------------------

WEB_ORDER_WAIT_MS = 6 * 3600000  # a request nobody answered stops being shown after this long


def ordering_of(r):
    return {**DEFAULT_ORDERING, **(r.settings.get('ordering') or {})}


def takeout_now(r, o=None, at=None):
    """
    Whether the menu link takes orders at this moment (restaurant time), until when, and when it
    next opens: {'open', 'closesAt', 'closedToday', 'next': {'inDays', 'at', 'date'}} with times in
    minutes from midnight. A closed date (a holiday) shuts that whole day; the night before still
    runs to its own closing time.
    """
    o = o or ordering_of(r)
    shut = set(o['closedDates'])
    if not o['takeout']:
        return {'open': False, 'closesAt': None, 'closedToday': False, 'next': None}
    if not o['limitHours'] and not shut:
        return {'open': True, 'closesAt': None, 'closedToday': False, 'next': None}
    at = at or local_now(r)
    minute, day = at.hour * 60 + at.minute, at.date()

    def span(offset):
        d = day + timedelta(days=offset)
        if d.isoformat() in shut:
            return None
        if not o['limitHours']:
            return 0, 1440
        h = o['hours'][(d.weekday() + 1) % 7]
        if h['closed']:
            return None
        return h['open'], h['close'] if h['close'] > h['open'] else h['close'] + 1440

    late = span(-1)  # last night's hours may still be running
    if late and minute < late[1] - 1440:
        return {'open': True, 'closesAt': late[1] - 1440, 'closedToday': False, 'next': None}
    today = span(0)
    if today and today[0] <= minute < today[1]:
        return {'open': True, 'closesAt': today[1] % 1440 if o['limitHours'] else None, 'closedToday': False, 'next': None}
    out = {'open': False, 'closesAt': None, 'closedToday': day.isoformat() in shut, 'next': None}
    for days in range(8 + len(shut)):
        s = span(days)
        if s and (days or s[0] > minute):
            out['next'] = {'inDays': days, 'at': s[0], 'date': (day + timedelta(days=days)).isoformat()}
            break
    return out


def order_code_of(r):
    """Last part of the restaurant's public menu link; made the first time it is needed."""
    if not r.order_code:
        Restaurant.objects.filter(pk=r.id, order_code__isnull=True).update(order_code=new_key(10))
        r.refresh_from_db(fields=['order_code'])
    return r.order_code


def qr_secret(r):
    """The restaurant's private signing key for table codes and guest passes; made the first time it is needed."""
    if not (r.secrets or {}).get('qrSecret'):
        with transaction.atomic():
            fresh = Restaurant.objects.select_for_update().get(pk=r.id)
            if not (fresh.secrets or {}).get('qrSecret'):
                fresh.secrets = {**(fresh.secrets or {}), 'qrSecret': secrets.token_hex(32)}
                fresh.save(update_fields=['secrets'])
            r.secrets = fresh.secrets
    return r.secrets['qrSecret']


def table_code_of(r, day=None):
    """
    The four digits a guest types before ordering from a table. Worked out from the private key
    and the date, so it changes by itself at midnight (restaurant time) and nothing has to be
    stored or printed again. 'qrSalt' moves when the restaurant asks for a new code mid-day.
    """
    key = qr_secret(r)
    msg = f'code|{r.id}|{iso(day or today_of(r))}|{(r.secrets or {}).get("qrSalt", 0)}'
    return f'{int(hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()[:12], 16) % 10000:04d}'


def shows_table_code(r):
    o = ordering_of(r)
    return o['qr'] and o['requireCode']


def web_order_json(w):
    return {
        'id': str(w['id']), 'kind': w['kind'], 'tableId': w['table_code'] or None, 'name': w['name'], 'phone': w['phone'], 'note': w['note'],
        'lines': w['lines'], 'createdAt': w['created_at'],
    }


def web_orders_of(r):
    """Guest requests still waiting for an answer."""
    q = WebOrder.objects.filter(restaurant_id=r.id, status='pending', created_at__gt=now_ms() - WEB_ORDER_WAIT_MS).order_by('created_at')
    return [web_order_json(w) for w in q.values('id', 'kind', 'table_code', 'name', 'phone', 'note', 'lines', 'created_at')]


def booking_of(r):
    """Rules of the public booking page, with defaults for anything the restaurant has not set."""
    return {**DEFAULT_BOOKING, **(r.settings.get('booking') or {})}


def booking_code_of(r):
    """Last part of the restaurant's public booking link; made the first time it is needed."""
    if not r.booking_code:
        Restaurant.objects.filter(pk=r.id, booking_code__isnull=True).update(booking_code=new_key(10))
        r.refresh_from_db(fields=['booking_code'])
    return r.booking_code


def channel_json(provider, ch):
    return {
        'provider': provider,
        'label': PROVIDERS[provider],
        'enabled': bool(ch and ch.enabled),
        'storeId': ch.store_id if ch else '',
        # address orders are sent to: /api/hooks/<provider>/<key>
        'key': ch.key if ch else None,
        'hasSecret': bool(ch and ch.secret),
        'autoAccept': bool(ch and ch.auto_accept),
        'prepMin': ch.prep_min if ch else 20,
    }


def settings_payload(r, user):
    """Settings everyone needs, plus — for people who may change settings — the connected services (never their secrets)."""
    out = {'settings': {**DEFAULT_SETTINGS, **r.settings, 'booking': booking_of(r), 'ordering': ordering_of(r)}, 'bookingCode': booking_code_of(r), 'orderCode': order_code_of(r), 'connections': None}
    # sent here as well as with the cheques: switching table ordering on must show the code at once
    out['tableCode'] = table_code_of(r) if shows_table_code(r) else None
    if user.can('manageSettings'):
        mine = {c.provider: c for c in Channel.objects.filter(restaurant_id=r.id)}
        held = r.secrets or {}
        out['connections'] = {
            'channels': [channel_json(p, mine.get(p)) for p in PROVIDERS],
            # which card processors are connected — never the credentials themselves
            'terminal': {
                **{name: {'hasKey': bool(held.get(d.secret)), 'live': bool(held.get(d.secret)) and d.live(held[d.secret])} for name, d in cardterm.DRIVERS.items()},
                # the bridge key is an address the owner hands to their own adapter, like a delivery-app order address
                'bridge': {'key': held.get('bridgeKey') or None, 'online': bool(held.get('bridgeKey')) and cache.get(f'bridge:{r.id}') is not None},
            },
            # Clover is connected by signing in at Clover, not by pasting a key: where to send the owner, and whether this system has its Clover app details
            'clover': {'ready': cardterm.clover_ready(), 'appId': cardterm.clover_config()['app_id'], 'authorizeUrl': cardterm.clover_authorize_url(), 'merchant': (held.get('cloverAuth') or {}).get('merchant') or None},
        }
    return out


def team_payload(r, user, today):
    """People, roles, timesheets and pay runs — trimmed to what this person's role may see."""
    roles = list(Role.objects.filter(restaurant_id=r.id).values('id', 'name', 'is_owner', 'screens', 'permissions'))
    names = {x['id']: x['name'] for x in roles}
    see_pay = user.can('viewAllPay') or user.can('manageStaff')
    see_all_shifts = see_pay or user.can('editAttendance') or user.can('markAttendance') or user.sees('dashboard')
    people = User.objects.filter(restaurant_id=r.id).exclude(status='removed').order_by('id').values('id', 'name', 'role_id', 'pay_type', 'salary_per', 'rate', 'email', 'phone', 'hire_date', 'status', 'hue', 'tax_claim_fed', 'tax_claim_prov', 'extra_tax', 'cpp_exempt', 'ei_exempt')
    if not user.can('manageStaff'):
        people = people.exclude(status='pending')
    shifts = Attendance.objects.filter(restaurant_id=r.id, date__gte=today - timedelta(days=ATTENDANCE_DAYS))
    if not see_all_shifts:
        shifts = shifts.filter(employee_id=user.id)
    out = {
        'user': me_json(user),
        'restaurant': {'id': r.id, 'name': r.name, 'joinCode': r.join_code if user.can('manageStaff') else None},
        'roles': [role_json(x) for x in roles],
        'employees': [employee_json(u, names, see_pay or u['id'] == user.id) for u in people],
        'attendance': [attendance_json(a) for a in shifts.order_by('date', 'sched_start').values('id', 'employee_id', 'date', 'sched_start', 'sched_end', 'clock_in', 'clock_out', 'status', 'approved', 'note')],
        'payrollRuns': {},
        'tips': {},
    }
    if see_pay:
        out['payrollRuns'] = {x['period_key']: {'status': x['status'], 'lines': x['lines'], 'at': x['at'], 'end': iso(run_end(x['period_key'], x['period_end']))} for x in PayrollRun.objects.filter(restaurant_id=r.id).values('period_key', 'period_end', 'status', 'lines', 'at')}
        # tips recorded on paid cheques, per server per day — payroll adds them to the period they fall in
        tips = {}
        rows = Order.objects.filter(restaurant_id=r.id, status='paid', business_day__gte=today - timedelta(days=ATTENDANCE_DAYS), tip__gt=0, server_id__isnull=False)
        for row in rows.values('server_id', 'business_day').annotate(t=Sum('tip')):
            tips.setdefault(str(row['server_id']), {})[iso(row['business_day'])] = round2(row['t'])
        out['tips'] = tips
    return out


def history_payload(r, user, today):
    if not user.sees('dashboard', 'reports'):
        return {'history': []}
    rows = DailySales.objects.filter(restaurant_id=r.id, date__gte=today - timedelta(days=HISTORY_DAYS), date__lt=today).order_by('date').values_list('data', flat=True)
    return {'history': list(rows)}


def mail_payload(user):
    """This person's message box: what they received and what they sent, newest first."""
    inbox = dict(MessageRecipient.objects.filter(user_id=user.id, deleted=False).order_by('-at').values_list('message_id', 'read_at')[:MAIL_LIMIT])
    sent = set(Message.objects.filter(sender_id=user.id, sender_deleted=False).order_by('-created_at').values_list('id', flat=True)[:MAIL_LIMIT])
    ids = sent | set(inbox)
    if not ids:
        return {'messages': []}
    to = {}
    for mid, uid in MessageRecipient.objects.filter(message_id__in=ids).order_by('id').values_list('message_id', 'user_id'):
        to.setdefault(mid, []).append(str(uid))
    return {'messages': [
        {
            'id': str(m['id']), 'fromId': str(m['sender_id']), 'toIds': to.get(m['id'], []), 'subject': m['subject'], 'body': m['body'], 'at': m['created_at'],
            'inbox': m['id'] in inbox, 'sent': m['id'] in sent, 'read': m['id'] not in inbox or inbox[m['id']] is not None,
        }
        for m in Message.objects.filter(id__in=ids).order_by('-created_at').values('id', 'sender_id', 'subject', 'body', 'created_at')
    ]}


def domain_payload(domain, r, user, today, since=None):
    if domain == 'service':
        return service_payload(r, today, since)
    if domain == 'floor':
        return floor_payload(r, today)
    if domain == 'menu':
        return menu_payload(r)
    if domain == 'inventory':
        return inventory_payload(r, user)
    if domain == 'team':
        return team_payload(r, user, today)
    if domain == 'guests':
        return guests_payload(r, user)
    return settings_payload(r, user)


def bootstrap(user):
    """Everything a device needs after sign-in, in one response."""
    if user.is_superuser:
        return {'user': me_json(user), 'platform': True}
    r = user.restaurant
    if user.status != 'active' or not user.role_id:
        # joined with the restaurant ID but not given a role yet (or on leave): nothing to show
        return {'user': me_json(user), 'restaurant': {'id': r.id, 'name': r.name, 'joinCode': None}}
    today = today_of(r)
    ensure_history(r, today)
    data = {'day': iso(today), 'serverTime': now_ms(), 'timezone': r.timezone, 'versions': versions_of(r, user)}
    for d in DOMAINS:
        data.update(domain_payload(d, r, user, today))
    data.update(history_payload(r, user, today))
    data.update(mail_payload(user))
    return data


# ---- daily roll-up ---------------------------------------------------------------------------

def worked_hours(clock_in, clock_out, unpaid_break):
    """Paid hours on a finished shift (src/lib/payroll.ts)."""
    if clock_in is None or clock_out is None:
        return 0
    raw = clock_out - clock_in
    if raw < 0:
        raw += 24 * 60
    if raw > MAX_SHIFT_MIN:
        return 0
    brk = max(0, unpaid_break) if raw > BREAK_AFTER_MIN else 0
    return max(0, (raw - brk) / 60)


def aggregate_day(r, day):
    """Roll one business day's paid cheques into the DaySales shape used by the dashboard and reports."""
    cat_of = {str(i): c for i, c in MenuItem.objects.filter(restaurant_id=r.id).values_list('id', 'category')}
    province = tax_code(r.settings)
    out = {
        'date': iso(day), 'net': 0.0, 'orders': 0, 'guests': 0, 'tips': 0.0, 'labour': 0.0,
        'byCategory': {}, 'byHour': [0.0] * 24, 'byPayment': {}, 'byType': {'dine-in': 0.0, 'takeout': 0.0, 'delivery': 0.0},
    }
    rows = Order.objects.filter(restaurant_id=r.id, business_day=day, status='paid').values('lines', 'discount', 'payments', 'tip', 'province', 'guests', 'type', 'paid_at', 'created_at')
    for o in rows:
        t = calc_totals(o['lines'], o['discount'], o['province'] or province)
        out['net'] += t['net']
        out['orders'] += 1
        out['guests'] += o['guests']
        out['tips'] += o['tip']
        out['byHour'][local_of_ms(r, o['paid_at'] or o['created_at']).hour] += t['net']
        out['byType'][o['type']] = out['byType'].get(o['type'], 0) + t['net']
        for p in o['payments']:
            out['byPayment'][p['method']] = out['byPayment'].get(p['method'], 0) + p['amount']
        f = t['net'] / t['subtotal'] if t['subtotal'] > 0 else 1
        for line in o['lines']:
            c = cat_of.get(line.get('itemId'), 'Other')
            out['byCategory'][c] = out['byCategory'].get(c, 0) + line['unitPrice'] * line['qty'] * f
    unpaid_break = r.settings.get('unpaidBreakMin', 30)
    shifts = Attendance.objects.filter(restaurant_id=r.id, date=day, clock_in__isnull=False).values('clock_in', 'clock_out', 'employee__pay_type', 'employee__rate', 'employee__salary_per')
    for a in shifts:
        if a['employee__pay_type'] == 'salary':
            out['labour'] += daily_salary(r, a['employee__rate'], a['employee__salary_per'])
        else:
            out['labour'] += worked_hours(a['clock_in'], a['clock_out'], unpaid_break) * a['employee__rate']
    for k in ('net', 'tips', 'labour'):
        out[k] = round2(out[k])
    out['byHour'] = [round2(v) for v in out['byHour']]
    for k in ('byCategory', 'byPayment', 'byType'):
        out[k] = {name: round2(v) for name, v in out[k].items()}
    return out


def rollup_day(r, day):
    DailySales.objects.update_or_create(restaurant_id=r.id, date=day, defaults={'data': aggregate_day(r, day)})


def ensure_history(r, today):
    """Roll up every finished business day that has not been rolled up yet. Usually a no-op."""
    yesterday = today - timedelta(days=1)
    if r.history_through and r.history_through >= yesterday:
        return
    q = Order.objects.filter(restaurant_id=r.id, status='paid', business_day__lt=today)
    if r.history_through:
        q = q.filter(business_day__gt=r.history_through)
    for day in q.values_list('business_day', flat=True).distinct():
        rollup_day(r, day)
    Restaurant.objects.filter(pk=r.id).update(history_through=yesterday)
    r.history_through = yesterday
