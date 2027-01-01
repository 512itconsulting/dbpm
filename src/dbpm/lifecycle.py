from __future__ import annotations

import json
import hashlib
import os
import shutil
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any

from .errors import ExecutionError
from .source import _tree_files, _tree_sha256


LIFECYCLE_RECEIPT_SCHEMA = "dbpm.installed-lifecycle.v1"
LIFECYCLE_RECEIPT_FILE = "lifecycle-receipt.json"


def operation_plan_digest(plan: dict[str, object]) -> str:
    canonical = dict(plan)
    canonical.pop("operation", None)
    return hashlib.sha256(json.dumps(canonical, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def snapshot_plan(plan: dict[str, object], *, runtime_prefix: str | None = None) -> dict[str, object]:
    """Snapshot directory sources into an immutable copy, and record a tamper-check
    baseline for zip-extracted sources without relocating them."""
    result = deepcopy(plan)
    store = _store_path(runtime_prefix)
    for package_plan in _package_plans(result):
        source = package_plan.get("source")
        if not isinstance(source, dict):
            continue
        source_type = source.get("type")
        if source_type == "directory":
            root = Path(str(source.get("path") or "")).resolve()
            expected = str(source.get("checksum") or "")
            checksum = _tree_sha256(root)
            if expected and checksum != expected:
                raise ExecutionError(
                    f"Mutable package changed after planning: {root}; plan again before execution"
                )
            destination = store / "artifacts" / checksum
            if not destination.exists():
                temporary = store / "artifacts" / f".{checksum}.{os.getpid()}.tmp"
                temporary.mkdir(parents=True, mode=0o700, exist_ok=False)
                try:
                    for item in _tree_files(root):
                        relative = item.relative_to(root)
                        target = temporary / relative
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(item, target)
                    if _tree_sha256(temporary) != checksum:
                        raise ExecutionError(f"Lifecycle snapshot verification failed for {root}")
                    temporary.replace(destination)
                except Exception:
                    shutil.rmtree(temporary, ignore_errors=True)
                    raise
            _rewrite_package_paths(package_plan, root, destination, checksum)
        elif source_type == "zip":
            extracted = source.get("work_path")
            if not extracted:
                continue
            extracted_root = Path(str(extracted))
            package_plan["snapshot"] = {
                "path": str(extracted_root),
                "checksum": _tree_sha256(extracted_root),
                "checksum_alg": "TREE-SHA-256",
            }
    _refresh_runtime_graph(result)
    runtime = result.get("application_runtime")
    if isinstance(runtime, dict):
        runtime["receipt_backed"] = True
    return result


def write_lifecycle_receipt(plan: dict[str, object], *, runtime_prefix: str | None) -> Path:
    path = lifecycle_receipt_path(runtime_prefix)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    payload = {"schema": LIFECYCLE_RECEIPT_SCHEMA, "plan": plan}
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)
    return path


def write_pending_lifecycle_receipt(plan: dict[str, object], *, runtime_prefix: str | None) -> Path:
    """Persist a candidate plan without replacing the installed receipt."""
    directory = _store_path(runtime_prefix) / "pending"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = directory / f"{uuid.uuid4().hex}.json"
    _write_receipt(path, plan)
    return path


def update_pending_lifecycle_receipt(path: Path, plan: dict[str, object]) -> None:
    if path.parent.name != "pending" or not path.is_file():
        raise ExecutionError(f"Pending lifecycle receipt is unavailable: {path}")
    _write_receipt(path, plan)


def load_pending_lifecycle_receipts(*, runtime_prefix: str | None) -> list[tuple[Path, dict[str, object]]]:
    directory = _store_path(runtime_prefix) / "pending"
    return [(path, _load_receipt(path)) for path in sorted(directory.glob("*.json"))]


def promote_pending_lifecycle_receipt(path: Path, *, runtime_prefix: str | None) -> None:
    if path.parent != _store_path(runtime_prefix) / "pending":
        raise ExecutionError(f"Unexpected pending lifecycle receipt: {path}")
    plan = _load_receipt(path)
    operation = plan.get("operation")
    if not isinstance(operation, dict) or operation.get("plan_digest") != operation_plan_digest(plan):
        raise ExecutionError(f"Pending lifecycle receipt plan digest mismatch: {path}")
    active = lifecycle_receipt_path(runtime_prefix)
    if active.exists():
        history = active.parent / "history"
        history.mkdir(parents=True, mode=0o700, exist_ok=True)
        backup = history / f"{uuid.uuid4().hex}.json"
        shutil.copy2(active, backup)
        os.chmod(backup, 0o600)
    path.replace(active)


def _write_receipt(path: Path, plan: dict[str, object]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps({"schema": LIFECYCLE_RECEIPT_SCHEMA, "plan": plan},
                                   indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def _load_receipt(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ExecutionError(f"Lifecycle receipt is unavailable or invalid: {path}") from exc
    if payload.get("schema") != LIFECYCLE_RECEIPT_SCHEMA or not isinstance(payload.get("plan"), dict):
        raise ExecutionError(f"Unsupported lifecycle receipt: {path}")
    plan = payload["plan"]
    _verify_snapshots(plan)
    return plan


def _verify_snapshots(plan: dict[str, object]) -> None:
    for package_plan in _package_plans(plan):
        snapshot = package_plan.get("snapshot")
        if not isinstance(snapshot, dict):
            continue
        root = Path(str(snapshot.get("path") or ""))
        expected = str(snapshot.get("checksum") or "")
        if not root.is_dir() or _tree_sha256(root) != expected:
            raise ExecutionError(
                f"Installed lifecycle snapshot checksum mismatch for {root}; no hook was executed"
            )


def load_lifecycle_receipt(*, runtime_prefix: str | None) -> dict[str, object]:
    return _load_receipt(lifecycle_receipt_path(runtime_prefix))


def lifecycle_receipt_path(runtime_prefix: str | None) -> Path:
    return _store_path(runtime_prefix) / LIFECYCLE_RECEIPT_FILE


def _store_path(runtime_prefix: str | None) -> Path:
    if runtime_prefix:
        return Path(runtime_prefix).expanduser().resolve() / ".dbpm" / "lifecycle"
    configured = os.environ.get("DBPM_LIFECYCLE_CACHE")
    return Path(configured).expanduser().resolve() if configured else Path(".dbpm-cache/installations").resolve()


def _package_plans(plan: dict[str, object]) -> list[dict[str, object]]:
    packages = plan.get("packages")
    if isinstance(packages, list):
        return [item for item in packages if isinstance(item, dict)]
    return [plan]


def _rewrite_package_paths(plan: dict[str, object], old: Path, new: Path, checksum: str) -> None:
    plan["snapshot"] = {"path": str(new), "checksum": checksum, "checksum_alg": "TREE-SHA-256"}
    source = plan.get("source")
    if isinstance(source, dict):
        source["path"] = str(new)
        source["snapshot_of"] = str(old)
    for field in ("execution", "lifecycle"):
        value = plan.get(field)
        if isinstance(value, dict):
            _rewrite_mapping_paths(value, old, new)
    for field in ("pre_actions", "post_actions"):
        actions = plan.get(field)
        if isinstance(actions, list):
            for action in actions:
                if isinstance(action, dict):
                    _rewrite_mapping_paths(action, old, new)
    runtime = plan.get("runtime_package")
    if isinstance(runtime, dict):
        _rewrite_mapping_paths(runtime, old, new)
        runtime["package_root"] = str(new)
        artifact = runtime.get("artifact")
        if isinstance(artifact, dict):
            artifact["checksum"] = checksum
            artifact["checksum_alg"] = "TREE-SHA-256"


def _rewrite_mapping_paths(value: dict[str, Any], old: Path, new: Path) -> None:
    for key, item in value.items():
        if isinstance(item, dict):
            _rewrite_mapping_paths(item, old, new)
        elif isinstance(item, list):
            for nested in item:
                if isinstance(nested, dict):
                    _rewrite_mapping_paths(nested, old, new)
        elif isinstance(item, str) and key in ("ref", "script_ref"):
            try:
                relative = Path(item).resolve().relative_to(old)
            except (ValueError, OSError):
                continue
            value[key] = str(new / relative)


def _refresh_runtime_graph(plan: dict[str, object]) -> None:
    packages = _package_plans(plan)
    runtime = plan.get("application_runtime")
    if not isinstance(runtime, dict):
        return
    by_name = {
        item.get("runtime_package", {}).get("package"): item.get("runtime_package")
        for item in packages
        if isinstance(item.get("runtime_package"), dict)
    }
    payloads = runtime.get("payloads")
    if isinstance(payloads, list):
        runtime["payloads"] = [by_name.get(item.get("package"), item) if isinstance(item, dict) else item for item in payloads]
