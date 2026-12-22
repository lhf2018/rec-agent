"""Request-scoped progress notifications, never model drafts or raw tool data."""
from contextlib import contextmanager
from contextvars import ContextVar

_listener = ContextVar('rec_agent_progress', default=None)


@contextmanager
def observe_progress(store, callback):
    token = _listener.set((store, callback))
    try:
        yield
    finally:
        _listener.reset(token)


def publish_progress(store, event):
    listener = _listener.get()
    if listener and listener[0] is store:
        listener[1](event)
