"""Restricted editing and runtime dispatch. Construction is operator-only.

The editor holds canonical bytes, never candidate-selected host file paths.
Arbitrary host Python/terminal access is outside this request-surface boundary.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import replace
from pathlib import Path

from host.bundle import BundleError, BundleLimits, SourceEntry, build_bundle, decode_bundle
from host.customer_protocol import CID, ID, CustomerError, b64, decode, encode, fields, identifier, public_decision, un64
from host.storage import FileBytes, OwnedDirectory

EDITOR_LIMITS = BundleLimits(max_files=512, max_file_bytes=1048576,
                            max_total_bytes=8 * 1048576, max_encoded_bytes=16 * 1048576)
STATE_BYTES = 32 * 1048576
STATE_LIMITS = BundleLimits(max_file_bytes=STATE_BYTES, max_encoded_bytes=STATE_BYTES)
HISTORY_LIMIT = 128
BOOTSTRAP = 'set -eu; cp -R /src/. /out/; cd /out; exec /bin/sh -c "$1"'


class Customer:
    def __init__(self, runtime, editor_root: Path, executor_profile, validate_source, *, limits=EDITOR_LIMITS):
        from host.executor_profile import encode_profile
        if type(limits) is not BundleLimits or any(
                getattr(limits, key) > getattr(EDITOR_LIMITS, key)
                for key in BundleLimits.__dataclass_fields__):
            raise CustomerError()
        if not callable(validate_source):
            raise CustomerError()
        encode_profile(executor_profile)
        self._runtime, self._root = runtime, Path(editor_root)
        self._profile, self._validate_source, self._limits = executor_profile, validate_source, limits
        # Root creation is trusted startup, not a candidate path operation.
        with OwnedDirectory(self._root, limits=STATE_LIMITS) as owned:
            names = {entry.path for entry in owned.walk()}
            if not names:
                owned.write_new("editor.lock", b"", mode=0o600)
                empty = self._bundle(())
                owned.write_new("state.json", encode({"version": 1, "revision": 0,
                    "bundle": json.loads(empty.encoded), "frozen": {}, "evaluations": {},
                    "deliveries": [], "jobs": [], "pending": None}, STATE_BYTES), mode=0o600)
            elif owned.read_file("editor.lock", max_bytes=0) != FileBytes(b"", 0o600):
                raise CustomerError("editor-unavailable", "Editor authority is unavailable")
            with owned.exclusive_lock("editor.lock"):
                self._load(owned)

    def _bundle(self, entries):
        bundle = build_bundle(entries, limits=self._limits)
        if any(part.casefold() in {".gitignore", ".gitattributes"}
               for entry in bundle.entries for part in entry.path.split("/")):
            raise CustomerError()
        self._validate_source(bundle.encoded)
        return bundle

    def _load(self, owned):
        if owned.read_file("editor.lock", max_bytes=0) != FileBytes(b"", 0o600):
            raise CustomerError("editor-unavailable", "Editor authority is unavailable")
        try:
            owned.read_file("state.json.new", max_bytes=STATE_BYTES)
        except FileNotFoundError:
            pass
        else:
            raise CustomerError("editor-unavailable", "Editor publication requires operator recovery")
        raw = owned.read_file("state.json", max_bytes=STATE_BYTES)
        if raw.mode != 0o600:
            raise CustomerError()
        value = fields(decode(raw.data, STATE_BYTES), {"version", "revision", "bundle", "frozen", "evaluations", "deliveries", "jobs", "pending"})
        if (encode(value, STATE_BYTES) != raw.data or type(value["version"]) is not int or value["version"] != 1
                or type(value["revision"]) is not int or not 0 <= value["revision"] < (1 << 63) - 1):
            raise CustomerError()
        bundle = decode_bundle(encode(value["bundle"], self._limits.max_encoded_bytes), limits=self._limits)
        for key in ("frozen", "evaluations"):
            if type(value[key]) is not dict or len(value[key]) > HISTORY_LIMIT:
                raise CustomerError()
        for cid, revision in value["frozen"].items():
            identifier(cid, CID)
            if type(revision) is not int or not 0 <= revision <= value["revision"]:
                raise CustomerError()
        for receipt, binding in value["evaluations"].items():
            identifier(receipt)
            fields(binding, {"candidate", "revision"})
            identifier(binding["candidate"], CID)
            if type(binding["revision"]) is not int or not 0 <= binding["revision"] <= value["revision"]:
                raise CustomerError()
        for key in ("jobs", "deliveries"):
            if type(value[key]) is not list or len(value[key]) > HISTORY_LIMIT or len(set(value[key])) != len(value[key]):
                raise CustomerError()
            for item in value[key]:
                identifier(item)
        if value["pending"] is not None:
            pending = fields(value["pending"], {"q", "profile", "candidate", "revision"})
            if pending["q"] not in value["jobs"] or pending["candidate"] != bundle.identity or pending["revision"] != value["revision"]:
                raise CustomerError()
            self._pending_profile(pending)
        return value, bundle, raw

    def _save(self, owned, state, prior):
        data = encode(state, STATE_BYTES)
        owned.write_new("state.json.new", data, mode=0o600)
        owned.move_expected("state.json.new", "state.json", expected_source=FileBytes(data, 0o600), expected_destination=prior)
        return FileBytes(data, 0o600)

    @staticmethod
    def _tip(state, bundle):
        return {"candidate": bundle.identity, "revision": state["revision"]}

    @staticmethod
    def _capacity(items):
        if len(items) >= HISTORY_LIMIT:
            raise CustomerError("admission-limit", "Private history admission limit reached")

    def handle(self, frame: bytes) -> bytes:
        try:
            request = fields(decode(frame), {"version", "method", "params"})
            if type(request["version"]) is not int or request["version"] != 1 or type(request["method"]) is not str:
                raise CustomerError()
            with OwnedDirectory(self._root, limits=STATE_LIMITS) as owned, owned.exclusive_lock("editor.lock"):
                state, bundle, raw = self._load(owned)
                if state["pending"] is not None and request["method"] not in ("status", "reconcile"):
                    raise CustomerError("reconciliation-required", "A shell edit requires reconciliation")
                result = self._dispatch(request["method"], request["params"], owned, state, bundle, raw)
            return encode({"version": 1, "ok": True, "result": result, "error": None})
        except CustomerError as error:
            return encode({"version": 1, "ok": False, "result": None,
                           "error": {"code": error.code, "message": error.message}})
        except BundleError:
            return encode({"version": 1, "ok": False, "result": None,
                           "error": {"code": "invalid-source", "message": "Source inventory refused"}})
        except Exception:
            # Internal exceptions may contain host paths, configuration or native
            # diagnostics; none is part of the candidate-facing protocol.
            return encode({"version": 1, "ok": False, "result": None,
                           "error": {"code": "operation-refused", "message": "Operation unavailable; no public authority issued"}})

    def _dispatch(self, method, params, owned, state, bundle, raw):
        if method == "status":
            fields(params, ())
            return {**self._tip(state, bundle), "pending_shell": state["pending"] is not None,
                    "files": [{"path": e.path, "size": len(e.data), "executable": e.executable} for e in bundle.entries]}
        if method == "read":
            fields(params, {"path"})
            path = params["path"]
            self._bundle((SourceEntry(path, b""),))
            entry = next((e for e in bundle.entries if e.path == path), None)
            if entry is None:
                raise CustomerError("missing-file", "Source file is absent")
            return {"path": path, "data": b64(entry.data), "executable": entry.executable}
        if method in ("put", "delete", "shell"):
            names = {"expected_revision", "path", "data", "executable"} if method == "put" else {"expected_revision", "path"} if method == "delete" else {"expected_revision", "script", "paths"}
            fields(params, names)
            if type(params["expected_revision"]) is not int or params["expected_revision"] != state["revision"]:
                raise CustomerError("stale-editor", "Editor revision changed")
            if method == "shell":
                return self._shell(params, owned, state, bundle, raw)
            path = params["path"]
            self._bundle((SourceEntry(path, b""),))
            entries = {e.path: e for e in bundle.entries}
            if method == "put":
                if type(params["executable"]) is not bool:
                    raise CustomerError()
                entries[path] = SourceEntry(path, un64(params["data"], self._limits.max_file_bytes), params["executable"])
            elif path not in entries:
                raise CustomerError("missing-file", "Source file is absent")
            else:
                del entries[path]
            fresh = self._bundle(entries.values())
            state["revision"] += 1
            state["bundle"] = json.loads(fresh.encoded)
            self._save(owned, state, raw)
            return self._tip(state, fresh)
        if method == "freeze":
            fields(params, ())
            self._validate_source(bundle.encoded)
            if bundle.identity not in state["frozen"]:
                self._capacity(state["frozen"])
            cid = self._runtime.freeze(bundle.encoded)
            if cid != bundle.identity:
                raise CustomerError("operation-refused", "Frozen identity differs")
            state["frozen"][cid] = state["revision"]
            self._save(owned, state, raw)
            return self._tip(state, bundle)
        if method == "evaluate":
            fields(params, {"candidate"})
            cid = identifier(params["candidate"], CID)
            if cid != bundle.identity or state["frozen"].get(cid) != state["revision"]:
                raise CustomerError("stale-editor", "Freeze the current editing tip first")
            self._capacity(state["evaluations"])
            self._validate_source(bundle.encoded)
            result = self._runtime.evaluate(cid)
            if type(result) is not dict or type(result.get("deliverable")) is not bool:
                raise CustomerError()
            receipt = identifier(result.get("receipt_id"))
            decision = public_decision(result.get("decision"))
            if receipt in state["evaluations"]:
                raise CustomerError()
            state["evaluations"][receipt] = {"candidate": cid, "revision": state["revision"]}
            self._save(owned, state, raw)
            return {"receipt_id": receipt, "decision": decision, "deliverable": result["deliverable"]}
        if method == "progress":
            fields(params, {"previous_receipt", "current_receipt"})
            for key in params:
                if identifier(params[key]) not in state["evaluations"]:
                    raise CustomerError()
            current = state["evaluations"][params["current_receipt"]]
            if current != {"candidate": bundle.identity, "revision": state["revision"]}:
                raise CustomerError("stale-editor", "Current progress evidence is stale")
            result = self._runtime.progress(params["previous_receipt"], params["current_receipt"])
            fields(result, {"v", "progress_allowed", "metrics_checked"})
            if type(result["v"]) is not int or result["v"] != 1 or any(type(result[key]) is not bool for key in ("progress_allowed", "metrics_checked")):
                raise CustomerError()
            return result
        if method == "deliver":
            fields(params, {"candidate", "receipt"})
            cid, receipt = identifier(params["candidate"], CID), identifier(params["receipt"])
            if cid != bundle.identity or state["evaluations"].get(receipt) != {"candidate": cid, "revision": state["revision"]}:
                raise CustomerError("stale-editor", "Delivery requires the current evaluated editing tip")
            self._capacity(state["deliveries"])
            self._validate_source(bundle.encoded)
            delivery = identifier(self._runtime.deliver(cid, receipt))
            if delivery in state["deliveries"]:
                raise CustomerError()
            state["deliveries"].append(delivery)
            self._save(owned, state, raw)
            return {"delivery_id": delivery}
        if method == "read_delivery":
            fields(params, {"delivery"})
            delivery = identifier(params["delivery"])
            if delivery not in state["deliveries"]:
                raise CustomerError()
            return {"files": self._payload(self._runtime.read_delivery(delivery))}
        if method == "reconcile":
            fields(params, ())
            if state["pending"] is not None:
                from host.executor import reconcile
                pending = state["pending"]
                profile = self._pending_profile(pending)
                # Creating an absent registered ledger cannot launch work.
                owned.mkdirs("jobs/" + pending["q"] + "/ledger")
                reconcile(profile, self._root / "jobs" / pending["q"] / "ledger")
                state["pending"] = None
                raw = self._save(owned, state, raw)
            self._runtime.reconcile()
            return {"reconciled": True, "pending_shell": False}
        raise CustomerError("unknown-method", "Method is not available")

    def _payload(self, value):
        if type(value) is not dict or len(value) > self._limits.max_files + 2:
            raise CustomerError()
        result, total = {}, 0
        for path, entry in value.items():
            if path in ("receipt.json", "terminal.json"):
                continue
            if type(path) is not str or not (path.startswith("source/") or path.startswith("artifacts/")):
                raise CustomerError()
            fields(entry, {"data", "mode"})
            if type(entry["mode"]) is not int or entry["mode"] not in (0o644, 0o755):
                raise CustomerError()
            data = un64(entry["data"], self._limits.max_file_bytes)
            total += len(data)
            if total > self._limits.max_total_bytes:
                raise CustomerError()
            # Path validation is filesystem independent; these are payload names,
            # not destinations. No operator metadata is projected.
            build_bundle((SourceEntry(path, b""),), limits=self._limits)
            result[path] = {"data": b64(data), "mode": entry["mode"]}
        build_bundle((SourceEntry(path, b"", item["mode"] == 0o755) for path, item in result.items()), limits=self._limits)
        return result

    def _pending_profile(self, pending):
        from host.executor_profile import canonical, decode_profile
        profile = decode_profile(canonical(pending["profile"]))
        if replace(profile, probes=self._profile.probes) != self._profile or len(profile.probes) != 1:
            raise CustomerError()
        probe = profile.probes[0]
        if (probe.probe_id != "edit" or probe.artifact_root != "customer-output-" + pending["q"]
                or len(probe.argv) != 5 or probe.argv[:4] != ("/bin/sh", "-c", BOOTSTRAP, "customer-edit")):
            raise CustomerError()
        return profile

    def _shell(self, params, owned, state, bundle, raw):
        from host.executor import execute
        from host.executor_profile import Probe, canonical, encode_profile, profile_identity, sha
        script, paths = params["script"], params["paths"]
        if type(script) is not str or "\x00" in script or len(script.encode("utf-8")) > 65536 or type(paths) is not list:
            raise CustomerError()
        expected = self._bundle(SourceEntry(path, b"") for path in paths)
        lim = self._profile.limits
        def inodes(entries):
            files = {e.path for e in entries}
            dirs = {"/".join(path.split("/")[:i]) for path in files for i in range(1, len(path.split("/")))}
            return len(files) + len(dirs)
        if (inodes(expected.entries) > lim.output_inodes or inodes(bundle.entries) > lim.output_inodes
                or sum(len(e.data) for e in bundle.entries) > lim.output_bytes):
            raise CustomerError("edit-limit", "Shell source or result inventory exceeds the fixed profile")
        self._validate_source(bundle.encoded)
        self._capacity(state["jobs"])
        q = uuid.uuid4().hex
        profile = replace(self._profile, probes=(Probe("edit", ("/bin/sh", "-c", BOOTSTRAP, "customer-edit", script),
                                                     "customer-output-" + q, tuple(e.path for e in expected.entries)),))
        state["jobs"].append(q)
        state["pending"] = {"q": q, "profile": json.loads(encode_profile(profile)),
                            "candidate": bundle.identity, "revision": state["revision"]}
        raw = self._save(owned, state, raw)
        base = "jobs/" + q
        owned.mkdirs(base + "/ledger")
        owned.mkdirs(base + "/published")
        owned.write_new(base + "/request.json", canonical(state["pending"]), mode=0o600)
        result = execute(profile, bundle, "edit", self._root / base / "ledger", self._root / base / "published")
        if (result.profile_identity != profile_identity(profile) or result.source_identity != bundle.identity or result.probe_id != "edit"
                or type(result.stdout) is not bytes or len(result.stdout) > lim.stdout_bytes
                or type(result.stderr) is not bytes or len(result.stderr) > lim.stderr_bytes):
            raise CustomerError()
        if result.infrastructure_status != "ok":
            raise CustomerError("reconciliation-required", "Shell infrastructure requires reconciliation")
        applied = False
        if result.child_exit == 0:
            if result.missing or tuple(a.path for a in result.artifacts) != tuple(e.path for e in expected.entries):
                raise CustomerError("reconciliation-required", "Shell result inventory was refused")
            if any(sha(a.data) != a.sha256 for a in result.artifacts):
                raise CustomerError()
            fresh = self._bundle(SourceEntry(a.path, a.data, a.executable) for a in result.artifacts)
            state["revision"] += 1
            state["bundle"] = json.loads(fresh.encoded)
            bundle, applied = fresh, True
        state["pending"] = None
        self._save(owned, state, raw)
        return {**self._tip(state, bundle), "applied": applied, "stdout": b64(result.stdout), "stderr": b64(result.stderr),
                "child_exit": result.child_exit, "infrastructure_status": "ok"}
