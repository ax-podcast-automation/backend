from contextlib import contextmanager
from hashlib import sha256
from threading import Lock

from django.db import connection


_local_locks = {name: Lock() for name in ("worker", "submit", "cleanup")}


@contextmanager
def podcast_lock(name, timeout=0):
    if connection.vendor != "mysql":
        lock = _local_locks[name]
        acquired = lock.acquire(timeout=timeout)
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()
        return

    database = connection.settings_dict["NAME"]
    lock_name = f"podcast:{sha256(database.encode()).hexdigest()[:40]}:{name}"
    with connection.cursor() as cursor:
        cursor.execute("SELECT GET_LOCK(%s, %s)", [lock_name, timeout])
        acquired = cursor.fetchone()[0] == 1
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT RELEASE_LOCK(%s)", [lock_name])
