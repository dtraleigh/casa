import sys
from pathlib import Path
import environ

env = environ.Env(DEBUG=(bool, False))
BASE_DIR = Path(__file__).resolve().parent.parent
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("SECRET")
DEBUG = True

ALLOWED_HOSTS = ['casa.leoandjen.com', '192.168.1.2', '127.0.0.1', 'emo-server', 'localhost']

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'core',
    'wemo',
    'ai_lab_core',
    'ai_lab_chatbot',
    'ai_lab_dtraleigh',
    'video_pipeline',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'casa.urls'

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

WSGI_APPLICATION = 'casa.wsgi.application'

# You are running only one DB, on the server, not locally
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'django_project2',
        'USER': 'django_user',
        'PASSWORD': env("CASA_DB_PASS"),
        'HOST': '127.0.0.1',
        'PORT': '5432',
    },
    'ai_lab': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'ai_lab',
        'USER': 'ai_lab_user',
        'PASSWORD': env("AI_LAB_DB_PASS"),
        'HOST': '127.0.0.1',
        'PORT': '5432',
    },
}

DATABASE_ROUTERS = ['ai_lab_core.routers.AiLabRouter']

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

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'America/New_York'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
STATIC_ROOT = '/home/leo/workspace/casa/static'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Ollama (AI Lab / Mycroft). Django and Ollama run on the same box (emo-server),
# so localhost is the default; override in .env if Django runs elsewhere.
OLLAMA_HOST = env("OLLAMA_HOST", default="http://localhost:11434")
OLLAMA_CHAT_MODEL = env("OLLAMA_CHAT_MODEL", default="llama3.1:8b")

# Per-request timeout (seconds) applied to every Ollama call. Generous by
# default because a cold model load plus a long generation can run well past
# httpx's ~5s default. A refused connection still fails fast; this only bounds
# how long a *hung* Ollama can block a request.
OLLAMA_TIMEOUT = env.int("OLLAMA_TIMEOUT", default=900)

# How many trailing messages of a conversation are sent to Ollama as context
# (the sliding window). The full transcript is always stored and displayed.
MYCROFT_HISTORY_WINDOW = env.int("MYCROFT_HISTORY_WINDOW", default=20)

# Mycroft service status (the nav bar's status dot and Logs -> Mycroft). Ollama
# runs in this Docker container; that tab starts, stops and restarts it through
# Docker's socket, which needs gunicorn's user in the `docker` group.
MYCROFT_OLLAMA_CONTAINER = env("MYCROFT_OLLAMA_CONTAINER", default="ollama")
MYCROFT_DOCKER_SOCKET = env("MYCROFT_DOCKER_SOCKET", default="/var/run/docker.sock")

# Ollama context window (tokens). Drives both the actual chat call (passed as
# num_ctx in the request options) and the UI's "N / <budget>" percentage, so the
# figure the user sees matches what Ollama actually allots.
MYCROFT_NUM_CTX = env.int("MYCROFT_NUM_CTX", default=8192)

# Embedding model for semantic memory (Phase 3). Messages and Knowledge entries
# are embedded with this and stored as pgvector columns for similarity search.
OLLAMA_EMBED_MODEL = env("OLLAMA_EMBED_MODEL", default="nomic-embed-text")

# Semantic-recall knobs (tunable via .env without a code change). Each new user
# turn pulls up to this many similar past messages (the user's own, from other
# conversations) and curated Knowledge entries into the system prompt.
MYCROFT_RETRIEVAL_MESSAGES = env.int("MYCROFT_RETRIEVAL_MESSAGES", default=5)
MYCROFT_RETRIEVAL_KNOWLEDGE = env.int("MYCROFT_RETRIEVAL_KNOWLEDGE", default=3)
# Cosine-distance ceiling; matches farther than this are treated as irrelevant
# and dropped, so weak matches don't pollute the prompt.
MYCROFT_RETRIEVAL_MAX_DISTANCE = env.float("MYCROFT_RETRIEVAL_MAX_DISTANCE", default=0.55)

# Tool calling (Phase 4). Max tool-call rounds per reply before Mycroft must
# answer with what it has, which bounds a model that keeps calling tools.
MYCROFT_TOOL_MAX_ROUNDS = env.int("MYCROFT_TOOL_MAX_ROUNDS", default=3)
# Per-request timeout (seconds) for the Open-Meteo weather API.
MYCROFT_WEATHER_TIMEOUT = env.float("MYCROFT_WEATHER_TIMEOUT", default=10)

# DTRaleigh AI Tools (ai_lab_dtraleigh). WordPress credentials are read from .env
# at runtime using each Site's prefix (DTR_LIVE_WP_USER, DTR_LIVE_WP_APP_PASSWORD,
# DTR_DEV_...). They are never stored in the database or in this file.
# Kill switch: while this is False, nothing is written to WordPress, whatever a
# page or command asks for. It stays False until the tool is done.
DTR_WP_WRITES_ENABLED = env.bool("DTR_WP_WRITES_ENABLED", default=False)
# Per-request timeout (seconds) for the WordPress REST API.
DTR_WP_TIMEOUT = env.float("DTR_WP_TIMEOUT", default=20)
# Ollama model for the tag tool (duplicate hints now, suggestions in Phase 3).
DTR_TAGGER_MODEL = env("DTR_TAGGER_MODEL", default=OLLAMA_CHAT_MODEL)

# Video pipeline (video_pipeline): docs/video-upload-pipeline-spec.md.
# Uploads are staged here: on the data disk next to the share, outside it, and
# on the cloud sync's exclude list. Created once at setup. The app never creates
# it, so if the data disk isn't mounted, uploads are refused at once instead of
# filling the OS disk.
VIDEO_PIPELINE_STAGING_DIR = env("VIDEO_PIPELINE_STAGING_DIR",
                                 default="/mnt/server_backups/casa_video_staging")
# The archive and Plex folders are picked under this root, and the pickers
# can't leave it. It's the emo-server path behind
# \\192.168.1.2\server_backups\Backup\Leo\Archive, and it's cloud synced.
VIDEO_PIPELINE_ROOT = env("VIDEO_PIPELINE_ROOT", default="/mnt/server_backups/file_share/Backup/Leo/Archive")
# How the pages show the root, so paths read the way Windows shows them.
VIDEO_PIPELINE_ROOT_DISPLAY = env("VIDEO_PIPELINE_ROOT_DISPLAY",
                                  default=r"\\192.168.1.2\server_backups\Backup\Leo\Archive")
# If set, the pickers (and, from step 6, publishing) refuse to touch the root
# unless this is a mount point: the data disk's. Otherwise an unmounted disk
# would look like an empty folder on the OS disk.
VIDEO_PIPELINE_REQUIRE_MOUNT = env("VIDEO_PIPELINE_REQUIRE_MOUNT", default="/mnt/server_backups")
VIDEO_PIPELINE_FFMPEG = env("VIDEO_PIPELINE_FFMPEG", default="ffmpeg")
VIDEO_PIPELINE_FFPROBE = env("VIDEO_PIPELINE_FFPROBE", default="ffprobe")
# The largest upload accepted, and the size of each upload request. nginx's
# client_max_body_size for /videos/ has to be above the chunk size (40m).
VIDEO_PIPELINE_MAX_UPLOAD_BYTES = env.int("VIDEO_PIPELINE_MAX_UPLOAD_BYTES", default=20 * 1024**3)
VIDEO_PIPELINE_CHUNK_BYTES = env.int("VIDEO_PIPELINE_CHUNK_BYTES", default=32 * 1024**2)
# Interrupted uploads are canceled after this many days without a new chunk.
# Finished uploads and failed publishes never expire.
VIDEO_PIPELINE_STALE_UPLOAD_DAYS = env.int("VIDEO_PIPELINE_STALE_UPLOAD_DAYS", default=7)
# Both copies get the same constant frame rate: the source's, rounded to the
# nearest standard rate and capped here.
VIDEO_PIPELINE_MAX_FPS = env.int("VIDEO_PIPELINE_MAX_FPS", default=60)
# The Plex copy is a remux (the video stream copied as is: fast and lossless)
# when the source is H.264, 8-bit, SDR and at a constant standard frame rate.
VIDEO_PIPELINE_PLEX_REMUX = env.bool("VIDEO_PIPELINE_PLEX_REMUX", default=True)
# leoandjen's pipeline API (its videos/api.py). The token is the same value as
# VIDEO_PIPELINE_API_TOKEN in leoandjen's .env; empty means not set up, and
# then nothing can be published. Its name contains TOKEN, so Django's debug
# page hides it.
LEOANDJEN_VIDEOS_API_URL = env("LEOANDJEN_VIDEOS_API_URL", default="https://www.leoandjen.com/videos/api/")
LEOANDJEN_VIDEOS_API_TOKEN = env("LEOANDJEN_VIDEOS_API_TOKEN", default="")
# Card thumbnails for page 1's Recent uploads. Created on first use; gitignored.
VIDEO_PIPELINE_THUMB_DIR = env("VIDEO_PIPELINE_THUMB_DIR", default=str(BASE_DIR / "media" / "video_pipeline"))
# The poster page starts here, or at the middle of a clip shorter than twice this.
VIDEO_PIPELINE_DEFAULT_POSTER_SECONDS = env.float("VIDEO_PIPELINE_DEFAULT_POSTER_SECONDS", default=3)
# HDR sources. "tonemap": the Plex copy is SDR H.264, which the Shield plays
# directly. "keep": HEVC 10-bit in the source's HDR format; try a clip on the
# Shield first. The web copy is always tone-mapped.
VIDEO_PIPELINE_PLEX_HDR = env("VIDEO_PIPELINE_PLEX_HDR", default="tonemap")
# Each copy's video encoder and quality, as ffmpeg arguments. If 4K Plex
# encodes are too slow, try "-preset medium", or NVENC, e.g.
# "-c:v h264_nvenc -preset p6 -rc vbr -cq 19 -b:v 0 -profile:v high".
VIDEO_PIPELINE_PROFILES = {
    "plex": env("VIDEO_PIPELINE_PLEX_ENCODER", default="-c:v libx264 -preset slow -crf 18 -profile:v high"),
    "web": env("VIDEO_PIPELINE_WEB_ENCODER", default="-c:v libx264 -preset medium -crf 22 -profile:v high"),
}

LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/login/'
LOGIN_URL = 'login'

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,

    'formatters': {
        'verbose': {
            'format': '[{asctime}] {levelname} {name}: {message}',
            'style': '{',
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
    },

    'handlers': {
        'file': {
            'level': 'DEBUG',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': '/var/log/django/debug.log',
            'formatter': 'verbose',
            'maxBytes': 50 * 1024 * 1024,  # 50MB
            'backupCount': 5,
        },
        'away_mode_file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': '/var/log/django/away_mode.log',
            'formatter': 'verbose',
            'maxBytes': 10 * 1024 * 1024,  # 10MB
            'backupCount': 3,
        },
        'dtraleigh_file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': '/var/log/django/dtraleigh.log',
            'formatter': 'verbose',
            'maxBytes': 10 * 1024 * 1024,  # 10MB
            'backupCount': 3,
        },
        'ollama_file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': '/var/log/django/ollama.log',
            'formatter': 'verbose',
            'maxBytes': 10 * 1024 * 1024,  # 10MB
            'backupCount': 3,
        },
        'video_pipeline_file': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': '/var/log/django/video_pipeline.log',
            'formatter': 'verbose',
            'maxBytes': 10 * 1024 * 1024,  # 10MB
            'backupCount': 3,
            # Opened on the first message, not at startup, so a missing or
            # unwritable file can't stop gunicorn or manage.py from starting.
            'delay': True,
        },
    },

    'loggers': {
        'django': {
            'handlers': ['file'],
            'level': 'INFO',
            'propagate': True,
        },
        # Drop bad-Host rejections from IP scanners; Django still returns 400.
        'django.security.DisallowedHost': {
            'handlers': [],
            'propagate': False,
        },
        'core.views': {
            'handlers': ['file'],
            'level': 'DEBUG',
            'propagate': False,
        },
        'ai_lab_chatbot.views': {
            'handlers': ['file'],
            'level': 'INFO',
            'propagate': False,
        },
        # Mycroft internals: tool routing decisions, tool and memory failures.
        'ai_lab_chatbot.mycroft': {
            'handlers': ['file'],
            'level': 'INFO',
            'propagate': False,
        },
        # DTRaleigh AI Tools: syncs, and every WordPress write, sent or dry run.
        'ai_lab_dtraleigh': {
            'handlers': ['dtraleigh_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'away_mode': {
            'handlers': ['away_mode_file'],
            'level': 'INFO',
            'propagate': False,
        },
        # Per-query Ollama runtime-fit snapshots (GPU/CPU split, size, context).
        'mycroft.ollama': {
            'handlers': ['ollama_file'],
            'level': 'INFO',
            'propagate': False,
        },
        # Video pipeline: uploads, cancels, cleanup, and later encodes and publishes.
        'video_pipeline': {
            'handlers': ['video_pipeline_file'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}

# `manage.py test` loads these same settings, so without this, test runs (mocked
# router replies, deliberately triggered errors) land in the live log files.
# assertLogs installs its own handler, so tests that check logging still work.
if len(sys.argv) > 1 and sys.argv[1] == 'test':
    LOGGING['handlers'] = {
        name: {'class': 'logging.NullHandler'} for name in LOGGING['handlers']
    }
    # Nor do tests reach the real leoandjen, whatever .env says: with no token
    # it counts as not set up. Tests that need it set a token and mock the calls,
    # and a slip would go to the .test address, which doesn't exist.
    LEOANDJEN_VIDEOS_API_URL = 'https://leoandjen.test/videos/api/'
    LEOANDJEN_VIDEOS_API_TOKEN = ''
