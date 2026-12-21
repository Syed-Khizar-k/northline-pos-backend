import json
import secrets
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core import state
from core.models import Attendance, Customer, DailySales, InventoryItem, MenuItem, Order, Reservation, Table, User, WaitlistEntry
from core.tax import calc_totals
from core.views import create_restaurant

NS = uuid.UUID('6f1d9a52-3c1b-4a55-9a41-0d5f0e6d7c11')


class Command(BaseCommand):
    help = 'Create a fully populated demo restaurant (staff, 90 days of sales, timesheets, today\'s cheques) to explore the system.'

    def add_arguments(self, parser):
        parser.add_argument('--password', help='Password for every demo account. Omit to have one generated and printed.')
        parser.add_argument('--domain', default='northline.demo', help='Email domain for the demo accounts.')
        parser.add_argument('--timezone', help='IANA time zone of the restaurant. Defaults to this computer\'s.')

    @transaction.atomic
    def handle(self, *args, password, domain, timezone, **options):
        if User.objects.filter(email=f'sophie@{domain}').exists():
            raise CommandError(f'The demo restaurant already exists (sophie@{domain}).')
        if not timezone:
            try:
                from tzlocal import get_localzone_name

                timezone = get_localzone_name() or 'America/Toronto'
            except Exception:
                timezone = 'America/Toronto'
        generated = not password
        password = password or secrets.token_urlsafe(9)
        demo = json.loads((Path(state.__file__).parent / 'data' / 'demo.json').read_text(encoding='utf-8'))
        start = state.starter()

        r, roles = create_restaurant('Northline Kitchen & Bar', timezone)
        r.settings.update(address='214 King Street West, Toronto, ON M5H 3S6', phone='(416) 555-0199', taxNumber='81234 5678 RT0001')
        now = state.local_now(r)
        now_ms, today, now_min = int(now.timestamp() * 1000), now.date(), now.hour * 60 + now.minute
        exported = datetime.fromtimestamp(demo['exportedAt'] / 1000, now.tzinfo)
        day_shift = (today - exported.date()).days
        ms_shift = day_shift * 86400000

        def shift_date(s):
            return date.fromisoformat(s) + timedelta(days=day_shift)

        # ---- people ------------------------------------------------------------------------------
        staff = {}
        for e in demo['employees']:
            first = e['email'].split('@')[0]
            staff[e['id']] = User.objects.create_user(
                f'{first}@{domain}', password, name=e['name'], restaurant=r, role=roles[e['role']], status=e['status'], pay_type=e['payType'], rate=e['rate'],
                phone=e['phone'], hire_date=date.fromisoformat(e['hireDate']), hue=e['hue'],
            )

        # ---- menu, floor, stock ------------------------------------------------------------------
        item_id = {m['id']: uuid.uuid5(NS, f'{r.id}:{m["id"]}') for m in start['menu']}
        MenuItem.objects.bulk_create([
            MenuItem(
                id=item_id[m['id']], restaurant=r, name=m['name'], category=m['category'], price=m['price'], cost=m['cost'], emoji=m['emoji'], tax_class=m['taxClass'],
                station=m['station'], description=m['description'], modifier_groups=m['modifierGroups'], allergens=m['allergens'], dietary=m['dietary'],
                available=m['available'], popular=m['popular'], sort=i,
            )
            for i, m in enumerate(start['menu'])
        ])
        InventoryItem.objects.bulk_create([
            InventoryItem(restaurant=r, name=x['name'], category=x['category'], unit=x['unit'], on_hand=x['onHand'], par=x['par'], unit_cost=x['unitCost'], supplier=x['supplier'], last_count=shift_date(x['lastCount']), sort=i)
            for i, x in enumerate(demo['inventory'])
        ])

        # ---- cheques: the day's closed ones squeezed into "opening until now", open ones kept recent
        day_start = int(datetime.combine(today, datetime.min.time(), now.tzinfo).timestamp() * 1000)
        lo = max(day_start + 7 * 3600000, now_ms - 9 * 3600000)
        lo = max(day_start, min(lo, now_ms - 30 * 60000))
        hi = now_ms - 2 * 60000
        closed = [o for o in demo['orders'] if o['status'] != 'open']
        first_t = min(o['createdAt'] for o in closed)
        span = max(1, max(o['createdAt'] for o in closed) - first_t)
        orders, order_id, number = [], {}, r.next_number
        for o in sorted(demo['orders'], key=lambda x: x['createdAt']):
            oid = order_id[o['id']] = uuid.uuid4()
            if o['status'] == 'open':
                age = demo['exportedAt'] - o['createdAt']
                created = max(day_start, now_ms - age)
                sent, paid = created + (o['sentAt'] - o['createdAt']), None
            else:
                created = int(lo + (o['createdAt'] - first_t) / span * max(0, hi - lo - 20 * 60000))
                sent = created + 120000
                paid = min(hi, created + (o['paidAt'] - o['createdAt']))
            lines = [{**line, 'itemId': str(item_id[line['itemId']])} for line in o['lines']]
            orders.append(Order(
                id=oid, restaurant=r, number=number, type=o['type'], source=o['source'], table_code=o['tableId'], guests=o['guests'], server=staff[o['serverId']],
                customer_name=o['customerName'], lines=lines, status=o['status'], kitchen=o['kitchen'], created_at=created, sent_at=sent, paid_at=paid,
                discount=o['discount'], payments=o['payments'], tip=o['tip'], province=o.get('province'), business_day=today, seq=0,
                net=calc_totals(lines, o['discount'], o.get('province') or 'ON')['net'],
            ))
            number += 1
        Order.objects.bulk_create(orders)
        r.next_number = number
        Table.objects.bulk_create([
            Table(
                restaurant=r, code=t['id'], seats=t['seats'], zone=t['zone'], shape=t['shape'], status=t['status'], sort=i,
                order_id=order_id.get(t['orderId']), seated_at=now_ms - (demo['exportedAt'] - t['seatedAt']) if t['seatedAt'] else None,
            )
            for i, t in enumerate(demo['tables'])
        ])

        # ---- history, timesheets, guests, bookings -----------------------------------------------
        DailySales.objects.bulk_create([DailySales(restaurant=r, date=shift_date(h['date']), data={**h, 'date': shift_date(h['date']).isoformat()}) for h in demo['history']])
        r.history_through = today - timedelta(days=1)
        shifts = []
        for a in demo['attendance']:
            d = shift_date(a['date'])
            rec = Attendance(
                restaurant=r, employee=staff[a['employeeId']], date=d, sched_start=a['schedStart'], sched_end=a['schedEnd'], clock_in=a['clockIn'], clock_out=a['clockOut'],
                status=a['status'], approved=a['approved'], note=a['note'],
            )
            if d == today and rec.clock_in is not None:
                # today's shifts as they stand right now: not started, under way, or finished
                if now_min < rec.clock_in:
                    rec.status, rec.clock_in, rec.clock_out = 'scheduled', None, None
                elif now_min < rec.clock_out:
                    rec.clock_out = None
            shifts.append(rec)
        Attendance.objects.bulk_create(shifts)
        Customer.objects.bulk_create([
            Customer(restaurant=r, name=c['name'], phone=c['phone'], email=c['email'], visits=c['visits'], spend=c['spend'], points=c['points'], last_visit=shift_date(c['lastVisit']), note=c['note'])
            for c in demo['customers']
        ])
        Reservation.objects.bulk_create([
            Reservation(id=uuid.uuid4(), restaurant=r, name=x['name'], phone=x['phone'], party=x['party'], time=x['time'] + ms_shift, table_code=x['tableId'], status=x['status'], note=x['note'], channel=x['channel'])
            for x in demo['reservations']
        ])
        WaitlistEntry.objects.bulk_create([
            WaitlistEntry(id=uuid.uuid4(), restaurant=r, name=w['name'], party=w['party'], added_at=now_ms - (demo['exportedAt'] - w['addedAt']), quoted=w['quoted'], phone=w['phone'])
            for w in demo['waitlist']
        ])
        r.save()

        self.stdout.write(self.style.SUCCESS(f'Demo restaurant created: {r.name}'))
        self.stdout.write(f'Restaurant ID (staff use it to join): {r.join_code}')
        self.stdout.write(f'Owner:   sophie@{domain}')
        self.stdout.write(f'Manager: daniel@{domain}')
        self.stdout.write(f'Server:  priya@{domain}')
        self.stdout.write(f'Cook:    amara@{domain}')
        if generated:
            self.stdout.write(f'Password for every demo account: {password}')
