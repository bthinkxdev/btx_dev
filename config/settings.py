"""
Django settings for BThinkX Dev site.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Local secrets (gitignored) — e.g. EMAIL_HOST_PASSWORD
def _load_env_file(path: Path) -> None:
  """Load KEY=value lines into os.environ (does not override existing vars)."""
  if not path.is_file():
    return
  for raw in path.read_text(encoding='utf-8').splitlines():
    line = raw.strip()
    if not line or line.startswith('#') or '=' not in line:
      continue
    key, _, value = line.partition('=')
    key = key.strip()
    value = value.strip().strip('"').strip("'")
    if key:
      os.environ.setdefault(key, value)


_env_file = BASE_DIR / '.env'
_load_env_file(_env_file)
if _env_file.is_file():
  try:
    from dotenv import load_dotenv
    load_dotenv(_env_file, override=False)
  except ImportError:
    pass

SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY', 'dev-secret-change-in-production')

DEBUG = os.environ.get('DJANGO_DEBUG', 'True').lower() in ('1', 'true', 'yes')

if not DEBUG and SECRET_KEY.startswith('dev-secret'):
    import warnings
    warnings.warn('DJANGO_SECRET_KEY is not set: this production server is using the development secret key. '
                  'Set a long random DJANGO_SECRET_KEY in the environment.', RuntimeWarning)

ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get('ALLOWED_HOSTS', 'localhost,127.0.0.1,*').split(',')
    if h.strip()
]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.sitemaps',
    'django.contrib.humanize',
    'pages',
    'crm',
    'leadfinder',
    'teamchat',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.gzip.GZipMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'crm.core.csrf.NoStoreHtmlMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'crm.core.middleware.CrmRequestMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'pages.context_processors.seo',
                'crm.core.context_processors.crm',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

# Remote MCP "Business Manager" server (crm.mcp) - a separate process, run with
# `manage.py run_mcp_http`, not part of the WSGI site above. Put TLS termination in
# front of it before exposing it beyond localhost.
MCP_HTTP_HOST = os.environ.get('MCP_HTTP_HOST', '127.0.0.1')
MCP_HTTP_PORT = int(os.environ.get('MCP_HTTP_PORT', '8800'))
MCP_HTTP_PATH = os.environ.get('MCP_HTTP_PATH', '/mcp')
# Public HTTPS origin the connector is reached on (nginx -> MCP_HTTP_PORT). claude.ai discovers its OAuth
# endpoints from here, so it must match the URL pasted into the connector, e.g. https://dev.bthinkx.com
MCP_PUBLIC_BASE_URL = os.environ.get('MCP_PUBLIC_BASE_URL', 'http://127.0.0.1:%d' % MCP_HTTP_PORT).rstrip('/')

# PostgreSQL is the production database (Business OS spec). Set DB_ENGINE=postgres and
# DB_NAME / DB_USER / DB_PASSWORD / DB_HOST / DB_PORT in .env. SQLite remains the
# zero-config default for local development.
if os.environ.get('DB_ENGINE', '').strip().lower() in ('postgres', 'postgresql'):
  DATABASES = {
      'default': {
          'ENGINE': 'django.db.backends.postgresql',
          'NAME': os.environ.get('DB_NAME', 'bthinkx'),
          'USER': os.environ.get('DB_USER', 'bthinkx'),
          'PASSWORD': os.environ.get('DB_PASSWORD', ''),
          'HOST': os.environ.get('DB_HOST', '127.0.0.1'),
          'PORT': os.environ.get('DB_PORT', '5432'),
          'CONN_MAX_AGE': int(os.environ.get('DB_CONN_MAX_AGE', '60')),
          'ATOMIC_REQUESTS': False,
      }
  }
else:
  DATABASES = {
      'default': {
          # Waits for its turn to write instead of failing with "database is locked" (see config/sqlite_backend).
          'ENGINE': 'config.sqlite_backend',
          'NAME': os.environ.get('SQLITE_PATH') or BASE_DIR / 'db.sqlite3',
          'OPTIONS': {'timeout': 30},
      }
  }

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 12}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
# Indian Standard Time (IST) — CRM “today” / follow-ups use this
TIME_ZONE = 'Asia/Kolkata'
USE_I18N = True
USE_TZ = True


STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'new']  # {% static 'assets/bthinkx.css' %} -> new/assets/bthinkx.css
STATIC_ROOT = BASE_DIR / 'staticfiles'

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Email: SMTP (Zoho Mail for @bthinkx.com — see .env.example). Credentials in .env only.
EMAIL_BACKEND = os.environ.get(
    'EMAIL_BACKEND',
    'django.core.mail.backends.smtp.EmailBackend',
)
# bthinkx.com uses Zoho (MX: mx.zoho.in)
EMAIL_HOST = os.environ.get('EMAIL_HOST', 'smtp.zoho.in')
EMAIL_PORT = int(os.environ.get('EMAIL_PORT', '587'))
EMAIL_USE_TLS = os.environ.get('EMAIL_USE_TLS', 'true').lower() in ('1', 'true', 'yes')
EMAIL_USE_SSL = os.environ.get('EMAIL_USE_SSL', 'false').lower() in ('1', 'true', 'yes')
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', 'hr@bthinkx.com').strip()
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')
DEFAULT_FROM_EMAIL = os.environ.get('DEFAULT_FROM_EMAIL', EMAIL_HOST_USER).strip() or EMAIL_HOST_USER
EMAIL_TIMEOUT = int(os.environ.get('EMAIL_TIMEOUT', '30'))

# Address to receive contact form submissions
CONTACT_EMAIL_TO = os.environ.get('CONTACT_EMAIL_TO', 'hr@bthinkx.com')

# Public site URL (used in blog notification emails and unsubscribe links)
SITE_BASE_URL = os.environ.get('SITE_BASE_URL', 'http://127.0.0.1:8000').rstrip('/')

# Delay between each subscriber email when notifying about a new blog post (SMTP rate limiting)
NEWSLETTER_EMAIL_INTERVAL_SECONDS = float(
    os.environ.get('NEWSLETTER_EMAIL_INTERVAL_SECONDS', '2.0')
)

# Google Analytics 4 (public site only — gtag.js is only injected when this is set,
# so local/dev environments that leave it blank don't pollute real traffic data).
GA_MEASUREMENT_ID = os.environ.get('GA_MEASUREMENT_ID', '').strip()

# Google Places API key — used only by the standalone leadfinder app.
GOOGLE_MAPS_API_KEY = os.environ.get('GOOGLE_MAPS_API_KEY', '').strip()

# Apify — used only by the leadfinder app to enrich Instagram profiles.
APIFY_API_TOKEN = os.environ.get('APIFY_API_TOKEN', '').strip()
APIFY_INSTAGRAM_ACTOR_ID = os.environ.get('APIFY_INSTAGRAM_ACTOR_ID', '').strip()

# Cashfree Payment Gateway — public-site offer landing pages (e.g. the Navaratri
# offer). 'sandbox' hits sandbox.cashfree.com with test credentials; 'production'
# hits api.cashfree.com with live credentials. Never commit real keys — set them
# in .env only.
CASHFREE_APP_ID = os.environ.get('CASHFREE_APP_ID', '').strip()
CASHFREE_SECRET_KEY = os.environ.get('CASHFREE_SECRET_KEY', '').strip()
CASHFREE_ENV = os.environ.get('CASHFREE_ENV', 'sandbox').strip().lower()

# Meta (Facebook / Instagram) tracking for the webinar landing page.
#   META_PIXEL_ID        browser pixel: PageView, ViewContent, Lead, InitiateCheckout, Purchase. Empty switches it off.
#   META_CAPI_TOKEN      Conversions API access token (Events Manager > Settings). With it, Lead, InitiateCheckout and
#                        Purchase are also sent from the server, so a purchase is counted even when the buyer closes the
#                        browser or has an ad blocker. Events are de-duplicated with the pixel by event id.
#   META_TEST_EVENT_CODE the "Test events" code from Events Manager. Set it only while testing: events then appear in the
#                        Test events tab and are not used for ads. Remove it for production.
META_PIXEL_ID = os.environ.get('META_PIXEL_ID', '').strip()
META_CAPI_TOKEN = os.environ.get('META_CAPI_TOKEN', '').strip()
META_TEST_EVENT_CODE = os.environ.get('META_TEST_EVENT_CODE', '').strip()
META_GRAPH_VERSION = os.environ.get('META_GRAPH_VERSION', 'v21.0').strip()

# Redis cache (recommended for webhook dedupe + rate limiting + multi-worker safety).
# Set REDIS_URL like: redis://127.0.0.1:6379/1
REDIS_URL = os.environ.get('REDIS_URL', '').strip()
if REDIS_URL:
  CACHES = {
      'default': {
          'BACKEND': 'django_redis.cache.RedisCache',
          'LOCATION': REDIS_URL,
          'OPTIONS': {
              'CLIENT_CLASS': 'django_redis.client.DefaultClient',
          },
          'TIMEOUT': 300,
      }
  }

# Team Chat live delivery (WebSockets through Django Channels). Redis carries messages between the web process and the chat
# process; without Redis (a fresh local checkout, tests) it stays inside one process and the page falls back to checking.
ASGI_APPLICATION = 'config.asgi.application'
if REDIS_URL:
  # Each chat connection waits on Redis for up to 5 s at a time (BZPOPMIN). redis-py 8 also gives up reading after 5 s by
  # default, so every quiet wait ended in a timeout error and a reconnect. Reads get room above the 5 s wait.
  CHANNEL_LAYERS = {'default': {'BACKEND': 'channels_redis.core.RedisChannelLayer', 'CONFIG': {
      'hosts': [{'address': REDIS_URL, 'socket_timeout': 30, 'socket_connect_timeout': 5}], 'prefix': 'btx-chat'}}}
else:
  CHANNEL_LAYERS = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}
TEAMCHAT_SYNC_TASKS = False      # tests turn this on so BEE replies and alerts run in line

# Celery (optional) — uses Redis when REDIS_URL is set.
CELERY_BROKER_URL = os.environ.get('CELERY_BROKER_URL', '').strip() or (REDIS_URL or '')
CELERY_RESULT_BACKEND = os.environ.get('CELERY_RESULT_BACKEND', '').strip() or (REDIS_URL or '')
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = True


# ---------------------------------------------------------------------------
# BThinkX Business OS (crm app)
# ---------------------------------------------------------------------------
LOGIN_URL = 'crm:login'
LOGIN_REDIRECT_URL = 'crm:home'

# Private uploads (attachments, PDFs, imports) live outside MEDIA_ROOT and are only
# served through signed, permission-checked URLs.
CRM_PRIVATE_MEDIA_ROOT = Path(os.environ.get('CRM_PRIVATE_MEDIA_ROOT', str(BASE_DIR / 'private_media')))

# Client photos. With CRM_IMAGE_BUCKET set the photos live in that private S3 bucket (credentials come from the server
# environment or an IAM role, never from the browser). Without it they are kept in the private media folder, so a fresh
# checkout and the tests work with no setup.
CRM_IMAGE_BUCKET = os.environ.get('CRM_IMAGE_BUCKET', os.environ.get('AWS_STORAGE_BUCKET_NAME', '')).strip()
CRM_IMAGE_REGION = os.environ.get('CRM_IMAGE_REGION', os.environ.get('AWS_S3_REGION_NAME', os.environ.get('AWS_DEFAULT_REGION', ''))).strip()
CRM_IMAGE_PREFIX = os.environ.get('CRM_IMAGE_PREFIX', 'crm-images').strip('/ ')
CRM_IMAGE_MAX_MB = int(os.environ.get('CRM_IMAGE_MAX_MB', '25'))
CRM_IMAGE_URL_SECONDS = int(os.environ.get('CRM_IMAGE_URL_SECONDS', '300'))
# Videos and documents go from the browser straight to the bucket (the CRM never carries the bytes), so these limits are enforced by
# the bucket itself. Without a bucket a file comes through the CRM, which is limited to CRM_SERVER_UPLOAD_MB (keep it under the web
# server's own limit, for example nginx client_max_body_size).
CRM_VIDEO_MAX_MB = int(os.environ.get('CRM_VIDEO_MAX_MB', '500'))
CRM_DOC_MAX_MB = int(os.environ.get('CRM_DOC_MAX_MB', '50'))
CRM_SERVER_UPLOAD_MB = int(os.environ.get('CRM_SERVER_UPLOAD_MB', '25'))

# Key used to encrypt gateway secrets at rest. Keep it outside the database (env / secret
# manager). Falls back to a key derived from SECRET_KEY for development only.
CRM_ENCRYPTION_KEY = os.environ.get('CRM_ENCRYPTION_KEY', '').strip()

# Web Push (PWA install + notifications). Same keypair in every environment — see
# `python manage.py crm_generate_vapid_keys` and .env.example. Push is simply disabled
# (devices can still install the app, they just won't get push notifications) when a
# keypair isn't configured, e.g. on a fresh local checkout.
VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY', '').strip()
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY', '').strip()
VAPID_CLAIM_EMAIL = os.environ.get('VAPID_CLAIM_EMAIL', 'mailto:hr@bthinkx.com').strip()

# Free AI for the website chatbot and the CRM sales analyst. Any OpenAI-compatible endpoint works;
# the default is Groq's free tier (no card needed; key from https://console.groq.com/keys).
# Without a key both assistants still work in a simpler built-in mode.
CHATBOT_API_KEY = os.environ.get('CHATBOT_API_KEY', '').strip()
CHATBOT_BASE_URL = os.environ.get('CHATBOT_BASE_URL', 'https://api.groq.com/openai/v1').strip().rstrip('/')
CHATBOT_MODEL = os.environ.get('CHATBOT_MODEL', 'llama-3.3-70b-versatile').strip()
CHATBOT_FALLBACK_MODEL = os.environ.get('CHATBOT_FALLBACK_MODEL', 'llama-3.1-8b-instant').strip()
CHATBOT_DAILY_AI_LIMIT = int(os.environ.get('CHATBOT_DAILY_AI_LIMIT', '900'))  # stay inside the free quota
CHATBOT_WHATSAPP_NUMBER = os.environ.get('CHATBOT_WHATSAPP_NUMBER', '917736094292').strip()

# BEE, the admin's voice assistant on the owner dashboard: the name she greets and answers to.
BEE_OWNER_NAME = os.environ.get('BEE_OWNER_NAME', '').strip() or 'Joseph'

# Upload limits (Part 15.1)
CRM_MAX_UPLOAD_MB = int(os.environ.get('CRM_MAX_UPLOAD_MB', '10'))
# Hour (local time) the working day starts. Signing in earlier records no working time, so there is nothing to sign off.
CRM_WORK_DAY_STARTS_HOUR = int(os.environ.get('CRM_WORK_DAY_STARTS_HOUR', '5'))
DATA_UPLOAD_MAX_MEMORY_SIZE = 12 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 5000

# Session hygiene for staff (Part 3.6). Idle timeout is enforced per request by
# crm.core.middleware using CompanySettings.idle_timeout_minutes.
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_AGE = 60 * 60 * 24 * 365  # outlive any session so an old tab still has a cookie
CSRF_FAILURE_VIEW = 'crm.core.csrf.failure_view'
X_FRAME_OPTIONS = 'DENY'
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = 'same-origin'
if not DEBUG:
  SESSION_COOKIE_SECURE = True
  CSRF_COOKIE_SECURE = True
  SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
  SECURE_HSTS_SECONDS = int(os.environ.get('SECURE_HSTS_SECONDS', '0'))
  SECURE_SSL_REDIRECT = os.environ.get('SECURE_SSL_REDIRECT', 'false').lower() in ('1', 'true', 'yes')

CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in os.environ.get('CSRF_TRUSTED_ORIGINS', '').split(',') if o.strip()
]

# Scheduled jobs (Part 13.4). Run either with Celery beat (when REDIS_URL is set) or
# with cron:  */5 * * * *  python manage.py crm_run_jobs
CELERY_BEAT_SCHEDULE = {
    'crm-frequent-jobs': {'task': 'crm.tasks.run_frequent_jobs', 'schedule': 300.0},
    'crm-daily-jobs': {'task': 'crm.tasks.run_daily_jobs', 'schedule': 86400.0},
}

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {'request_id': {'()': 'crm.core.middleware.RequestIdLogFilter'}},
    'formatters': {
        'standard': {'format': '%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s'},
    },
    'handlers': {
        'console': {'class': 'logging.StreamHandler', 'formatter': 'standard', 'filters': ['request_id']},
    },
    'root': {'handlers': ['console'], 'level': os.environ.get('LOG_LEVEL', 'INFO')},
    'loggers': {
        'django.db.backends': {'level': 'WARNING'},
    },
}
