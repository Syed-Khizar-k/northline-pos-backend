import json
from datetime import timedelta
import uuid

from django.core.cache import cache
from django.test import TestCase

from core import state
from core.models import Attendance, MenuItem, Order, Restaurant, User
from core.tax import balance_due, calc_totals, round2


class Api:
    """Thin JSON client that remembers who is signed in."""

    def __init__(self, client, token=None):
        self.client, self.token = client, token

    def call(self, method, path, body=None):
        headers = {'HTTP_AUTHORIZATION': f'Bearer {self.token}'} if self.token else {}
        res = getattr(self.client, method)(f'/api/{path}', data=json.dumps(body) if body is not None else None, content_type='application/json', **headers)
        return res.status_code, (json.loads(res.content) if res.content else None)

    def ok(self, method, path, body=None):
        status, data = self.call(method, path, body)
        assert status == 200, (status, data)
        return data


PW = 'correct-horse-9'


class Base(TestCase):
    def setUp(self):
        cache.clear()
        anon = Api(self.client)
        data = anon.ok('post', 'auth/register-restaurant', {'restaurantName': 'Test Bistro', 'name': 'Olive Owner', 'email': 'owner@test.io', 'password': PW, 'timezone': 'America/Toronto'})
        self.owner = Api(self.client, data['token'])
        self.boot = data
        self.code = data['restaurant']['joinCode']
        self.roles = {r['name']: r['id'] for r in data['roles']}
        self.menu = {m['name']: m for m in data['menu']}

    def join(self, name, role=None):
        email = f'{name.lower()}@test.io'
        data = Api(self.client).ok('post', 'auth/join', {'restaurantId': self.code, 'name': name, 'email': email, 'password': PW})
        api = Api(self.client, data['token'])
        if role:
            self.owner.ok('patch', f'staff/{data["user"]["id"]}', {'roleId': self.roles[role]})
        api.id = data['user']['id']
        return api

    def line(self, name, qty=1, mods=()):
        return {'id': uuid.uuid4().hex[:10], 'itemId': self.menu[name]['id'], 'qty': qty, 'modifiers': list(mods), 'note': ''}

    def ring(self, api=None, lines=None, **extra):
        oid = str(uuid.uuid4())
        body = {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': None, 'lines': lines or [self.line('Classic Poutine')], **extra}
        return oid, (api or self.owner).call('put', f'orders/{oid}', body)


class Accounts(Base):
    def test_owner_gets_everything_and_a_restaurant_id(self):
        self.assertTrue(self.code.startswith('R-'))
        self.assertEqual(self.boot['user']['role'], 'Owner')
        self.assertIn('settings', self.boot['user']['screens'])
        self.assertGreater(len(self.boot['menu']), 10)
        self.assertGreater(len(self.boot['tables']), 5)

    def test_staff_join_pending_until_owner_assigns_role(self):
        cook = self.join('Carl')
        status, data = cook.call('get', 'bootstrap')
        self.assertEqual((status, data['user']['status'], data['user']['screens']), (200, 'pending', []))
        self.assertNotIn('orders', data)
        self.assertEqual(cook.call('get', 'sync?day=x')[0], 403)
        self.owner.ok('patch', f'staff/{cook.id}', {'roleId': self.roles['Cook']})
        data = cook.ok('get', 'bootstrap')
        self.assertEqual(data['user']['screens'], ['kitchen', 'attendance', 'messages'])
        # a cook sees colleagues' names but not what they earn
        self.assertTrue(all(e['rate'] == 0 for e in data['employees'] if e['id'] != cook.id))
        self.assertIsNone(data['restaurant']['joinCode'])

    def test_wrong_restaurant_id_and_duplicate_email(self):
        self.assertEqual(Api(self.client).call('post', 'auth/join', {'restaurantId': 'R-AAAA-BBBB-CCCC', 'name': 'X', 'email': 'x@test.io', 'password': PW})[0], 404)
        self.assertEqual(Api(self.client).call('post', 'auth/join', {'restaurantId': self.code, 'name': 'X', 'email': 'owner@test.io', 'password': PW})[0], 409)

    def test_login_logout(self):
        self.assertEqual(Api(self.client).call('post', 'auth/login', {'email': 'owner@test.io', 'password': 'nope-nope-1'})[0], 401)
        data = Api(self.client).ok('post', 'auth/login', {'email': 'OWNER@test.io', 'password': PW})
        api = Api(self.client, data['token'])
        api.ok('post', 'auth/logout')
        self.assertEqual(api.call('get', 'bootstrap')[0], 401)

    def test_weak_password_refused(self):
        status, data = Api(self.client).call('post', 'auth/register-restaurant', {'restaurantName': 'B', 'name': 'B', 'email': 'b@test.io', 'password': '12345678'})
        self.assertEqual(status, 400)

    def test_tenants_are_isolated(self):
        other = Api(self.client).ok('post', 'auth/register-restaurant', {'restaurantName': 'Other', 'name': 'Other Owner', 'email': 'other@test.io', 'password': PW})
        stranger = Api(self.client, other['token'])
        oid, (status, _) = self.ring()
        self.assertEqual(status, 200)
        self.assertEqual(stranger.call('post', f'orders/{oid}/kitchen', {'kitchen': 'ready'})[0], 404)
        self.assertEqual(stranger.call('put', f'orders/{oid}', {'type': 'takeout', 'guests': 1, 'lines': [self.line('Classic Poutine')]})[0], 404)
        self.assertEqual(stranger.call('patch', f'staff/{self.boot["user"]["id"]}', {'roleId': self.roles['Cook']})[0], 404)
        self.assertEqual(stranger.ok('get', 'bootstrap')['orders'], [])

    def test_removed_staff_lose_access_and_last_owner_is_protected(self):
        server = self.join('Sam', 'Server')
        self.assertEqual(server.call('get', 'bootstrap')[0], 200)
        self.owner.ok('delete', f'staff/{server.id}')
        self.assertEqual(server.call('get', 'bootstrap')[0], 401)
        me = self.boot['user']['id']
        self.assertEqual(self.owner.call('patch', f'staff/{me}', {'roleId': self.roles['Manager']})[0], 409)
        self.assertEqual(self.owner.call('delete', f'staff/{me}')[0], 409)

    def test_only_owner_defines_roles(self):
        manager = self.join('Mia', 'Manager')
        self.assertEqual(manager.call('post', 'roles', {'name': 'Boss', 'screens': ['settings'], 'permissions': ['manageStaff']})[0], 403)
        data = self.owner.ok('post', 'roles', {'name': 'Expo', 'screens': ['kitchen', 'orders', 'bogus'], 'permissions': []})
        expo = next(r for r in data['roles'] if r['name'] == 'Expo')
        self.assertEqual(expo['screens'], ['orders', 'kitchen'])
        owner_role = self.roles['Owner']
        self.assertEqual(self.owner.call('put', f'roles/{owner_role}', {'name': 'Owner', 'screens': [], 'permissions': []})[0], 409)

    def test_new_restaurant_id_invalidates_the_old_one(self):
        new = self.owner.ok('post', 'restaurant/join-code')['restaurant']['joinCode']
        self.assertNotEqual(new, self.code)
        self.assertEqual(Api(self.client).call('post', 'auth/join', {'restaurantId': self.code, 'name': 'X', 'email': 'x@test.io', 'password': PW})[0], 404)


class Cheques(Base):
    def test_prices_come_from_the_menu_not_the_request(self):
        line = {**self.line('Classic Poutine'), 'unitPrice': 0.01, 'name': 'Free lunch'}
        oid, (status, data) = self.ring(lines=[line])
        o = data['orders'][0]
        self.assertEqual(status, 200)
        self.assertEqual(o['lines'][0]['unitPrice'], self.menu['Classic Poutine']['price'])
        self.assertEqual(o['lines'][0]['name'], 'Classic Poutine')
        self.assertEqual((o['status'], o['kitchen'], o['number']), ('open', 'new', 1001))

    def test_table_holds_one_cheque_and_is_released_by_payment(self):
        oid, (status, data) = self.ring(type='dine-in', tableId='T1', guests=2)
        t1 = next(t for t in data['tables'] if t['id'] == 'T1')
        self.assertEqual((t1['status'], t1['orderId']), ('occupied', oid))
        self.assertEqual(self.ring(type='dine-in', tableId='T1')[1][0], 409)
        self.assertEqual(self.owner.call('post', 'tables/T1/status', {'status': 'available'})[0], 409)
        o = data['orders'][0]
        total = calc_totals(o['lines'], None, 'ON')['total']
        half = round2(total / 2)
        first = self.owner.ok('post', f'orders/{oid}/payments', {'payment': {'method': 'Visa', 'amount': half}, 'tip': 2})
        self.assertFalse(first['settled'])
        rest = balance_due(o['lines'], None, first['orders'][0]['payments'], 2, 'ON')
        # the tip is fixed by the first payment; a different one sent later is ignored
        done = self.owner.ok('post', f'orders/{oid}/payments', {'payment': {'method': 'Interac Debit', 'amount': rest}, 'tip': 50})
        self.assertTrue(done['settled'])
        self.assertEqual((done['orders'][0]['status'], done['orders'][0]['tip'], done['orders'][0]['province']), ('paid', 2, 'ON'))
        self.assertEqual(next(t for t in done['tables'] if t['id'] == 'T1')['status'], 'dirty')
        self.assertEqual(self.owner.call('post', f'orders/{oid}/payments', {'payment': {'method': 'Visa', 'amount': 1}, 'tip': 0})[0], 409)

    def test_overpayment_and_cash_rounding(self):
        oid, (_, data) = self.ring()
        o = data['orders'][0]
        total = calc_totals(o['lines'], None, 'ON')['total']
        self.assertEqual(self.owner.call('post', f'orders/{oid}/payments', {'payment': {'method': 'Visa', 'amount': total + 5}, 'tip': 0})[0], 409)
        cash = round(total * 20) / 20
        done = self.owner.ok('post', f'orders/{oid}/payments', {'payment': {'method': 'Cash', 'amount': cash, 'rounding': round2(cash - total)}, 'tip': 0})
        self.assertTrue(done['settled'])

    def test_void_and_refund_need_a_manager(self):
        server = self.join('Sam', 'Server')
        oid, (status, data) = self.ring(server)
        self.assertEqual(status, 200)
        self.assertEqual(data['orders'][0]['serverId'], server.id)
        self.assertEqual(server.call('post', f'orders/{oid}/status', {'status': 'void'})[0], 403)
        self.assertEqual(self.owner.call('post', f'orders/{oid}/status', {'status': 'refunded'})[0], 409)
        self.assertEqual(self.owner.ok('post', f'orders/{oid}/status', {'status': 'void'})['orders'][0]['status'], 'void')
        self.assertEqual(self.ring(server, discount={'type': 'pct', 'value': 50, 'reason': 'Comp'})[1][0], 403)
        self.assertEqual(self.ring(server, discount={'type': 'pct', 'value': 10, 'reason': 'Loyalty'})[1][0], 200)

    def test_roles_limit_endpoints(self):
        cook = self.join('Carl', 'Cook')
        server = self.join('Sam', 'Server')
        oid, _ = self.ring(server)
        self.assertEqual(self.ring(cook)[1][0], 403)
        self.assertEqual(cook.call('post', f'orders/{oid}/kitchen', {'kitchen': 'ready'})[0], 200)
        self.assertEqual(server.call('patch', 'settings', {'province': 'BC'})[0], 403)
        self.assertEqual(server.call('put', f'menu/{uuid.uuid4()}', {'name': 'X', 'category': 'Mains', 'price': 1, 'taxClass': 'food', 'station': 'Grill'})[0], 403)

    def test_sold_out_items_and_modifier_pricing(self):
        item = next(m for m in self.menu.values() if 'side' in m['modifierGroups'])
        oid, (_, data) = self.ring(lines=[self.line(item['name'], 2, ['Sub poutine', 'Made up'])])
        line = data['orders'][0]['lines'][0]
        self.assertEqual(line['unitPrice'], round2(item['price'] + 4))
        self.assertEqual(line['modifiers'], ['Sub poutine'])
        MenuItem.objects.filter(pk=item['id']).update(available=False, price=99)
        self.assertEqual(self.ring(lines=[self.line(item['name'])])[1][0], 409)
        # a line already on the cheque keeps the price it was sold at
        again = self.owner.ok('put', f'orders/{oid}', {'type': 'takeout', 'guests': 1, 'lines': [{**line, 'qty': 3}]})
        self.assertEqual((again['orders'][0]['lines'][0]['unitPrice'], again['orders'][0]['lines'][0]['qty']), (line['unitPrice'], 3))

    def test_sync_sends_only_what_changed(self):
        v = self.boot['versions']
        q = 'sync?day={}&v={}'.format(self.boot['day'], ','.join(f'{k}:{n}' for k, n in v.items()))
        self.assertEqual(self.owner.call('get', q)[0], 204)
        oid, _ = self.ring()
        status, data = self.owner.call('get', q)
        self.assertEqual(status, 200)
        self.assertEqual([o['id'] for o in data['orders']], [oid])
        self.assertNotIn('menu', data)
        self.assertEqual(data['versions']['service'], v['service'] + 1)
        self.assertEqual(self.owner.ok('get', 'sync?day=2000-01-01&v='), {'reload': True})

    def test_closed_days_roll_into_history(self):
        oid, (_, data) = self.ring()
        o = data['orders'][0]
        total = calc_totals(o['lines'], None, 'ON')
        self.owner.ok('post', f'orders/{oid}/payments', {'payment': {'method': 'Visa', 'amount': total['total']}, 'tip': 0})
        r = Restaurant.objects.get()
        yesterday = state.today_of(r) - state.timedelta(days=1)
        Order.objects.filter(pk=oid).update(business_day=yesterday, kitchen='served')
        Restaurant.objects.update(history_through=None)
        boot = self.owner.ok('get', 'bootstrap')
        self.assertEqual(boot['orders'], [])
        self.assertEqual(len(boot['history']), 1)
        self.assertEqual((boot['history'][0]['net'], boot['history'][0]['orders']), (total['net'], 1))


class GuestsOnCheques(Base):
    def test_floor_staff_add_a_guest_and_a_paid_cheque_counts_toward_them(self):
        server = self.join('Sam', 'Server')
        gid = str(uuid.uuid4())
        data = server.ok('put', f'customers/{gid}', {'name': 'Rosa Diaz', 'phone': '416-555-0101', 'email': '', 'note': ''})
        self.assertEqual([c['name'] for c in data['customers']], ['Rosa Diaz'])
        # a server adds guests but does not rewrite profiles
        self.assertEqual(server.call('put', f'customers/{gid}', {'name': 'Someone Else', 'phone': '', 'email': '', 'note': ''})[0], 403)
        oid, (status, data) = self.ring(server, customerName='Rosa Diaz', customerId=gid)
        self.assertEqual((status, data['orders'][0]['customerId']), (200, gid))
        o = Order.objects.get(pk=oid)
        due = balance_due(o.lines, o.discount, [], 0, 'ON')
        self.assertTrue(server.ok('post', f'orders/{oid}/payments', {'payment': {'method': 'Visa', 'amount': due}, 'tip': 0})['settled'])
        guest = next(c for c in self.owner.ok('get', 'bootstrap')['customers'] if c['id'] == gid)
        self.assertEqual((guest['visits'], guest['spend'], guest['points']), (1, o.net, int(o.net)))
        # the floor does not see what a guest has spent
        self.assertEqual(server.ok('get', 'bootstrap')['customers'][0]['spend'], 0)
        self.owner.ok('post', f'orders/{oid}/status', {'status': 'refunded'})
        guest = next(c for c in self.owner.ok('get', 'bootstrap')['customers'] if c['id'] == gid)
        self.assertEqual((guest['visits'], guest['spend']), (0, 0))
        # a guest id from nowhere is dropped, not an error
        _, (status, data) = self.ring(server, customerId=str(uuid.uuid4()))
        self.assertEqual((status, data['orders'][0]['customerId']), (200, None))

class Team(Base):
    def test_only_a_manager_marks_attendance(self):
        server = self.join('Sam', 'Server')
        manager = self.join('Mia', 'Manager')
        self.assertEqual(server.call('post', 'attendance/mark', {'employeeId': server.id, 'action': 'in'})[0], 403)
        data = manager.ok('post', 'attendance/mark', {'employeeId': server.id, 'action': 'in'})
        rec = next(a for a in data['attendance'] if a['employeeId'] == server.id)
        self.assertIsNotNone(rec['clockIn'])
        self.assertIsNone(rec['clockOut'])
        self.assertEqual(manager.call('post', 'attendance/mark', {'employeeId': server.id, 'action': 'in'})[0], 409)
        data = manager.ok('post', 'attendance/mark', {'employeeId': server.id, 'action': 'out'})
        self.assertIsNotNone(next(a for a in data['attendance'] if a['employeeId'] == server.id)['clockOut'])
        self.assertEqual(manager.call('post', 'attendance/mark', {'employeeId': server.id, 'action': 'out'})[0], 409)
        # the server sees only their own shifts
        mine = server.ok('get', 'bootstrap')['attendance']
        self.assertEqual({a['employeeId'] for a in mine}, {server.id})
        self.assertEqual(Attendance.objects.get().marked_by.name, 'Mia')

    def test_approved_pay_period_locks_its_timesheets(self):
        server = self.join('Sam', 'Server')
        r = Restaurant.objects.get()
        today = state.today_of(r)
        start = state.period_of(Restaurant.objects.get(), today)[0] - state.timedelta(days=14)
        rec = Attendance.objects.create(restaurant=r, employee=User.objects.get(pk=server.id), date=start, sched_start=540, sched_end=1020, clock_in=540, clock_out=1020)
        edit = {'status': 'present', 'clockIn': 560, 'clockOut': 1000, 'note': 'fixed'}
        data = self.owner.ok('patch', f'attendance/{rec.id}', edit)
        saved = next(a for a in data['attendance'] if a['id'] == str(rec.id))
        self.assertEqual((saved['status'], saved['approved'], saved['clockIn']), ('late', True, 560))
        key = start.isoformat()
        self.assertEqual(self.owner.call('put', f'payroll/{state.period_of(r, today)[0].isoformat()}', {'status': 'approved', 'lines': [{'net': 1}]})[0], 409)
        self.owner.ok('put', f'payroll/{key}', {'status': 'approved', 'lines': [{'net': 1}]})
        self.assertEqual(self.owner.call('patch', f'attendance/{rec.id}', edit)[0], 409)
        self.assertEqual(self.owner.ok('put', f'payroll/{key}', {'status': 'paid'})['payrollRuns'][key]['status'], 'paid')

    def test_pay_periods_follow_the_pay_frequency(self):
        from datetime import date
        r = Restaurant.objects.get()
        d = date(2026, 2, 18)  # a Wednesday
        self.assertEqual(state.period_of(r, d), (date(2026, 2, 16), date(2026, 3, 1)))
        for patch, want in [
            ({'payFrequency': 'Weekly'}, (date(2026, 2, 16), date(2026, 2, 22))),
            ({'payFrequency': 'Weekly', 'payWeekStart': 0}, (date(2026, 2, 15), date(2026, 2, 21))),
            ({'payFrequency': 'Semi-monthly'}, (date(2026, 2, 16), date(2026, 2, 28))),
            ({'payFrequency': 'Monthly'}, (date(2026, 2, 1), date(2026, 2, 28))),
        ]:
            self.owner.ok('patch', 'settings', patch)
            r.refresh_from_db()
            self.assertEqual(state.period_of(r, d), want, patch)
        self.assertEqual(self.owner.call('patch', 'settings', {'payFrequency': 'Daily'})[0], 400)
        self.assertEqual(self.owner.call('patch', 'settings', {'paidLeave': 'yes'})[0], 400)
        self.owner.ok('patch', 'settings', {'salaryDeduction': 'calendar', 'otRule': 'both', 'paidLeave': False, 'workDaysPerWeek': 6})

    def test_a_monthly_run_locks_its_month_and_cannot_overlap_an_older_run(self):
        from datetime import date, timedelta
        r = Restaurant.objects.get()
        today = state.today_of(r)
        # approve the last finished bi-weekly period, then switch the restaurant to monthly pay
        first, last = state.period_of(r, state.period_of(r, today)[0] - timedelta(days=1))
        lines = [{'employee': {'id': '1'}, 'net': 100}]
        self.owner.ok('put', f'payroll/{first.isoformat()}', {'status': 'approved', 'lines': lines})
        from core.views import period_locked
        self.assertTrue(period_locked(r, last))
        self.assertFalse(period_locked(r, last + timedelta(days=1)))
        self.owner.ok('patch', 'settings', {'payFrequency': 'Monthly'})
        r.refresh_from_db()
        month_first, month_last = state.period_of(r, last)
        status, data = self.owner.call('put', f'payroll/{month_first.isoformat()}', {'status': 'approved', 'lines': lines})
        self.assertIn(status, (409,))  # either not finished yet, or it overlaps the run above
        # the run approved earlier can still be marked paid after the change
        self.assertEqual(self.owner.ok('put', f'payroll/{first.isoformat()}', {'status': 'paid'})['payrollRuns'][first.isoformat()]['end'], last.isoformat())

    def test_settings_are_validated(self):
        self.assertEqual(self.owner.call('patch', 'settings', {'otMultiplier': 0})[0], 400)
        self.assertEqual(self.owner.call('patch', 'settings', {'hack': 1})[0], 400)
        data = self.owner.ok('patch', 'settings', {'province': 'BC', 'restaurantName': 'New Name'})
        self.assertEqual(data['settings']['province'], 'BC')
        self.assertEqual(Restaurant.objects.get().name, 'New Name')


class Platform(Base):
    def test_platform_owner_sees_all_restaurants_and_can_suspend(self):
        User.objects.create_superuser('root@test.io', PW)
        root = Api(self.client, Api(self.client).ok('post', 'auth/login', {'email': 'root@test.io', 'password': PW})['token'])
        self.assertEqual(self.owner.call('get', 'platform/overview')[0], 403)
        self.join('Sam', 'Server')
        data = root.ok('get', 'platform/overview')
        self.assertEqual((data['totals']['restaurants'], data['totals']['users']), (1, 2))
        rid = data['restaurants'][0]['id']
        self.assertEqual(data['restaurants'][0]['owner']['email'], 'owner@test.io')
        self.assertEqual(len(root.ok('get', f'platform/restaurants/{rid}')['users']), 2)
        self.assertEqual(root.ok('get', 'platform/users?q=sam')['total'], 1)
        root.ok('patch', f'platform/restaurants/{rid}', {'isActive': False})
        self.assertEqual(self.owner.call('get', 'bootstrap')[0], 403)
        root.ok('patch', f'platform/restaurants/{rid}', {'isActive': True})
        self.assertEqual(self.owner.call('get', 'bootstrap')[0], 200)


class SetUp(Base):
    def test_tables_are_added_changed_and_removed(self):
        data = self.owner.ok('put', 'tables/VIP 1', {'seats': 8, 'zone': 'Patio', 'shape': 'rect'})
        self.assertIn({'id': 'VIP 1', 'seats': 8, 'zone': 'Patio'}, [{k: t[k] for k in ('id', 'seats', 'zone')} for t in data['tables']])
        data = self.owner.ok('put', 'tables/VIP 1', {'seats': 10, 'zone': 'Bar', 'shape': 'round'})
        self.assertEqual(next(t for t in data['tables'] if t['id'] == 'VIP 1')['seats'], 10)
        self.assertEqual(self.owner.call('put', 'tables/bad!name', {'seats': 2, 'zone': 'Bar', 'shape': 'round'})[0], 400)
        self.assertEqual(self.owner.call('put', 'tables/X1', {'seats': 2, 'zone': 'Roof', 'shape': 'round'})[0], 400)
        # a table with an open cheque stays on the plan
        self.ring(type='dine-in', tableId='VIP 1')
        self.assertEqual(self.owner.call('delete', 'tables/VIP 1')[0], 409)
        server = self.join('Sam', 'Server')
        self.assertEqual(server.call('put', 'tables/S9', {'seats': 2, 'zone': 'Bar', 'shape': 'round'})[0], 403)
        data = self.owner.ok('put', 'tables/S9', {'seats': 2, 'zone': 'Bar', 'shape': 'round'})
        data = self.owner.ok('delete', 'tables/S9')
        self.assertNotIn('S9', [t['id'] for t in data['tables']])

    def test_stock_items_are_added_changed_and_removed(self):
        iid = str(uuid.uuid4())
        item = {'name': 'Maple syrup', 'category': 'Pantry', 'unit': 'L', 'onHand': 4, 'par': 10, 'unitCost': 12.5, 'supplier': 'Sugar Shack'}
        data = self.owner.ok('put', f'inventory/{iid}', item)
        self.assertEqual(next(i for i in data['inventory'] if i['id'] == iid)['unitCost'], 12.5)
        data = self.owner.ok('put', f'inventory/{iid}', {**item, 'par': 20})
        self.assertEqual(next(i for i in data['inventory'] if i['id'] == iid)['par'], 20)
        self.assertEqual(self.owner.call('put', f'inventory/{uuid.uuid4()}', {**item, 'name': ''})[0], 400)
        cook = self.join('Carl', 'Cook')
        self.assertEqual(cook.call('put', f'inventory/{uuid.uuid4()}', item)[0], 403)
        data = self.owner.ok('delete', f'inventory/{iid}')
        self.assertNotIn(iid, [i['id'] for i in data['inventory']])


class Passwords(Base):
    def test_manager_resets_a_password_and_the_person_must_choose_a_new_one(self):
        manager, cook = self.join('Mia', 'Manager'), self.join('Carl', 'Cook')
        temp = manager.ok('post', f'staff/{cook.id}/password')['password']
        self.assertEqual(cook.call('get', 'bootstrap')[0], 401)  # signed out everywhere
        anon = Api(self.client)
        self.assertEqual(anon.call('post', 'auth/login', {'email': 'carl@test.io', 'password': PW})[0], 401)
        data = anon.ok('post', 'auth/login', {'email': 'carl@test.io', 'password': temp})
        self.assertTrue(data['user']['mustChangePassword'])
        cook = Api(self.client, data['token'])
        self.assertEqual(cook.call('post', 'auth/password', {'current': 'wrong', 'password': 'brand-new-pass-7'})[0], 400)
        self.assertEqual(cook.call('post', 'auth/password', {'current': temp, 'password': '123'})[0], 400)
        self.assertFalse(cook.ok('post', 'auth/password', {'current': temp, 'password': 'brand-new-pass-7'})['user']['mustChangePassword'])
        self.assertEqual(cook.call('get', 'bootstrap')[0], 200)  # this device stays signed in
        anon.ok('post', 'auth/login', {'email': 'carl@test.io', 'password': 'brand-new-pass-7'})

    def test_manager_types_the_new_password(self):
        manager, cook = self.join('Mia', 'Manager'), self.join('Carl', 'Cook')
        self.assertEqual(manager.call('post', f'staff/{cook.id}/password', {'password': '123'})[0], 400)
        self.assertEqual(manager.ok('post', f'staff/{cook.id}/password', {'password': 'kitchen-door-42', 'mustChange': False})['password'], 'kitchen-door-42')
        data = Api(self.client).ok('post', 'auth/login', {'email': 'carl@test.io', 'password': 'kitchen-door-42'})
        self.assertFalse(data['user']['mustChangePassword'])

    def test_tour_is_for_new_staff_only_and_shown_once(self):
        self.assertTrue(self.boot['user']['tourSeen'])
        cook = self.join('Carl', 'Cook')
        self.assertFalse(cook.ok('get', 'bootstrap')['user']['tourSeen'])
        self.assertTrue(cook.ok('post', 'auth/tour')['user']['tourSeen'])
        self.assertTrue(cook.ok('get', 'bootstrap')['user']['tourSeen'])

    def test_who_may_reset_whom(self):
        manager, cook = self.join('Mia', 'Manager'), self.join('Carl', 'Cook')
        owner_id = self.boot['user']['id']
        self.assertEqual(cook.call('post', f'staff/{manager.id}/password')[0], 403)
        self.assertEqual(manager.call('post', f'staff/{owner_id}/password')[0], 403)
        self.assertEqual(manager.call('post', f'staff/{manager.id}/password')[0], 409)
        self.assertIn('password', self.owner.ok('post', f'staff/{manager.id}/password'))
        # someone from another restaurant is simply not found
        other = Api(self.client).ok('post', 'auth/register-restaurant', {'restaurantName': 'Other', 'name': 'Pat', 'email': 'pat@other.io', 'password': PW})
        self.assertEqual(self.owner.call('post', f'staff/{other["user"]["id"]}/password')[0], 404)


class Messages(Base):
    def send(self, api, to, subject='Friday', body='Can you cover my shift?'):
        mid = str(uuid.uuid4())
        return mid, api.call('post', 'messages', {'id': mid, 'to': to, 'subject': subject, 'body': body})

    def test_send_read_and_delete(self):
        cook, server = self.join('Carl', 'Cook'), self.join('Sam', 'Server')
        boot = cook.ok('get', 'bootstrap')
        self.assertEqual(boot['messages'], [])
        v = ','.join(f'{k}:{n}' for k, n in boot['versions'].items())
        self.assertEqual(cook.call('get', f'sync?day={boot["day"]}&v={v}')[0], 204)
        mid, (status, data) = self.send(self.owner, [cook.id])
        self.assertEqual(status, 200)
        self.assertEqual([(m['id'], m['sent'], m['inbox'], m['toIds']) for m in data['messages']], [(mid, True, False, [cook.id])])
        # the cook's device hears about it on its next sync; nobody else's box moves
        data = cook.ok('get', f'sync?day={boot["day"]}&v={v}')
        self.assertEqual(list(data), ['messages', 'versions'])
        self.assertEqual([(m['subject'], m['read'], m['inbox']) for m in data['messages']], [('Friday', False, True)])
        self.assertEqual(server.ok('get', 'bootstrap')['messages'], [])
        self.assertTrue(cook.ok('post', f'messages/{mid}/read')['messages'][0]['read'])
        # removing it from one box leaves the other person's copy
        self.assertEqual(cook.ok('delete', f'messages/{mid}')['messages'], [])
        self.assertEqual(len(self.owner.ok('get', 'bootstrap')['messages']), 1)
        self.assertEqual(self.owner.ok('delete', f'messages/{mid}')['messages'], [])
        from core.models import Message
        self.assertFalse(Message.objects.exists())

    def test_messages_stay_inside_the_restaurant_and_need_a_subject(self):
        cook = self.join('Carl', 'Cook')
        other = Api(self.client).ok('post', 'auth/register-restaurant', {'restaurantName': 'Other', 'name': 'Pat', 'email': 'pat@other.io', 'password': PW})
        self.assertEqual(self.send(cook, [other['user']['id']])[1][0], 400)
        self.assertEqual(self.send(cook, [])[1][0], 400)
        self.assertEqual(self.send(cook, [self.boot['user']['id']], subject=' ')[1][0], 400)
        pending = self.join('Nia')
        self.assertEqual(self.send(cook, [pending.id])[1][0], 400)
        self.assertEqual(pending.call('post', 'messages', {'id': str(uuid.uuid4()), 'to': [cook.id], 'subject': 'Hi', 'body': 'x'})[0], 403)
        mid, (status, _) = self.send(cook, [self.boot['user']['id'], cook.id])
        self.assertEqual(status, 200)
        # someone who was not sent the message cannot mark or remove it
        server = self.join('Sam', 'Server')
        server.ok('delete', f'messages/{mid}')
        self.assertEqual(len(self.owner.ok('get', 'bootstrap')['messages']), 1)


class DeliveryApps(Base):
    def connect(self, **extra):
        data = self.owner.ok('put', 'connections/channels/ubereats', {'enabled': True, **extra})
        ch = next(c for c in data['connections']['channels'] if c['provider'] == 'ubereats')
        return ch['key']

    def send(self, key, oid='UE-1', headers=None, **extra):
        body = {'id': oid, 'displayId': 'A1B2', 'type': 'delivery', 'customer': {'name': 'Dana'}, 'items': [
            {'name': 'classic poutine', 'quantity': 2, 'price': 15.0, 'modifiers': [{'name': 'Extra gravy', 'price': 1.5}]},
            {'name': 'Mystery special', 'quantity': 1, 'price': 9.25},
        ], **extra}
        res = self.client.post(f'/api/hooks/ubereats/{key}', data=json.dumps(body), content_type='application/json', **(headers or {}))
        return res.status_code, json.loads(res.content)

    def test_order_arrives_is_accepted_cooked_and_handed_over(self):
        key = self.connect()
        status, reply = self.send(key)
        self.assertEqual((status, reply['status']), (200, 'pending'))
        # the same order sent twice is one cheque
        self.assertEqual(self.send(key)[1]['orderNumber'], reply['orderNumber'])
        o = Order.objects.get(ext_id='UE-1')
        self.assertEqual((o.source, o.type, o.kitchen, o.ext['state'], o.customer_name), ('Uber Eats', 'delivery', 'none', 'pending', 'Dana'))
        # prices are the app's; a known item goes to its own station, an unknown one still prints
        self.assertEqual([(line['unitPrice'], line['qty'], bool(line['itemId'])) for line in o.lines], [(16.5, 2, True), (9.25, 1, False)])
        boot = self.owner.ok('get', 'bootstrap')
        self.assertEqual(next(x for x in boot['orders'] if x['id'] == str(o.id))['ext']['state'], 'pending')
        # it cannot be paid or edited at the till: the app holds the money
        self.assertEqual(self.owner.call('post', f'orders/{o.id}/payments', {'payment': {'method': 'Cash', 'amount': 5}, 'tip': 0})[0], 409)
        self.assertEqual(self.owner.call('post', f'orders/{o.id}/channel', {'action': 'complete'})[0], 409)
        data = self.owner.ok('post', f'orders/{o.id}/channel', {'action': 'accept'})
        self.assertEqual(data['orders'][0]['kitchen'], 'new')
        self.owner.ok('post', f'orders/{o.id}/kitchen', {'kitchen': 'ready'})
        self.assertEqual(json.loads(self.client.get(f'/api/hooks/ubereats/{key}/orders/UE-1').content)['status'], 'ready')
        data = self.owner.ok('post', f'orders/{o.id}/channel', {'action': 'complete'})['orders'][0]
        self.assertEqual((data['status'], data['payments'][0]['method']), ('paid', 'Uber Eats'))
        self.assertEqual(data['payments'][0]['amount'], calc_totals(o.lines, None, 'ON')['total'])

    def test_wrong_address_paused_channel_and_signature(self):
        key = self.connect()
        self.assertEqual(self.send('not-the-key')[0], 404)
        self.owner.ok('put', 'connections/channels/ubereats', {'enabled': False})
        self.assertEqual(self.send(key)[0], 409)
        self.owner.ok('put', 'connections/channels/ubereats', {'enabled': True, 'secret': 's' * 32})
        self.assertEqual(self.send(key)[0], 401)
        import hashlib
        import hmac
        body = json.dumps({'id': 'UE-2', 'items': [{'name': 'Tea', 'price': 3}]})
        sig = hmac.new(b's' * 32, body.encode(), hashlib.sha256).hexdigest()
        res = self.client.post(f'/api/hooks/ubereats/{key}', data=body, content_type='application/json', HTTP_X_SIGNATURE=f'sha256={sig}')
        self.assertEqual(res.status_code, 200)
        # a new address makes the old one useless
        data = self.owner.ok('put', 'connections/channels/ubereats', {'newAddress': True, 'secret': ''})
        self.assertNotEqual(next(c for c in data['connections']['channels'] if c['provider'] == 'ubereats')['key'], key)
        self.assertEqual(self.send(key)[0], 404)

    def test_auto_accept_reject_cancel_and_who_may_connect(self):
        server = self.join('Sam', 'Server')
        self.assertEqual(server.call('put', 'connections/channels/doordash', {'enabled': True})[0], 403)
        self.assertIsNone(server.ok('get', 'bootstrap')['connections'])
        key = self.connect(autoAccept=True)
        self.send(key, 'UE-5')
        o = Order.objects.get(ext_id='UE-5')
        self.assertEqual((o.kitchen, o.ext['state']), ('new', 'accepted'))
        # the app cancels: the cheque is voided
        self.assertEqual(json.loads(self.client.post(f'/api/hooks/ubereats/{key}/orders/UE-5/cancel', content_type='application/json').content)['status'], 'cancelled')
        self.send(key, 'UE-6')
        o = Order.objects.get(ext_id='UE-6')
        self.assertEqual(server.ok('post', f'orders/{o.id}/channel', {'action': 'reject'})['orders'][0]['status'], 'void')
        self.assertEqual(json.loads(self.client.get(f'/api/hooks/ubereats/{key}/orders/UE-6').content)['status'], 'rejected')
        # the test button makes a sample order
        data = self.owner.ok('post', 'connections/channels/ubereats/test')
        self.assertTrue(data['orders'][0]['ext']['test'])


class OnlineBooking(Base):
    def open(self, **rules):
        data = self.owner.ok('patch', 'settings', {'booking': {'enabled': True, 'minNoticeMin': 0, **rules}})
        return data['bookingCode']

    def page(self, code, day, party=2):
        res = self.client.get(f'/api/public/booking/{code}?date={day}&party={party}')
        return res.status_code, json.loads(res.content)

    def book(self, code, at, party=2, **extra):
        res = self.client.post(f'/api/public/booking/{code}', data=json.dumps({'name': 'Gina Guest', 'phone': '416 555 0199', 'party': party, 'at': at, **extra}), content_type='application/json')
        return res.status_code, json.loads(res.content)

    def test_link_is_closed_until_switched_on(self):
        code = self.boot['bookingCode']
        self.assertEqual(self.client.get(f'/api/public/booking/{code}').status_code, 404)
        self.open()
        self.assertEqual(self.client.get(f'/api/public/booking/{code}').status_code, 200)
        self.assertEqual(self.client.get('/api/public/booking/nope').status_code, 404)

    def test_guest_books_a_free_time_and_the_restaurant_confirms(self):
        code = self.open()
        r = Restaurant.objects.get()
        day = (state.today_of(r) + timedelta(days=2)).isoformat()
        status, page = self.page(code, day)
        self.assertEqual((status, page['restaurant']['name']), (200, 'Test Bistro'))
        # 11:30 to 22:00, 90-minute sittings every 30 minutes: last table at 20:30
        self.assertEqual((page['slots'][0]['min'], page['slots'][-1]['min'], len(page['slots'])), (690, 1230, 19))
        slot = next(s for s in page['slots'] if s['min'] == 1140)
        status, mine = self.book(code, slot['at'], note='Birthday')
        self.assertEqual((status, mine['status'], mine['min'], mine['date']), (200, 'pending', 1140, day))
        boot = self.owner.ok('get', 'bootstrap')
        res = next(x for x in boot['reservations'] if x['id'] == mine['id'])
        self.assertEqual((res['channel'], res['status'], res['name'], bool(res['tableId'])), ('Online', 'pending', 'Gina Guest', True))
        self.assertTrue(any(c['phone'] == '416 555 0199' for c in boot['customers']))
        self.owner.ok('post', f'reservations/{mine["id"]}/status', {'status': 'confirmed'})
        seen = json.loads(self.client.get(f'/api/public/booking/{code}/{mine["id"]}').content)
        self.assertEqual(seen['status'], 'confirmed')
        # the guest cancels from their link
        self.assertEqual(json.loads(self.client.post(f'/api/public/booking/{code}/{mine["id"]}', content_type='application/json').content)['status'], 'cancelled')
        self.assertEqual(self.client.post(f'/api/public/booking/{code}/{mine["id"]}', content_type='application/json').status_code, 409)

    def test_a_full_room_and_bad_requests_are_refused(self):
        code = self.open(maxCovers=4, autoConfirm=True)
        r = Restaurant.objects.get()
        day = (state.today_of(r) + timedelta(days=3)).isoformat()
        slots = self.page(code, day)[1]['slots']
        at = next(s for s in slots if s['min'] == 1080)['at']
        self.assertEqual(self.book(code, at, party=4)[1]['status'], 'confirmed')
        # the room is full for the whole sitting, and free again once it ends
        free = {s['min']: s['free'] for s in self.page(code, day)[1]['slots']}
        self.assertEqual((free[1020], free[1080], free[1140], free[1170], free[990]), (False, False, False, True, True))
        self.assertEqual(self.book(code, at)[0], 409)
        self.assertEqual(self.book(code, at + 60000)[0], 409)          # not a bookable time
        self.assertEqual(self.book(code, slots[0]['at'], party=40)[0], 400)
        self.assertEqual(self.book(code, slots[0]['at'], phone='12')[0], 400)
        self.assertEqual(self.page(code, (state.today_of(r) + timedelta(days=90)).isoformat())[0], 400)

    def test_closed_days_and_rules(self):
        r = Restaurant.objects.get()
        day = state.today_of(r) + timedelta(days=4)
        hours = [{'open': 600, 'close': 900, 'closed': i == (day.weekday() + 1) % 7} for i in range(7)]
        code = self.open(hours=hours, slotMin=60, durationMin=60)
        self.assertEqual(self.page(code, day.isoformat())[1]['slots'], [])
        nxt = self.page(code, (day + timedelta(days=1)).isoformat())[1]
        self.assertEqual([s['min'] for s in nxt['slots']], [600, 660, 720, 780, 840])
        self.owner.ok('patch', 'settings', {'booking': {'closedDates': [(day + timedelta(days=1)).isoformat()]}})
        self.assertEqual(self.page(code, (day + timedelta(days=1)).isoformat())[1]['slots'], [])
        self.assertEqual(self.owner.call('patch', 'settings', {'booking': {'hours': hours[:3]}})[0], 400)
        # a new link replaces the old one
        new = self.owner.ok('post', 'booking/new-link')['bookingCode']
        self.assertNotEqual(new, code)
        self.assertEqual(self.client.get(f'/api/public/booking/{code}').status_code, 404)


class CardTerminal(Base):
    def test_simulated_terminal_pays_the_cheque_once(self):
        self.owner.ok('patch', 'settings', {'terminal': {'mode': 'simulated'}})
        oid, _ = self.ring()
        o = Order.objects.get(pk=oid)
        total = calc_totals(o.lines, None, 'ON')['total']
        self.assertEqual(self.owner.call('post', f'orders/{oid}/terminal', {'amount': total + 5, 'method': 'Visa'})[0], 409)
        cid = self.owner.ok('post', f'orders/{oid}/terminal', {'amount': total, 'tip': 0, 'method': 'Visa'})['charge']['id']
        self.assertEqual(self.owner.ok('get', f'terminal/charges/{cid}')['charge']['status'], 'pending')
        from core import connect
        connect.SIMULATED_MS = 0
        try:
            done = self.owner.ok('get', f'terminal/charges/{cid}')
            again = self.owner.ok('get', f'terminal/charges/{cid}')
        finally:
            connect.SIMULATED_MS = 3000
        self.assertEqual((done['charge']['status'], done['settled'], done['orders'][0]['status']), ('succeeded', True, 'paid'))
        self.assertEqual(len(again['orders'][0]['payments']), 1)

    def test_cancel_standalone_and_drawer(self):
        oid, _ = self.ring()
        # standalone: the amount is keyed on the machine, nothing is sent to a terminal
        self.assertEqual(self.owner.call('post', f'orders/{oid}/terminal', {'amount': 5, 'method': 'Visa'})[0], 409)
        self.owner.ok('patch', 'settings', {'terminal': {'mode': 'simulated'}})
        cid = self.owner.ok('post', f'orders/{oid}/terminal', {'amount': 5, 'method': 'Visa'})['charge']['id']
        self.assertEqual(self.owner.ok('post', f'terminal/charges/{cid}/cancel')['charge']['status'], 'cancelled')
        self.assertEqual(Order.objects.get(pk=oid).payments, [])
        # a payment left behind by a reloaded till does not block the next one
        self.owner.ok('post', f'orders/{oid}/terminal', {'amount': 5, 'method': 'Visa'})
        self.owner.ok('post', f'orders/{oid}/terminal', {'amount': 5, 'method': 'Visa'})
        # the processor key: owner only, and a malformed one is refused before anything is called
        manager = self.join('Mia', 'Manager')
        self.assertEqual(manager.call('put', 'connections/terminal/stripe', {'key': 'sk_test_' + 'x' * 30})[0], 403)
        self.assertEqual(self.owner.call('put', 'connections/terminal/stripe', {'key': 'hello'})[0], 400)
        self.assertEqual(self.owner.call('put', 'connections/terminal/square', {'key': 'short'})[0], 400)
        self.assertEqual(self.owner.call('put', 'connections/terminal/nope', {'key': 'x'})[0], 404)
        self.assertNotIn('stripeKey', json.dumps(self.owner.ok('get', 'bootstrap')))
        # opening the drawer without a sale is a permission
        server = self.join('Sam', 'Server')
        self.assertEqual(server.call('post', 'drawer/open', {})[0], 403)
        self.assertEqual(manager.call('post', 'drawer/open', {'reason': 'Change for the bar'})[0], 200)

    def test_any_machine_through_the_bridge(self):
        data = self.owner.ok('put', 'connections/terminal/bridge', {})
        key = data['connections']['terminal']['bridge']['key']
        self.owner.ok('patch', 'settings', {'terminal': {'mode': 'bridge'}})
        oid, _ = self.ring()
        total = calc_totals(Order.objects.get(pk=oid).lines, None, 'ON')['total']
        cid = self.owner.ok('post', f'orders/{oid}/terminal', {'amount': total, 'method': 'Visa', 'reader': 'Front till'})['charge']['id']
        self.assertEqual(self.client.get('/api/terminal-bridge/' + 'x' * 30 + '/next').status_code, 404)
        # an adapter for another machine is not handed it; the right one is, once
        self.assertEqual(self.client.get(f'/api/terminal-bridge/{key}/next?terminal=Bar').status_code, 204)
        job = json.loads(self.client.get(f'/api/terminal-bridge/{key}/next?terminal=Front%20till').content)['charge']
        self.assertEqual((job['id'], job['amount'], job['currency']), (cid, int(round(total * 100)), 'CAD'))
        self.assertEqual(self.client.get(f'/api/terminal-bridge/{key}/next').status_code, 204)
        self.assertTrue(self.owner.ok('get', 'bootstrap')['connections']['terminal']['bridge']['online'])
        # the till asks to stop: only the adapter knows whether the card was charged, so it is asked, not assumed
        self.assertEqual(self.owner.ok('post', f'terminal/charges/{cid}/cancel')['charge']['status'], 'pending')
        self.assertEqual(json.loads(self.client.get(f'/api/terminal-bridge/{key}/next').content)['cancel'], [cid])
        # too late — the machine approved it: the payment is recorded, with the card the guest used
        post = lambda body: self.client.post(f'/api/terminal-bridge/{key}/charges/{cid}', data=json.dumps(body), content_type='application/json')
        self.assertEqual(json.loads(post({'status': 'approved', 'brand': 'Mastercard', 'reference': 'AUTH-7781'}).content)['status'], 'succeeded')
        post({'status': 'approved', 'brand': 'Mastercard'})  # reported twice: still one payment
        o = Order.objects.get(pk=oid)
        self.assertEqual((o.status, o.payments), ('paid', [{'method': 'Mastercard', 'amount': total, 'via': 'bridge', 'ref': 'AUTH-7781'}]))
        self.assertEqual(self.owner.ok('get', f'terminal/charges/{cid}')['settled'], True)
        # a declined card leaves the cheque open; a refund of a bridge payment needs no processor call
        oid2, _ = self.ring()
        cid2 = self.owner.ok('post', f'orders/{oid2}/terminal', {'amount': 5, 'method': 'Visa'})['charge']['id']
        self.client.get(f'/api/terminal-bridge/{key}/next')
        self.client.post(f'/api/terminal-bridge/{key}/charges/{cid2}', data=json.dumps({'status': 'declined', 'message': 'Insufficient funds'}), content_type='application/json')
        self.assertEqual(self.owner.ok('get', f'terminal/charges/{cid2}')['charge'], {'id': cid2, 'status': 'failed', 'message': 'Insufficient funds', 'amount': 5.0})
        self.assertEqual(Order.objects.get(pk=oid2).payments, [])
        self.assertEqual(self.owner.ok('post', f'orders/{oid}/status', {'status': 'refunded'})['orders'][0]['status'], 'refunded')
        # disconnecting the bridge closes its address
        self.owner.ok('delete', 'connections/terminal/bridge')
        self.assertEqual(self.client.get(f'/api/terminal-bridge/{key}/next').status_code, 404)

    def test_bridge_that_is_not_running_fails_the_payment(self):
        self.owner.ok('patch', 'settings', {'terminal': {'mode': 'bridge'}})
        oid, _ = self.ring()
        self.assertEqual(self.owner.call('post', f'orders/{oid}/terminal', {'amount': 5, 'method': 'Visa'})[0], 409)
        self.owner.ok('put', 'connections/terminal/bridge', {})
        cid = self.owner.ok('post', f'orders/{oid}/terminal', {'amount': 5, 'method': 'Visa'})['charge']['id']
        from core import connect
        connect.BRIDGE_WAIT_MS = 0
        try:
            self.assertEqual(self.owner.ok('get', f'terminal/charges/{cid}')['charge']['status'], 'failed')
        finally:
            connect.BRIDGE_WAIT_MS = 20000


class MenuSetup(Base):
    """Categories and option groups belong to the restaurant and can be changed."""

    def test_categories_and_options_are_editable(self):
        boot = self.owner.ok('get', 'bootstrap')
        cats = boot['categories']
        self.assertIn('Mains', cats)
        self.assertTrue(any(g['id'] == 'side' for g in boot['modifierGroups']))
        mains = sum(1 for m in boot['menu'] if m['category'] == 'Mains')
        # rename one, add one, reorder: items follow the rename
        new = [{'name': 'Brunch'}] + [{'name': 'Plates', 'was': 'Mains'} if c == 'Mains' else {'name': c} for c in cats]
        data = self.owner.ok('put', 'menu/categories', {'categories': new})
        self.assertEqual(data['categories'][0], 'Brunch')
        self.assertNotIn('Mains', data['categories'])
        self.assertEqual(sum(1 for m in data['menu'] if m['category'] == 'Plates'), mains)
        # a category with items cannot be dropped; an empty one can; names are unique
        self.assertEqual(self.owner.call('put', 'menu/categories', {'categories': [c for c in new if c['name'] != 'Plates']})[0], 409)
        self.assertEqual(self.owner.call('put', 'menu/categories', {'categories': new + [{'name': 'brunch'}]})[0], 400)
        self.assertEqual(self.owner.call('put', 'menu/categories', {'categories': []})[0], 400)
        self.assertNotIn('Brunch', self.owner.ok('put', 'menu/categories', {'categories': new[1:]})['categories'])
        # an item cannot be saved into a category that does not exist
        item = {'name': 'Eggs Benny', 'category': 'Brunch', 'price': 16, 'cost': 4, 'emoji': '', 'taxClass': 'food', 'station': 'Grill', 'description': '', 'modifierGroups': ['eggs', 'nope'], 'allergens': [], 'dietary': [], 'available': True, 'popular': False}
        mid = str(uuid.uuid4())
        self.assertEqual(self.owner.call('put', f'menu/{mid}', item)[0], 400)
        self.owner.ok('put', 'menu/categories', {'categories': new})
        # a new option group with priced choices
        group = {'name': 'Egg style', 'required': True, 'multi': False, 'options': [{'name': 'Poached', 'price': 0}, {'name': 'Double eggs', 'price': 2.5}]}
        data = self.owner.ok('put', 'menu/groups/eggs', group)
        self.assertEqual(next(g for g in data['modifierGroups'] if g['id'] == 'eggs')['options'][1], {'name': 'Double eggs', 'price': 2.5})
        self.assertEqual(self.owner.call('put', 'menu/groups/eggs2', group)[0], 400)   # same name
        self.assertEqual(self.owner.call('put', 'menu/groups/eggs', {**group, 'options': []})[0], 400)
        saved = self.owner.ok('put', f'menu/{mid}', item)['menuItem']
        self.assertEqual(saved['modifierGroups'], ['eggs'])   # an unknown group is dropped
        # the till prices the option from the restaurant's own group
        line = {'id': 'l1', 'itemId': mid, 'qty': 1, 'modifiers': ['Double eggs'], 'note': ''}
        order = self.owner.ok('put', f'orders/{uuid.uuid4()}', {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': None, 'lines': [line]})['orders'][0]
        self.assertEqual(order['lines'][0]['unitPrice'], 18.5)
        # changing the price of a choice applies to new lines only
        self.owner.ok('put', 'menu/groups/eggs', {**group, 'options': [{'name': 'Poached', 'price': 0}, {'name': 'Double eggs', 'price': 3}]})
        again = self.owner.ok('put', f'orders/{uuid.uuid4()}', {'type': 'takeout', 'guests': 1, 'customerName': '', 'discount': None, 'lines': [line]})['orders'][0]
        self.assertEqual(again['lines'][0]['unitPrice'], 19)
        # removing the group takes it off the item; deleting the item leaves rung cheques alone
        data = self.owner.ok('delete', 'menu/groups/eggs')
        self.assertEqual(next(m for m in data['menu'] if m['id'] == mid)['modifierGroups'], [])
        data = self.owner.ok('delete', f'menu/{mid}')
        self.assertFalse(any(m['id'] == mid for m in data['menu']))
        self.assertEqual(len(self.owner.ok('get', 'bootstrap')['orders']), 2)
        # servers cannot change the menu set-up
        server = self.join('Sam', 'Server')
        self.assertEqual(server.call('put', 'menu/categories', {'categories': new})[0], 403)
        self.assertEqual(server.call('delete', 'menu/groups/side')[0], 403)


class Extras(Base):
    """Purchase orders and the emailed password-reset link."""

    def test_purchase_orders_are_recorded_and_received_into_stock(self):
        from django.core import mail
        stock = self.owner.ok('get', 'bootstrap')['inventory']
        a, b = stock[0], stock[1]
        orders = [
            {'supplier': a['supplier'], 'email': 'orders@supplier.example', 'note': 'Before Friday', 'lines': [{'itemId': a['id'], 'qty': 6}]},
            {'supplier': 'Other Co', 'lines': [{'itemId': b['id'], 'qty': 2.5}]},
        ]
        data = self.owner.ok('post', 'purchase-orders', {'orders': orders})
        pos = {p['supplier']: p for p in data['purchaseOrders']}
        first, second = pos[a['supplier']], pos['Other Co']
        self.assertEqual((first['status'], first['lines'][0]['name'], first['total'], first['emailed']), ('ordered', a['name'], round(6 * a['unitCost'], 2), True))
        self.assertEqual((second['emailed'], second['number'] != first['number']), (False, True))
        self.assertEqual(data['supplierEmails'][a['supplier']], 'orders@supplier.example')
        # the supplier with an address was emailed the order; the other was not
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['orders@supplier.example'])
        self.assertIn(a['name'], mail.outbox[0].body)
        self.assertIn(first['number'], mail.outbox[0].subject)
        # nothing reaches stock until the delivery is received; a short delivery adds what came
        self.assertEqual(next(i for i in data['inventory'] if i['id'] == a['id'])['onHand'], a['onHand'])
        data = self.owner.ok('post', f'purchase-orders/{first["id"]}', {'action': 'receive', 'received': {a['id']: 4}})
        self.assertEqual(next(i for i in data['inventory'] if i['id'] == a['id'])['onHand'], a['onHand'] + 4)
        self.assertEqual(next(p for p in data['purchaseOrders'] if p['id'] == first['id'])['status'], 'received')
        self.assertEqual(self.owner.call('post', f'purchase-orders/{first["id"]}', {'action': 'receive'})[0], 409)
        data = self.owner.ok('post', f'purchase-orders/{second["id"]}', {'action': 'cancel'})
        self.assertEqual(next(i for i in data['inventory'] if i['id'] == b['id'])['onHand'], b['onHand'])
        # bad requests, other restaurants and roles without the stock screen are refused
        self.assertEqual(self.owner.call('post', 'purchase-orders', {'orders': [{'supplier': 'X', 'lines': [{'itemId': str(uuid.uuid4()), 'qty': 1}]}]})[0], 409)
        self.assertEqual(self.owner.call('post', 'purchase-orders', {'orders': [{'supplier': 'X', 'email': 'nope', 'lines': [{'itemId': a['id'], 'qty': 1}]}]})[0], 400)
        self.assertEqual(self.join('Cara', 'Cook').call('post', 'purchase-orders', {'orders': orders})[0], 403)
        other = Api(self.client, Api(self.client).ok('post', 'auth/register-restaurant', {'restaurantName': 'Other', 'name': 'O', 'email': 'o@other.io', 'password': PW, 'timezone': 'America/Toronto'})['token'])
        self.assertEqual(other.call('post', f'purchase-orders/{second["id"]}', {'action': 'receive'})[0], 404)

    def test_forgot_password_link(self):
        import re
        from django.core import mail
        anon = Api(self.client)
        server = self.join('Sam', 'Server')
        # an unknown address gets the same answer and no email
        self.assertEqual(anon.ok('post', 'auth/forgot', {'email': 'nobody@test.io'}), {'ok': True})
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(anon.ok('post', 'auth/forgot', {'email': 'SAM@test.io'}), {'ok': True})
        self.assertEqual((len(mail.outbox), mail.outbox[0].to), (1, ['sam@test.io']))
        token = re.search(r'/reset/(\S+)', mail.outbox[0].body).group(1)
        self.assertEqual(anon.ok('get', f'auth/reset/{token}')['email'], 'sam@test.io')
        self.assertEqual(anon.call('get', 'auth/reset/not-a-token')[0], 410)
        self.assertEqual(anon.call('post', f'auth/reset/{token}', {'password': '123'})[0], 400)
        self.assertEqual(anon.call('post', f'auth/reset/{token}', {'password': PW})[0], 400)   # same as the current one
        self.assertEqual(anon.ok('post', f'auth/reset/{token}', {'password': 'brand-new-horse-7'})['email'], 'sam@test.io')
        # signed out everywhere, the old password is dead, the new one works, the link cannot be used twice
        self.assertEqual(server.call('get', 'bootstrap')[0], 401)
        self.assertEqual(anon.call('post', 'auth/login', {'email': 'sam@test.io', 'password': PW})[0], 401)
        self.assertEqual(anon.call('post', 'auth/login', {'email': 'sam@test.io', 'password': 'brand-new-horse-7'})[0], 200)
        self.assertEqual(anon.call('post', f'auth/reset/{token}', {'password': 'another-horse-8'})[0], 410)
        self.assertEqual(anon.call('get', f'auth/reset/{token}')[0], 410)


class TaxChoice(Base):
    """Sales tax is the restaurant's choice: its province's, its own, or none."""

    def total(self, order):
        from .tax import calc_totals
        return calc_totals(order['lines'], order['discount'], order.get('province') or 'ON')

    def pay(self, oid, amount):
        return self.owner.call('post', f'orders/{oid}/payments', {'payment': {'method': 'Visa', 'amount': amount}, 'tip': 0})

    def test_no_tax_own_taxes_and_old_cheques(self):
        from .tax import calc_totals, tax_code, taxes_for
        price = self.menu['Classic Poutine']['price']
        due = lambda code: calc_totals([{'taxClass': 'food', 'unitPrice': price, 'qty': 1}], None, code)['total']
        # by province (the default): Ontario HST
        self.assertEqual(calc_totals([{'taxClass': 'food', 'unitPrice': 100, 'qty': 1}], None, 'ON')['total'], 113)
        oid, _ = self.ring()
        self.assertEqual(self.pay(oid, due('ON'))[0], 200)
        paid = next(o for o in self.owner.ok('get', 'bootstrap')['orders'] if o['id'] == oid)
        self.assertEqual((paid['status'], paid['province']), ('paid', 'ON'))
        # no sales tax: the cheque is the menu price, and paying the old taxed amount is refused as too much
        data = self.owner.ok('patch', 'settings', {'salesTax': {'mode': 'none', 'taxes': []}})
        self.assertEqual(data['settings']['salesTax']['mode'], 'none')
        oid2, _ = self.ring()
        self.assertEqual(self.pay(oid2, due('ON'))[0], 409)
        self.assertEqual(self.pay(oid2, price)[0], 200)
        free = next(o for o in self.owner.ok('get', 'bootstrap')['orders'] if o['id'] == oid2)
        self.assertEqual((free['status'], free['province'], self.total(free)['taxes'], self.total(free)['total']), ('paid', 'NONE', [], price))
        # the cheque paid earlier still shows the tax it was charged
        self.assertEqual(self.total(paid)['total'], due('ON'))
        # the restaurant's own taxes
        own = [{'name': 'Service tax', 'rate': 8, 'appliesTo': 'all'}, {'name': 'Liquor', 'rate': 12.5, 'appliesTo': 'alcohol'}]
        data = self.owner.ok('patch', 'settings', {'salesTax': {'mode': 'custom', 'taxes': own}})
        r = Restaurant.objects.get(pk=data['restaurant']['id']) if 'restaurant' in data else Restaurant.objects.get(name='Test Bistro')
        self.assertEqual(tax_code(r.settings), 'C:Service tax|8|all;Liquor|12.5|alcohol')
        self.assertEqual(taxes_for(tax_code(r.settings)), [('Service tax', 8.0, 'all'), ('Liquor', 12.5, 'alcohol')])
        t = calc_totals([{'taxClass': 'food', 'unitPrice': 100, 'qty': 1}, {'taxClass': 'alcohol', 'unitPrice': 40, 'qty': 1}], None, tax_code(r.settings))
        self.assertEqual(([(x['name'], x['rate'], x['amount']) for x in t['taxes']], t['total']), ([('Service tax', 8, 11.2), ('Liquor', 12.5, 5.0)], 156.2))
        oid3, _ = self.ring()
        self.assertEqual(self.pay(oid3, due('C:Service tax|8|all'))[0], 200)
        self.assertEqual(next(o for o in self.owner.ok('get', 'bootstrap')['orders'] if o['id'] == oid3)['status'], 'paid')
        # guests ordering from their phone are shown the same tax
        self.owner.ok('patch', 'settings', {'ordering': {'takeout': True}})
        link = self.owner.ok('get', 'bootstrap')['orderCode']
        self.assertEqual(Api(self.client).ok('get', f'public/menu/{link}')['restaurant']['province'], 'C:Service tax|8|all;Liquor|12.5|alcohol')
        # what is refused
        bad = lambda v: self.owner.call('patch', 'settings', {'salesTax': v})[0]
        self.assertEqual(bad({'mode': 'custom', 'taxes': []}), 400)
        self.assertEqual(bad({'mode': 'custom', 'taxes': [{'name': 'A|B', 'rate': 5, 'appliesTo': 'all'}]}), 400)
        self.assertEqual(bad({'mode': 'custom', 'taxes': [{'name': 'A', 'rate': 500, 'appliesTo': 'all'}]}), 400)
        self.assertEqual(bad({'mode': 'custom', 'taxes': own + own}), 400)
        self.assertEqual(bad({'mode': 'sometimes'}), 400)
        # back to the province
        self.owner.ok('patch', 'settings', {'salesTax': {'mode': 'province', 'taxes': own}})
        self.assertEqual(tax_code(Restaurant.objects.get(pk=r.pk).settings), 'ON')

    def test_payroll_deductions_can_be_switched_off(self):
        data = self.owner.ok('patch', 'settings', {'payrollOn': {'cpp': False, 'ei': True, 'tax': False}})
        self.assertEqual(data['settings']['payrollOn'], {'cpp': False, 'ei': True, 'tax': False})
        self.assertEqual(self.owner.call('patch', 'settings', {'payrollOn': {'cpp': 'no'}})[0], 400)
        self.assertEqual(self.join('Sam', 'Server').call('patch', 'settings', {'payrollOn': {'cpp': True, 'ei': True, 'tax': True}})[0], 403)


class GuestOrdering(Base):
    """Guests order from a table's QR code or the takeout link; a photo of the code is not enough."""

    def setUp(self):
        super().setUp()
        self.anon = Api(self.client)
        self.owner.ok('patch', 'settings', {'ordering': {'qr': True, 'takeout': True}})
        self.r = Restaurant.objects.get()
        self.table = self.owner.ok('get', 'bootstrap')['tables'][0]
        self.key = self.table['qr']
        self.link = self.owner.ok('get', 'bootstrap')['orderCode']

    def basket(self, name='Classic Poutine', qty=1):
        return [{'itemId': self.menu[name]['id'], 'qty': qty, 'modifiers': [], 'note': ''}]

    def unlock(self, **body):
        return self.anon.call('post', f'public/table/{self.key}/unlock', {'code': state.table_code_of(self.r), **body})

    def test_scan_code_order_accept_and_add_more(self):
        page = self.anon.ok('get', f'public/table/{self.key}')
        self.assertEqual((page['table'], page['ordering'], page['unlocked'], page['needs']), (self.table['id'], True, False, {'code': True, 'location': False}))
        self.assertTrue(page['menu'])
        self.assertEqual(self.owner.ok('get', 'bootstrap')['tableCode'], state.table_code_of(self.r))
        # no pass, a made-up pass and a wrong code all fail
        self.assertEqual(self.anon.call('post', f'public/table/{self.key}/orders', {'lines': self.basket()})[0], 403)
        self.assertEqual(self.anon.call('post', f'public/table/{self.key}/orders', {'pass': f'{state.now_ms() + 99999}.abc', 'lines': self.basket()})[0], 403)
        wrong = f'{(int(state.table_code_of(self.r)) + 1) % 10000:04d}'
        self.assertEqual(self.anon.call('post', f'public/table/{self.key}/unlock', {'code': wrong})[1]['code'], 'code')
        status, data = self.unlock()
        self.assertEqual(status, 200)
        token = data['pass']
        self.assertTrue(self.anon.ok('get', f'public/table/{self.key}?pass={token}')['unlocked'])
        # the phone's price is ignored; the request waits for the restaurant
        w = self.anon.ok('post', f'public/table/{self.key}/orders', {'pass': token, 'name': 'Sam', 'lines': [{**self.basket(qty=2)[0], 'unitPrice': 0.01}]})
        self.assertEqual(w['status'], 'pending')
        boot = self.owner.ok('get', 'bootstrap')
        self.assertEqual([(x['tableId'], x['name'], x['lines'][0]['unitPrice']) for x in boot['webOrders']], [(self.table['id'], 'Sam', self.menu['Classic Poutine']['price'])])
        self.assertFalse(boot['orders'])
        done = self.owner.ok('post', f'web-orders/{w["id"]}', {'action': 'accept'})
        order = done['orders'][0]
        self.assertEqual((order['type'], order['source'], order['tableId'], order['kitchen'], order['lines'][0]['qty']), ('dine-in', 'QR', self.table['id'], 'new', 2))
        self.assertEqual(next(t for t in done['tables'] if t['id'] == self.table['id'])['status'], 'occupied')
        self.assertFalse(done['webOrders'])
        self.assertEqual(self.owner.call('post', f'web-orders/{w["id"]}', {'action': 'accept'})[0], 409)
        mine = self.anon.ok('get', f'public/order/{w["id"]}')
        self.assertEqual((mine['status'], mine['number'], mine['kitchen']), ('accepted', order['number'], 'new'))
        # a second round joins the same cheque
        w2 = self.anon.ok('post', f'public/table/{self.key}/orders', {'pass': token, 'lines': self.basket('Caesar Salad')})
        again = self.owner.ok('post', f'web-orders/{w2["id"]}', {'action': 'accept'})['orders'][0]
        self.assertEqual((again['id'], len(again['lines'])), (order['id'], 2))
        # paying clears the table: the same phone can no longer order to it
        due = balance_due(again['lines'], None, [], 0, 'ON')
        self.assertTrue(self.owner.ok('post', f'orders/{order["id"]}/payments', {'payment': {'method': 'Visa', 'amount': due}, 'tip': 0})['settled'])
        status, data = self.anon.call('post', f'public/table/{self.key}/orders', {'pass': token, 'lines': self.basket()})
        self.assertEqual((status, data['code']), (403, 'pass'))
        self.assertFalse(self.anon.ok('get', f'public/table/{self.key}?pass={token}')['unlocked'])

    def test_the_code_changes_every_day_and_on_request(self):
        today = state.today_of(self.r)
        codes = {state.table_code_of(self.r, today + timedelta(days=i)) for i in range(30)}
        self.assertGreater(len(codes), 25)
        old = state.table_code_of(self.r)
        cook = self.join('Cora', 'Cook')
        self.assertEqual(cook.call('post', 'ordering/new-code', {})[0], 403)
        new = self.owner.ok('post', 'ordering/new-code', {})['tableCode']
        self.assertNotEqual(new, old)
        self.assertEqual(self.anon.call('post', f'public/table/{self.key}/unlock', {'code': old})[0], 403)
        self.r.refresh_from_db()
        self.assertEqual(self.unlock()[0], 200)
        # guessing is cut off
        cache.clear()
        results = [self.anon.call('post', f'public/table/{self.key}/unlock', {'code': 'nope'})[0] for _ in range(17)]
        self.assertEqual((results[0], results[-1]), (403, 429))

    def test_location_expiry_new_print_and_switching_off(self):
        self.assertEqual(self.owner.call('patch', 'settings', {'ordering': {'requireLocation': True}})[0], 400)
        self.owner.ok('patch', 'settings', {'ordering': {'requireLocation': True, 'lat': 43.6532, 'lng': -79.3832, 'radiusM': 100}})
        self.assertEqual(self.unlock()[1]['code'], 'location')
        self.assertEqual(self.unlock(lat=45.5019, lng=-73.5674, accuracy=20)[1]['code'], 'far')
        status, data = self.unlock(lat=43.6535, lng=-79.3830, accuracy=20)
        self.assertEqual(status, 200)
        # a pass runs out by itself
        t = self.r.tables.get(code=self.table['id'])
        from core import guest
        self.assertTrue(guest.pass_ok(self.r, t, data['pass']))
        self.assertFalse(guest.pass_ok(self.r, t, guest.make_pass(self.r, t, state.now_ms() - 1)))
        other = self.r.tables.exclude(pk=t.pk).first()
        self.assertFalse(guest.pass_ok(self.r, other, data['pass']))
        # a new print for one table kills the old code
        fresh = next(x for x in self.owner.ok('post', f'tables/{self.table["id"]}/qr', {})['tables'] if x['id'] == self.table['id'])['qr']
        self.assertNotEqual(fresh, self.key)
        self.assertEqual(self.anon.call('get', f'public/table/{self.key}')[0], 404)
        self.key = fresh
        self.owner.ok('patch', 'settings', {'ordering': {'qr': False, 'requireLocation': False}})
        self.assertFalse(self.anon.ok('get', f'public/table/{self.key}')['ordering'])
        self.assertEqual(self.unlock()[1]['code'], 'closed')

    def test_auto_accept_reject_and_cancel(self):
        self.owner.ok('patch', 'settings', {'ordering': {'autoAccept': True, 'requireCode': False}})
        token = self.anon.ok('post', f'public/table/{self.key}/unlock', {})['pass']
        w = self.anon.ok('post', f'public/table/{self.key}/orders', {'pass': token, 'lines': self.basket()})
        self.assertEqual((w['status'], w['kitchen']), ('accepted', 'new'))
        self.assertIsNone(self.owner.ok('get', 'bootstrap')['tableCode'])
        # switching the code back on shows it in the same answer
        self.assertEqual(self.owner.ok('patch', 'settings', {'ordering': {'requireCode': True}})['tableCode'], state.table_code_of(self.r))
        self.owner.ok('patch', 'settings', {'ordering': {'requireCode': False}})
        self.owner.ok('patch', 'settings', {'ordering': {'autoAccept': False}})
        w = self.anon.ok('post', f'public/table/{self.key}/orders', {'pass': token, 'lines': self.basket()})
        self.owner.ok('post', f'web-orders/{w["id"]}', {'action': 'reject', 'reason': 'Kitchen is closed'})
        mine = self.anon.ok('get', f'public/order/{w["id"]}')
        self.assertEqual((mine['status'], mine['reason']), ('rejected', 'Kitchen is closed'))
        w = self.anon.ok('post', f'public/table/{self.key}/orders', {'pass': token, 'lines': self.basket()})
        self.assertEqual(self.anon.ok('post', f'public/order/{w["id"]}', {})['status'], 'cancelled')
        self.assertEqual(self.owner.call('post', f'web-orders/{w["id"]}', {'action': 'accept'})[0], 409)
        self.assertEqual(self.join('Cora', 'Cook').call('post', f'web-orders/{w["id"]}', {'action': 'accept'})[0], 403)
        # 86'd items and empty baskets are refused
        self.owner.ok('post', f'menu/{self.menu["Classic Poutine"]["id"]}/available', {'available': False})
        self.assertEqual(self.anon.call('post', f'public/table/{self.key}/orders', {'pass': token, 'lines': self.basket()})[1]['code'], 'unavailable')
        self.assertEqual(self.anon.call('post', f'public/table/{self.key}/orders', {'pass': token, 'lines': []})[0], 400)

    def test_menu_link_takes_takeout_only(self):
        page = self.anon.ok('get', f'public/menu/{self.link}')
        self.assertTrue(page['takeout'] and page['menu'])
        self.assertNotIn('table', page)
        self.assertEqual(self.anon.call('post', f'public/menu/{self.link}/orders', {'name': 'Sam', 'phone': '12', 'lines': self.basket()})[0], 400)
        # asking for a table through the link changes nothing: it is takeout whatever is sent
        w = self.anon.ok('post', f'public/menu/{self.link}/orders', {'name': 'Sam', 'phone': '416-555-0199', 'type': 'dine-in', 'tableId': self.table['id'], 'table': self.table['id'], 'lines': self.basket()})
        self.assertEqual((w['kind'], w['table']), ('takeout', None))
        order = self.owner.ok('post', f'web-orders/{w["id"]}', {'action': 'accept'})['orders'][0]
        self.assertEqual((order['type'], order['source'], order['tableId'], order['customerName']), ('takeout', 'Online', None, 'Sam · 416-555-0199'))
        self.assertTrue(all(t['status'] == 'available' for t in self.owner.ok('get', 'bootstrap')['tables']))
        # the link's code does not open a table, and a table's key does not open the link
        self.assertEqual(self.anon.call('post', f'public/table/{self.link}/orders', {'lines': self.basket()})[0], 404)
        self.assertEqual(self.anon.call('get', f'public/menu/{self.key}')[0], 404)
        self.owner.ok('patch', 'settings', {'ordering': {'takeout': False}})
        self.assertFalse(self.anon.ok('get', f'public/menu/{self.link}')['takeout'])
        self.assertEqual(self.anon.call('post', f'public/menu/{self.link}/orders', {'name': 'Sam', 'phone': '416-555-0199', 'lines': self.basket()})[1]['code'], 'closed')
        old = self.link
        self.link = self.owner.ok('post', 'ordering/new-link', {})['orderCode']
        self.owner.ok('patch', 'settings', {'ordering': {'takeout': True}})
        self.assertEqual(self.anon.call('get', f'public/menu/{old}')[0], 404)
        self.assertEqual(self.anon.call('get', f'public/menu/{self.link}')[0], 200)

    def test_takeout_keeps_to_its_hours(self):
        from datetime import datetime
        from . import state
        r = Restaurant.objects.get(pk=self.owner.ok('get', 'bootstrap')['restaurant']['id'])
        order = lambda: self.anon.call('post', f'public/menu/{self.link}/orders', {'name': 'Sam', 'phone': '416-555-0199', 'lines': self.basket()})
        # without set hours the link takes orders whenever takeout is on
        page = self.anon.ok('get', f'public/menu/{self.link}')
        self.assertTrue(page['open'] and page['hours'] is None)
        # 2026-12-14 is a Monday (weekday 1 with Sunday = 0)
        hours = [{'open': 660, 'close': 1320, 'closed': False} for _ in range(7)]
        hours[1] = {'open': 1020, 'close': 120, 'closed': False}   # Monday 5 p.m. to 2 a.m.
        hours[2] = {'open': 660, 'close': 1320, 'closed': True}    # Tuesday closed
        data = self.owner.ok('patch', 'settings', {'ordering': {'limitHours': True, 'hours': hours}})
        self.assertEqual(data['settings']['ordering']['hours'][1], hours[1])
        o = state.ordering_of(Restaurant.objects.get(pk=r.id))
        def at(day, h, m=0, o=o):
            x = state.takeout_now(r, o, datetime(2026, 12, day, h, m))
            return {'open': x['open'], 'closesAt': x['closesAt'], 'next': x['next'] and {'inDays': x['next']['inDays'], 'at': x['next']['at']}}
        self.assertEqual(at(14, 12), {'open': False, 'closesAt': None, 'next': {'inDays': 0, 'at': 1020}})
        self.assertEqual(at(14, 17), {'open': True, 'closesAt': 120, 'next': None})
        self.assertEqual(at(15, 1, 59), {'open': True, 'closesAt': 120, 'next': None})      # still Monday night
        self.assertEqual(at(15, 2), {'open': False, 'closesAt': None, 'next': {'inDays': 1, 'at': 660}})  # Tuesday is closed
        self.assertEqual(at(13, 22), {'open': False, 'closesAt': None, 'next': {'inDays': 1, 'at': 1020}})
        # holidays: Thursday the 17th and Friday the 18th are closed dates
        hol = {**o, 'closedDates': ['2026-12-17', '2026-12-18']}
        self.assertEqual(at(17, 12, o=hol), {'open': False, 'closesAt': None, 'next': {'inDays': 2, 'at': 660}})
        self.assertTrue(state.takeout_now(r, hol, datetime(2026, 12, 17, 12))['closedToday'])
        self.assertEqual(state.takeout_now(r, hol, datetime(2026, 12, 17, 12))['next']['date'], '2026-12-19')
        self.assertEqual(at(16, 23, o=hol), {'open': False, 'closesAt': None, 'next': {'inDays': 3, 'at': 660}})
        # a holiday the day after a late night does not cut that night short
        self.assertEqual(at(15, 1, o={**o, 'closedDates': ['2026-12-15']}), {'open': True, 'closesAt': 120, 'next': None})
        # with no set hours a holiday still closes the whole day, and only that day
        free = {**o, 'limitHours': False, 'closedDates': ['2026-12-17']}
        self.assertEqual(at(17, 3, o=free), {'open': False, 'closesAt': None, 'next': {'inDays': 1, 'at': 0}})
        self.assertEqual(at(18, 0, o=free), {'open': True, 'closesAt': None, 'next': None})
        self.assertEqual(at(13, 21, 59)['closesAt'], 1320)
        # closed all of today: the page says so and the order is refused, whatever the phone sends
        now = state.local_now(r)
        today = (now.weekday() + 1) % 7
        shut = [{'open': 660, 'close': 1320, 'closed': i in (today, (today - 1) % 7)} for i in range(7)]
        self.owner.ok('patch', 'settings', {'ordering': {'hours': shut}})
        page = self.anon.ok('get', f'public/menu/{self.link}')
        self.assertTrue(page['takeout'] and not page['open'] and page['menu'])
        self.assertEqual((page['next']['inDays'], page['today'], len(page['hours'])), (1, today, 7))
        status, err = order()
        self.assertEqual((status, err['code']), (409, 'closed'))
        self.assertIn('opens tomorrow at 11 a.m.', err['error'] if 'error' in err else str(err))
        # open around the clock today: the order goes through
        self.owner.ok('patch', 'settings', {'ordering': {'hours': [{'open': 0, 'close': 1440, 'closed': False} for _ in range(7)]}})
        self.assertEqual(self.owner.call('patch', 'settings', {'ordering': {'hours': shut[:3]}})[0], 400)
        self.assertEqual(self.owner.call('patch', 'settings', {'ordering': {'hours': [{'open': 600, 'close': 600, 'closed': False}] * 7}})[0], 400)
        self.assertEqual(self.owner.call('patch', 'settings', {'ordering': {'hours': [{'open': 600, 'close': 900, 'closed': True}] * 7}})[0], 400)
        self.assertTrue(self.anon.ok('get', f'public/menu/{self.link}')['open'])
        # today as a holiday closes it even inside the hours; taking the date off opens it again
        day = state.today_of(r)
        saved = self.owner.ok('patch', 'settings', {'ordering': {'closedDates': [day.isoformat(), '2020-01-01', day.isoformat()]}})
        self.assertEqual(saved['settings']['ordering']['closedDates'], ['2020-01-01', day.isoformat()])
        page = self.anon.ok('get', f'public/menu/{self.link}')
        self.assertEqual((page['open'], page['closedToday'], page['closedDates'], page['next']['inDays']), (False, True, [day.isoformat()], 1))
        status, err = order()
        self.assertEqual((status, err['code']), (409, 'closed'))
        self.assertIn('closed today. Ordering opens tomorrow.', err['error'])
        self.assertEqual(self.owner.call('patch', 'settings', {'ordering': {'closedDates': ['25 December']}})[0], 400)
        self.owner.ok('patch', 'settings', {'ordering': {'closedDates': []}})
        self.assertEqual(order()[0], 200)


class MenuPhotoTests(Base):
    PNG = 'data:image/png;base64,' + __import__('base64').b64encode(b'\x89PNG\r\n\x1a\n' + b'0' * 200).decode()

    def test_photo_is_added_shown_to_guests_replaced_and_removed(self):
        item = self.boot['menu'][0]
        saved = self.owner.ok('put', f"menu/{item['id']}", {**item, 'photoData': self.PNG})['menuItem']
        key = saved['photo']
        self.assertTrue(key)
        res = self.client.get(f'/api/public/photo/{key}')
        self.assertEqual((res.status_code, res['Content-Type']), (200, 'image/png'))
        self.assertIn('immutable', res['Cache-Control'])
        # saving the item again with its key keeps the picture
        self.assertEqual(self.owner.ok('put', f"menu/{item['id']}", {**saved, 'price': 9})['menuItem']['photo'], key)
        # a new picture gets a new address and the old one is gone
        again = self.owner.ok('put', f"menu/{item['id']}", {**saved, 'photoData': self.PNG})['menuItem']
        self.assertNotEqual(again['photo'], key)
        self.assertEqual(self.client.get(f'/api/public/photo/{key}').status_code, 404)
        # guests see it on the menu link
        code = self.owner.ok('get', 'bootstrap')['orderCode']
        guest = self.client.get(f'/api/public/menu/{code}').json()
        self.assertEqual(next(m for m in guest['menu'] if m['id'] == item['id'])['photo'], again['photo'])
        # sending the item without the key takes the picture off
        gone = self.owner.ok('put', f"menu/{item['id']}", {**again, 'photo': None})['menuItem']
        self.assertIsNone(gone['photo'])
        self.assertEqual(self.client.get(f"/api/public/photo/{again['photo']}").status_code, 404)

    def test_only_pictures_are_accepted(self):
        item = self.boot['menu'][0]
        for bad in ('data:text/html;base64,PGI+', 'data:image/png;base64,' + 'A' * 400, 'hello'):
            self.assertEqual(self.owner.call('put', f"menu/{item['id']}", {**item, 'photoData': bad})[0], 400)

    def test_qr_screen_goes_to_roles_that_run_the_restaurant(self):
        self.assertIn('qr', self.boot['user']['screens'])
        roles = {r['name']: r['screens'] for r in self.boot['roles']}
        self.assertIn('qr', roles['Manager'])
        self.assertNotIn('qr', roles['Server'])


class FakeClover:
    """Stands in for Clover's servers: answers as their documentation says, and remembers what was asked."""

    def __init__(self):
        self.calls, self.pay, self.lookup, self.expires = [], None, (404, {}), 4102444800
        self.refund = (200, {'refund': {'id': 'RF1'}})

    def __call__(self, method, path, body=None, token='', serial='', idem=None, timeout=25):
        self.calls.append((method, path, body, token, serial, idem))
        if path == '/oauth/v2/token':
            return (200, {'access_token': 'tok-1', 'access_token_expiration': self.expires, 'refresh_token': 'ref-1', 'refresh_token_expiration': 4102444800}) if body['code'] == 'good-code' else (401, {'message': 'Invalid code'})
        if path == '/oauth/v2/refresh':
            return 200, {'access_token': 'tok-2', 'access_token_expiration': 4102444800, 'refresh_token': 'ref-2', 'refresh_token_expiration': 4102444800}
        if path.endswith('/devices'):
            return (200, {'elements': [{'id': 'd1', 'serial': 'C043UQ1', 'model': 'Clover Flex', 'productName': 'Flex'}]}) if token in ('tok-1', 'tok-2') else (401, {})
        if path == '/connect/v1/device/ping':
            return 200, {'connected': serial == 'C043UQ1'}
        if path == '/connect/v1/payments':
            return self.pay(body) if callable(self.pay) else self.pay
        if path.startswith('/connect/v1/payments/external/'):
            return self.lookup
        if path.endswith('/refunds'):
            return self.refund
        return 200, {}


def clover_ok(body, card='INTERAC', amount=None):
    return 200, {'payment': {'id': 'PAY1234567890', 'result': 'SUCCESS', 'amount': body['amount'] if amount is None else amount, 'externalPaymentId': body['externalPaymentId'], 'cardTransaction': {'cardType': card, 'type': 'AUTH', 'state': 'CLOSED'}}}


class CloverTerminal(Base):
    def setUp(self):
        super().setUp()
        from core import cardterm
        self.cardterm, self.fake = cardterm, FakeClover()
        self._http, cardterm._clover_http = cardterm._clover_http, self.fake
        self._settings = self.settings(CLOVER={'app_id': 'APP1', 'secret': 'shh', 'raid': 'RAID123456789', 'sandbox': True})
        self._settings.enable()
        self.addCleanup(self._settings.disable)
        self.addCleanup(lambda: setattr(cardterm, '_clover_http', self._http))

    def connect(self):
        self.owner.ok('put', 'connections/terminal/clover', {'code': 'good-code', 'merchantId': 'MERCH1'})
        self.owner.ok('patch', 'settings', {'terminal': {'mode': 'clover'}})

    def charge(self, amount=None):
        oid, _ = self.ring()
        total = calc_totals(Order.objects.get(pk=oid).lines, None, 'ON')['total']
        amount = total if amount is None else amount
        return oid, amount, self.owner.ok('post', f'orders/{oid}/terminal', {'amount': amount, 'method': 'Visa', 'reader': 'C043UQ1'})['charge']['id']

    def test_owner_connects_by_signing_in_at_clover(self):
        boot = self.owner.ok('get', 'bootstrap')['connections']['clover']
        self.assertEqual((boot['ready'], boot['appId'], boot['merchant']), (True, 'APP1', None))
        self.assertTrue(boot['authorizeUrl'].startswith('https://sandbox.dev.clover.com/oauth/v2/authorize'))
        manager = self.join('Mia', 'Manager')
        self.assertEqual(manager.call('put', 'connections/terminal/clover', {'code': 'good-code', 'merchantId': 'MERCH1'})[0], 403)
        self.assertEqual(self.owner.call('put', 'connections/terminal/clover', {'code': 'bad', 'merchantId': 'MERCH1'})[0], 400)
        data = self.owner.ok('put', 'connections/terminal/clover', {'code': 'good-code', 'merchantId': 'MERCH1'})
        self.assertEqual(data['connections']['terminal']['clover'], {'hasKey': True, 'live': False})
        self.assertEqual(data['connections']['clover']['merchant'], 'MERCH1')
        # nothing secret reaches a browser
        text_ = json.dumps(self.owner.ok('get', 'bootstrap'))
        self.assertTrue('tok-1' not in text_ and 'ref-1' not in text_ and 'shh' not in text_)
        self.owner.ok('patch', 'settings', {'terminal': {'mode': 'clover'}})
        self.assertEqual(self.owner.ok('get', 'terminal/readers')['readers'], [{'id': 'C043UQ1', 'label': 'Flex · C043UQ1', 'status': '', 'type': 'clover'}])
        self.owner.ok('delete', 'connections/terminal/clover')
        r = Restaurant.objects.get()
        self.assertTrue('cloverKey' not in r.secrets and 'cloverAuth' not in r.secrets)

    def test_without_the_app_details_clover_cannot_be_connected(self):
        with self.settings(CLOVER={'app_id': '', 'secret': '', 'raid': '', 'sandbox': False}):
            self.assertFalse(self.owner.ok('get', 'bootstrap')['connections']['clover']['ready'])
            self.assertEqual(self.owner.call('put', 'connections/terminal/clover', {'code': 'good-code', 'merchantId': 'MERCH1'})[0], 409)

    def test_payment_goes_to_the_machine_and_onto_the_cheque_once(self):
        self.connect()
        self.fake.pay = clover_ok
        oid, total, cid = self.charge()
        done = self.owner.ok('get', f'terminal/charges/{cid}')
        self.assertEqual((done['charge']['status'], done['settled']), ('succeeded', True))
        again = self.owner.ok('get', f'terminal/charges/{cid}')
        self.assertEqual(again['charge']['status'], 'succeeded')
        o = Order.objects.get(pk=oid)
        self.assertEqual((o.status, o.payments), ('paid', [{'method': 'Interac Debit', 'amount': total, 'via': 'clover', 'ref': 'C043UQ1:PAY1234567890'}]))
        sale = [c for c in self.fake.calls if c[1] == '/connect/v1/payments']
        self.assertEqual(len(sale), 1)  # sent to the machine exactly once
        _, _, body, token, serial, idem = sale[0]
        self.assertEqual((body['amount'], body['final'], token, serial), (int(round(total * 100)), True, 'tok-1', 'C043UQ1'))
        self.assertEqual((len(body['externalPaymentId']), idem), (32, body['externalPaymentId']))
        # the refund goes back through Clover, to the same machine
        self.assertEqual(self.owner.ok('post', f'orders/{oid}/status', {'status': 'refunded'})['orders'][0]['status'], 'refunded')
        refund = [c for c in self.fake.calls if c[1].endswith('/refunds')][0]
        self.assertEqual((refund[1], refund[2], refund[4]), ('/connect/v1/payments/PAY1234567890/refunds', {'amount': int(round(total * 100))}, 'C043UQ1'))

    def test_a_refund_clover_refuses_leaves_the_cheque_paid(self):
        self.connect()
        self.fake.pay = clover_ok
        oid, _, cid = self.charge()
        self.owner.ok('get', f'terminal/charges/{cid}')
        self.fake.refund = (400, {'message': 'Card must be present'})
        status, data = self.owner.call('post', f'orders/{oid}/status', {'status': 'refunded'})
        self.assertEqual((status, data['error']), (502, 'Card must be present'))
        self.assertEqual(Order.objects.get(pk=oid).status, 'paid')

    def test_declined_cancelled_and_machine_not_answering(self):
        self.connect()
        # the machine is off or Cloud Pay Display is not open: said at once, nothing is left waiting
        oid, _ = self.ring()
        status, data = self.owner.call('post', f'orders/{oid}/terminal', {'amount': 5, 'method': 'Visa', 'reader': 'OTHER'})
        self.assertEqual(status, 409)
        self.assertIn('Cloud Pay Display', data['error'])
        # declined
        self.fake.pay = (200, {'payment': {'id': 'P', 'result': 'FAIL', 'voidReason': 'NOT_APPROVED'}})
        oid, _, cid = self.charge(5)
        self.assertEqual(self.owner.ok('get', f'terminal/charges/{cid}')['charge'], {'id': cid, 'status': 'failed', 'message': 'The card was declined', 'amount': 5.0})
        # the guest pressed cancel on the machine
        self.fake.pay = (400, {'code': 'processing_error', 'message': 'The payment request was canceled.', 'type': 'api_error'})
        cid = self.owner.ok('post', f'orders/{oid}/terminal', {'amount': 5, 'method': 'Visa', 'reader': 'C043UQ1'})['charge']['id']
        self.assertEqual(self.owner.ok('get', f'terminal/charges/{cid}')['charge']['status'], 'cancelled')
        # the cashier cancels before the payment reached the machine: nothing is sent at all
        before = len(self.fake.calls)
        cid = self.owner.ok('post', f'orders/{oid}/terminal', {'amount': 5, 'method': 'Visa', 'reader': 'C043UQ1'})['charge']['id']
        self.assertEqual(self.owner.ok('post', f'terminal/charges/{cid}/cancel')['charge']['status'], 'cancelled')
        self.assertEqual([c[1] for c in self.fake.calls[before:]], ['/connect/v1/device/ping'])
        self.assertEqual(Order.objects.get(pk=oid).payments, [])

    def test_cancel_while_the_guest_is_at_the_machine_keeps_a_payment_that_went_through(self):
        self.connect()
        oid, total, cid = self.charge()

        def pay(body):
            # while the machine waits for the card the cashier presses Cancel; the card goes through anyway
            reply = self.owner.ok('post', f'terminal/charges/{cid}/cancel')
            self.assertEqual(reply['charge']['status'], 'pending')
            return clover_ok(body, 'VISA')

        self.fake.pay = pay
        done = self.owner.ok('get', f'terminal/charges/{cid}')
        self.assertEqual(done['charge']['status'], 'succeeded')
        self.assertIn('/connect/v1/device/cancel', [c[1] for c in self.fake.calls])
        self.assertEqual(Order.objects.get(pk=oid).payments, [{'method': 'Visa', 'amount': total, 'via': 'clover', 'ref': 'C043UQ1:PAY1234567890'}])

    def test_a_lost_answer_is_looked_up_not_guessed(self):
        from core import connect
        self.connect()
        self.fake.pay = (0, {})  # no answer came back: charged or not, nobody knows yet
        oid, total, cid = self.charge()
        self.assertEqual(self.owner.ok('get', f'terminal/charges/{cid}')['charge']['status'], 'pending')
        self.assertEqual(self.owner.ok('get', f'terminal/charges/{cid}')['charge']['status'], 'pending')
        self.assertEqual(len([c for c in self.fake.calls if c[1] == '/connect/v1/payments']), 1)
        connect.LONG_LOOKUP_MS = 0
        try:
            self.fake.lookup = clover_ok({'amount': int(round(total * 100)), 'externalPaymentId': 'x'}, 'MC')
            done = self.owner.ok('get', f'terminal/charges/{cid}')
        finally:
            connect.LONG_LOOKUP_MS = 170000
        self.assertEqual((done['charge']['status'], Order.objects.get(pk=oid).payments[0]['method']), ('succeeded', 'Mastercard'))

    def test_a_card_that_covers_only_part_puts_that_part_on_the_cheque(self):
        self.connect()
        self.fake.pay = lambda body: clover_ok(body, 'VISA', amount=300)
        oid, total, cid = self.charge()
        done = self.owner.ok('get', f'terminal/charges/{cid}')
        o = Order.objects.get(pk=oid)
        self.assertEqual((done['charge']['amount'], done['settled'], o.status, o.payments[0]['amount']), (3.0, False, 'open', 3.0))

    def test_the_key_is_renewed_before_it_runs_out(self):
        self.fake.expires = 1  # already run out
        self.connect()
        self.fake.pay = clover_ok
        oid, _, cid = self.charge()
        self.owner.ok('get', f'terminal/charges/{cid}')
        r = Restaurant.objects.get()
        self.assertEqual((r.secrets['cloverKey'], r.secrets['cloverAuth']['refresh']), ('MERCH1|tok-2', 'ref-2'))
        self.assertEqual(len([c for c in self.fake.calls if c[1] == '/oauth/v2/refresh']), 1)  # the one-use token is spent once
        self.assertEqual([c[3] for c in self.fake.calls if c[1] == '/connect/v1/payments'], ['tok-2'])


class FakeSquare:
    """Stands in for Square's servers, answering as their documentation says."""

    def __init__(self):
        self.calls, self.paired, self.payment = [], False, {'card_details': {'card': {'card_brand': 'VISA'}}}
        self.refund_status = ['PENDING', 'IN_PROGRESS', 'COMPLETED']

    def __call__(self, key, method, path, body=None):
        self.calls.append((key, method, path, body))
        if path == 'locations':
            return {'locations': [{'id': 'L0', 'name': 'Closed shop', 'status': 'INACTIVE', 'currency': 'CAD'}, {'id': 'L1', 'name': 'Main St', 'status': 'ACTIVE', 'currency': 'CAD'}]}
        if path == 'devices/codes' and method == 'POST':
            return {'device_code': {'id': 'CODE1', 'code': 'EBCARJ', 'status': 'UNPAIRED', 'pair_by': '2030-01-01T00:05:00Z', **body['device_code']}}
        if path == 'devices/codes/CODE1':
            return {'device_code': {'id': 'CODE1', 'name': 'Bar till', 'status': 'PAIRED', 'device_id': '907CS13101300122'} if self.paired else {'id': 'CODE1', 'status': 'UNPAIRED'}}
        if path.startswith('devices/codes/'):
            from core.api import ApiError
            raise ApiError(502, 'Not found', 'terminal')
        if path.startswith('devices/codes?'):
            return {'device_codes': [{'id': 'CODE2', 'name': 'Bar till', 'status': 'PAIRED', 'device_id': '907CS13101300122'}, {'id': 'CODE1', 'name': 'Old name', 'status': 'PAIRED', 'device_id': '907CS13101300122'}]}
        if path == 'terminals/checkouts':
            return {'checkout': {'id': 'CHK1', 'status': 'PENDING'}}
        if path == 'terminals/checkouts/CHK1':
            return {'checkout': {'id': 'CHK1', 'status': 'COMPLETED', 'payment_ids': ['PAY9'], 'device_options': {'device_id': '907CS13101300122'}}}
        if path == 'payments/PAY9':
            return {'payment': self.payment}
        if path == 'terminals/refunds':
            return {'refund': {'id': 'TR1', 'status': self.refund_status[0]}}
        if path == 'terminals/refunds/TR1':
            self.refund_status = self.refund_status[1:] or self.refund_status
            return {'refund': {'id': 'TR1', 'status': self.refund_status[0]}}
        return {}


class SquareTerminal(Base):
    def setUp(self):
        super().setUp()
        from core import cardterm
        self.fake = FakeSquare()
        self._http, cardterm._square = cardterm._square, self.fake
        cardterm.SQUARE_REFUND_POLL_S = 0
        self.addCleanup(lambda: (setattr(cardterm, '_square', self._http), setattr(cardterm, 'SQUARE_REFUND_POLL_S', 2)))

    def connect(self, sandbox=False):
        self.owner.ok('put', 'connections/terminal/square', {'key': 'EAAA' + 'x' * 40, 'sandbox': sandbox})
        self.owner.ok('patch', 'settings', {'terminal': {'mode': 'square'}})

    def paid(self):
        oid, _ = self.ring()
        total = calc_totals(Order.objects.get(pk=oid).lines, None, 'ON')['total']
        cid = self.owner.ok('post', f'orders/{oid}/terminal', {'amount': total, 'method': 'Visa', 'reader': '907CS13101300122'})['charge']['id']
        self.assertEqual(self.owner.ok('get', f'terminal/charges/{cid}')['charge']['status'], 'succeeded')
        return oid, total

    def test_a_terminal_is_paired_with_a_code_made_here(self):
        self.assertEqual(self.owner.call('post', 'terminal/square/pair', {'name': 'Bar till'})[0], 409)  # not connected yet
        self.connect()
        server = self.join('Sam', 'Server')
        self.assertEqual(server.call('post', 'terminal/square/pair', {'name': 'Bar till'})[0], 403)
        made = self.owner.ok('post', 'terminal/square/pair', {'name': 'Bar till'})['pairing']
        self.assertEqual((made['id'], made['code'], made['pairBy'], made['location']), ('CODE1', 'EBCARJ', '2030-01-01T00:05:00Z', 'Main St'))
        sent = [c for c in self.fake.calls if c[1:3] == ('POST', 'devices/codes')][0][3]
        self.assertEqual(sent['device_code'], {'name': 'Bar till', 'product_type': 'TERMINAL_API', 'location_id': 'L1'})  # the active location
        self.assertEqual(self.owner.ok('get', 'terminal/square/pair/CODE1')['pairing'], {'status': 'waiting'})
        self.fake.paired = True
        self.assertEqual(self.owner.ok('get', 'terminal/square/pair/CODE1')['pairing'], {'status': 'paired', 'reader': '907CS13101300122', 'label': 'Bar till'})
        self.assertEqual(self.owner.ok('get', 'terminal/square/pair/GONE')['pairing'], {'status': 'expired'})
        # a terminal paired twice is listed once
        self.assertEqual(self.owner.ok('get', 'terminal/readers')['readers'], [{'id': '907CS13101300122', 'label': 'Bar till', 'status': 'paired', 'type': 'square_terminal'}])

    def test_the_test_system_offers_test_terminals_instead_of_pairing(self):
        self.connect(sandbox=True)
        readers = self.owner.ok('get', 'terminal/readers')['readers']
        self.assertEqual((len(readers), readers[0]['id'], readers[0]['status']), (4, '9fa747a2-25ff-48ee-b078-04381f7c828f', 'test'))
        self.assertEqual(self.owner.call('post', 'terminal/square/pair', {'name': 'Bar till'})[0], 409)

    def test_card_refund_goes_straight_back_and_interac_goes_to_the_terminal(self):
        self.connect()
        oid, total = self.paid()
        self.assertEqual(Order.objects.get(pk=oid).payments[0]['ref'], 'PAY9@907CS13101300122')
        self.owner.ok('post', f'orders/{oid}/status', {'status': 'refunded'})
        self.assertEqual([c[3]['payment_id'] for c in self.fake.calls if c[2] == 'refunds'], ['PAY9'])
        # Interac: the card must be presented again, so the refund is sent to the terminal and waited for
        self.fake.payment = {'card_details': {'refund_requires_card_presence': True, 'card': {'card_brand': 'INTERAC'}}}
        oid, total = self.paid()
        self.owner.ok('post', f'orders/{oid}/status', {'status': 'refunded'})
        sent = [c[3]['refund'] for c in self.fake.calls if c[1:3] == ('POST', 'terminals/refunds')]
        self.assertEqual((len(sent), sent[0]['payment_id'], sent[0]['device_id'], sent[0]['amount_money']), (1, 'PAY9', '907CS13101300122', {'amount': int(round(total * 100)), 'currency': 'CAD'}))
        self.assertEqual(Order.objects.get(pk=oid).status, 'refunded')
        # the guest walks away: nothing is refunded and the cheque stays paid
        self.fake.refund_status = ['CANCELED']
        oid, _ = self.paid()
        self.assertEqual(self.owner.call('post', f'orders/{oid}/status', {'status': 'refunded'})[0], 502)
        self.assertEqual(Order.objects.get(pk=oid).status, 'paid')


class WebsiteContact(Base):
    GOOD = {'name': 'Dana Reyes', 'email': 'Dana@Example.com', 'business': 'Reyes Taqueria', 'phone': '555 0100', 'locations': '2-5', 'topic': 'demo', 'message': 'We run two locations and want to see the kitchen display.'}

    def test_a_message_from_the_website_reaches_the_platform_owner_only(self):
        anon = Api(self.client)
        self.assertEqual(anon.ok('post', 'public/contact', self.GOOD), {'ok': True})
        # a restaurant owner cannot read the website's inbox
        self.assertEqual(self.owner.call('get', 'platform/messages')[0], 403)
        User.objects.create_superuser('root@test.io', PW)
        root = Api(self.client, anon.ok('post', 'auth/login', {'email': 'root@test.io', 'password': PW})['token'])
        self.assertEqual(root.ok('get', 'platform/overview')['totals']['unreadMessages'], 1)
        inbox = root.ok('get', 'platform/messages')
        m = inbox['messages'][0]
        self.assertEqual((inbox['unread'], m['name'], m['email'], m['business'], m['locations'], m['topic'], m['read']), (1, 'Dana Reyes', 'dana@example.com', 'Reyes Taqueria', '2-5', 'demo', False))
        self.assertEqual(root.ok('patch', f"platform/messages/{m['id']}", {'read': True})['unread'], 0)
        self.assertEqual(root.ok('delete', f"platform/messages/{m['id']}")['messages'], [])

    def test_bad_messages_are_refused_and_scripts_are_dropped(self):
        anon = Api(self.client)
        for bad in ({'email': 'not-an-email'}, {'message': 'short'}, {'name': ''}, {'topic': 'spam'}, {'locations': '999'}, {'message': 'x' * 2001}):
            cache.clear()  # each one counts towards the limit, tested below
            self.assertEqual(anon.call('post', 'public/contact', {**self.GOOD, **bad})[0], 400, str(bad)[:40])
        # the hidden field only a script fills in: answered politely, nothing kept
        cache.clear()
        self.assertEqual(anon.ok('post', 'public/contact', {**self.GOOD, 'website': 'http://spam.example'}), {'ok': True})
        from core.models import ContactMessage
        self.assertEqual(ContactMessage.objects.count(), 0)
        # one address cannot flood the inbox
        cache.clear()
        codes = [anon.call('post', 'public/contact', self.GOOD)[0] for _ in range(7)]
        self.assertEqual((codes[:5], codes[-1], ContactMessage.objects.count()), ([200] * 5, 429, 5))
