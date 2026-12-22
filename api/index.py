"""
Entry point for Vercel: every request is handed to the Django application.

vercel.json sends every address to this one file and passes the address that was really asked for
as `__path`, because the function is otherwise told its own address (/api/index) and Django would
answer "not found" to everything. The wrapper below puts the real address back.
"""
import os
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

from config.wsgi import application  # noqa: E402

OWN_PATHS = ('/api/index', '/api/index.py')


def app(environ, start_response):
    pairs = parse_qsl(environ.get('QUERY_STRING', ''), keep_blank_values=True)
    asked = [v for k, v in pairs if k == '__path']
    if asked:
        environ['PATH_INFO'] = '/' + asked[-1].lstrip('/')
        environ['QUERY_STRING'] = urlencode([(k, v) for k, v in pairs if k != '__path'])
        environ.pop('REQUEST_URI', None)
        environ.pop('RAW_URI', None)
    elif environ.get('PATH_INFO') in OWN_PATHS:
        environ['PATH_INFO'] = '/'
    environ['SCRIPT_NAME'] = ''
    return application(environ, start_response)
