"""End-to-end demo: one stored operation, run twice over stdio on Monty, one refusal.

``run_demo`` validates the developer-written example operation
``customers.summarize_open_invoices``, stores it, loads it back from the
store, and opens one verified stdio session to the synthetic ledger server.
Through that session it runs the stored operation on the Monty executor
for two customers, then once more with a capability that withholds
``ledger/get_customer``, so the gateway refuses that call with
``tool_not_in_capability``.

With an ``account_binding``, validation runs only that account's examples under
the binding, the operation runs once for the bound account, and the refusal run
uses the same account. Unbound runs are as before.

Reuse rule: reuse is counted only from ``reuse_hit`` events
(EXPERIMENT.md section 6), and ``runner.run_task`` never emits one, so the
demo's runs add no reuse count. Its three intent keys differ, so each
demand's ``repeat_of`` is null.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

from ad_mcp import catalog, contract, promotion_events, runner, stdio_transport, store
from ad_mcp.gateway import Capability, Gateway, capability_for

_OPERATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "examples"
    / "operations"
    / "customers.summarize_open_invoices.json"
)
_CALLER = "demo"
_RUN_CUSTOMERS = ("c-001", "c-002")
_REFUSAL_CUSTOMER = "c-003"
_REFUSAL_TASK_ID = "demo-refusal"
_WITHHELD_TOOL = "ledger/get_customer"
_EXPECTED_REFUSAL = "tool_not_in_capability"
_TIMEOUT_S = 10.0


class DemoFailed(Exception):
    """A demo run did not end as expected; carries the task id and its error type."""

    def __init__(self, task_id: str, error_type: str | None) -> None:
        super().__init__(f"{task_id}: {error_type}")
        self.task_id = task_id
        self.error_type = error_type


def run_demo(
    store_root: Path,
    record_path: Path,
    server_record: Path,
    *,
    account_binding: str | None = None,
    data_flow_check: bool = False,
) -> dict:
    """Run the demo; raise ``DemoFailed`` (after the child stops) on an unexpected outcome.

    ``data_flow_check`` is handed unchanged to every ``runner.run_task`` call of the demo;
    it reads no setting.

    With an ``account_binding``, validation runs only that account's examples under the
    binding, the operation runs once for the bound account, and the refusal run uses the
    same account. Unbound runs (``account_binding`` None) are as before.
    """
    operation = json.loads(_OPERATION_PATH.read_text())
    tool_catalog = catalog.build_catalog()
    contract.validate(operation, tool_catalog)
    reason, _ = promotion_events.lookup(operation)
    if reason is not None:
        raise contract.ContractError(reason, "no recorded promotion event")
    contract.validate_behaviour(
        operation, tool_catalog, timeout_s=_TIMEOUT_S, account_binding=account_binding
    )
    if account_binding is None:
        run_customers, refusal_customer = _RUN_CUSTOMERS, _REFUSAL_CUSTOMER
    else:
        run_customers, refusal_customer = (account_binding,), account_binding

    store.put(store_root, operation)
    session_id = operation["provenance"]["session_id"]
    loaded = store.get(store_root, operation["name"], operation["version"], session_id)

    pins = {d["tool"]: d["schema_sha256"] for d in loaded["dependencies"]}
    with stdio_transport.open_session(pins, server_record) as session:
        runs = [
            (
                f"demo-run-{c}",
                _run_one(
                    loaded,
                    session,
                    record_path,
                    f"demo-run-{c}",
                    c,
                    capability_for(loaded, _TIMEOUT_S),
                    account_binding=account_binding,
                    data_flow_check=data_flow_check,
                ),
            )
            for c in run_customers
        ]
        refused = _run_one(
            loaded,
            session,
            record_path,
            _REFUSAL_TASK_ID,
            refusal_customer,
            _without(capability_for(loaded, _TIMEOUT_S), _WITHHELD_TOOL),
            account_binding=account_binding,
            data_flow_check=data_flow_check,
        )

    for task_id, result in runs:
        if not result.ok:
            raise DemoFailed(task_id, result.error_type)
    if refused.error_type != _EXPECTED_REFUSAL:
        raise DemoFailed(_REFUSAL_TASK_ID, refused.error_type)

    return {
        "runs": [{"task_id": t, "value": r.value} for t, r in runs],
        "refusal": {"task_id": _REFUSAL_TASK_ID, "reason": refused.error_type},
    }


def _run_one(
    operation: dict,
    session: stdio_transport.StdioSession,
    record_path: Path,
    task_id: str,
    customer_id: str,
    capability: Capability,
    *,
    account_binding: str | None = None,
    data_flow_check: bool = False,
) -> runner.RunnerResult:
    session_id = operation["provenance"]["session_id"]
    gateway = Gateway(
        catalog.build_catalog(),
        record_path,
        session_id,
        task_id,
        _CALLER,
        tool_backend=session.call,
        account_binding=account_binding,
    )
    return runner.run_task(
        task_id=task_id,
        intent_key={"family": operation["name"], "parameters": {"customer_id": customer_id}},
        operation=operation,
        args={"customer_id": customer_id},
        session_id=session_id,
        max_attempts=1,
        caller=_CALLER,
        record_path=record_path,
        provenance_ref=operation["provenance"]["author_ref"],
        gateway=gateway,
        capability=capability,
        timeout_s=_TIMEOUT_S,
        use_container_executor=False,
        use_monty_executor=True,
        monty_runs_generated_unreviewed=False,
        data_flow_check=data_flow_check,
    )


def _without(capability: Capability, tool: str) -> Capability:
    return dataclasses.replace(
        capability,
        allowed_tools={k: v for k, v in capability.allowed_tools.items() if k != tool},
    )
