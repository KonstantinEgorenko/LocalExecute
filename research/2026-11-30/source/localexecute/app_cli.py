"""Local JSON command adapter for desktop and other trusted clients."""

import argparse
import json
from pathlib import Path
import sys

from . import application as app
from .result import render_result
from harness.sandbox.project_registry import coding_workers


def main(argv=None):
    parser = argparse.ArgumentParser(prog="localexecute app")
    parser.add_argument("--json-v1", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    operators = {"doctor": app.doctor, "setup": app.setup, "list": app.list_missions,
                 "models": app.list_models, "resources": app.get_system_resources, "projects": app.list_projects}
    readers = {"status": app.get_mission_status, "result": app.get_mission_result,
               "artifacts": app.list_result_artifacts, "stop": app.request_stop, "events": app.get_mission_events}
    for name in operators:
        commands.add_parser(name)
    for name in readers:
        command = commands.add_parser(name)
        command.add_argument("run_id")
        if name == "result":
            command.add_argument("--text", action="store_true")
        if name == "events":
            command.add_argument("--after", type=int, default=0)
            command.add_argument("--limit", type=int, default=100)
    submit = commands.add_parser("submit")
    submit.add_argument("--repo", type=Path, required=True)
    submit.add_argument("--objective", required=True)
    submit.add_argument("--confirm-execution", action="store_true")
    submit.add_argument("--request-id")
    submit.add_argument("--worker", choices=tuple(coding_workers()))
    submit.add_argument("--assurance", choices=("independent", "public-only"), default="independent")
    inspect = commands.add_parser("inspect")
    inspect.add_argument("--repo", type=Path, required=True)
    inspect.add_argument("--objective")
    inspect.add_argument("--worker", choices=tuple(coding_workers()))
    inspect.add_argument("--assurance", choices=("independent", "public-only"), default="independent")
    args = parser.parse_args(argv)

    def emit(value):
        print(json.dumps({"schema_version": 1, "data": value} if args.json_v1 else value, ensure_ascii=True))

    try:
        if args.command in operators:
            value = operators[args.command]()
        elif args.command == "submit":
            value = app.submit_mission(app.MissionSubmission(args.repo, args.objective, args.confirm_execution,
                                                             args.assurance, args.request_id, args.worker))
        elif args.command == "inspect":
            value = app.inspect_project(args.repo, args.objective, args.assurance, args.worker)
        elif args.command == "events":
            value = app.get_mission_events(args.run_id, after_sequence=args.after, limit=args.limit)
        else:
            value = readers[args.command](args.run_id)
        if args.command == "result" and args.text:
            if hasattr(sys.stdout, "reconfigure") and sys.stdout.encoding:
                sys.stdout.reconfigure(encoding="utf-8", errors="strict")
            print(render_result(value))
        else:
            emit(value)
        return value.get("exit_code", 0) if isinstance(value, dict) else 0
    except app.ApplicationError as exc:
        emit({"status": "ERROR", "code": exc.code, "message": str(exc)})
        return 2
    except app.bootstrap.PROBE_ERRORS as exc:
        emit({"status": "ERROR", "code": "LOCAL_OPERATION_FAILED", "type": type(exc).__name__})
        return 2
