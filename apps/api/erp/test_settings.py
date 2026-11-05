import os

os.environ.setdefault("DJANGO_DEBUG", "1")
os.environ.setdefault("ERP_ALLOW_SQLITE", "1")
from .settings import *  # noqa: E402,F403

PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
