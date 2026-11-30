"""Opt-in Windows supervisor for the booking experiment and serial regression."""

import argparse
from contextlib import contextmanager
import csv
import ctypes as ct
from ctypes import wintypes as win
from datetime import datetime, timezone
import json
import msvcrt
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen
from uuid import uuid4

from harness.supervision.windows import EXTENDEDLIMIT, Windows, win32_failure

from . import docker_e2e


ROOT = docker_e2e.ROOT
STATE = ROOT / "state/resource-stability-12"
RUNTIME = ROOT / "state/autonomous-repair-11-owner-stop/swarm11-owner-4b4d1e5d/runtime.json"
GIB = 1024**3
INTERVAL = 10
MAX_SAMPLES = 4320
MAX_ROW_BYTES = 16384
JOB_PROCESS_LIMIT = 32
MODEL_IMAGES = ("ollama.exe", "ollama app.exe", "llama-server.exe")
MODEL_OBSERVATION_LIMIT = 16
WSL_MAX_CPUS = 4
WSL_MAX_MEMORY = 12 * GIB
MIN_FREE_VRAM_MIB = 12 * 1024
MODEL_PORT = "http://127.0.0.1:11435"
CORE_TARGETED = "core-targeted"
OFFLINE_MODES = ("regression", "native-smoke", CORE_TARGETED)
CORE_TARGETS = (
    "tests/test_desktop_application.py",
    "tests/test_application.py", "tests/test_bootstrap.py", "tests/test_coding_source.py",
    "tests/test_coding_mission.py", "tests/test_coding_worker_efficiency.py",
    "tests/test_compact_worktrees.py", "tests/test_worktree_manager.py",
    "tests/test_router.py", "tests/test_model_runtime.py",
    "tests/test_production_resources_resource_policy.py", "tests/test_recovery_controller.py",
    "tests/test_verification_runner.py", "tests/test_public_evaluation_boundary.py",
    "tests/test_resource_stability.py", "tests/test_booking_repair.py",
    "tests/test_native_booking.py", "tests/test_localexecute_ui.py",
)
PUBLIC_CODING_QUALIFICATION = "coding-public-qualify"
OFFLINE_CODING_MISSION = "coding-offline-e2e"
OFFLINE_DESKTOP_MISSION = "desktop-offline-e2e"
OFFLINE_PROGRESS_REPLAY = "coding-progress-replay"
OFFLINE_OBLIGATION_REPLAY = "coding-obligation-replay"
DOCKER_OFFLINE_MODES = (PUBLIC_CODING_QUALIFICATION, OFFLINE_CODING_MISSION, OFFLINE_DESKTOP_MISSION,
                        OFFLINE_PROGRESS_REPLAY, OFFLINE_OBLIGATION_REPLAY)
LIVE_CODING_MISSION = "coding-live"
CODING_WORKER_PROBES = "coding-worker-probes"
LIVE_MODES = ("live", LIVE_CODING_MISSION, CODING_WORKER_PROBES)
CODING_MISSION_WALL_SECONDS = 1500


class ResourceBlocked(RuntimeError):
    pass


class MemoryPerformance(ct.Structure):
    _fields_ = [("size", win.DWORD)] + [(name, ct.c_size_t) for name in (
        "commit_total", "commit_limit", "commit_peak", "physical_total", "physical_available",
        "system_cache", "kernel_total", "kernel_paged", "kernel_nonpaged", "page_size",
    )] + [(name, win.DWORD) for name in ("handles", "processes", "threads")]


class JobProcessList(ct.Structure):
    _fields_ = [("assigned", win.DWORD), ("count", win.DWORD),
                ("ids", ct.c_size_t * JOB_PROCESS_LIMIT)]


def host_memory():
    query = ct.WinDLL("psapi", use_last_error=True).GetPerformanceInfo
    query.argtypes = [ct.POINTER(MemoryPerformance), win.DWORD]
    query.restype = win.BOOL
    result = MemoryPerformance()
    result.size = ct.sizeof(result)
    Windows.check(query(ct.byref(result), result.size))
    return {
        "available_ram_bytes": result.physical_available * result.page_size,
        "physical_total_bytes": result.physical_total * result.page_size,
        "commit_bytes": result.commit_total * result.page_size,
        "commit_limit_bytes": result.commit_limit * result.page_size,
        "host_processes": result.processes,
        "host_threads": result.threads,
        "host_handles": result.handles,
    }


def query_job(child, information_class, result):
    query = child.backend.k.QueryInformationJobObject
    if not query(child.job, information_class, ct.byref(result), ct.sizeof(result), None):
        raise win32_failure("QueryInformationJobObject", ct.get_last_error())
    return result


def job_pids(child, observations=None):
    # Short-lived Git and Docker CLI processes can exit while the kernel fills
    # the list. Only a complete sample is authoritative, including for cleanup.
    for _ in range(3):
        result = query_job(child, 3, JobProcessList())
        if observations is not None:
            observations.append({"api": "QueryInformationJobObject", "assigned": result.assigned,
                                 "returned": result.count})
        if result.assigned == result.count and result.count <= JOB_PROCESS_LIMIT:
            pids = list(result.ids[:result.count])
            if all(pids) and len(set(pids)) == len(pids):
                return pids
    raise ResourceBlocked("INCOMPLETE_JOB_PROCESS_LIST")


def configure_job(child):
    limits = EXTENDEDLIMIT()
    limits.basic.flags = 0x2000 | 0x8 | 0x20  # kill on close, process count, priority
    limits.basic.active_processes = JOB_PROCESS_LIMIT
    limits.basic.priority = 0x4000  # BELOW_NORMAL_PRIORITY_CLASS
    child.backend.check(child.backend.k.SetInformationJobObject(
        child.job, 9, ct.byref(limits), ct.sizeof(limits)))
    actual = query_job(child, 9, EXTENDEDLIMIT()).basic
    if (actual.flags != limits.basic.flags or actual.active_processes != JOB_PROCESS_LIMIT
            or actual.priority != limits.basic.priority):
        raise ResourceBlocked("JOB_LIMIT_READBACK_MISMATCH")


@contextmanager
def heavy_lock(path):
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise ResourceBlocked("ANOTHER_SWARM_HEAVY_RUN") from exc
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def command(argv, *, timeout=7):
    return subprocess.run(argv, check=True, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout,
                          creationflags=subprocess.CREATE_NO_WINDOW).stdout


def system_exe(name):
    return str(Path(os.environ["SystemRoot"]) / "System32" / name)


def model_processes():
    rows = csv.reader(command([system_exe("tasklist.exe"), "/FO", "CSV", "/NH"]).splitlines())
    return {int(row[1]): row[0] for row in rows if len(row) >= 2 and row[0].casefold() in MODEL_IMAGES}


def model_process_rows(images=MODEL_IMAGES, *, pids=()):
    # A single CIM enumeration supplies creation and ancestry metadata. The
    # process handle below is the authority for the actual Job membership.
    query = " OR ".join(f"Name='{name}'" for name in images)
    if pids:
        if any(type(pid) is not int or pid <= 0 for pid in pids):
            raise ValueError("invalid census PID filter")
        query = f"({query}) AND (" + " OR ".join(f"ProcessId={pid}" for pid in pids) + ")"
    script = r"""
    $ErrorActionPreference='Stop'
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $rows = @(Get-CimInstance Win32_Process -Filter "__QUERY__" | Select-Object -First __LIMIT__)
    if ($rows.Count -eq __LIMIT__) { throw 'Too many model processes' }
    $hash = [Security.Cryptography.SHA256]::Create()
    $result = @(foreach ($row in $rows) {
      $created = if ($row.CreationDate) { $row.CreationDate.ToUniversalTime().ToFileTimeUtc() }
      $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($row.ParentProcessId)" -ErrorAction SilentlyContinue
      $parentCreated = if ($parent.CreationDate) { $parent.CreationDate.ToUniversalTime().ToFileTimeUtc() }
      $cmd = if ($row.CommandLine) {
        [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($row.CommandLine))).Replace('-','').ToLowerInvariant()
      }
      $path = if ($row.ExecutablePath -and $row.ExecutablePath.Length -le 1024) { $row.ExecutablePath }
      [ordered]@{pid=[int]$row.ProcessId; image=$row.Name; executable_path=$path; creation_filetime=$created;
        parent_pid=[int]$row.ParentProcessId; parent_creation_filetime=$(
          if ($parentCreated -and $created -and $parentCreated -le $created) { $parentCreated }
        ); command_sha256=$cmd}
    })
    ConvertTo-Json -InputObject $result -Compress
    """.replace("__QUERY__", query).replace("__LIMIT__", str(MODEL_OBSERVATION_LIMIT + 1))
    return json.loads(command([system_exe("WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile",
                               "-NonInteractive", "-Command", script]))


def model_executable_paths():
    server = docker_e2e.executable("ollama")
    runner = (server.parent / "lib" / "ollama" / "llama-server.exe").resolve(strict=True)
    return {"ollama.exe": server, "llama-server.exe": runner}


def verify_model_membership(child, row):
    backend = child.backend
    started = time.monotonic()
    deadline = started + 0.15
    calls = []
    observed = {"membership": "UNKNOWN", "native_calls": calls, "job_membership": None,
                "image_verified": False, "handle_state": "UNKNOWN", "retries": 0}

    def failure(api, error, **details):
        calls.append({"api": api, "os_error": error, **details})

    def finish(reason):
        observed["decision"] = reason
        observed["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
        if observed["membership"] == "UNKNOWN":
            latest = next((item for item in reversed(calls) if "os_error" in item), None)
            if latest is not None:
                observed.update(failed_api=latest["api"], os_error=latest["os_error"])
        return observed

    handle = backend.k.OpenProcess(0x1000 | 0x100000, False, row["pid"])
    if not handle:
        failure("OpenProcess", ct.get_last_error())
        return finish("NO_HANDLE")
    calls.append({"api": "OpenProcess", "ok": True})

    def wait():
        value = backend.k.WaitForSingleObject(handle, 0)
        error = ct.get_last_error() if value == 0xffffffff else None
        calls.append({"api": "WaitForSingleObject", "result": value,
                      **({"os_error": error} if error is not None else {})})
        return {0: "EXITED", 258: "RUNNING"}.get(value, "UNKNOWN")

    try:
        expected_path = getattr(child, "model_executables", {}).get(row["image"].casefold())
        expected_creation = row["creation_filetime"]
        identity_conflict = False
        image_conflict = False
        for attempt in range(4):
            if attempt:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.025, remaining))
                if time.monotonic() >= deadline:
                    break
                observed["retries"] += 1
            before = wait()
            if "handle_creation_filetime" not in observed:
                try:
                    created = backend.creation(handle)
                except OSError as exc:
                    failure("GetProcessTimes", exc.winerror)
                else:
                    calls.append({"api": "GetProcessTimes", "creation_filetime": created})
                    if created > 0:
                        observed["handle_creation_filetime"] = created
                    # CIM precision is microseconds, FILETIME precision is 100 ns.
                    identity_conflict = expected_creation is not None and created // 10 != expected_creation // 10
            belongs = win.BOOL()
            if not backend.k.IsProcessInJob(handle, child.job, ct.byref(belongs)):
                failure("IsProcessInJob", ct.get_last_error())
                observed["job_membership"] = None
            else:
                observed["job_membership"] = bool(belongs.value)
                calls.append({"api": "IsProcessInJob", "belongs": bool(belongs.value)})
            if not observed["image_verified"] and not image_conflict:
                readers = [("QueryFullProcessImageNameW", "WIN32", lambda: backend.process_image(handle))]
                if before == "RUNNING" and expected_path is not None:
                    readers.extend((
                        ("QueryFullProcessImageNameW", "NATIVE", lambda: backend.process_image(handle, native=True)),
                        ("K32GetProcessImageFileNameW", "NATIVE", lambda: backend.process_image_psapi(handle)),
                    ))
                for index, (api, path_format, read_path) in enumerate(readers):
                    if index and time.monotonic() >= deadline:
                        break
                    try:
                        image = read_path()
                    except (OSError, ValueError) as exc:
                        failure(api, getattr(exc, "winerror", None), format=path_format)
                        continue
                    calls.append({"api": api, "format": path_format, "ok": True})
                    observed["handle_image"] = image
                    try:
                        observed["image_verified"] = expected_path is not None and backend.matches_process_image(
                            image, expected_path, native=path_format == "NATIVE")
                    except OSError as exc:
                        failure(getattr(exc, "win32_api", "VerifyExecutablePath"), exc.winerror,
                                format=path_format)
                        continue
                    image_conflict = not observed["image_verified"]
                    break
            state = wait()
            observed["handle_state"] = state
            if identity_conflict:
                observed["membership"] = "PID_REUSED"
                return finish("CREATION_TIME_MISMATCH")
            if observed["job_membership"] is False and (before == "RUNNING" or state == "RUNNING"):
                observed["membership"] = "FOREIGN"
                return finish("SPECIFIC_JOB_MEMBERSHIP_FALSE")
            if image_conflict:
                observed["membership"] = "IMAGE_MISMATCH"
                return finish("TRUSTED_EXECUTABLE_MISMATCH")
            verified = ("handle_creation_filetime" in observed and observed["image_verified"]
                        and observed["job_membership"] is True)
            if verified and state in {"RUNNING", "EXITED"}:
                observed["membership"] = "OWNED"
                return finish("JOB_AND_EXECUTABLE_CONFIRMED")
            if state == "EXITED":
                return finish("SIGNALED_HANDLE")
        return finish("IDENTITY_RETRY_BUDGET_EXHAUSTED")
    finally:
        backend.k.CloseHandle(handle)


def observe_model_ownership(child):
    observation = {"started_at": datetime.now(timezone.utc).isoformat(), "processes": []}
    try:
        rows = model_process_rows()
        if not isinstance(rows, list) or len(rows) > MODEL_OBSERVATION_LIMIT:
            raise ValueError("invalid model process enumeration")
        seen = set()
        for row in rows:
            if (type(row["pid"]) is not int or row["pid"] <= 0 or row["pid"] in seen
                    or row["image"].casefold() not in MODEL_IMAGES):
                raise ValueError("invalid model process identity")
            seen.add(row["pid"])
            identity = {key: row[key] for key in ("pid", "image", "executable_path", "creation_filetime",
                                                  "parent_pid", "parent_creation_filetime", "command_sha256")}
            observation["processes"].append(identity)
            if type(row["creation_filetime"]) is not int or row["creation_filetime"] <= 0:
                identity["membership"] = "UNKNOWN"
            else:
                identity.update(verify_model_membership(child, identity))
    except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        observation["error"] = type(exc).__name__
    observation["finished_at"] = datetime.now(timezone.utc).isoformat()
    return observation


def check_model_ownership(child, log, supervisor, *, first=None):
    if first is None:
        first = observe_model_ownership(child)
    if "error" not in first and all(p["membership"] == "OWNED" and p["handle_state"] != "UNKNOWN"
                                    for p in first["processes"]):
        return first
    unresolved = [p for p in first["processes"] if p["membership"] != "OWNED" or p.get("handle_state") == "UNKNOWN"]
    observations = []
    if ("error" not in first and unresolved and
            all(reconcilable_model_exit(p) for p in unresolved)):
        # Replace the stale census only when every unresolved PID is absent from
        # a fresh system census and the current Job list. Never label it owned.
        disappeared = {p["pid"] for p in unresolved}
        for _ in range(3):
            current = native_model_census(child, disappeared)
            observations.append(current)
            if "error" in current or current["previous_pids_present"]:
                break
            unknown = [p for p in current["processes"]
                       if p["membership"] != "OWNED" or p.get("handle_state") not in {"RUNNING", "EXITED"}]
            if not unknown:
                log.event("model_ownership_reconciled", first=first, reconciliations=observations,
                          unresolved_disposition="ENDED_OR_STALE_WITHOUT_OWNERSHIP_PROOF")
                return current
            if any(not reconcilable_model_exit(p) for p in unknown):
                break
            disappeared.update(p["pid"] for p in unknown)
    second = observations[-1] if observations else observe_model_ownership(child)
    reason = ("MODEL_PROCESS_TELEMETRY_UNAVAILABLE" if "error" in first or (observations and "error" in second)
              else "UNOWNED_MODEL_PROCESS")
    log.ownership_failure(reason, supervisor=supervisor, launcher=child.identity, first=first, second=second,
                          reconciliations=observations)
    raise ResourceBlocked(reason)


def reconcilable_model_exit(row):
    if row["membership"] != "UNKNOWN":
        return False
    if row.get("failed_api", "OpenProcess") == "OpenProcess" and row.get("os_error") == 87:
        return True
    # Liveness comes from the same handle, never from a path error code.
    # Both fresh OS lists must still independently show the PID absent.
    return (row.get("handle_state") == "EXITED" and "handle_creation_filetime" in row
            and row.get("decision") == "SIGNALED_HANDLE")


def native_model_census(child, previous_pids):
    result = {"started_at": datetime.now(timezone.utc).isoformat(), "processes": [], "job_list_calls": []}
    try:
        rows = child.backend.process_snapshot()
        pids = {pid for pid, _, _ in rows}
        if not rows or len(pids) != len(rows):
            raise ValueError("invalid native process census")
        result["native_pid_count"] = len(rows)
        result["job_pids"] = job_pids(child, result["job_list_calls"])
        result["previous_pids_present"] = sorted(previous_pids & (pids | set(result["job_pids"])))
        for pid, image, parent in rows:
            if image.casefold() not in MODEL_IMAGES:
                continue
            if pid <= 0 or len(result["processes"]) >= MODEL_OBSERVATION_LIMIT:
                raise ValueError("invalid native model census")
            row = {"pid": pid, "image": image, "parent_pid": parent,
                   "parent_creation_filetime": None, "creation_filetime": None}
            result["processes"].append(row | verify_model_membership(child, row))
    except (AttributeError, OSError, TypeError, ValueError, ResourceBlocked) as exc:
        result["error"] = type(exc).__name__
        result["failed_api"] = getattr(exc, "win32_api", None)
        result["os_error"] = getattr(exc, "winerror", None)
    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    return result


def legacy_swarm_processes():
    script = """
    $ErrorActionPreference='Stop'
    $rows=@(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='python3.12.exe'" |
      Where-Object CommandLine -Match 'harness[.]sandbox[.]docker_e2e|harness[.]integration[.]production_launcher|run-full-suite[.]py' |
      Select-Object -ExpandProperty ProcessId)
    ConvertTo-Json -InputObject $rows -Compress
    """
    try:
        output = command([system_exe("WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile",
                          "-NonInteractive", "-Command", script])
        return [int(pid) for pid in json.loads(output)]
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        raise ResourceBlocked("SWARM_PROCESS_ENUMERATION_UNAVAILABLE") from exc


def model_gpu():
    output = command([system_exe("nvidia-smi.exe"),
                      "--query-gpu=memory.total,memory.used,memory.free", "--format=csv,noheader,nounits"])
    devices = [tuple(map(int, row.split(","))) for row in output.splitlines() if row.strip()]
    if not devices or any(len(row) != 3 or min(row) < 0 for row in devices):
        raise ResourceBlocked("GPU_TELEMETRY_UNAVAILABLE")
    return [{"total_mib": total, "used_mib": used, "free_mib": free} for total, used, free in devices]


def optional_windows_counters():
    powershell = system_exe("WindowsPowerShell/v1.0/powershell.exe")
    script = """
    $ErrorActionPreference='Stop'
    $cpu=Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor -Filter "Name='_Total'"
    $disk=Get-CimInstance Win32_PerfFormattedData_PerfDisk_PhysicalDisk -Filter "Name='_Total'"
    $memory=Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory
    $vm=@(Get-Process -Name vmmemWSL,vmmem,com.docker.backend -ErrorAction SilentlyContinue |
      Select-Object Id,ProcessName,WorkingSet64,PrivateMemorySize64,CPU)
    @{cpu_percent=$cpu.PercentProcessorTime;disk_busy_percent=$disk.PercentDiskTime;
      disk_queue=$disk.CurrentDiskQueueLength;pages_input_per_sec=$memory.PagesInputPersec;
      page_reads_per_sec=$memory.PageReadsPersec;vm_processes=$vm} | ConvertTo-Json -Depth 4 -Compress
    """
    try:
        return json.loads(command([powershell, "-NoProfile", "-NonInteractive", "-Command", script]))
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"windows_counters": "UNAVAILABLE"}


def wsl_engine():
    cli = docker_e2e.docker()
    result = cli.run(["info", "--format", "{{.OSType}} {{.NCPU}} {{.MemTotal}} {{.KernelVersion}}"],
                     timeout=8).stdout.split()
    if len(result) != 4 or result[0] != "linux" or "WSL2" not in result[3]:
        raise ResourceBlocked("WSL_DOCKER_NOT_READY")
    raw = subprocess.check_output([system_exe("wsl.exe"), "-d", "docker-desktop",
                                   "--exec", "cat", "/proc/meminfo"], timeout=8,
                                  creationflags=subprocess.CREATE_NO_WINDOW).replace(b"\0", b"")
    swap = re.search(rb"^SwapTotal:\s*([0-9]+)\s+kB\s*$", raw, re.MULTILINE)
    if not swap:
        raise ResourceBlocked("WSL_SWAP_TELEMETRY_UNAVAILABLE")
    return cli, {"cpus": int(result[1]), "memory_bytes": int(result[2]), "kernel": result[3],
                 "swap_bytes": int(swap[1]) * 1024}


def docker_names(cli):
    result = cli.run(["container", "ls", "--all", "--filter", "label=swarm.booking.owner",
                      "--format", "{{.Names}}"], timeout=6)
    return result.stdout.splitlines()


def container_stats(cli, journal):
    if cli is None or not journal.is_file():
        return []
    try:
        from contextlib import closing
        with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", timeout=1, uri=True)) as db:
            rows = db.execute("SELECT name FROM owned LIMIT 2").fetchall()
        if not rows:
            return []
        if len(rows) > 1:
            raise ResourceBlocked("MULTIPLE_OWNED_BOOKING_CONTAINERS")
        name = rows[0][0]
        if not re.fullmatch("swarm-booking-[a-f0-9]{32}", name):
            raise ResourceBlocked("INVALID_CONTAINER_JOURNAL_IDENTITY")
        result = cli.run(["stats", "--no-stream", "--format", "{{json .}}", name], timeout=5)
        return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        if isinstance(exc, ResourceBlocked):
            raise
        return [{"container_stats": "UNAVAILABLE_OR_STAGE_FINISHED"}]


def constraint(sample, *, start=False, live=False):
    available = sample["available_ram_bytes"]
    committed, limit = sample["commit_bytes"], sample["commit_limit_bytes"]
    if not 0 < available <= sample["physical_total_bytes"] or not 0 < committed <= limit:
        return "INVALID_MEMORY_OR_COMMIT_TELEMETRY"
    if available < (16 if start and live else 8 if start else 4) * GIB:
        return "LOW_PHYSICAL_RAM"
    if committed / limit >= (0.80 if start else 0.92) or limit - committed < (8 if start else 3) * GIB:
        return "LOW_COMMIT_HEADROOM"
    return None


class ResourceLog:
    def __init__(self, directory):
        self.directory = directory
        self.count = self.consecutive = 0
        self.first = None
        self.peaks = {}
        self.warnings = set()
        self.started = time.monotonic()

    def event(self, kind, **data):
        if self.count >= MAX_SAMPLES:
            raise ResourceBlocked("RESOURCE_LOG_LIMIT")
        row = {"time": datetime.now(timezone.utc).isoformat(), "kind": kind, **data}
        encoded = json.dumps(row, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_ROW_BYTES:
            raise ResourceBlocked("RESOURCE_SAMPLE_TOO_LARGE")
        with (self.directory / "resources.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(encoded + "\n")
        self.count += 1

    def ownership_failure(self, reason, **details):
        with (self.directory / "process-ownership-failure.json").open("x", encoding="utf-8") as stream:
            json.dump({"schema_version": 1, "reason": reason, **details}, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())

    def sample(self, values):
        reason = constraint(values)
        if reason == "INVALID_MEMORY_OR_COMMIT_TELEMETRY":
            raise ResourceBlocked(reason)
        previous_warnings = self.warnings.copy()
        if values["available_ram_bytes"] < 8 * GIB:
            self.warnings.add("RAM_BELOW_8_GIB")
        if values["commit_bytes"] / values["commit_limit_bytes"] >= 0.85:
            self.warnings.add("COMMIT_AT_LEAST_85_PERCENT")
        if any(device["free_mib"] < 512 for device in values.get("gpu", ())):
            self.warnings.add("GPU_FREE_BELOW_512_MIB")
        if values.get("job_processes", 0) >= JOB_PROCESS_LIMIT - 4:
            self.warnings.add("JOB_NEAR_PROCESS_LIMIT")
        for warning in sorted(self.warnings - previous_warnings):
            print(f"Resource warning {warning}", flush=True)
        for name in ("commit_bytes", "host_processes", "host_threads", "cpu_percent", "disk_busy_percent",
                     "pages_input_per_sec", "page_reads_per_sec", "job_processes"):
            value = values.get(name)
            if isinstance(value, (int, float)):
                self.peaks[name] = max(value, self.peaks.get(name, value))
        self.peaks["min_available_ram_bytes"] = min(values["available_ram_bytes"],
            self.peaks.get("min_available_ram_bytes", values["available_ram_bytes"]))
        gpu_used = max((d["used_mib"] for d in values.get("gpu", ())), default=None)
        if gpu_used is not None:
            self.peaks["gpu_used_mib"] = max(gpu_used, self.peaks.get("gpu_used_mib", gpu_used))
        for device in values.get("vm_processes", ()):
            name, working = device.get("ProcessName"), device.get("WorkingSet64")
            if name and isinstance(working, int):
                key = f"{name}_working_set_bytes"
                self.peaks[key] = max(working, self.peaks.get(key, working))
        for row in values.get("containers", ()):
            cpu = re.fullmatch(r"(\d+(?:\.\d+)?)%", row.get("CPUPerc", ""))
            used = re.match(r"^(\d+(?:\.\d+)?)(B|KiB|MiB|GiB)\s*/", row.get("MemUsage", ""))
            if cpu:
                value = float(cpu[1])
                self.peaks["container_cpu_percent"] = max(value, self.peaks.get("container_cpu_percent", value))
            if used:
                units = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": GIB}
                value = int(float(used[1]) * units[used[2]])
                self.peaks["container_memory_bytes"] = max(value, self.peaks.get("container_memory_bytes", value))
        self.consecutive = self.consecutive + 1 if reason else 0
        self.first = self.first or reason
        self.event("sample", values=values, warnings=sorted(self.warnings), constraint=reason)
        if self.consecutive >= 3:
            raise ResourceBlocked(reason)

    def summary(self, status, reason=None, **extra):
        payload = {"status": status, "reason": reason, "first_failing_constraint": self.first or reason,
                   "elapsed_seconds": round(time.monotonic() - self.started, 2),
                   "warnings": sorted(self.warnings), "peaks": self.peaks, **extra}
        (self.directory / "resource-summary.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(json.dumps(payload), flush=True)


def endpoint_ready():
    with urlopen(MODEL_PORT + "/api/tags", timeout=2) as response:
        return json.load(response)["models"]


def await_startup_ownership(directory, server):
    pending = directory / "ollama-startup.pending"
    pending.write_text(str(server.pid), encoding="ascii")
    approved = directory / "ollama-startup.owned"
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise ResourceBlocked("OWNED_OLLAMA_EXITED")
        if approved.is_file() and approved.read_text(encoding="ascii") == str(server.pid):
            return
        time.sleep(0.1)
    raise ResourceBlocked("OLLAMA_STARTUP_OWNERSHIP_NOT_CONFIRMED")


def certify_startup_ownership(child, directory, supervisor, log):
    pending = directory / "ollama-startup.pending"
    approved = directory / "ollama-startup.owned"
    if not pending.is_file() or approved.is_file():
        return
    pid_text = pending.read_text(encoding="ascii")
    if not pid_text:
        return  # Writer has created the file and will publish its PID next.
    if not pid_text.isascii() or not pid_text.isdecimal():
        raise ResourceBlocked("INVALID_OLLAMA_STARTUP_PID")
    pid = int(pid_text)
    sample = check_model_ownership(child, log, supervisor, first=native_model_census(child, set()))
    if not any(row["pid"] == pid and row["handle_state"] == "RUNNING"
               and row["image"].casefold() == "ollama.exe" for row in sample["processes"]):
        raise ResourceBlocked("OLLAMA_STARTUP_IDENTITY_UNCONFIRMED")
    if pid not in sample["job_pids"] or model_listener_pids() != {pid}:
        raise ResourceBlocked("OLLAMA_LISTENER_IDENTITY_MISMATCH")
    log.event("ollama_startup_ownership_verified", pid=pid, census=sample)
    approved.write_text(pid_text, encoding="ascii")


def model_listener_pids():
    output = command([system_exe("netstat.exe"), "-ano", "-p", "tcp"])
    return {int(row[-1]) for line in output.splitlines() if len(row := line.split()) == 5
            and row[0] == "TCP" and row[1].endswith(":11435") and row[2].endswith(":0")}


def coding_job_identity(directory):
    with (directory / "resources.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            if event["kind"] == "owned_job":
                Windows().verify_child(event["child"], event["supervisor"])
                return event["child"]["job_name"]
    raise ResourceBlocked("CODING_JOB_IDENTITY_NOT_PUBLISHED")


def run_payload(mode, directory, worker, recover_from, coding_request=None):
    """Run inside the Job Object, including the private Ollama process."""
    if mode in (OFFLINE_CODING_MISSION, OFFLINE_DESKTOP_MISSION, OFFLINE_PROGRESS_REPLAY,
                OFFLINE_OBLIGATION_REPLAY):
        if mode == OFFLINE_DESKTOP_MISSION:
            from tests.desktop_offline_e2e import qualify
        elif mode == OFFLINE_PROGRESS_REPLAY:
            from tests.progress_handoff_e2e import qualify
        elif mode == OFFLINE_OBLIGATION_REPLAY:
            from tests.obligation_offline_e2e import qualify
        else:
            from tests.coding_offline_e2e import qualify

        coding_job_identity(directory)
        qualify(directory)
        return 0
    if mode == PUBLIC_CODING_QUALIFICATION:
        from .coding_qualification import qualify

        output = directory / "booking"  # Existing owned-container journal location.
        output.mkdir()
        qualify(output)
        return 0
    if mode == CODING_WORKER_PROBES:
        coding_job_identity(directory)
    with (directory / "workload.log").open("ab", buffering=0) as log:
        env = dict(os.environ)
        if mode == LIVE_CODING_MISSION:
            from .coding_mission import read_admitted_request

            env["SWARM_CODING_JOB"] = coding_job_identity(directory)
        for name in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
            env.pop(name, None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
        prefix = [sys.executable, "-X", "utf8", "-E", "-B", "-u"]
        if mode in OFFLINE_MODES:
            scratch = Path(tempfile.mkdtemp(prefix="swarm12-"))
            env.update(TEMP=str(scratch), TMP=str(scratch))
            # Preserve the prior suite's explicit Git configuration.
            if mode != CORE_TARGETED:
                env["GIT_CONFIG_GLOBAL"] = str(ROOT / "state/semantic-naming-migration/recovery-git.cfg")
                env.pop("GIT_CONFIG_NOSYSTEM", None)
            args = ["-m", "pytest", "-vv", "-ra", f"--basetemp={scratch / 'pytest'}",
                    f"--junitxml={directory / 'pytest.xml'}"]
            if mode == "native-smoke":
                args += ["tests/test_public_native_simple.py::test_standalone_native_simple_completion"]
            elif mode == CORE_TARGETED:
                args += list(CORE_TARGETS)
        elif mode == "recover":
            args = ["-m", "harness.sandbox.docker_e2e", "--recover", "--output", str(recover_from)]
        else:
            args = ["-m", "harness.sandbox.docker_e2e", "--cached-runtime", str(RUNTIME),
                    "--output", str(directory / "booking")]
            if mode == "qualify":
                args += ["--qualify-only"]
            else:
                env.update(OLLAMA_HOST="127.0.0.1:11435", OLLAMA_NUM_PARALLEL="1",
                           OLLAMA_MAX_LOADED_MODELS="1", OLLAMA_MAX_QUEUE="1")
                with (directory / "ollama.log").open("wb") as ollama_log:
                    server = subprocess.Popen([str(docker_e2e.executable("ollama")), "serve"],
                        env=env, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=ollama_log,
                        stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
                (directory / "ollama-pid.txt").write_text(str(server.pid), encoding="ascii")
                from .project_registry import coding_workers

                expected = coding_workers()[worker].ollama_model
                for _ in range(20):
                    if server.poll() is not None:
                        raise ResourceBlocked("OWNED_OLLAMA_EXITED")
                    listeners = model_listener_pids()
                    if listeners - {server.pid}:
                        raise ResourceBlocked("OLLAMA_LISTENER_IDENTITY_MISMATCH")
                    if not listeners:
                        time.sleep(1)
                        continue
                    try:
                        models = endpoint_ready()
                    except (OSError, ValueError):
                        time.sleep(1)
                        continue
                    if expected not in {model["name"] for model in models}:
                        raise ResourceBlocked("SELECTED_MODEL_UNAVAILABLE")
                    break
                else:
                    raise ResourceBlocked("OWNED_OLLAMA_NOT_READY")
                await_startup_ownership(directory, server)
                args += ["--worker", worker]
                if mode == LIVE_CODING_MISSION:
                    request, _, _ = read_admitted_request(coding_request)
                    if request.get("worker_digest") is not None:
                        match = next(model for model in models if model["name"] == expected)
                        if match.get("digest", "").removeprefix("sha256:") != request["worker_digest"]:
                            raise ResourceBlocked("CODING_WORKER_DIGEST_MISMATCH")
                    args = ["-m", "harness.integration.production_launcher", "--root", str(ROOT),
                            "--module", "harness.sandbox.coding_mission", "--",
                            "--request", str(coding_request), "--output", str(directory / "booking"),
                            "--worker", worker]
                elif mode == CODING_WORKER_PROBES:
                    args = ["-m", "harness.sandbox.coding_worker_probe", str(directory), worker]
        try:
            code = subprocess.run(
                [*prefix, *args], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, check=False,
                timeout={LIVE_CODING_MISSION: CODING_MISSION_WALL_SECONDS,
                         CODING_WORKER_PROBES: 780, CORE_TARGETED: 600}.get(mode),
            ).returncode
        except subprocess.TimeoutExpired as exc:
            raise ResourceBlocked("CODING_LAUNCHER_TIMEOUT") from exc
        if mode == LIVE_CODING_MISSION and not (directory / "booking/mission-result.json").is_file():
            raise ResourceBlocked("CODING_LAUNCHER_EXITED_WITHOUT_TERMINAL_EVIDENCE")
        return code


def supervise(mode, directory, worker, *, recover_from=None, preflight_only=False, coding_request=None):
    log = ResourceLog(directory)
    cli = None
    child = None
    reason = None
    code = 2
    extra = {}
    try:
        initial = host_memory()
        log.event("preflight", mode=mode, memory=initial)
        if reason := constraint(initial, start=True, live=mode in LIVE_MODES):
            raise ResourceBlocked(reason)
        legacy = legacy_swarm_processes()
        if legacy:
            log.event("concurrent_workload", pids=legacy)
            raise ResourceBlocked("EXISTING_SWARM_CONTROLLER")
        if (mode in (*LIVE_MODES, *DOCKER_OFFLINE_MODES)
                or mode in OFFLINE_MODES) and model_processes():
            raise ResourceBlocked("PREEXISTING_MODEL_PROCESS")
        if mode not in OFFLINE_MODES:
            cli, engine = wsl_engine()
            log.event("docker_engine", **engine)
            if mode != "recover" and docker_names(cli):
                raise ResourceBlocked("EXISTING_BOOKING_CONTAINERS")
        if mode in LIVE_MODES:
            if mode == LIVE_CODING_MISSION:
                from .coding_mission import prepare_worktree_stage, read_admitted_request

                request, source, _ = read_admitted_request(coding_request)
                from .coding_worker import WORKER_ID, CodingBudgetExceeded, verify_worker_probe

                if request.get("worker", WORKER_ID) != worker:
                    raise ResourceBlocked("CODING_WORKER_MISSION_MISMATCH")
                if "worker_digest" in request:
                    try:
                        verify_worker_probe(ROOT, worker, request["worker_digest"])
                    except CodingBudgetExceeded as exc:
                        raise ResourceBlocked(str(exc)) from exc
                booking = directory / "booking"
                booking.mkdir()
                try:
                    proof = prepare_worktree_stage(source, request["mission"], booking)
                except Exception as exc:
                    raise ResourceBlocked(f"CODING_WORKTREE_PREFLIGHT_FAILED: {type(exc).__name__}: {exc}") from exc
                log.event("coding_worktree_preflight", git=proof["git"], base=proof["base"])
            if (engine["cpus"] > WSL_MAX_CPUS or engine["memory_bytes"] > WSL_MAX_MEMORY
                    or engine["swap_bytes"] > 2 * GIB):
                raise ResourceBlocked("WSL_ENGINE_ABOVE_LIVE_RESOURCE_PROFILE")
            try:
                model_rows = model_process_rows()
                if not isinstance(model_rows, list) or len(model_rows) > MODEL_OBSERVATION_LIMIT:
                    raise ValueError("invalid model process enumeration")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise ResourceBlocked("MODEL_PROCESS_TELEMETRY_UNAVAILABLE") from exc
            if model_rows:
                raise ResourceBlocked("PREEXISTING_MODEL_PROCESS")
            try:
                gpu = model_gpu()
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise ResourceBlocked("GPU_TELEMETRY_UNAVAILABLE") from exc
            log.event("gpu_admission", devices=gpu)
            if max(device["free_mib"] for device in gpu) < MIN_FREE_VRAM_MIB:
                raise ResourceBlocked("LOW_GPU_FREE_VRAM")
            if model_listener_pids():
                raise ResourceBlocked("PREEXISTING_OLLAMA_ENDPOINT")
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind(("127.0.0.1", 11435))
        if preflight_only:
            code = 0
            return code
        windows = Windows()
        supervisor = windows.parent_identity()
        argv = [sys.executable, "-E", "-B", "-u", "-m", "harness.sandbox.resource_stability", mode,
                "--output", str(directory), "--worker", worker, "--payload"]
        if recover_from is not None:
            argv += ["--recover-from", str(recover_from)]
        if coding_request is not None:
            argv += ["--coding-request", str(coding_request)]
        child = windows.spawn(argv, ROOT, dict(os.environ), uuid4().hex)
        configure_job(child)
        if mode in LIVE_MODES:
            child.model_executables = model_executable_paths()
        log.event("owned_job", child=child.identity, supervisor=supervisor, process_limit=JOB_PROCESS_LIMIT,
                  priority="below_normal", regression_shards=1 if mode in OFFLINE_MODES else None)
        child.resume()
        next_sample = 0.0
        while (observed := child.poll()) is None:
            if (directory / "stop.request").exists():
                raise ResourceBlocked("OWNER_STOP_REQUEST")
            if time.monotonic() >= next_sample:
                ids = job_pids(child)
                values = host_memory()
                values.update(owned_pids=ids, job_processes=len(ids))
                values.update(optional_windows_counters())
                try:
                    values["gpu"] = model_gpu()
                except (OSError, ValueError, ResourceBlocked, subprocess.SubprocessError) as exc:
                    if mode in LIVE_MODES:
                        raise ResourceBlocked("GPU_TELEMETRY_UNAVAILABLE") from exc
                    values["gpu_status"] = "UNAVAILABLE"
                if mode in LIVE_MODES:
                    ownership = check_model_ownership(child, log, supervisor)
                    certify_startup_ownership(child, directory, supervisor, log)
                    values["model_pids"] = {
                        p["pid"]: p["image"] for p in ownership["processes"] if p["handle_state"] == "RUNNING"
                    }
                    keys = ("pid", "image", "parent_pid", "parent_creation_filetime",
                            "handle_creation_filetime", "membership", "handle_state")
                    values["model_ownership"] = {
                        "started_at": ownership["started_at"], "finished_at": ownership["finished_at"],
                        "processes": [{key: p[key] for key in keys} | {key: p.get(key) for key in
                                      ("native_calls", "handle_image", "job_membership", "image_verified",
                                       "decision", "elapsed_ms", "retries")} for p in ownership["processes"]],
                    }
                if (mode in OFFLINE_MODES or mode in DOCKER_OFFLINE_MODES) and model_processes():
                    raise ResourceBlocked("MODEL_PROCESS_DURING_REGRESSION")
                values["containers"] = container_stats(cli, directory / "booking/docker.sqlite")
                log.sample(values)
                awaiting_ownership = mode in LIVE_MODES and not (directory / "ollama-startup.owned").is_file()
                next_sample = time.monotonic() + (0.25 if awaiting_ownership else INTERVAL)
            time.sleep(0.25)
        code = observed
        payload_failure = directory / "payload-failure.json"
        if code and payload_failure.is_file():
            reason = json.loads(payload_failure.read_text(encoding="utf-8"))["constraint"]
    except KeyboardInterrupt:
        reason = "OWNER_INTERRUPT"
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ResourceBlocked) else f"RESOURCE_MONITOR_ERROR: {type(exc).__name__}: {exc}"
        if api := getattr(exc, "win32_api", None):
            extra["native_failure"] = {"api": api, "os_error": exc.winerror}
    finally:
        if child is not None:
            try:
                if job_pids(child):
                    child.terminate()
                deadline = time.monotonic() + 10
                while job_pids(child) and time.monotonic() < deadline:
                    time.sleep(0.1)
                extra["job_empty"] = not job_pids(child)
            except (OSError, ResourceBlocked) as exc:
                extra["job_cleanup_error"] = str(exc)
            finally:
                child.close()
            if not extra.get("job_empty"):
                reason = reason or "OWNED_JOB_CLEANUP_UNCONFIRMED"
            if cli is not None:
                booking = directory / "booking"
                pins, journal = booking / "runtime.json", booking / "docker.sqlite"
                if (reason or code) and extra.get("job_empty") and mode in (
                    LIVE_CODING_MISSION, OFFLINE_CODING_MISSION, OFFLINE_DESKTOP_MISSION, OFFLINE_PROGRESS_REPLAY,
                    OFFLINE_OBLIGATION_REPLAY,
                ):
                    from .coding_mission import recover_worktree_stage

                    try:
                        outputs = [booking]
                        if mode == OFFLINE_CODING_MISSION:
                            outputs += [booking / "judge-replan", booking / "judge-replan-changed"]
                        elif mode == OFFLINE_DESKTOP_MISSION:
                            outputs.append(booking / "public-only")
                        elif mode == OFFLINE_PROGRESS_REPLAY:
                            outputs += [booking / scenario for scenario in ("historical", "wrong", "global", "replan")]
                        elif mode == OFFLINE_OBLIGATION_REPLAY:
                            from benchmarks.experts21c.tasks import TASKS
                            outputs += [booking / task for task in TASKS]
                        swarm_root = ROOT if mode == LIVE_CODING_MISSION else directory / "config-root"
                        extra["recovered_worktrees"] = {root.name: recover_worktree_stage(root, swarm_root=swarm_root)
                                                         for root in outputs}
                        for root in outputs:
                            if reason and root != booking and (root / "mission-id").is_file():
                                extra.setdefault("nested_missions", {})[root.name] = (
                                    docker_e2e.settle_interrupted_mission(root, reason))
                            docker_e2e.clear_abandoned_signers(root)
                    except Exception as exc:
                        extra["worktree_cleanup_error"] = str(exc)
                try:
                    if reason and extra.get("job_empty") and (booking / "mission").is_dir():
                        extra.update(docker_e2e.settle_interrupted_mission(booking, reason))
                        docker_e2e.clear_abandoned_signers(booking / "mission")
                    if reason and extra.get("job_empty") and mode in (LIVE_CODING_MISSION, OFFLINE_CODING_MISSION):
                        docker_e2e.clear_abandoned_signers(booking)
                    if reason and extra.get("job_empty") and pins.is_file() and journal.is_file():
                        runtime = json.loads(pins.read_text(encoding="utf-8"))
                        backend_type = docker_e2e.DockerSandboxBackend
                        if mode in (*DOCKER_OFFLINE_MODES, LIVE_CODING_MISSION):
                            from .coding_verification import PythonCodingBackend

                            backend_type = PythonCodingBackend
                        backend = backend_type(
                            cli, image=runtime["image"], executable_pin=runtime["python"], journal=journal)
                        backend.recover_expired()
                    extra["remaining_booking_containers"] = docker_names(cli)
                    if extra["remaining_booking_containers"]:
                        reason = reason or "BOOKING_CONTAINER_CLEANUP_PENDING"
                except Exception as exc:
                    extra["docker_cleanup_error"] = str(exc)
                    reason = reason or "BOOKING_CLEANUP_UNCONFIRMED"
        status = ("INTERRUPTED" if child is not None else "BLOCKED") if reason else "PASS" if code == 0 else "FAIL"
        log.summary(status, reason, child_exit_code=code, **extra)
    return 2 if reason else code


def main(argv=None):
    from .project_registry import coding_workers

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("qualify", "live", "regression", "native-smoke", "recover",
                                         *DOCKER_OFFLINE_MODES, LIVE_CODING_MISSION,
                                         CODING_WORKER_PROBES, CORE_TARGETED))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--worker", default="qwen27_heavy_quality",
                        choices=tuple(coding_workers()))
    parser.add_argument("--payload", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--recover-from", type=Path)
    parser.add_argument("--coding-request", type=Path)
    args = parser.parse_args(argv)
    directory = args.output.resolve()
    if args.mode in LIVE_MODES and not args.preflight_only and directory.is_relative_to(ROOT):
        parser.error("live evidence must use an external disposable directory")
    if (args.mode == LIVE_CODING_MISSION) != (args.coding_request is not None):
        parser.error("coding-live requires exactly one admitted coding request")
    if (args.mode == "recover") != (args.recover_from is not None):
        parser.error("recover requires exactly one previous evidence path")
    recover_from = args.recover_from.resolve() if args.recover_from is not None else None
    if recover_from is not None and (recover_from / "booking/runtime.json").is_file():
        recover_from /= "booking"
    if args.payload:
        try:
            return run_payload(args.mode, directory, args.worker, recover_from, args.coding_request)
        except Exception as exc:
            with (directory / "workload.log").open("a", encoding="utf-8") as stream:
                stream.write(f"{type(exc).__name__}: {exc}\n")
            if isinstance(exc, ResourceBlocked):
                (directory / "payload-failure.json").write_text(
                    json.dumps({"constraint": str(exc)}), encoding="utf-8")
            return 2
    STATE.mkdir(parents=True, exist_ok=True)
    directory.mkdir()
    print(f"Resource and workload evidence {directory}", flush=True)
    try:
        with heavy_lock(STATE / "heavy.lock"):
            return supervise(args.mode, directory, args.worker, recover_from=recover_from,
                             preflight_only=args.preflight_only, coding_request=args.coding_request)
    except ResourceBlocked as exc:
        ResourceLog(directory).summary("BLOCKED", str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
