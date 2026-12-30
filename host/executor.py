"""Fixed local Docker bridge: execute, retain, publish, reconcile, inspect.

Trusted callers hold the session lock. Candidate-visible callers receive only
the fixed-probe CLI surface; host paths/profile/ledger are operator authority.
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

from host.bundle import (
    BundleLimits,
    OperatorInventory,
    SourceBundle,
    build_bundle,
    decode_bundle,
)
from host.executor_docker import DockerInvocation, verify_binary
from host.executor_profile import (
    Artifact,
    ExecutionLimits,
    ExecutionResult,
    ExecutorError,
    ExecutorProfile,
    Probe,
    canonical,
    decode_bytes,
    decode_profile,
    decode_result,
    encode_profile,
    encode_result,
    fields,
    framed_json,
    profile_identity,
    sha,
    strict_json,
)
from host.executor_publication import (
    publish,
    read_optional,
    reconcile_publication,
    registry,
    replace_json,
    verify_publication,
)
from host.storage import OwnedDirectory

__all__ = [
    "Artifact",
    "ExecutionLimits",
    "ExecutionResult",
    "ExecutorError",
    "ExecutorProfile",
    "Probe",
    "bridge_identity",
    "decode_profile",
    "encode_profile",
    "execute",
    "load_results",
    "profile_identity",
    "publication_registry",
    "inspect_publications",
    "reconcile",
    "verify_result",
]

STORAGE_LIMITS = BundleLimits(
    max_files=100000,
    max_file_bytes=512 * 1048576,
    max_total_bytes=1024 * 1048576,
    max_path_bytes=8192,
    max_encoded_bytes=512 * 1048576,
)
INTENT_FIELDS = {
    "version",
    "q",
    "sequence",
    "session",
    "profile",
    "bridge",
    "mount_options_digest",
    "source_identity",
    "probe_id",
    "artifact_parent",
    "names",
    "ids",
    "phase",
    "request",
    "image_env",
    "commands",
    "pending",
    "publication",
    "error",
}
PHASES = {
    "REGISTERED",
    "CREATE_REGISTERED",
    "STARTING",
    "PHYSICAL_TERMINAL",
    "PUBLICATION_REGISTERED",
    "ARTIFACT_STAGE_DURABLE",
    "PRIOR_ARTIFACT_ROOT_RETIRED",
    "ARTIFACT_ROOT_PUBLISHED",
    "CLEANED",
    "COMPLETE",
    "FAILED_CLEANED",
    "FAILED_UNCONFIRMED",
    "INTERRUPTED_CLEANED",
    "PUBLICATION_RETIRE_REGISTERED",
}


def bridge_identity(profile: ExecutorProfile) -> str:
    verify_binary(profile)
    root = Path(__file__).resolve().parent
    names = (
        "executor.py",
        "executor_profile.py",
        "executor_docker.py",
        "executor_publication.py",
        "bridge_cli.py",
        "bundle.py",
        "storage.py",
        "supervisor/main.go",
    )
    inventory = {name: sha((root / name).read_bytes()) for name in names}
    return sha(
        canonical(
            {"version": 1, "profile": profile_identity(profile), "files": inventory}
        )
    )


def _snapshot(snapshot: SourceBundle) -> SourceBundle:
    if type(snapshot) is not SourceBundle:
        raise ExecutorError("immutable canonical SourceBundle required")
    rebuilt = decode_bundle(snapshot.encoded)
    if rebuilt != snapshot:
        raise ExecutorError("source bundle fields do not bind encoded snapshot")
    return rebuilt


def _index(owned: OwnedDirectory) -> list[str]:
    raw = read_optional(owned, "index.json", 1048576)
    if raw is None:
        return []
    value = fields(strict_json(raw.data, maximum=1048576), {"version", "invocations"})
    ids = value["invocations"]
    if (
        raw.mode != 0o600
        or type(value["version"]) is not int
        or value["version"] != 1
        or type(ids) is not list
        or len(ids) > 10000
    ):
        raise ExecutorError("invocation index differs")
    if any(
        type(q) is not str or re.fullmatch(r"[0-9a-f]{32}", q) is None for q in ids
    ) or len(set(ids)) != len(ids):
        raise ExecutorError("invocation index identities differ")
    return ids


def _request(profile: ExecutorProfile, probe: Probe) -> str:
    lim = profile.limits
    return (
        canonical(
            {
                "version": 1,
                "argv": probe.argv,
                "wall_ms": lim.wall_ms,
                "stdout_bytes": lim.stdout_bytes,
                "stderr_bytes": lim.stderr_bytes,
                "output_bytes": lim.output_bytes,
                "output_inodes": lim.output_inodes,
                "artifacts": probe.artifacts,
            }
        )
        .decode()
        .rstrip("\n")
    )


def _options_digest(profile: ExecutorProfile, root: Path, q: str) -> str:
    return sha(
        canonical(
            {
                "profile": profile_identity(profile),
                "bridge": bridge_identity(profile),
                "source_mount": str(root / "invocations" / q / "source"),
                "names": {
                    role: "vise-b07-exec-" + q + "-" + role
                    for role in ("candidate", "holder", "volume")
                },
            }
        )
    )


def _load_intent(
    profile: ExecutorProfile, owned: OwnedDirectory, root: Path, q: str, sequence: int
) -> dict:
    raw = owned.read_file("invocations/" + q + "/intent.json", max_bytes=32 * 1048576)
    value = fields(strict_json(raw.data, maximum=32 * 1048576), INTENT_FIELDS)
    expected_names = {
        role: "vise-b07-exec-" + q + "-" + role
        for role in ("candidate", "holder", "volume")
    }
    probe = next((p for p in profile.probes if p.probe_id == value["probe_id"]), None)
    if (
        raw.mode != 0o600
        or type(value["version"]) is not int
        or value["version"] != 1
        or value["q"] != q
        or type(value["sequence"]) is not int
        or value["sequence"] != sequence
        or value["session"] != sha(str(root).encode())
        or value["profile"] != profile_identity(profile)
        or value["bridge"] != bridge_identity(profile)
        or value["mount_options_digest"] != _options_digest(profile, root, q)
        or value["names"] != expected_names
        or value["phase"] not in PHASES
        or probe is None
        or value["request"] != _request(profile, probe)
        or type(value["commands"]) is not int
        or not 0 <= value["commands"] <= 10000
        or type(value["ids"]) is not dict
        or not set(value["ids"]) <= set(expected_names)
    ):
        raise ExecutorError("registered invocation ownership/schema differs")
    for role, identity in value["ids"].items():
        if role == "volume":
            valid = identity == expected_names[role]
        else:
            valid = (
                type(identity) is str
                and re.fullmatch(r"[0-9a-f]{64}", identity) is not None
            )
        if not valid:
            raise ExecutorError("registered resource ID differs")
    return value


def _reconcile_locked(
    profile: ExecutorProfile, root: Path, owned: OwnedDirectory
) -> None:
    for sequence, q in enumerate(_index(owned)):
        intent = _load_intent(profile, owned, root, q, sequence)
        if intent["phase"] in ("COMPLETE", "INTERRUPTED_CLEANED") or (
            intent["phase"] == "FAILED_CLEANED" and intent["publication"] is None
        ):
            continue
        docker = DockerInvocation(profile, root, owned, intent)
        docker.cleanup()
        if intent["publication"] is not None:
            reconcile_publication(docker)
        path = "invocations/" + q + "/result.json"
        if read_optional(owned, path, 32 * 1048576) is None:
            result = ExecutionResult(
                q,
                intent["probe_id"],
                profile_identity(profile),
                intent["source_identity"],
                b"",
                b"",
                None,
                "failure",
                "interrupted capture; resources retired without candidate retry",
                (),
                (),
            )
            owned.write_new(path, encode_result(result), mode=0o600)
        docker.save("INTERRUPTED_CLEANED")


def reconcile(profile: ExecutorProfile, invocation_root: Path) -> None:
    encode_profile(profile)
    verify_binary(profile)
    root = Path(invocation_root).resolve()
    with (
        OwnedDirectory(root, limits=STORAGE_LIMITS) as owned,
        owned.exclusive_lock("executor.lock"),
    ):
        _reconcile_locked(profile, root, owned)


def _materialize(owned: OwnedDirectory, relative: str, snapshot: SourceBundle) -> None:
    owned.mkdirs(relative)
    directories = {relative}
    for entry in snapshot.entries:
        parts = entry.path.split("/")
        for depth in range(1, len(parts)):
            directories.add(relative + "/" + "/".join(parts[:depth]))
    for directory in sorted(directories, key=lambda p: (p.count("/"), p)):
        owned.mkdirs(directory)
    for entry in snapshot.entries:
        owned.write_new(
            relative + "/" + entry.path,
            entry.data,
            mode=0o755 if entry.executable else 0o644,
        )
    for directory in directories:
        with owned._directory(directory.split("/")) as fd:
            os.fchmod(fd, 0o755)
            os.fsync(fd)


def _source_unchanged(
    owned: OwnedDirectory, relative: str, snapshot: SourceBundle
) -> None:
    from host.executor_publication import observe_tree
    from host.storage import FileBytes

    files = {
        entry.path: FileBytes(entry.data, 0o755 if entry.executable else 0o644)
        for entry in snapshot.entries
    }
    directories = {"": 0o755}
    for path in files:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            directories["/".join(parts[:depth])] = 0o755
    observe_tree(owned, relative, files, directories, allow_missing=False)


def _parse_frame(
    profile: ExecutorProfile, code: int, stdout: bytes, stderr: bytes
) -> tuple[bytes, bytes, int | None, str, str]:
    if stderr:
        raise ExecutorError("Docker/supervisor stderr outside candidate framing")
    try:
        value = fields(
            framed_json(stdout),
            {"version", "reason", "child_exit", "stdout", "stderr", "elapsed_ns"},
        )
    except (ValueError, UnicodeError) as error:
        raise ExecutorError("missing or malformed supervisor frame") from error
    if (
        type(value["version"]) is not int
        or value["version"] != 1
        or type(value["elapsed_ns"]) is not int
        or value["elapsed_ns"] < 0
    ):
        raise ExecutorError("supervisor frame types differ")
    child = value["child_exit"]
    if child is not None and (type(child) is not int or not -1 <= child <= 255):
        raise ExecutorError("supervisor child status differs")
    first, second = decode_bytes(value["stdout"]), decode_bytes(value["stderr"])
    if (
        len(first) > profile.limits.stdout_bytes
        or len(second) > profile.limits.stderr_bytes
    ):
        raise ExecutorError("candidate capture exceeds profile")
    mapping = {
        "exited": (0, "ok"),
        "deadline": (124, "timeout"),
        "stream-limit": (126, "output-limit"),
        "launch": (125, "failure"),
        "pipe-error": (125, "failure"),
    }
    expected = mapping.get(value["reason"])
    if (
        expected is None
        or expected[0] != code
        or (value["reason"] == "exited" and child is None)
    ):
        raise ExecutorError("supervisor termination framing mismatch")
    return first, second, child, expected[1], value["reason"]


def _export(
    profile: ExecutorProfile, probe: Probe, docker: DockerInvocation
) -> tuple[Artifact, ...]:
    holder = docker.lookup("holder")
    docker.verify_container("holder", holder)
    if not holder["State"]["Running"] or holder["RestartCount"] != 0:
        raise ExecutorError("retained output generation was lost")
    _, stdout, stderr = docker.call(
        [
            "container",
            "exec",
            docker.intent["ids"]["holder"],
            "/supervisor",
            "export",
            docker.intent["request"],
        ]
    )
    if stderr:
        raise ExecutorError("artifact export diagnostics differ")
    value = fields(framed_json(stdout), {"version", "artifacts"})
    if (
        type(value["version"]) is not int
        or value["version"] != 1
        or type(value["artifacts"]) is not list
        or len(value["artifacts"]) > profile.limits.output_inodes
    ):
        raise ExecutorError("artifact export schema differs")
    artifacts = []
    for item in value["artifacts"]:
        fields(item, {"path", "data", "executable"})
        if item["path"] not in probe.artifacts or type(item["executable"]) is not bool:
            raise ExecutorError("undeclared exported artifact")
        data = decode_bytes(item["data"])
        artifacts.append(Artifact(item["path"], data, sha(data), item["executable"]))
    OperatorInventory.build([a.path for a in artifacts])
    if sum(len(a.data) for a in artifacts) > profile.limits.output_bytes:
        raise ExecutorError("artifact export exceeds finite byte bound")
    return tuple(sorted(artifacts, key=lambda item: item.path))


def execute(
    profile: ExecutorProfile,
    source_snapshot: SourceBundle,
    probe_id: str,
    invocation_root: Path,
    artifact_parent: Path,
) -> ExecutionResult:
    encode_profile(profile)
    verify_binary(profile)
    snapshot = _snapshot(source_snapshot)
    probe = next((p for p in profile.probes if p.probe_id == probe_id), None)
    if probe is None:
        raise ExecutorError("unknown operator-declared probe")
    # Reject artifact roots that overlap any mounted source path.
    build_bundle(
        snapshot.entries,
        operator=OperatorInventory.build(p.artifact_root for p in profile.probes),
    )
    root, parent = Path(invocation_root).resolve(), Path(artifact_parent).resolve()
    if (
        "," in str(root)
        or "," in str(parent)
        or root == parent
        or root.is_relative_to(parent)
        or parent.is_relative_to(root)
    ):
        raise ExecutorError("private invocation and publication roots must be disjoint")
    with OwnedDirectory(parent):
        pass
    with (
        OwnedDirectory(root, limits=STORAGE_LIMITS) as owned,
        owned.exclusive_lock("executor.lock"),
    ):
        _reconcile_locked(profile, root, owned)
        sequence = _index(owned)
        q = uuid.uuid4().hex
        replace_json(owned, "index.json", {"version": 1, "invocations": sequence + [q]})
        relative = "invocations/" + q
        owned.mkdirs(relative + "/docker-config")
        intent = {
            "version": 1,
            "q": q,
            "sequence": len(sequence),
            "session": sha(str(root).encode()),
            "profile": profile_identity(profile),
            "bridge": bridge_identity(profile),
            "source_identity": snapshot.identity,
            "probe_id": probe_id,
            "mount_options_digest": _options_digest(profile, root, q),
            "artifact_parent": str(parent),
            "names": {
                role: "vise-b07-exec-" + q + "-" + role
                for role in ("candidate", "holder", "volume")
            },
            "ids": {},
            "phase": "REGISTERED",
            "request": _request(profile, probe),
            "image_env": None,
            "commands": 0,
            "pending": None,
            "publication": None,
            "error": None,
        }
        docker = DockerInvocation(profile, root, owned, intent)
        docker.save()
        raw_out, raw_err, child, status, reason, artifacts = (
            b"",
            b"",
            None,
            "failure",
            "unstarted",
            (),
        )
        try:
            owned.write_new(relative + "/source.json", snapshot.encoded, mode=0o600)
            _materialize(owned, relative + "/source", snapshot)
            docker.create()
            docker.call(["container", "start", intent["ids"]["holder"]])
            holder = docker.lookup("holder")
            docker.verify_container("holder", holder)
            if not holder["State"]["Running"]:
                raise ExecutorError("output holder did not start")
            docker.save("STARTING")
            code, stdout, stderr = docker.call(
                ["container", "start", "--attach", intent["ids"]["candidate"]],
                allowed=(0, 124, 125, 126),
                timeout=profile.limits.wall_ms / 1000 + 8,
            )
            candidate = docker.lookup("candidate")
            docker.verify_container("candidate", candidate)
            state = candidate["State"]
            if (
                state["Status"] != "exited"
                or state["Running"]
                or state["Paused"]
                or state["Restarting"]
                or state["Pid"] != 0
                or state["ExitCode"] != code
                or state["OOMKilled"]
            ):
                raise ExecutorError("physical candidate terminal state differs")
            docker.save("PHYSICAL_TERMINAL")
            raw_out, raw_err, child, status, reason = _parse_frame(
                profile, code, stdout, stderr
            )
            artifacts = _export(profile, probe, docker)
            _source_unchanged(owned, relative + "/source", snapshot)
            publish(docker, probe, parent, artifacts)
            docker.cleanup()
        except Exception as error:
            status, reason = "failure", str(error)[:2048]
            intent["error"] = reason
            docker.save("FAILED_UNCONFIRMED")
            try:
                docker.cleanup()
                docker.save("FAILED_CLEANED")
            except Exception as cleanup_error:
                intent["error"] += "; cleanup unconfirmed: " + str(cleanup_error)[:2048]
                docker.save("FAILED_UNCONFIRMED")
        result = ExecutionResult(
            q,
            probe_id,
            profile_identity(profile),
            snapshot.identity,
            raw_out,
            raw_err,
            child,
            status,
            reason,
            artifacts,
            tuple(sorted(set(probe.artifacts) - {a.path for a in artifacts})),
        )
        owned.write_new(relative + "/result.json", encode_result(result), mode=0o600)
        if status != "failure":
            docker.save("COMPLETE")
        return result


def load_results(
    profile: ExecutorProfile, invocation_root: Path
) -> tuple[ExecutionResult, ...]:
    encode_profile(profile)
    root = Path(invocation_root).resolve()
    values = []
    with OwnedDirectory(root, limits=STORAGE_LIMITS) as owned:
        for sequence, q in enumerate(_index(owned)):
            intent = _load_intent(profile, owned, root, q, sequence)
            raw = owned.read_file(
                "invocations/" + q + "/result.json", max_bytes=32 * 1048576
            )
            result = decode_result(raw.data)
            if (
                raw.mode != 0o600
                or result.invocation_id != q
                or result.profile_identity != profile_identity(profile)
                or result.source_identity != intent["source_identity"]
                or result.probe_id != intent["probe_id"]
            ):
                raise ExecutorError("retained result address/identity differs")
            values.append(result)
    return tuple(values)


def publication_registry(profile: ExecutorProfile, invocation_root: Path) -> dict:
    encode_profile(profile)
    with OwnedDirectory(
        Path(invocation_root).resolve(), limits=STORAGE_LIMITS
    ) as owned:
        return registry(owned)


def inspect_publications(
    profile: ExecutorProfile,
    invocation_root: Path,
    artifact_parent: Path,
    *,
    allow_missing: bool = True,
) -> dict:
    from host.executor_profile import artifact_limits
    from host.executor_publication import (
        artifacts_from_registry,
        inventories,
        observe_tree,
    )

    encode_profile(profile)
    if type(allow_missing) is not bool:
        raise ExecutorError("publication missing-file policy must be exact bool")
    root, parent = Path(invocation_root).resolve(), Path(artifact_parent).resolve()
    observed = {}
    with (
        OwnedDirectory(root, limits=STORAGE_LIMITS) as owned,
        OwnedDirectory(parent, limits=artifact_limits(profile)) as destination,
    ):
        values = registry(owned)
        ids = _index(owned)
        for probe_id, value in values.items():
            probe = next((p for p in profile.probes if p.probe_id == probe_id), None)
            fields(value, {"parent", "root", "invocation_id", "artifacts"})
            q = value["invocation_id"]
            if (
                probe is None
                or value["parent"] != str(parent)
                or value["root"] != probe.artifact_root
                or q not in ids
            ):
                raise ExecutorError("publication authority differs")
            intent = _load_intent(profile, owned, root, q, ids.index(q))
            if (
                intent["probe_id"] != probe_id
                or intent["publication"] is None
                or intent["publication"]["new"] != value
            ):
                raise ExecutorError(
                    "publication is not registered by its exact invocation"
                )
            artifacts = artifacts_from_registry(value)
            OperatorInventory.build(a.path for a in artifacts)
            if (
                not {a.path for a in artifacts} <= set(probe.artifacts)
                or sum(len(a.data) for a in artifacts) > profile.limits.output_bytes
            ):
                raise ExecutorError("publication content exceeds profile")
            files, directories = inventories(artifacts)
            files, directories = observe_tree(
                destination,
                probe.artifact_root,
                files,
                directories,
                allow_missing=allow_missing,
            )
            observed[probe_id] = {
                "root": probe.artifact_root,
                "invocation_id": q,
                "files": files,
                "directories": directories,
            }
    return observed


def verify_result(
    profile: ExecutorProfile,
    source_snapshot: SourceBundle,
    result: ExecutionResult,
    invocation_root: Path,
    artifact_parent: Path,
) -> None:
    verify_binary(profile)
    snapshot = _snapshot(source_snapshot)
    if (
        result.infrastructure_status != "ok"
        or result.source_identity != snapshot.identity
        or result.profile_identity != profile_identity(profile)
    ):
        raise ExecutorError("result is not current successful infrastructure evidence")
    if result not in load_results(profile, invocation_root):
        raise ExecutorError("result is not exact retained controller evidence")
    with OwnedDirectory(
        Path(invocation_root).resolve(), limits=STORAGE_LIMITS
    ) as owned:
        _source_unchanged(
            owned, "invocations/" + result.invocation_id + "/source", snapshot
        )
        verify_publication(profile, result, owned, Path(artifact_parent).resolve())
