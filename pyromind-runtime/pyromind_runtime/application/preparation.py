from __future__ import annotations

from pyromind_runtime.domain.experiment_execution import (
    DelegatedTask,
    DelegateExperimentTask,
)
from pyromind_runtime.domain.experiment_plans import (
    ExperimentContext,
    PlanConflictError,
    PlanOwner,
)
from pyromind_runtime.domain.preparation import (
    PreparationPolicy,
    PreparationState,
    SetPreparationPlan,
)
from pyromind_runtime.domain.reward_bundle import TrainingMethod
from pyromind_runtime.ports.preparation import PreparationStore


def validate_workflow_catalog(
    policy: PreparationPolicy, plan: ExperimentContext
) -> None:
    nodes = {node.id: node for node in policy.workflow_nodes}
    stages = {stage.id: stage for stage in plan.stages}
    for index, stage in enumerate(plan.stages):
        node = nodes.get(stage.kind or "")
        if node is None:
            raise ValueError(
                f"plan.stages[{index}].kind: choose one of {', '.join(nodes)}"
            )
        if stage.enabled and not (node.roles if policy.allowed_roles else node.tasks):
            raise ValueError("unimplemented catalog nodes must remain disabled")
    for index, task in enumerate(plan.tasks):
        stage = stages[task.stage_id]
        node = nodes[stage.kind or ""]
        allowed = tuple(item.id for item in node.tasks)
        if task.kind not in allowed:
            raise ValueError(
                f"plan.tasks[{index}].kind for stage {task.stage_id!r}: "
                f"allowed task kinds: {', '.join(allowed) or '(none)'}"
            )


def validate_baseline_route(
    policy: PreparationPolicy,
    current: PreparationState,
    plan: ExperimentContext,
    method: TrainingMethod | None,
    baseline_run_id: str | None,
) -> None:
    enabled = {s.kind for s in plan.stages if s.enabled and not s.placeholder}
    if enabled.intersection(policy.baseline_required_for) or baseline_run_id:
        baseline = current.baseline
        if (
            not baseline
            or baseline.status != "completed"
            or baseline_run_id != baseline.run_id
        ):
            raise ValueError(
                "Training requires this conversation's completed preparation baseline"
            )
        if not method:
            raise ValueError("Select a training method for the plan")
        if method == "rubric_rl" and (
            not current.approved_reward
            or not baseline.scoring
            or baseline.scoring.status != "completed"
            or baseline.scoring.reward_manifest_sha256
            != current.approved_reward.manifest_digest
        ):
            raise ValueError(
                "Score the saved predictions with the approved Reward "
                "before starting training"
            )


class Preparations:
    def __init__(self, store: PreparationStore):
        self.store = store

    def set_plan(
        self,
        owner: PlanOwner,
        request: SetPreparationPlan,
        policy: PreparationPolicy,
        expected_revision: int,
    ) -> PreparationState:
        current = self.store.get(owner)
        if current.project_id:
            raise ValueError("preparation is already activated")
        if current.revision != expected_revision:
            raise PlanConflictError(
                "Review context changed; consider the latest conversation "
                "before submitting a new plan."
            )
        if not request.plan.goal.strip() or not request.plan.stages:
            raise ValueError("a review plan requires a goal and stages")
        training_method = request.training_method or current.training_method
        plan = request.plan
        validate_workflow_catalog(policy, plan)
        task = next(
            (task for task in request.plan.tasks if task.id == request.entry_task_id),
            None,
        )
        if task is None:
            raise ValueError("entry_task_id must reference plan.tasks")
        stage = next(
            stage for stage in request.plan.stages if stage.id == task.stage_id
        )
        if not stage.enabled or stage.placeholder:
            raise ValueError("entry task requires an enabled plan stage")
        node = next(node for node in policy.workflow_nodes if node.id == stage.kind)
        if policy.allowed_roles and len(node.roles) != 1:
            raise ValueError("entry stage must select exactly one execution role")
        resources = {resource.id: resource for resource in request.plan.resources}
        missing_inputs = (
            f"Entry task {task.id!r} requires concrete inputs: "
            "set inputs[].resource_id to a plan.resources[].id "
            "with a nonempty storage_path or model_registry_id."
        )
        if not task.inputs:
            raise ValueError(missing_inputs)
        inputs = {}
        for item in task.inputs:
            resource = resources.get(item.resource_id or "")
            if resource is None or not resource.reference:
                raise ValueError(missing_inputs)
            inputs[item.name] = resource.reference
        entry = DelegateExperimentTask(
            role_id=node.roles[0] if node.roles else "main",
            request_id=task.id,
            stage_id=task.stage_id,
            task=DelegatedTask(
                name=task.name,
                instruction=task.description or request.plan.goal,
                inputs=inputs,
                constraints=plan.constraints,
                expected_outputs=tuple(output.name for output in task.outputs),
            ),
        )
        validate_baseline_route(
            policy,
            current,
            request.plan,
            training_method,
            request.baseline_run_id,
        )
        if request.reward_approval_id is not None and training_method != "rubric_rl":
            raise ValueError("reward_approval_id requires training_method rubric_rl")
        updated = current.model_copy(
            update={
                "plan": plan,
                "entry_task": entry,
                "phase": "ready",
                "review_pending": False,
                "training_method": training_method,
                "route_evidence": request.route_evidence,
                "reward_approval_id": request.reward_approval_id,
            }
        )
        updated.reward_for_plan()
        return self.store.save(owner, updated, expected_revision)
