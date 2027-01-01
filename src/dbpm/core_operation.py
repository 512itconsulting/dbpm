"""SQLcl-compatible wrappers for Core's fenced operation API.

Core owns all operation rows and transaction boundaries. The wrappers only
serialize inputs, invoke supported package procedures, and parse output.
"""
from __future__ import annotations

from dataclasses import dataclass

from .connect import ConnectSpec
from .db import _sql_literal, run_sql_script
from .errors import ExecutionError


@dataclass(frozen=True)
class OperationLease:
    operation_id: str
    attempt_number: int
    lease_token: str
    lease_expiry: str


@dataclass(frozen=True)
class OperationRecord:
    operation_id: str
    primary_scope: str
    attempt_number: int
    lifecycle_status: str
    request_digest: str | None
    lease_expiry: str | None
    last_step_name: str | None
    last_step_status: str | None


@dataclass(frozen=True)
class OperationStep:
    attempt_number: int
    name: str
    status: str
    detail: str | None
    recorded_at: str


def application_scope(application_name: str) -> str:
    return f"APPLICATION:{application_name.upper()}"


def _nullable(value: str | None) -> str:
    return _sql_literal(value) if value is not None else "NULL"


def _script(block: str) -> str:
    return ("SET LINESIZE 32767\nSET SERVEROUTPUT ON SIZE UNLIMITED\n"
            "WHENEVER SQLERROR EXIT FAILURE ROLLBACK\n" + block + "\n/\nEXIT SUCCESS\n")


def _run(*, connect: str | ConnectSpec, runner: str, label: str, sql: str) -> list[str]:
    result = run_sql_script(sql=_script(sql), connect=connect, runner=runner, label=label)
    if result.returncode != 0:
        raise ExecutionError(f"Core operation {label} failed: {result.stdout.strip()} {result.stderr.strip()}")
    return [line.strip() for line in result.stdout.splitlines() if line.strip().startswith("DBPM_CORE_")]


def _lease_call(*, procedure: str, inputs: str, connect: str | ConnectSpec,
                runner: str, label: str, resume_id: str | None = None) -> OperationLease:
    include_id = resume_id is None
    id_decl = "l_id VARCHAR2(36);" if include_id else ""
    id_out = "op_operation_id => l_id," if include_id else ""
    id_expr = "l_id" if include_id else _sql_literal(resume_id)
    lines = _run(connect=connect, runner=runner, label=label, sql=f"""
DECLARE
  {id_decl}
  l_attempt NUMBER; l_token VARCHAR2(32); l_expiry TIMESTAMP WITH TIME ZONE;
  l_busy VARCHAR2(1); l_type VARCHAR2(30); l_conflict_id VARCHAR2(36);
  l_busy_until TIMESTAMP WITH TIME ZONE;
BEGIN
  pkg_core_operation.{procedure}({inputs}, {id_out}
    op_attempt_number => l_attempt, op_fencing_token => l_token,
    op_lease_expires_at => l_expiry, op_busy => l_busy,
    op_conflict_type => l_type, op_conflicting_operation_id => l_conflict_id,
    op_busy_until => l_busy_until);
  IF l_busy = 'Y' THEN
    DBMS_OUTPUT.PUT_LINE('DBPM_CORE_BUSY|' || l_type || '|' || l_conflict_id || '|'
       || TO_CHAR(l_busy_until, 'YYYY-MM-DD"T"HH24:MI:SS.FF3TZH:TZM'));
  ELSE
    DBMS_OUTPUT.PUT_LINE('DBPM_CORE_LEASE|' || {id_expr} || '|' || l_attempt || '|'
       || l_token || '|' || TO_CHAR(l_expiry, 'YYYY-MM-DD"T"HH24:MI:SS.FF3TZH:TZM'));
  END IF;
END;""")
    for line in lines:
        if line.startswith("DBPM_CORE_BUSY|"):
            _, kind, conflict_id, until = line.split("|", 3)
            wait = f" until {until}" if until else ""
            raise ExecutionError(f"Core operation conflict: {kind} {conflict_id}{wait}")
        if line.startswith("DBPM_CORE_LEASE|"):
            _, op_id, attempt, token, expiry = line.split("|", 4)
            return OperationLease(op_id, int(attempt), token, expiry)
    raise ExecutionError(f"Core operation {label} returned no lease")


def start_operation(*, connect: str | ConnectSpec, runner: str,
                    primary_scope: str, participant_scopes: list[str] | None = None,
                    request_digest: str | None = None, actor: str = "dbpm",
                    lease_seconds: int = 3600) -> OperationLease:
    parts = "VARCHAR_TAB(" + ",".join(_sql_literal(s) for s in (participant_scopes or [])) + ")"
    return _lease_call(procedure="start_operation_p",
        inputs=(f"ip_primary_scope => {_sql_literal(primary_scope)}, "
                f"ip_participant_scopes => {parts}, ip_request_digest => {_nullable(request_digest)}, "
                f"ip_actor => {_sql_literal(actor)}, ip_lease_seconds => {lease_seconds}"),
        connect=connect, runner=runner, label="start",)


def resume_operation(*, connect: str | ConnectSpec, runner: str,
                     operation_id: str, expected_request_digest: str | None,
                     actor: str = "dbpm", lease_seconds: int = 3600) -> OperationLease:
    return _lease_call(procedure="resume_operation_p", resume_id=operation_id,
        inputs=(f"ip_operation_id => {_sql_literal(operation_id)}, "
                f"ip_expected_request_digest => {_nullable(expected_request_digest)}, "
                f"ip_actor => {_sql_literal(actor)}, ip_lease_seconds => {lease_seconds}"),
        connect=connect, runner=runner, label="resume")


def _read_operation(*, connect: str | ConnectSpec, runner: str,
                    primary_scope: str | None = None, operation_id: str | None = None) -> OperationRecord | None:
    current = primary_scope is not None
    args = f"ip_primary_scope => {_sql_literal(primary_scope)}" if current else f"ip_operation_id => {_sql_literal(operation_id or '')}"
    identity = "l_id" if current else "l_primary"
    output = "op_operation_id => l_id," if current else "op_primary_scope => l_primary,"
    lines = _run(connect=connect, runner=runner, label="read", sql=f"""
DECLARE
  l_id VARCHAR2(36) := {_nullable(operation_id)};
  l_primary VARCHAR2(60) := {_nullable(primary_scope)};
  l_attempt NUMBER; l_status VARCHAR2(11); l_digest VARCHAR2(256);
  l_expiry TIMESTAMP WITH TIME ZONE; l_step VARCHAR2(60); l_step_status VARCHAR2(30);
BEGIN
  pkg_core_operation.{('get_current_operation_p' if current else 'get_operation_p')}(
    {args}, {output} op_attempt_number => l_attempt,
    op_lifecycle_status => l_status, op_request_digest => l_digest,
    op_lease_expires_at => l_expiry, op_last_step_name => l_step,
    op_last_step_status => l_step_status);
  IF {identity} IS NOT NULL THEN
    DBMS_OUTPUT.PUT_LINE('DBPM_CORE_RECORD|' || l_id || '|' || l_primary || '|'
      || l_attempt || '|' || l_status || '|' || NVL(l_digest, '') || '|'
      || TO_CHAR(l_expiry, 'YYYY-MM-DD"T"HH24:MI:SS.FF3TZH:TZM') || '|'
      || NVL(l_step, '') || '|' || NVL(l_step_status, ''));
  END IF;
END;""")
    for line in lines:
        if line.startswith("DBPM_CORE_RECORD|"):
            _, op_id, primary, attempt, status, digest, expiry, step, step_status = line.split("|", 8)
            return OperationRecord(op_id, primary, int(attempt), status, digest or None,
                                   expiry or None, step or None, step_status or None)
    return None


def get_current_operation(*, connect: str | ConnectSpec, runner: str, primary_scope: str) -> OperationRecord | None:
    return _read_operation(connect=connect, runner=runner, primary_scope=primary_scope)


def get_operation(*, connect: str | ConnectSpec, runner: str, operation_id: str) -> OperationRecord:
    record = _read_operation(connect=connect, runner=runner, operation_id=operation_id)
    if record is None:
        raise ExecutionError(f"Core operation {operation_id} was not found")
    return record


def get_operation_scopes(*, connect: str | ConnectSpec, runner: str, operation_id: str) -> list[str]:
    lines = _run(connect=connect, runner=runner, label="scopes", sql=f"""
DECLARE
  l_cursor SYS_REFCURSOR; l_scope VARCHAR2(60); l_primary VARCHAR2(1);
BEGIN
  pkg_core_operation.get_operation_scopes_p({_sql_literal(operation_id)}, l_cursor);
  LOOP
    FETCH l_cursor INTO l_scope, l_primary; EXIT WHEN l_cursor%NOTFOUND;
    DBMS_OUTPUT.PUT_LINE('DBPM_CORE_SCOPE|' || l_scope);
  END LOOP;
  CLOSE l_cursor;
END;""")
    return [line.split("|", 1)[1] for line in lines if line.startswith("DBPM_CORE_SCOPE|")]


def get_operation_steps(*, connect: str | ConnectSpec, runner: str, operation_id: str) -> list[OperationStep]:
    lines = _run(connect=connect, runner=runner, label="steps", sql=f"""
DECLARE
  l_cursor SYS_REFCURSOR; l_attempt NUMBER; l_name VARCHAR2(60);
  l_status VARCHAR2(30); l_detail VARCHAR2(4000); l_at TIMESTAMP WITH TIME ZONE;
BEGIN
  pkg_core_operation.get_operation_steps_p({_sql_literal(operation_id)}, l_cursor);
  LOOP
    FETCH l_cursor INTO l_attempt, l_name, l_status, l_detail, l_at;
    EXIT WHEN l_cursor%NOTFOUND;
    DBMS_OUTPUT.PUT_LINE('DBPM_CORE_STEP|' || l_attempt || '|' || l_name || '|'
      || l_status || '|' || RAWTOHEX(UTL_RAW.CAST_TO_RAW(l_detail)) || '|'
      || TO_CHAR(l_at, 'YYYY-MM-DD"T"HH24:MI:SS.FF3TZH:TZM'));
  END LOOP;
  CLOSE l_cursor;
END;""")
    steps: list[OperationStep] = []
    for line in lines:
        if line.startswith("DBPM_CORE_STEP|"):
            _, attempt, name, status, detail_hex, at = line.split("|", 5)
            detail = bytes.fromhex(detail_hex).decode("utf-8") if detail_hex else None
            steps.append(OperationStep(int(attempt), name, status, detail, at))
    return steps


def _mutate(*, connect: str | ConnectSpec, runner: str, label: str, call: str) -> None:
    _run(connect=connect, runner=runner, label=label, sql=f"BEGIN {call}; END;")


def _fence_args(lease: OperationLease) -> str:
    return (f"ip_operation_id => {_sql_literal(lease.operation_id)}, "
            f"ip_attempt_number => {lease.attempt_number}, "
            f"ip_fencing_token => {_sql_literal(lease.lease_token)}")


def record_operation_step(*, connect: str | ConnectSpec, runner: str, lease: OperationLease,
                          step: str, state: str, content_ref: str = "") -> None:
    _mutate(connect=connect, runner=runner, label="step", call=
        f"pkg_core_operation.record_operation_step_p({_fence_args(lease)}, "
        f"ip_step_name => {_sql_literal(step)}, ip_step_status => {_sql_literal(state)}, "
        f"ip_detail => {_sql_literal(content_ref)})")


def renew_operation_lease(*, connect: str | ConnectSpec, runner: str, lease: OperationLease,
                          lease_seconds: int = 3600) -> OperationLease:
    lines = _run(connect=connect, runner=runner, label="renew", sql=f"""
DECLARE l_expiry TIMESTAMP WITH TIME ZONE;
BEGIN
  pkg_core_operation.renew_operation_lease_p({_fence_args(lease)},
    ip_lease_seconds => {lease_seconds}, op_lease_expires_at => l_expiry);
  DBMS_OUTPUT.PUT_LINE('DBPM_CORE_EXPIRY|'
    || TO_CHAR(l_expiry, 'YYYY-MM-DD"T"HH24:MI:SS.FF3TZH:TZM'));
END;""")
    for line in lines:
        if line.startswith("DBPM_CORE_EXPIRY|"):
            return OperationLease(lease.operation_id, lease.attempt_number,
                                  lease.lease_token, line.split("|", 1)[1])
    raise ExecutionError("Core operation renewal returned no expiry")


def release_operation_lease(*, connect: str | ConnectSpec, runner: str, lease: OperationLease) -> None:
    _mutate(connect=connect, runner=runner, label="release",
            call=f"pkg_core_operation.release_operation_lease_p({_fence_args(lease)})")


def complete_operation(*, connect: str | ConnectSpec, runner: str, lease: OperationLease) -> None:
    _mutate(connect=connect, runner=runner, label="complete",
            call=f"pkg_core_operation.complete_operation_p({_fence_args(lease)})")


def abandon_operation(*, connect: str | ConnectSpec, runner: str, lease: OperationLease,
                      actor: str, reason: str) -> None:
    _mutate(connect=connect, runner=runner, label="abandon",
            call=f"pkg_core_operation.abandon_operation_p({_fence_args(lease)}, "
                 f"ip_actor => {_sql_literal(actor)}, ip_reason => {_sql_literal(reason)})")
