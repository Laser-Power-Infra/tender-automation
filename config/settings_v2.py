"""Settings for automation-v2 (DJANGO_SETTINGS_MODULE=config.settings_v2).

The only database is AUTOMATION_V2_DATABASE_URL, which holds the webhooks table.
"""
from .settings import *  # noqa: F401,F403
from .settings import INSTALLED_APPS, os, dj_database_url

DATABASES = {
    "default": dj_database_url.parse(os.environ["AUTOMATION_V2_DATABASE_URL"], conn_max_age=600)
}

INSTALLED_APPS = INSTALLED_APPS + ["automation_v2"]
ROOT_URLCONF = "automation_v2.urls"

V2_TASKS_QUEUE = os.getenv("V2_TASKS_QUEUE", "automation-v2:tasks")
V2_PARSING_QUEUE = os.getenv("V2_PARSING_QUEUE", "automation-v2:parsing")
V2_SYNC_QUEUE = os.getenv("V2_SYNC_QUEUE", "automation-v2:sync")
V2_GEM_QUEUE = os.getenv("V2_GEM_QUEUE", "automation-v2:gem-sync")
V2_DOCKET_QUEUE = os.getenv("V2_DOCKET_QUEUE", "automation-v2:docket-tracking")
V2_SYNC_SPLIT_MINUTES = int(os.getenv("V2_SYNC_SPLIT_MINUTES", "10"))  # when the job names no limit of its own
