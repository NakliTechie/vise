"""Connected trusted freeze/evaluate/deliver controller.

Construction is operator-only. Candidate operations accept bundle bytes or opaque
identities, not host paths, commands, receipts, policy or delivery destinations.
The fixed bridge and native inspector are separate pinned trusted components.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import sys
import uuid
from dataclasses import asdict
from pathlib import Path

from conformance.consumer import decode_json, interpret, progress as interpret_progress
from host import session as s
from host.bundle import BundleLimits, SourceEntry, build_bundle, decode_bundle
from host.git_identity import verify_active_assembly
from host.operator import validate_candidate
from host.runtime_process import canonical, capture, close_admission, decode
from host.runtime_inventory import observe_host
from host.storage import FileBytes, OwnedDirectory


class HostError(RuntimeError):
    """A host operation lacks validated current authority; no delivery follows."""


_ID = re.compile(r"[0-9a-f]{32}\Z")
_HASH = re.compile(r"sha256:[0-9a-f]{64}\Z")
_LIMITS = BundleLimits(max_file_bytes=384 * 1024 * 1024)
_ROOT_STAGES = {name + ".new" for name in ("bridge.json", "publication.json", "latest.json", "pending.json")}

# Internal helpers historically use RuntimeError; keep their failures in the
# public host error family without shadowing a class's own base declaration.
RuntimeError = HostError


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _binary(path):
    path = Path(path).resolve(strict=True)
    info = path.stat()
    if not path.is_file() or not os.access(path, os.X_OK) or info.st_size > 128 * 1024 * 1024:
        raise RuntimeError("trusted executable is unavailable or exceeds bound")
    return str(path), digest(path.read_bytes())


def _un64(value):
    if type(value) is not str:
        raise RuntimeError("private stream is not base64 text")
    raw = base64.b64decode(value, validate=True)
    if base64.b64encode(raw).decode("ascii") != value:
        raise RuntimeError("private stream encoding differs")
    return raw


def _atomic(owned, path, data):
    paths = {entry.path for entry in owned.walk()}
    previous = owned.read_file(path, max_bytes=_LIMITS.max_file_bytes) if path in paths else None
    stage = path + ".new"
    if stage in paths:
        partial = owned.read_file(stage, max_bytes=len(data))
        if partial.mode != 0o600 or not data.startswith(partial.data):
            raise HostError("atomic publication stage differs from registered target")
        if partial.data != data:
            owned.remove_expected(stage, partial)
            owned.write_new(stage, data, mode=0o600)
    else:
        owned.write_new(stage, data, mode=0o600)
    owned.move_expected(path + ".new", path, expected_source=FileBytes(data, 0o600),
                        expected_destination=previous)


def _code_identity():
    root = Path(__file__).resolve().parent
    files = [*root.glob("*.py"), root.parent / "conformance/consumer.py"]
    return digest(canonical({str(path.relative_to(root.parent)): digest(path.read_bytes())
                             for path in sorted(files)}))


def _directories(files):
    return {"": 0o700, **{ "/".join(path.split("/")[:i]): 0o700
            for path in files for i in range(1, len(path.split("/")))}}


def _complete_tree(owned, root, files):
    """Finish only an exactly registered immutable tree; reject unknown bytes.

    A short write is recoverable only when it is an exact prefix of the
    registered bytes. This helper never adopts observed bytes as authority.
    """
    directories = _directories(files)
    seen = {}
    for entry in owned.walk():
        if entry.path == root or entry.path.startswith(root + "/"):
            relative = entry.path[len(root):].lstrip("/")
            seen[relative] = entry
            if entry.directory:
                if relative not in directories or entry.mode != directories[relative]:
                    raise HostError("registered tree contains an unknown directory or mode")
            elif relative not in files:
                raise HostError("registered tree contains an unknown file")
            else:
                expected = files[relative]
                observed = owned.read_file(entry.path, max_bytes=len(expected.data))
                if observed.mode != expected.mode or not expected.data.startswith(observed.data):
                    raise HostError("registered tree content differs")
    for relative in sorted(directories, key=lambda path: (path.count("/"), path)):
        owned.mkdirs(root + ("/" + relative if relative else ""))
    for relative, expected in files.items():
        path = root + "/" + relative
        if relative in seen:
            observed = owned.read_file(path, max_bytes=len(expected.data))
            if observed == expected:
                continue
            owned.remove_expected(path, observed)
        owned.write_new(path, expected.data, mode=expected.mode)
    return directories


def _complete_file(owned, path, data):
    """Complete bytes already authorized by a durable containing intent."""
    if path in {entry.path for entry in owned.walk()}:
        current = owned.read_file(path, max_bytes=len(data))
        if current == FileBytes(data, 0o600):
            return
        if current.mode != 0o600 or not data.startswith(current.data):
            raise HostError("registered evidence differs")
        owned.remove_expected(path, current)
    owned.write_new(path, data, mode=0o600)


def _discard_stage(owned, path, targets):
    if path not in {entry.path for entry in owned.walk()}:
        return
    value = owned.read_file(path, max_bytes=max(len(target) for target in targets))
    if value.mode != 0o600 or not any(target.startswith(value.data) for target in targets):
        raise HostError("interrupted pointer contains unregistered bytes")
    owned.remove_expected(path, value)


class HostRuntime:
    def __init__(self, *, evaluator, authority, git, judge, inspector, profile,
                 source_dependencies=(), timeout_ms=180_000):
        from host import executor as ex
        self.ex = ex
        self.evaluator = Path(evaluator).resolve(strict=True)
        self.authority = Path(authority).absolute()
        if self.authority.is_symlink():
            raise RuntimeError("authority root cannot be a symlink")
        self.authority.mkdir(mode=0o700, exist_ok=True)
        self.authority = self.authority.resolve(strict=True)
        if (self.authority == self.evaluator or self.authority in self.evaluator.parents
                or self.evaluator in self.authority.parents):
            raise RuntimeError("authority and evaluator roots must be disjoint")
        self.git, self.profile = git, ex.decode_profile(ex.encode_profile(profile))
        self.judge, judge_hash = _binary(judge)
        self.inspector, inspector_hash = _binary(inspector)
        self.python, python_hash = _binary(sys.executable)
        self.code_root = Path(__file__).resolve().parent.parent
        self.timeout_ms = timeout_ms
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 3_600_000:
            raise RuntimeError("invalid evaluation timeout")
        if type(source_dependencies) is not tuple or len(source_dependencies) != len(set(source_dependencies)):
            raise RuntimeError("source dependencies must be a unique trusted tuple")
        self.source_dependencies = source_dependencies
        self.environment = {
            "PATH": str(git.executable.parent) + ":/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(git.private_home), "LC_ALL": "C", "LANG": "C", "TZ": "UTC",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_COUNT": "0",
            "GIT_TERMINAL_PROMPT": "0", "GIT_ATTR_NOSYSTEM": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.policy = {
            "v": 1, "evaluator": str(self.evaluator), "authority": str(self.authority),
            "judge": self.judge, "judge_sha256": judge_hash, "inspector": self.inspector,
            "inspector_sha256": inspector_hash, "python": self.python, "python_sha256": python_hash,
            "profile": json.loads(ex.encode_profile(self.profile)), "code": _code_identity(),
            "source_dependencies": list(source_dependencies), "environment": self.environment,
            "timeout_ms": timeout_ms,
            "git_sha256": _binary(git.executable)[1],
            "host": observe_host(self.profile, private_home=git.private_home, cwd=self.code_root),
        }
        with self._store() as owned:
            paths = {entry.path for entry in owned.walk()}
            if "policy.json" in paths:
                if owned.read_file("policy.json", max_bytes=1024 * 1024) != FileBytes(canonical(self.policy), 0o600):
                    raise RuntimeError("runtime policy changed")
            elif paths:
                raise RuntimeError("unregistered preexisting authority state")
            else:
                owned.write_new("policy.json", canonical(self.policy), mode=0o600)
                for path in ("frozen", "evaluations", "deliveries", "staging", "inputs", "progress"):
                    owned.mkdirs(path)

    def _store(self):
        return OwnedDirectory(self.authority, limits=_LIMITS)

    def _check_policy(self):
        if (_binary(self.judge)[1] != self.policy["judge_sha256"]
                or _binary(self.inspector)[1] != self.policy["inspector_sha256"]
                or _binary(self.python)[1] != self.policy["python_sha256"]
                or _binary(self.git.executable)[1] != self.policy["git_sha256"]
                or _code_identity() != self.policy["code"]):
            raise RuntimeError("trusted runtime executable/code identity changed")
        if observe_host(self.profile, private_home=self.git.private_home, cwd=self.code_root) != self.policy["host"]:
            raise HostError("host, Docker daemon or image identity changed")
        return self.ex.bridge_identity(self.profile)

    def _read(self, owned, path, limit=128 * 1024 * 1024):
        value = owned.read_file(path, max_bytes=limit)
        if value.mode != 0o600:
            raise RuntimeError("private runtime evidence mode changed")
        return decode(value.data)

    def _session(self, owned):
        return s._load_session(self.evaluator, self.git, owned)

    def _namespace(self, session, candidate):
        paths = [entry.path.casefold() for entry in (*candidate.entries, *session.operator.files)]
        for probe in self.profile.probes:
            root = probe.artifact_root.casefold()
            if any(root == path or root.startswith(path + "/") or path.startswith(root + "/") for path in paths):
                raise HostError("artifact root overlaps candidate or operator inventory")
            # Ignore authority comes from reviewed O; candidate bytes cannot
            # make an output tree invisible to native Git cleanliness checks.
            name = probe.artifact_root + "/__vise_registered_output__"
            ignored = self.git.run(("check-ignore", "--no-index", "-z", "--stdin"),
                                   root=self.evaluator, stdin=(name + "\0").encode("utf-8"))
            if ignored != (name + "\0").encode("utf-8"):
                raise HostError("artifact root is not ignored by frozen Git policy")

    def freeze(self, encoded):
        candidate = decode_bundle(encoded)
        with s._locked_storage(self.evaluator) as live:
            current = self._session(live)
            validate_candidate(candidate, current.operator)
            self._namespace(current, candidate)
            # Enforce the Session's additional operator-owned Git policy names.
            if any(part.casefold() in {".gitignore", ".gitattributes"}
                   for entry in candidate.entries for part in entry.path.split("/")):
                raise RuntimeError("candidate changes operator-owned Git policy")
            with self._store() as owned:
                path = "frozen/" + candidate.identity[7:]
                names = {entry.path for entry in owned.walk()}
                if path in names:
                    if owned.read_file(path, max_bytes=len(encoded)) != FileBytes(encoded, 0o600):
                        raise RuntimeError("frozen candidate identity differs")
                else:
                    if sum(name.startswith("frozen/") for name in names) >= 64:
                        raise RuntimeError("retained candidate admission bound reached")
                    owned.write_new(path, encoded, mode=0o600)
        return candidate.identity

    def validate_source(self, encoded):
        """Trusted editor callback; no caller path or execution authority."""
        candidate = decode_bundle(encoded)
        with s._locked_storage(self.evaluator) as live:
            current = self._session(live)
            validate_candidate(candidate, current.operator)
            self._namespace(current, candidate)
            if any(part.casefold() in {".gitignore", ".gitattributes"}
                   for entry in candidate.entries for part in entry.path.split("/")):
                raise HostError("candidate changes operator-owned Git policy")
        return candidate.identity

    def _candidate(self, owned, identity):
        if type(identity) is not str or not _HASH.fullmatch(identity):
            raise RuntimeError("invalid frozen candidate identity")
        candidate = decode_bundle(owned.read_file("frozen/" + identity[7:], max_bytes=_LIMITS.max_file_bytes).data)
        if candidate.identity != identity:
            raise RuntimeError("retained candidate content address differs")
        return candidate

    def _command(self, *args):
        return shlex.join([self.python, "-B", str(self.code_root / "host/bridge_cli.py"),
                           "--config", str(self.authority / "bridge.json"), *args])

    def _inspect(self, session, live, owned):
        # The native inspector accepts a frozen input tree, not the live Git
        # checkout (whose journal/index are legitimately mutable). Copy only O
        # after checking the actual evaluator bytes against its retained O.
        s._observe_entries(live, session.operator.files)
        root = "inputs/" + session.operator.identity[7:]
        files = {entry.path: FileBytes(entry.data, 0o755 if entry.executable else 0o644)
                 for entry in session.operator.files}
        _complete_tree(owned, root, files)
        raw = capture([self.inspector, "inspect", str(self.authority / root)], cwd=self.code_root,
                      env=self.environment, timeout_ms=30_000, stream_bytes=1024 * 1024)
        if raw["termination"] != {"kind": "exit", "code": 0}:
            raise RuntimeError("native input inspection refused")
        report = decode_json(_un64(raw["stdout"]), "native input inspection")
        if (set(report) != {"version", "mode", "ok", "inspection", "error"}
                or type(report["version"]) is not int or report["version"] != 1
                or report["mode"] != "inspect" or report["ok"] is not True or report["error"] is not None):
            raise RuntimeError("native input inspection schema differs")
        inspected = report["inspection"]
        if inspected["validation"] != "aligned":
            raise RuntimeError("native inputs are not aligned")
        manifest = inspected["manifest"]
        if manifest["stubs"] != {"tz": "UTC", "lang": "C", "seed": "1729", "network": "declared-off"}:
            raise HostError("manifest stubs are outside the fixed first executor environment")
        profiles = {probe.probe_id: probe for probe in self.profile.probes}
        declared = (manifest.get("probe") or []) + (manifest.get("metric") or [])
        if set(profiles) != {item["id"] for item in declared}:
            raise RuntimeError("executor IDs differ from native manifest scope")
        fingerprint = self._command("--fingerprint")
        if manifest["env"]["fingerprint"] != [fingerprint]:
            raise RuntimeError("manifest does not bind the exact bridge fingerprint")
        for item in declared:
            profile = profiles[item["id"]]
            if item.get("env"):
                raise HostError("per-command environment overrides are outside this executor profile")
            if item["run"] != self._command("--probe", item["id"]):
                raise RuntimeError("manifest command is outside the fixed bridge")
            if sorted(item.get("files") or []) != sorted(
                    profile.artifact_root + "/" + path for path in profile.artifacts):
                raise RuntimeError("native artifact declarations differ from bridge policy")
            if "version_cmd" in item and item["version_cmd"] not in ("", fingerprint):
                raise RuntimeError("metric version command is outside the fixed bridge")
        return inspected

    def _binding(self, session, live, owned, request_id):
        """Collect from current inputs each time; never copy a prior binding."""
        inspected = self._inspect(session, live, owned)
        self._check_policy()
        observed = []
        for entry in session.candidate.entries:
            value = live.read_file(entry.path, max_bytes=len(entry.data))
            expected = FileBytes(entry.data, 0o755 if entry.executable else 0o644)
            if value != expected:
                raise HostError("candidate changed while collecting execution binding")
            observed.append(SourceEntry(entry.path, value.data, value.mode == 0o755))
        candidate = build_bundle(observed)
        verify_active_assembly(self.evaluator, git=self.git, identity=session.identity,
                               expected=session.assembly)
        version = capture([self.judge, "version", "--json"], cwd=self.evaluator, env=self.environment,
                          timeout_ms=10_000, stream_bytes=1024 * 1024)
        if version["termination"] != {"kind": "exit", "code": 0}:
            raise HostError("judge build identity unavailable")
        reported = decode_json(_un64(version["stdout"]), "judge version")
        producer = {key: reported[key] for key in ("version", "revision", "modified")}
        return {"request_id": request_id, "cmd": "gate", "argv": ["gate", "--json"],
                "root": str(self.evaluator), "scope": {"kind": "full",
                "probes": [item["id"] for item in inspected["probes"]],
                "metrics": [item["id"] for item in inspected["metrics"]]},
                "candidate": candidate.identity,
                "manifest": digest(canonical({"manifest": inspected["manifest_sha256"],
                                               "probes": inspected["probes"], "metrics": inspected["metrics"]})),
                "lock": inspected["tamper_hash"], "evaluator": _binary(self.judge)[1],
                "environment": digest(canonical({"environment": self.environment,
                    "policy": self.policy, "bridge": self.ex.bridge_identity(self.profile),
                    "operator": session.operator.identity})),
                # The intended source payload is known before execution. Output
                # artifacts are independently retained and checked in the host
                # receipt; never pretend their future bytes were known here.
                "artifact": candidate.identity, "producer": producer}

    def _observe(self, session, owned, results):
        verify_active_assembly(self.evaluator, git=self.git, identity=session.identity, expected=session.assembly)
        if self.git.run(("status", "--porcelain=v1", "-z", "--untracked-files=all"), root=self.evaluator):
            raise RuntimeError("evaluator Git state is not clean")
        s._observe_entries(owned, session.candidate.entries)
        s._observe_entries(owned, session.operator.files)
        files, directories = set(), set()
        profiles = {item.probe_id: item for item in self.profile.probes}
        for result in results:
            root = profiles[result.probe_id].artifact_root
            directories.update("/".join(root.split("/")[:i]) for i in range(1, len(root.split("/")) + 1))
            for artifact in result.artifacts:
                path = root + "/" + artifact.path
                mode = 0o755 if artifact.executable else 0o644
                if owned.read_file(path, max_bytes=len(artifact.data)) != FileBytes(artifact.data, mode):
                    raise RuntimeError("published artifact differs from retained bridge evidence")
                files.add(path)
                directories.update("/".join(path.split("/")[:i]) for i in range(1, len(path.split("/"))))
            for path in result.missing:
                if root + "/" + path in {entry.path for entry in owned.walk()}:
                    raise RuntimeError("declared missing artifact appeared after evaluation")
        from host.acceptance_adoption import retained_paths
        acceptance_files, acceptance_directories = retained_paths(owned, session)
        files.update(acceptance_files)
        directories.update(acceptance_directories)
        s._validate_observed_paths(owned, session.candidate.entries, session.operator.files,
                                  registered_files=files, registered_directories=directories)

    def _snapshot(self, session):
        operator = {entry.path: entry for entry in session.operator.files}
        if any(path not in operator for path in self.source_dependencies):
            raise RuntimeError("selected source dependency is absent from O")
        return build_bundle((*session.candidate.entries, *(operator[path] for path in self.source_dependencies)))

    def _results(self, request_id):
        if not _ID.fullmatch(request_id):
            raise RuntimeError("invalid evaluation identity")
        all_results = self.ex.load_results(self.profile, self.authority / "evaluations" / request_id / "invocations")
        latest = {}
        for result in all_results:
            latest[result.probe_id] = result
        return all_results, tuple(latest[key] for key in sorted(latest))

    def _publication(self, owned):
        if "publication.json" not in {entry.path for entry in owned.walk()}:
            return None
        value = self._read(owned, "publication.json")
        if set(value) != {"request_id"} or (value["request_id"] is not None
                and (type(value["request_id"]) is not str or not _ID.fullmatch(value["request_id"]))):
            raise HostError("publication pointer is invalid")
        return value["request_id"]

    def _artifacts(self, results):
        return [{"probe": result.probe_id, "path": artifact.path, "sha256": artifact.sha256,
                 "data": base64.b64encode(artifact.data).decode("ascii"), "executable": artifact.executable}
                for result in results for artifact in result.artifacts]

    def _receipt(self, owned, request_id):
        if type(request_id) is not str or not _ID.fullmatch(request_id):
            raise HostError("invalid receipt identity")
        receipt = self._read(owned, "evaluations/" + request_id + "/receipt.json", _LIMITS.max_file_bytes)
        if (set(receipt) != {"v", "request_id", "session", "assembly", "policy", "bridge", "source",
                            "capture", "decision", "artifacts", "deliverable", "previous_receipt"}
                or type(receipt["v"]) is not int or receipt["v"] != 1
                or receipt["request_id"] != request_id or type(receipt["deliverable"]) is not bool
                or type(receipt["session"]) is not str or not _ID.fullmatch(receipt["session"])
                or type(receipt["artifacts"]) is not list
                or (receipt["previous_receipt"] is not None and (
                    type(receipt["previous_receipt"]) is not str or not _ID.fullmatch(receipt["previous_receipt"])))):
            raise HostError("retained receipt schema differs")
        for key in ("policy", "bridge", "source"):
            if type(receipt[key]) is not str or not _HASH.fullmatch(receipt[key]):
                raise HostError("retained receipt identity is invalid")
        binding = receipt["capture"]["binding"]
        if binding["request_id"] != request_id:
            raise HostError("retained native capture has a different request")
        producer = binding["producer"]
        decision = interpret(receipt["capture"], binding,
                             {(binding["evaluator"], producer["revision"], producer["modified"])},
                             self.timeout_ms, 1024 * 1024)
        if decision != receipt["decision"]:
            raise HostError("retained decision differs from actual capture")
        return receipt

    def _retire(self, owned, results):
        profiles = {item.probe_id: item for item in self.profile.probes}
        actual = {entry.path: entry for entry in owned.walk()}
        files, directories = {}, set()
        for result in results:
            root = profiles[result.probe_id].artifact_root
            directories.update("/".join(root.split("/")[:i]) for i in range(1, len(root.split("/")) + 1))
            for artifact in result.artifacts:
                path = root + "/" + artifact.path
                files[path] = FileBytes(artifact.data, 0o755 if artifact.executable else 0o644)
                directories.update("/".join(path.split("/")[:i]) for i in range(1, len(path.split("/"))))
            for path in actual:
                if (path == root or path.startswith(root + "/")) and path not in files and path not in directories:
                    raise RuntimeError("unknown artifact prevents retirement")
        for path, expected in files.items():
            if path in actual and owned.read_file(path, max_bytes=len(expected.data)) != expected:
                raise RuntimeError("changed artifact prevents retirement")
        for path, expected in sorted(files.items(), reverse=True):
            if path in actual:
                owned.remove_expected(path, expected)
        for path in sorted(directories, key=lambda item: (item.count("/"), item), reverse=True):
            remaining = {entry.path for entry in owned.walk()}
            if path in remaining and not any(name.startswith(path + "/") for name in remaining):
                owned.remove_empty_directory(path)

    def _run_registered_native(self, owned, base, bridge_config, argv):
        """Invoke one owned judge command; retain capture before closing admission."""
        native_args = argv[1:] if type(argv) is list else None
        accepted = (native_args in (["gate", "--json"], ["record", "--preview", "--json"])
                    or (type(native_args) is list and len(native_args) == 4
                        and native_args[:2] == ["record", "--accept"]
                        and type(native_args[2]) is str and _HASH.fullmatch(native_args[2])
                        and native_args[3] == "--json"))
        if not accepted or argv[0] != self.judge:
            raise HostError("native command is outside the registered operator protocol")
        request_id = bridge_config["request_id"]
        config_identity = digest(canonical(bridge_config))
        request = {"v": 1, "argv": argv, "cwd": str(self.evaluator),
                   "env": self.environment, "timeout_ms": self.timeout_ms, "stream_bytes": 1024 * 1024,
                   "permit_path": bridge_config["permit_path"], "request_id": request_id,
                   "config_identity": config_identity}
        owned.write_new(base + "/request.json", canonical(request), mode=0o600)
        supervised = capture([self.python, "-B", "-m", "host.runtime_process",
                              str(self.authority / base / "request.json")],
                             cwd=self.code_root, env=self.environment,
                             timeout_ms=min(self.timeout_ms + 10_000, 3_600_000),
                             stream_bytes=4 * 1024 * 1024)
        owned.write_new(base + "/supervisor.json", canonical(supervised), mode=0o600)
        close_admission(bridge_config["permit_path"], request_id, config_identity)
        if supervised["termination"] != {"kind": "exit", "code": 0}:
            raise HostError("native supervisor failed; execution evidence retained")
        return decode(_un64(supervised["stdout"]))

    def evaluate(self, candidate_identity):
        self._check_policy()
        with s._locked_storage(self.evaluator) as live, self._store() as owned:
            names = {entry.path for entry in owned.walk()}
            if "pending.json" in names or "delivery-intent.json" in names or names & _ROOT_STAGES:
                raise RuntimeError("unfinished evaluation requires explicit reconciliation")
            session = self._session(live)
            previous = self._publication(owned)
            old = ()
            if previous is not None:
                _, old = self._results(previous)
                self._observe(session, live, old)
            else:
                self._observe(session, live, ())
            candidate = self._candidate(owned, candidate_identity)
            validate_candidate(candidate, session.operator)
            self._namespace(session, candidate)
            request_id = uuid.uuid4().hex
            base = "evaluations/" + request_id
            pending = {"v": 1, "request_id": request_id, "candidate": candidate.identity,
                       "session": session.session_id, "prior": asdict(session.assembly),
                       "prior_publication": previous, "phase": "registered"}
            # Own all following mutations before retiring any old artifact.
            # A restart aborts this native attempt; it never launches it again.
            owned.write_new("pending.json", canonical(pending), mode=0o600)
            owned.mkdirs(base)
            owned.write_new(base + "/intent.json", canonical(pending), mode=0o600)
            self._retire(live, old)
            _atomic(owned, "publication.json", canonical({"request_id": None}))
            owned.write_new(base + "/retired.json", canonical({"prior_publication": previous}), mode=0o600)
            from host.session_transaction import replace
            replace(session, live, candidate, session.operator, "materialize")
            session = self._session(live)
            snapshot = self._snapshot(session)
            owned.mkdirs(base + "/invocations")
            owned.write_new(base + "/source.json", snapshot.encoded, mode=0o600)
            bridge_config = {"version": 1, "profile": json.loads(self.ex.encode_profile(self.profile)),
                             "source_envelope_path": str(self.authority / base / "source.json"),
                             "source_identity": snapshot.identity, "invocation_root": str(self.authority / base / "invocations"),
                             "artifact_parent": str(self.evaluator), "permit_path": str(self.authority / base / "permit.json"),
                             "request_id": request_id}
            config_bytes = canonical(bridge_config)
            owned.write_new(base + "/config.json", config_bytes, mode=0o600)
            _atomic(owned, "bridge.json", config_bytes)
            owned.write_new(base + "/permit.json", canonical({"v": 1, "request_id": request_id,
                            "active": True, "config_identity": digest(config_bytes)}), mode=0o600)
            binding = self._binding(session, live, owned, request_id)
            producer = binding["producer"]
            owned.write_new(base + "/binding-before.json", canonical(binding), mode=0o600)
            native = self._run_registered_native(owned, base, bridge_config,
                                                 [self.judge, "gate", "--json"])
            after = self._binding(session, live, owned, request_id)
            all_results, final_results = self._results(request_id)
            self._observe(session, live, final_results)
            if any(item.profile_identity != self.ex.profile_identity(self.profile)
                   or item.source_identity != snapshot.identity for item in all_results):
                raise HostError("bridge result belongs to a different source or profile")
            bridge_ok = bool(all_results) and all(item.infrastructure_status == "ok" for item in all_results)
            if bridge_ok:
                for result in final_results:
                    self.ex.verify_result(self.profile, snapshot, result, self.authority / base / "invocations", self.evaluator)
            artifacts = self._artifacts(final_results)
            captured = {"v": 1, "binding": binding, "binding_after": after,
                        "termination": native["termination"], "elapsed_ms": native["elapsed_ms"],
                        "stdout": _un64(native["stdout"]).decode("utf-8"), "stderr": _un64(native["stderr"]).decode("utf-8")}
            decision = interpret(captured, binding, {(binding["evaluator"], producer["revision"], producer["modified"])},
                                 self.timeout_ms, 1024 * 1024)
            exercised = {result.probe_id for result in all_results}
            expected = set(binding["scope"]["probes"]) | set(binding["scope"]["metrics"])
            deliverable = bridge_ok and decision["vise_exit"] == 0 and exercised == expected
            receipt = {"v": 1, "request_id": request_id, "session": session.session_id,
                       "assembly": asdict(session.assembly), "policy": digest(canonical(self.policy)),
                       "bridge": self._check_policy(), "source": snapshot.identity, "capture": captured,
                       "decision": decision, "artifacts": artifacts, "deliverable": deliverable,
                       "previous_receipt": previous}
            owned.write_new(base + "/receipt.json", canonical(receipt), mode=0o600)
            _atomic(owned, "publication.json", canonical({"request_id": request_id}))
            _atomic(owned, "latest.json", canonical({"request_id": request_id, "receipt": digest(canonical(receipt))}))
            owned.remove_expected("pending.json", FileBytes(canonical(pending), 0o600))
            return {"receipt_id": request_id, "decision": decision, "deliverable": deliverable}

    def _authorize_delivery(self, live, owned, candidate_identity, receipt_id):
        latest = self._read(owned, "latest.json")
        receipt = self._receipt(owned, receipt_id)
        if latest != {"request_id": receipt_id, "receipt": digest(canonical(receipt))}:
            raise RuntimeError("receipt is not the current completed evaluation")
        if self._publication(owned) != receipt_id:
            raise HostError("receipt artifacts are no longer the active publication")
        session = self._session(live)
        candidate = self._candidate(owned, candidate_identity)
        if (receipt["deliverable"] is not True or receipt["assembly"] != asdict(session.assembly)
                or candidate.identity != session.candidate.identity or receipt["session"] != session.session_id
                or receipt["policy"] != digest(canonical(self.policy)) or receipt["bridge"] != self._check_policy()):
            raise RuntimeError("delivery source or authority changed")
        config = self._read(owned, "bridge.json")
        if config["request_id"] != receipt_id:
            raise RuntimeError("bridge request is stale")
        close_admission(config["permit_path"], receipt_id, digest(canonical(config)))
        all_results, final_results = self._results(receipt_id)
        if not all_results or any(item.infrastructure_status != "ok" for item in all_results):
            raise RuntimeError("bridge cleanup/capture is incomplete")
        snapshot = self._snapshot(session)
        if receipt["source"] != snapshot.identity:
            raise HostError("delivery source dependencies changed")
        if any(item.profile_identity != self.ex.profile_identity(self.profile)
               or item.source_identity != snapshot.identity for item in all_results):
            raise HostError("retained bridge execution identity differs")
        for result in final_results:
            self.ex.verify_result(self.profile, snapshot, result,
                                  self.authority / "evaluations" / receipt_id / "invocations", self.evaluator)
        self._observe(session, live, final_results)
        current = self._binding(session, live, owned, receipt_id)
        if current != receipt["capture"]["binding"]:
            raise RuntimeError("evaluator inputs changed before delivery")
        producer = current["producer"]
        decision = interpret(receipt["capture"], current,
                             {(current["evaluator"], producer["revision"], producer["modified"])},
                             self.timeout_ms, 1024 * 1024)
        if (decision != receipt["decision"] or decision["vise_exit"] != 0
                or receipt["artifacts"] != self._artifacts(final_results)
                or {result.probe_id for result in all_results} !=
                set(current["scope"]["probes"] + current["scope"]["metrics"])):
            raise HostError("retained receipt is not a complete green execution")
        return candidate, receipt

    def _delivery_files(self, candidate, receipt):
        files = {"source/" + entry.path: FileBytes(entry.data, 0o755 if entry.executable else 0o644)
                 for entry in candidate.entries}
        for artifact in receipt["artifacts"]:
            data = _un64(artifact["data"])
            if digest(data) != artifact["sha256"]:
                raise RuntimeError("retained delivery artifact hash differs")
            files["artifacts/" + artifact["probe"] + "/" + artifact["path"]] = FileBytes(
                data, 0o755 if artifact["executable"] else 0o644)
        files["receipt.json"] = FileBytes(canonical(receipt), 0o600)
        return files

    def _finish_delivery(self, owned, intent, files):
        delivery_id = intent["delivery_id"]
        stage, destination = "staging/" + delivery_id, "deliveries/" + delivery_id
        expected = {path: {"sha256": digest(value.data), "mode": value.mode} for path, value in files.items()}
        if intent["files"] != expected:
            raise HostError("delivery intent differs from authorized receipt bytes")
        names = {entry.path for entry in owned.walk()}
        if destination in names:
            if stage in names:
                raise HostError("delivery has both staged and published trees")
            # A published generation is never repaired or overwritten. Before a
            # terminal marker, it must already contain every exact payload byte.
            self._check_delivery_tree(owned, destination, files, allow_terminal=True)
        else:
            directories = _complete_tree(owned, stage, files)
            owned.move_tree_expected(stage, destination, expected_files=files,
                                     expected_directories=directories)
        terminal = {"v": 1, "delivery_id": delivery_id, "receipt_id": intent["receipt_id"],
                    "inventory": digest(canonical(intent))}
        _complete_file(owned, destination + "/terminal.json", canonical(terminal))
        self._check_delivery_tree(owned, destination,
                                  {**files, "terminal.json": FileBytes(canonical(terminal), 0o600)})
        owned.remove_expected("delivery-intent.json", FileBytes(canonical(intent), 0o600))
        return delivery_id

    def _check_delivery_tree(self, owned, root, files, *, allow_terminal=False):
        expected_dirs = _directories(files)
        actual_files, actual_dirs = set(), set()
        for entry in owned.walk():
            if entry.path != root and not entry.path.startswith(root + "/"):
                continue
            relative = entry.path[len(root):].lstrip("/")
            if entry.directory:
                if relative not in expected_dirs or entry.mode != expected_dirs[relative]:
                    raise HostError("delivery directory inventory differs")
                actual_dirs.add(relative)
            elif allow_terminal and relative == "terminal.json":
                # Its exact content is checked/completed from the retained
                # intent before this generation can become usable.
                continue
            else:
                if relative not in files or owned.read_file(entry.path,
                        max_bytes=len(files[relative].data)) != files[relative]:
                    raise HostError("delivery file inventory differs")
                actual_files.add(relative)
        if actual_files != set(files) or actual_dirs != set(expected_dirs):
            raise HostError("delivery payload is incomplete")

    def deliver(self, candidate_identity, receipt_id):
        if type(receipt_id) is not str or not _ID.fullmatch(receipt_id):
            raise HostError("invalid receipt identity")
        with s._locked_storage(self.evaluator) as live, self._store() as owned:
            names = {entry.path for entry in owned.walk()}
            if "pending.json" in names or "delivery-intent.json" in names or names & _ROOT_STAGES:
                raise HostError("unfinished runtime operation prevents delivery")
            candidate, receipt = self._authorize_delivery(live, owned, candidate_identity, receipt_id)
            files = self._delivery_files(candidate, receipt)
            delivery_id = uuid.uuid4().hex
            intent = {"v": 1, "delivery_id": delivery_id, "receipt_id": receipt_id,
                      "files": {path: {"sha256": digest(value.data), "mode": value.mode}
                                for path, value in files.items()}}
            owned.write_new("delivery-intent.json", canonical(intent), mode=0o600)
            return self._finish_delivery(owned, intent, files)

    def read_delivery(self, delivery_id):
        """Return immutable payload bytes by issued ID, never a caller path.

        A terminal generation is historical delivery evidence, not permission
        to deliver a changed candidate or to overwrite another generation.
        """
        if type(delivery_id) is not str or not _ID.fullmatch(delivery_id):
            raise HostError("invalid delivery identity")
        with s._locked_storage(self.evaluator), self._store() as owned:
            root = "deliveries/" + delivery_id
            terminal = self._read(owned, root + "/terminal.json")
            if (set(terminal) != {"v", "delivery_id", "receipt_id", "inventory"}
                    or type(terminal["v"]) is not int or terminal["v"] != 1
                    or terminal["delivery_id"] != delivery_id
                    or type(terminal["receipt_id"]) is not str
                    or not _ID.fullmatch(terminal["receipt_id"])):
                raise HostError("delivery terminal schema differs")
            receipt = self._receipt(owned, terminal["receipt_id"])
            candidate = self._candidate(owned, receipt["capture"]["binding"]["candidate"])
            files = self._delivery_files(candidate, receipt)
            intent = {"v": 1, "delivery_id": delivery_id, "receipt_id": terminal["receipt_id"],
                      "files": {path: {"sha256": digest(value.data), "mode": value.mode}
                                for path, value in files.items()}}
            if terminal["inventory"] != digest(canonical(intent)):
                raise HostError("delivery terminal inventory differs")
            self._check_delivery_tree(owned, root,
                                      {**files, "terminal.json": FileBytes(canonical(terminal), 0o600)})
            return {path: {"data": base64.b64encode(value.data).decode("ascii"), "mode": value.mode}
                    for path, value in files.items()}

    def _retire_registered(self, live, request_id):
        root = self.authority / "evaluations" / request_id / "invocations"
        publications = self.ex.inspect_publications(self.profile, root, self.evaluator, allow_missing=True)
        files, directories = {}, set()
        for item in publications.values():
            prefix = item["root"]
            files.update({prefix + "/" + path: value for path, value in item["files"].items()})
            directories.update(prefix + ("/" + path if path else "") for path in item["directories"])
        # Include only configured ancestors. They may already have been retired
        # by bridge reconciliation; never remove a nonempty shared parent.
        for probe in self.profile.probes:
            directories.update("/".join(probe.artifact_root.split("/")[:i])
                               for i in range(1, len(probe.artifact_root.split("/"))))
        for path, value in files.items():
            if live.read_file(path, max_bytes=len(value.data)) != value:
                raise HostError("registered artifact changed before retirement")
        for path, value in sorted(files.items(), reverse=True):
            live.remove_expected(path, value)
        for path in sorted(directories, key=lambda name: (name.count("/"), name), reverse=True):
            names = {entry.path for entry in live.walk()}
            if path in names and not any(name.startswith(path + "/") for name in names):
                live.remove_empty_directory(path)

    def reconcile(self):
        """Resolve registered storage/resource work, never retry a native gate.

        Incomplete execution evidence is retained as an unknown failed attempt.
        An already staged delivery can finish only after full fresh authority
        checks against the same completed receipt and exact registered bytes.
        """
        self._check_policy()
        with s._locked_storage(self.evaluator) as live, self._store() as owned:
            names = {entry.path for entry in owned.walk()}
            if "delivery-intent.json" in names:
                if "pending.json" in names or names & _ROOT_STAGES:
                    raise HostError("conflicting unfinished runtime operations")
                intent = self._read(owned, "delivery-intent.json")
                if (set(intent) != {"v", "delivery_id", "receipt_id", "files"}
                        or type(intent["v"]) is not int or intent["v"] != 1
                        or any(type(intent[key]) is not str or not _ID.fullmatch(intent[key])
                               for key in ("delivery_id", "receipt_id"))):
                    raise HostError("delivery intent schema differs")
                receipt = self._receipt(owned, intent["receipt_id"])
                candidate, receipt = self._authorize_delivery(live, owned,
                    receipt["capture"]["binding"]["candidate"], intent["receipt_id"])
                delivery_id = self._finish_delivery(owned, intent, self._delivery_files(candidate, receipt))
                return {"state": "delivered", "delivery_id": delivery_id}
            if "pending.json" not in names:
                if names & _ROOT_STAGES:
                    raise HostError("unowned interrupted runtime pointer")
                session = self._session(live)
                previous = self._publication(owned)
                results = () if previous is None else self._results(previous)[1]
                self._observe(session, live, results)
                return {"state": "ready"}
            pending = self._read(owned, "pending.json")
            if (set(pending) != {"v", "request_id", "candidate", "session", "prior",
                                 "prior_publication", "phase"}
                    or type(pending["v"]) is not int or pending["v"] != 1
                    or pending["phase"] != "registered"
                    or any(type(pending[key]) is not str or not _ID.fullmatch(pending[key])
                           for key in ("request_id", "session"))
                    or (pending["prior_publication"] is not None and (
                        type(pending["prior_publication"]) is not str or not _ID.fullmatch(pending["prior_publication"])))):
                raise HostError("evaluation ownership intent schema differs")
            request_id = pending["request_id"]
            base = "evaluations/" + request_id
            candidate = self._candidate(owned, pending["candidate"])
            session = s._load_session(self.evaluator, self.git, live, pending=True)
            prior = pending["prior"]
            if (type(prior) is not dict or set(prior) != set(asdict(session.assembly))
                    or session.session_id != pending["session"]
                    or prior["operator"] != session.operator.identity
                    or prior["bootstrap"] != session.bootstrap):
                raise HostError("pending evaluation belongs to a different session generation")
            prior_candidate = decode_bundle(s._load_envelope(live, prior["candidate"]))
            prior_assembly = s._compute_historical_identity(prior_candidate, session.operator,
                                                           session.bootstrap, session.identity)
            requested = s._compute_historical_identity(candidate, session.operator,
                                                       session.bootstrap, session.identity)
            if asdict(prior_assembly) != prior or session.assembly not in (prior_assembly, requested):
                raise HostError("pending evaluation assembly is outside registered generations")
            owned.mkdirs(base)
            _complete_file(owned, base + "/intent.json", canonical(pending))
            # A consumed request without its named permit cannot establish
            # writer quiescence, even when no visible bridge is currently alive.
            if base + "/request.json" in names and base + "/permit.json" not in names:
                raise HostError("launched evaluation lost its writer permit")
            if base + "/permit.json" in names:
                config = self._read(owned, base + "/config.json")
                if (config["request_id"] != request_id
                        or config["permit_path"] != str(self.authority / base / "permit.json")
                        or config["invocation_root"] != str(self.authority / base / "invocations")
                        or config["artifact_parent"] != str(self.evaluator)
                        or config["profile"] != json.loads(self.ex.encode_profile(self.profile))):
                    raise HostError("retained bridge configuration differs")
                close_admission(config["permit_path"], request_id, digest(canonical(config)))
            if base + "/config.json" in names:
                _discard_stage(owned, "bridge.json.new", [canonical(self._read(owned, base + "/config.json"))])
            elif "bridge.json.new" in names:
                raise HostError("bridge stage has no registered configuration")
            if base + "/invocations" in names:
                self.ex.reconcile(self.profile, self.authority / base / "invocations")
                self._retire_registered(live, request_id)
            retired = canonical({"prior_publication": pending["prior_publication"]})
            retired_path = base + "/retired.json"
            already_retired = retired_path in names and owned.read_file(
                retired_path, max_bytes=len(retired)) == FileBytes(retired, 0o600)
            if not already_retired:
                if pending["prior_publication"] is not None:
                    self._retire(live, self._results(pending["prior_publication"])[1])
                _complete_file(owned, retired_path, retired)
            # Any interrupted C replacement is a registered Session operation,
            # not a request to execute the native judge again.
            from host.session_transaction import recover
            recover(self.evaluator, self.git, live)
            session = self._session(live)
            self._observe(session, live, ())
            aborted = {"v": 1, "request_id": request_id, "session": pending["session"],
                       "candidate": pending["candidate"], "outcome": "unknown", "native_retried": False}
            _complete_file(owned, base + "/aborted.json", canonical(aborted))
            failed_pointer = canonical({"request_id": request_id, "failure": digest(canonical(aborted))})
            latest_targets = [failed_pointer]
            if base + "/receipt.json" in names:
                raw = owned.read_file(base + "/receipt.json", max_bytes=_LIMITS.max_file_bytes).data
                latest_targets.append(canonical({"request_id": request_id, "receipt": digest(raw)}))
            _discard_stage(owned, "latest.json.new", latest_targets)
            _discard_stage(owned, "publication.json.new", [canonical({"request_id": None}),
                                                           canonical({"request_id": request_id})])
            _atomic(owned, "publication.json", canonical({"request_id": None}))
            _atomic(owned, "latest.json", failed_pointer)
            owned.remove_expected("pending.json", FileBytes(canonical(pending), 0o600))
            return {"state": "aborted", "request_id": request_id, "outcome": "unknown", "native_retried": False}

    def progress(self, previous_receipt_id, current_receipt_id):
        with s._locked_storage(self.evaluator) as live, self._store() as owned:
            names = {entry.path for entry in owned.walk()}
            if "pending.json" in names or "delivery-intent.json" in names or names & _ROOT_STAGES:
                raise HostError("unfinished runtime operation prevents progress")
            previous, current = (self._receipt(owned, value) for value in (previous_receipt_id, current_receipt_id))
            if (current["previous_receipt"] != previous_receipt_id
                    or previous["session"] != current["session"]
                    or self._read(owned, "latest.json") != {
                        "request_id": current_receipt_id, "receipt": digest(canonical(current))}):
                raise HostError("progress is not between consecutive completed full evaluations")
            session = self._session(live)
            current_binding = self._binding(session, live, owned, current_receipt_id)
            if (current_binding != current["capture"]["binding"]
                    or current["assembly"] != asdict(session.assembly)
                    or current["session"] != session.session_id):
                raise HostError("current progress receipt is stale")
            all_results, final_results = self._results(current_receipt_id)
            if not all_results or any(item.infrastructure_status != "ok" for item in all_results):
                raise HostError("progress capture or resource cleanup is incomplete")
            self._observe(session, live, final_results)
            snapshot = self._snapshot(session)
            for result in final_results:
                self.ex.verify_result(self.profile, snapshot, result,
                    self.authority / "evaluations" / current_receipt_id / "invocations", self.evaluator)
            if current["decision"]["vise_exit"] == 0:
                self._authorize_delivery(live, owned, current_binding["candidate"], current_receipt_id)
                return {"v": 1, "progress_allowed": True, "metrics_checked": True}
            producer = current_binding["producer"]
            expected = {"v": 1, "binding": current_binding, "previous_binding": previous["capture"]["binding"],
                        "trusted_producers": [{"evaluator": current_binding["evaluator"],
                            "revision": producer["revision"], "modified": producer["modified"]}],
                        "max_elapsed_ms": self.timeout_ms, "max_stream_bytes": 1024 * 1024,
                        "lineage": {"parent_candidate": previous["capture"]["binding"]["candidate"],
                                    "child_candidate": current_binding["candidate"]}}
            root = "progress/" + digest(canonical(expected))[7:]
            _complete_tree(owned, root, {"previous.json": FileBytes(canonical(previous["capture"]), 0o600),
                "current.json": FileBytes(canonical(current["capture"]), 0o600),
                "expected.json": FileBytes(canonical(expected), 0o600)})
            return interpret_progress(str(self.authority / root / "previous.json"),
                                      str(self.authority / root / "current.json"),
                                      str(self.authority / root / "expected.json"))
