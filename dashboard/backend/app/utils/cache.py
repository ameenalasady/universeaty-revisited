# dashboard/backend/app/utils/cache.py
import functools
import threading
import time


def ttl_cache(ttl_seconds):
    """
    Keeps the result of a function without arguments. Requests that come while it is
    being worked out wait for that result, instead of doing the same work again.
    """

    def decorator(func):
        lock = threading.Lock()
        result = None
        expires_at = 0.0

        @functools.wraps(func)
        def wrapper():
            nonlocal result, expires_at
            with lock:
                if time.monotonic() >= expires_at:
                    result = func()
                    expires_at = time.monotonic() + ttl_seconds
                return result

        def clear():
            nonlocal expires_at
            with lock:
                expires_at = 0.0

        wrapper.clear = clear
        return wrapper

    return decorator
