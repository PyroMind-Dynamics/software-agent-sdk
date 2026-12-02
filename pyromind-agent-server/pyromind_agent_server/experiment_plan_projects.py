from __future__ import annotations

from pathlib import Path

from pyromind_agent_server.echomind_lineage_policy import lineage_enabled
from pyromind_agent_server.echomind_lineage_storage import ArchiveOutbox
from pyromind_agent_server.echomind_projects import ProjectStore
from pyromind_runtime.domain.content import JsonObject
from pyromind_runtime.domain.events import ExecutionResource
from pyromind_runtime.domain.experiment_plans import PlanOwner
from pyromind_runtime.domain.preparation import ProjectIdentity, ProjectView


class EchoMindExperimentPlanProjectBinder:
    def __init__(self, conversations_dir: Path | str) -> None:
        self._conversations_dir = Path(conversations_dir)

    def record_resource(
        self, identity: ProjectIdentity, owner: PlanOwner, resource: ExecutionResource
    ) -> None:
        if lineage_enabled(identity.project_id):
            box = ArchiveOutbox(
                self._conversations_dir.parent / "projects", identity.project_id
            )
            box.record_resource(owner.conversation_id, resource)

    def resources(self, identity: ProjectIdentity) -> list[JsonObject]:
        return ArchiveOutbox(
            self._conversations_dir.parent / "projects", identity.project_id
        ).resources()

    def bind_identity(self, identity: ProjectIdentity, owner: PlanOwner) -> None:
        ProjectStore.for_conversations_dir(self._conversations_dir).bind_identity(
            identity,
            conversation_id=owner.conversation_id,
            user_id=owner.user_id,
        )

    def bind_preparation(
        self, project: ProjectView, owner: PlanOwner, *, cluster: str
    ) -> None:
        ProjectStore.for_conversations_dir(self._conversations_dir).bind_preparation(
            project,
            cluster=cluster,
            owner_user_id=owner.user_id,
        )
