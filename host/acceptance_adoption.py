"""Durable metadata-only acceptance adoption; never invoke or retry record.

Requires the connected runtime's trusted native inspection, protocol capture,
and supervisor-closure authority. Pending operations dispatch before ordinary
live-O observation. Existing Session integration hooks are supplied separately.
"""

from __future__ import annotations

import os
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

from host import session as s
from host import session_transaction as tx
from host.acceptance_evidence import (
    AcceptanceError, MAX_METADATA, canonical, classify_acceptance, decode,
    digest, fields, require_hash, require_id, validate_request,
)
from host.bundle import BundleError
from host.git_identity import GitIdentityError, construct_assembly, verify_active_assembly, verify_repository_policy
from host.git_inventory import verify_git_layout
from host.initial_seed import _index_bytes
from host.operator import decode_operator, validate_candidate
from host.storage import FileBytes, StorageError


INTENT = ".vise-host/intents/acceptance.json"
RETAINED = ".vise-host/acceptances"
CURRENT = ".vise-host/session.json"
PHASES = ("REGISTERED", "OBSERVING", "ADOPTING", "CLEANUP")


def _checkpoint(label):
    """Internal interruption seam; production performs no work."""


def _paths(owned):
    return {entry.path: entry for entry in owned.walk(max_entries=1_000_000)}


def _read(owned, path):
    value = owned.read_file(path, max_bytes=MAX_METADATA)
    if value.mode != 0o600:
        raise s.SessionError("acceptance metadata mode differs: " + path)
    return value.data


def _base(q):
    return RETAINED + "/" + require_id(q)


def _intent(request, phase):
    return {"version": 1, "operation": "acceptance", "phase": phase, "q": request["q"],
            "session_id": request["session_id"], "request": digest(canonical(request)),
            "evidence": _base(request["q"]), "recovery": ".vise-host/recovery/" + request["q"]}


def _exclusive_intent(owned, *, pending):
    allowed = {INTENT, INTENT + ".new"} if pending else set()
    for path in _paths(owned):
        if path == ".vise-host/intent.json" or path.startswith(".vise-host/intents/") and path not in allowed:
            raise s.SessionError("conflicting or unsupported operation intent")


def request_for(session, *, q, reviewed_lock_sha256, approval, scope, invocation, bindings):
    """Construct internal request bytes; this does not confer operator approval."""
    return validate_request({"version": 1, "q": q, "session_id": session.session_id,
        "prior": decode(tx._state(session)), "evaluated_commit": session.assembly.commit,
        "reviewed_lock_sha256": reviewed_lock_sha256, "approval": approval,
        "command": ["record", "--accept", reviewed_lock_sha256, "--json"],
        "scope": scope, "invocation": invocation, "bindings": bindings})


def register_request(session, request):
    """Persist ownership/request under lock before a separate runner may launch."""
    try:
        validate_request(request)
        with s._locked_storage(session.root) as owned:
            _exclusive_intent(owned, pending=False)
            s._refresh(session, owned)
            if request["prior"] != decode(tx._state(session)):
                raise s.SessionError("acceptance request prior state differs")
            base = _base(request["q"])
            paths = _paths(owned)
            if base in paths or ".vise-host/outcomes/" + request["q"] in paths:
                raise s.SessionError("acceptance Q was already used")
            tx._atomic(owned, INTENT, canonical(_intent(request, "REGISTERED")), None)
            _checkpoint("after-ownership-intent")
            owned.mkdirs(base)
            tx._atomic(owned, base + "/request.json", canonical(request), None)
            _checkpoint("after-request-publication")
    except (AcceptanceError, BundleError, GitIdentityError, StorageError, OSError) as error:
        raise s.SessionError("acceptance registration is invalid") from error


def _request(owned, q):
    request = validate_request(decode(_read(owned, _base(q) + "/request.json")))
    if request["q"] != q:
        raise s.SessionError("acceptance request path differs")
    return request


def _pending(owned):
    _exclusive_intent(owned, pending=True)
    value = decode(_read(owned, INTENT))
    fields(value, {"version", "operation", "phase", "q", "session_id", "request", "evidence", "recovery"})
    request = _request(owned, require_id(value["q"]))
    if (type(value["version"]) is not int or value["phase"] not in PHASES
            or value != _intent(request, value["phase"])):
        raise s.SessionError("acceptance ownership intent differs")
    return value, request


def _prior(live, owned, request):
    prior = tx._side(live, owned, request["prior"])
    if prior.session_id != request["session_id"] or prior.assembly.commit != request["evaluated_commit"]:
        raise s.SessionError("acceptance prior/session binding differs")
    return prior


def _adoption(request, evidence, observation, prior, requested):
    return {"version": 1, "q": request["q"], "request": digest(canonical(request)),
            "observation": digest(canonical(evidence)), "prior": decode(tx._state(prior)),
            "requested": decode(tx._state(requested)), "generation": observation.generation,
            "record_outcome": observation.outcome, "lock_sha256": observation.lock_sha256,
            "receipt": None if observation.receipt is None else digest(observation.receipt),
            "index_sha256": digest(_index_bytes(tx._entries(requested)))}


def _context(live, owned, request):
    prior = _prior(live, owned, request)
    base = _base(request["q"])
    evidence = decode(_read(owned, base + "/observation.json"))
    fields(evidence, {"version", "request", "observed_operator", "quiescence", "inspection", "capture"})
    observed = decode_operator(s._load_envelope(owned, evidence["observed_operator"]))
    observation, operator = classify_acceptance(prior.operator, observed, request, evidence)
    validate_candidate(prior.candidate, operator)
    s._validate_host_operator(operator)
    if s._load_envelope(owned, operator.identity) != operator.encoded:
        raise s.SessionError("adoption requested envelope is absent or changed")
    assembly = s._compute_historical_identity(prior.candidate, operator, prior.bootstrap, prior.identity)
    requested = replace(prior, operator=operator, assembly=assembly)
    adoption = _adoption(request, evidence, observation, prior, requested)
    if _read(owned, base + "/adoption.json") != canonical(adoption):
        raise s.SessionError("retained adoption binding differs")
    return prior, requested, observation, adoption


def _terminal(request, adoption, prior, requested):
    return {"operation": "acceptance", "phase": "complete", "q": request["q"],
            "prior": s._identity_dict(prior.assembly), "requested": s._identity_dict(requested.assembly),
            "generation": adoption["generation"], "record_outcome": adoption["record_outcome"],
            "lock_sha256": adoption["lock_sha256"], "request": adoption["request"],
            "adoption": digest(canonical(adoption)), "observation": adoption["observation"],
            "receipt": adoption["receipt"]}


def validate_terminal(value):
    """Closed branch called by Session's existing chronology validator hook."""
    fields(value, {"operation", "phase", "q", "prior", "requested", "generation", "record_outcome",
                   "lock_sha256", "request", "adoption", "observation", "receipt"})
    require_id(value["q"])
    if (value["operation"] != "acceptance" or value["phase"] != "complete"
            or value["generation"] not in ("prior", "reviewed-next")
            or value["record_outcome"] not in ("unknown", "known-success", "known-failure")):
        raise s.SessionError("acceptance terminal values differ")
    for key in ("lock_sha256", "request", "adoption", "observation"):
        require_hash(value[key])
    if value["receipt"] is not None:
        require_hash(value["receipt"])
    if value["record_outcome"] != "unknown" and value["receipt"] is None:
        raise s.SessionError("known native outcome lacks retained receipt")
    for key in ("prior", "requested"):
        s._require_record_identity(value[key])
    old, new = value["prior"], value["requested"]
    if old["candidate"] != new["candidate"] or old["bootstrap"] != new["bootstrap"]:
        raise s.SessionError("acceptance terminal changes C or bootstrap")
    if (value["generation"] == "prior") != (old == new):
        raise s.SessionError("acceptance terminal generation/identity differs")


def validate_history(data):
    seen = {}
    for line in data.splitlines(keepends=True):
        value = decode(line)
        if type(value) is dict and value.get("operation") == "acceptance":
            validate_terminal(value)
        else:
            s._validate_json_lines(line)
        q = value["q"]
        if q in seen and seen[q] != line:
            raise s.SessionError("chronology Q conflicts")
        seen[q] = line
    return seen


def retained_paths(owned, live, *, active_q=None):
    """Validate every retained acceptance item; return only exact registrations."""
    paths = _paths(owned)
    files, directories = set(), set()
    if RETAINED not in paths:
        return files, directories
    directories.add(RETAINED)
    qs = set()
    for path, entry in paths.items():
        if not path.startswith(RETAINED + "/"):
            continue
        parts = path.removeprefix(RETAINED + "/").split("/")
        require_id(parts[0])
        qs.add(parts[0])
        if len(parts) == 1 and entry.directory:
            directories.add(path)
        elif len(parts) == 2 and not entry.directory and parts[1] in ("request.json", "observation.json", "adoption.json"):
            files.add(path)
        else:
            raise s.SessionError("unregistered retained acceptance item")
        if entry.mode != (0o700 if entry.directory else 0o600):
            raise s.SessionError("retained acceptance mode differs")
    for q in qs:
        request = _request(owned, q)
        _prior(live, owned, request)
        base = _base(q)
        if q == active_q and base + "/adoption.json" not in paths:
            if base + "/observation.json" in paths:
                # A complete observation without its adoption remains a refusal
                # until the trusted sealer supplies the same retained evidence.
                decode(_read(owned, base + "/observation.json"))
            continue
        prior, requested, _, adoption = _context(live, owned, request)
        if q != active_q:
            expected = canonical(_terminal(request, adoption, prior, requested))
            if _read(owned, ".vise-host/outcomes/" + q) != expected:
                raise s.SessionError("retained acceptance terminal differs")
    return files, directories


def _registered(value, adoption, requested):
    root = value["recovery"]
    return {root + "/manifest.json": FileBytes(canonical(adoption), 0o600),
            root + "/index": FileBytes(_index_bytes(tx._entries(requested)), 0o600)}


def _layout(owned, value, prior, requested, adoption, *, preparing=False):
    paths = _paths(owned)
    files, directories = retained_paths(owned, prior, active_q=value["q"])
    files.update({INTENT, INTENT + ".new"})
    staged = _registered(value, adoption, requested)
    files.update(staged)
    files.update(path + ".new" for path in staged)
    directories.add(value["recovery"])
    outcome = ".vise-host/outcomes/" + value["q"]
    files.update({CURRENT + ".new", outcome + ".new"})
    s._validate_observed_paths(owned, requested.candidate.entries, requested.operator.files,
                               registered_files=files, registered_directories=directories)
    s._observe_entries(owned, tx._entries(requested))
    expected_next = {"REGISTERED": "OBSERVING", "OBSERVING": "ADOPTING", "ADOPTING": "CLEANUP"}.get(value["phase"])
    if INTENT + ".new" in paths:
        if expected_next is None or not canonical(dict(value, phase=expected_next)).startswith(_read(owned, INTENT + ".new")):
            raise s.SessionError("acceptance phase stage differs")
    for path, expected in staged.items():
        if path in paths and owned.read_file(path, max_bytes=len(expected.data)) != expected:
            raise s.SessionError("acceptance staging bytes differ")
        if path + ".new" in paths:
            if not preparing or path in paths or not expected.data.startswith(_read(owned, path + ".new")):
                raise s.SessionError("acceptance preparation stage differs")
        if not preparing and value["phase"] != "CLEANUP" and path not in paths:
            raise s.SessionError("required acceptance metadata staging is missing")
    if value["recovery"] in paths and paths[value["recovery"]].mode != 0o700:
        raise s.SessionError("acceptance recovery mode differs")
    lock = ".git/index.lock"
    if lock in paths:
        target = staged[value["recovery"] + "/index"]
        actual = owned.read_file(lock, max_bytes=len(target.data))
        if value["phase"] != "ADOPTING" or actual.mode != target.mode or not target.data.startswith(actual.data):
            raise s.SessionError("acceptance index lock is not a registered prefix")

    class Layout:
        def walk(self, **kwargs):
            return tuple(entry for entry in owned.walk(**kwargs) if entry.path != lock)

        def read_file(self, *args, **kwargs):
            return owned.read_file(*args, **kwargs)

    verify_git_layout(Layout())
    verify_repository_policy(prior.root)
    history = _read(owned, tx.CHRONOLOGY)
    boundary = history.rfind(b"\n") + 1
    seen = validate_history(history[:boundary])
    terminal = canonical(_terminal(_request(owned, value["q"]), adoption, prior, requested))
    if value["q"] in seen and seen[value["q"]] != terminal:
        raise s.SessionError("acceptance terminal Q conflicts")
    for path, entry in paths.items():
        if path.startswith(".vise-host/outcomes/") and not entry.directory:
            other_q = path.removeprefix(".vise-host/outcomes/")
            wanted = terminal if other_q == value["q"] else seen.get(other_q)
            if wanted is None or _read(owned, path) != wanted:
                raise s.SessionError("retained outcome differs from authenticated chronology")
    if history[boundary:]:
        if outcome not in paths or _read(owned, outcome) != terminal or not terminal.startswith(history[boundary:]):
            raise s.SessionError("torn acceptance chronology lacks durable authority")
    for path, expected in ((CURRENT, tx._state(requested)), (outcome, terminal)):
        if path + ".new" in paths:
            if (value["phase"] != "ADOPTING" or not expected.startswith(_read(owned, path + ".new"))
                    or path in paths and _read(owned, path) == expected):
                raise s.SessionError("acceptance publication stage differs")
    if outcome in paths or outcome + ".new" in paths or value["phase"] == "CLEANUP":
        if _read(owned, CURRENT) != tx._state(requested):
            raise s.SessionError("acceptance terminal precedes requested current")
    if value["phase"] == "CLEANUP" and outcome not in paths:
        raise s.SessionError("acceptance cleanup lacks durable terminal")
    if INTENT + ".new" in paths:
        if expected_next == "ADOPTING" and (not set(staged).issubset(paths)
                or any(path + ".new" in paths for path in staged)):
            raise s.SessionError("adoption phase stage precedes complete metadata staging")
        if expected_next == "CLEANUP" and (outcome not in paths or seen.get(value["q"]) != terminal):
            raise s.SessionError("cleanup phase stage precedes durable terminal/chronology")
    return staged


def seal_observation(root: Path, *, git, observed, evidence):
    """Internal trusted runner only: retain one closed native observation."""
    try:
        with s._locked_storage(root) as owned:
            value, request = _pending(owned)
            if value["phase"] != "REGISTERED":
                raise s.SessionError("acceptance observation is already sealed")
            live = s._load_session(root, git, owned, pending=True)
            prior = _prior(live, owned, request)
            if _read(owned, CURRENT) != tx._state(prior):
                raise s.SessionError("acceptance current changed before observation")
            observation, operator = classify_acceptance(prior.operator, observed, request, evidence)
            validate_candidate(prior.candidate, operator)
            s._validate_host_operator(operator)
            requested = replace(prior, operator=operator,
                assembly=s._compute_historical_identity(prior.candidate, operator, prior.bootstrap, prior.identity))
            files, directories = retained_paths(owned, prior, active_q=value["q"])
            files.add(INTENT)
            s._validate_observed_paths(owned, prior.candidate.entries, observed.files,
                                       registered_files=files, registered_directories=directories)
            s._observe_entries(owned, (*prior.candidate.entries, *observed.files))
            verify_git_layout(owned)
            verify_active_assembly(root, git=git, identity=prior.identity, expected=prior.assembly)
            s._store_envelope(owned, observed.identity, observed.encoded)
            s._store_envelope(owned, operator.identity, operator.encoded)
            base = _base(value["q"])
            for name, content in (("observation.json", canonical(evidence)),
                                  ("adoption.json", canonical(_adoption(request, evidence, observation, prior, requested)))):
                path = base + "/" + name
                if path in _paths(owned):
                    if _read(owned, path) != content:
                        raise s.SessionError("sealed acceptance evidence substitution")
                else:
                    tx._atomic(owned, path, content, None)
                _checkpoint("after-" + name)
            return observation
    except (AcceptanceError, BundleError, GitIdentityError, StorageError, OSError) as error:
        raise s.SessionError("acceptance observation is invalid") from error


def _transition(owned, value, phase):
    fresh = dict(value, phase=phase)
    tx._atomic(owned, INTENT, canonical(fresh), canonical(value))
    _checkpoint("after-phase:" + phase)
    return fresh


def _append(owned, terminal):
    raw = canonical(terminal)
    if _read(owned, ".vise-host/outcomes/" + terminal["q"]) != raw:
        raise s.SessionError("acceptance chronology lacks durable terminal")
    data = _read(owned, tx.CHRONOLOGY)
    boundary = data.rfind(b"\n") + 1
    seen = validate_history(data[:boundary])
    if terminal["q"] in seen:
        if seen[terminal["q"]] != raw or data[boundary:]:
            raise s.SessionError("acceptance chronology conflicts")
        return
    if not raw.startswith(data[boundary:]):
        raise s.SessionError("acceptance torn chronology differs")
    suffix = raw[len(data[boundary:]):]
    with owned._parent(tx.CHRONOLOGY) as (parent, name):
        before = owned._regular_at(parent, name)
        fd = os.open(name, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, dir_fd=parent)
        try:
            if owned._stamp(before) != owned._stamp(os.fstat(fd)):
                raise s.SessionError("acceptance chronology changed before append")
            while suffix:
                written = os.write(fd, suffix)
                if written <= 0:
                    raise s.SessionError("acceptance chronology write made no progress")
                suffix = suffix[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(parent)


def _ordered_git(owned, prior, requested):
    actual = tx._git_pair(prior, requested)
    current = _read(owned, CURRENT)
    if current not in (tx._state(prior), tx._state(requested)):
        raise s.SessionError("acceptance current is outside registered identities")
    if current == tx._state(requested) and (actual.head, actual.index_tree) != (requested.assembly.commit, requested.assembly.tree):
        raise s.SessionError("acceptance current precedes index/HEAD")
    if CURRENT + ".new" in _paths(owned) and (actual.head, actual.index_tree) != (
            requested.assembly.commit, requested.assembly.tree):
        raise s.SessionError("acceptance current stage precedes index/HEAD")
    side = requested if actual.index_tree == requested.assembly.tree else prior
    tx._validate_index(owned, ".git/index", prior, side)
    return actual, current


def reconcile_acceptance(root: Path, *, git, q=None, _owned=None):
    """Reconcile retained authority without resupplying O or invoking record."""
    try:
        with (nullcontext(_owned) if _owned is not None else s._locked_storage(root)) as owned:
            paths = _paths(owned)
            if INTENT not in paths:
                _exclusive_intent(owned, pending=False)
                request = _request(owned, require_id(q))
                live = s._load_session(root, git, owned, pending=True)
                prior, requested, observation, adoption = _context(live, owned, request)
                terminal = _terminal(request, adoption, prior, requested)
                if _read(owned, ".vise-host/outcomes/" + q) != canonical(terminal):
                    raise s.SessionError("acceptance lacks terminal evidence")
                retained_paths(owned, live)
                if validate_history(_read(owned, tx.CHRONOLOGY)).get(q) != canonical(terminal):
                    raise s.SessionError("acceptance terminal chronology differs")
                files, directories = retained_paths(owned, live)
                s._validate_observed_paths(owned, live.candidate.entries, live.operator.files,
                                           registered_files=files, registered_directories=directories)
                s._observe_entries(owned, tx._entries(live))
                verify_git_layout(owned)
                verify_active_assembly(root, git=git, identity=live.identity, expected=live.assembly)
                if git.run(("status", "--porcelain=v1", "-z", "--untracked-files=all"), root=root):
                    raise s.SessionError("current session is not clean after retained acceptance")
                return observation
            value, request = _pending(owned)
            if q is not None and q != value["q"]:
                raise s.SessionError("pending acceptance Q differs")
            live = s._load_session(root, git, owned, pending=True)
            prior, requested, observation, adoption = _context(live, owned, request)
            terminal = _terminal(request, adoption, prior, requested)
            preparing = value["phase"] in ("REGISTERED", "OBSERVING")
            staged = _layout(owned, value, prior, requested, adoption, preparing=preparing)
            actual, current = _ordered_git(owned, prior, requested)
            if preparing:
                if current != tx._state(prior) or (actual.head, actual.index_tree) != (prior.assembly.commit, prior.assembly.tree):
                    raise s.SessionError("acceptance preparation requires prior Git/current")
                if value["phase"] == "REGISTERED":
                    value = _transition(owned, value, "OBSERVING")
                owned.mkdirs(value["recovery"])
                for path, content in staged.items():
                    if path not in _paths(owned):
                        tx._atomic(owned, path, content.data, None, allow_partial=True)
                        _checkpoint("after-stage:" + path.rsplit("/", 1)[1])
                _layout(owned, value, prior, requested, adoption)
                value = _transition(owned, value, "ADOPTING")
            if value["phase"] == "ADOPTING":
                _layout(owned, value, prior, requested, adoption)
                actual, current = _ordered_git(owned, prior, requested)
                constructed = construct_assembly(root, git=git, identity=prior.identity, bootstrap=prior.bootstrap,
                                                 candidate=requested.candidate, operator=requested.operator)
                if constructed != requested.assembly:
                    raise s.SessionError("acceptance constructed identity differs")
                _checkpoint("after-objects")
                stage = value["recovery"] + "/index"
                tx._validate_index(owned, stage, prior, requested)
                target = staged[stage]
                lock = ".git/index.lock"
                if actual.index_tree != requested.assembly.tree:
                    original = owned.read_file(".git/index", max_bytes=s._ENVELOPE_LIMIT)
                    if lock in _paths(owned):
                        partial = owned.read_file(lock, max_bytes=len(target.data))
                        owned.remove_expected(lock, partial)
                    owned.write_new(lock, target.data, mode=target.mode)
                    owned.move_expected(lock, ".git/index", expected_source=target, expected_destination=original)
                elif lock in _paths(owned):
                    owned.remove_expected(lock, owned.read_file(lock, max_bytes=len(target.data)))
                _checkpoint("after-index")
                if actual.head != requested.assembly.commit:
                    git.run(("update-ref", "HEAD", requested.assembly.commit, prior.assembly.commit),
                            root=root, write=True, commit_identity=prior.identity)
                _checkpoint("after-head")
                s._observe_entries(owned, tx._entries(requested))
                verify_active_assembly(root, git=git, identity=prior.identity, expected=requested.assembly)
                if git.run(("status", "--porcelain=v1", "-z", "--untracked-files=all"), root=root):
                    raise s.SessionError("adopted acceptance generation is not clean")
                if current != tx._state(requested):
                    tx._atomic(owned, CURRENT, tx._state(requested), current)
                _checkpoint("after-current")
                outcome = ".vise-host/outcomes/" + value["q"]
                if outcome not in _paths(owned):
                    tx._atomic(owned, outcome, canonical(terminal), None, allow_partial=True)
                elif _read(owned, outcome) != canonical(terminal):
                    raise s.SessionError("acceptance terminal substitution")
                _checkpoint("after-outcome")
                _append(owned, terminal)
                value = _transition(owned, value, "CLEANUP")
            _layout(owned, value, prior, requested, adoption)
            if _read(owned, CURRENT) != tx._state(requested):
                raise s.SessionError("acceptance cleanup current differs")
            verify_active_assembly(root, git=git, identity=prior.identity, expected=requested.assembly)
            _append(owned, terminal)
            for path, expected in staged.items():
                if path in _paths(owned):
                    owned.remove_expected(path, expected)
                    _checkpoint("after-cleanup:" + path.rsplit("/", 1)[1])
            if value["recovery"] in _paths(owned):
                owned.remove_empty_directory(value["recovery"])
            owned.remove_expected(INTENT, FileBytes(canonical(value), 0o600))
            return observation
    except (AcceptanceError, BundleError, GitIdentityError, StorageError, OSError) as error:
        raise s.SessionError("acceptance retained authority is invalid") from error
