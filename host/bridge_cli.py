"""Operator-fixed probe wrapper; config/permit are never candidate inputs."""

from __future__ import annotations

import argparse
import fcntl
import os
import re
import stat
import sys
from pathlib import Path

if __package__ in (None, ""):
    # Native Vise scrubs PYTHONPATH. Anchor imports to this pinned wrapper.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from host.bundle import decode_bundle
from host.executor import bridge_identity, decode_profile, execute
from host.executor_profile import ExecutorError, canonical, fields, sha, strict_json

CONFIG_FIELDS = {
    "version",
    "profile",
    "source_envelope_path",
    "source_identity",
    "invocation_root",
    "artifact_parent",
    "permit_path",
    "request_id",
}


def read_private(path: str, maximum: int) -> bytes:
    if type(path) is not str or not Path(path).is_absolute():
        raise ExecutorError("private absolute operator path required")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        return read_fd(fd, path, maximum)
    finally:
        os.close(fd)


def read_fd(fd: int, path: str, maximum: int) -> bytes:
    before = os.fstat(fd)
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_uid != os.geteuid()
        or stat.S_IMODE(before.st_mode) != 0o600
        or before.st_size > maximum
    ):
        raise ExecutorError("private operator file metadata differs")
    data = bytearray()
    while len(data) <= maximum:
        part = os.read(fd, min(65536, maximum + 1 - len(data)))
        if not part:
            break
        data.extend(part)
    if (
        len(data) > maximum
        or os.fstat(fd) != before
        or os.stat(path, follow_symlinks=False) != before
    ):
        raise ExecutorError("private operator file changed")
    return bytes(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--probe")
    selection.add_argument("--fingerprint", action="store_true")
    args = parser.parse_args(argv)
    permit_fd = None
    try:
        encoded = read_private(args.config, 2 * 1048576)
        config = fields(strict_json(encoded, maximum=2 * 1048576), CONFIG_FIELDS)
        if type(config["version"]) is not int or config["version"] != 1:
            raise ExecutorError("unknown wrapper config version")
        profile = decode_profile(canonical(config["profile"]))
        if args.fingerprint:
            print(bridge_identity(profile))
            return 0
        request_id = config["request_id"]
        if (
            type(request_id) is not str
            or re.fullmatch(r"[0-9a-f]{32}", request_id) is None
        ):
            raise ExecutorError("invalid private request identity")
        path = config["permit_path"]
        if type(path) is not str or not Path(path).is_absolute():
            raise ExecutorError("absolute private permit path required")
        permit_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        fcntl.flock(permit_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        permit = fields(
            strict_json(read_fd(permit_fd, path, 4096), maximum=4096),
            {"v", "request_id", "active", "config_identity"},
        )
        if (
            type(permit["v"]) is not int
            or permit["v"] != 1
            or permit["active"] is not True
            or permit["request_id"] != request_id
            or permit["config_identity"] != sha(encoded)
        ):
            raise ExecutorError("private invocation admission is closed or mismatched")
        source = decode_bundle(
            read_private(config["source_envelope_path"], 384 * 1048576)
        )
        if source.identity != config["source_identity"]:
            raise ExecutorError("frozen source identity differs")
        result = execute(
            profile,
            source,
            args.probe,
            Path(config["invocation_root"]),
            Path(config["artifact_parent"]),
        )
        # No candidate output before whole-root publication and owned cleanup.
        if result.infrastructure_status != "ok":
            print(
                "bridge infrastructure refusal: " + result.termination_reason,
                file=sys.stderr,
            )
            return 125
        sys.stdout.buffer.write(result.stdout)
        sys.stdout.buffer.flush()
        sys.stderr.buffer.write(result.stderr)
        sys.stderr.buffer.flush()
        return (
            result.child_exit
            if result.child_exit is not None and result.child_exit >= 0
            else 125
        )
    except Exception as error:
        print("bridge infrastructure refusal: " + str(error)[:2048], file=sys.stderr)
        return 125
    finally:
        if permit_fd is not None:
            os.close(permit_fd)


if __name__ == "__main__":
    raise SystemExit(main())
