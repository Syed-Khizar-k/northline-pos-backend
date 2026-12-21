from django.conf import settings
from django.http import HttpResponse


class CorsMiddleware:
    """Allow the listed origins to call /api/ from a browser. A no-op when CORS_ORIGINS is empty."""

    def __init__(self, get_response):
        self.get_response = get_response
        self.origins = set(settings.CORS_ORIGINS)

    def __call__(self, request):
        origin = request.headers.get('Origin')
        allowed = bool(self.origins) and origin in self.origins and request.path.startswith('/api/')
        if allowed and request.method == 'OPTIONS':
            response = HttpResponse(status=204)
        else:
            response = self.get_response(request)
        if allowed:
            response['Access-Control-Allow-Origin'] = origin
            response['Access-Control-Allow-Headers'] = 'Authorization, Content-Type'
            response['Access-Control-Allow-Methods'] = 'GET, POST, PUT, PATCH, DELETE, OPTIONS'
            response['Access-Control-Max-Age'] = '86400'
            response['Vary'] = 'Origin'
        return response
