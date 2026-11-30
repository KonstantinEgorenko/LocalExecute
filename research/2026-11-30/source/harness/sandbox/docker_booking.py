"""Disposable Linux snapshot execution over a locally enrolled Docker engine."""

import base64
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from threading import Event, Thread
import time
from uuid import uuid4

from .docker_cli import DockerCli, DockerUnavailable
from .execution_authority import canonical, digest
from .native_booking import pytest_counts
from .real_candidate_benchmark import PUBLIC_FILES
from .snapshot_protocol import COMMANDS, VERSION, SnapshotFailure, byte_manifest, verify_request


WINDOWS_ENDPOINT = "npipe:////./pipe/dockerDesktopLinuxEngine"
ENV = {"HOME": "/work", "TMPDIR": "/work", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
ENTRYPOINT = ["/usr/local/bin/python3.12", "-I", "-B", "/opt/swarm/docker_booking_entry.py"]
TMPFS = "rw,noexec,nosuid,nodev,size=33554432,mode=1777"
PIDS = 16
WIRE_LIMIT = 300000


def create_args(image, name, owner, limits):
    return ["container", "create", "--name", name, "--label", f"swarm.booking.owner={owner}",
            "--pull=never", "--platform=linux/amd64", "--interactive", "--user=65532:65532",
            "--network=none", "--ipc=private", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges=true", "--security-opt=seccomp=builtin",
            "--tmpfs", "/work:" + TMPFS, "--pids-limit", str(PIDS), "--cpus=2",
            "--memory", str(limits["memory_bytes"]), "--memory-swap", str(limits["memory_bytes"]),
            "--no-healthcheck", "--log-driver=none",
            *[item for key, value in ENV.items() for item in ("--env", f"{key}={value}")], image]


def assert_container(info, image, name, owner, image_env, limits, *, entrypoint=ENTRYPOINT):
    try:
        if info["HostConfig"]["OomKillDisable"] is not False:
            raise SnapshotFailure("policy-denied", "effective Docker configuration does not match isolation policy")
        return _container_policy(info, image, name, owner, image_env, limits, entrypoint=entrypoint)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise SnapshotFailure("evidence-validation-failure", "invalid Docker admission metadata") from exc


def _container_policy(info, image, name, owner, image_env, limits, *, entrypoint=ENTRYPOINT):
    conf, host = info["Config"], info["HostConfig"]
    opts = set(host["SecurityOpt"] or ())
    effective = dict(part.split("=", 1) for part in conf["Env"])
    if (info["Image"] != image or info["Name"] != "/" + name
            or conf["Labels"].get("swarm.booking.owner") != owner
            or conf["User"] != "65532:65532" or conf["Entrypoint"] != entrypoint
            or conf.get("Cmd") or conf["Tty"] or not conf["OpenStdin"] or conf.get("Volumes")
            or effective != {**image_env, **ENV}
            or host["NetworkMode"] != "none" or host["PidMode"] not in ("", "private")
            or host["IpcMode"] != "private" or host["Privileged"] or not host["ReadonlyRootfs"]
            or host.get("CapAdd") or set(host["CapDrop"]) != {"ALL"}
            or opts != {"no-new-privileges=true", "seccomp=builtin"}
            or host["Tmpfs"] != {"/work": TMPFS} or host["PidsLimit"] != PIDS
            or host["NanoCpus"] != 2_000_000_000
            or host["Memory"] != limits["memory_bytes"] or host["MemorySwap"] != limits["memory_bytes"]
            or host["LogConfig"]["Type"] != "none" or host["RestartPolicy"]["Name"] not in ("", "no")
            or any(host.get(key) for key in (
                "Binds", "Mounts", "VolumesFrom", "Devices", "DeviceRequests", "PortBindings",
                "Links", "ExtraHosts", "GroupAdd", "PublishAllPorts", "AutoRemove",
            ))):
        raise SnapshotFailure("policy-denied", "effective Docker configuration does not match isolation policy")
    return digest({
        "image": image, "user": conf["User"], "entry": conf["Entrypoint"], "environment": effective,
        "network": host["NetworkMode"], "pid": host["PidMode"], "ipc": host["IpcMode"],
        "read_only": host["ReadonlyRootfs"], "capabilities_dropped": host["CapDrop"],
        "security": sorted(opts), "tmpfs": host["Tmpfs"], "pids": host["PidsLimit"],
        "cpu": host["NanoCpus"], "memory": host["Memory"], "swap": host["MemorySwap"],
    })


def assert_container_exit(before, after, container, image, name, owner, image_env, limits,
                          policy, confirm_lifecycle, *, entrypoint=ENTRYPOINT):
    try:
        terminal = after["State"]
        if (not re.fullmatch("[a-f0-9]{64}", container)
                or before["Id"] != container or after["Id"] != container
                or before["State"]["Status"] != "created"
                or before["Created"] != after["Created"]
                or any(type(item["RestartCount"]) is not int or item["RestartCount"] != 0
                       for item in (before, after))
                or terminal["Status"] != "exited"
                or any(terminal[key] is not False for key in ("Running", "Paused", "Restarting", "Dead"))
                or terminal["Pid"] != 0 or terminal["Error"] != ""
                or type(terminal["ExitCode"]) is not int or type(terminal["OOMKilled"]) is not bool):
            raise SnapshotFailure("evidence-validation-failure", "container identity or terminal state not verified")
        created, started, finished = (datetime.fromisoformat(stamp) for stamp in
                                      (before["Created"], terminal["StartedAt"], terminal["FinishedAt"]))
        if any(stamp.utcoffset() is None for stamp in (created, started, finished)) or not (
            created <= started <= finished
        ):
            raise SnapshotFailure("evidence-validation-failure", "invalid Docker execution timestamps")
        if terminal["OOMKilled"]:
            raise SnapshotFailure("sandbox-failure", "Docker recorded an OOM limit event")

        admitted, exited = before["HostConfig"], after["HostConfig"]
        if (admitted["OomKillDisable"] is not False
                or (exited["OomKillDisable"] is not False and exited["OomKillDisable"] is not None)
                or {**exited, "OomKillDisable": False} != admitted
                or before["Config"] != after["Config"]
                or before["Mounts"] != after["Mounts"]
                or _container_policy(after, image, name, owner, image_env, limits, entrypoint=entrypoint) != policy):
            raise SnapshotFailure("evidence-validation-failure", "container configuration changed while running")
        if exited["OomKillDisable"] is None:
            confirm_lifecycle(container, before["Created"])
        return terminal
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise SnapshotFailure("evidence-validation-failure", "invalid Docker exit metadata") from exc


def assert_single_lifecycle(container, events):
    try:
        actions = []
        for event in events:
            if event["Type"] != "container" or event["Actor"]["ID"] != container:
                raise ValueError("unexpected event identity")
            if event["Action"] not in ("create", "attach", "detach", "start", "die"):
                raise ValueError("unexpected lifecycle action")
            if event["Action"] in ("start", "die"):
                actions.append(event["Action"])
        if actions != ["start", "die"]:
            raise ValueError("one start and one exit required")
    except (KeyError, TypeError, ValueError) as exc:
        raise SnapshotFailure("evidence-validation-failure", "Docker lifecycle could not be verified") from exc


def bounded_attach(prefix, container, payload, timeout):
    """Bound both CLI pipes even if the container emits malformed output."""
    with subprocess.Popen([*prefix, "container", "start", "--attach", "--interactive", container],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        buffers = (bytearray(), bytearray())
        overflow = Event()

        def write():
            with child.stdin as stream:
                try:
                    stream.write(payload)
                except OSError:
                    pass

        def drain(stream, data, limit):
            with stream:
                while block := stream.read1(8192):
                    remaining = limit - len(data)
                    data.extend(block[:remaining])
                    if len(block) > remaining:
                        overflow.set()
                        return

        jobs = [Thread(target=write, daemon=True),
                Thread(target=drain, args=(child.stdout, buffers[0], WIRE_LIMIT), daemon=True),
                Thread(target=drain, args=(child.stderr, buffers[1], 8192), daemon=True)]
        for job in jobs:
            job.start()
        deadline = time.monotonic() + timeout
        try:
            while child.poll() is None and not overflow.wait(0.01):
                if time.monotonic() >= deadline:
                    raise SnapshotFailure("timeout", "Docker attach wall deadline expired")
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            for job in jobs:
                job.join(5)
        if overflow.is_set() or any(job.is_alive() for job in jobs):
            raise SnapshotFailure("sandbox-failure", "Docker attach output exceeded its budget or did not close")
        return child.returncode, *(bytes(buffer) for buffer in buffers)


class DockerSandboxBackend:
    entrypoint = ENTRYPOINT

    def __init__(self, cli: DockerCli, *, image, executable_pin, journal: Path):
        if not re.fullmatch("sha256:[0-9a-f]{64}", image):
            raise ValueError("an exact Docker image ID is required")
        if cli.run(["info", "--format", "{{.OSType}}"]).stdout.strip() != "linux":
            raise DockerUnavailable("a local Linux Docker engine is required")
        metadata = cli.image_inspect(image)
        config = metadata["Config"]
        if (metadata["Id"] != image or metadata["Os"] != "linux" or metadata["Architecture"] != "amd64"
                or config["Entrypoint"] != self.entrypoint or config.get("Volumes") or config.get("Cmd")):
            raise SnapshotFailure("policy-denied", "image not a pinned booking runtime")
        self.image_env = dict(part.split("=", 1) for part in config["Env"])
        self.cli, self.image, self.executable_pin, self.journal = cli, image, executable_pin, journal
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS owned(name TEXT PRIMARY KEY, owner TEXT, created REAL)")
            db.execute("CREATE TABLE IF NOT EXISTS inspections(container TEXT, phase TEXT, evidence TEXT)")

    def record_inspect(self, info, phase):
        keys = ("Id", "Image", "Name", "Created", "RestartCount", "Config", "HostConfig", "Mounts", "State")
        self.record_evidence(info.get("Id"), phase, {key: info.get(key) for key in keys})

    def record_evidence(self, container, phase, fields):
        with self.connect() as db:
            db.execute("INSERT INTO inspections VALUES (?, ?, ?)", (container, phase, json.dumps(fields)))

    def confirm_lifecycle(self, container, created):
        info = self.cli.run(["info", "--format", "{{.CgroupVersion}} {{.OomKillDisable}}"],
                            timeout=6).stdout.strip()
        if info != "2 false":
            raise SnapshotFailure("evidence-validation-failure", "Docker OOM metadata normalization not supported")
        output = self.cli.run([
            "events", "--since", created, "--until", str(int(time.time()) + 1),
            "--filter", "type=container", "--filter", f"container={container}", "--format", "{{json .}}",
        ], timeout=6).stdout
        events = [json.loads(row) for row in output.splitlines() if row.strip()]
        self.record_evidence(container, "lifecycle", {"cgroup_version": "2",
                                                       "oom_disable_supported": False, "events": events})
        assert_single_lifecycle(container, events)

    def connect(self):
        from contextlib import contextmanager

        @contextmanager
        def transaction():
            with closing(sqlite3.connect(self.journal)) as db, db:
                yield db
        return transaction()

    def _id(self, name):
        names = self.cli.run(["container", "ls", "--all", "--no-trunc", "--filter",
                              f"name=^/{name}$", "--format", "{{.ID}}"]).stdout.split()
        if not names:
            return None
        if len(names) != 1 or not re.fullmatch("[a-f0-9]{64}", names[0]):
            raise SnapshotFailure("evidence-validation-failure", "ambiguous owned container")
        return names[0]

    def cleanup(self, name, owner):
        if container := self._id(name):
            info = self.cli.container_inspect(container)
            if (info["Id"], info["Name"], info["Image"], info["Config"]["Labels"].get("swarm.booking.owner")) != (
                container, "/" + name, self.image, owner,
            ):
                raise SnapshotFailure("evidence-validation-failure", "container did not match its cleanup reservation")
            self.cli.run(["container", "rm", "--force", container], timeout=20)
            if self._id(name) is not None:
                raise SnapshotFailure("evidence-validation-failure", "Docker removal did not complete")
        with self.connect() as db:
            db.execute("DELETE FROM owned WHERE name=? AND owner=?", (name, owner))

    def recover_expired(self):
        with self.connect() as db:
            rows = db.execute("SELECT name, owner FROM owned WHERE created<?", (time.time() - 180,)).fetchall()
        for name, owner in rows:
            if not re.fullmatch("swarm-booking-[a-f0-9]{32}", name) or not re.fullmatch("[a-f0-9]{32}", owner):
                raise SnapshotFailure("evidence-validation-failure", "invalid cleanup reservation")
            self.cleanup(name, owner)

    def container_operation(self, request, files, query):
        if set(files) != set(PUBLIC_FILES):
            raise SnapshotFailure("policy-denied", "snapshot inventory does not match booking public files")
        if not isinstance(query, bytes) or len(query) > 4096:
            raise SnapshotFailure("policy-denied", "invalid evaluator query")
        return "visible-pytest" if request["command"] == COMMANDS[0] else "booking-query"

    def execute(self, request, files, query=b""):
        command = self.container_operation(request, files, query)
        limits = request["limits"]
        payload = canonical({"command": command, "files": _encode(files), "query": base64.b64encode(query).decode(),
                             "wall_ms": limits["wall_ms"], "output_bytes": limits["output_bytes"]})
        name, owner = "swarm-booking-" + uuid4().hex, uuid4().hex
        with self.connect() as db:
            db.execute("INSERT INTO owned VALUES (?, ?, ?)", (name, owner, time.time()))
        try:
            container = self.cli.run(create_args(self.image, name, owner, limits), timeout=25).stdout.strip()
            if not re.fullmatch("[a-f0-9]{64}", container):
                raise SnapshotFailure("evidence-validation-failure", "Docker did not report a full container ID")
            before = self.cli.container_inspect(container)
            self.record_inspect(before, "before")
            try:
                if (before["Id"] != container or before["State"]["Status"] != "created"
                        or before["State"]["StartedAt"] != "0001-01-01T00:00:00Z"
                        or type(before["RestartCount"]) is not int or before["RestartCount"] != 0
                        or before["Mounts"] != []
                        or datetime.fromisoformat(before["Created"]).utcoffset() is None):
                    raise SnapshotFailure("evidence-validation-failure", "container had unexpected initial identity or state")
            except (KeyError, TypeError, ValueError) as exc:
                raise SnapshotFailure("evidence-validation-failure", "invalid Docker initial state metadata") from exc
            policy = assert_container(before, self.image, name, owner, self.image_env, limits,
                                      entrypoint=self.entrypoint)
            cli_code, raw, diagnostics = bounded_attach(self.cli.prefix, container, payload, limits["wall_ms"] / 1000 + 12)
            after = self.cli.container_inspect(container)
            self.record_inspect(after, "after")
            terminal = assert_container_exit(before, after, container, self.image, name, owner, self.image_env,
                                             limits, policy, self.confirm_lifecycle, entrypoint=self.entrypoint)
            try:
                evidence = json.loads(raw)
                code = evidence["exit_code"]
                status = evidence["status"]
                identity = evidence["identity"]
                streams, artifacts = (_decode(evidence[key]) for key in ("streams", "artifacts"))
                duration = evidence["duration_ms"]
                expected = code if status == "exited" else 124 if status == "timeout" else 125
                if (status not in ("exited", "timeout", "sandbox-failure") or
                        cli_code != terminal["ExitCode"] or terminal["ExitCode"] != expected
                        or identity["uid"] != 65532 or identity["python_sha256"] != self.executable_pin
                        or set(streams) != {"stdout", "stderr"}
                        or sum(map(len, streams.values())) > limits["output_bytes"]
                        or set(artifacts) - ({"pytest.xml"} if command == "visible-pytest" else {"query.sha256"})
                        or sum(map(len, artifacts.values())) > limits["export_bytes"]):
                    raise ValueError("observed runtime, output or exit status disagrees")
            except (ValueError, TypeError, KeyError) as exc:
                detail = diagnostics.decode("utf-8", "replace")[-1000:]
                raise SnapshotFailure("evidence-validation-failure", f"invalid Docker supervisor evidence ({detail})") from exc
            process = {"kind": "docker-linux", "container_id": container, "image_id": self.image,
                       "executable_sha256": self.executable_pin, "configuration": policy, "uid": 65532,
                       "started": terminal["StartedAt"], "finished": terminal["FinishedAt"],
                       "duration_ms": duration, "exit_code": terminal["ExitCode"], "oom_killed": False}
        finally:
            self.cleanup(name, owner)
        return status, code, streams, artifacts, process


def _encode(files):
    return {name: base64.b64encode(value).decode("ascii") for name, value in files.items()}


def _decode(bundle):
    return {name: base64.b64decode(data, validate=True) for name, data in bundle.items()}


class DockerSnapshotAuthority:
    def __init__(self, backend, trust, signer, pins, claims, oracle, *, commands=COMMANDS):
        self.backend, self.trust, self.signer, self.pins = backend, trust, signer, pins
        self.claims, self.oracle = claims, oracle
        self.commands = commands

    def __call__(self, signed, files):
        req = verify_request(self.trust, signed, files, commands=self.commands, **self.pins)
        self.claims(req["mission"], req["attempt"], req["command"], req["nonce"])
        self.claims.require_predecessor(req)
        visible = req["command"] == self.commands[0]
        query = b"" if visible else self.oracle.prepare(signed)
        try:
            status, code, streams, artifacts, process = self.backend.execute(req, files, query)
            counts = None
            if visible and status == "exited":
                if "pytest.xml" in artifacts:
                    counts = pytest_counts(artifacts["pytest.xml"])
                elif code in (2, 3, 4, 5):
                    counts = dict(passed=0, failed=0, errors=0, skipped=0)
                else:
                    raise SnapshotFailure("evidence-validation-failure", "missing required pytest artifact")
            observation = self.signer.sign({
                "version": VERSION, "request": digest(signed), **self.pins, "snapshot": req["snapshot"],
                "status": status, "exit_code": code, "process": process,
                "cleanup": {"job_empty": True, "workspace_disposed": True},
                "streams": byte_manifest(streams, total=req["limits"]["output_bytes"], count=2),
                "pytest": counts,
                "artifacts": (byte_manifest(artifacts, total=req["limits"]["export_bytes"], count=16)
                              if artifacts else {}),
            })
            reply = {"observation": observation, "streams": streams, "artifacts": artifacts, "verdict": None}
            if not visible and status == "exited":
                reply["verdict"] = self.oracle.finish(signed, reply)
            self.claims.record_observation(req, observation)
            return reply
        finally:
            if not visible:
                self.oracle.cancel(signed)
