from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dbpm import cli, executor
from dbpm.connect import connect_string
from dbpm.core_operation import OperationLease, OperationRecord, OperationStep
from dbpm.db import ApplicationState, TargetIdentity
from dbpm.errors import DbpmError, ExecutionError
from dbpm.lifecycle import (
    lifecycle_receipt_path, load_lifecycle_receipt, load_pending_lifecycle_receipts,
    operation_plan_digest, promote_pending_lifecycle_receipt, update_pending_lifecycle_receipt,
    write_lifecycle_receipt,
)


def _plan(*, runtime: bool = False) -> dict[str, object]:
    plan: dict[str, object] = {
        "mode": "install",
        "package": {"name": "demo", "application_name": "DEMO", "version": "1.0.0"},
        "execution": {"script": "deploy.sql", "script_ref": "deploy.sql", "arguments": []},
        "lifecycle": {"install": {"path": "deploy.sql", "ref": "deploy.sql"}},
        "pre_actions": [], "post_actions": [],
    }
    if runtime:
        plan["application_runtime"] = {"root_package": "demo", "payloads": [], "commands": []}
    return plan


def _record(digest: str, operation_id: str = "core-id") -> OperationRecord:
    return OperationRecord(operation_id, "APPLICATION:DEMO", 1, "RECOVERABLE",
                           digest, None, None, None)


def _stamp_target(plan: dict[str, object]) -> None:
    plan["operation_target"] = {"service": "service", "schema": "schema"}
    plan["operation"]["plan_digest"] = operation_plan_digest(plan)
    update_pending_lifecycle_receipt(Path(plan["operation"]["pending_receipt_path"]), plan)


def _resume_args(prefix: Path):
    return cli._build_parser().parse_args([
        "resume", "--application", "DEMO", "--runtime-prefix", str(prefix),
        "--connect", "user/pass@db",
    ])


def _mock_resume_policy(monkeypatch):
    monkeypatch.setattr(cli, "_connect_spec", lambda args: connect_string("user/pass@db"))
    monkeypatch.setattr(cli, "_resolve_policy_for_plan", lambda *a, **kw: SimpleNamespace(
        evaluate=lambda *a, **kw: {"result": "allowed"}
    ))
    monkeypatch.setattr(cli, "_get_installed_state", lambda *a: None)
    monkeypatch.setattr(cli, "get_target_identity", lambda **kw: TargetIdentity("service", "schema"))


def test_crash_after_core_start_attaches_id_to_pending_receipt(tmp_path, monkeypatch):
    old = _plan(runtime=True)
    old["package"]["version"] = "0.9.0"
    write_lifecycle_receipt(old, runtime_prefix=str(tmp_path))
    plan = cli._prepare_composite_plan(_plan(runtime=True), runtime_prefix=str(tmp_path),
                                       connect=connect_string("user/pass@db"))
    _stamp_target(plan)
    digest = plan["operation"]["plan_digest"]
    assert "operation_id" not in plan["operation"]
    assert load_lifecycle_receipt(runtime_prefix=str(tmp_path))["package"]["version"] == "0.9.0"
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw: _record(digest))
    monkeypatch.setattr(cli, "get_operation_scopes", lambda **kw:
                        ["APPLICATION:DEMO", "SCHEMA_RUNTIME"])
    _mock_resume_policy(monkeypatch)
    recovered = cli._build_installed_resume_plan(_resume_args(tmp_path))
    pending = load_pending_lifecycle_receipts(runtime_prefix=str(tmp_path))
    assert recovered["operation"]["operation_id"] == "core-id"
    assert pending[0][1]["operation"]["operation_id"] == "core-id"
    assert load_lifecycle_receipt(runtime_prefix=str(tmp_path))["package"]["version"] == "0.9.0"


def test_resume_rejects_receipt_for_another_database(tmp_path, monkeypatch):
    plan = cli._prepare_composite_plan(_plan(runtime=True), runtime_prefix=str(tmp_path),
                                       connect=connect_string("user/pass@db"))
    _stamp_target(plan)
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw:
                        _record(plan["operation"]["plan_digest"]))
    monkeypatch.setattr(cli, "get_operation_scopes", lambda **kw:
                        ["APPLICATION:DEMO", "SCHEMA_RUNTIME"])
    _mock_resume_policy(monkeypatch)
    monkeypatch.setattr(cli, "get_target_identity", lambda **kw:
                        TargetIdentity("another-service", "schema"))
    with pytest.raises(DbpmError, match="target differs"):
        cli._build_installed_resume_plan(_resume_args(tmp_path))


def test_ambiguous_pending_receipts_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_connect_spec", lambda args: connect_string("user/pass@db"))
    first = cli._prepare_composite_plan(_plan(runtime=True), runtime_prefix=str(tmp_path),
                                        connect=connect_string("user/pass@db"))
    second = cli._prepare_composite_plan(_plan(runtime=True), runtime_prefix=str(tmp_path),
                                         connect=connect_string("user/pass@db"))
    _stamp_target(first)
    _stamp_target(second)
    assert first["operation"]["plan_digest"] == second["operation"]["plan_digest"]
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw:
                        _record(first["operation"]["plan_digest"]))
    monkeypatch.setattr(cli, "get_operation_scopes", lambda **kw:
                        ["APPLICATION:DEMO", "SCHEMA_RUNTIME"])
    with pytest.raises(DbpmError, match="found 2"):
        cli._build_installed_resume_plan(_resume_args(tmp_path))


@pytest.mark.parametrize("installed_status,expected_script", [
    ("R", "upgrade.sql"), (None, "deploy.sql"),
])
def test_resume_uses_recorded_upgrade_mode_for_started_package(
    tmp_path, monkeypatch, installed_status, expected_script,
):
    plan = _plan(runtime=True)
    plan["mode"] = "upgrade"
    plan["lifecycle"]["upgrade"] = {"path": "upgrade.sql", "ref": "upgrade.sql"}
    plan["execution"].update(script="upgrade.sql", script_ref="upgrade.sql")
    prepared = cli._prepare_composite_plan(plan, runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    _stamp_target(prepared)
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw:
                        _record(prepared["operation"]["plan_digest"]))
    monkeypatch.setattr(cli, "get_operation_scopes", lambda **kw:
                        ["APPLICATION:DEMO", "SCHEMA_RUNTIME"])
    _mock_resume_policy(monkeypatch)
    monkeypatch.setattr(cli, "_get_installed_state", lambda *a:
                        {"application_name": "DEMO", "deploy_status": installed_status}
                        if installed_status else None)
    resumed = cli._build_installed_resume_plan(_resume_args(tmp_path))
    assert resumed["execution"]["script"] == expected_script



def test_resume_rejects_tampered_initiating_mode(tmp_path, monkeypatch):
    plan = cli._prepare_composite_plan(_plan(), runtime_prefix=str(tmp_path),
                                       connect=connect_string("user/pass@db"))
    _stamp_target(plan)
    digest = plan["operation"]["plan_digest"]
    plan["operation"]["initiating_mode"] = "upgrade"
    update_pending_lifecycle_receipt(Path(plan["operation"]["pending_receipt_path"]), plan)
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw: _record(digest))
    _mock_resume_policy(monkeypatch)
    with pytest.raises(DbpmError, match="initiating mode differs"):
        cli._build_installed_resume_plan(_resume_args(tmp_path))



@pytest.mark.parametrize("tampered_value", [True, "true"])
def test_resume_rejects_runtime_only_flag_on_normal_receipt(tmp_path, monkeypatch, tampered_value):
    plan = _plan()
    plan["mode"] = "reinstall"
    prepared = cli._prepare_composite_plan(plan, runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    _stamp_target(prepared)
    digest = prepared["operation"]["plan_digest"]
    prepared["operation"]["runtime_only"] = tampered_value
    update_pending_lifecycle_receipt(Path(prepared["operation"]["pending_receipt_path"]),
                                     prepared)
    assert operation_plan_digest(prepared) == digest
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw: _record(digest))
    _mock_resume_policy(monkeypatch)
    with pytest.raises(DbpmError, match="runtime-only flag differs"):
        cli._build_installed_resume_plan(_resume_args(tmp_path))


def test_executor_rejects_runtime_only_flag_without_reconciliation_plan(monkeypatch):
    plan = _plan()
    plan["mode"] = "resume"
    plan["operation"] = {"runtime_only": True, "initiating_mode": "install"}
    monkeypatch.setattr(executor, "check_core", lambda **kw: None)
    monkeypatch.setattr(executor, "get_target_identity", lambda **kw:
                        pytest.fail("unverified operation reached Core"))
    with pytest.raises(ExecutionError, match="Runtime-only flag differs"):
        executor.execute_plan(plan, connect="user/pass@db", runner="sql")

def test_resume_requires_original_script_for_started_package(tmp_path, monkeypatch):
    plan = _plan()
    plan["mode"] = "upgrade"
    prepared = cli._prepare_composite_plan(plan, runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    _stamp_target(prepared)
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw:
                        _record(prepared["operation"]["plan_digest"]))
    monkeypatch.setattr(cli, "get_operation_scopes", lambda **kw: ["APPLICATION:DEMO"])
    _mock_resume_policy(monkeypatch)
    monkeypatch.setattr(cli, "_get_installed_state", lambda *a:
                        {"application_name": "DEMO", "deploy_status": "R"})
    with pytest.raises(DbpmError, match="requires the upgrade script"):
        cli._build_installed_resume_plan(_resume_args(tmp_path))


def test_resume_reinstall_uses_original_install_script(tmp_path, monkeypatch):
    plan = _plan()
    plan["mode"] = "reinstall"
    prepared = cli._prepare_composite_plan(plan, runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    _stamp_target(prepared)
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw:
                        _record(prepared["operation"]["plan_digest"]))
    monkeypatch.setattr(cli, "get_operation_scopes", lambda **kw: ["APPLICATION:DEMO"])
    _mock_resume_policy(monkeypatch)
    monkeypatch.setattr(cli, "_get_installed_state", lambda *a:
                        {"application_name": "DEMO", "deploy_status": "C"})
    resumed = cli._build_installed_resume_plan(_resume_args(tmp_path))
    assert resumed["execution"]["script"] == "deploy.sql"


def test_resume_upgrade_uses_each_packages_planned_mode(tmp_path, monkeypatch):
    plan = _plan()
    plan["mode"] = "upgrade"
    plan["packages"] = [
        {**_plan(), "package": {"application_name": "DEPENDENCY", "version": "1.0.0"}},
        {**_plan(), "mode": "upgrade",
         "lifecycle": {"install": {"path": "deploy.sql", "ref": "deploy.sql"},
                       "upgrade": {"path": "upgrade.sql", "ref": "upgrade.sql"}},
         "execution": {"script": "upgrade.sql", "script_ref": "upgrade.sql", "arguments": []}},
    ]
    prepared = cli._prepare_composite_plan(plan, runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    _stamp_target(prepared)
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw:
                        _record(prepared["operation"]["plan_digest"]))
    monkeypatch.setattr(cli, "get_operation_scopes", lambda **kw:
                        ["APPLICATION:DEMO", "APPLICATION:DEPENDENCY"])
    _mock_resume_policy(monkeypatch)
    monkeypatch.setattr(cli, "_get_installed_state", lambda *a:
                        {"application_name": "DEMO", "deploy_status": "C"})
    resumed = cli._build_installed_resume_plan(_resume_args(tmp_path))
    assert [item["execution"]["script"] for item in resumed["packages"]] == [
        "deploy.sql", "upgrade.sql"
    ]

def test_graph_operation_reserves_all_affected_application_scopes(tmp_path):
    plan = _plan(runtime=True)
    plan["packages"] = [
        {"package": {"application_name": "BASE"}},
        {"package": {"application_name": "DEMO"}},
    ]
    plan["removal_order"] = ["OLD_DEPENDENCY", "DEMO"]
    prepared = cli._prepare_composite_plan(plan, runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    assert prepared["operation"]["primary_scope"] == "APPLICATION:DEMO"
    assert prepared["operation"]["participant_scopes"] == [
        "APPLICATION:BASE", "APPLICATION:OLD_DEPENDENCY", "SCHEMA_RUNTIME"
    ]


def test_pending_promotion_retains_previous_active_receipt(tmp_path):
    old = _plan(runtime=True)
    old["package"]["version"] = "0.9.0"
    write_lifecycle_receipt(old, runtime_prefix=str(tmp_path))
    new = cli._prepare_composite_plan(_plan(runtime=True), runtime_prefix=str(tmp_path),
                                      connect=connect_string("user/pass@db"))
    pending = Path(new["operation"]["pending_receipt_path"])
    promote_pending_lifecycle_receipt(pending, runtime_prefix=str(tmp_path))
    assert load_lifecycle_receipt(runtime_prefix=str(tmp_path))["package"]["version"] == "1.0.0"
    backups = list((lifecycle_receipt_path(str(tmp_path)).parent / "history").glob("*.json"))
    assert len(backups) == 1 and '"0.9.0"' in backups[0].read_text()


def test_pending_promotion_rejects_changed_plan(tmp_path):
    plan = cli._prepare_composite_plan(_plan(runtime=True), runtime_prefix=str(tmp_path),
                                       connect=connect_string("user/pass@db"))
    pending = Path(plan["operation"]["pending_receipt_path"])
    payload = pending.read_text()
    pending.write_text(payload.replace('"version": "1.0.0"', '"version": "9.9.9"'))
    with pytest.raises(ExecutionError, match="digest mismatch"):
        promote_pending_lifecycle_receipt(pending, runtime_prefix=str(tmp_path))


def test_resume_after_promotion_uses_active_receipt(tmp_path, monkeypatch):
    plan = cli._prepare_composite_plan(_plan(runtime=True), runtime_prefix=str(tmp_path),
                                       connect=connect_string("user/pass@db"))
    _stamp_target(plan)
    digest = plan["operation"]["plan_digest"]
    plan["operation"]["operation_id"] = "core-id"
    pending = Path(plan["operation"]["pending_receipt_path"])
    update_pending_lifecycle_receipt(pending, plan)
    promote_pending_lifecycle_receipt(pending, runtime_prefix=str(tmp_path))
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw: _record(digest))
    monkeypatch.setattr(cli, "get_operation_scopes", lambda **kw:
                        ["APPLICATION:DEMO", "SCHEMA_RUNTIME"])
    _mock_resume_policy(monkeypatch)
    recovered = cli._build_installed_resume_plan(_resume_args(tmp_path))
    assert recovered["operation"]["operation_id"] == "core-id"
    assert "pending_receipt_path" not in recovered["operation"]


def test_reconcile_completed_operation_starts_new_runtime_only_run(tmp_path, monkeypatch):
    plan = cli._prepare_composite_plan(_plan(runtime=True), runtime_prefix=str(tmp_path),
                                       connect=connect_string("user/pass@db"))
    _stamp_target(plan)
    plan["operation"]["operation_id"] = "completed-id"
    pending = Path(plan["operation"]["pending_receipt_path"])
    update_pending_lifecycle_receipt(pending, plan)
    promote_pending_lifecycle_receipt(pending, runtime_prefix=str(tmp_path))
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw: None)
    monkeypatch.setattr(cli, "get_operation", lambda **kw: OperationRecord(
        "completed-id", "APPLICATION:DEMO", 1, "COMPLETE",
        plan["operation"]["plan_digest"], None, None, None,
    ))
    monkeypatch.setattr(cli, "get_operation_scopes", lambda **kw:
                        ["APPLICATION:DEMO", "SCHEMA_RUNTIME"])
    _mock_resume_policy(monkeypatch)
    recovered = cli._build_installed_resume_plan(_resume_args(tmp_path), allow_completed=True)
    assert recovered["operation"] == {
        "resume_existing": False, "runtime_only": True, "initiating_mode": "install"
    }
    prepared = cli._prepare_composite_plan(recovered, runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    assert prepared["operation"]["runtime_only"] is True
    assert prepared["operation"]["plan_digest"] != plan["operation"]["plan_digest"]



def test_failed_runtime_reconciliation_resumes_its_core_operation(tmp_path, monkeypatch):
    original = cli._prepare_composite_plan(_plan(runtime=True), runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    _stamp_target(original)
    original["operation"]["operation_id"] = "completed-id"
    original_path = Path(original["operation"]["pending_receipt_path"])
    update_pending_lifecycle_receipt(original_path, original)
    promote_pending_lifecycle_receipt(original_path, runtime_prefix=str(tmp_path))
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw: None)
    monkeypatch.setattr(cli, "get_operation", lambda **kw: OperationRecord(
        "completed-id", "APPLICATION:DEMO", 1, "COMPLETE",
        original["operation"]["plan_digest"], None, None, None,
    ))
    monkeypatch.setattr(cli, "get_operation_scopes", lambda **kw:
                        ["APPLICATION:DEMO", "SCHEMA_RUNTIME"])
    _mock_resume_policy(monkeypatch)
    monkeypatch.setattr(cli, "_get_installed_state", lambda *a:
                        {"application_name": "DEMO", "deploy_status": "C"})
    reconciliation = cli._build_installed_resume_plan(_resume_args(tmp_path),
                                                       allow_completed=True)
    prepared = cli._prepare_composite_plan(reconciliation, runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    _stamp_target(prepared)
    digest = prepared["operation"]["plan_digest"]
    assert prepared["mode"] == "resume"
    assert prepared["runtime_reconcile_initiating_mode"] == "install"
    prepared["operation"]["operation_id"] = "reconcile-id"
    pending_path = Path(prepared["operation"]["pending_receipt_path"])
    update_pending_lifecycle_receipt(pending_path, prepared)
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw:
                        _record(digest, "reconcile-id"))
    recovered = cli._build_installed_resume_plan(_resume_args(tmp_path))
    assert recovered["operation"]["operation_id"] == "reconcile-id"
    assert recovered["operation"]["resume_existing"] is True
    assert recovered["operation"]["runtime_only"] is True
    assert recovered["execution"]["script"] == "deploy.sql"


def test_runtime_reconciliation_rejects_tampered_initiating_mode(tmp_path, monkeypatch):
    plan = _plan(runtime=True)
    plan["mode"] = "resume"
    plan["runtime_reconcile_initiating_mode"] = "install"
    plan["operation"] = {"resume_existing": False, "runtime_only": True,
                         "initiating_mode": "upgrade"}
    prepared = cli._prepare_composite_plan(plan, runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    _stamp_target(prepared)
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw:
                        _record(prepared["operation"]["plan_digest"]))
    _mock_resume_policy(monkeypatch)
    with pytest.raises(DbpmError, match="initiating mode differs"):
        cli._build_installed_resume_plan(_resume_args(tmp_path))


def test_resume_rejects_cleared_runtime_only_flag(tmp_path, monkeypatch):
    plan = _plan(runtime=True)
    plan["mode"] = "resume"
    plan["runtime_reconcile_initiating_mode"] = "install"
    plan["operation"] = {"resume_existing": False, "runtime_only": False,
                         "initiating_mode": "install"}
    prepared = cli._prepare_composite_plan(plan, runtime_prefix=str(tmp_path),
                                           connect=connect_string("user/pass@db"))
    _stamp_target(prepared)
    monkeypatch.setattr(cli, "get_current_operation", lambda **kw:
                        _record(prepared["operation"]["plan_digest"]))
    _mock_resume_policy(monkeypatch)
    with pytest.raises(DbpmError, match="runtime-only flag differs"):
        cli._build_installed_resume_plan(_resume_args(tmp_path))

def test_runtime_failure_preserves_old_active_receipt_and_pending_id(tmp_path, monkeypatch):
    monkeypatch.setenv("DBPM_LOG_DIR", str(tmp_path / "logs"))
    old = _plan(runtime=True)
    old["package"]["version"] = "0.9.0"
    write_lifecycle_receipt(old, runtime_prefix=str(tmp_path))
    plan = cli._prepare_composite_plan(_plan(runtime=True), runtime_prefix=str(tmp_path),
                                       connect=connect_string("user/pass@db"))
    lease = OperationLease("core-id", 1, "token", "expiry")
    states: list[str] = []
    monkeypatch.setattr(executor, "check_core", lambda **kw: None)
    monkeypatch.setattr(executor, "get_target_identity", lambda **kw: TargetIdentity("service", "schema"))
    monkeypatch.setattr(executor, "start_operation", lambda **kw: lease)
    monkeypatch.setattr(executor, "renew_operation_lease", lambda **kw: lease)
    monkeypatch.setattr(executor, "record_operation_step", lambda **kw: states.append(kw["state"]))
    monkeypatch.setattr(executor, "release_operation_lease", lambda **kw: states.append("RELEASED"))
    monkeypatch.setattr(executor, "_preflight_application_runtime", lambda *a, **kw: None)
    monkeypatch.setattr(executor, "_run_command", lambda *a, **kw: 0)
    monkeypatch.setattr(executor, "_execute_application_runtime", lambda *a, **kw:
                        (_ for _ in ()).throw(ExecutionError("activation failed")))
    with pytest.raises(ExecutionError, match="activation failed"):
        executor.execute_plan(plan, connect="user/pass@db", runner="sql",
                              runtime_prefix=str(tmp_path))
    assert "DATABASE_COMPLETE" in states and states[-1] == "RELEASED"
    assert load_lifecycle_receipt(runtime_prefix=str(tmp_path))["package"]["version"] == "0.9.0"
    pending = load_pending_lifecycle_receipts(runtime_prefix=str(tmp_path))
    assert len(pending) == 1 and pending[0][1]["operation"]["operation_id"] == "core-id"


def test_database_only_operation_completes_after_receipt_promotion(tmp_path, monkeypatch):
    monkeypatch.setenv("DBPM_LOG_DIR", str(tmp_path / "logs"))
    old = _plan()
    old["package"]["version"] = "0.9.0"
    write_lifecycle_receipt(old, runtime_prefix=str(tmp_path))
    plan = cli._prepare_composite_plan(_plan(), runtime_prefix=str(tmp_path),
                                       connect=connect_string("user/pass@db"))
    lease = OperationLease("core-id", 1, "token", "expiry")
    events: list[str] = []
    monkeypatch.setattr(executor, "check_core", lambda **kw: None)
    monkeypatch.setattr(executor, "get_target_identity", lambda **kw: TargetIdentity("service", "schema"))
    def start(**kw):
        assert load_lifecycle_receipt(runtime_prefix=str(tmp_path))["package"]["version"] == "0.9.0"
        events.append("start")
        return lease
    monkeypatch.setattr(executor, "start_operation", start)
    monkeypatch.setattr(executor, "renew_operation_lease", lambda **kw: lease)
    monkeypatch.setattr(executor, "record_operation_step", lambda **kw: events.append(kw["state"]))
    monkeypatch.setattr(executor, "_run_command", lambda *a, **kw: events.append("database-script") or 0)
    def complete(**kw):
        assert load_lifecycle_receipt(runtime_prefix=str(tmp_path))["operation"]["operation_id"] == "core-id"
        events.append("complete")
    monkeypatch.setattr(executor, "complete_operation", complete)
    release = Mock()
    monkeypatch.setattr(executor, "release_operation_lease", release)
    assert executor.execute_plan(plan, connect="user/pass@db", runner="sql",
                                 runtime_prefix=str(tmp_path)) == 0
    assert events.index("database-script") < events.index("COMPOSITE_COMPLETE") < events.index("complete")
    release.assert_not_called()


def test_database_only_script_failure_stays_recoverable(tmp_path, monkeypatch):
    monkeypatch.setenv("DBPM_LOG_DIR", str(tmp_path / "logs"))
    plan = cli._prepare_composite_plan(_plan(), runtime_prefix=str(tmp_path),
                                       connect=connect_string("user/pass@db"))
    lease = OperationLease("core-id", 1, "token", "expiry")
    states: list[str] = []
    monkeypatch.setattr(executor, "check_core", lambda **kw: None)
    monkeypatch.setattr(executor, "get_target_identity", lambda **kw: TargetIdentity("service", "schema"))
    monkeypatch.setattr(executor, "start_operation", lambda **kw: lease)
    monkeypatch.setattr(executor, "renew_operation_lease", lambda **kw: lease)
    monkeypatch.setattr(executor, "record_operation_step", lambda **kw: states.append(kw["state"]))
    monkeypatch.setattr(executor, "_run_command", lambda *a, **kw: 1)
    monkeypatch.setattr(executor, "release_operation_lease", lambda **kw: states.append("RELEASED"))
    monkeypatch.setattr(executor, "complete_operation", lambda **kw:
                        pytest.fail("failed operation was completed"))
    with pytest.raises(ExecutionError, match="Deployment command failed"):
        executor.execute_plan(plan, connect="user/pass@db", runner="sql",
                              runtime_prefix=str(tmp_path))
    assert states[-3:] == ["RESOLVED", "FAILED", "RELEASED"]
    assert len(load_pending_lifecycle_receipts(runtime_prefix=str(tmp_path))) == 1


def test_resume_uses_core_step_history_and_skips_verified_database(tmp_path, monkeypatch):
    monkeypatch.setenv("DBPM_LOG_DIR", str(tmp_path / "logs"))
    plan = _plan()
    plan["mode"] = "resume"
    plan["operation"] = {
        "operation_id": "core-id", "resume_existing": True,
        "primary_scope": "APPLICATION:DEMO", "participant_scopes": [],
        "plan_digest": "digest", "initiating_mode": "install",
    }
    plan["operation_target"] = {"service": "service", "schema": "schema"}
    lease = OperationLease("core-id", 2, "token", "expiry")
    monkeypatch.setattr(executor, "check_core", lambda **kw: None)
    monkeypatch.setattr(executor, "get_target_identity", lambda **kw: TargetIdentity("service", "schema"))
    monkeypatch.setattr(executor, "get_current_operation", lambda **kw: _record("digest"))
    monkeypatch.setattr(executor, "get_operation_scopes", lambda **kw: ["APPLICATION:DEMO"])
    monkeypatch.setattr(executor, "resume_operation", lambda **kw: lease)
    monkeypatch.setattr(executor, "get_operation_steps", lambda **kw: [
        OperationStep(1, "database", "DATABASE_COMPLETE", "DEMO", "timestamp"),
        OperationStep(1, "runtime", "FAILED", None, "timestamp"),
    ])
    monkeypatch.setattr(executor, "get_application_state", lambda **kw:
                        ApplicationState("DEMO", "1.0.0", "C", "commit"))
    monkeypatch.setattr(executor, "record_operation_step", lambda **kw: None)
    monkeypatch.setattr(executor, "complete_operation", lambda **kw: None)
    monkeypatch.setattr(executor, "_run_command", lambda *a, **kw:
                        pytest.fail("database script was repeated"))
    assert executor.execute_plan(plan, connect="user/pass@db", runner="sql",
                                 runtime_prefix=str(tmp_path)) == 0



def test_resume_runs_database_without_run_specific_completion(tmp_path, monkeypatch):
    monkeypatch.setenv("DBPM_LOG_DIR", str(tmp_path / "logs"))
    plan = _plan()
    plan["mode"] = "resume"
    plan["operation_target"] = {"service": "service", "schema": "schema"}
    plan["operation"] = {
        "operation_id": "core-id", "resume_existing": True,
        "primary_scope": "APPLICATION:DEMO", "participant_scopes": [],
        "plan_digest": "digest", "initiating_mode": "reinstall",
    }
    lease = OperationLease("core-id", 2, "token", "expiry")
    events: list[str] = []
    monkeypatch.setattr(executor, "check_core", lambda **kw: None)
    monkeypatch.setattr(executor, "get_target_identity", lambda **kw: TargetIdentity("service", "schema"))
    monkeypatch.setattr(executor, "get_current_operation", lambda **kw: _record("digest"))
    monkeypatch.setattr(executor, "get_operation_scopes", lambda **kw: ["APPLICATION:DEMO"])
    monkeypatch.setattr(executor, "resume_operation", lambda **kw: lease)
    monkeypatch.setattr(executor, "get_operation_steps", lambda **kw: [])
    monkeypatch.setattr(executor, "get_application_state", lambda **kw:
                        ApplicationState("DEMO", "1.0.0", "C", "commit"))
    monkeypatch.setattr(executor, "renew_operation_lease", lambda **kw: lease)
    monkeypatch.setattr(executor, "record_operation_step", lambda **kw: events.append(kw["state"]))
    monkeypatch.setattr(executor, "_run_command", lambda *a, **kw: events.append("database-script") or 0)
    monkeypatch.setattr(executor, "complete_operation", lambda **kw: None)
    assert executor.execute_plan(plan, connect="user/pass@db", runner="sql",
                                 runtime_prefix=str(tmp_path)) == 0
    assert "database-script" in events

@pytest.mark.parametrize("installed_status", ["R", "C"])
def test_resume_fails_closed_after_ambiguous_database_start(tmp_path, monkeypatch, installed_status):
    plan = _plan()
    plan["mode"] = "resume"
    plan["operation_target"] = {"service": "service", "schema": "schema"}
    plan["operation"] = {
        "operation_id": "core-id", "resume_existing": True,
        "primary_scope": "APPLICATION:DEMO", "participant_scopes": [],
        "plan_digest": "digest", "initiating_mode": "install",
    }
    lease = OperationLease("core-id", 2, "token", "expiry")
    released: list[str] = []
    monkeypatch.setattr(executor, "check_core", lambda **kw: None)
    monkeypatch.setattr(executor, "get_target_identity", lambda **kw: TargetIdentity("service", "schema"))
    monkeypatch.setattr(executor, "get_current_operation", lambda **kw: _record("digest"))
    monkeypatch.setattr(executor, "get_operation_scopes", lambda **kw: ["APPLICATION:DEMO"])
    monkeypatch.setattr(executor, "resume_operation", lambda **kw: lease)
    monkeypatch.setattr(executor, "get_operation_steps", lambda **kw: [
        OperationStep(1, "database_started", "RUNTIME_STAGED", None, "timestamp"),
    ])
    monkeypatch.setattr(executor, "get_application_state", lambda **kw:
                        ApplicationState("DEMO", "1.0.0", installed_status, "commit"))
    monkeypatch.setattr(executor, "release_operation_lease", lambda **kw:
                        released.append(kw["lease"].operation_id))
    monkeypatch.setattr(executor, "_run_command", lambda *a, **kw:
                        pytest.fail("ambiguous database script was repeated"))
    with pytest.raises(ExecutionError, match="inspect and reconcile"):
        executor.execute_plan(plan, connect="user/pass@db", runner="sql",
                              runtime_prefix=str(tmp_path))
    assert released == ["core-id"]


def test_graph_reinstall_claims_affected_scopes_and_completes(monkeypatch):
    plan = {
        "mode": "reinstall", "graph_reinstall": True,
        "package": {"application_name": "CONSUMER"},
        "removal_order": ["CONSUMER", "BASE"],
        "packages": [],
    }
    lease = OperationLease("graph-id", 1, "token", "expiry")
    events: list[str] = []
    monkeypatch.setattr(executor, "check_core", lambda **kw: None)
    def start(**kw):
        assert kw["primary_scope"] == "APPLICATION:CONSUMER"
        assert kw["participant_scopes"] == ["APPLICATION:BASE"]
        return lease
    monkeypatch.setattr(executor, "start_operation", start)
    monkeypatch.setattr(executor, "delete_application", lambda **kw:
                        events.append(kw["application_name"]))
    monkeypatch.setattr(executor, "complete_operation", lambda **kw: events.append("complete"))
    assert executor.execute_plan(plan, connect="user/pass@db", runner="sql") == 0
    assert events == ["CONSUMER", "BASE", "complete"]


def test_graph_reinstall_reuses_outer_core_lease(monkeypatch):
    plan = {
        "mode": "reinstall", "graph_reinstall": True,
        "package": {"application_name": "CONSUMER"},
        "removal_order": ["CONSUMER"], "packages": [],
    }
    context = executor._new_execution_context()
    context.fenced = True
    monkeypatch.setattr(executor, "start_operation", lambda **kw:
                        pytest.fail("nested Core operation was started"))
    monkeypatch.setattr(executor, "delete_application", lambda **kw: None)
    assert executor.execute_plan(plan, connect="user/pass@db", runner="sql",
                                 context=context) == 0


def test_environment_reset_claims_schema_lifecycle_and_releases_on_failure(monkeypatch):
    plan = {"environment_reset": True, "removal_order": ["CONSUMER"], "runtime_removals": []}
    lease = OperationLease("reset-id", 1, "token", "expiry")
    events: list[str] = []
    monkeypatch.setattr(executor, "check_core", lambda **kw: None)
    def start(**kw):
        assert kw["primary_scope"] == "SCHEMA_LIFECYCLE"
        return lease
    monkeypatch.setattr(executor, "start_operation", start)
    monkeypatch.setattr(executor, "delete_application", lambda **kw:
                        (_ for _ in ()).throw(ExecutionError("delete failed")))
    monkeypatch.setattr(executor, "release_operation_lease", lambda **kw:
                        events.append("released"))
    monkeypatch.setattr(executor, "complete_operation", lambda **kw:
                        pytest.fail("failed reset was completed"))
    with pytest.raises(ExecutionError, match="delete failed"):
        executor.execute_plan(plan, connect="user/pass@db", runner="sql")
    assert events == ["released"]


def test_environment_reset_purges_only_selected_category(tmp_path, monkeypatch):
    prefix = tmp_path / "consumer"
    (prefix / "var" / "cache").mkdir(parents=True)
    (prefix / "var" / "queue").mkdir(parents=True)
    (prefix / "var" / "cache" / "a.tmp").write_text("x")
    (prefix / "var" / "queue" / "job.json").write_text("x")
    plan = {
        "environment_reset": True, "removal_order": ["CONSUMER"],
        "runtime_removals": [{
            "prefix": str(prefix), "graph": {"root_package": "consumer", "payloads": []},
            "classification": {"categories": {
                "cache": ["var/cache/a.tmp"], "work_state": ["var/queue/job.json"]
            }, "unclassified": []},
        }],
        "purge_categories": ["cache"],
    }
    monkeypatch.setattr(executor, "check_core", lambda **kw: None)
    monkeypatch.setattr(executor, "start_operation", lambda **kw:
                        OperationLease("reset-id", 1, "token", "expiry"))
    monkeypatch.setattr(executor, "uninstall_application_runtime_graph", lambda *a, **kw: None)
    monkeypatch.setattr(executor, "delete_application", lambda **kw: None)
    monkeypatch.setattr(executor, "get_installed_application_graph", lambda **kw: (["CORE"], []))
    monkeypatch.setattr(executor, "complete_operation", lambda **kw: None)
    assert executor.execute_plan(plan, connect="user/pass@db", runner="sql") == 0
    assert not (prefix / "var" / "cache" / "a.tmp").exists()
    assert (prefix / "var" / "queue" / "job.json").exists()
