"""Internal acceptance evidence. Trusted runner attestations are not public authority.

No process is launched here. The caller must already have closed its owned
supervisor and receipt-ingestion fence and validated the native public protocol.
This layer binds those retained facts to one request and independently classifies
the exact observed generation. An arbitrary caller dictionary grants no authority.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass

from host.acceptance_generation import AcceptanceGenerationError, classify_generation
from host.operator import OperatorGeneration, build_operator


MAX_METADATA = 4 * 1024 * 1024
MAX_STREAM = 1024 * 1024
MAX_INSPECTION = 1024 * 1024
HASH = re.compile(r"sha256:[0-9a-f]{64}\Z")
ID = re.compile(r"[0-9a-f]{32}\Z")


class AcceptanceError(ValueError):
    pass


@dataclass(frozen=True)
class AcceptanceObservation:
    generation: str
    outcome: str
    lock_sha256: str
    receipt: bytes | None


def digest(data):
    if type(data) is not bytes:
        raise AcceptanceError("digest requires exact bytes")
    return "sha256:" + hashlib.sha256(data).hexdigest()


def canonical(value):
    try:
        raw = (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise AcceptanceError("host evidence cannot be encoded") from error
    if len(raw) > MAX_METADATA:
        raise AcceptanceError("host evidence exceeds metadata bound")
    return raw


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise AcceptanceError("duplicate evidence key")
        value[key] = item
    return value


def _nonfinite(_):
    raise AcceptanceError("non-finite evidence number")


def decode(raw, *, native=False, limit=MAX_METADATA):
    if type(raw) is not bytes or len(raw) > limit:
        raise AcceptanceError("evidence byte type or bound differs")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_nonfinite)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise AcceptanceError("evidence JSON is malformed") from error
    if not native and canonical(value) != raw:
        raise AcceptanceError("host evidence is not canonical")
    return value


def fields(value, expected):
    if type(value) is not dict or set(value) != set(expected):
        raise AcceptanceError("evidence fields differ")


def require_hash(value):
    if type(value) is not str or HASH.fullmatch(value) is None:
        raise AcceptanceError("evidence hash is invalid")
    return value


def require_id(value):
    if type(value) is not str or ID.fullmatch(value) is None:
        raise AcceptanceError("evidence controller identifier is invalid")
    return value


def bytes_field(value, *, limit=MAX_STREAM):
    if type(value) is not str or len(value) > (limit + 2) // 3 * 4:
        raise AcceptanceError("retained stream bound differs")
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError as error:
        raise AcceptanceError("retained stream is not base64") from error
    if len(raw) > limit or base64.b64encode(raw).decode() != value:
        raise AcceptanceError("retained stream is not canonical bounded base64")
    return raw


def validate_request(value):
    fields(value, {"version", "q", "session_id", "prior", "evaluated_commit", "reviewed_lock_sha256",
                   "approval", "command", "scope", "invocation", "bindings"})
    if type(value["version"]) is not int or value["version"] != 1:
        raise AcceptanceError("acceptance request version differs")
    for key in ("q", "session_id", "invocation"):
        require_id(value[key])
    require_hash(value["reviewed_lock_sha256"])
    require_hash(value["approval"])
    fields(value["bindings"], {"judge", "judge_build", "bridge", "policy", "environment"})
    for item in value["bindings"].values():
        require_hash(item)
    if value["command"] != ["record", "--accept", value["reviewed_lock_sha256"], "--json"]:
        raise AcceptanceError("only the registered full exact-digest record command is supported")
    scope = value["scope"]
    if (type(scope) is not list or len(scope) > 10_000
            or any(type(item) is not str or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", item) is None for item in scope)
            or scope != sorted(set(scope))):
        raise AcceptanceError("acceptance scope is not an exact sorted set")
    prior = value["prior"]
    if (type(prior) is not dict or type(prior.get("current")) is not dict
            or prior.get("session_id") != value["session_id"]
            or value["evaluated_commit"] != prior["current"].get("commit")
            or type(value["evaluated_commit"]) is not str
            or re.fullmatch(r"[0-9a-f]{40}", value["evaluated_commit"]) is None):
        raise AcceptanceError("request does not bind the evaluated prior session")
    canonical(value)
    return value


def _native_inspection(raw, request, observed):
    value = decode(raw, native=True, limit=MAX_INSPECTION)
    fields(value, {"version", "mode", "ok", "inspection", "error"})
    if (type(value["version"]) is not int or value["version"] != 1 or value["mode"] != "inspect"
            or value["ok"] is not True or value["error"] is not None):
        raise AcceptanceError("native inspector did not report aligned success")
    report = value["inspection"]
    fields(report, {"validation", "manifest_sha256", "lock_sha256", "tamper_hash", "snapshot_sha256",
                    "manifest", "probes", "metrics", "recorded_fingerprint"})
    files = {entry.path: entry for entry in observed.files}
    if (report["validation"] != "aligned" or report["lock_sha256"] != digest(files["vise.lock"].data)
            or report["manifest_sha256"] != digest(files["vise.toml"].data)):
        raise AcceptanceError("native inspector input binding differs")
    require_hash(report["tamper_hash"])
    require_hash(report["snapshot_sha256"])
    if type(report["probes"]) is not list or len(report["probes"]) > 10_000:
        raise AcceptanceError("native inspection probe collection differs")
    ids = []
    for probe in report["probes"]:
        fields(probe, {"id", "run_hash", "dependencies", "specs", "expectation"})
        ids.append(probe["id"])
        require_hash(probe["run_hash"])
        for key in ("dependencies", "specs"):
            values = probe[key]
            if type(values) is not dict or len(values) > 10_000:
                raise AcceptanceError("native inspection mapping differs")
            for path, hashed in values.items():
                if path not in files or digest(files[path].data) != hashed:
                    raise AcceptanceError("native inspection dependency/spec binding differs")
    if ids != request["scope"]:
        raise AcceptanceError("native inspected scope differs from registered full scope")
    return report


def _outcome(capture, request):
    if capture is None:
        return "unknown", None
    fields(capture, {"kind", "stdout", "stderr", "exit", "signal", "complete", "validator", "outcome"})
    stdout, stderr = bytes_field(capture["stdout"]), bytes_field(capture["stderr"])
    del stderr  # Retained evidence, never interpreted as acceptance authority.
    if capture["kind"] == "termination":
        if (type(capture["signal"]) is not int or not 1 <= capture["signal"] <= 127
                or capture["exit"] is not None or capture["outcome"] != "unknown"
                or type(capture["complete"]) is not bool or capture["validator"] is not None):
            raise AcceptanceError("termination evidence differs")
        return "unknown", canonical(capture)
    if (capture["kind"] != "result" or capture["complete"] is not True or capture["signal"] is not None
            or type(capture["exit"]) is not int or not 0 <= capture["exit"] <= 6
            or capture["validator"] != "vise-public-protocol-v1"):
        raise AcceptanceError("native receipt is not a complete trusted validated result")
    result = decode(stdout, native=True, limit=MAX_STREAM)
    if (type(result) is not dict or type(result.get("v")) is not int or result["v"] != 1
            or result.get("cmd") != "record" or type(result.get("exit")) is not int
            or result["exit"] != capture["exit"]):
        raise AcceptanceError("native receipt framing or exit binding differs")
    outcome = "known-success" if capture["exit"] == 0 else "known-failure"
    if capture["outcome"] != outcome:
        raise AcceptanceError("native receipt outcome differs")
    if outcome == "known-success" and result.get("candidate") != request["reviewed_lock_sha256"]:
        raise AcceptanceError("native successful receipt candidate differs from reviewed lock digest")
    if "lock" in result:
        require_hash(result["lock"])
    return outcome, canonical(capture)


def classify_acceptance(prior: OperatorGeneration, observed: OperatorGeneration, request, evidence):
    """Internal trusted-evidence boundary, not a candidate-facing API.

    The runner establishes quiescence, authenticates native output provenance,
    and validates full record protocol semantics before constructing evidence.
    Local checks prevent rebinding, malformed retained bytes and outcome mixing.
    """
    validate_request(request)
    if type(prior) is not OperatorGeneration or type(observed) is not OperatorGeneration:
        raise AcceptanceError("acceptance requires exact canonical operator objects")
    current = request["prior"]["current"]
    if (current.get("operator_envelope") != prior.identity
            or type(current.get("operator_generation")) is not int
            or current["operator_generation"] != prior.generation):
        raise AcceptanceError("acceptance prior operator differs from request")
    fields(evidence, {"version", "request", "observed_operator", "quiescence", "inspection", "capture"})
    if (type(evidence["version"]) is not int or evidence["version"] != 1
            or evidence["request"] != digest(canonical(request)) or evidence["observed_operator"] != observed.identity):
        raise AcceptanceError("observation request or generation binding differs")
    closure = evidence["quiescence"]
    fields(closure, {"request", "invocation", "closed"})
    if (closure["request"] != evidence["request"] or closure["invocation"] != request["invocation"]
            or closure["closed"] is not True):
        raise AcceptanceError("registered invocation writer fence is not closed")
    try:
        generation = classify_generation(prior, observed, reviewed_lock_sha256=request["reviewed_lock_sha256"],
                                         evaluated_commit=request["evaluated_commit"])
    except AcceptanceGenerationError as error:
        raise AcceptanceError("observed acceptance generation is inconsistent") from error
    _native_inspection(bytes_field(evidence["inspection"], limit=MAX_INSPECTION), request, observed)
    outcome, receipt = _outcome(evidence["capture"], request)
    requested = prior if generation.generation == "prior" else build_operator(observed.files, generation=prior.generation + 1)
    return AcceptanceObservation(generation.generation, outcome, generation.lock_sha256, receipt), requested
