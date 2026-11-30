from typing import Protocol

from pyromind_runtime.domain.experiment_execution import ExperimentExecutionView
from pyromind_runtime.domain.snapshot import ConversationSnapshot
from pyromind_runtime.domain.workflow_execution import WorkflowExecutionRequest


class DevelopmentLineage(Protocol):
    def workflow(
        self,
        owner_id: str,
        snapshot: ConversationSnapshot,
        receipt: WorkflowExecutionRequest,
    ) -> None: ...

    def stage(
        self,
        owner_id: str,
        conversation_id: str,
        execution: ExperimentExecutionView,
        sequence: int,
    ) -> None: ...
