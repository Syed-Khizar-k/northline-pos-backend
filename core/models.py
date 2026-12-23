"""
Data model.

Every restaurant is a tenant: each row below carries a `restaurant` key and every query in the
API is filtered by the restaurant of the signed-in user, so one restaurant can never read or
change another's data.

Times of day follow the front end: instants are epoch milliseconds, shift times are minutes from
midnight in the restaurant's own time zone, and a business day is a calendar date in that zone.
"""
import copy
import secrets
import uuid

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models

# ---- product constants shared with the front end (src/nav.ts, src/config.ts) -----------------

SCREENS = [
    'dashboard', 'pos', 'tables', 'orders', 'kitchen', 'reservations',
    'menu', 'qr', 'inventory', 'guests', 'staff', 'attendance', 'payroll', 'reports', 'settings',
]
# open to every active team member, whatever their role
ALWAYS_SCREENS = ['messages']
PERMISSIONS = [
    'void', 'refund', 'comp', 'editAttendance', 'markAttendance', 'viewAllPay',
    'editMenu', 'closeDay', 'manageStaff', 'manageSettings', 'resetPasswords', 'openDrawer',
]

# Delivery apps a restaurant can connect. The id is used in the web address orders arrive at;
# the label is what a cheque's `source` shows.
PROVIDERS = {'ubereats': 'Uber Eats', 'doordash': 'DoorDash', 'skip': 'SkipTheDishes'}

_FLOOR = ['pos', 'tables', 'orders', 'reservations', 'attendance']
_KITCHEN = ['kitchen', 'attendance']
_MANAGER_PERMS = ['void', 'refund', 'comp', 'editAttendance', 'markAttendance', 'viewAllPay', 'editMenu', 'closeDay', 'manageSettings', 'resetPasswords', 'openDrawer']
# The roles every new restaurant starts with. The owner can change what each one sees and add more.
DEFAULT_ROLES = [
    {'name': 'Owner', 'is_owner': True, 'screens': SCREENS, 'permissions': PERMISSIONS},
    {'name': 'Manager', 'screens': SCREENS, 'permissions': _MANAGER_PERMS},
    {'name': 'Server', 'screens': _FLOOR, 'permissions': []},
    {'name': 'Bartender', 'screens': _FLOOR, 'permissions': []},
    {'name': 'Host', 'screens': _FLOOR, 'permissions': []},
    {'name': 'Cook', 'screens': _KITCHEN, 'permissions': []},
    {'name': 'Dishwasher', 'screens': _KITCHEN, 'permissions': []},
]

# Rules of the public booking page. Hours are minutes from midnight, one entry per weekday (0 = Sunday).
DEFAULT_BOOKING = {
    'enabled': False,
    'hours': [{'open': 690, 'close': 1320, 'closed': False} for _ in range(7)],
    'slotMin': 30,        # a table can be booked every this many minutes
    'durationMin': 90,    # how long a party keeps its table
    'maxParty': 8,
    'maxCovers': 0,       # guests seated at the same time through bookings; 0 = every seat on the floor plan
    'minNoticeMin': 60,
    'maxDaysAhead': 30,
    'autoConfirm': False,
    'closedDates': [],
    'note': '',
}

# Ordering by guests on their own phones: from the QR code on a table, or takeout from the menu link.
DEFAULT_ORDERING = {
    'qr': True,               # tables take orders from their QR code
    'takeout': True,          # the menu link takes takeout orders (it always shows the menu)
    'requireCode': True,      # a guest types today's code once before ordering from a table
    'requireLocation': False, # the guest's phone must be at the restaurant
    'lat': None,
    'lng': None,
    'radiusM': 150,
    'autoAccept': False,      # table orders go straight to the kitchen; otherwise someone accepts each one
    'passHours': 3,           # how long a phone stays unlocked at a table
    'prepMin': 20,            # shown to takeout guests
    # takeout only during set hours: minutes from midnight, one entry per weekday (0 = Sunday);
    # a closing time at or before the opening time means the day runs past midnight
    'limitHours': False,
    'closedDates': [],        # holidays: no takeout orders on these days, whatever the hours say
    'hours': [{'open': 660, 'close': 1320, 'closed': False} for _ in range(7)],
    'note': '',
}

DEFAULT_SETTINGS = {
    'restaurantName': '',
    'address': '',
    'phone': '',
    'taxNumber': '',
    'province': 'ON',
    'tipPresets': [15, 18, 20],
    'autoGratuityParty': 8,
    'autoGratuityPct': 18,
    'receiptFooter': 'Thank you — merci! See you again soon.',
    'otThreshold': 44,
    'otMultiplier': 1.5,
    'vacationPct': 4,
    'lateGraceMin': 5,
    'unpaidBreakMin': 30,
    'payFrequency': 'Bi-weekly',  # Weekly | Bi-weekly | Semi-monthly | Monthly
    'payWeekStart': 1,            # day the work week starts: 0 Sunday … 6 Saturday
    'payDelayDays': 5,            # pay date is this many days after a period ends
    'workDaysPerWeek': 5,         # working days in a week, counted from payWeekStart
    'otRule': 'weekly',           # weekly | daily | both (the greater of the two) | none
    'otDailyThreshold': 8,
    'salaryBasis': 'year',        # how a salary is entered for new salaried staff: year | month | week
    'salaryDeduction': 'working', # an unpaid day costs 1/working days, 1/calendar days of the period, or nothing
    'salaryProrate': True,        # someone hired part-way through a period is paid for the days employed
    'paidLeave': True,            # leave days are paid
    'labourTargetPct': 30,
    'cashFloat': 300,
    'networkName': '',
    'booking': DEFAULT_BOOKING,
    'ordering': DEFAULT_ORDERING,
    # payroll deduction figures the restaurant has changed from the built-in tables (see src/data/payrollTax.ts)
    'payrollTax': {},
    # which source deductions payroll takes off; a restaurant that handles them elsewhere switches them off
    'payrollOn': {'cpp': True, 'ei': True, 'tax': True},
    # sales tax on cheques: by province, the restaurant's own taxes [{name, rate, appliesTo}], or none
    'salesTax': {'mode': 'province', 'taxes': []},
    # how card payments reach the machine: standalone (typed on it by hand), a processor the server talks to
    # (stripe, square), bridge (any other machine, through an adapter on the restaurant's network) or simulated
    'terminal': {'mode': 'standalone'},
}

# no 0/O, 1/I/L — the ID is read aloud and typed by hand
_CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'


def new_join_code():
    """Restaurant ID that staff type to join: 12 random characters (~59 bits), e.g. R-7KQ2-M9XA-4TZP."""
    s = ''.join(secrets.choice(_CODE_ALPHABET) for _ in range(12))
    return f'R-{s[:4]}-{s[4:8]}-{s[8:]}'


def new_key(n=10):
    return ''.join(secrets.choice(_CODE_ALPHABET) for _ in range(n)).lower()


def new_qr_key():
    """What a table's printed QR code holds: 16 random characters (96 bits). It never changes unless the owner replaces it."""
    return secrets.token_urlsafe(12)


def default_settings():
    return copy.deepcopy(DEFAULT_SETTINGS)


class Restaurant(models.Model):
    name = models.CharField(max_length=120)
    join_code = models.CharField(max_length=20, unique=True, default=new_join_code)
    timezone = models.CharField(max_length=64, default='America/Toronto')
    settings = models.JSONField(default=default_settings)
    # the restaurant's own menu categories (in display order) and option groups (sizes, add-ons…);
    # empty until first edited, when the starter lists are used
    menu_setup = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # last part of the public booking link; made the first time the link is asked for
    booking_code = models.CharField(max_length=16, null=True, blank=True, unique=True)
    # last part of the public menu link (/m/<code>); made the first time it is asked for
    order_code = models.CharField(max_length=16, null=True, blank=True, unique=True)
    # credentials of connected services (card processor key). Never sent to a device.
    secrets = models.JSONField(default=dict, blank=True)
    next_number = models.PositiveIntegerField(default=1001)
    # last business day already rolled up into DailySales
    history_through = models.DateField(null=True, blank=True)
    # Change counters, one per area of the app. A device asks "anything newer than what I have?"
    # and only the areas that moved are sent back.
    v_service = models.BigIntegerField(default=0)
    v_floor = models.BigIntegerField(default=0)
    v_menu = models.BigIntegerField(default=0)
    v_inventory = models.BigIntegerField(default=0)
    v_team = models.BigIntegerField(default=0)
    v_guests = models.BigIntegerField(default=0)
    v_settings = models.BigIntegerField(default=0)

    def __str__(self):
        return self.name


class Role(models.Model):
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='roles')
    name = models.CharField(max_length=40)
    # the owner role always has everything and cannot be edited or deleted
    is_owner = models.BooleanField(default=False)
    screens = models.JSONField(default=list)
    permissions = models.JSONField(default=list)
    sort = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['restaurant', 'name'], name='role_name_per_restaurant')]
        ordering = ['sort', 'id']

    def __str__(self):
        return self.name


class UserManager(BaseUserManager):
    use_in_migrations = True

    def create_user(self, email, password=None, **extra):
        user = self.model(email=self.normalize_email(email).lower(), **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra):
        extra.setdefault('name', 'Platform owner')
        extra.update(is_staff=True, is_superuser=True, status='active', tour_seen=True)
        return self.create_user(email, password, **extra)


class User(AbstractBaseUser, PermissionsMixin):
    """
    One sign-in. A platform owner has `is_superuser` and no restaurant; everyone else belongs to
    exactly one restaurant and holds one of its roles. Staff who have just joined with the
    restaurant ID are `pending` until the owner gives them a role.
    """

    STATUS = [('pending', 'Pending'), ('active', 'Active'), ('on_leave', 'On leave'), ('removed', 'Removed')]

    email = models.EmailField(unique=True)
    name = models.CharField(max_length=80)
    restaurant = models.ForeignKey(Restaurant, null=True, blank=True, on_delete=models.CASCADE, related_name='users')
    role = models.ForeignKey(Role, null=True, blank=True, on_delete=models.SET_NULL, related_name='users')
    status = models.CharField(max_length=10, choices=STATUS, default='pending')
    pay_type = models.CharField(max_length=6, default='hourly')
    rate = models.FloatField(default=0)
    # what `rate` means for salaried staff: an amount per year, month or week
    salary_per = models.CharField(max_length=5, default='year')
    # income-tax set-up from the person's TD1 forms: total claim amounts (empty = the basic personal
    # amount), extra tax they asked to have taken off each pay, and CPP / EI exemptions
    tax_claim_fed = models.FloatField(null=True, blank=True)
    tax_claim_prov = models.FloatField(null=True, blank=True)
    extra_tax = models.FloatField(default=0)
    cpp_exempt = models.BooleanField(default=False)
    ei_exempt = models.BooleanField(default=False)
    phone = models.CharField(max_length=30, blank=True, default='')
    hire_date = models.DateField(null=True, blank=True)
    hue = models.PositiveSmallIntegerField(default=160)
    is_staff = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # set when a manager resets the password: the person must choose their own at next sign-in
    must_change_password = models.BooleanField(default=False)
    # the first-day walk-through of the app has been shown (owners never get it)
    tour_seen = models.BooleanField(default=False)
    # change counter of this person's message box (see Restaurant.v_*)
    v_mail = models.BigIntegerField(default=0)

    objects = UserManager()
    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

    def __str__(self):
        return self.email

    # ---- what this person may open and do ----------------------------------------------------
    @property
    def is_owner(self):
        return bool(self.role_id and self.role.is_owner)

    def screens(self):
        if self.status != 'active' or not self.role_id:
            return []
        return (list(SCREENS) if self.role.is_owner else [s for s in self.role.screens if s in SCREENS]) + ALWAYS_SCREENS

    def perms(self):
        if self.status != 'active' or not self.role_id:
            return []
        return list(PERMISSIONS) if self.role.is_owner else [p for p in self.role.permissions if p in PERMISSIONS]

    def can(self, perm):
        return perm in self.perms()

    def sees(self, *screens):
        mine = self.screens()
        return any(s in mine for s in screens)


class AuthToken(models.Model):
    """A sign-in on one device. Only the SHA-256 of the token is stored."""

    key = models.CharField(max_length=64, primary_key=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='tokens')
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)


class MenuItem(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='menu')
    name = models.CharField(max_length=80)
    category = models.CharField(max_length=40)
    price = models.FloatField()
    cost = models.FloatField(default=0)
    emoji = models.CharField(max_length=16, blank=True, default='')
    tax_class = models.CharField(max_length=8, default='food')
    station = models.CharField(max_length=12, default='Grill')
    description = models.CharField(max_length=300, blank=True, default='')
    modifier_groups = models.JSONField(default=list)
    allergens = models.JSONField(default=list)
    dietary = models.JSONField(default=list)
    available = models.BooleanField(default=True)
    popular = models.BooleanField(default=False)
    sort = models.PositiveIntegerField(default=0)
    # key of the item's photo (MenuPhoto), empty when it has none
    photo = models.CharField(max_length=40, blank=True, default='')

    class Meta:
        ordering = ['sort', 'name']
        indexes = [models.Index(fields=['restaurant', 'sort'])]


class MenuPhoto(models.Model):
    """
    A dish photo, kept in the database so it works on hosts with no disk of their own. The browser
    shrinks it before sending. The key is random and changes with every upload, so the picture can
    be cached for good by browsers and the CDN.
    """
    key = models.CharField(max_length=40, primary_key=True)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='photos')
    mime = models.CharField(max_length=20)
    data = models.BinaryField()
    created_at = models.BigIntegerField(default=0)


class Table(models.Model):
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='tables')
    # short name shown on the floor plan ("T4"); this is the table's id in the API
    code = models.CharField(max_length=12)
    seats = models.PositiveSmallIntegerField(default=2)
    zone = models.CharField(max_length=20, default='Dining Room')
    shape = models.CharField(max_length=8, default='square')
    status = models.CharField(max_length=10, default='available')
    order_id = models.UUIDField(null=True, blank=True)
    seated_at = models.BigIntegerField(null=True, blank=True)
    sort = models.PositiveSmallIntegerField(default=0)
    # the secret in the table's printed QR code
    qr_key = models.CharField(max_length=24, null=True, unique=True, default=new_qr_key)
    # goes up each time the table is cleared: phones unlocked by the party that left can no longer order
    qr_epoch = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['restaurant', 'code'], name='table_code_per_restaurant')]
        ordering = ['sort', 'id']


class Order(models.Model):
    """A cheque. Lines and payments are stored with it: they are value snapshots, never shared."""

    id = models.UUIDField(primary_key=True, editable=False)  # chosen by the till, so entry is instant
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='orders')
    number = models.PositiveIntegerField()
    type = models.CharField(max_length=10, default='dine-in')
    source = models.CharField(max_length=16, default='POS')
    table_code = models.CharField(max_length=12, null=True, blank=True)
    guests = models.PositiveSmallIntegerField(default=1)
    server = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    customer_name = models.CharField(max_length=80, blank=True, default='')
    # guest profile the cheque belongs to, when one was chosen at the till
    customer_id = models.UUIDField(null=True, blank=True)
    lines = models.JSONField(default=list)
    status = models.CharField(max_length=10, default='open')
    kitchen = models.CharField(max_length=10, default='new')
    created_at = models.BigIntegerField()
    sent_at = models.BigIntegerField(null=True, blank=True)
    paid_at = models.BigIntegerField(null=True, blank=True)
    discount = models.JSONField(null=True, blank=True)
    payments = models.JSONField(default=list)
    tip = models.FloatField(default=0)
    # net sales of the cheque (after discount, before tax), kept for platform-wide revenue figures
    net = models.FloatField(default=0)
    # the sales tax the cheque was first paid under: a province code, 'NONE' or the restaurant's own taxes (core/tax.py)
    province = models.CharField(max_length=200, null=True, blank=True)
    # day the cheque counts toward: the day it was opened, then the day it was paid or voided
    business_day = models.DateField()
    # value of restaurant.v_service when this row last changed — devices fetch "everything after N"
    seq = models.BigIntegerField(default=0)
    # an order that arrived from a delivery app: its id there, and where it stands
    # ({'state': 'pending' | 'accepted' | 'rejected' | 'cancelled', 'display': ..., 'note': ..., 'pickupAt': ...})
    ext_id = models.CharField(max_length=80, blank=True, default='')
    ext = models.JSONField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['restaurant', 'ext_id']),
            models.Index(fields=['restaurant', 'business_day']),
            models.Index(fields=['restaurant', 'seq']),
            models.Index(fields=['restaurant', 'status']),
        ]


class DailySales(models.Model):
    """One closed business day, rolled up once so reports never re-read old cheques."""

    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='history')
    date = models.DateField()
    data = models.JSONField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['restaurant', 'date'], name='one_rollup_per_day')]


class Attendance(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='attendance')
    employee = models.ForeignKey(User, on_delete=models.CASCADE, related_name='attendance')
    date = models.DateField()
    sched_start = models.PositiveSmallIntegerField()
    sched_end = models.PositiveSmallIntegerField()
    clock_in = models.PositiveSmallIntegerField(null=True, blank=True)
    clock_out = models.PositiveSmallIntegerField(null=True, blank=True)
    status = models.CharField(max_length=10, default='present')
    approved = models.BooleanField(default=False)
    note = models.CharField(max_length=200, blank=True, default='')
    marked_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        indexes = [models.Index(fields=['restaurant', 'date']), models.Index(fields=['employee', 'date'])]


class InventoryItem(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='inventory')
    name = models.CharField(max_length=80)
    category = models.CharField(max_length=40, default='Pantry')
    unit = models.CharField(max_length=16, default='each')
    on_hand = models.FloatField(default=0)
    par = models.FloatField(default=0)
    unit_cost = models.FloatField(default=0)
    supplier = models.CharField(max_length=80, blank=True, default='')
    last_count = models.DateField(null=True, blank=True)
    sort = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['sort', 'name']
        indexes = [models.Index(fields=['restaurant', 'sort'])]


class Customer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='customers')
    name = models.CharField(max_length=80)
    phone = models.CharField(max_length=30, blank=True, default='')
    email = models.CharField(max_length=120, blank=True, default='')
    visits = models.PositiveIntegerField(default=0)
    spend = models.FloatField(default=0)
    points = models.PositiveIntegerField(default=0)
    last_visit = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True, default='')

    class Meta:
        ordering = ['-spend', 'name']
        indexes = [models.Index(fields=['restaurant', 'phone'])]


class Reservation(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='reservations')
    name = models.CharField(max_length=80)
    phone = models.CharField(max_length=30, blank=True, default='')
    party = models.PositiveSmallIntegerField(default=2)
    time = models.BigIntegerField()
    table_code = models.CharField(max_length=12, null=True, blank=True)
    status = models.CharField(max_length=10, default='confirmed')
    note = models.CharField(max_length=200, blank=True, default='')
    channel = models.CharField(max_length=10, default='Phone')
    email = models.CharField(max_length=120, blank=True, default='')
    created_at = models.BigIntegerField(default=0)

    class Meta:
        indexes = [models.Index(fields=['restaurant', 'time'])]


class Channel(models.Model):
    """
    A delivery app connected to the restaurant. Orders arrive at /api/hooks/<provider>/<key>:
    the key in the address identifies the restaurant, and when a signing secret is set every
    request must also carry a matching HMAC signature.
    """

    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='channels')
    provider = models.CharField(max_length=16)
    enabled = models.BooleanField(default=False)
    # the restaurant's store or location id at the provider (for the owner's reference)
    store_id = models.CharField(max_length=80, blank=True, default='')
    key = models.CharField(max_length=64, unique=True)
    secret = models.CharField(max_length=128, blank=True, default='')
    auto_accept = models.BooleanField(default=False)
    prep_min = models.PositiveSmallIntegerField(default=20)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['restaurant', 'provider'], name='one_channel_per_provider')]


class TerminalCharge(models.Model):
    """One card payment sent to a payment terminal. It is added to the cheque only once the processor says it succeeded."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='terminal_charges')
    order_id = models.UUIDField()
    user = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    amount = models.FloatField()
    tip = models.FloatField(default=0)
    method = models.CharField(max_length=16)
    provider = models.CharField(max_length=10)  # stripe | square | clover | bridge | simulated
    intent = models.CharField(max_length=80, blank=True, default='')
    reader = models.CharField(max_length=80, blank=True, default='')
    status = models.CharField(max_length=10, default='pending')  # pending | succeeded | failed | cancelled
    message = models.CharField(max_length=200, blank=True, default='')
    created_at = models.BigIntegerField()
    # bridge only: when the adapter picked the payment up, and whether the till asked to stop it
    claimed_at = models.BigIntegerField(null=True, blank=True)
    cancel_requested = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=['restaurant', 'order_id']), models.Index(fields=['restaurant', 'status'])]


class WebOrder(models.Model):
    """
    What a guest sent from their own phone — from a table's QR code or the takeout link. It is a
    request until the restaurant accepts it; only then does it become (or join) a cheque.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='web_orders')
    kind = models.CharField(max_length=8)  # table | takeout
    table_code = models.CharField(max_length=12, blank=True, default='')
    name = models.CharField(max_length=80, blank=True, default='')
    phone = models.CharField(max_length=30, blank=True, default='')
    note = models.CharField(max_length=300, blank=True, default='')
    lines = models.JSONField(default=list)  # priced from the menu when the request arrived
    status = models.CharField(max_length=10, default='pending')  # pending | accepted | rejected | cancelled
    reason = models.CharField(max_length=120, blank=True, default='')
    order_id = models.UUIDField(null=True, blank=True)
    created_at = models.BigIntegerField()
    answered_at = models.BigIntegerField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['restaurant', 'status', 'created_at'])]


class WaitlistEntry(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='waitlist')
    name = models.CharField(max_length=80)
    party = models.PositiveSmallIntegerField(default=2)
    added_at = models.BigIntegerField()
    quoted = models.PositiveSmallIntegerField(default=15)
    phone = models.CharField(max_length=30, blank=True, default='')

    class Meta:
        ordering = ['added_at']


class PayrollRun(models.Model):
    """An approved pay period keeps the figures it was approved with, and locks its timesheets."""

    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='payroll_runs')
    period_key = models.CharField(max_length=10)
    status = models.CharField(max_length=10)
    lines = models.JSONField(default=list)
    # last day of the period (periods differ in length with the pay frequency)
    period_end = models.DateField(null=True, blank=True)
    at = models.BigIntegerField()
    approved_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['restaurant', 'period_key'], name='one_run_per_period')]


class AuditLog(models.Model):
    """Who did what, for the actions that move money or pay: voids, refunds, timesheet and role changes."""

    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='audit')
    user = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    action = models.CharField(max_length=40)
    detail = models.JSONField(default=dict)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['restaurant', '-at'])]


class Message(models.Model):
    """A note from one team member to others in the same restaurant: a subject and text, nothing attached."""

    id = models.UUIDField(primary_key=True, editable=False)  # chosen by the sender's device
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey(User, on_delete=models.CASCADE, related_name='sent_messages')
    subject = models.CharField(max_length=120)
    body = models.TextField()
    created_at = models.BigIntegerField()
    # the sender removed it from their Sent list; recipients keep their copy
    sender_deleted = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=['sender', '-created_at'])]


class MessageRecipient(models.Model):
    """One person's copy of a message: whether they have read it, and whether they removed it."""

    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='recipients')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='inbox')
    at = models.BigIntegerField()  # copy of message.created_at, so an inbox is read from one index
    read_at = models.BigIntegerField(null=True, blank=True)
    deleted = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['message', 'user'], name='one_copy_per_recipient')]
        indexes = [models.Index(fields=['user', '-at'])]


class PurchaseOrder(models.Model):
    """What was ordered from one supplier. Receiving it adds the delivered quantities to stock."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='purchase_orders')
    number = models.CharField(max_length=16)
    supplier = models.CharField(max_length=80)
    email = models.CharField(max_length=254, blank=True, default='')
    emailed = models.BooleanField(default=False)
    # [{itemId, name, unit, qty, unitCost, received?}]
    lines = models.JSONField(default=list)
    total = models.FloatField(default=0)
    status = models.CharField(max_length=12, default='ordered')  # ordered | received | cancelled
    note = models.CharField(max_length=300, blank=True, default='')
    created_by = models.CharField(max_length=120, blank=True, default='')
    created_at = models.BigIntegerField()
    received_at = models.BigIntegerField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['restaurant', '-created_at'])]


class ContactMessage(models.Model):
    """
    A message sent from the public website's contact form. It belongs to no restaurant: the
    platform owner reads it in the platform console.
    """
    TOPICS = ('demo', 'sales', 'support', 'other')
    SIZES = ('', '1', '2-5', '6-20', '21+')

    name = models.CharField(max_length=80)
    email = models.CharField(max_length=254)
    business = models.CharField(max_length=120, blank=True, default='')
    phone = models.CharField(max_length=30, blank=True, default='')
    locations = models.CharField(max_length=8, blank=True, default='')
    topic = models.CharField(max_length=10, default='demo')
    message = models.TextField()
    created_at = models.BigIntegerField()
    read = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['read', '-created_at'])]
