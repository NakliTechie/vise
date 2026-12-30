"""Read-only current host/daemon/image identity for the named local profile."""

from __future__ import annotations

import base64
import hashlib
import os
import platform
from pathlib import Path

from conformance.consumer import decode_json
from host.executor_docker import DOCKER
from host.runtime_process import capture


def observe_host(profile, *, private_home, cwd):
    binary = Path(DOCKER).resolve(strict=True)
    info = binary.stat()
    if not binary.is_file() or not os.access(binary, os.X_OK) or info.st_size > 128 * 1024 * 1024:
        raise RuntimeError("Docker client identity unavailable")
    client_hash = "sha256:" + hashlib.sha256(binary.read_bytes()).hexdigest()
    # The already isolated empty Git home supplies no Docker credentials or
    # context. Endpoint and commands come only from trusted construction.
    prefix = [str(binary), "--config", str(private_home), "--host", profile.endpoint]
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(private_home), "LC_ALL": "C", "LANG": "C"}

    def query(arguments):
        result = capture(prefix + arguments, cwd=cwd, env=env, timeout_ms=20_000, stream_bytes=1024 * 1024)
        if result["termination"] != {"kind": "exit", "code": 0}:
            raise RuntimeError("current Docker authority is unavailable")
        return decode_json(base64.b64decode(result["stdout"], validate=True), "Docker identity")

    daemon = query(["info", "--format", "{{json .}}"])
    image = query(["image", "inspect", "--format", "{{json .}}", profile.image_id])
    keys = ("ID", "ServerVersion", "KernelVersion", "OperatingSystem", "OSType", "Architecture")
    if any(type(daemon.get(key)) is not str or not daemon[key] for key in keys):
        raise RuntimeError("Docker daemon identity fields are missing")
    if (daemon["OSType"] != "linux" or daemon["Architecture"] not in ("aarch64", "arm64")
            or image.get("Id") != profile.image_id or image.get("Os") != "linux"
            or image.get("Architecture") != "arm64"):
        raise RuntimeError("host/image is outside the first Linux-arm64 executor profile")
    return {"host": {"system": platform.system(), "release": platform.release(),
                     "version": platform.version(), "machine": platform.machine()},
            "docker_client": str(binary), "docker_client_sha256": client_hash,
            "daemon": {key: daemon[key] for key in keys},
            "image": {"id": image["Id"], "os": image["Os"], "architecture": image["Architecture"]}}
