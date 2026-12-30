"""Versioned operator-only local executor policy and retained result values."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from host.bundle import BundleLimits, OperatorInventory


class ExecutorError(RuntimeError):
    """Infrastructure or retained authority cannot be established."""


def canonical(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    ).encode()


def strict_json(data: bytes, *, maximum: int = 16 * 1024 * 1024) -> object:
    if type(data) is not bytes or len(data) > maximum:
        raise ExecutorError("JSON bytes exceed bound")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ExecutorError("duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(data, object_pairs_hook=pairs)
        if canonical(value) != data:
            raise ExecutorError("noncanonical JSON")
        return value
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ExecutorError("invalid JSON") from error


def framed_json(data: bytes, *, maximum: int = 32 * 1048576) -> object:
    """One bounded JSON value, duplicate keys forbidden; producer encoding may differ."""
    if type(data) is not bytes or len(data) > maximum:
        raise ExecutorError("JSON frame exceeds bound")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ExecutorError("duplicate JSON frame field")
            result[key] = value
        return result

    try:
        return json.loads(data, object_pairs_hook=pairs)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ExecutorError("invalid JSON frame") from error


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def fields(value: object, names: set[str]) -> dict:
    if type(value) is not dict or set(value) != names:
        raise ExecutorError("closed schema fields differ")
    return value


@dataclass(frozen=True)
class ExecutionLimits:
    wall_ms: int = 2000
    stdout_bytes: int = 4096
    stderr_bytes: int = 4096
    output_bytes: int = 1048576
    output_inodes: int = 64
    memory_bytes: int = 67108864
    pids: int = 32
    nano_cpus: int = 250000000
    tmp_bytes: int = 1048576


@dataclass(frozen=True)
class Probe:
    probe_id: str
    argv: tuple[str, ...]
    artifact_root: str
    artifacts: tuple[str, ...]


@dataclass(frozen=True)
class ExecutorProfile:
    version: int
    endpoint: str
    image_id: str
    supervisor_path: str
    supervisor_sha256: str
    limits: ExecutionLimits
    probes: tuple[Probe, ...]


def validate_profile(profile: ExecutorProfile) -> None:
    if (
        type(profile) is not ExecutorProfile
        or type(profile.version) is not int
        or profile.version != 1
    ):
        raise ExecutorError("unsupported executor profile")
    if (
        type(profile.endpoint) is not str
        or not profile.endpoint.startswith("unix:///")
        or "," in profile.endpoint
    ):
        raise ExecutorError("explicit local Unix endpoint required")
    for value in (profile.image_id, profile.supervisor_sha256):
        if (
            type(value) is not str
            or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None
        ):
            raise ExecutorError("pinned SHA256 identity required")
    if (
        type(profile.supervisor_path) is not str
        or not Path(profile.supervisor_path).is_absolute()
        or "," in profile.supervisor_path
    ):
        raise ExecutorError("absolute operator binary path required")
    if type(profile.limits) is not ExecutionLimits:
        raise ExecutorError("invalid limits type")
    caps = {
        "wall_ms": 30000,
        "stdout_bytes": 1048576,
        "stderr_bytes": 1048576,
        "output_bytes": 16 * 1048576,
        "output_inodes": 1024,
        "memory_bytes": 512 * 1048576,
        "pids": 128,
        "nano_cpus": 1000000000,
        "tmp_bytes": 16 * 1048576,
    }
    for name, value in asdict(profile.limits).items():
        if type(value) is not int or not 0 < value <= caps[name]:
            raise ExecutorError("finite first-profile resource bound violated")
    if profile.limits.memory_bytes < 32 * 1048576 or profile.limits.pids < 16:
        raise ExecutorError("supervisor needs minimum process/memory allowance")
    if type(profile.probes) is not tuple or not 1 <= len(profile.probes) <= 128:
        raise ExecutorError("invalid probe inventory")
    ids = set()
    roots = []
    for probe in profile.probes:
        if (
            type(probe) is not Probe
            or type(probe.probe_id) is not str
            or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", probe.probe_id) is None
        ):
            raise ExecutorError("invalid fixed probe ID")
        if probe.probe_id in ids:
            raise ExecutorError("duplicate probe ID")
        ids.add(probe.probe_id)
        if type(probe.argv) is not tuple or not 1 <= len(probe.argv) <= 32:
            raise ExecutorError("fixed argv required")
        if any(
            type(arg) is not str or "\x00" in arg or len(arg.encode()) > 65536
            for arg in probe.argv
        ):
            raise ExecutorError("invalid command argument")
        if not probe.argv[0].startswith("/"):
            raise ExecutorError("fixed executable must be absolute")
        if (
            type(probe.artifacts) is not tuple
            or len(probe.artifacts) > profile.limits.output_inodes
        ):
            raise ExecutorError("artifact inventory exceeds limit")
        OperatorInventory.build(probe.artifacts)
        OperatorInventory.build((probe.artifact_root,))
        if any(
            part.casefold() in (".git", ".vise", ".vise-host")
            for part in probe.artifact_root.split("/")
        ):
            raise ExecutorError("artifact root uses protected namespace")
        roots.append(probe.artifact_root)
    OperatorInventory.build(roots)


def encode_profile(profile: ExecutorProfile) -> bytes:
    validate_profile(profile)
    return canonical(asdict(profile))


def decode_profile(data: bytes) -> ExecutorProfile:
    value = fields(
        strict_json(data, maximum=1048576), set(ExecutorProfile.__dataclass_fields__)
    )
    limits = fields(value["limits"], set(ExecutionLimits.__dataclass_fields__))
    if type(value["probes"]) is not list:
        raise ExecutorError("invalid profile probes")
    probes = []
    for item in value["probes"]:
        item = fields(item, set(Probe.__dataclass_fields__))
        if type(item["argv"]) is not list or type(item["artifacts"]) is not list:
            raise ExecutorError("invalid probe sequences")
        probes.append(
            Probe(
                item["probe_id"],
                tuple(item["argv"]),
                item["artifact_root"],
                tuple(item["artifacts"]),
            )
        )
    profile = ExecutorProfile(
        value["version"],
        value["endpoint"],
        value["image_id"],
        value["supervisor_path"],
        value["supervisor_sha256"],
        ExecutionLimits(**limits),
        tuple(probes),
    )
    if encode_profile(profile) != data:
        raise ExecutorError("profile encoding differs")
    return profile


def profile_identity(profile: ExecutorProfile) -> str:
    return sha(encode_profile(profile))


@dataclass(frozen=True)
class Artifact:
    path: str
    data: bytes
    sha256: str
    executable: bool = False


@dataclass(frozen=True)
class ExecutionResult:
    invocation_id: str
    probe_id: str
    profile_identity: str
    source_identity: str
    stdout: bytes
    stderr: bytes
    child_exit: int | None
    infrastructure_status: str
    termination_reason: str
    artifacts: tuple[Artifact, ...]
    missing: tuple[str, ...]


def encode_result(result: ExecutionResult) -> bytes:
    value = asdict(result)
    for name in ("stdout", "stderr"):
        value[name] = base64.b64encode(value[name]).decode()
    for artifact in value["artifacts"]:
        artifact["data"] = base64.b64encode(artifact["data"]).decode()
    return canonical(value)


def decode_result(data: bytes) -> ExecutionResult:
    value = fields(
        strict_json(data, maximum=32 * 1048576),
        set(ExecutionResult.__dataclass_fields__),
    )
    for name in ("stdout", "stderr"):
        value[name] = decode_bytes(value[name])
    if type(value["artifacts"]) is not list or type(value["missing"]) is not list:
        raise ExecutorError("invalid retained artifact sequences")
    artifacts = []
    for item in value["artifacts"]:
        fields(item, set(Artifact.__dataclass_fields__))
        content = decode_bytes(item["data"])
        if sha(content) != item["sha256"] or type(item["executable"]) is not bool:
            raise ExecutorError("retained artifact identity differs")
        artifacts.append(
            Artifact(item["path"], content, item["sha256"], item["executable"])
        )
    value["artifacts"] = tuple(artifacts)
    value["missing"] = tuple(value["missing"])
    if type(value["invocation_id"]) is not str or not re.fullmatch(
        r"[0-9a-f]{32}", value["invocation_id"]
    ):
        raise ExecutorError("invalid retained invocation ID")
    for name in ("profile_identity", "source_identity"):
        if type(value[name]) is not str or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", value[name]
        ):
            raise ExecutorError("invalid retained identity")
    if type(value["probe_id"]) is not str or not re.fullmatch(
        r"[A-Za-z0-9_-]{1,64}", value["probe_id"]
    ):
        raise ExecutorError("invalid retained probe ID")
    if value["child_exit"] is not None and (
        type(value["child_exit"]) is not int or not -1 <= value["child_exit"] <= 255
    ):
        raise ExecutorError("invalid retained child exit")
    if (
        value["infrastructure_status"]
        not in ("ok", "timeout", "output-limit", "failure")
        or type(value["termination_reason"]) is not str
    ):
        raise ExecutorError("invalid retained infrastructure status")
    OperatorInventory.build([a.path for a in artifacts] + list(value["missing"]))
    result = ExecutionResult(**value)
    if encode_result(result) != data:
        raise ExecutorError("retained result is not canonical")
    return result


def decode_bytes(value: object) -> bytes:
    if type(value) is not str:
        raise ExecutorError("encoded byte value must be text")
    try:
        data = base64.b64decode(value, validate=True)
    except ValueError as error:
        raise ExecutorError("invalid encoded bytes") from error
    if base64.b64encode(data).decode() != value:
        raise ExecutorError("noncanonical encoded bytes")
    return data


def artifact_limits(profile: ExecutorProfile) -> BundleLimits:
    return BundleLimits(
        max_files=profile.limits.output_inodes,
        max_file_bytes=profile.limits.output_bytes,
        max_total_bytes=profile.limits.output_bytes,
        max_path_bytes=8192,
        max_encoded_bytes=32 * 1048576,
    )
