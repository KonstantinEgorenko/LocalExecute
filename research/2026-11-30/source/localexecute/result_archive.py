"""Minimal durable export of public artifacts already checked by the result composer."""

from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from harness.sandbox import bootstrap
from .application import ApplicationError, MAX_DOCUMENT_BYTES, _submission_path, _write_json, read_json
from .result import render_result

FILES = {"resources": "resources.json", "receipt": "receipt.json", "accepted_diff": "accepted.diff",
         "public_diff": "public.diff", "summary": "result.txt", "public_verification": "public-verification.json"}


def manifest_hash(view):
    return sha256(json.dumps(view, ensure_ascii=True, sort_keys=True, allow_nan=False,
                            separators=(",", ":")).encode("ascii")).hexdigest()


def _content(path):
    with bootstrap.safe_path(path).open("rb") as stream:
        data = stream.read(MAX_DOCUMENT_BYTES + 1)
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ApplicationError("EVIDENCE_TOO_LARGE", "Exported artifact exceeds the read limit")
    return data


def read_archive(run_id):
    root = _submission_path(run_id) / "result"
    manifest = read_json(root / "manifest.json")
    if manifest is None:
        return None
    view = manifest["result"]
    if (manifest["schema_version"] != 1 or view["run_id"] != run_id
            or manifest["sha256"] != manifest_hash(view)):
        raise ApplicationError("INVALID_RESULT_ARCHIVE", "The result manifest does not match this run")
    for row in view["artifacts"]:
        path = root / FILES[row["kind"]]
        if Path(row["path"]) != path or sha256(_content(path)).hexdigest() != row["sha256"]:
            raise ApplicationError("INVALID_RESULT_ARCHIVE", "An exported artifact failed integrity validation")
    return view


def archive(run_id, view):
    parent = _submission_path(run_id)
    parent.mkdir(parents=True, exist_ok=True)
    final = parent / "result"
    temporary = bootstrap.safe_path(parent / (".result-" + uuid4().hex))
    temporary.mkdir()
    try:
        files = {row["kind"]: _content(Path(row["path"])) for row in view["artifacts"] if row["kind"] in FILES}
        files["summary"] = render_result({**view, "artifacts": [], "receipt":
                                         {"sha256": view["receipt"]["sha256"]} if view["receipt"] else None}).encode("utf-8")
        if view["public_verification"] is not None:
            _write_json(temporary / FILES["public_verification"], view["public_verification"])
            files["public_verification"] = _content(temporary / FILES["public_verification"])
            (temporary / FILES["public_verification"]).unlink()
        rows = []
        for kind, content in files.items():
            path = temporary / FILES[kind]
            path.write_bytes(content)
            rows.append({"kind": kind, "path": str(final / path.name), "sha256": sha256(content).hexdigest()})
        view = {**view, "artifacts": rows}
        if view["receipt"]:
            view["receipt"] = {key: value for key, value in view["receipt"].items() if key != "path"}
            if "receipt" in files:
                view["receipt"]["path"] = str(final / FILES["receipt"])
        _write_json(temporary / "manifest.json", {"schema_version": 1, "result": view,
                                                "sha256": manifest_hash(view)})
        try:
            temporary.rename(final)
        except OSError:
            if not final.is_dir():
                raise
        return read_archive(run_id)
    finally:
        if temporary.exists():
            for path in temporary.iterdir():
                path.unlink()
            temporary.rmdir()
