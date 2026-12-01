"""
Django settings for savr_back project.
"""

import sys
from datetime import timedelta
from pathlib import Path

import boto3
from celery.schedules import crontab
from corsheaders.defaults import default_headers
from decouple import config

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config('SECRET_KEY', default='django-insecure-change-me-in-production')

# SECURITY WARNING: don't run with debug turned on in production!
# Sûr par défaut : DEBUG=False. En local, mettre DEBUG=True dans `.env` (cf. ENV_EXAMPLE.txt / setup.sh) ;
# DEBUG=True active aussi CORS_ALLOW_ALL_ORIGINS.
DEBUG = config('DEBUG', default=False, cast=bool)

# Tracing OpenAI Agents SDK (export vers OpenAI) : désactivé sauf opt-in explicite (données utilisateur).
AGENT_TRACING_ENABLED = config('AGENT_TRACING_ENABLED', default=False, cast=bool)

# Sentry Configuration
import sentry_sdk
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.django import DjangoIntegration

SENTRY_DSN = config('SENTRY_DSN', default='')

if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[
            DjangoIntegration(
                transaction_style='url',
                middleware_spans=True,
                signals_spans=True,
                cache_spans=True,
            ),
            CeleryIntegration(),
        ],
        # Set traces_sample_rate to 1.0 to capture 100%
        # of the transactions for performance monitoring.
        # We recommend adjusting this value in production.
        traces_sample_rate=0.1 if DEBUG else 0.05,
        # If you wish to associate users to errors (assuming you are using
        # django.contrib.auth) you may enable sending PII data.
        send_default_pii=True,
        # Set profiles_sample_rate to 1.0 to profile 100%
        # of sampled transactions.
        # We recommend adjusting this value in production.
        profiles_sample_rate=0.1 if DEBUG else 0.05,
        environment='development' if DEBUG else 'production',
    )

ALLOWED_HOSTS = ['*']

# Derrière Caddy (HTTPS terminé au proxy) : sans ça Django voit du HTTP et le CSRF admin échoue.
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True


def _build_csrf_trusted_origins():
    """Origines autorisées pour POST admin / formulaires (scheme obligatoire)."""
    raw = config('CSRF_TRUSTED_ORIGINS', default='').strip()
    origins = [o.strip().rstrip('/') for o in raw.split(',') if o.strip()] if raw else []

    domain = config('DOMAIN', default='').strip().rstrip('/')
    if domain:
        if '://' in domain:
            origins.insert(0, domain)
        else:
            origins.insert(0, f'https://{domain}')
            # Caddy local sans TLS
            origins.append(f'http://{domain}')

    # Déduplique en gardant l'ordre
    seen = set()
    deduped = []
    for origin in origins:
        if origin not in seen:
            seen.add(origin)
            deduped.append(origin)

    if not deduped:
        deduped = [
            'https://api.cookoo.tchikladze.fr',
            'https://tchikook.fr',
            'https://www.tchikook.fr',
        ]
    return deduped


# Requis dès Django 4+ pour le POST admin derrière HTTPS (l'API JWT n'est pas impactée).
CSRF_TRUSTED_ORIGINS = _build_csrf_trusted_origins()

if not DEBUG:
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_SECURE = True

# Recherche recettes sémantique (nomic 512d + hybride pg_trgm/pgvector)
EMBEDDING_DIMENSION = config('EMBEDDING_DIMENSION', default=512, cast=int)
SEARCH_SEMANTIC_MAX_DISTANCE = config('SEARCH_SEMANTIC_MAX_DISTANCE', default=0.45, cast=float)
SEARCH_HYBRID_WEIGHT_SEMANTIC = config('SEARCH_HYBRID_WEIGHT_SEMANTIC', default=0.65, cast=float)
SEARCH_HYBRID_WEIGHT_TRIGRAM = config('SEARCH_HYBRID_WEIGHT_TRIGRAM', default=0.35, cast=float)
# word_similarity : typo « healty » → « healthy » dans les tags (~0.5+)
SEARCH_TRIGRAM_MIN_SCORE = config('SEARCH_TRIGRAM_MIN_SCORE', default=0.08, cast=float)
SEARCH_HYBRID_MIN_SCORE = config('SEARCH_HYBRID_MIN_SCORE', default=0.18, cast=float)
SEARCH_CONTEXT_GEMINI_ENABLED = config('SEARCH_CONTEXT_GEMINI_ENABLED', default=True, cast=bool)

# Stats / badges / Récap (app `stats`)
# Récap annuel visible à partir du MM-DD de l'année demandée (staff : toujours ; RECAP_FORCE_AVAILABLE : tous).
RECAP_AVAILABLE_FROM = config('RECAP_AVAILABLE_FROM', default='12-01')
RECAP_FORCE_AVAILABLE = config('RECAP_FORCE_AVAILABLE', default=False, cast=bool)
# Push « Nouveau badge : Aubergine 🍆 » (catégorie `rewards`, plafond quotidien). Interrupteur global.
BADGE_PUSH_ENABLED = config('BADGE_PUSH_ENABLED', default=True, cast=bool)
# Badges loufoques (.claude-work/specs/badges-quirky.md). Rareté : % des cuisiniers actifs (≥ 1 « cuisiné »
# sur BADGE_RARITY_ACTIVE_DAYS jours) qui ont le badge, calcul quotidien (beat `stats-badge-rarity`).
# Sous BADGE_RARITY_MIN_ACTIVE_USERS cuisiniers actifs, le palier reste l'estimation du registre.
BADGE_RARITY_ACTIVE_DAYS = config('BADGE_RARITY_ACTIVE_DAYS', default=90, cast=int)
BADGE_RARITY_MIN_ACTIVE_USERS = config('BADGE_RARITY_MIN_ACTIVE_USERS', default=20, cast=int)
# Pas de notification pour un badge dont la date d'obtention a plus de N jours (rattrapage historique).
BADGE_NOTIFY_MAX_AGE_DAYS = config('BADGE_NOTIFY_MAX_AGE_DAYS', default=7, cast=int)
# Badges météo (phase 2, ville opt-in, Open-Meteo) : évalués en tâche Celery, jamais dans la requête.
WEATHER_BADGES_ENABLED = config('WEATHER_BADGES_ENABLED', default=False, cast=bool)
# PUT /api/weather/city/ par utilisateur et par jour (chaque changement enfile un géocodage Open-Meteo).
WEATHER_CITY_UPDATES_PER_USER_DAY = config('WEATHER_CITY_UPDATES_PER_USER_DAY', default=10, cast=int)
# « Classiques de tes amis » (recipes/services/dish_service.py) : plat cuisiné par ≥ N amis distincts
# (posts visibles) sur une fenêtre glissante ; au plus MAX plats ; cache par utilisateur (secondes).
DISH_CLASSICS_WINDOW_DAYS = config('DISH_CLASSICS_WINDOW_DAYS', default=30, cast=int)
DISH_CLASSICS_MIN_FRIENDS = config('DISH_CLASSICS_MIN_FRIENDS', default=3, cast=int)
DISH_CLASSICS_MAX = config('DISH_CLASSICS_MAX', default=5, cast=int)
DISH_CLASSICS_CACHE_SECONDS = config('DISH_CLASSICS_CACHE_SECONDS', default=300, cast=int)

# Notifications (app `notifications`, registre unique : notifications/registry.py)
# Plafond de push non transactionnelles par utilisateur et par jour (local) ; heures calmes par défaut 22:00–08:00.
NOTIFICATIONS_DAILY_CAP = config('NOTIFICATIONS_DAILY_CAP', default=2, cast=int)
# Heure locale (fuseau de l'utilisateur, défaut TIME_ZONE) du digest « Du nouveau chez tes amis ».
NOTIFICATIONS_DIGEST_HOUR = config('NOTIFICATIONS_DIGEST_HOUR', default=18, cast=int)
# Récap hebdo « Ta semaine à table » : jour (0 = lundi, 6 = dimanche) et heure locale.
NOTIFICATIONS_WEEKLY_RECAP_WEEKDAY = config('NOTIFICATIONS_WEEKLY_RECAP_WEEKDAY', default=6, cast=int)
NOTIFICATIONS_WEEKLY_RECAP_HOUR = config('NOTIFICATIONS_WEEKLY_RECAP_HOUR', default=19, cast=int)
# Schéma des liens profonds envoyés dans `data.url` (tchikook://post/12).
NOTIFICATIONS_DEEP_LINK_SCHEME = config('NOTIFICATIONS_DEEP_LINK_SCHEME', default='tchikook')
# Classification LLM différée des nouveaux ingrédients (Celery, par lots débouncés).
STATS_AUTO_CLASSIFY_INGREDIENTS = config('STATS_AUTO_CLASSIFY_INGREDIENTS', default=True, cast=bool)


# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'rest_framework_simplejwt',
    'corsheaders',
    'channels',
    'core',
    'accounts',
    'recipes',
    'emails',
    'chat',
    'appversion',
    'stats',
    'notifications',
    'tables',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'savr_back.middleware.TimingMiddleware',
    'appversion.middleware.AppVersionEnforcementMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'accounts.household_cache.HouseholdRequestCacheMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'savr_back.urls'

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
            ],
        },
    },
]

WSGI_APPLICATION = 'savr_back.wsgi.application'
ASGI_APPLICATION = 'savr_back.asgi.application'


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': config('DB_NAME', default='savr_db'),
        'USER': config('DB_USER', default='postgres'),
        'PASSWORD': config('DB_PASSWORD', default=''),
        'HOST': config('DB_HOST', default='localhost'),
        'PORT': config('DB_PORT', default='5432'),
    }
}


# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = 'fr-fr'

TIME_ZONE = 'Europe/Paris'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
# En DEBUG, WhiteNoise peut servir depuis les apps sans collectstatic.
WHITENOISE_USE_FINDERS = DEBUG

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Custom User Model
AUTH_USER_MODEL = 'accounts.User'

# Paywall / entitlements — when True, AI features require plan=premium
AI_PAYWALL_ENABLED = config('AI_PAYWALL_ENABLED', default=False, cast=bool)
# Mise en forme IA d'une recette (POST /recipes/formalize/, « Ta recette » écrite et lien collé de
# « J'ai cuisiné ») : ouverte à tous, plafonnée par utilisateur et par mois calendaire (0 = sans plafond).
AI_RECIPE_MONTHLY_CAP = config('AI_RECIPE_MONTHLY_CAP', default=30, cast=int)

# Modèle du chat agent (endpoint OpenAI-compatible Gemini). Dédié : `AI_MODEL` pilote le pipeline
# recettes (formalisation, génération) et peut pointer vers un modèle dont le tool calling multi-tour
# n'est pas compatible avec le bridge Agents SDK (ex. Gemini 3 : thought signatures obligatoires).
CHAT_AI_MODEL = config('CHAT_AI_MODEL', default='gemini-2.5-flash')
# Historique du chat (« Tes conversations ») : titre auto = 1re phrase du 1er message tout de suite, puis un appel
# LLM court en Celery après le 1er échange (même endpoint / modèle que le chat, repli silencieux). Suppression
# douce (`deleted_at`) purgée définitivement après CHAT_DELETED_RETENTION_DAYS (beat quotidien).
CHAT_TITLE_LLM_ENABLED = config('CHAT_TITLE_LLM_ENABLED', default=True, cast=bool)
CHAT_TITLE_LLM_TIMEOUT_SECONDS = config('CHAT_TITLE_LLM_TIMEOUT_SECONDS', default=5.0, cast=float)
CHAT_DELETED_RETENTION_DAYS = config('CHAT_DELETED_RETENTION_DAYS', default=30, cast=int)

# « Plan de bataille » (POST /api/battle-plan/) : le plan est déterministe ; la reformulation LLM (même endpoint
# OpenAI-compatible et même modèle que le chat) est optionnelle, avec délai court et repli sur le texte déterministe.
BATTLE_PLAN_LLM_ENABLED = config('BATTLE_PLAN_LLM_ENABLED', default=False, cast=bool)
BATTLE_PLAN_LLM_TIMEOUT_SECONDS = config('BATTLE_PLAN_LLM_TIMEOUT_SECONDS', default=6.0, cast=float)
BATTLE_PLAN_POLISH_CACHE_SECONDS = config('BATTLE_PLAN_POLISH_CACHE_SECONDS', default=7 * 24 * 3600, cast=int)
# « Ta cuisine » (recipes/services/equipment_*.py) : recherche (exclude = plats infaisables retirés + déclassement,
# rank = déclassement seul, off) et « Adapter pour chez moi » (LLM synchrone, délai court, sans nouvel essai).
EQUIPMENT_SEARCH_MODE = config('EQUIPMENT_SEARCH_MODE', default='exclude')
EQUIPMENT_ADAPT_ENABLED = config('EQUIPMENT_ADAPT_ENABLED', default=True, cast=bool)
EQUIPMENT_ADAPT_LLM_TIMEOUT_SECONDS = config('EQUIPMENT_ADAPT_LLM_TIMEOUT_SECONDS', default=8.0, cast=float)
# Fiche produit des courses (GET /api/ingredients/<id>/info/) : en base sinon générée une fois (synchrone, budget
# total ≤ INGREDIENT_INFO_LLM_TIMEOUT_SECONDS) avec INGREDIENT_INFO_MODEL ; nom de modèle refusé par le fournisseur →
# repli sur CHAT_AI_MODEL (avertissement en log). Échec → 503, rien n'est stocké, pas de nouvel appel avant le délai.
INGREDIENT_INFO_MODEL = config('INGREDIENT_INFO_MODEL', default='gemini-3.5-flash')
INGREDIENT_INFO_LLM_ENABLED = config('INGREDIENT_INFO_LLM_ENABLED', default=True, cast=bool)
INGREDIENT_INFO_LLM_TIMEOUT_SECONDS = config('INGREDIENT_INFO_LLM_TIMEOUT_SECONDS', default=8.0, cast=float)
INGREDIENT_INFO_FAILURE_COOLDOWN_SECONDS = config('INGREDIENT_INFO_FAILURE_COOLDOWN_SECONDS', default=600, cast=int)
INGREDIENT_INFO_READS_PER_USER_HOUR = config('INGREDIENT_INFO_READS_PER_USER_HOUR', default=300, cast=int)
INGREDIENT_INFO_GENERATIONS_PER_USER_HOUR = config('INGREDIENT_INFO_GENERATIONS_PER_USER_HOUR', default=30, cast=int)

# Billing architecture:
# - contact_email : mailto support (défaut — safe App Store / en attendant IAP ou web)
# - web_handoff   : token app → tchikook.fr (Stancer plus tard)
# - iap           : App Store / Play Billing (rebuild + lib native)
BILLING_CHECKOUT_MODE = config('BILLING_CHECKOUT_MODE', default='contact_email')
BILLING_SUPPORT_EMAIL = config('BILLING_SUPPORT_EMAIL', default='contact@tchikook.fr')
BILLING_WEB_CHECKOUT_BASE_URL = config(
    'BILLING_WEB_CHECKOUT_BASE_URL',
    default='https://tchikook.fr/licence',
)
BILLING_HANDOFF_TTL_SECONDS = config('BILLING_HANDOFF_TTL_SECONDS', default=600, cast=int)
# Prix placeholders (à affiner) — mensuel / annuel
BILLING_MONTHLY_PRICE_CENTS = config('BILLING_MONTHLY_PRICE_CENTS', default=499, cast=int)
BILLING_MONTHLY_PRICE_LABEL = config('BILLING_MONTHLY_PRICE_LABEL', default='4,99 €')
BILLING_YEARLY_PRICE_CENTS = config('BILLING_YEARLY_PRICE_CENTS', default=3999, cast=int)
BILLING_YEARLY_PRICE_LABEL = config('BILLING_YEARLY_PRICE_LABEL', default='39,99 €')
BILLING_YEARLY_MONTHLY_EQ_LABEL = config('BILLING_YEARLY_MONTHLY_EQ_LABEL', default='3,33 €')
BILLING_YEARLY_SAVINGS_LABEL = config('BILLING_YEARLY_SAVINGS_LABEL', default='~4 mois offerts')
BILLING_YEARLY_SAVINGS_AMOUNT_LABEL = config('BILLING_YEARLY_SAVINGS_AMOUNT_LABEL', default='~20 €')
BILLING_YEARLY_WEEKLY_EQ_LABEL = config('BILLING_YEARLY_WEEKLY_EQ_LABEL', default='0,77 €')
BILLING_YEARLY_LIST_PRICE_LABEL = config('BILLING_YEARLY_LIST_PRICE_LABEL', default='59,99 €')
BILLING_LICENSE_CURRENCY = config('BILLING_LICENSE_CURRENCY', default='eur')
# Compat anciens settings one-shot (fallback)
BILLING_LICENSE_PRICE_CENTS = config('BILLING_LICENSE_PRICE_CENTS', default=3999, cast=int)
BILLING_LICENSE_PRICE_LABEL = config('BILLING_LICENSE_PRICE_LABEL', default='39,99 €')

# REST Framework settings
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': ('rest_framework_simplejwt.authentication.JWTAuthentication',),
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.AllowAny',
    ],
    'DEFAULT_PAGINATION_CLASS': 'recipes.pagination.CustomPageNumberPagination',
    'PAGE_SIZE': 20,
    # Éviter le coût du Browsable API par défaut
    'DEFAULT_RENDERER_CLASSES': ('rest_framework.renderers.JSONRenderer',),
}

# JWT Settings
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(days=1),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=365),  # Refresh token valide 1 an (quasi-infini)
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'AUTH_HEADER_TYPES': ('Bearer',),
}

# CORS Settings
# En développement, autoriser toutes les origines pour Expo Go
if DEBUG:
    CORS_ALLOW_ALL_ORIGINS = True
else:
    CORS_ALLOWED_ORIGINS = [
        'http://localhost:19006',
        'http://127.0.0.1:19006',
        'http://localhost:8081',
        'http://127.0.0.1:8081',
    ]

CORS_ALLOW_CREDENTIALS = True
# En-têtes envoyés par l'app (Expo web compris) en plus des défauts de django-cors-headers :
# idempotence (`POST /posts/cooked/`, listes de courses) et version de l'app (contrôle de version).
CORS_ALLOW_HEADERS = (
    *default_headers,
    'idempotency-key',
    'x-idempotency-key',
    'x-app-version',
    'x-app-platform',
    'x-app-build',
)

# AWS S3 Configuration for file storage
AWS_ACCESS_KEY_ID = config('AWS_ACCESS_KEY_ID', default='')
AWS_SECRET_ACCESS_KEY = config('AWS_SECRET_ACCESS_KEY', default='')
AWS_BUCKET = config('AWS_BUCKET', default='')
AWS_STORAGE_BUCKET_NAME = AWS_BUCKET  # Alias pour compatibilité
AWS_S3_REGION_NAME = config('AWS_S3_REGION_NAME', default='eu-west-3')
AWS_ENDPOINT = config('AWS_ENDPOINT', default='')
AWS_USE_PATH_STYLE_ENDPOINT = config('AWS_USE_PATH_STYLE_ENDPOINT', default='false', cast=bool)

# Construire le custom domain
if AWS_ENDPOINT:
    # Pour MinIO ou endpoint personnalisé
    if AWS_USE_PATH_STYLE_ENDPOINT:
        AWS_S3_CUSTOM_DOMAIN = AWS_ENDPOINT.replace('http://', '').replace('https://', '')
    else:
        AWS_S3_CUSTOM_DOMAIN = f'{AWS_BUCKET}.{AWS_ENDPOINT.replace("http://", "").replace("https://", "")}'
else:
    AWS_S3_CUSTOM_DOMAIN = f'{AWS_BUCKET}.s3.{AWS_S3_REGION_NAME}.amazonaws.com'

AWS_S3_OBJECT_PARAMETERS = {
    'CacheControl': 'max-age=86400',
}
AWS_DEFAULT_ACL = 'public-read'
AWS_QUERYSTRING_AUTH = False

# Media files → S3/MinIO. Static admin → WhiteNoise (le navigateur ne peut pas
# charger le CSS depuis minio:9000 / une IP LAN privée).
if AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY and AWS_BUCKET:
    DEFAULT_FILE_STORAGE = 'storages.backends.s3boto3.S3Boto3Storage'
    AWS_S3_FILE_OVERWRITE = False
    AWS_S3_VERIFY = True

STATICFILES_STORAGE = 'whitenoise.storage.CompressedStaticFilesStorage'

# Celery configuration
CELERY_BROKER_URL = config('CELERY_BROKER_URL', default='redis://localhost:6379/0')
CELERY_RESULT_BACKEND = config('CELERY_RESULT_BACKEND', default='redis://localhost:6379/0')
CELERY_TASK_DEFAULT_QUEUE = 'savr_default'
CELERY_TASK_DEFAULT_EXCHANGE = 'savr'
CELERY_TASK_DEFAULT_ROUTING_KEY = 'savr.default'
# Personne ne lit d'AsyncResult (le suivi passe par RecipeImportRequest) : ignorer les résultats évite que
# `apply_async` s'abonne au backend Redis (~19 s de reconnexion dans la requête si Redis est absent).
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_TRACK_STARTED = True
# Publication depuis une requête : ne jamais attendre longtemps un broker injoignable.
CELERY_BROKER_CONNECTION_TIMEOUT = 2
CELERY_BROKER_TRANSPORT_OPTIONS = {'socket_connect_timeout': 1, 'socket_timeout': 5, 'retry_on_timeout': True}
CELERY_TASK_TIME_LIMIT = 60 * 10  # 10 minutes
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
# macOS: prefork + libs Objective-C (Sentry, httpx, SDK OpenAI…) → SIGABRT au fork().
# En local sur Darwin, solo par défaut ; prefork reste le défaut ailleurs (Docker/Linux).
_default_celery_pool = 'solo' if sys.platform == 'darwin' else 'prefork'
CELERY_WORKER_POOL = config('CELERY_WORKER_POOL', default=_default_celery_pool)
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
# « Les tablées » (.claude-work/specs/tables.md) : 2 à 8 membres (invitations comprises), 5 tablées max par personne.
TABLE_MIN_MEMBERS = config('TABLE_MIN_MEMBERS', default=2, cast=int)
TABLE_MAX_MEMBERS = config('TABLE_MAX_MEMBERS', default=8, cast=int)
TABLES_MAX_PER_USER = config('TABLES_MAX_PER_USER', default=5, cast=int)
# « Je l'ai déjà » : un repas planifié est proposé à la confirmation une fois son créneau passé
# (heure prévue + COOKED_PENDING_GRACE_MINUTES, sinon fin de créneau par défaut), aujourd'hui et hier.
COOKED_PENDING_GRACE_MINUTES = config('COOKED_PENDING_GRACE_MINUTES', default=60, cast=int)
COOKED_PENDING_MAX = config('COOKED_PENDING_MAX', default=3, cast=int)
# Rappel du soir « Tu as cuisiné … ? » (heure locale, 1 par soir au plus).
NOTIFICATIONS_COOKED_PENDING_HOUR = config('NOTIFICATIONS_COOKED_PENDING_HOUR', default=21, cast=int)
# Push du dimanche des tablées (même beat que le récap hebdo, même jour).
NOTIFICATIONS_TABLES_WEEKLY_HOUR = config('NOTIFICATIONS_TABLES_WEEKLY_HOUR', default=19, cast=int)

# Celery beat (process dédié : `celery -A savr_back beat -l info`). Les tâches filtrent elles-mêmes
# l'heure locale de chaque utilisateur et sont idempotentes (dedupe_key) : un passage par heure suffit.
CELERY_BEAT_SCHEDULE = {
    'notifications-friends-digest': {
        'task': 'notifications.tasks.send_friends_digests_task',
        'schedule': crontab(minute=0),
    },
    'notifications-weekly-recap': {
        'task': 'notifications.tasks.send_weekly_recaps_task',
        'schedule': crontab(minute=5),
    },
    'notifications-cooked-pending': {
        'task': 'notifications.tasks.send_cooked_pending_reminders_task',
        'schedule': crontab(minute=10),
    },
    'core-purge-idempotency-records': {
        'task': 'core.tasks.purge_expired_idempotency_records_task',
        'schedule': crontab(minute=20),
    },
    # Rareté des badges (% des cuisiniers actifs), une fois par jour.
    'stats-badge-rarity': {
        'task': 'stats.tasks.compute_badge_rarity_task',
        'schedule': crontab(hour=4, minute=40),
    },
    # Conversations du chat supprimées par l'utilisateur depuis plus de CHAT_DELETED_RETENTION_DAYS.
    'chat-purge-deleted-conversations': {
        'task': 'chat.tasks.purge_deleted_conversations_task',
        'schedule': crontab(hour=4, minute=50),
    },
}

# Email queues (priority routing)
# Rappel push « photo à table » après complete_cooking (secondes). Ex. 10800 = 3 h ; 90 pour tests.
MEAL_TIME_PHOTO_REMINDER_DELAY_SECONDS = config(
    'MEAL_TIME_PHOTO_REMINDER_DELAY_SECONDS',
    default=10800,
    cast=int,
)

CELERY_TASK_QUEUES = (
    # default
    __import__('kombu').Queue('savr_default', routing_key='savr.default'),
    # emails
    __import__('kombu').Queue('emails_urgent', routing_key='emails.urgent'),
    __import__('kombu').Queue('emails_high', routing_key='emails.high'),
    __import__('kombu').Queue('emails_normal', routing_key='emails.normal'),
    __import__('kombu').Queue('emails_low', routing_key='emails.low'),
)

# Microsoft Graph (app-only)
MS_GRAPH_TENANT_ID = config('MS_GRAPH_TENANT_ID', default='')
MS_GRAPH_CLIENT_ID = config('MS_GRAPH_CLIENT_ID', default='')
MS_GRAPH_CLIENT_SECRET = config('MS_GRAPH_CLIENT_SECRET', default='')
MS_GRAPH_SENDER = config('MS_GRAPH_SENDER', default='')
EMAIL_FROM_ADDRESS = config('EMAIL_FROM_ADDRESS', default='noreply@tchikook.fr')

# Public URL (used to build password reset links).
# In local dev you may have API_URL=http://host:8000/api -> public base is http://host:8000
API_URL = config('API_URL', default='')
if API_URL and API_URL.rstrip('/').endswith('/api'):
    PUBLIC_BASE_URL = API_URL.rstrip('/')[:-4]
else:
    PUBLIC_BASE_URL = config('PUBLIC_BASE_URL', default='')

# Liens d'invitation (« Tes amis avant ton premier plat », .claude-work/specs/density.md).
# Domaine public du site (landing), pas l'hôte de l'API (PUBLIC_BASE_URL) : https://tchikook.fr/i/<code>.
INVITE_BASE_URL = config('INVITE_BASE_URL', default='https://tchikook.fr').strip().rstrip('/')
# Liens de partage (`share_url` des recettes / posts / profils : <base>/r/<id>, /p/<id>, /u/<username>),
# même domaine que les invitations par défaut (.claude-work/specs/deep-links.md).
PUBLIC_WEB_BASE_URL = (
    config('PUBLIC_WEB_BASE_URL', default='').strip().rstrip('/') or INVITE_BASE_URL or 'https://tchikook.fr'
)
# Proxys de confiance devant Django (Caddy en prod : 1). L'IP client des limites de débit = entrée de
# X-Forwarded-For ajoutée par le dernier de ces proxys (N-ième en partant de la droite) ; 0 = REMOTE_ADDR.
# Ne jamais publier le port 8000 de Django : sans proxy, X-Forwarded-For serait falsifiable.
TRUSTED_PROXY_COUNT = config('TRUSTED_PROXY_COUNT', default=1, cast=int)
# Clé partagée du site (fonctions Vercel) pour les aperçus publics et l'aperçu d'invitation : en-tête
# X-Tchikook-Preview-Key (comparaison à temps constant) → limite par visiteur relayé (X-Tchikook-Visitor-IP)
# sous un plafond global par heure, au lieu de la limite par IP. Vide = désactivé.
PUBLIC_PREVIEW_SERVER_KEY = config('PUBLIC_PREVIEW_SERVER_KEY', default='').strip()
PUBLIC_PREVIEW_SERVER_LIMIT_PER_HOUR = config('PUBLIC_PREVIEW_SERVER_LIMIT_PER_HOUR', default=5000, cast=int)
# Un invité (code valide à l'inscription ou plus tard) saute la liste d'attente (et son email est
# ajouté aux emails autorisés). False : l'amitié est créée mais la validation admin reste requise.
INVITE_BYPASSES_WAITLIST = config('INVITE_BYPASSES_WAITLIST', default=True, cast=bool)
# Utilisations max par code (un code régénéré repart de zéro) ; 0 = illimité.
INVITE_CODE_MAX_USES = config('INVITE_CODE_MAX_USES', default=50, cast=int)

# Contrôle de version de l'app (GET /api/app/version-check/).
# La source principale est le modèle AppVersionPolicy (admin) ; ces variables ne servent que de
# repli quand aucune ligne n'existe pour la plateforme (vide → statut « ok »).
APP_LATEST_VERSION_IOS = config('APP_LATEST_VERSION_IOS', default='')
APP_MIN_SUPPORTED_VERSION_IOS = config('APP_MIN_SUPPORTED_VERSION_IOS', default='')
APP_STORE_URL_IOS = config('APP_STORE_URL_IOS', default='')
APP_LATEST_VERSION_ANDROID = config('APP_LATEST_VERSION_ANDROID', default='')
APP_MIN_SUPPORTED_VERSION_ANDROID = config('APP_MIN_SUPPORTED_VERSION_ANDROID', default='')
APP_STORE_URL_ANDROID = config('APP_STORE_URL_ANDROID', default='')
# Blocage global (HTTP 426) des requêtes /api/ dont X-App-Version < min_supported_version.
APP_VERSION_ENFORCEMENT = config('APP_VERSION_ENFORCEMENT', default=False, cast=bool)

# Channels configuration (WebSocket)
CHANNEL_REDIS_URL = config('CHANNEL_REDIS_URL', default='redis://localhost:6379/1')
CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {
            'hosts': [CHANNEL_REDIS_URL],
        },
    },
}


def build_s3_url(image_path):
    """
    Construire l'URL complète d'une image à partir de son chemin relatif dans S3.

    Args:
        image_path: Chemin relatif (ex: 'meal_plans/70/6096a520a71247229f1cae315fc2bd84.jpg')

    Returns:
        URL complète de l'image
    """
    if not image_path:
        return None

    # Nettoyer le chemin (enlever le préfixe s3:/ si présent)
    clean_path = image_path.replace('s3:/', '').lstrip('/')

    if AWS_ENDPOINT and AWS_USE_PATH_STYLE_ENDPOINT:
        # Format path-style: http://localhost:9000/bucket/key
        protocol = 'https' if AWS_ENDPOINT.startswith('https://') else 'http'
        endpoint_host = AWS_ENDPOINT.replace('http://', '').replace('https://', '')
        return f'{protocol}://{endpoint_host}/{AWS_BUCKET}/{clean_path}'
    elif AWS_ENDPOINT:
        # Format virtual-hosted avec endpoint personnalisé
        return f'{AWS_ENDPOINT}/{AWS_BUCKET}/{clean_path}'
    elif AWS_S3_CUSTOM_DOMAIN:
        # Format avec custom domain
        protocol = 'https' if not AWS_ENDPOINT or AWS_ENDPOINT.startswith('https://') else 'http'
        return f'{protocol}://{AWS_S3_CUSTOM_DOMAIN}/{clean_path}'
    else:
        # Format AWS standard
        return f'https://{AWS_BUCKET}.s3.{AWS_S3_REGION_NAME}.amazonaws.com/{clean_path}'


_S3_CLIENT = None


def build_s3_client():
    """Créer un client S3/MinIO partagé."""
    global _S3_CLIENT
    if _S3_CLIENT is not None:
        return _S3_CLIENT

    config_kwargs = {
        'aws_access_key_id': AWS_ACCESS_KEY_ID,
        'aws_secret_access_key': AWS_SECRET_ACCESS_KEY,
        'region_name': AWS_S3_REGION_NAME,
    }
    if AWS_ENDPOINT:
        config_kwargs['endpoint_url'] = AWS_ENDPOINT
        if AWS_ENDPOINT.startswith('http://'):
            config_kwargs['use_ssl'] = False
    _S3_CLIENT = boto3.client('s3', **config_kwargs)
    return _S3_CLIENT


_PRESIGNED_URL_CACHE = {}


def build_presigned_get_url(image_path, expires_in=3600):
    """Générer une URL pré-signée pour télécharger une image (cache en mémoire)."""
    if not image_path:
        return None

    clean_path = image_path.replace('s3:/', '').lstrip('/')

    if not AWS_BUCKET or not AWS_ACCESS_KEY_ID or not AWS_SECRET_ACCESS_KEY:
        return build_s3_url(clean_path)

    import time

    cache_key = (clean_path, expires_in)
    now = time.time()
    cached = _PRESIGNED_URL_CACHE.get(cache_key)
    if cached and cached[1] > now:
        return cached[0]

    try:
        client = build_s3_client()
        url = client.generate_presigned_url(
            'get_object',
            Params={'Bucket': AWS_BUCKET, 'Key': clean_path},
            ExpiresIn=expires_in,
        )
        # Rafraîchir 5 min avant expiration
        _PRESIGNED_URL_CACHE[cache_key] = (url, now + max(expires_in - 300, 60))
        return url
    except Exception:
        return build_s3_url(clean_path)
