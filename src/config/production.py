from django.core.exceptions import ImproperlyConfigured

from .settings import *


DEBUG = False
if not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
    raise ImproperlyConfigured("Set explicit DJANGO_ALLOWED_HOSTS in production.")

SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = env_int("DJANGO_HSTS_SECONDS", 31536000)
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
DATA_UPLOAD_MAX_MEMORY_SIZE = PODCAST_MAX_REQUEST_BYTES

if not all((PODCAST_SESSION_JOBS_PER_HOUR, PODCAST_GLOBAL_JOBS_PER_HOUR,
            PODCAST_MAX_PENDING_JOBS, PODCAST_AI_TIMEOUT)):
    raise ImproperlyConfigured("Enable the submission limits and AI timeout in production.")
