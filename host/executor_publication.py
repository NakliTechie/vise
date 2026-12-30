"""Descriptor-checked bounded artifact staging and whole-root publication."""

from __future__ import annotations

import base64
import os
from pathlib import Path

from host.executor_profile import (
    Artifact,
    ExecutorError,
    artifact_limits,
    canonical,
    decode_bytes,
    fields,
    strict_json,
)
from host.storage import FileBytes, OwnedDirectory


def read_optional(owned: OwnedDirectory, path: str, maximum: int):
    with owned._parent(path) as (fd, name):
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
    return owned.read_file(path, max_bytes=maximum)


def replace_json(owned: OwnedDirectory, path: str, value: object) -> None:
    data = canonical(value)
    previous = read_optional(owned, path, 32 * 1048576)
    if previous is None:
        owned.write_new(path, data, mode=0o600)
    else:
        owned.write_new(path + ".new", data, mode=0o600)
        owned.move_expected(
            path + ".new",
            path,
            expected_source=FileBytes(data, 0o600),
            expected_destination=previous,
        )


def registry(owned: OwnedDirectory) -> dict:
    data = read_optional(owned, "publications.json", 32 * 1048576)
    if data is None:
        return {}
    if data.mode != 0o600:
        raise ExecutorError("publication registry permissions differ")
    value = strict_json(data.data, maximum=32 * 1048576)
    if type(value) is not dict:
        raise ExecutorError("publication registry schema differs")
    return value


def inventories(
    artifacts: tuple[Artifact, ...],
) -> tuple[dict[str, FileBytes], dict[str, int]]:
    files = {
        a.path: FileBytes(a.data, 0o755 if a.executable else 0o644) for a in artifacts
    }
    directories = {"": 0o700}
    for path in files:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            directories["/".join(parts[:depth])] = 0o700
    return files, directories


def observe_tree(
    parent: OwnedDirectory,
    root: str,
    files: dict[str, FileBytes],
    directories: dict[str, int],
    *,
    allow_missing: bool,
    allow_prefix: bool = False,
) -> tuple[dict[str, FileBytes], dict[str, int]]:
    """Native Vise may delete exact declared files before a retry; nothing else."""
    observed_files, observed_dirs = {}, {}
    with parent._parent(root) as (fd, name):
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            if allow_missing:
                return {}, {}
            raise
    pending = [""]
    while pending:
        relative = pending.pop()
        with parent._directory(
            (root + ("/" + relative if relative else "")).split("/"), exact=True
        ) as fd:
            mode = os.fstat(fd).st_mode & 0o777
            if relative not in directories or mode != directories[relative]:
                raise ExecutorError("published artifact directory differs")
            observed_dirs[relative] = mode
            with os.scandir(fd) as entries:
                for entry in entries:
                    path = relative + "/" + entry.name if relative else entry.name
                    if path in directories:
                        pending.append(path)
                    elif path in files:
                        expected = files[path]
                        observed = parent.read_file(
                            root + "/" + path, max_bytes=len(expected.data)
                        )
                        if observed.mode != expected.mode or (
                            not expected.data.startswith(observed.data)
                            if allow_prefix
                            else observed != expected
                        ):
                            raise ExecutorError("published artifact bytes/mode differ")
                        observed_files[path] = observed
                    else:
                        raise ExecutorError("unregistered artifact path")
    if not allow_missing and (observed_files != files or observed_dirs != directories):
        raise ExecutorError("published artifact inventory incomplete")
    return observed_files, observed_dirs


def publication_value(
    parent: Path, root: str, q: str, artifacts: tuple[Artifact, ...]
) -> dict:
    return {
        "parent": str(parent),
        "root": root,
        "invocation_id": q,
        "artifacts": [
            {
                "path": a.path,
                "data": base64.b64encode(a.data).decode(),
                "sha256": a.sha256,
                "executable": a.executable,
            }
            for a in artifacts
        ],
    }


def artifacts_from_registry(value: dict) -> tuple[Artifact, ...]:
    from host.executor_profile import sha

    fields(value, {"parent", "root", "invocation_id", "artifacts"})
    if type(value["artifacts"]) is not list:
        raise ExecutorError("publication artifacts must be a list")
    result = []
    for item in value["artifacts"]:
        fields(item, {"path", "data", "sha256", "executable"})
        data = decode_bytes(item["data"])
        if sha(data) != item["sha256"] or type(item["executable"]) is not bool:
            raise ExecutorError("publication artifact identity differs")
        result.append(Artifact(item["path"], data, item["sha256"], item["executable"]))
    return tuple(result)


def publish(
    docker, probe, artifact_parent: Path, artifacts: tuple[Artifact, ...]
) -> None:
    owned, intent = docker.owned, docker.intent
    values = registry(owned)
    prior = values.get(probe.probe_id)
    stage = probe.artifact_root + ".stage-" + intent["q"]
    backup = probe.artifact_root + ".prior-" + intent["q"]
    new_value = publication_value(
        artifact_parent, probe.artifact_root, intent["q"], artifacts
    )
    intent["publication"] = {
        "stage": stage,
        "backup": backup,
        "prior": prior,
        "new": new_value,
        "retiring": False,
    }
    docker.save("PUBLICATION_REGISTERED")
    files, directories = inventories(artifacts)
    with OwnedDirectory(
        artifact_parent, limits=artifact_limits(docker.profile)
    ) as destination:
        ancestor = probe.artifact_root.rpartition("/")[0]
        if ancestor:
            destination.mkdirs(ancestor)
        # Known sibling stages are disjoint controller paths, not arbitrary data suffixes.
        for path in (stage, backup):
            with destination._parent(path) as (fd, name):
                try:
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise ExecutorError("publication stage already exists")
        prior_files, prior_dirs = {}, {}
        if prior is not None:
            if (
                prior["parent"] != str(artifact_parent)
                or prior["root"] != probe.artifact_root
            ):
                raise ExecutorError("prior artifact publication authority differs")
            expected_files, expected_dirs = inventories(artifacts_from_registry(prior))
            prior_files, prior_dirs = observe_tree(
                destination,
                probe.artifact_root,
                expected_files,
                expected_dirs,
                allow_missing=True,
            )
        else:
            with destination._parent(probe.artifact_root) as (fd, name):
                try:
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise ExecutorError(
                        "artifact root exists without registered ownership"
                    )
        for path in sorted(directories, key=lambda p: (p.count("/"), p)):
            destination.mkdirs(stage + ("/" + path if path else ""))
        for path, content in files.items():
            destination.write_new(stage + "/" + path, content.data, mode=content.mode)
        docker.save("ARTIFACT_STAGE_DURABLE")
        if prior_dirs:
            destination.move_tree_expected(
                probe.artifact_root,
                backup,
                expected_files=prior_files,
                expected_directories=prior_dirs,
            )
        docker.save("PRIOR_ARTIFACT_ROOT_RETIRED")
        destination.move_tree_expected(
            stage,
            probe.artifact_root,
            expected_files=files,
            expected_directories=directories,
        )
        docker.save("ARTIFACT_ROOT_PUBLISHED")
        values[probe.probe_id] = new_value
        replace_json(owned, "publications.json", values)
        for path, content in prior_files.items():
            destination.remove_expected(backup + "/" + path, content)
        for path in sorted(prior_dirs, key=lambda p: (p.count("/"), p), reverse=True):
            destination.remove_empty_directory(backup + ("/" + path if path else ""))


def verify_publication(
    profile, result, invocation_owned: OwnedDirectory, artifact_parent: Path
) -> None:
    probe = next((p for p in profile.probes if p.probe_id == result.probe_id), None)
    if probe is None:
        raise ExecutorError("unknown result probe")
    expected = publication_value(
        artifact_parent, probe.artifact_root, result.invocation_id, result.artifacts
    )
    if registry(invocation_owned).get(probe.probe_id) != expected:
        raise ExecutorError("result is not the current owned artifact generation")
    with OwnedDirectory(
        artifact_parent, limits=artifact_limits(profile)
    ) as destination:
        files, directories = inventories(result.artifacts)
        observe_tree(
            destination, probe.artifact_root, files, directories, allow_missing=False
        )


def reconcile_publication(docker) -> None:
    """Retire only fully preflighted registered pieces; never recover execution success."""
    intent, owned = docker.intent, docker.owned
    publication = fields(
        intent["publication"], {"stage", "backup", "prior", "new", "retiring"}
    )
    if type(publication["retiring"]) is not bool:
        raise ExecutorError("publication retirement marker differs")
    probe = next(
        (p for p in docker.profile.probes if p.probe_id == intent["probe_id"]), None
    )
    if probe is None:
        raise ExecutorError("unknown interrupted publication probe")
    stage, backup = (
        probe.artifact_root + ".stage-" + intent["q"],
        probe.artifact_root + ".prior-" + intent["q"],
    )
    if publication["stage"] != stage or publication["backup"] != backup:
        raise ExecutorError("interrupted publication paths differ")
    parent = Path(intent["artifact_parent"])
    new, prior = publication["new"], publication["prior"]
    new_artifacts = artifacts_from_registry(new)
    if new != publication_value(
        parent, probe.artifact_root, intent["q"], new_artifacts
    ):
        raise ExecutorError("interrupted new publication binding differs")
    from host.bundle import OperatorInventory

    OperatorInventory.build(a.path for a in new_artifacts)
    if (
        not {a.path for a in new_artifacts} <= set(probe.artifacts)
        or sum(len(a.data) for a in new_artifacts) > docker.profile.limits.output_bytes
    ):
        raise ExecutorError("interrupted publication exceeds profile")
    old_inventory = None
    if prior is not None:
        old_artifacts = artifacts_from_registry(prior)
        if prior["parent"] != str(parent) or prior["root"] != probe.artifact_root:
            raise ExecutorError("interrupted prior publication binding differs")
        OperatorInventory.build(a.path for a in old_artifacts)
        if not {a.path for a in old_artifacts} <= set(probe.artifacts):
            raise ExecutorError("prior publication paths differ")
        old_inventory = inventories(old_artifacts)
    values = registry(owned)
    allowed_registry = (prior, new, None) if publication["retiring"] else (prior, new)
    if values.get(probe.probe_id) not in allowed_registry:
        raise ExecutorError("publication registry is neither registered generation")
    new_inventory = inventories(new_artifacts)
    with OwnedDirectory(parent, limits=artifact_limits(docker.profile)) as destination:

        def exists(path):
            # Missing ancestors were not created yet; no resources are inferred.
            parts = path.split("/")
            for depth in range(len(parts)):
                with destination._directory(parts[:depth], exact=True) as fd:
                    try:
                        os.stat(parts[depth], dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        return False
            return True

        observed = {}
        if exists(stage):
            observed[stage] = observe_tree(
                destination,
                stage,
                *new_inventory,
                allow_missing=True,
                allow_prefix=True,
            )
        if exists(backup):
            if old_inventory is None:
                raise ExecutorError("unregistered prior backup exists")
            observed[backup] = observe_tree(
                destination, backup, *old_inventory, allow_missing=True
            )
        if exists(probe.artifact_root):
            candidates = [new_inventory] + (
                [old_inventory] if old_inventory is not None else []
            )
            for expected in candidates:
                try:
                    observed[probe.artifact_root] = observe_tree(
                        destination, probe.artifact_root, *expected, allow_missing=True
                    )
                    break
                except (ExecutorError, RuntimeError, OSError):
                    continue
            else:
                raise ExecutorError(
                    "live artifact root is neither exact registered generation"
                )
        # No removal starts until every existing registered piece has passed.
        publication["retiring"] = True
        docker.save("PUBLICATION_RETIRE_REGISTERED")
        for path, (files, directories) in observed.items():
            for relative, content in files.items():
                destination.remove_expected(path + "/" + relative, content)
            for relative in sorted(
                directories, key=lambda p: (p.count("/"), p), reverse=True
            ):
                destination.remove_empty_directory(
                    path + ("/" + relative if relative else "")
                )
    values.pop(probe.probe_id, None)
    replace_json(owned, "publications.json", values)
