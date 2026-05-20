import pytest

from src.orchestrator.workflow import (
    MatrixExpansionLimitError,
    StepStatus,
    Workflow,
    WorkflowLifecycleError,
    WorkflowStep,
)


def noop():
    return "ok"


def test_rejects_matrix_expansion_above_limit_without_changing_workflow():
    workflow = Workflow("deploy", max_matrix_expansion=3)
    step = WorkflowStep(
        "fan-out",
        noop,
        matrix={
            "region": ["us", "eu"],
            "runtime": ["py311", "py312"],
        },
    )

    with pytest.raises(MatrixExpansionLimitError):
        workflow.add_step(step)

    assert workflow.status is StepStatus.PENDING
    assert workflow.steps == []
    assert workflow.get_step(step.id) is None
    expected_reason = "matrix_expansion_limit_exceeded"
    assert workflow.audit_log[-1]["reason"] == expected_reason
    assert workflow.audit_log[-1]["details"] == {
        "expansion_count": 4,
        "limit": 3,
        "dimension_count": 2,
    }


def test_accepts_matrix_expansion_within_limit():
    workflow = Workflow("deploy", max_matrix_expansion=4)
    step = WorkflowStep(
        "fan-out",
        noop,
        matrix={
            "region": ["us", "eu"],
            "runtime": ["py311", "py312"],
        },
    )

    workflow.add_step(step)

    assert workflow.get_step(step.id) is step
    assert step.matrix_expansion_count == 4
    assert workflow.audit_log == []


def test_rejects_dynamic_fan_out_after_workflow_starts():
    workflow = Workflow("deploy")
    workflow.status = StepStatus.RUNNING
    step = WorkflowStep("late-fan-out", noop, matrix={"region": ["us"]})

    with pytest.raises(WorkflowLifecycleError):
        workflow.add_step(step)

    assert workflow.status is StepStatus.RUNNING
    assert workflow.steps == []
    assert workflow.audit_log[-1]["reason"] == "workflow_not_pending"
    assert workflow.audit_log[-1]["details"] == {"status": "running"}
