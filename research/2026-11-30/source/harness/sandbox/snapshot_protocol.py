"""Signed snapshot computation for an enrolled, out-of-process VM authority."""

import base64
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import re
import sqlite3
from uuid import uuid4

from .boundary_ipc import expect_fields, read_frame, write_frame
from .execution_authority import Schema, Trust, digest, now, timestamp, utc

VERSION = "swarm-snapshot-computation/1"
COMMANDS = ("visible-pytest", "independent-booking", "global-booking")
LIMITS = {"wall_ms": 60_000, "memory_bytes": 512 * 1024**2, "process_count": 1,
          "output_bytes": 64 * 1024, "export_bytes": 128 * 1024, "export_files": 16}
REQUEST = ("version", "mission", "attempt", "nonce", "command", "snapshot", "runtime",
           "policy", "broker", "network", "limits", "previous", "issued", "expires")
OBSERVATION = ("version", "request", "runtime", "policy", "snapshot", "broker", "status",
               "exit_code", "process", "cleanup", "streams", "pytest", "artifacts")
VERDICT = ("version", "request", "observation", "snapshot", "evaluator", "accepted")
STATUSES = {"exited", "sandbox-failure", "timeout", "policy-denied", "broker-failure",
            "evidence-validation-failure"}
WIRE_LIMIT = 512 * 1024


class SnapshotFailure(RuntimeError):
    def __init__(self, kind, detail):
        self.kind = kind
        super().__init__(f"{kind}: {detail}")


class BrokerClaims:
    """Persistent nonce and operation reservation in the broker's private state."""

    def __init__(self, path, *, commands=COMMANDS):
        self.path = path
        self.commands = commands
        self._update("""CREATE TABLE IF NOT EXISTS claims(
            mission TEXT, attempt TEXT, command TEXT, nonce TEXT UNIQUE,
            PRIMARY KEY(mission, attempt, command))""", ())
        self._update("""CREATE TABLE IF NOT EXISTS broker_observations(
            mission TEXT, attempt TEXT, command TEXT, snapshot TEXT, observation TEXT,
            PRIMARY KEY(mission, attempt, command))""", ())
        self._update("""CREATE TABLE IF NOT EXISTS broker_phases(
            nonce TEXT, phase TEXT, detail BLOB)""", ())

    def _update(self, sql, values):
        from contextlib import closing

        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(sql, values)

    def __call__(self, mission, attempt, command, nonce):
        try:
            self._update("INSERT INTO claims VALUES (?, ?, ?, ?)", (mission, attempt, command, nonce))
        except sqlite3.IntegrityError as exc:
            raise SnapshotFailure("policy-denied", "snapshot dispatch already reserved") from exc

    def require_predecessor(self, request):
        from contextlib import closing

        index = self.commands.index(request["command"])
        if index == 0:
            return
        with closing(sqlite3.connect(self.path)) as db:
            previous = db.execute(
                "SELECT snapshot, observation FROM broker_observations WHERE mission=? AND attempt=? AND command=?",
                (request["mission"], request["attempt"], self.commands[index - 1]),
            ).fetchone()
        if previous != (request["snapshot"], request["previous"]):
            raise SnapshotFailure("policy-denied", "sandbox predecessor or exact snapshot not observed")

    def record_observation(self, request, observation):
        payload = observation["payload"]
        if payload["status"] == "exited" and payload["cleanup"] == {
            "job_empty": True, "workspace_disposed": True,
        }:
            self._update("INSERT INTO broker_observations VALUES (?, ?, ?, ?, ?)",
                         (request["mission"], request["attempt"], request["command"],
                          request["snapshot"], digest(observation)))

    def checkpoint(self, request, phase, detail):
        from .execution_authority import canonical
        self._update("INSERT INTO broker_phases VALUES (?, ?, ?)",
                     (request["nonce"], phase, canonical(detail)))

    def quarantined(self):
        from contextlib import closing

        with closing(sqlite3.connect(self.path)) as db:
            return [{"nonce": nonce, "phase": phase, "detail": detail.decode("utf-8")}
                    for nonce, phase, detail in db.execute("""
                SELECT nonce, phase, detail FROM broker_phases AS phase_row
                WHERE NOT EXISTS(SELECT 1 FROM broker_phases
                    WHERE nonce=phase_row.nonce AND phase='disposed')
                ORDER BY rowid""")]


def snapshot_trust(crypto, keys):
    def fields(names):
        return {"type": "object", "required": list(names), "properties": {name: {} for name in names}}

    return Trust(Schema({"$defs": {
        "request": fields(REQUEST), "observation": fields(OBSERVATION),
        "verification": fields(VERDICT),
        "signature": {
            "type": "object", "required": ["key_id", "algorithm", "value"],
            "properties": {"key_id": {"type": "string"},
                           "algorithm": {"const": "Ed25519"},
                           "value": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{86}$"}},
        },
    }}), crypto, keys)


def _hash(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) is not None


def _label(value):
    return isinstance(value, str) and re.fullmatch("[A-Za-z0-9_.-]{1,96}", value) is not None


def _valid_limits(limits):
    return (isinstance(limits, dict) and set(limits) == set(LIMITS)
            and all(type(value) is int for value in limits.values())
            and 0 < limits["wall_ms"] <= LIMITS["wall_ms"]
            and all(limits[key] == value for key, value in LIMITS.items() if key != "wall_ms"))


def byte_manifest(files, *, total, count):
    reserved = {"con", "prn", "aux", "nul", *(f"{kind}{i}" for kind in ("com", "lpt") for i in range(10))}
    if (not isinstance(files, dict) or not 0 < len(files) <= count
            or any(not isinstance(path, str) or len(path) > 240 for path in files)):
        raise ValueError("invalid file inventory")
    keys = {path.casefold() for path in files}
    if len(keys) != len(files):
        raise ValueError("case collision in file inventory")
    if any(not isinstance(data, bytes) for data in files.values()) or sum(map(len, files.values())) > total:
        raise ValueError("invalid file bytes or total byte limit exceeded")
    for path in files:
        parts = path.split("/")
        if any(not _label(part) or part.endswith(".") or part.split(".")[0].lower() in reserved
               for part in parts):
            raise ValueError("invalid portable relative path")
        if any("/".join(parts[:index]).casefold() in keys
               for index in range(1, len(parts))):
            raise ValueError("file and directory inventory conflict")
    return {name: sha256(data).hexdigest() for name, data in files.items()}


def verify_request(trust, signed, files, *, broker, runtime, policy, commands=COMMANDS):
    req = trust.verify("controller", signed)
    issued, expires = timestamp(req["issued"]), timestamp(req["expires"])
    if (req["version"] != VERSION or req["command"] not in commands
            or not all(_label(req[key]) for key in ("mission", "attempt", "broker"))
            or not all(_hash(req[key]) for key in ("nonce", "runtime", "policy", "snapshot"))
            or (req["command"] == commands[0] and req["previous"] is not None)
            or (req["command"] != commands[0] and not _hash(req["previous"]))
            or (req["broker"], req["runtime"], req["policy"]) != (broker, runtime, policy)
            or not issued <= now() < expires or expires - issued > timedelta(seconds=90)
            or req["network"] != "deny" or not _valid_limits(req["limits"])
            or req["snapshot"] != digest(byte_manifest(files, total=256 * 1024, count=16))):
        raise ValueError("request admission or snapshot binding failed")
    return req


def _encode_bytes(files):
    return {path: base64.b64encode(data).decode("ascii") for path, data in files.items()}


def _decode_bytes(files):
    if not isinstance(files, dict) or len(files) > 16:
        raise ValueError("invalid wire byte inventory")
    return {path: base64.b64decode(data, validate=True) for path, data in files.items()}


def exchange_snapshot(incoming, outgoing, request, files):
    """Exchange one request on a previously authenticated private channel."""
    write_frame(outgoing, {"request": request, "files": _encode_bytes(files)}, limit=WIRE_LIMIT)
    reply = read_frame(incoming, limit=WIRE_LIMIT)
    expect_fields(reply, "observation", "verdict", "artifacts", "streams")
    return {**reply, **{kind: _decode_bytes(reply[kind]) for kind in ("artifacts", "streams")}}


def serve_snapshot(incoming, outgoing, *, trust, pins, claim, execute_isolated, authorize=None):
    """Broker-side seam. Enrolled OS broker owns the nonce ledger and execution."""
    message = read_frame(incoming, limit=WIRE_LIMIT)
    if authorize is not None:
        authorize()
    expect_fields(message, "request", "files")
    files = _decode_bytes(message["files"])
    signed = message["request"]
    request = verify_request(trust, signed, files, **pins)
    claim(request["mission"], request["attempt"], request["command"], request["nonce"])
    reply = execute_isolated(signed, files)
    write_frame(outgoing, {
        **reply, **{kind: _encode_bytes(reply[kind]) for kind in ("artifacts", "streams")},
    }, limit=WIRE_LIMIT)


def _process_identity(process):
    if isinstance(process, dict) and process.get("kind") == "docker-linux":
        return (set(process) == {"kind", "container_id", "image_id", "executable_sha256",
                                 "configuration", "uid", "started", "finished", "duration_ms",
                                 "exit_code", "oom_killed"}
                and all(_hash(process[key]) for key in ("container_id", "executable_sha256", "configuration"))
                and isinstance(process["image_id"], str)
                and process["image_id"].startswith("sha256:") and _hash(process["image_id"][7:])
                and process["uid"] == 65532
                and all(isinstance(process[key], str) and len(process[key]) <= 40
                        for key in ("started", "finished"))
                and type(process["duration_ms"]) is int and 0 <= process["duration_ms"] <= 120000
                and type(process["exit_code"]) is int and 0 <= process["exit_code"] <= 255
                and type(process["oom_killed"]) is bool)
    return (isinstance(process, dict)
            and set(process) == {"pid", "parent_pid", "started", "parent_started",
                                 "image", "executable_sha256", "sandbox", "job"}
            and all(type(process[key]) is int and process[key] > 0 for key in ("pid", "parent_pid"))
            and process["pid"] != process["parent_pid"]
            and all(isinstance(process[key], str) and re.fullmatch(r"[1-9][0-9]{0,23}", process[key])
                    for key in ("started", "parent_started"))
            and int(process["started"]) >= int(process["parent_started"])
            and all(_label(process[key]) for key in ("sandbox", "job"))
            and isinstance(process["image"], str) and 0 < len(process["image"]) < 1024
            and _hash(process["executable_sha256"]))


class SnapshotClient:
    """Validate broker observations and independently signed evaluation results."""

    def __init__(self, *, trust, signer, transport, broker, runtime, policy, executable, evaluator,
                 commands=COMMANDS):
        if not all(_hash(pin) for pin in (runtime, policy, executable, evaluator)) or not _label(broker):
            raise ValueError("snapshot transport requires explicit broker and manifest pins")
        self.trust, self.signer, self.transport = trust, signer, transport
        self.commands = commands
        self.pins = {"broker": broker, "runtime": runtime, "policy": policy}
        self.executable, self.evaluator = executable, evaluator

    def compute(self, mission, attempt, command, files, previous=None, *, wall_ms=LIMITS["wall_ms"]):
        files = dict(files)
        started = now()
        try:
            request = self.signer.sign({
                "version": VERSION, "mission": mission, "attempt": attempt, "nonce": uuid4().hex + uuid4().hex,
                "command": command, "network": "deny", **self.pins,
                "limits": {**LIMITS, "wall_ms": min(wall_ms, LIMITS["wall_ms"])},
                "snapshot": digest(byte_manifest(files, total=256 * 1024, count=16)), "previous": previous,
                "issued": utc(started), "expires": utc(started + timedelta(seconds=90)),
            })
            req = verify_request(self.trust, request, files, commands=self.commands, **self.pins)
        except (ValueError, TypeError, KeyError) as exc:
            raise SnapshotFailure("policy-denied", str(exc)) from exc
        try:
            reply = self.transport(deepcopy(request), dict(files))
        except SnapshotFailure:
            raise
        except (ValueError, TypeError, KeyError) as exc:
            raise SnapshotFailure("evidence-validation-failure", "invalid authority reply frame") from exc
        except (OSError, RuntimeError) as exc:
            raise SnapshotFailure("broker-failure", "authority transport failed") from exc
        try:
            observation = self._validate_reply(req, request, reply)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SnapshotFailure("evidence-validation-failure", str(exc)) from exc
        return request, reply, observation

    def replay(self, request, reply):
        """Authenticate recorded evidence after the request admission window."""
        req = self.trust.verify("controller", request)
        if (req["version"] != VERSION or req["command"] not in self.commands
                or any(req[key] != value for key, value in self.pins.items())
                or req["network"] != "deny" or not _valid_limits(req["limits"])):
            raise ValueError("recorded request policy mismatch")
        return self._validate_reply(req, request, reply)

    def _validate_reply(self, req, request, reply):
        if set(reply) != {"observation", "streams", "artifacts", "verdict"}:
            raise ValueError("unexpected broker reply fields")
        obs = self.trust.verify("broker", reply["observation"])
        streams, artifacts = reply["streams"], reply["artifacts"]
        cleanup = obs["cleanup"]
        if (obs["version"] != VERSION or obs["request"] != digest(request)
                or any(obs[key] != req[key] for key in ("runtime", "policy", "broker", "snapshot"))
                or obs["status"] not in STATUSES or not isinstance(cleanup, dict)
                or set(cleanup) != {"job_empty", "workspace_disposed"}
                or any(type(value) is not bool for value in cleanup.values())
                or set(streams) != {"stdout", "stderr"}
                or not isinstance(artifacts, dict)
                or obs["streams"] != byte_manifest(streams, total=LIMITS["output_bytes"], count=2)
                or obs["artifacts"] != (byte_manifest(artifacts, total=LIMITS["export_bytes"],
                                                      count=LIMITS["export_files"]) if artifacts else {})):
            raise ValueError("broker observation binding failed")
        if obs["process"] is not None and (
            not _process_identity(obs["process"]) or obs["process"]["executable_sha256"] != self.executable
        ):
            raise ValueError("process identity binding failed")
        if obs["process"] is not None and obs["process"].get("kind") == "docker-linux":
            if (obs["process"]["image_id"] != "sha256:" + req["runtime"]
                    or (obs["status"] == "exited" and (
                        obs["process"]["exit_code"] != obs["exit_code"] or obs["process"]["oom_killed"]))):
                raise ValueError("Docker runtime or exit identity binding failed")
        if obs["status"] != "exited":
            if obs["exit_code"] is not None or obs["pytest"] is not None or reply["verdict"] is not None:
                raise ValueError("infrastructure result carries a candidate verdict")
            return obs
        if obs["process"] is None or not all(cleanup.values()) or type(obs["exit_code"]) is not int:
            raise ValueError("execution lacks verified process or cleanup evidence")
        if req["command"] == self.commands[0]:
            counts = obs["pytest"]
            if (not isinstance(counts, dict) or set(counts) != {"passed", "failed", "errors", "skipped"}
                    or any(type(count) is not int or not 0 <= count <= 10000 for count in counts.values())
                    or obs["exit_code"] not in (0, 1, 2, 3, 4, 5) or reply["verdict"] is not None
                    or (obs["exit_code"] == 0
                        and (not counts["passed"] or counts["failed"] or counts["errors"]))
                    or (obs["exit_code"] == 1 and not counts["failed"])):
                raise ValueError("inconsistent supervised pytest result")
        else:
            verdict = self.trust.verify("verifier", reply["verdict"])
            if (obs["pytest"] is not None or verdict["version"] != VERSION
                    or verdict["request"] != obs["request"]
                    or verdict["observation"] != digest(reply["observation"])
                    or verdict["snapshot"] != obs["snapshot"] or verdict["evaluator"] != self.evaluator
                    or type(verdict["accepted"]) is not bool
                    or (verdict["accepted"] and obs["exit_code"] != 0)):
                raise ValueError("independent verdict binding failed")
        return obs
