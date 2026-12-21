"""
Small API toolkit: JSON in and out, bearer-token sign-in, permission checks, rate limits.

Plain Django views are used on purpose — no serializer framework sits between the database and
the wire, which keeps every request to a handful of indexed queries and a single JSON encode.
"""
import hashlib
import json
import secrets
import uuid
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from .models import AuthToken

try:  # fast path; the standard library is the fallback
    import orjson

    def dumps(data):
        return orjson.dumps(data)

except ImportError:  # pragma: no cover

    def dumps(data):
        return json.dumps(data, separators=(',', ':'), ensure_ascii=False).encode()


class ApiError(Exception):
    def __init__(self, status, message, code=''):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def respond(data, status=200):
    return HttpResponse(dumps(data), status=status, content_type='application/json')


# ---- sign-in tokens --------------------------------------------------------------------------

def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(user):
    token = secrets.token_urlsafe(32)
    AuthToken.objects.create(key=_hash(token), user=user, expires_at=timezone.now() + timedelta(days=settings.AUTH_TOKEN_DAYS))
    return token


def revoke_token(request):
    AuthToken.objects.filter(key=_hash(_bearer(request))).delete()


def token_key(request):
    """Stored key of the sign-in this request was made with."""
    return _hash(_bearer(request))


def _bearer(request):
    header = request.headers.get('Authorization', '')
    if not header.startswith('Bearer '):
        raise ApiError(401, 'Sign in to continue', 'auth')
    return header[7:].strip()


def authenticate(request):
    """One query: the token with its user, role and restaurant."""
    try:
        tok = AuthToken.objects.select_related('user__role', 'user__restaurant').get(key=_hash(_bearer(request)))
    except AuthToken.DoesNotExist:
        raise ApiError(401, 'Your session has ended — sign in again', 'auth')
    now = timezone.now()
    user = tok.user
    if tok.expires_at <= now or not user.is_active or user.status == 'removed':
        tok.delete()
        raise ApiError(401, 'Your session has ended — sign in again', 'auth')
    # a device in daily use stays signed in: extend once the token is half used
    if tok.expires_at - now < timedelta(days=settings.AUTH_TOKEN_DAYS / 2):
        tok.expires_at = now + timedelta(days=settings.AUTH_TOKEN_DAYS)
        tok.save(update_fields=['expires_at'])
    if not user.is_superuser:
        if user.restaurant_id is None:
            raise ApiError(401, 'This account is not linked to a restaurant', 'auth')
        if not user.restaurant.is_active:
            raise ApiError(403, 'This restaurant has been suspended. Contact support.', 'suspended')
    return user


# ---- rate limiting ---------------------------------------------------------------------------

def client_ip(request):
    return (request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip() or request.META.get('REMOTE_ADDR', '')) or '?'


def throttle(key, limit, seconds):
    """Allow `limit` calls per `seconds` for this key; raise 429 after that."""
    k = f'rl:{key}'
    if cache.add(k, 1, seconds):
        return
    try:
        n = cache.incr(k)
    except ValueError:
        cache.add(k, 1, seconds)
        return
    if n > limit:
        raise ApiError(429, 'Too many attempts — wait a minute and try again', 'throttled')


# ---- view decorator --------------------------------------------------------------------------

def endpoint(*methods, auth=True, active=True, platform=False, screens=None, perm=None):
    """
    Wrap a view: check the method, parse the JSON body, sign the caller in and check what they
    are allowed to do. The view receives (request, user, body, **url_kwargs) and returns data.

    screens: the caller's role must include at least one of these screens.
    perm:    the caller's role must include this permission.
    """
    methods = methods or ('GET',)

    def deco(fn):
        @csrf_exempt
        @wraps(fn)
        def view(request, **kwargs):
            try:
                if request.method not in methods:
                    raise ApiError(405, 'Method not allowed')
                body = {}
                if request.method in ('POST', 'PUT', 'PATCH') and request.body:
                    try:
                        body = json.loads(request.body)
                    except ValueError:
                        raise ApiError(400, 'Invalid JSON')
                    if not isinstance(body, dict):
                        raise ApiError(400, 'Invalid JSON')
                user = None
                if auth:
                    user = authenticate(request)
                    if platform:
                        if not user.is_superuser:
                            raise ApiError(403, 'Platform owner only', 'forbidden')
                    elif active:
                        if user.is_superuser or user.status != 'active' or not user.role_id:
                            raise ApiError(403, 'Your account does not have access yet', 'forbidden')
                        if screens and not user.sees(*screens):
                            raise ApiError(403, 'Your role does not include this screen', 'forbidden')
                        if perm and not user.can(perm):
                            raise ApiError(403, 'Your role is not allowed to do this', 'forbidden')
                data = fn(request, user, body, **kwargs)
                if data is None:
                    return HttpResponse(status=204)
                return data if isinstance(data, HttpResponse) else respond(data)
            except ApiError as e:
                return respond({'error': e.message, 'code': e.code}, e.status)

        return view

    return deco


# ---- input helpers ---------------------------------------------------------------------------

def text(body, key, max_len=200, required=False, default=''):
    v = body.get(key, default)
    if v is None:
        v = ''
    if not isinstance(v, str):
        raise ApiError(400, f'{key} must be text')
    v = v.strip()
    if required and not v:
        raise ApiError(400, f'{key} is required')
    if len(v) > max_len:
        raise ApiError(400, f'{key} is too long')
    return v


def number(body, key, lo=None, hi=None, default=None, integer=False):
    v = body.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float('inf'), float('-inf')):
        raise ApiError(400, f'{key} must be a number')
    if integer:
        if int(v) != v:
            raise ApiError(400, f'{key} must be a whole number')
        v = int(v)
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise ApiError(400, f'{key} is out of range')
    return v


def choice(body, key, options, default=None):
    v = body.get(key, default)
    if v not in options:
        raise ApiError(400, f'{key} is not valid')
    return v


def as_uuid(value, what='id'):
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        raise ApiError(400, f'Invalid {what}')
