# dashboard/backend/app/utils/log_tailer.py
import os
import time

from app.utils.privacy import mask_phones

BACKFILL_LINES = 80
READ_CHUNK_SIZE = 64 * 1024
POLL_INTERVAL = 0.5
HEARTBEAT_INTERVAL = 5.0


def _read_last_lines(file_obj, count):
    """Returns the last complete lines and where they end."""
    offset = end = file_obj.seek(0, os.SEEK_END)
    data = b""
    while offset > 0 and data.count(b"\n") <= count:
        start = max(offset - READ_CHUNK_SIZE, 0)
        file_obj.seek(start)
        data = file_obj.read(offset - start) + data
        offset = start
    *lines, rest = data.split(b"\n")
    return lines[-count:], end - len(rest)


def _event(line):
    return f"data: {mask_phones(line.decode('utf-8', errors='ignore').strip())}\n\n"


def _is_replaced(file_obj, path):
    """Whether the log was rotated: the open file is then a backup or was emptied."""
    try:
        current = os.stat(path)
    except FileNotFoundError:
        return False  # in the middle of being rotated
    opened = os.fstat(file_obj.fileno())
    return current.st_ino != opened.st_ino or file_obj.tell() > opened.st_size


def tail_log(log_file_path):
    try:
        f = open(log_file_path, "rb")
    except OSError:
        yield f"data: LOG FILE NOT FOUND AT {log_file_path}\n\n"
        return

    try:
        lines, end = _read_last_lines(f, BACKFILL_LINES)
        for line in lines:
            yield _event(line)

        f.seek(end)
        last_heartbeat = time.time()
        partial = b""
        while True:
            # Checked first, so that the last lines before the rotation aren't lost
            replaced = _is_replaced(f, log_file_path)
            line = partial + f.readline()
            if line.endswith(b"\n"):
                partial = b""
                yield _event(line)
                continue
            partial = line
            if replaced:
                f.close()
                f = open(log_file_path, "rb")
                partial = b""
                yield "data: [SYSTEM] Log file rotated. Resuming tail.\n\n"
                continue
            now = time.time()
            if now - last_heartbeat > HEARTBEAT_INTERVAL:
                yield ": keepalive\n\n"
                last_heartbeat = now
            time.sleep(POLL_INTERVAL)
    except OSError:
        return
    finally:
        f.close()
