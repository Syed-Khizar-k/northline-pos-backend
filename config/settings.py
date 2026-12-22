"""
Settings are read from the environment (or a .env file beside manage.py) so the same code runs
on a laptop with SQLite and in production with PostgreSQL.
"""
import os
import secrets
import sys
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent

# --- tiny .env loader (no dependency) ---------------------------------------------------------
_env_file = BASE_DIR / '.env'
if _env_file.exists():
    for _line in _env_file.read_text(encoding='utf-8').splitlines():
        _line = _line.strip()
        if _line and not _line.startswith('#') and '=' in _line:
            _k, _v = _line.split('=', 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))


def env_list(name, default=''):
    return [x.strip() for x in os.environ.get(name, default).split(',') if x.strip()]


DEBUG = os.environ.get('DEBUG', '1') == '1'

SECRET_KEY = os.environ.get('SECRET_KEY')
if not SECRET_KEY:
    if not DEBUG:
        raise RuntimeError('SECRET_KEY must be set when DEBUG=0')
    # development: generate once and keep it beside the database
    _key_file = BASE_DIR / '.secret_key'
    if not _key_file.exists():
        _key_file.write_text(secrets.token_urlsafe(50), encoding='utf-8')
    SECRET_KEY = _key_file.read_text(encoding='utf-8').strip()

# Vercel sets VERCEL=1 on its servers; its own addresses are then accepted without listing them.
ON_VERCEL = bool(os.environ.get('VERCEL'))
ALLOWED_HOSTS = env_list('ALLOWED_HOSTS', '*' if DEBUG else '')
if ON_VERCEL:
    ALLOWED_HOSTS.append('.vercel.app')
# Origins allowed to call the API from a browser on another host (not needed behind one domain).
CORS_ORIGINS = env_list('CORS_ORIGINS')
CSRF_TRUSTED_ORIGINS = env_list('CSRF_TRUSTED_ORIGINS')

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'core',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'core.middleware.CorsMiddleware',
    'django.middleware.gzip.GZipMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'
WSGI_APPLICATION = 'config.wsgi.application'
APPEND_SLASH = False

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]


def _database():
    url = os.environ.get('DATABASE_URL', '')
    if url.startswith(('postgres://', 'postgresql://')):
        u = urlparse(url)
        # hosted databases (Neon, Supabase, ...) put settings such as sslmode=require in the address
        options = {k: v for k, v in parse_qsl(u.query) if k in ('sslmode', 'channel_binding', 'options', 'connect_timeout')}
        return {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': u.path.lstrip('/'),
            'USER': unquote(u.username or ''),
            'PASSWORD': unquote(u.password or ''),
            'HOST': u.hostname or '',
            'PORT': str(u.port or ''),
            'OPTIONS': options,
            # a connection pooler in front of the database cannot keep a cursor open between queries
            'DISABLE_SERVER_SIDE_CURSORS': ON_VERCEL or '-pooler' in (u.hostname or ''),
            # keep connections open between requests instead of reconnecting every time
            'CONN_MAX_AGE': 600,
            'CONN_HEALTH_CHECKS': True,
        }
    return {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'db.sqlite3',
        'OPTIONS': {
            # WAL lets the kitchen display read while a till writes; IMMEDIATE avoids lock upgrades
            'init_command': 'PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA cache_size=-20000; PRAGMA temp_store=MEMORY;',
            'transaction_mode': 'IMMEDIATE',
            'timeout': 20,
        },
        'CONN_MAX_AGE': None,
    }


DATABASES = {'default': _database()}
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

AUTH_USER_MODEL = 'core.User'
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 8}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

if 'test' in sys.argv:
    # tests create many accounts; a cheap hasher keeps them fast
    PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}

LANGUAGE_CODE = 'en-ca'
TIME_ZONE = 'UTC'
USE_I18N = False
USE_TZ = True

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Outgoing email (password-reset links, purchase orders to suppliers). Set EMAIL_HOST to send for
# real. With nothing set and DEBUG on, each message is written to the sent_emails folder instead.
EMAIL_HOST = os.environ.get('EMAIL_HOST', '')
EMAIL_PORT = int(os.environ.get('EMAIL_PORT', '587'))
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = os.environ.get('EMAIL_USE_TLS', '1') == '1'
EMAIL_TIMEOUT = 10
DEFAULT_FROM_EMAIL = os.environ.get('EMAIL_FROM', EMAIL_HOST_USER or 'no-reply@localhost')
if not EMAIL_HOST:
    EMAIL_BACKEND = 'django.core.mail.backends.filebased.EmailBackend'
    EMAIL_FILE_PATH = BASE_DIR / 'sent_emails'
EMAIL_READY = bool(EMAIL_HOST) or DEBUG
# The address people open the system at; links in emails point here.
PUBLIC_URL = os.environ.get('PUBLIC_URL', 'http://127.0.0.1:5173')

# Clover card machines: one Clover developer app (developer dashboard → your app) serves every
# restaurant. CLOVER_RAID is the app's Remote App ID. CLOVER_SANDBOX=1 uses Clover's test system.
CLOVER = {
    'app_id': os.environ.get('CLOVER_APP_ID', ''),
    'secret': os.environ.get('CLOVER_APP_SECRET', ''),
    'raid': os.environ.get('CLOVER_RAID', ''),
    'sandbox': os.environ.get('CLOVER_SANDBOX', '0') == '1',
}

# How long a sign-in lasts without use (days).
AUTH_TOKEN_DAYS = int(os.environ.get('AUTH_TOKEN_DAYS', '30'))

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = int(os.environ.get('HSTS_SECONDS', '0'))
