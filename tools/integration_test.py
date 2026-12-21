"""
Integration test of the running system: every request goes to the front end's address and through
its /api link to the Django server, exactly as a browser's requests do.

    python tools/integration_test.py [--base http://127.0.0.1:5173] [--platform-email … --platform-password …]

It signs up two brand-new restaurants (so the data already in the database is not touched), walks
through a working day on them and prints one line per check. Afterwards, remove what it made with
    python manage.py shell -c "from core.models import Restaurant; Restaurant.objects.filter(name__startswith='IT ').delete()"
Exit code 0 means every check passed.
"""
import argparse
import json
import secrets
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.tax import balance_due, calc_totals  # noqa: E402  (plain arithmetic, no Django needed)

args = argparse.ArgumentParser()
args.add_argument('--base', default='http://127.0.0.1:5173')
args.add_argument('--platform-email', default='')
args.add_argument('--platform-password', default='')
opt = args.parse_args()
API = opt.base.rstrip('/') + '/api/'
PW = 'correct-horse-9'
RUN = secrets.token_hex(3)
passed, failed = 0, []


def call(method, path, body=None, token=None, raw=False):
    req = urllib.request.Request((opt.base.rstrip('/') + path) if raw else API + path, method=method.upper(), data=json.dumps(body).encode() if body is not None else None)
    if body is not None:
        req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', f'Bearer {token}')
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            data = res.read()
            return res.status, (data.decode() if raw else json.loads(data) if data else None)
    except urllib.error.HTTPError as e:
        data = e.read()
        try:
            return e.code, json.loads(data) if data else None
        except ValueError:
            return e.code, None


class Who:
    def __init__(self, token=None, uid=None):
        self.token, self.id = token, uid

    def call(self, method, path, body=None):
        return call(method, path, body, self.token)

    def ok(self, method, path, body=None):
        status, data = self.call(method, path, body)
        if status != 200:
            raise AssertionError(f'{method.upper()} {path} -> {status} {data}')
        return data


def check(name, cond, detail=''):
    global passed
    if cond:
        passed += 1
        print(f'  ok    {name}')
    else:
        failed.append(name)
        print(f'  FAIL  {name}  {detail}')


def section(title, fn):
    print(f'\n{title}')
    try:
        fn()
    except Exception as e:  # one broken area must not hide the others
        failed.append(f'{title}: {e}')
        print(f'  FAIL  {title} stopped: {e}')


anon = Who()
S = {}  # shared between sections


def accounts():
    data = anon.ok('post', 'auth/register-restaurant', {'restaurantName': f'IT Bistro {RUN}', 'name': 'Ivy Owner', 'email': f'owner-{RUN}@it.example', 'password': PW, 'timezone': 'America/Toronto'})
    S['owner'] = owner = Who(data['token'], data['user']['id'])
    S['code'] = data['restaurant']['joinCode']
    S['roles'] = {r['name']: r['id'] for r in data['roles']}
    S['menu'] = {m['name']: m for m in data['menu']}
    S['boot'] = data
    check('restaurant signs up and gets an ID, menu and floor plan', S['code'].startswith('R-') and len(data['menu']) > 10 and len(data['tables']) > 5)
    check('weak password is refused', anon.call('post', 'auth/register-restaurant', {'restaurantName': 'X', 'name': 'X', 'email': f'x-{RUN}@it.example', 'password': '12345678'})[0] == 400)
    check('wrong restaurant ID is refused', anon.call('post', 'auth/join', {'restaurantId': 'R-AAAA-BBBB-CCCC', 'name': 'X', 'email': f'y-{RUN}@it.example', 'password': PW})[0] == 404)
    for name, role in (('Mia', 'Manager'), ('Sam', 'Server'), ('Carl', 'Cook')):
        j = anon.ok('post', 'auth/join', {'restaurantId': S['code'], 'name': name, 'email': f'{name.lower()}-{RUN}@it.example', 'password': PW})
        S[role] = Who(j['token'], j['user']['id'])
    cook = S['Cook']
    b = cook.ok('get', 'bootstrap')
    check('new staff wait with no screens until approved', b['user']['status'] == 'pending' and b['user']['screens'] == [] and 'orders' not in b)
    check('owner is told someone is waiting', any(e['status'] == 'pending' for e in owner.ok('get', 'bootstrap')['employees']))
    for role in ('Manager', 'Server', 'Cook'):
        owner.ok('patch', f'staff/{S[role].id}', {'roleId': S['roles'][role]})
    check('cook sees only kitchen screens', cook.ok('get', 'bootstrap')['user']['screens'] == ['kitchen', 'attendance', 'messages'])
    check('server cannot change settings', S['Server'].call('patch', 'settings', {'province': 'BC'})[0] == 403)
    check('manager cannot define roles', S['Manager'].call('post', 'roles', {'name': 'Boss', 'screens': ['settings'], 'permissions': []})[0] == 403)
    login = anon.ok('post', 'auth/login', {'email': f'OWNER-{RUN}@it.example', 'password': PW})
    extra = Who(login['token'])
    extra.ok('post', 'auth/logout')
    check('sign-in, sign-out, and a signed-out token is dead', extra.call('get', 'bootstrap')[0] == 401)
    check('wrong password is refused', anon.call('post', 'auth/login', {'email': f'owner-{RUN}@it.example', 'password': 'nope-nope-1'})[0] == 401)


def line(name, qty=1):
    return {'id': uuid.uuid4().hex[:10], 'itemId': S['menu'][name]['id'], 'qty': qty, 'modifiers': [], 'note': ''}


def service():
    owner, server, cook, manager = S['owner'], S['Server'], S['Cook'], S['Manager']
    table = S['boot']['tables'][0]['id']
    boot = server.ok('get', 'bootstrap')
    v = ','.join(f'{k}:{n}' for k, n in boot['versions'].items())
    check('nothing changed -> sync answers with nothing', server.call('get', f'sync?day={boot["day"]}&v={v}')[0] == 204)
    oid = str(uuid.uuid4())
    check('cook cannot ring an order', cook.call('put', f'orders/{oid}', {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': None, 'lines': [line('Classic Poutine')]})[0] == 403)
    data = server.ok('put', f'orders/{oid}', {'type': 'dine-in', 'tableId': table, 'guests': 2, 'customerName': 'Rosa', 'discount': None, 'lines': [line('Classic Poutine', 2)]})
    o = data['orders'][0]
    check('dine-in order is priced by the server and seats the table', o['lines'][0]['unitPrice'] == S['menu']['Classic Poutine']['price'] and next(t for t in data['tables'] if t['id'] == table)['status'] == 'occupied')
    status, delta = cook.call('get', f'sync?day={boot["day"]}&v={v}')
    check('another device receives only the new order', status == 200 and [x['id'] for x in delta['orders']] == [oid] and 'menu' not in delta)
    other = str(uuid.uuid4())
    check('a second cheque cannot take a busy table', server.call('put', f'orders/{other}', {'type': 'dine-in', 'tableId': table, 'guests': 1, 'customerName': '', 'discount': None, 'lines': [line('Classic Poutine')]})[0] == 409)
    cook.ok('post', f'orders/{oid}/kitchen', {'kitchen': 'preparing'})
    check('kitchen moves the ticket to ready', cook.ok('post', f'orders/{oid}/kitchen', {'kitchen': 'ready'})['orders'][0]['kitchen'] == 'ready')
    due = balance_due(o['lines'], None, [], 0, 'ON')
    check('overpaying is refused', server.call('post', f'orders/{oid}/payments', {'payment': {'method': 'Visa', 'amount': due + 5}, 'tip': 0})[0] == 409)
    half = round(due / 2, 2)
    part = server.ok('post', f'orders/{oid}/payments', {'payment': {'method': 'Cash', 'amount': half}, 'tip': 0})
    check('a part payment leaves the cheque open', part['settled'] is False and part['orders'][0]['status'] == 'open')
    rest = balance_due(o['lines'], None, part['orders'][0]['payments'], 0, 'ON')
    paid = server.ok('post', f'orders/{oid}/payments', {'payment': {'method': 'Visa', 'amount': rest}, 'tip': 0})
    check('split payment closes the cheque and frees the table', paid['settled'] and paid['orders'][0]['status'] == 'paid' and next(t for t in paid['tables'] if t['id'] == table)['status'] == 'dirty')
    check('a paid cheque cannot be paid again', server.call('post', f'orders/{oid}/payments', {'payment': {'method': 'Cash', 'amount': 1}, 'tip': 0})[0] == 409)
    check('server cannot refund', server.call('post', f'orders/{oid}/status', {'status': 'refunded'})[0] == 403)
    check('manager refunds', manager.ok('post', f'orders/{oid}/status', {'status': 'refunded'})['orders'][0]['status'] == 'refunded')
    server.ok('post', f'tables/{table}/status', {'status': 'available'})
    void = str(uuid.uuid4())
    server.ok('put', f'orders/{void}', {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': None, 'lines': [line('Classic Poutine')]})
    check('manager voids an open cheque', manager.ok('post', f'orders/{void}/status', {'status': 'void'})['orders'][0]['status'] == 'void')
    check('a big discount needs a manager', server.call('put', f'orders/{uuid.uuid4()}', {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': {'type': 'pct', 'value': 50, 'reason': 'x'}, 'lines': [line('Classic Poutine')]})[0] == 403)
    item = S['menu']['Classic Poutine']['id']
    owner.ok('post', f'menu/{item}/available', {'available': False})
    check("an 86'd item cannot be rung", server.call('put', f'orders/{uuid.uuid4()}', {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': None, 'lines': [line('Classic Poutine')]})[0] == 409)
    owner.ok('post', f'menu/{item}/available', {'available': True})


def setup():
    owner, cook = S['owner'], S['Cook']
    data = owner.ok('put', 'tables/IT9', {'seats': 6, 'zone': 'Patio', 'shape': 'round'})
    check('a table is added', any(t['id'] == 'IT9' and t['seats'] == 6 and t.get('qr') for t in data['tables']))
    check('cook cannot add tables', cook.call('put', 'tables/IT8', {'seats': 2, 'zone': 'Patio', 'shape': 'round'})[0] == 403)
    check('a table is removed', not any(t['id'] == 'IT9' for t in owner.ok('delete', 'tables/IT9')['tables']))
    mid = str(uuid.uuid4())
    data = owner.ok('put', f'menu/{mid}', {'name': 'IT Special', 'category': 'Mains', 'price': 21.5, 'taxClass': 'food', 'station': 'Grill'})
    check('a menu item is added', 'IT Special' in json.dumps(data))
    data = owner.ok('patch', 'settings', {'payFrequency': 'Weekly', 'province': 'ON', 'receiptFooter': 'Merci'})
    check('settings are saved', data['settings']['payFrequency'] == 'Weekly' and data['settings']['receiptFooter'] == 'Merci')
    check('a bad setting is refused', owner.call('patch', 'settings', {'payFrequency': 'Hourly'})[0] == 400)
    owner.ok('patch', 'settings', {'payFrequency': 'Bi-weekly'})


def extras():
    owner, server = S['owner'], S['Server']
    boot = owner.ok('get', 'bootstrap')
    cats = boot['categories']
    # the menu: a new category, a new option group with a priced choice, an item that uses both
    owner.ok('put', 'menu/categories', {'categories': [{'name': 'Brunch'}] + [{'name': c} for c in cats]})
    owner.ok('put', 'menu/groups/eggs', {'name': 'Egg style', 'required': True, 'multi': False, 'options': [{'name': 'Poached', 'price': 0}, {'name': 'Double eggs', 'price': 2.5}]})
    mid = str(uuid.uuid4())
    owner.ok('put', f'menu/{mid}', {'name': 'Eggs Benny', 'category': 'Brunch', 'price': 16, 'cost': 4, 'emoji': '', 'taxClass': 'food', 'station': 'Grill', 'description': '', 'modifierGroups': ['eggs'], 'allergens': [], 'dietary': [], 'available': True, 'popular': False})
    seen = server.ok('get', 'bootstrap')
    check('a new category, option group and item reach every till', seen['categories'][0] == 'Brunch' and any(g['id'] == 'eggs' for g in seen['modifierGroups']) and any(m['id'] == mid for m in seen['menu']))
    o = server.ok('put', f'orders/{uuid.uuid4()}', {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': None, 'lines': [{'id': 'x1', 'itemId': mid, 'qty': 1, 'modifiers': ['Double eggs'], 'note': ''}]})['orders'][0]
    check("the till charges the option's own price", o['lines'][0]['unitPrice'] == 18.5, str(o['lines'][0]))
    check('a category with items cannot be removed', owner.call('put', 'menu/categories', {'categories': [{'name': c} for c in cats]})[0] == 409)
    check('a server cannot change the menu set-up', server.call('put', 'menu/groups/eggs', {'name': 'X', 'options': [{'name': 'a', 'price': 0}]})[0] == 403)
    owner.ok('delete', f'menu/{mid}')
    owner.ok('delete', 'menu/groups/eggs')
    back = owner.ok('put', 'menu/categories', {'categories': [{'name': c} for c in cats]})
    check('deleted item, group and category are gone', back['categories'] == cats and not any(m['id'] == mid for m in back['menu']))
    # purchase orders: ordered, then received into stock
    stock = owner.ok('get', 'bootstrap')['inventory'][0]
    data = owner.ok('post', 'purchase-orders', {'orders': [{'supplier': stock['supplier'], 'lines': [{'itemId': stock['id'], 'qty': 5}]}]})
    po = data['purchaseOrders'][0]
    check('a purchase order is recorded as on order', po['status'] == 'ordered' and po['lines'][0]['qty'] == 5 and po['number'].startswith('PO-'))
    data = owner.ok('post', f'purchase-orders/{po["id"]}', {'action': 'receive'})
    check('receiving it adds the delivery to stock', next(i for i in data['inventory'] if i['id'] == stock['id'])['onHand'] == stock['onHand'] + 5)
    check('it cannot be received twice', owner.call('post', f'purchase-orders/{po["id"]}', {'action': 'receive'})[0] == 409)
    # the forgot-password link: asked for by anyone, never says whether the address exists
    status, body = call('post', 'auth/forgot', {'email': f'nobody-{RUN}@example.com'})
    check('asking for a password link gives the same answer for any address', status == 200 and body == {'ok': True}, f'{status} {body}')
    check('a made-up link is refused', call('get', 'auth/reset/not-a-real-link')[0] == 410)


def tax_choice():
    owner, server = S['owner'], S['Server']
    price = S['menu']['Classic Poutine']['price']

    def ring_and_pay(code, amount=None):
        oid = str(uuid.uuid4())
        o = server.ok('put', f'orders/{oid}', {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': None, 'lines': [line('Classic Poutine')]})['orders'][0]
        due = balance_due(o['lines'], None, [], 0, code)
        status, data = server.call('post', f'orders/{oid}/payments', {'payment': {'method': 'Visa', 'amount': due if amount is None else amount}, 'tip': 0})
        return status, due, (data['orders'][0] if status == 200 else None)

    plain = lambda c: balance_due([{'taxClass': 'food', 'unitPrice': price, 'qty': 1}], None, [], 0, c)
    taxed = ring_and_pay('ON')
    check('by province: Ontario HST is on the cheque', taxed[0] == 200 and taxed[1] == plain('ON') > price and taxed[2]['province'] == 'ON')
    check('a server cannot change the tax set-up', server.call('patch', 'settings', {'salesTax': {'mode': 'none', 'taxes': []}})[0] == 403)
    check('owner switches sales tax off', owner.ok('patch', 'settings', {'salesTax': {'mode': 'none', 'taxes': []}})['settings']['salesTax']['mode'] == 'none')
    check('with no sales tax the old taxed amount is too much', ring_and_pay('NONE', taxed[1])[0] == 409)
    free = ring_and_pay('NONE')
    check('with no sales tax the guest pays the menu price', free[0] == 200 and free[1] == price and free[2]['status'] == 'paid' and free[2]['province'] == 'NONE')
    own = [{'name': 'Service tax', 'rate': 8, 'appliesTo': 'all'}, {'name': 'Liquor levy', 'rate': 12.5, 'appliesTo': 'alcohol'}]
    owner.ok('patch', 'settings', {'salesTax': {'mode': 'custom', 'taxes': own}})
    code = 'C:Service tax|8|all;Liquor levy|12.5|alcohol'
    mine = ring_and_pay(code)
    check("the restaurant's own taxes are charged", mine[0] == 200 and price < mine[1] == plain('C:Service tax|8|all') < taxed[1] and mine[2]['province'] == code)
    check('own taxes need at least one tax', owner.call('patch', 'settings', {'salesTax': {'mode': 'custom', 'taxes': []}})[0] == 400)
    check('a tax name cannot be used twice', owner.call('patch', 'settings', {'salesTax': {'mode': 'custom', 'taxes': [own[0], own[0]]}})[0] == 400)
    check('a rate over 100% is refused', owner.call('patch', 'settings', {'salesTax': {'mode': 'custom', 'taxes': [{'name': 'X', 'rate': 101, 'appliesTo': 'all'}]}})[0] == 400)
    orders = {o['id']: o for o in owner.ok('get', 'bootstrap')['orders']}
    check('cheques paid earlier keep the tax they were charged', orders[taxed[2]['id']]['province'] == 'ON' and orders[free[2]['id']]['province'] == 'NONE')
    off = owner.ok('patch', 'settings', {'payrollOn': {'cpp': False, 'ei': True, 'tax': False}})['settings']['payrollOn']
    check('payroll deductions can be switched off one by one', off == {'cpp': False, 'ei': True, 'tax': False})
    check('a half-filled deduction choice is refused', owner.call('patch', 'settings', {'payrollOn': {'cpp': False}})[0] == 400)
    back = owner.ok('patch', 'settings', {'salesTax': {'mode': 'province', 'taxes': []}, 'payrollOn': {'cpp': True, 'ei': True, 'tax': True}})['settings']
    check('everything can be put back to the province and full deductions', back['salesTax']['mode'] == 'province' and all(back['payrollOn'].values()) and ring_and_pay('ON')[0] == 200)


def team():
    owner, manager, server, cook = S['owner'], S['Manager'], S['Server'], S['Cook']
    check('staff cannot mark their own attendance', server.call('post', 'attendance/mark', {'employeeId': server.id, 'action': 'in'})[0] == 403)
    manager.ok('post', 'attendance/mark', {'employeeId': server.id, 'action': 'in'})
    check('nobody is clocked in twice', manager.call('post', 'attendance/mark', {'employeeId': server.id, 'action': 'in'})[0] == 409)
    manager.ok('post', 'attendance/mark', {'employeeId': server.id, 'action': 'out'})
    check('attendance is marked in and out by the manager', any(a.get('clockOut') for a in manager.ok('get', 'bootstrap')['attendance']))
    mid = str(uuid.uuid4())
    owner.ok('post', 'messages', {'id': mid, 'to': [cook.id], 'subject': 'Friday', 'body': 'Can you cover?'})
    inbox = cook.ok('get', 'bootstrap')['messages']
    check('a message reaches the person it was sent to', [(m['subject'], m['inbox'], m['read']) for m in inbox] == [('Friday', True, False)])
    check('and nobody else', server.ok('get', 'bootstrap')['messages'] == [])
    check('a message needs a subject', owner.call('post', 'messages', {'id': str(uuid.uuid4()), 'to': [cook.id], 'subject': ' ', 'body': 'x'})[0] == 400)
    check('manager sets a password for staff', manager.ok('post', f'staff/{cook.id}/password', {'password': 'kitchen-door-42', 'mustChange': False})['password'] == 'kitchen-door-42')
    check('the old sign-in is ended by a reset', cook.call('get', 'bootstrap')[0] == 401)
    again = anon.ok('post', 'auth/login', {'email': f'carl-{RUN}@it.example', 'password': 'kitchen-door-42'})
    S['Cook'] = Who(again['token'], cook.id)
    check('the new password signs in', again['user']['id'] == cook.id)
    check('a manager cannot reset the owner', manager.call('post', f'staff/{owner.id}/password', {})[0] in (403, 409))


def bookings():
    owner = S['owner']
    code = owner.ok('patch', 'settings', {'booking': {'enabled': True, 'minNoticeMin': 0, 'maxDaysAhead': 30}})['bookingCode']
    status, page = call('get', f'public/booking/{code}?party=2')
    day = page['today']
    for ahead in range(1, 4):  # tomorrow is always bookable; today's times may all have passed
        from datetime import date, timedelta
        day = (date.fromisoformat(page['today']) + timedelta(days=ahead)).isoformat()
        status, page2 = call('get', f'public/booking/{code}?party=2&date={day}')
        if any(s['free'] for s in page2['slots']):
            break
    slot = next(s for s in page2['slots'] if s['free'])
    status, mine = call('post', f'public/booking/{code}', {'name': 'Gina Guest', 'phone': '416 555 0199', 'party': 2, 'at': slot['at']})
    check('a guest books a free time through the public link', status == 200 and mine['status'] == 'pending')
    res = next(x for x in owner.ok('get', 'bootstrap')['reservations'] if x['id'] == mine['id'])
    check('the request shows up for the restaurant', res['channel'] == 'Online' and res['status'] == 'pending')
    owner.ok('post', f'reservations/{mine["id"]}/status', {'status': 'confirmed'})
    check('the guest sees the confirmation', call('get', f'public/booking/{code}/{mine["id"]}')[1]['status'] == 'confirmed')
    check('the guest cancels from their link', call('post', f'public/booking/{code}/{mine["id"]}', {})[1]['status'] == 'cancelled')
    owner.ok('patch', 'settings', {'booking': {'enabled': False}})
    check('the link closes when booking is switched off', call('get', f'public/booking/{code}')[0] == 404)


def delivery():
    owner = S['owner']
    data = owner.ok('put', 'connections/channels/doordash', {'enabled': True})
    key = next(c for c in data['connections']['channels'] if c['provider'] == 'doordash')['key']
    body = {'id': f'DD-{RUN}', 'displayId': 'A1B2', 'type': 'delivery', 'customer': {'name': 'Dana'}, 'items': [{'name': 'classic poutine', 'quantity': 2, 'price': 15.0}]}
    status, reply = call('post', f'hooks/doordash/{key}', body)
    check('a delivery-app order arrives and waits', status == 200 and reply['status'] == 'pending')
    check('the same order sent twice is one cheque', call('post', f'hooks/doordash/{key}', body)[1]['orderNumber'] == reply['orderNumber'])
    check('a wrong address is refused', call('post', 'hooks/doordash/not-a-real-key', body)[0] == 404)
    o = next(x for x in owner.ok('get', 'bootstrap')['orders'] if x.get('ext') and x['number'] == reply['orderNumber'])
    check('it cannot be paid at the till', owner.call('post', f'orders/{o["id"]}/payments', {'payment': {'method': 'Cash', 'amount': 5}, 'tip': 0})[0] == 409)
    owner.ok('post', f'orders/{o["id"]}/channel', {'action': 'accept'})
    owner.ok('post', f'orders/{o["id"]}/kitchen', {'kitchen': 'ready'})
    check('the app is told it is ready', call('get', f'hooks/doordash/{key}/orders/DD-{RUN}')[1]['status'] == 'ready')
    done = owner.ok('post', f'orders/{o["id"]}/channel', {'action': 'complete'})['orders'][0]
    check('handing over closes it with the app as tender', done['status'] == 'paid' and done['payments'][0]['method'] == 'DoorDash')


def terminal():
    owner = S['owner']
    oid = str(uuid.uuid4())
    o = owner.ok('put', f'orders/{oid}', {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': None, 'lines': [line('Classic Poutine')]})['orders'][0]
    total = calc_totals(o['lines'], None, 'ON')['total']
    check('with a stand-alone machine nothing is sent to a terminal', owner.call('post', f'orders/{oid}/terminal', {'amount': total, 'method': 'Visa'})[0] == 409)
    owner.ok('patch', 'settings', {'terminal': {'mode': 'simulated'}})
    cid = owner.ok('post', f'orders/{oid}/terminal', {'amount': total, 'tip': 0, 'method': 'Visa'})['charge']['id']
    check('a card payment waits on the terminal', owner.ok('get', f'terminal/charges/{cid}')['charge']['status'] == 'pending')
    time.sleep(3.4)
    done = owner.ok('get', f'terminal/charges/{cid}')
    again = owner.ok('get', f'terminal/charges/{cid}')
    check('once approved it pays the cheque exactly once', done['charge']['status'] == 'succeeded' and done['orders'][0]['status'] == 'paid' and len(again['orders'][0]['payments']) == 1)
    check('opening the drawer without a sale is allowed for the owner and logged', owner.call('post', 'drawer/open', {})[0] == 200)
    check('and refused for a server', S['Server'].call('post', 'drawer/open', {})[0] == 403)
    owner.ok('patch', 'settings', {'terminal': {'mode': 'standalone'}})


def guest_ordering():
    owner, server, cook = S['owner'], S['Server'], S['Cook']
    data = owner.ok('patch', 'settings', {'ordering': {'qr': True, 'takeout': True}})
    link = data['orderCode']
    boot = server.ok('get', 'bootstrap')
    table = boot['tables'][1]
    key, code = table['qr'], boot['tableCode']
    basket = [{'itemId': S['menu']['Classic Poutine']['id'], 'qty': 2, 'modifiers': [], 'note': ''}]
    status, page = call('get', f'public/table/{key}')
    check('scanning a table code shows the menu, locked', status == 200 and page['table'] == table['id'] and page['unlocked'] is False and len(page['menu']) > 10)
    check('staff see today\'s four-digit code', isinstance(code, str) and len(code) == 4 and code.isdigit())
    check('a photo of the code alone cannot order', call('post', f'public/table/{key}/orders', {'lines': basket})[0] == 403)
    check('a forged pass cannot order', call('post', f'public/table/{key}/orders', {'pass': f'{int(time.time() * 1000) + 999999}.{"a" * 40}', 'lines': basket})[0] == 403)
    wrong = f'{(int(code) + 1) % 10000:04d}'
    check('a wrong code is refused', call('post', f'public/table/{key}/unlock', {'code': wrong})[1]['code'] == 'code')
    token = call('post', f'public/table/{key}/unlock', {'code': code})[1]['pass']
    status, w = call('post', f'public/table/{key}/orders', {'pass': token, 'name': 'Sam', 'lines': [{**basket[0], 'unitPrice': 0.01}]})
    check('with today\'s code the order is sent and waits', status == 200 and w['status'] == 'pending')
    waiting = server.ok('get', 'bootstrap')['webOrders']
    check('the restaurant sees it, priced from the menu', [(x['tableId'], x['lines'][0]['unitPrice']) for x in waiting] == [(table['id'], S['menu']['Classic Poutine']['price'])])
    check('a cook cannot accept it', cook.call('post', f'web-orders/{w["id"]}', {'action': 'accept'})[0] == 403)
    done = server.ok('post', f'web-orders/{w["id"]}', {'action': 'accept'})
    o = done['orders'][0]
    check('accepting opens a dine-in cheque on that table and seats it', (o['type'], o['source'], o['tableId'], o['kitchen']) == ('dine-in', 'QR', table['id'], 'new') and next(t for t in done['tables'] if t['id'] == table['id'])['status'] == 'occupied')
    check('the guest sees it was accepted', call('get', f'public/order/{w["id"]}')[1]['status'] == 'accepted')
    w2 = call('post', f'public/table/{key}/orders', {'pass': token, 'lines': basket})[1]
    more = server.ok('post', f'web-orders/{w2["id"]}', {'action': 'accept'})['orders'][0]
    check('a second round joins the same cheque', more['id'] == o['id'] and len(more['lines']) == 2)
    due = balance_due(more['lines'], None, [], 0, 'ON')
    server.ok('post', f'orders/{o["id"]}/payments', {'payment': {'method': 'Visa', 'amount': due}, 'tip': 0})
    status, late = call('post', f'public/table/{key}/orders', {'pass': token, 'lines': basket})
    check('after the table is paid, the same phone can no longer order to it', status == 403 and late['code'] == 'pass')
    token = call('post', f'public/table/{key}/unlock', {'code': code})[1]['pass']
    w3 = call('post', f'public/table/{key}/orders', {'pass': token, 'lines': basket})[1]
    server.ok('post', f'web-orders/{w3["id"]}', {'action': 'reject', 'reason': 'Kitchen closed'})
    check('a rejected order tells the guest why and cooks nothing', call('get', f'public/order/{w3["id"]}')[1]['reason'] == 'Kitchen closed')
    new = owner.ok('post', 'ordering/new-code', {})['tableCode']
    check('the owner can change today\'s code at once', new != code and call('post', f'public/table/{key}/unlock', {'code': code})[0] == 403)
    owner.ok('patch', 'settings', {'ordering': {'requireLocation': True, 'lat': 43.6532, 'lng': -79.3832, 'radiusM': 100}})
    check('with the location check on, a phone far away is refused', call('post', f'public/table/{key}/unlock', {'code': new, 'lat': 45.5019, 'lng': -73.5674, 'accuracy': 15})[1]['code'] == 'far')
    check('and a phone at the restaurant is let in', call('post', f'public/table/{key}/unlock', {'code': new, 'lat': 43.6534, 'lng': -79.3831, 'accuracy': 15})[0] == 200)
    owner.ok('patch', 'settings', {'ordering': {'requireLocation': False}})
    # the menu link: look at the menu, order takeout — never a table
    status, menu = call('get', f'public/menu/{link}')
    check('the menu link shows the menu to anyone', status == 200 and menu['takeout'] and 'table' not in menu)
    status, t = call('post', f'public/menu/{link}/orders', {'name': 'Tess', 'phone': '416-555-0142', 'type': 'dine-in', 'tableId': table['id'], 'lines': basket})
    check('an order through the link is takeout whatever is sent', status == 200 and t['kind'] == 'takeout' and t['table'] is None)
    order = server.ok('post', f'web-orders/{t["id"]}', {'action': 'accept'})['orders'][0]
    check('accepted, it is a takeout cheque with no table', (order['type'], order['source'], order['tableId']) == ('takeout', 'Online', None))
    # takeout opening hours: every day shut but one that is neither today nor yesterday, so it is closed whatever the time zone
    week = [{'open': 660, 'close': 1320, 'closed': i != (menu['today'] + 3) % 7} for i in range(7)]
    owner.ok('patch', 'settings', {'ordering': {'limitHours': True, 'hours': week}})
    status, shut = call('get', f'public/menu/{link}')
    check('outside takeout hours the menu still shows, with when ordering opens', status == 200 and shut['menu'] and not shut['open'] and (shut['next']['inDays'], shut['next']['at']) == (3, 660))
    status, err = call('post', f'public/menu/{link}/orders', {'name': 'Tess', 'phone': '416-555-0143', 'lines': basket})
    check('and an order is refused', status == 409 and err.get('code') == 'closed')
    owner.ok('patch', 'settings', {'ordering': {'hours': [{'open': 0, 'close': 1440, 'closed': False}] * 7}})
    status, late = call('post', f'public/menu/{link}/orders', {'name': 'Tess', 'phone': '416-555-0143', 'lines': basket})
    check('inside takeout hours it is taken', status == 200 and call('get', f'public/menu/{link}')[1]['open'])
    server.ok('post', f'web-orders/{late["id"]}', {'action': 'reject', 'reason': 'test'})
    owner.ok('patch', 'settings', {'ordering': {'limitHours': False}})
    # a holiday: today as a closed date shuts takeout even with no set hours
    import datetime as _dt
    dates = [(_dt.date.today() + _dt.timedelta(days=n)).isoformat() for n in (-1, 0, 1)]
    owner.ok('patch', 'settings', {'ordering': {'closedDates': dates}})
    status, hol = call('get', f'public/menu/{link}')
    check('on a holiday the menu shows but takeout is closed', status == 200 and hol['menu'] and not hol['open'] and hol['next']['inDays'] >= 1)
    check('and an order on a holiday is refused', call('post', f'public/menu/{link}/orders', {'name': 'Tess', 'phone': '416-555-0144', 'lines': basket})[0] == 409)
    owner.ok('patch', 'settings', {'ordering': {'closedDates': []}})
    check('with the holiday taken off it is open again', call('get', f'public/menu/{link}')[1]['open'])
    check('the link cannot be used as a table code, nor a table code as the link', call('post', f'public/table/{link}/orders', {'lines': basket})[0] == 404 and call('get', f'public/menu/{key}')[0] == 404)
    fresh = next(x for x in owner.ok('post', f'tables/{table["id"]}/qr', {})['tables'] if x['id'] == table['id'])['qr']
    check('replacing one table\'s code kills the old print', fresh != key and call('get', f'public/table/{key}')[0] == 404)
    owner.ok('patch', 'settings', {'ordering': {'qr': False, 'takeout': False}})
    check('switched off, ordering is closed but the menu still shows', call('post', f'public/table/{fresh}/unlock', {'code': new})[1]['code'] == 'closed' and call('get', f'public/menu/{link}')[1]['takeout'] is False)


def isolation():
    data = anon.ok('post', 'auth/register-restaurant', {'restaurantName': f'IT Other {RUN}', 'name': 'Pat Other', 'email': f'pat-{RUN}@it.example', 'password': PW, 'timezone': 'America/Vancouver'})
    stranger = Who(data['token'], data['user']['id'])
    owner = S['owner']
    oid = str(uuid.uuid4())
    owner.ok('put', f'orders/{oid}', {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': None, 'lines': [line('Classic Poutine')]})
    check('another restaurant cannot touch this one\'s cheques', stranger.call('post', f'orders/{oid}/kitchen', {'kitchen': 'ready'})[0] == 404)
    check('or its staff', stranger.call('patch', f'staff/{S["Cook"].id}', {'roleId': S['roles']['Cook']})[0] == 404)
    check('or see its data', stranger.ok('get', 'bootstrap')['orders'] == [])
    check('or message its people', stranger.call('post', 'messages', {'id': str(uuid.uuid4()), 'to': [S['Cook'].id], 'subject': 'Hi', 'body': 'x'})[0] == 400)
    check('a request without a sign-in is refused', anon.call('get', 'bootstrap')[0] == 401)


def platform():
    check('a restaurant owner cannot open the platform console', S['owner'].call('get', 'platform/overview')[0] == 403)
    if not opt.platform_email:
        print('  skip  platform owner checks (no --platform-email given)')
        return
    status, data = anon.call('post', 'auth/login', {'email': opt.platform_email, 'password': opt.platform_password})
    if status != 200:
        return check('platform owner signs in', False, str(data))
    root = Who(data['token'])
    over = root.ok('get', 'platform/overview')
    mine = next((r for r in over['restaurants'] if r['name'] == f'IT Bistro {RUN}'), None)
    check('the platform owner sees every restaurant, with its team and sales', mine is not None and over['totals']['restaurants'] >= 2)
    check('and can search every user', root.ok('get', f'platform/users?q=owner-{RUN}')['total'] == 1)
    root.ok('patch', f'platform/restaurants/{mine["id"]}', {'isActive': False})
    check('suspending a restaurant stops its sign-ins at once', S['owner'].call('get', 'bootstrap')[0] == 403)
    root.ok('patch', f'platform/restaurants/{mine["id"]}', {'isActive': True})
    check('and lifting it restores them', S['owner'].call('get', 'bootstrap')[0] == 200)
    root.ok('post', 'auth/logout')


def front_end():
    for path, what in (('/', 'the app'), ('/t/anything', "a table's QR page"), ('/m/anything', 'the menu link'), ('/book/anything', 'the booking page')):
        status, html = call('get', path, raw=True)
        check(f'the front end serves {what}', status == 200 and '<div id="root"' in html)


started = time.time()
section('Accounts and roles', accounts)
section('Taking, cooking and paying orders', service)
section('Tables, menu and settings', setup)
section('Editable menu, purchase orders and password links', extras)
section('Tax set-up chosen by the owner', tax_choice)
section('Attendance, messages and passwords', team)
section('Online booking', bookings)
section('Delivery apps', delivery)
section('Card terminal and cash drawer', terminal)
section('QR table ordering and the menu link', guest_ordering)
section('Restaurants are kept apart', isolation)
section('Platform owner', platform)
section('Front end pages', front_end)
print(f'\n{passed} passed, {len(failed)} failed in {time.time() - started:.1f}s')
for name in failed:
    print(f'  FAILED: {name}')
sys.exit(1 if failed else 0)
