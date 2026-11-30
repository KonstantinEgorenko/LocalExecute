"""Dependency-free loopback web adapter for the existing LocalExecute runtime.

No model lifecycle authority is moved here. Production execution is delegated to
harness.integration.production_launcher after a separate read-only preflight.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SAFE_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
MAX_POST_BYTES = 16_384
TERMINAL = {"COMPLETED", "FAILED", "BLOCKED"}
STATIC = Path(__file__).parent / "static"


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _load_json(path: Path, max_bytes: int = 8_000_000):
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return None
        with path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        return json.loads(raw.decode("utf-8")) if len(raw) <= max_bytes else None
    except (ValueError, OSError, UnicodeError):
        return None


def _read_jsonl(path: Path, max_bytes: int = 3_000_000, max_lines: int = 180):
    """Read bounded recent events. Avoid returning untrusted model payloads."""
    try:
        if not path.is_file():
            return []
        # Reading a few MB from a local append-only journal is enough for MVP.
        with path.open("rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - max_bytes))
            if size > max_bytes:
                f.readline()  # skip partial JSONL record
            lines = f.read(max_bytes).splitlines()[-max_lines:]
        result = []
        for raw in lines:
            try:
                row = json.loads(raw.decode("utf-8"))
                if isinstance(row, dict):
                    result.append(row)
            except (ValueError, UnicodeError):
                continue
        return result
    except OSError:
        return []


def _get(obj, *keys, default=None):
    for key in keys:
        if not isinstance(obj, dict):
            return default
        obj = obj.get(key)
    return default if obj is None else obj


def _short(obj, n=260):
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj[:n]
    return json.dumps(obj, ensure_ascii=False, default=str)[:n]


def _safe_event(event):
    # User-facing messages are deliberately minimal: no raw prompts, secrets,
    # tool arguments, filesystem content or model outputs from trace payloads.
    from harness.compatibility.observability import display_event_name

    name = display_event_name(str(event.get("event_type", event.get("kind", "EVENT"))))[:96]
    return {
        "name": name,
        "time": event.get("occurred_at") or event.get("timestamp"),
        "actor": _short(event.get("actor"), 100),
        "todo_id": _short(event.get("todo_id"), 100),
        "duration_ms": event.get("duration_ms"),
        "sequence": event.get("sequence"),
        "status": "failed" if any(k in name.upper() for k in ("FAILED", "ERROR", "BLOCKED")) else
                  "done" if any(k in name.upper() for k in ("FINISHED", "PASSED", "COMPLETED")) else "other",
    }


def _artifact_records(root):
    index = _get(_load_json(root / "index.json"), "artifacts")
    if not isinstance(index, list):
        return {}
    return {row["artifact_id"]: row for row in index
            if isinstance(row, dict) and isinstance(row.get("artifact_id"), str)}


def _artifact_json(root, records, artifact_id, source):
    record = records.get(artifact_id)
    digest = _get(record, "sha256")
    if _get(record, "source") != source or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        return None
    try:
        path = root / "objects" / digest
        if not path.resolve().is_relative_to(root.resolve()):
            return None
        with path.open("rb") as stream:
            raw = stream.read(2_000_001)
        if len(raw) > 2_000_000 or len(raw) != record.get("size_bytes") or hashlib.sha256(raw).hexdigest() != digest:
            return None
        return json.loads(raw.decode("utf-8"))
    except (ValueError, OSError):
        return None


def _model_observation(trace, *, running):
    roles = {
        "LEAD_PLAN": "Lead", "WORKER_EXECUTION": "Worker",
        "CRITIC_REVIEW": "Critic", "JUDGE_REVIEW": "Judge",
        "RECOVERY_REPLAN": "Lead",
    }
    operations = {"Lead": "Planning", "Worker": "Execution", "Critic": "Review", "Judge": "Decision"}
    role_names = {role.lower(): role for role in operations}
    calls = {}
    last = None
    for row in trace:
        name = row.get("event_type")
        if name == "TRACE_SEALED":
            calls.clear()
        call = row.get("model_call_id")
        if not isinstance(name, str) or not isinstance(call, str) or not call:
            continue
        if name == "MODEL_CALL_STARTED":
            calls[call] = row
            last = row
        elif name in {"MODEL_CALL_FINISHED", "MODEL_CALL_FAILED", "MODEL_INVOCATION_MANIFEST"}:
            calls.pop(call, None)
            last = row
    active = next(reversed(calls.values()), None) if running else None
    row = active or last or {}
    name = row.get("event_type")
    payload = row.get("payload")
    kind = _short(_get(payload, "request_kind"), 80)
    explicit_role = _short(_get(payload, "logical_role"), 80)
    role = roles.get(kind) or role_names.get(explicit_role.lower())
    actor = _short(row.get("actor"), 120)
    # The production worker observer records the logical model as actor and
    # includes the run and Todo. The generic runtime records a role as actor.
    worker_event = name in {"MODEL_CALL_STARTED", "MODEL_CALL_FINISHED", "MODEL_CALL_FAILED"} and row.get("run_id") and row.get("todo_id") and not explicit_role
    if worker_event:
        role = "Worker"
    logical_id = _short(_get(payload, "logical_model_id") or _get(payload, "model_id"), 120)
    if not logical_id and (worker_event or name == "MODEL_INVOCATION_MANIFEST"):
        logical_id = actor
    state = "NOT_CONFIRMED"
    if active:
        state = "CALL_IN_FLIGHT"
    elif name in {"MODEL_CALL_FINISHED", "MODEL_CALL_FAILED", "MODEL_INVOCATION_MANIFEST"}:
        state = "LAST_CALL_FAILED" if name == "MODEL_CALL_FAILED" or _get(payload, "status") == "FAILED" else "LAST_CALL_FINISHED"
    return {
        "logical_model_id": logical_id or None,
        "model_tag": _short(_get(payload, "model_tag"), 190) or None,
        "role": role,
        "todo_id": row.get("todo_id") if active else None,
        "operation": kind or operations.get(role) if row else None,
        "state": state,
        "source": f"Mission trace · {name}" if name else None,
        "timestamp": row.get("occurred_at") or row.get("timestamp"),
    }


def _read_mission(state_root: Path, mission_id: str, *, running: bool = False):
    from harness.mission.store import JsonMissionStore, MissionStoreError
    from harness.judge.models import JudgeReport
    from harness.scheduler.models import SchedulerTodoState
    from harness.verification.models import VerificationReport

    directory = state_root / "missions" / mission_id
    def diagnostic(reason):
        return {
            "id": mission_id, "goal": mission_id, "status": "STATE_ERROR",
            "failure_reason": _short(reason, 900), "todos": [], "stages": [],
            "events": [], "running_process": running,
        }

    try:
        store = JsonMissionStore(directory.parent)
        checkpoint = store.load(mission_id)
    except (MissionStoreError, OSError, AttributeError, ValueError, TypeError) as exc:
        return diagnostic(str(exc))
    if checkpoint.spec.mission_id != mission_id:
        return diagnostic("Checkpoint mission ID differs from its directory")

    plan = checkpoint.plan
    ids = dict.fromkeys(plan.todo_ids if plan else ())
    done = set(checkpoint.completed_todo_ids)
    amendments = []
    for amendment in checkpoint.amendments:
        applied = amendment.amendment_id in checkpoint.applied_amendment_ids
        amendments.append({"id": amendment.amendment_id, "reason": amendment.reason, "applied": applied})
        if applied:
            for operation in amendment.operations:
                if operation.kind.value == "ADD_TODO":
                    ids.setdefault(operation.todo_id)

    scheduler = _load_json(state_root / "scheduler" / "state.json")
    artifacts_root = state_root / "artifacts"
    records = _artifact_records(artifacts_root)
    todos = []
    current = {}
    for todo_id in ids:
        row = _get(scheduler, "todos", todo_id)
        try:
            item = SchedulerTodoState.from_dict(row) if isinstance(row, dict) else None
        except (AttributeError, KeyError, ValueError, TypeError):
            item = None
        if item and (item.todo_id != todo_id or item.goal_id != checkpoint.spec.goal_id):
            item = None
        if item:
            current[todo_id] = item
        original = {}
        if item is None:
            raw = _artifact_json(artifacts_root, records,
                                 f"production-work-item-{checkpoint.spec.goal_id}-{todo_id}",
                                 "ProductionLeadWorkItem")
            if (_get(raw, "todo", "todo_id") == todo_id
                    and _get(raw, "todo", "goal_id") == checkpoint.spec.goal_id):
                original = raw["todo"]
        claim = _get(scheduler, "claims", item.active_claim_id) if item and item.active_claim_id else None
        owner = None
        if (_get(claim, "status") == "ACTIVE" and _get(claim, "todo_id") == todo_id
                and isinstance(claim.get("expires_at"), int) and claim["expires_at"] > time.time()):
            owner = claim.get("owner_id")
        todos.append({
            "id": todo_id,
            "label": item.objective if item else _short(original.get("objective")) or "NOT_RECORDED",
            "status": "SUCCEEDED" if todo_id in done else item.status.value if item else "PENDING",
            "dependencies": list(item.dependencies) if item else original.get("dependencies"),
            "attempts": item.attempt_count if item else None,
            "worker": owner,
            "blocked_reason": item.blocked_reason if item else None,
        })

    trace = _read_jsonl(state_root / "traces" / mission_id / "mission_trace.jsonl")
    trace = [row for row in trace if row.get("mission_id") == mission_id]
    events = [_safe_event(row) for row in trace] or [_safe_event(row.to_dict()) for row in checkpoint.events[-100:]]
    status = checkpoint.state.value
    failure_reason = checkpoint.failure_reason
    status_source = "checkpoint"
    if status not in TERMINAL:
        # Older launchers reported planning exceptions only in the trace.
        # A later execution or planning start supersedes that attempt's failure.
        boundary = next((row for row in reversed(trace)
                         if row.get("goal_id") == checkpoint.spec.goal_id
                         and row.get("event_type") in (
                             "MISSION_FAILED", "MISSION_CREATED", "MISSION_EXECUTION_STARTED",
                             "MISSION_PLANNING_STARTED", "MISSION_PLANNED",
                             "MISSION_COMPLETED", "MISSION_BLOCKED",
                         )), None)
        if boundary and boundary["event_type"] == "MISSION_FAILED":
            status = "FAILED"
            status_source = "mission_trace"
            failure_reason = (_get(boundary, "payload", "reason")
                              or _get(boundary, "payload", "message")
                              or "Mission launcher recorded a failure")
    model = _model_observation(trace, running=running and status not in TERMINAL)

    def observed(prefix):
        last = next((row for row in reversed(trace)
                     if str(row.get("event_type", "")).startswith(prefix + "_")), None)
        if not last:
            return "NOT_RECORDED"
        name = last["event_type"]
        if name.endswith(("_FAILED", "_UNAVAILABLE")) or _get(last, "payload", "outcome") == "FAILED":
            return "FAILED"
        return "OBSERVED"

    verified = {}
    accepted = set()
    for row in trace:
        todo_id = row.get("todo_id")
        item = current.get(todo_id) if isinstance(todo_id, str) else None
        if not item or item.run_id != row.get("run_id"):
            continue
        name = row.get("event_type")
        if not isinstance(name, str):
            continue
        if name in {"VERIFICATION_STARTED", "VERIFICATION_FAILED", "FRESH_VERIFICATION_REQUIRED", "VERIFICATION_FINISHED"}:
            verified.pop(todo_id, None)
            accepted.discard(todo_id)
        if name == "VERIFICATION_FINISHED":
            report_id = _get(row, "payload", "verification_report_id")
            raw = _artifact_json(artifacts_root, records, f"{report_id}:report", "VerificationRunner")
            try:
                result = VerificationReport.from_dict(raw or {})
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
            if (result.report_id == report_id and result.run_id == item.run_id and result.todo_id == todo_id
                    and result.lease_id == _get(row, "payload", "candidate_lease_id")
                    and result.outcome.value == "PASSED"):
                verified[todo_id] = result
        if name in {"JUDGE_STARTED", "JUDGE_FAILED", "JUDGE_UNAVAILABLE", "JUDGE_FINISHED"}:
            accepted.discard(todo_id)
        if name == "JUDGE_FINISHED" and todo_id in verified:
            report_id = _get(row, "payload", "review_report_id")
            if not report_id or report_id != item.last_judge_report_id:
                continue
            raw = _artifact_json(artifacts_root, records, f"{report_id}:report", "OrnithJudge")
            try:
                result = JudgeReport.from_dict(raw or {})
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
            evidence = verified[todo_id]
            if (result.report_id == report_id and result.run_id == item.run_id and result.todo_id == todo_id
                    and result.verification_report_id == evidence.report_id
                    and result.candidate_diff_sha256 == evidence.candidate_diff_sha256
                    and result.analysis.decision.value == "ACCEPT"):
                accepted.add(todo_id)

    gate = checkpoint.completion_gate
    completed = checkpoint.state.value == "COMPLETED"
    stages = [
        {"id": "preflight", "status": "NOT_RECORDED"},
        {"id": "planning", "status": "PASSED" if plan else "FAILED" if status == "FAILED" else "PENDING"},
        *({"id": stage_id, "status": observed(prefix)} for stage_id, prefix in (
            ("discovery", "DISCOVERY"), ("source_change", "SOURCE"), ("testing", "TEST"),
            ("candidate_verification", "VERIFICATION"), ("review", "CRITIC"), ("decision", "JUDGE"),
        )),
        {"id": "completion", "status": "PASSED" if completed and gate and gate.passed else
         "FAILED" if gate and not gate.passed else "PENDING"},
        {"id": "cleanup", "status": observed("CLEANUP")},
    ]
    if status not in {"BLOCKED", "FAILED"}:
        if ids and set(ids) <= verified.keys():
            next(stage for stage in stages if stage["id"] == "candidate_verification")["status"] = "PASSED"
        if ids and set(ids) <= accepted:
            next(stage for stage in stages if stage["id"] == "decision")["status"] = "ACCEPT"
    final_summary = None
    if completed and gate and checkpoint.final_report_ref == f"missions/{mission_id}/report.json":
        try:
            report = store.load_report(mission_id)
        except (MissionStoreError, OSError, AttributeError, ValueError, TypeError):
            report = None
        if (report and report.mission_id == mission_id and report.goal_id == checkpoint.spec.goal_id
                and report.completion_gate_fingerprint == gate.fingerprint
                and report.root_task_sha256 == checkpoint.spec.root_task_sha256):
            final_summary = report.final_summary
    return {
        "id": mission_id,
        "goal": checkpoint.spec.raw_objective,
        "status": status,
        "status_source": status_source,
        "checkpoint_status": checkpoint.state.value,
        "generation": checkpoint.generation,
        "todo_count": len(todos),
        "completed_count": len(done.intersection(ids)),
        "todos": todos,
        "stages": stages,
        "model": model,
        "events": events,
        "failure_reason": _short(failure_reason or (gate.summary if gate and not gate.passed else None), 900),
        "amendments": amendments,
        "amendment_count": checkpoint.amendment_count,
        "restart_count": checkpoint.restart_count,
        "final_report_ref": checkpoint.final_report_ref,
        "final_summary": final_summary,
        "running_process": running,
        "plan_id": plan.plan_id if plan else None,
    }


class Context:
    def __init__(self, control: Path | None, targets: list[Path], ui_state: Path, python: Path, state_roots=()):
        self.control = control
        self.targets = targets
        self.ui_state = ui_state
        self.python = python
        self.state_roots = state_roots
        self.demo = control is None
        self.token = secrets.token_urlsafe(36)
        self.pending = {}
        self.processes = {}
        self.lock = threading.RLock()

    def mission_ids(self):
        rows = []
        runs = self.ui_state / "runs"
        roots = [(root, None) for root in self.state_roots]
        if runs.is_dir():
            roots.extend((root, root.name) for root in runs.iterdir() if root.is_dir())
        for root, expected_id in roots:
            missions = root / "missions"
            if not missions.is_dir():
                continue
            for directory in missions.iterdir():
                mid = directory.name
                if not SAFE_ID.fullmatch(mid) or (expected_id and mid != expected_id):
                    continue
                try:
                    path = directory / "mission.json"
                    if path.is_file() and path.resolve().is_relative_to(root.resolve()):
                        rows.append((path.stat().st_mtime, mid, root))
                except OSError:
                    continue
        rows.sort(reverse=True)
        return rows[:80]

    def state(self, selected=None):
        missions=[]
        if self.demo:
            return {"stage_schema_version": 2, "mode": "demo", "missions": [], "selected": None,
                    "runtime_snapshot": None, "targets": []}
        with self.lock:
            processes=dict(self.processes)
        seen = set()
        for _stamp, mid, root in self.mission_ids():
            if mid in seen:
                continue
            owned = processes.get(mid) if root == self.ui_state / "runs" / mid else None
            p = owned[0] if owned else None
            m=_read_mission(root, mid, running=p is not None and p.poll() is None)
            if m is not None:
                if owned and m["stages"]:
                    m["stages"][0]["status"] = "PASSED"
                m["updated"]=_stamp
                seen.add(mid)
                missions.append(m)
        # The launcher can fail before its first checkpoint. Keep that visible
        # while this server still owns the process; don't create a Mission record.
        for mid, (process, goal) in reversed(list(processes.items())):
            if mid in seen:
                continue
            code = process.poll()
            missions.insert(0, {
                "id": mid, "goal": goal, "status": "STARTING" if code is None else "NOT_RECORDED",
                "running_process": code is None, "todos": [], "events": [],
                "failure_reason": None if code is None else f"Launcher exited ({code}) before writing a checkpoint",
                "stages": [{"id": "preflight", "status": "PASSED"}],
            })
        from harness.compatibility.observability import runtime_journal_path

        runtime = _load_json(runtime_journal_path(self.control, "runtime_snapshot.json"))
        chosen=next((m for m in missions if m["id"] == selected), missions[0] if missions else None)
        runtime_events = _read_jsonl(runtime_journal_path(self.control, "runtime_events.jsonl"))
        return {"stage_schema_version": 2, "mode":"connected", "missions":missions,
                "selected":chosen, "runtime_snapshot":runtime if isinstance(runtime,dict) else None,
                "runtime_events": [_safe_event(row) for row in runtime_events],
                "targets":[{"path":str(p),"name":p.name} for p in self.targets],
                "timestamp":_utc()}

    def model_registry(self):
        """Read-only overview. A registry entry is NOT a qualified/admitted model."""
        if self.control is None:
            return {"models": [], "source": "demo", "notice": "Demo has no real model registry"}
        path = self.control / "config" / "models.yaml"
        try:
            import yaml
        except ImportError:
            return {"models": [], "source": str(path), "notice": "PyYAML unavailable"}
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (yaml.YAMLError, OSError, ValueError) as exc:
            return {"models": [], "source": str(path), "notice": f"Registry unavailable: {type(exc).__name__}"}
        items=[]
        try:
            profiles = yaml.safe_load((path.parent / "execution_profiles_v2.yaml").read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError, ValueError):
            profiles = {}
        profiles = _get(profiles, "profiles", default={})
        models = _get(doc, "models", default={})
        for model_id, raw in (models if isinstance(models, dict) else {}).items():
            if not isinstance(raw, dict):
                continue
            items.append({"model_id": _short(model_id, 90),
                          "display_name": _short(raw.get("display_name") or model_id, 100),
                          "tag": _short(raw.get("ollama_model") or "UNRESOLVED", 190),
                          "roles": [_short(x, 65) for x in raw.get("roles", []) if isinstance(x, str)],
                          "server": _short(raw.get("server"), 70),
                          "profiles": [
                              {"id": profile_id, "tag": _get(profile, "model_tag")}
                              for profile_id, profile in (profiles.items() if isinstance(profiles, dict) else ())
                              if _get(profile, "model_id") == model_id
                          ],
                          "qualified": "NOT_VERIFIED_BY_UI"})
        return {"models": items, "source": str(path),
                "notice": "These are logical registry entries, not proof of model loading, admission or role qualification."}

    def command(self, mission_id, goal, target, mode):
        if self.control is None:
            raise ValueError("Demo mode: production execution is unavailable")
        path=next((p for p in self.targets if str(p)==target), None)
        if path is None:
            raise ValueError("Target must be chosen from the server-side trusted list")
        if not SAFE_ID.fullmatch(mission_id) or not (3 <= len(goal) <= 4000):
            raise ValueError("Invalid mission identity or goal")
        if mode != "auto":
            raise ValueError("Only AUTO mode is supported")
        # Production CLI does not have arbitrary SIMPLE/COMPLEX force flags.
        # The router remains authoritative; mode is a UI preference only.
        if path == self.control or self.control in path.parents or path in self.control.parents:
            raise ValueError("Target and control root must be separate")
        state_root = self.ui_state / "runs" / mission_id
        return [str(self.python), "-m", "harness.mission_runner", "--root", str(self.control), "--workspace", str(path), "--state-root", str(state_root), "--mission-id", mission_id, "--goal=" + goal], state_root

    def preflight(self, body):
        goal=str(body.get("goal", "")).strip()
        target=str(body.get("target", ""))
        mode=str(body.get("mode", "auto"))
        mission_id="ui-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
        cmd, state_root=self.command(mission_id, goal, target, mode)
        try:
            result=subprocess.run([*cmd,"--profile","production","--preflight"],cwd=self.control,
                                  env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                                  capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=40,check=False)
        except (OSError,subprocess.TimeoutExpired) as exc:
            return {"status":"ERROR","detail":str(exc)[:350],"issues":["Preflight could not complete"]}
        try:
            payload=json.loads(result.stdout)
        except ValueError:
            payload={"status":"ERROR","issues":["Preflight returned non-JSON output"],"detail":result.stderr[-350:]}
        ready=result.returncode == 0 and _get(payload, "status")=="READY"
        token=secrets.token_urlsafe(26) if ready else None
        if ready:
            with self.lock:
                self.pending = {key: item for key, item in self.pending.items()
                                if time.monotonic() - item["created"] <= 300}
                if len(self.pending) >= 128:
                    self.pending.pop(next(iter(self.pending)))
                self.pending[token]={"created":time.monotonic(),"id":mission_id,"goal":goal,"target":target,"mode":mode,"cmd":cmd,"state_root":state_root}
        return {"status":"READY" if ready else "BLOCKED", "preflight":payload,
                "mission_id":mission_id,"approval_token":token,
                "warning":"Preflight does not verify model load, resource admission or code safety. Live execution may run generated code."}

    def launch(self, body):
        approval=body.get("approval_token")
        if body.get("confirm") != "EXECUTE" or not isinstance(approval, str):
            raise ValueError("Explicit live execution confirmation is required")
        with self.lock:
            record=self.pending.pop(approval, None)
            if record is None or time.monotonic()-record["created"]>300:
                raise ValueError("Preflight authorization absent or expired. Run preflight again")
            if any(proc.poll() is None for proc, _ in self.processes.values()):
                raise ValueError("Another UI-owned live Mission is running. One at a time for safety")
            mission_id=record["id"]
            state_root=record["state_root"]
            state_root.mkdir(parents=True,exist_ok=False)
            log = state_root / "launch.log"
            log_handle = log.open("w",encoding="utf-8")
            # Invoke the exact production launcher, preserving its runtime guards,
            # physical model lifecycle authority, admission and final cleanup.
            argv=[str(self.python),"-m","harness.integration.production_launcher","--root",str(self.control),
                  "--module","harness.mission_runner","--",*record["cmd"][3:],"--profile","production","--execute"]
            try:
                kwargs={"creationflags":subprocess.CREATE_NEW_PROCESS_GROUP} if os.name=="nt" else {"start_new_session":True}
                proc=subprocess.Popen(argv,cwd=self.control,stdin=subprocess.DEVNULL,stdout=log_handle,
                                      stderr=subprocess.STDOUT,
                                      env={**os.environ, "PYTHONIOENCODING": "utf-8"}, **kwargs)
            finally:
                log_handle.close()
            self.processes[mission_id]=(proc, record["goal"])
        return {"status":"DISPATCHED","mission_id":mission_id,
                "detail":"Production launcher started. Model admission remains controlled by LocalExecute."}


class AppHandler(BaseHTTPRequestHandler):
    server_version = "LocalExecuteControlRoom/0.1"

    @property
    def ctx(self):
        return self.server.context

    def _security_headers(self):
        host=self.headers.get("Host", "")
        if host.split(":")[0].lower() not in {"127.0.0.1", "localhost"}:
            self.send_error(HTTPStatus.FORBIDDEN,"Loopback Host header required")
            return False
        return True

    def _send(self, data, status=200):
        payload=json.dumps(data,ensure_ascii=False,default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Content-Length",str(len(payload)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Content-Security-Policy","default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if not self._security_headers(): return
        parsed=urlsplit(self.path)
        path=parsed.path
        if path == "/api/bootstrap":
            return self._send({"token":self.ctx.token,"demo":self.ctx.demo,
                               "targets":[{"name":p.name,"path":str(p)} for p in self.ctx.targets],
                               "version":"0.1.0-preview"})
        if path == "/api/models":
            return self._send(self.ctx.model_registry())
        if path == "/api/state":
            selected=parse_qs(parsed.query).get("mission",[None])[0]
            return self._send(self.ctx.state(selected))
        if path == "/api/log":
            mid=parse_qs(parsed.query).get("mission",[""])[0]
            if not SAFE_ID.fullmatch(mid):return self._send({"error":"Invalid mission"},400)
            p=self.ctx.ui_state/"runs"/mid/"launch.log"
            if not p.is_file() or not p.resolve().is_relative_to(self.ctx.ui_state):
                return self._send({"lines":[]})
            try:
                with p.open("rb") as f:
                    f.seek(max(0,p.stat().st_size-28_000))
                    lines=f.read().decode("utf-8",errors="replace").splitlines()[-50:]
                # Launcher output may contain sensitive text, so expose it only
                # as a user-requested diagnostic, not default mission overview.
                return self._send({"lines":lines})
            except OSError:
                return self._send({"lines":[]})
        rel=path[1:] if path!="/" else "index.html"
        file=(STATIC/rel).resolve()
        if STATIC.resolve() not in file.parents or not file.is_file():
            self.send_error(404);return
        ext=file.suffix
        ctype={".html":"text/html; charset=utf-8",".css":"text/css; charset=utf-8",".js":"application/javascript; charset=utf-8",".svg":"image/svg+xml"}.get(ext,"application/octet-stream")
        content=file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type",ctype)
        self.send_header("Content-Length",str(len(content)))
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Cache-Control","no-cache")
        self.send_header("Content-Security-Policy","default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        if not self._security_headers():return
        origin=self.headers.get("Origin")
        if origin and origin != "http://" + self.headers.get("Host", ""):
            return self._send({"error":"Origin not allowed"},403)
        if not hmac.compare_digest(self.headers.get("X-UI-Token", ""),self.ctx.token):
            return self._send({"error":"UI session token required"},403)
        if self.headers.get("Content-Type","").split(";")[0].strip().lower()!="application/json":
            return self._send({"error":"JSON required"},415)
        try:
            size=int(self.headers.get("Content-Length","0"))
        except (ValueError, TypeError):
            return self._send({"error":"Invalid Content-Length"},400)
        if size<=0 or size>MAX_POST_BYTES:
            return self._send({"error":"Invalid payload size"},413)
        try:
            obj=json.loads(self.rfile.read(size))
            if not isinstance(obj,dict): raise ValueError("JSON object required")
            if self.path=="/api/preflight":
                return self._send(self.ctx.preflight(obj))
            if self.path=="/api/launch":
                return self._send(self.ctx.launch(obj))
            return self._send({"error":"Unknown endpoint"},404)
        except (ValueError,OSError) as exc:
            return self._send({"error":str(exc)[:450]},400)

    def log_message(self, fmt, *args):
        # Console only: no raw prompts in access logs.
        if self.path.split("?")[0].startswith("/api/"):
            return
        super().log_message(fmt,*args)


def create_server(ctx:Context, host:str="127.0.0.1", port:int=8765):
    if host not in {"127.0.0.1","localhost"}:
        raise ValueError("Only loopback binding is supported")
    srv=ThreadingHTTPServer((host,port),AppHandler)
    srv.context=ctx
    return srv


def main(argv=None):
    ap=argparse.ArgumentParser(prog="localexecute ui", description="LocalExecute Control Room")
    ap.add_argument("--control-root",type=Path,help="LocalExecute checkout (omit for safe demo mode)")
    ap.add_argument("--target",action="append",type=Path,default=[],help="Approved target Git repository, repeatable")
    ap.add_argument("--ui-state",type=Path,help="Storage for UI launches (default: checkout/state/control-room)")
    ap.add_argument("--state-root", action="append", type=Path, default=[],
                    help="Existing harness state root to monitor, repeatable")
    ap.add_argument("--python",type=Path,default=Path(sys.executable),help="Python interpreter with LocalExecute installed")
    ap.add_argument("--port",type=int,default=8765)
    args=ap.parse_args(argv)
    try:
        control=args.control_root.resolve(strict=True) if args.control_root else None
        state_roots = [root.resolve(strict=True) for root in args.state_root]
    except OSError as exc:
        ap.error(str(exc))
    if not control and (args.target or state_roots):
        ap.error("--target and --state-root require --control-root")
    if control and not (control/"harness"/"mission_runner.py").is_file():
        ap.error("--control-root does not look like a LocalExecute source checkout")
    targets=[]
    for raw in args.target:
        try:
            candidate=raw.resolve(strict=True)
        except OSError as exc:
            ap.error(str(exc))
        if not (candidate/".git").exists():
            ap.error(f"--target is not a Git repository: {candidate}")
        targets.append(candidate)
    ui_state = args.ui_state or (control or Path.cwd()) / "state" / "control-room"
    if control:
        state_roots.insert(0, control / "state")
    ctx=Context(control,targets,ui_state.resolve(),args.python.resolve(),state_roots)
    server=create_server(ctx,port=args.port)
    print(f"LocalExecute Control Room | {'DEMO' if ctx.demo else 'CONNECTED'} | http://127.0.0.1:{args.port}",flush=True)
    if ctx.demo:print("Demo mode: no models or shell commands will be executed.",flush=True)
    try:server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:pass
    finally:server.server_close()

if __name__=="__main__":
    main()
