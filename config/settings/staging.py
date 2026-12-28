"""Staging: production settings for a test copy of the site.

HSTS defaults to one hour here, so a staging mistake is not remembered by
browsers for long. Use a separate database and secret key from production.
"""

from ._secure import https_settings
from .base import *  # noqa: F401,F403

DEBUG = False
globals().update(https_settings(default_hsts_seconds=60 * 60))
