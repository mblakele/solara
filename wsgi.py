"""Gunicorn entry point for the Solara Flask application.

Imports the Flask app constructed at module level in :mod:`app` and
re-exports it as the ``wsgi:app`` target. Background services (MQTT
subscriber, load-management thread) are started by the gunicorn
``post_worker_init`` hook in :mod:`gunicorn.conf`, not at import time, so
tooling such as ``gunicorn --check-config`` can import this module without
starting threads.

The app object is named ``app`` so gunicorn's ``wsgi:app`` target works.
"""

from app import app  # noqa: F401  # pylint: disable=unused-import
# `app` is intentionally unused here: it is re-exported as the `wsgi:app`
# target gunicorn resolves at startup (see module docstring).
