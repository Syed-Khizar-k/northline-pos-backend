"""
Platform owner console: every restaurant that has signed up, everyone in them, and their activity.
Only a superuser (created with `manage.py create_platform_owner`) can call these.
"""
from datetime import timedelta

from django.db.models import Count, Max, Q, Sum
from django.utils import timezone

from . import state
from .api import ApiError, endpoint
from .models import AuditLog, AuthToken, Order, Restaurant, User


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
