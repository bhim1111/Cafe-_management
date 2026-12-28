"""Production: debug off, HTTPS only, secure cookies and HSTS for one year."""

from ._secure import https_settings
from .base import *  # noqa: F401,F403

DEBUG = False
globals().update(https_settings(default_hsts_seconds=365 * 24 * 60 * 60))

# HSTS preload is a long-term promise to browser makers that can take months to undo,
# so it stays off on purpose. Turn it on only for your own domain, once you are sure.
SILENCED_SYSTEM_CHECKS = ["security.W021"]
