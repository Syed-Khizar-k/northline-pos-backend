"""
Platform owner console: every restaurant that has signed up, everyone in them, and their activity.
Only a superuser (created with `manage.py create_platform_owner`) can call these.
"""
from datetime import timedelta

from django.db.models import Count, Max, Q, Sum
from django.utils import timezone

from . import state
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from .api import ApiError, choice, client_ip, endpoint, text, throttle
from .models import AuditLog, AuthToken, ContactMessage, Order, Restaurant, User


def _order_stats():
    """Paid cheques and net sales per restaurant, in one grouped query."""
    rows = Order.objects.filter(status='paid').values('restaurant_id').annotate(n=Count('id'), net=Sum('net'), last=Max('paid_at'))
    return {x['restaurant_id']: x for x in rows}


def _restaurant_json(r, stats, owners):
    s = stats.get(r['id'], {})
    return {
        'id': r['id'],
        'name': r['name'],
        'restaurantId': r['join_code'],
        'timezone': r['timezone'],
        'province': (r['settings'] or {}).get('province', ''),
        'isActive': r['is_active'],
        'createdAt': int(r['created_at'].timestamp() * 1000),
        'owner': owners.get(r['id']),
        'staff': r['staff'],
        'pending': r['pending'],
        'orders': s.get('n', 0),
        'revenue': state.round2(s.get('net') or 0),
        'lastOrderAt': s.get('last'),
    }


def _restaurants(q=None):
    qs = Restaurant.objects.all()
    if q is not None:
        qs = qs.filter(q)
    rows = list(
        qs.annotate(
            staff=Count('users', filter=Q(users__status__in=('active', 'on_leave'))),
            pending=Count('users', filter=Q(users__status='pending')),
        ).order_by('-created_at').values('id', 'name', 'join_code', 'timezone', 'settings', 'is_active', 'created_at', 'staff', 'pending')
    )
    owners = {}
    for u in User.objects.filter(role__is_owner=True).exclude(status='removed').order_by('id').values('restaurant_id', 'name', 'email'):
        owners.setdefault(u['restaurant_id'], {'name': u['name'], 'email': u['email']})
    stats = _order_stats()
    return [_restaurant_json(r, stats, owners) for r in rows]


def _user_json(u):
    return {
        'id': u['id'],
        'name': u['name'],
        'email': u['email'],
        'role': u['role__name'] or ('Platform owner' if u['is_superuser'] else ''),
        'status': u['status'],
        'restaurantId': u['restaurant_id'],
        'restaurant': u['restaurant__name'] or '',
        'joinedAt': int(u['created_at'].timestamp() * 1000),
        'lastLogin': int(u['last_seen'].timestamp() * 1000) if u.get('last_seen') else None,
    }


_USER_FIELDS = ('id', 'name', 'email', 'role__name', 'status', 'restaurant_id', 'restaurant__name', 'created_at', 'is_superuser', 'last_seen')


def _users(qs):
    return [_user_json(u) for u in qs.annotate(last_seen=Max('tokens__created_at')).values(*_USER_FIELDS)]


@endpoint('GET', platform=True)
def overview(request, user, body):
    restaurants = _restaurants()
    since = timezone.now() - timedelta(days=30)
    return {
        'totals': {
            'restaurants': len(restaurants),
            'activeRestaurants': sum(1 for r in restaurants if r['isActive']),
            'users': User.objects.filter(is_superuser=False).exclude(status='removed').count(),
            'pendingUsers': sum(r['pending'] for r in restaurants),
            'orders': sum(r['orders'] for r in restaurants),
            'revenue': state.round2(sum(r['revenue'] for r in restaurants)),
            'newRestaurants30d': Restaurant.objects.filter(created_at__gte=since).count(),
            'signedInNow': AuthToken.objects.filter(expires_at__gt=timezone.now()).values('user_id').distinct().count(),
            'unreadMessages': ContactMessage.objects.filter(read=False).count(),
        },
        'restaurants': restaurants,
    }


@endpoint('GET', 'PATCH', platform=True)
def restaurant_detail(request, user, body, rid):
    r = Restaurant.objects.filter(pk=rid).first()
    if r is None:
        raise ApiError(404, 'Restaurant not found')
    if request.method == 'PATCH':
        # suspending stops every sign-in for that restaurant at once; nothing is deleted
        if not isinstance(body.get('isActive'), bool):
            raise ApiError(400, 'isActive must be true or false')
        r.is_active = body['isActive']
        r.save(update_fields=['is_active'])
        AuditLog.objects.create(restaurant=r, user=user, action='platform.activate' if r.is_active else 'platform.suspend')
    info = _restaurants(Q(pk=r.pk))[0]
    today = state.today_of(r)
    recent = Order.objects.filter(restaurant=r, status='paid', business_day__gte=today - timedelta(days=29)).values('business_day').annotate(n=Count('id'), net=Sum('net')).order_by('business_day')
    return {
        'restaurant': info,
        'users': _users(User.objects.filter(restaurant=r).exclude(status='removed').order_by('id')),
        'daily': [{'date': state.iso(x['business_day']), 'orders': x['n'], 'revenue': state.round2(x['net'] or 0)} for x in recent],
        'counts': {
            'menuItems': r.menu.count(),
            'tables': r.tables.count(),
            'openOrders': Order.objects.filter(restaurant=r, status='open').count(),
            'guests': r.customers.count(),
        },
    }


@endpoint('GET', platform=True)
def users(request, user, body):
    qs = User.objects.exclude(status='removed').order_by('-created_at')
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(email__icontains=q) | Q(restaurant__name__icontains=q))
    try:
        offset = max(0, int(request.GET.get('offset', 0)))
    except ValueError:
        offset = 0
    total = qs.count()
    return {'total': total, 'offset': offset, 'users': _users(qs[offset:offset + 100])}


# ---- the website's contact form ----------------------------------------------------------------

def _message_json(m):
    return {'id': m.id, 'name': m.name, 'email': m.email, 'business': m.business, 'phone': m.phone, 'locations': m.locations, 'topic': m.topic, 'message': m.message, 'createdAt': m.created_at, 'read': m.read}


@endpoint('POST', auth=False)
def contact(request, user, body):
    """
    The public contact form. Anyone can send it, so it is limited per address, everything is
    length-checked, and a hidden field that only a script fills in drops the message quietly.
    """
    throttle(f'contact:{client_ip(request)}', 5, 3600)
    name = text(body, 'name', 80, required=True)
    email = text(body, 'email', 254, required=True).lower()
    try:
        validate_email(email)
    except ValidationError:
        raise ApiError(400, 'Enter a valid email address')
    message = text(body, 'message', 2000, required=True)
    if len(message) < 10:
        raise ApiError(400, 'Tell us a little more so we can help')
    fields = dict(
        name=name, email=email, message=message, business=text(body, 'business', 120), phone=text(body, 'phone', 30),
        locations=choice(body, 'locations', ContactMessage.SIZES, default=''), topic=choice(body, 'topic', ContactMessage.TOPICS, default='demo'),
    )
    if text(body, 'website', 200):
        return {'ok': True}  # the hidden field was filled in: a script, not a person
    ContactMessage.objects.create(**fields, created_at=state.now_ms())
    return {'ok': True}


@endpoint('GET', platform=True)
def messages(request, user, body):
    rows = list(ContactMessage.objects.all()[:300])
    return {'messages': [_message_json(m) for m in rows], 'unread': ContactMessage.objects.filter(read=False).count()}


@endpoint('PATCH', 'DELETE', platform=True)
def message(request, user, body, mid):
    m = ContactMessage.objects.filter(pk=mid).first()
    if m is None:
        raise ApiError(404, 'Message not found')
    if request.method == 'DELETE':
        m.delete()
    else:
        if not isinstance(body.get('read'), bool):
            raise ApiError(400, 'read must be true or false')
        m.read = body['read']
        m.save(update_fields=['read'])
    return {'messages': [_message_json(x) for x in ContactMessage.objects.all()[:300]], 'unread': ContactMessage.objects.filter(read=False).count()}
