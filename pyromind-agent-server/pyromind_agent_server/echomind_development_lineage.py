"""Wire development and release evidence to the Project's Storage outbox."""

import logging
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from pyromind_agent_server.echomind_lineage_policy import lineage_enabled
from pyromind_agent_server.echomind_lineage_storage import ArchiveOutbox
from pyromind_agent_server.echomind_projects import (
    ProjectInfo,
    ProjectNode,
    ProjectStore,
)
from pyromind_agent_server.echomind_storage import canonical_sha256
from pyromind_runtime.application.development_lineage import (
    DevelopmentArchive,
    archive_segment,
    capture_reference,
)
from pyromind_runtime.application.versions import Versions
from pyromind_runtime.domain.content import JsonObject
from pyromind_runtime.domain.lineage_evidence import validate_archive_document
from pyromind_runtime.infrastructure.file_product_store import FileProductStore


if TYPE_CHECKING:
    from pyromind_agent_server.echomind_publication import PublishedGraph


logger = logging.getLogger(__name__)


def build_development_archive(root: Path, versions: Versions) -> DevelopmentArchive:
    def open_writer(
        project_id: str, conversation_id: str, owner: str, cluster: str | None
    ) -> ArchiveOutbox | None:
        if not lineage_enabled(project_id):
            return None
        store = ProjectStore(root)
        project = store.load(project_id, owner_user_id=owner)
        if project.project.conversation_id != conversation_id:
            return None
        if cluster:
            store.require_cluster(project, cluster)
        return ArchiveOutbox(root, project_id)

    return DevelopmentArchive(open_writer, versions)


_ADOPTION_PIN = "lineage_adoption_sha256"


def pin_adopted_nodes(
    project_id: str,
    nodes: list[ProjectNode],
    evidence_digest: str,
    proposal_digest: str,
    assets: JsonObject,
    dataset_replay: JsonObject | None,
) -> list[ProjectNode]:
    pin = canonical_sha256(
        {
            "evidence_sha256": evidence_digest,
            "proposal_sha256": proposal_digest,
            "assets": assets,
            "dataset_replay": dataset_replay,
        }
    )
    enabled = lineage_enabled(project_id)
    pinned = []
    for node in nodes:
        config = dict(node.config)
        config.pop(_ADOPTION_PIN, None)
        if enabled and isinstance(config.get("development_evidence"), dict):
            config[_ADOPTION_PIN] = pin
        pinned.append(node.model_copy(update={"config": config}))
    return pinned


def _adoption_path(node: ProjectNode) -> str | None:
    if not node.config.get(_ADOPTION_PIN):
        return None
    digest = canonical_sha256(node.config).removeprefix("sha256:")
    return f"dev/adoptions/{archive_segment(node.id)}/{digest}.json"


def _pinned_files(value: object) -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        path, digest = value.get("path"), value.get("sha256")
        if isinstance(path, str) and isinstance(digest, str):
            yield path, digest
        else:
            for item in value.values():
                yield from _pinned_files(item)
    elif isinstance(value, list):
        for item in value:
            yield from _pinned_files(item)


def archive_adoption(
    root: Path,
    project: ProjectInfo,
    evidence_digest: str,
    proposal_digest: str,
    assets: JsonObject,
    dataset_replay: JsonObject | None,
    conversations_root: Path,
) -> None:
    project_id = project.project.project_id
    if not lineage_enabled(project_id):
        return
    try:
        writer = ArchiveOutbox(root, project_id)
        replay_ids = dataset_replay.get("task_ids", []) if dataset_replay else []
        session = FileProductStore(conversations_root / project.project.conversation_id)
        receipts = (
            session.load_workflow_execution_requests()
            if session.metadata_path.is_file()
            and session.owner_id() == project.project.owner_user_id
            else {}
        )
        for node in project.graph.nodes:
            evidence = node.config.get("development_evidence")
            path = _adoption_path(node)
            if not isinstance(evidence, dict) or path is None:
                continue
            files = []
            stage_assets = assets.get(node.id, assets.get(node.type))
            pinned = set(_pinned_files(stage_assets))
            if node.type == "dataset" and isinstance(replay_ids, list):
                for receipt in receipts.values():
                    recipe = receipt.dataset_recipe
                    if (
                        receipt.conversation_id == project.project.conversation_id
                        and receipt.task_id in replay_ids
                        and recipe
                        and recipe.replay_of_task_id == evidence.get("task_id")
                    ):
                        pinned.update((a.path, a.sha256) for a in recipe.assets)
            for uri, checksum in sorted(pinned):
                basename = archive_segment(PurePosixPath(uri).name)
                target = f"dev/assets/{checksum.removeprefix('sha256:')}/{basename}"
                files.append(capture_reference(writer, target, uri, checksum))
            writer.record(
                path,
                {
                    "schema_version": 1,
                    "project_id": project_id,
                    "node_id": node.id,
                    "evidence_sha256": evidence_digest,
                    "proposal_sha256": proposal_digest,
                    "development_evidence": evidence,
                    "files": files,
                    **(
                        {"dataset_replay": dataset_replay}
                        if node.type == "dataset" and dataset_replay is not None
                        else {}
                    ),
                },
            )
    except Exception as exc:
        logger.warning("Adoption evidence pending (%s)", type(exc).__name__)


def archive_release(root: Path, published: "PublishedGraph") -> None:
    if not lineage_enabled(published.project_id):
        return
    try:
        box = ArchiveOutbox(root, published.project_id)
        prefix = f"releases/{archive_segment(published.release_id)}"
        graph = published.model_dump(mode="json")
        try:
            validate_archive_document(graph)
        except ValueError:
            graph_ref: JsonObject = {
                "available": False,
                "reason": "release_contains_unsafe_fields",
            }
        else:
            box.record(f"{prefix}/graph.json", graph)
            graph_ref = {"file": "graph.json", "sha256": canonical_sha256(graph)}
        nodes = []
        for n in published.nodes:
            nodes.append(
                {
                    "node_id": n.id,
                    "type": n.type,
                    "inputs": {
                        k: v.model_dump(mode="json", exclude={"binding"})
                        for k, v in n.inputs.items()
                    },
                    "outputs": {
                        k: v.model_dump(mode="json") for k, v in n.outputs.items()
                    },
                    "adoption_file": _adoption_path(n),
                    "development_evidence": n.config.get("development_evidence"),
                }
            )
        box.record(
            f"{prefix}/assets.json",
            {
                "schema_version": 1,
                "project_id": published.project_id,
                "release_id": published.release_id,
                "release_digest": published.content_sha256,
                "graph": graph_ref,
                "nodes": nodes,
            },
        )
    except Exception as exc:
        logger.warning("Release archive pending (%s)", type(exc).__name__)
