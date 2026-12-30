"""Private bounded native-judge runner with an inherited evaluation writer lease.

Only the trusted controller supplies requests. This is not candidate execution,
a receipt validator, a general command API, or authority to retry an invocation.
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path


class ProcessError(RuntimeError):
    pass


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ProcessError("duplicate private JSON key")
        result[key] = value
    return result


def decode(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_pairs,
                           parse_constant=lambda value: (_ for _ in ()).throw(ProcessError("nonfinite JSON")))
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ProcessError("invalid private JSON") from error
    if type(value) is not dict or canonical(value) != raw:
        raise ProcessError("private JSON is not a canonical object")
    return value


def _regular(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ProcessError("private process file has invalid ownership/type/mode/links")


def _same_named(fd, path):
    opened, named = os.fstat(fd), os.stat(path, follow_symlinks=False)
    _regular(opened)
    _regular(named)
    if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
        raise ProcessError("private process file identity changed")


def read_private(path, limit=256 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        _same_named(fd, path)
        if os.fstat(fd).st_size > limit:
            raise ProcessError("private process file exceeds bound")
        chunks, count = [], 0
        while True:
            chunk = os.read(fd, min(65536, limit + 1 - count))
            if not chunk:
                break
            chunks.append(chunk)
            count += len(chunk)
            if count > limit:
                raise ProcessError("private process file grew beyond bound")
        _same_named(fd, path)
        return b"".join(chunks)
    finally:
        os.close(fd)


@contextmanager
def writer_lease(path, request_id, config_identity):
    """Held through native termination; pass this fd to the judge itself."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        _same_named(fd, path)
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        _same_named(fd, path)
        raw = os.read(fd, 4097)
        expected = {"v": 1, "request_id": request_id, "active": True,
                    "config_identity": config_identity}
        if len(raw) > 4096 or decode(raw) != expected or raw != canonical(expected):
            raise ProcessError("evaluation admission is closed or binding differs")
        yield fd
    finally:
        # Do not explicitly LOCK_UN: a native child may retain the inherited
        # open-file description if this runner is killed unexpectedly.
        os.close(fd)


def close_admission(path, request_id, config_identity):
    """Refuse while any registered native or bridge writer retains its lease."""
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        _same_named(fd, path)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _same_named(fd, path)
        raw = os.read(fd, 4097)
        value = decode(raw)
        expected = {"v": 1, "request_id": request_id, "active": value.get("active"),
                    "config_identity": config_identity}
        if (len(raw) > 4096 or type(value.get("active")) is not bool
                or raw != canonical(expected)):
            raise ProcessError("evaluation permit binding differs")
        if value["active"]:
            value["active"] = False
            raw = canonical(value)
            os.lseek(fd, 0, os.SEEK_SET)
            offset = 0
            while offset < len(raw):
                n = os.write(fd, raw[offset:])
                if n <= 0:
                    raise ProcessError("permit close made no progress")
                offset += n
            os.ftruncate(fd, len(raw))
            os.fsync(fd)
        _same_named(fd, path)
    finally:
        os.close(fd)


def capture(argv, *, cwd, env, timeout_ms, stream_bytes, inherited=()):
    """Bound both pipes concurrently; distinguish process status from capture."""
    if (type(timeout_ms) is not int or not 1 <= timeout_ms <= 3_600_000
            or type(stream_bytes) is not int or not 1 <= stream_bytes <= 4 * 1024 * 1024):
        raise ProcessError("invalid process bounds")
    start = time.monotonic()
    streams = [bytearray(), bytearray()]
    kind, process = "exit", None
    try:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True, pass_fds=tuple(inherited))
    except OSError:
        kind = "launch_error"
    if process is not None:
        try:
            with selectors.DefaultSelector() as selector:
                for index, pipe in enumerate((process.stdout, process.stderr)):
                    os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ, index)
                while selector.get_map():
                    left = timeout_ms / 1000 - (time.monotonic() - start)
                    if left <= 0:
                        kind = "timeout"
                        break
                    for key, _ in selector.select(min(left, 0.1)):
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        elif len(streams[key.data]) + len(chunk) > stream_bytes:
                            streams[key.data].extend(chunk[:stream_bytes - len(streams[key.data])])
                            kind = "collection_error"
                            break
                        else:
                            streams[key.data].extend(chunk)
                    if kind != "exit":
                        break
                if kind == "exit":
                    left = timeout_ms / 1000 - (time.monotonic() - start)
                    try:
                        process.wait(timeout=max(left, 0.001))
                    except subprocess.TimeoutExpired:
                        kind = "timeout"
        except (OSError, ValueError):
            kind = "collection_error"
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()
        if kind == "exit" and process.returncode < 0:
            kind = "signal"
    return {"v": 1, "termination": {"kind": kind, "code": None if process is None else process.returncode},
            "elapsed_ms": int((time.monotonic() - start) * 1000),
            "stdout": base64.b64encode(streams[0]).decode("ascii"),
            "stderr": base64.b64encode(streams[1]).decode("ascii")}


def main(argv):
    if len(argv) != 1:
        raise ProcessError("private runner requires one registered request")
    request = decode(read_private(Path(argv[0])))
    fields = {"v", "argv", "cwd", "env", "timeout_ms", "stream_bytes", "permit_path",
              "request_id", "config_identity"}
    if set(request) != fields or type(request["v"]) is not int or request["v"] != 1:
        raise ProcessError("private process request schema differs")
    args, env = request["argv"], request["env"]
    native_args = args[1:] if type(args) is list else None
    record_accept = (type(native_args) is list and len(native_args) == 4
                     and native_args[0:2] == ["record", "--accept"]
                     and native_args[3] == "--json"
                     and type(native_args[2]) is str
                     and re.fullmatch(r"sha256:[0-9a-f]{64}", native_args[2]) is not None)
    admitted = (native_args in (["gate", "--json"], ["record", "--preview", "--json"])
                or record_accept)
    if (type(args) is not list or not 1 <= len(args) <= 32
            or any(type(arg) is not str or "\0" in arg or len(arg) > 4096 for arg in args)
            or not os.path.isabs(args[0]) or not admitted
            or type(env) is not dict or len(env) > 64
            or any(type(k) is not str or type(v) is not str or "\0" in k + v for k, v in env.items())
            or type(request["cwd"]) is not str or not os.path.isabs(request["cwd"])):
        raise ProcessError("private process command/environment is invalid")
    with writer_lease(request["permit_path"], request["request_id"], request["config_identity"]) as lease:
        result = capture(args, cwd=request["cwd"], env=env, timeout_ms=request["timeout_ms"],
                         stream_bytes=request["stream_bytes"], inherited=(lease,))
    sys.stdout.buffer.write(canonical(result))
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ProcessError, OSError, ValueError, subprocess.SubprocessError) as error:
        print("private runner refused: " + str(error), file=sys.stderr)
        raise SystemExit(125)
