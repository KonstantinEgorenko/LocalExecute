"""Deterministic projection of bootstrap-controlled Mission results."""

from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3

from harness.mission.store import JsonMissionStore, MissionStoreError
from harness.sandbox import bootstrap
from harness.sandbox.coding_verification import CART_COMMANDS, PROJECT_COMMANDS
from harness.sandbox.execution_authority import digest
from harness.sandbox.snapshot_protocol import COMMANDS

from .application import ApplicationError, _events, _submission_path, read_json


def _accepted(booking, checkpoint):
    gate = checkpoint.completion_gate
    if checkpoint.state.value != "COMPLETED" or gate is None or not gate.passed:
        return None
    ledger = bootstrap.safe_path(booking / "mission/booking-evidence.sqlite")
    if not ledger.is_file():
        return None
    mission = checkpoint.spec.mission_id
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        row = db.execute("SELECT snapshot, receipt FROM acceptance WHERE mission=?", (mission,)).fetchone()
        if row is None:
            return None
        snapshot, raw = row
        receipt = json.loads(raw)
        if (receipt.get("mission"), receipt.get("snapshot")) != (mission, snapshot) or digest(receipt) not in gate.evidence_ids:
            return None
        commands = (PROJECT_COMMANDS if getattr(checkpoint.spec, "global_constraints", {}).get("project_id")
                    else CART_COMMANDS if mission.startswith("coding-") else COMMANDS)
        evidence = {command: json.loads(value) for command, value in db.execute(
            "SELECT command, evidence FROM stages WHERE mission=? AND snapshot=?", (mission, snapshot))}
        if set(evidence) != set(commands) or [digest(evidence[key]) for key in commands] != receipt.get("stages"):
            return None
        public = evidence[commands[0]]["observation"]["payload"]
        independent = [evidence[key]["verdict"]["payload"]["accepted"] for key in commands[1:]]
        if public["exit_code"] != 0 or any(item is not True for item in independent):
            return None
        submitted = db.execute("SELECT patch FROM submissions WHERE mission=? AND snapshot=?",
                               (mission, snapshot)).fetchone()
        return receipt, public["pytest"], submitted[0] if submitted else None


def _judge(status):
    cursor = 0
    verdict = None
    while rows := _events(status, after_sequence=cursor, limit=200):
        for row in rows:
            if row["event_type"] == "JUDGE_FINISHED":
                verdict = row.get("verdict")
        cursor = rows[-1]["sequence"]
    return verdict


def _changed_files(patch):
    files = set()
    before = after = 0
    for line in patch.split("\n"):
        if before or after:
            before -= line.startswith((" ", "-"))
            after -= line.startswith((" ", "+"))
            continue
        hunk = re.match(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
        if hunk:
            before, after = (int(value) if value is not None else 1 for value in hunk.groups())
        elif line.startswith("+++ b/"):
            files.add(line.removeprefix("+++ b/"))
    return sorted(files)


def compose_result(status: dict) -> dict:
    run_id, mid = status["run_id"], status["mission_id"]
    output = bootstrap.evidence(run_id)
    booking = output / "booking"
    resources = status.get("resources") or {}
    request = (read_json(bootstrap.STATE / "requests" / (run_id + ".json"))
               or read_json(_submission_path(run_id) / "submission.json") or {})
    view = {"run_id": run_id, "mission_id": mid, "mode": status["mode"],
            "objective": request.get("objective"), "terminal_status": None,
            "completed_work": [], "changed_files": [], "public_verification": None,
            "independent_verification": None, "judge": None, "runtime_seconds": resources.get("elapsed_seconds"),
            "limitations": [], "artifacts": [], "receipt": None}
    if bootstrap.safe_path(output / "resource-summary.json").is_file():
        view["artifacts"].append({"kind": "resources", "path": str(output / "resource-summary.json")})
    if resources.get("status") in {"BLOCKED", "INTERRUPTED", "FAIL"}:
        view["terminal_status"] = "FAILED" if resources["status"] == "FAIL" else resources["status"]
        view["limitations"].append(resources.get("reason") or "Supervisor reported a failed run")
    dispatch = status.get("dispatch") or {}
    if not mid and (dispatch.get("exit_code") or dispatch.get("status") == "LAUNCH_ERROR"):
        view["terminal_status"] = "BLOCKED"
        view["limitations"].append("The dispatcher exited before creating a Mission")
    if mid:
        missions = bootstrap.safe_path(booking / "mission/missions")
        path = bootstrap.safe_path(missions / mid / "mission.json")
        if path.is_file():
            try:
                checkpoint = JsonMissionStore(missions).load(mid)
                view["objective"] = checkpoint.spec.raw_objective
                view["durable_state"] = checkpoint.state.value
                view["terminal_status"] = view["terminal_status"] or (
                    checkpoint.state.value if checkpoint.state.value in {
                        "COMPLETED", "PUBLIC_COMPLETED", "FAILED", "BLOCKED",
                    } else None)
                view["completed_work"] = list(checkpoint.completed_todo_ids)
                view["judge"] = _judge(status)
                if checkpoint.failure_reason and checkpoint.failure_reason not in view["limitations"]:
                    view["limitations"].append(checkpoint.failure_reason)
                complete = _accepted(booking, checkpoint)
                if complete:
                    receipt, counts, patch = complete
                    view["receipt"] = {"snapshot": receipt["snapshot"], "sha256": digest(receipt)}
                    view["public_verification"] = {"status": "PASSED", "pytest": counts}
                    view["independent_verification"] = "ACCEPT"
                    receipt_path = booking / "acceptance-receipt.json"
                    if read_json(receipt_path) == receipt:
                        view["receipt"]["path"] = str(receipt_path)
                        view["artifacts"].append({"kind": "receipt", "path": str(receipt_path)})
                    if patch is not None:
                        view["changed_files"] = _changed_files(patch)
                        diff = bootstrap.safe_path(booking / "accepted.diff")
                        if diff.is_file() and diff.read_bytes() == patch.encode("utf-8"):
                            view["artifacts"].append({"kind": "accepted_diff", "path": str(diff)})
            except (MissionStoreError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
                raise ApplicationError("INVALID_RESULT_EVIDENCE", "Could not validate the recorded result") from exc
    if view["receipt"] is None:
        view["limitations"].append("Independent acceptance is not established by the available durable evidence")
        if request.get("assurance") == "public-only":
            public = read_json(booking / "public-result.json")
            report = read_json(booking / "mission-result.json")
            if (public and report and view["mission_id"] and public.get("mission") == mid
                    and public.get("assurance") == "PUBLIC_ONLY"
                    and report.get("assurance_status") == "PUBLIC_VERIFIED"):
                diff = bootstrap.safe_path(booking / "public.diff")
                if diff.is_file() and diff.stat().st_size <= 8 * 1024 * 1024:
                    patch = diff.read_bytes()
                    if sha256(patch).hexdigest() == public["patch_sha256"]:
                        view["terminal_status"] = "PUBLIC_VERIFIED"
                        view["changed_files"] = _changed_files(patch.decode("utf-8"))
                        view["public_verification"] = {"status": "PASSED", "pytest": public["pytest"]}
                        view["artifacts"].append({"kind": "public_diff", "path": str(diff)})
    return view


def render_result(result: dict) -> str:
    """Plain text for a desktop panel or CLI, without another model call."""
    rows = [str(result["objective"] or "Objective unavailable"),
            f"Status — {result['terminal_status'] or 'running or unavailable'}",
            "Completed work — " + (", ".join(result["completed_work"]) or "none recorded"),
            "Changed files — " + (", ".join(result["changed_files"]) or "none established"),
            "Public verification — " + (str(result["public_verification"]) if result["public_verification"] else "unavailable"),
            f"Independent verification — {result['independent_verification'] or 'unavailable'}",
            f"Judge — {result['judge'] or 'unavailable'}",
            f"Runtime — {result['runtime_seconds']} s" if result["runtime_seconds"] is not None else "Runtime unavailable"]
    rows.extend(result["limitations"])
    if result["receipt"]:
        rows.append("Receipt — " + result["receipt"].get("path", result["receipt"]["sha256"]))
    rows.extend(artifact["path"] for artifact in result["artifacts"] if artifact["kind"] != "receipt")
    return "\n".join(rows)
