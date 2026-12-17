# -*- coding: utf-8 -*-
"""Small reusable synchronization helpers for stateful framework objects."""
from __future__ import annotations

from functools import wraps


def synchronized(method):
    """Serialize a method on an object's reentrant state lock."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._state_lock:
            return method(self, *args, **kwargs)
    return wrapper
