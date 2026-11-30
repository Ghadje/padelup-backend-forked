import logging
import threading

from django.db import connection

logger = logging.getLogger(__name__)


def run_in_background(func, *args, **kwargs):
    """Run slow side effects (emails, push notifications) outside the request,
    so the client never waits on SMTP or FCM. A slow mail server used to make
    requests time out on the phone after the data was already saved.

    Not a daemon thread: when a process exits (a management command, a
    gunicorn worker restart), Python waits for pending sends instead of
    dropping them. Each send is bounded by EMAIL_TIMEOUT.
    """
    def runner():
        try:
            func(*args, **kwargs)
        except Exception:
            logger.exception("Background task %s failed", getattr(func, '__name__', func))
        finally:
            # The thread got its own DB connection; don't leave it open.
            connection.close()

    threading.Thread(target=runner, daemon=False).start()
