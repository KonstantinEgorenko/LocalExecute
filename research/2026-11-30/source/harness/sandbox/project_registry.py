"""Owner-local project enrollments for the existing supervised Python profile."""

from dataclasses import dataclass
import json
from pathlib import Path
import re

from .coding_source import CodingAdmissionError, admitted_path, plain, read_small
from .execution_authority import canonical, digest


ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "state/bootstrap-17/projects.json"
VERIFIERS = ROOT / "state/bootstrap-17/project-verifiers"
IDENTIFIER = re.compile(r"[a-z][a-z0-9-]{0,47}")
DIGEST = re.compile(r"[0-9a-f]{64}")
SYMBOL = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
NEW_TEST = re.compile(r"tests/test_[A-Za-z0-9_]+\.py")
TEST_SPEC = {"command": "visible-pytest", "directory": "tests"}
PROFILE = "python-stdlib-pytest/1"
EVIDENCE_REVIEW_PROFILE = "evidence-grounded-review/1"
EDIT_SCOPE = "CODING_EDIT_SCOPE"
BASELINE_WORKER = "qwen27_heavy_quality"
MAX_MISSION_SECONDS = 1400


def coding_workers(root=ROOT):
    from harness.config import ConfigLoader
    from harness.models import ModelRegistry
    from harness.simple_worker_v2.model_adapter import ADAPTERS

    registry = ModelRegistry.from_loader(ConfigLoader(root))
    return {name: model for name in registry.logical_ids
            if (model := registry.get(name)).model_tag_known
            and model.runtime.get("backend") == "ollama"
            and model.runtime.get("execution") == "gpu_worker"
            and model.runtime.get("coding_adapter") in ADAPTERS}


@dataclass(frozen=True)
class CodingScope:
    readable: tuple[str, ...]
    editable: tuple[str, ...]
    allow_new_tests: bool

    @property
    def immutable(self):
        return tuple(path for path in self.readable if path not in self.editable)

    def new_test(self, path):
        return (self.allow_new_tests and NEW_TEST.fullmatch(path) is not None
                and all(path.casefold() != existing.casefold() for existing in self.readable))

    def can_edit(self, path):
        return path in self.editable or self.new_test(path)

    def description(self):
        return {"readable_files": list(self.readable), "editable_existing_files": list(self.editable),
                "immutable_files": list(self.immutable), "allowed_new_file_patterns":
                    ["tests/test_[A-Za-z0-9_]+.py"] if self.allow_new_tests else [],
                "allow_new_tests": self.allow_new_tests, "tools": ["VIEW", "SEARCH", "EDIT", "FINISH"]}


class ProjectAdmissionError(CodingAdmissionError):
    pass


def _require(condition, code="INVALID_PROJECT_REGISTRY"):
    if not condition:
        raise ProjectAdmissionError(code)


@dataclass(frozen=True)
class Project:
    record: dict

    @property
    def id(self):
        return self.record["project_id"]

    @property
    def root(self):
        return Path(self.record["repository_identity"]["root"])

    @property
    def editable(self):
        return tuple(self.record["editable_files"])

    @property
    def identity(self):
        return digest(self.record)

    def scope(self, source):
        _require(set(self.editable) <= source.files.keys(), "PROJECT_SCOPE_CHANGED")
        return CodingScope(tuple(sorted(source.files)), self.editable, self.record["allow_new_tests"])

    def approve(self, source, objective, assurance, integration, *, worker=BASELINE_WORKER, legacy_integration=None):
        snapshot = self.record["base_snapshot"]
        _require(source.root == self.root and (self.root / ".git").resolve(strict=True) ==
                 Path(self.record["repository_identity"]["git_dir"])
                 and source.commit == snapshot["commit"] and source.snapshot == snapshot["sha256"]
                 and not source.working_status, "PROJECT_BASE_CHANGED")
        self.scope(source)
        contract = self.contract(objective, assurance)
        _require(self.record["qualification_fingerprint"] == integration or (
            contract is None and self.record["qualification_fingerprint"] == legacy_integration
        ), "PROJECT_QUALIFICATION_STALE")
        _require(assurance in self.record["assurance_modes"], "ASSURANCE_NOT_ENROLLED")
        _require(worker in (contract["workers"] if contract else self.worker_profiles),
                 "WORKER_NOT_ENROLLED")
        if assurance == "independent":
            verifier = self.verifier(contract)
            _require(verifier["module"] + ".py" in source.files, "PROJECT_SCOPE_CHANGED")
        return contract

    @property
    def worker_profiles(self):
        budget = self.record["resource_budget"]
        return budget.get("workers") or {budget["worker"]: None}

    def contract(self, objective, assurance):
        if "mission_contracts" not in self.record:
            _require(objective.strip() in self.record["approved_objectives"], "OBJECTIVE_NOT_ENROLLED")
            return None
        matches = [row for row in self.record["mission_contracts"]
                   if (row["objective"], row["assurance"]) == (objective.strip(), assurance)]
        _require(len(matches) == 1, "MISSION_CONTRACT_NOT_ENROLLED")
        return matches[0]

    def verifier(self, contract=None):
        claim = (contract or self.record)["independent_authority"]
        _require(isinstance(claim, dict), "INDEPENDENT_AUTHORITY_UNAVAILABLE")
        try:
            path = VERIFIERS / (claim["id"] + ".json")
            plain(VERIFIERS, directory=True)
            _require(path.absolute() == path.resolve(strict=True), "INDEPENDENT_AUTHORITY_UNAVAILABLE")
            document = json.loads(read_small(path, 16 * 1024))
            _require(digest(document) == claim["sha256"], "INDEPENDENT_AUTHORITY_CHANGED")
            from .coding_verification import EXACT_INTEGER_PROFILE, exact_integer_rows

            fields = {"schema_version", "module", "function", "independent", "global"}
            integer_profile = document.get("value_profile") == EXACT_INTEGER_PROFILE
            _require(set(document) == (fields | {"value_profile"} if integer_profile else fields)
                     and document["schema_version"] == (2 if integer_profile else 1) and SYMBOL.fullmatch(document["module"])
                     and SYMBOL.fullmatch(document["function"]), "INVALID_INDEPENDENT_AUTHORITY")
            for stage in ("independent", "global"):
                rows = document[stage]
                _require(isinstance(rows, list) and 1 <= len(rows) <= 32
                         and all(isinstance(row, dict) and set(row) == {"args", "expected"}
                                 and isinstance(row["args"], list) and len(row["args"]) <= 8 for row in rows)
                         and len(canonical(rows)) <= 4096, "INVALID_INDEPENDENT_AUTHORITY")
                if integer_profile:
                    exact_integer_rows(rows)
            return document
        except (OSError, TypeError, KeyError, ValueError) as exc:
            raise ProjectAdmissionError("INDEPENDENT_AUTHORITY_UNAVAILABLE") from exc


def _record(raw):
    fields = {
        "project_id", "profile_id", "repository_identity", "base_snapshot", "editable_files",
        "allow_new_tests", "public_tests", "independent_authority", "runtime", "resource_budget",
        "assurance_modes", "acceptance", "approved_objectives", "qualification_fingerprint",
    }
    _require(isinstance(raw, dict))
    modern = "mission_contracts" in raw
    if modern:
        fields = fields - {"approved_objectives", "independent_authority"} | {"mission_contracts"}
    _require(set(raw) == fields)
    _require(IDENTIFIER.fullmatch(raw["project_id"]) and raw["profile_id"] == PROFILE)
    identity, base, runtime = (raw[key] for key in ("repository_identity", "base_snapshot", "runtime"))
    _require(set(identity) == {"root", "git_dir"} and all(Path(p).is_absolute() for p in identity.values()))
    _require(set(base) == {"commit", "sha256"} and re.fullmatch("[0-9a-f]{40}", base["commit"])
             and DIGEST.fullmatch(base["sha256"]))
    _require(set(runtime) == {"image", "python"} and re.fullmatch("sha256:[0-9a-f]{64}", runtime["image"])
             and DIGEST.fullmatch(runtime["python"]))
    _require(raw["public_tests"] == TEST_SPEC and raw["acceptance"] == "existing-coding-gates/1")
    scopes = raw["editable_files"]
    _require(isinstance(scopes, list) and 1 <= len(scopes) <= 16 and len(set(scopes)) == len(scopes)
             and all(admitted_path(path) and path.endswith(".py") for path in scopes)
             and type(raw["allow_new_tests"]) is bool)
    budget = raw["resource_budget"]
    if modern:
        _require(set(budget) == {"workers", "mission_seconds"}
                 and type(budget["mission_seconds"]) is int and 600 <= budget["mission_seconds"] <= MAX_MISSION_SECONDS
                 and isinstance(budget["workers"], dict) and budget["workers"]
                 and set(budget["workers"]) <= coding_workers().keys()
                 and all(DIGEST.fullmatch(pin) for pin in budget["workers"].values()))
    else:
        _require(budget == {"worker": BASELINE_WORKER, "mission_seconds": MAX_MISSION_SECONDS})
    modes = raw["assurance_modes"]
    _require(isinstance(modes, list) and modes and len(set(modes)) == len(modes)
             and set(modes) <= {"public-only", "independent"})
    _require(DIGEST.fullmatch(raw["qualification_fingerprint"]))
    if modern:
        rows = raw["mission_contracts"]
        _require(isinstance(rows, list) and 1 <= len(rows) <= 32)
        for row in rows:
            _require(set(row) - {"review_profile", "adaptive_edit_formats", "execution_profile"} == {"id", "objective", "requirements", "outputs", "assurance",
                                  "verification_profile", "independent_authority", "workers", "mission_seconds"},
                     "INVALID_MISSION_CONTRACT")
            _require("adaptive_edit_formats" not in row or type(row["adaptive_edit_formats"]) is bool,
                     "INVALID_ADAPTIVE_EDIT_FORMATS")
            if "review_profile" in row:
                _require(row["review_profile"] == EVIDENCE_REVIEW_PROFILE and row["assurance"] == "independent",
                         "INVALID_MISSION_REVIEW_PROFILE")
            if "execution_profile" in row:
                _require(row["execution_profile"] == "minimal-public/1" and row["assurance"] == "public-only"
                         and len(scopes) == 1, "INVALID_MINIMAL_EXECUTION_PROFILE")
            _require(IDENTIFIER.fullmatch(row["id"]) and _goal(row["objective"])
                     and row["objective"] == row["objective"].strip()
                     and isinstance(row["requirements"], list) and all(_goal(goal) for goal in row["requirements"])
                     and row["outputs"] == (["patch", "regression-test"] if raw["allow_new_tests"] else ["patch"])
                     and row["assurance"] in modes and row["verification_profile"] == PROFILE
                     and isinstance(row["workers"], list) and row["workers"]
                     and set(row["workers"]) <= budget["workers"].keys()
                     and type(row["mission_seconds"]) is int
                     and 600 <= row["mission_seconds"] <= budget["mission_seconds"]
                     and (row["independent_authority"] is not None) == (row["assurance"] == "independent"),
                     "INVALID_MISSION_CONTRACT")
            _authority(row["independent_authority"])
        _require(len({row["id"] for row in rows}) == len({(row["objective"], row["assurance"])
                                                         for row in rows}) == len(rows))
    else:
        _authority(raw["independent_authority"])
        goals = raw["approved_objectives"]
        _require(isinstance(goals, list) and 1 <= len(goals) <= 8 and all(_goal(goal) for goal in goals))
    return Project(raw)


def _goal(value):
    return isinstance(value, str) and 1 <= len(value.strip()) <= 4000


def _authority(value):
    _require(value is None or (set(value) == {"id", "sha256"} and IDENTIFIER.fullmatch(value["id"])
                              and DIGEST.fullmatch(value["sha256"])))


def projects():
    if not REGISTRY.exists() and not REGISTRY.is_symlink():
        return ()
    try:
        _require(REGISTRY.absolute() == REGISTRY.resolve(strict=True))
        raw = json.loads(read_small(REGISTRY, 256 * 1024))
        _require(set(raw) == {"schema_version", "projects"} and raw["schema_version"] in (1, 2)
                 and isinstance(raw["projects"], list) and len(raw["projects"]) <= 64)
        _require(raw["schema_version"] == 2 or all("mission_contracts" not in row for row in raw["projects"]))
        rows = tuple(_record(row) for row in raw["projects"])
        _require(len({p.id for p in rows}) == len({p.root for p in rows}) == len(rows))
        return rows
    except (OSError, TypeError, KeyError, ValueError) as exc:
        raise ProjectAdmissionError("INVALID_PROJECT_REGISTRY") from exc


def find(root):
    return next((project for project in projects() if project.root == Path(root)), None)
