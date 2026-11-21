"""Bounded daily delivery: scope evidence, analysis artifacts and build eligibility."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path, PurePosixPath

import yaml

MAX_TURNS = 8
MAX_TARGETS = 30
POLICY = "operation.v1"


def active(task):
    return task.get("execution_mode") == "operation" and task.get("kind") == "delivery"


def scope_from_markdown(markdown):
    blocks = [b for b in re.findall(r"```ya?ml[^\n]*\n(.*?)```", markdown, re.S)
              if re.match(r"\s*operation_scope\s*:", b)]
    if len(blocks) != 1:
        raise ValueError("submit exactly one operation_scope YAML block")
    scope = (yaml.safe_load(blocks[0]) or {}).get("operation_scope")
    if not isinstance(scope, dict) or scope.get("effect") != "maintained_files":
        raise ValueError("operation_scope.effect must be maintained_files; other effects require the standard flow")
    targets = scope.get("targets")
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS:
        raise ValueError("operation_scope needs 1..30 exact project-relative file targets")
    clean = []
    for target in targets:
        if not isinstance(target, str) or not target or "\\" in target or ":" in target or any(c in target for c in "*?["):
            raise ValueError("targets must be exact relative file paths")
        parts = PurePosixPath(target).parts
        if PurePosixPath(target).is_absolute() or any(p in ("..", ".git", "runtime", "runs") for p in parts):
            raise ValueError("target is outside maintained project files")
        if target != PurePosixPath(target).as_posix() or target.endswith("/"):
            raise ValueError("target must be a normalized file path")
        if (parts[-1] in ("AGENTS.md", "role.md", "config.yaml", "project.yaml", "jobs.yaml", ".env")
                or "sql" in parts or target.startswith(("config/", "scripts/deploy", "src/assistant_kernel/core/project_template/"))):
            raise ValueError("identity, permissions, scheduling, deployment and migrations require the standard flow")
        clean.append(target)
    verification = str(scope.get("verification") or "").strip()
    if not verification:
        raise ValueError("operation_scope needs a concrete verification method")
    return {"effect": "maintained_files", "targets": sorted(set(clean)), "verification": verification}


def authority(task):
    contract = task.get("documents", {}).get("task_contract") or {}
    scope = contract.get("operation_scope")
    if not active(task) or not task.get("source_message_id") or not contract.get("sha256") or not scope:
        raise ValueError("operation requires a user request and a valid scoped brief")
    if contract.get("operation_scope_error"):
        raise ValueError(contract["operation_scope_error"])
    if contract.get("model_plan") or contract.get("model_plan_error"):
        raise ValueError("model capability setup requires the standard approved design flow")
    return {"policy": POLICY, "source_message_id": str(task["source_message_id"]),
            "contract_sha": contract["sha256"], "scope": scope}


def expanded(task):
    previous = task.get("documents", {}).get("operation_authority")
    current = authority(task)
    return bool(previous and (current["scope"]["effect"] != previous["scope"]["effect"] or
                              not set(current["scope"]["targets"]) <= set(previous["scope"]["targets"])))


def within_budget(task):
    start = task.get("documents", {}).get("operation_budget_start", 0)
    return task.get("turn_count", 0) - start < MAX_TURNS


def authorized(task):
    try:
        return task.get("documents", {}).get("operation_authority") == authority(task)
    except ValueError:
        return False


def check_targets(task, paths):
    if not authorized(task):
        raise PermissionError("operation execution authority is missing or outdated")
    allowed = set(task["documents"]["operation_authority"]["scope"]["targets"])
    if not paths:
        raise ValueError("no maintained file changed; verify the existing target and submit an operation report in operate")
    if any(p not in allowed for p in paths):
        raise PermissionError("candidate changes exceed the operation brief; return to operate or escalate")


def selected_artifacts(markdown: str, workspace: Path, vault: Path):
    """Bind the report to exact versions selected in its own markdown, including intentionally reused files."""
    blocks = [block for block in re.findall(r"```ya?ml[^\n]*\n(.*?)```", markdown, re.S)
              if re.match(r"\s*operation_artifacts\s*:", block)]
    if len(blocks) > 1:
        raise ValueError("use one operation_artifacts list")
    rows = yaml.safe_load(blocks[0])["operation_artifacts"] if blocks else []
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("operation_artifacts must be a list of at most 100 files")
    result, seen = [], set()
    root = workspace.parent
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str):
            raise ValueError("each selected artifact needs path and sha256")
        name = row["path"]
        relative = PurePosixPath(name)
        if (not relative.parts or relative.is_absolute() or relative.as_posix() != name
                or ".." in relative.parts or "\\" in name or ":" in name):
            raise ValueError("invalid operation artifact path")
        path = (vault if name.startswith(root.relative_to(vault).as_posix() + "/") else workspace) / name
        if (path.resolve() != path.absolute() or not path.is_relative_to(root) or path in seen
                or not path.is_file() or path.stat().st_size > 20 * 1024 * 1024):
            raise ValueError("invalid, duplicate or unavailable operation artifact")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != row.get("sha256"):
            raise ValueError("selected operation artifact changed or has the wrong sha256")
        result.append({"path": path.relative_to(vault).as_posix(), "size": len(data), "sha256": digest})
        seen.add(path)
    return result


def artifact_manifest(folder: Path, vault: Path):
    """Record only this invocation's regular files, with hashes; symlinks never become deliveries."""
    artifacts = []
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise ValueError("operation artifacts cannot contain symbolic links")
        if path.is_file():
            if path.stat().st_size > 20 * 1024 * 1024 or len(artifacts) >= 100:
                raise ValueError("operation output exceeds 100 files or 20 MiB per file")
            artifacts.append({"path": path.relative_to(vault).as_posix(), "size": path.stat().st_size,
                              "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    return artifacts
