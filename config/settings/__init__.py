"""Pick the settings for this environment.

Set DJANGO_ENV to development, staging or production. When it is not set,
DJANGO_DEBUG=1 means development and anything else means production, so an
existing deployment keeps its production settings without any change.
"""

from .base import ENVIRONMENT

if ENVIRONMENT == "development":
    from .development import *  # noqa: F401,F403
elif ENVIRONMENT == "staging":
    from .staging import *  # noqa: F401,F403
else:
    from .production import *  # noqa: F401,F403
