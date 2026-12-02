from __future__ import annotations

import re
import shlex
from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from hashlib import sha256
from pathlib import Path, PurePosixPath

from pyromind_agent_server.echomind_failure_evidence import redact_graph_failure_text
from pyromind_agent_server.echomind_sdk_eval_consolidation import (
    CustomEvalDefinition,
    sdk_evaluation_assets,
)
from pyromind_agent_server.echomind_train_backend import (
    _WANDB_KEY_MARKER,
    _WANDB_KEY_PATTERN,
)
from pyromind_agent_server.echomind_train_runtime import (
    TrainRuntimeError,
    TrainWorkflowSpec,
    normalize_wandb_builder_nodes,
    prepare_workflow_for_submission,
)
from pyromind_common.tools.data_preparation.runner import runtime_bundle_fingerprint
from pyromind_common.tools.utils.training_source import (
    WANDB_BUILDER_NODE_TYPE,
    WANDB_BUILDER_NODE_TYPES,
)
from pyromind_runtime.application.consolidation_evidence import (
    ConsolidationEvidence,
    ConsolidationEvidenceError,
    ConsolidationStageEvidence,
    consolidation_definition_sha256,
    select_consolidation_evidence,
)
from pyromind_runtime.application.versions import Versions
from pyromind_runtime.domain.content import JsonObject, JsonValue
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.persisted_payload import validate_persisted_payload
from pyromind_runtime.domain.preparation import ProjectView
from pyromind_runtime.domain.sft_reader import archived_sft_input
from pyromind_runtime.domain.storage_paths import (
    StoragePathError,
    from_storage_api_path,
    normalize_workspace_path,
)
from pyromind_runtime.domain.versions import VersionRun, canonical, fingerprint
from pyromind_runtime.domain.workflow_execution import WorkflowExecutionRequest
from pyromind_runtime.infrastructure.file_product_store import FileProductStore


_EMPTY_REQUEST = RequestContext(user_id="reference")
_EVALUATION_ASSET_ROLES = {
    "business_scoring",
    "dataset_config",
    "evaluation_config",
    "prediction_evaluation",
    "runtime_script",
    "scoring_script",
}
_REPORT_ASSET_NAMES = ("evaluation_report.css", "evaluation_report.js")
_EVAL_BUNDLE = ("evaluate_inference.py", *_REPORT_ASSET_NAMES)
_EVAL_RUNTIME_DIR = (
    Path(__file__).resolve().parents[2] / ".agents/skills/inference-evaluation/scripts"
)
_EVAL_ARGUMENTS = {
    "--run-id",
    "--endpoint",
    "--model",
    "--model-reference",
    "--dataset-path",
    "--dataset-config",
    "--evaluation-config",
    "--output-dir",
    "--report-assets-dir",
}
_SAFE_STORAGE_PATH = re.compile(r"/workspace/[a-zA-Z0-9._/-]+")
_CHECK_EVAL_ASSETS = (
    "import sys; from hashlib import sha256; from pathlib import Path; "
    "files = zip(sys.argv[1::2], sys.argv[2::2]); "
    "invalid = [p for p, digest in files if not Path(p).is_file() or "
    "sha256(Path(p).read_bytes()).hexdigest() != digest]; "
    "sys.exit('Eval assets missing or changed: ' + ', '.join(invalid) "
    "if invalid else 0)"
)
_SENSITIVE_FIELD = re.compile(
    r"(?:api|access|secret|private|session)key|authorization|cookie|password|"
    r"credential|signature|clientsecret|token$"
)
_CODE_FIELDS = {"command", "script", "environment", "env", "headers"}
_EVAL_FIELDS = {
    "cpu",
    "dataset_config",
    "evaluation_config",
    "inference",
    "input_path",
    "memory",
    "report_spec",
    "runtime_sha256",
}
_PATH_JOIN = "PathJoinNode"
_DATA = "DatasetConfigBuilderNode"
_BASE = "ModelConfigBuilderNode"
_TRAIN = "ModelTrainSFTNode"
_MERGE = "ModelMergeLoraNode"
_SERVE = "VLLMInference"
_SCORE = "CustomCommandCPUNode"
_DATA_KIND_NODES = {
    "DatasetConfigBuilderMessageNode",
    "DatasetConfigBuilderTextNode",
    "DatasetConfigBuilderVisionNode",
}
_DATA_INPUTS = {
    "train_data_path": "train_dataset",
    "val_data_path": "validation_dataset",
}
_TRAIN_MERGE_EDGE = (_TRAIN, "model_output_path", _MERGE, "lora_path")
_TRAIN_EDGES = {
    (
        "DatasetExtraConfigBuilderNode",
        "dataset_extra_config",
        _DATA,
        "dataset_extra_config",
    ),
    (_DATA, "dataset_config", _TRAIN, "dataset_config"),
    (_BASE, "model_config", _TRAIN, "model_config"),
    ("LoraConfigBuilderNode", "lora_config", _TRAIN, "lora_config"),
    ("TrainingConfigBuilderNode", "training_config", _TRAIN, "training_config"),
    ("AccelerateConfigBuilderNode", "accelerate_config", _TRAIN, "accelerate_config"),
    (WANDB_BUILDER_NODE_TYPE, "wandb_config", _TRAIN, "wandb_config"),
}
_PATH_FIELDS = {
    _PATH_JOIN: {"base_path", "subpath"},
    _DATA: set(),
    _BASE: {"model_path"},
    _TRAIN: {"output_path"},
    _MERGE: {"model_path", "output_path"},
}


def _dataset_research_scripts(
    versions: Versions,
    context: RequestContext,
    receipt: WorkflowExecutionRequest,
) -> list[JsonValue]:
    reference = receipt.correlation.execution if receipt.correlation else None
    if reference is None:
        return []
    project = versions.project(receipt.conversation_id, context, create=False)
    if project is None:
        return []
    attempt = [
        reference.plan_sequence,
        f"{reference.project_id}:{reference.task_id}:{reference.attempt}",
    ]
    scripts: dict[str, JsonObject] = {}
    for version in versions.store.list_versions(project.id):
        if (
            version.kind == "code"
            and version.state == "ready"
            and version.manifest.digest
            and version.manifest.summary.get("plan_execution") == attempt
        ):
            scripts[version.logical_key] = {
                "artifact_id": version.id,
                "logical_key": version.logical_key,
                "version": version.version_no,
                "role": version.manifest.output_role,
                "snapshot_digest": version.manifest.digest,
            }
    return list(scripts.values())


def consolidation_references(
    store: FileProductStore,
    evidence: ConsolidationEvidence,
    *,
    approved_project: ProjectView | None = None,
    versions: Versions | None = None,
    request_context: RequestContext | None = None,
) -> JsonObject:
    current = select_consolidation_evidence(
        store,
        approved_project=approved_project,
        task_ids={
            "dataset": evidence.dataset.task_id,
            "train": evidence.train.task_id,
            "eval": evidence.eval.task_id,
        },
    )
    if current != evidence:
        raise ConsolidationEvidenceError("Development execution evidence changed")

    receipts = tuple(store.load_workflow_execution_requests().values())
    dataset = _workflow_receipt(receipts, evidence.dataset, evidence.conversation_id)
    train = _workflow_receipt(receipts, evidence.train, evidence.conversation_id)
    if evidence.eval.source == "workflow_execution_request":
        receipt = _workflow_receipt(receipts, evidence.eval, evidence.conversation_id)
        lora_eval = _uses_eval_merge(receipt.workflow)
        safe, _ = _xyflow_reference(receipt.workflow)
        eval_reference: JsonObject = {
            "workflow": safe,
            "workflow_path": _source_path(receipt.workflow_path),
        }
    else:
        evaluation = [
            run
            for run in store.load_pipeline_runs().values()
            if run.task_id == evidence.eval.task_id
            and run.submission_status == "submitted"
            and run.conversation_id == evidence.conversation_id
            and run.execution_revision == evidence.eval.revision
            and consolidation_definition_sha256(run.definition)
            == evidence.eval.definition_sha256
        ]
        if len(evaluation) != 1:
            raise ConsolidationEvidenceError("Evaluation execution receipt changed")
        (evaluation_run,) = evaluation
        evaluation_config = evaluation_run.definition.get("evaluation_config")
        model_source = (
            evaluation_config.get("model_source")
            if isinstance(evaluation_config, dict)
            else None
        )
        lora_eval = isinstance(model_source, dict) and (
            model_source.get("type") == "lora_adapter"
            or (
                model_source.get("type") == "checkpoint"
                and model_source.get("kind") == "lora"
            )
        )

        eval_reference = {
            "definition": _project_fields(evaluation_run.definition, _EVAL_FIELDS),
            "output_dir": from_storage_api_path(evaluation_run.output_dir),
        }

    workflow, has_wandb_reference = _xyflow_reference(train.workflow)
    train_reference: JsonObject = {
        "workflow": workflow,
        "wandb_credential_task_id": train.task_id if has_wandb_reference else None,
    }
    train_input = archived_sft_input(train.workflow)
    if train_input:
        train_reference["development_input"] = {
            **train_input,
            "task_id": evidence.train.task_id,
            "workflow_path": _source_path(train.workflow_path),
            "workflow_sha256": evidence.train.definition_sha256,
        }
    if train.task_id and has_wandb_reference:
        candidate = _train_runtime_candidate(
            workflow, evidence.conversation_id, train.task_id, lora_adapter=lora_eval
        )
        if candidate is not None:
            train_reference["runtime_candidate"] = candidate
    dataset_reference: JsonObject = {
        "task_id": dataset.task_id,
        "workflow_path": _source_path(dataset.workflow_path),
        "source_nodes": _dataset_nodes(dataset.workflow),
        "command_omitted": True,
    }
    if versions is not None and request_context is not None:
        scripts = _dataset_research_scripts(versions, request_context, dataset)
        if scripts:
            dataset_reference["research_scripts"] = scripts
    return {
        "dataset": dataset_reference,
        "train": train_reference,
        "eval": eval_reference,
    }


def consolidation_evaluation_reference(
    versions: Versions | None,
    evidence: ConsolidationEvidence,
    context: RequestContext,
    *,
    runtime_dir: Path = _EVAL_RUNTIME_DIR,
    store: FileProductStore | None = None,
    read_asset: Callable[[str], bytes] | None = None,
    approved_base_model: str | None = None,
) -> JsonObject:
    if evidence.eval.source == "workflow_execution_request":
        if store is None:
            return {"runtime_blocker": "缺少 SDK 评测工作流的回执归档。"}
        try:
            store.authorize(context.user_id, context.profile_id)
            receipt = _workflow_receipt(
                tuple(store.load_workflow_execution_requests().values()),
                evidence.eval,
                evidence.conversation_id,
            )
            indexes, arguments = _evaluation_arguments(receipt.workflow)
            if (
                receipt.request_id != f"sdk:{evidence.eval.task_id}"
                or PurePosixPath(arguments["script"]).name != "evaluate_inference.py"
            ):
                raise ValueError(
                    "该 SDK 评测使用自定义执行器，需要已审阅的 Eval 配方。"
                )
        except (OSError, ValueError, TrainRuntimeError) as exc:
            return {"runtime_blocker": _safe_text(str(exc))}
        try:
            definition, directory, assets = sdk_evaluation_assets(
                store, receipt, arguments, runtime_dir, read_asset
            )
            safe, _ = _xyflow_reference(receipt.workflow)
            candidate = _bind_evaluation_workflow(
                safe,
                indexes,
                arguments,
                definition,
                evidence,
                arguments["--run-id"],
                directory,
                assets,
                approved_base_model=approved_base_model,
            )
            return {
                "runtime_candidate": candidate,
                "assets": assets,
                "standard_sdk": True,
            }
        except CustomEvalDefinition as exc:
            return {"runtime_blocker": _safe_text(str(exc))}
        except (OSError, ValueError, TrainRuntimeError) as exc:
            return {"runtime_blocker": _safe_text(str(exc)), "standard_sdk": True}
    if versions is None:
        return {"runtime_blocker": "Eval 版本归档不可用。"}
    project = versions.project(evidence.conversation_id, context, create=False)
    if project is None:
        return {"runtime_blocker": "No versioned Eval archive for this conversation."}
    records = [
        run
        for run in versions.store.list_runs(project.id)
        if run.source.kind == "pipeline"
        and run.source.task_id == evidence.eval.task_id
        and run.source.execution_revision == evidence.eval.revision
    ]
    if len(records) != 1:
        return {"runtime_blocker": "Could not identify a unique archived Eval run."}
    (record,) = records
    assets: JsonObject = {}
    for role, version_id in record.spec.inputs.items():
        if role not in _EVALUATION_ASSET_ROLES:
            continue
        try:
            version = versions.store.get_version(project.id, version_id)
        except LookupError:
            continue
        storage_ref = version.manifest.storage_ref
        digest = version.manifest.digest
        if (
            version.state != "ready"
            or not storage_ref
            or not digest
            or not re.fullmatch(r"(?:sha256:)?[a-f0-9]{64}", digest)
        ):
            continue
        try:
            path = from_storage_api_path(storage_ref)
        except StoragePathError:
            continue
        if _safe_text(path) == path:
            assets[role] = {"path": path, "sha256": digest.removeprefix("sha256:")}
    reference: JsonObject = {"assets": assets}
    definition = record.spec.parameters.get("definition")
    if isinstance(definition, dict) and isinstance(
        workflow := definition.get("workflow"), dict
    ):
        safe_workflow, _ = _xyflow_reference(workflow)
        reference["workflow"] = safe_workflow
        try:
            candidate, report_assets = _evaluation_runtime_candidate(
                record,
                definition,
                workflow,
                safe_workflow,
                assets,
                evidence,
                runtime_dir,
                approved_base_model=approved_base_model,
            )
            code_id = record.spec.inputs.get("code")
            if not code_id:
                raise ValueError("Eval workflow source version is missing.")
            code_version = versions.store.get_version(project.id, code_id)
            code_digest = code_version.manifest.digest
            if (
                code_version.state != "ready"
                or code_version.manifest.source.filename != "workflow.py"
                or not isinstance(code_digest, str)
                or not re.fullmatch(r"(?:sha256:)?[a-f0-9]{64}", code_digest)
            ):
                raise ValueError("Eval workflow source version is not verified.")
        except LookupError:
            reference["runtime_blocker"] = "Eval workflow source version is missing."
        except (OSError, ValueError, TrainRuntimeError) as exc:
            reference["runtime_blocker"] = _safe_text(str(exc))
        else:
            assets.update(report_assets)
            reference["workflow_version"] = code_id
            reference["runtime_candidate"] = candidate
    else:
        reference["runtime_blocker"] = "The archived Eval workflow is missing."
    return reference


def _evaluation_runtime_candidate(
    record: VersionRun,
    archive: JsonObject,
    workflow: JsonObject,
    candidate: JsonObject,
    assets: JsonObject,
    evidence: ConsolidationEvidence,
    runtime_dir: Path,
    *,
    approved_base_model: str | None,
) -> tuple[JsonObject, JsonObject]:
    definition = archive.get("definition")
    script = archive.get("runtime_script")
    if (
        not isinstance(definition, dict)
        or consolidation_definition_sha256(definition)
        != evidence.eval.definition_sha256
        or not isinstance(script, str)
    ):
        raise ValueError("Archived Eval definition does not match the successful task.")
    if definition.get("report_spec") or definition.get("business_scoring"):
        raise ValueError(
            "Eval uses optional scoring or report assets without pinned bindings."
        )
    expected_bundle = definition.get("runtime_sha256")
    if (
        not isinstance(expected_bundle, str)
        or runtime_bundle_fingerprint(runtime_dir, _EVAL_BUNDLE) != expected_bundle
        or (runtime_dir / "evaluate_inference.py").read_bytes() != script.encode()
    ):
        raise ValueError(
            "Eval report assets are unavailable for its recorded runtime digest."
        )

    indexes, arguments = _evaluation_arguments(workflow)
    run_path = (
        f"/workspace/.pyromind-agent/{evidence.conversation_id}/"
        f"data_preparation/{record.source.source_id}"
    )
    dataset_config = definition.get("dataset_config")
    evaluation_config = definition.get("evaluation_config")
    if not isinstance(dataset_config, dict) or not isinstance(evaluation_config, dict):
        raise ValueError("Eval is missing its versioned dataset mapping or rubric.")
    source_artifacts = (
        ("runtime_script", arguments["script"], script),
        ("dataset_config", arguments["--dataset-config"], canonical(dataset_config)),
        (
            "evaluation_config",
            arguments["--evaluation-config"],
            canonical(evaluation_config),
        ),
    )
    pinned: JsonObject = {}
    for role, raw_path, content in source_artifacts:
        path = _safe_eval_path(raw_path)
        digest = sha256(content.encode()).hexdigest()
        asset = assets.get(role)
        if (
            not isinstance(asset, dict)
            or asset.get("path") != path
            or asset.get("sha256") != fingerprint({PurePosixPath(path).name: digest})
        ):
            raise ValueError(f"Eval versioned asset {role} is missing or changed.")
        pinned[role] = {"path": path, "sha256": digest}
    report_assets: JsonObject = {}
    for name in _REPORT_ASSET_NAMES:
        path = f"{run_path}/{name}"
        digest = sha256((runtime_dir / name).read_bytes()).hexdigest()
        report_assets[name] = {"path": path, "sha256": digest}

    candidate = _bind_evaluation_workflow(
        candidate,
        indexes,
        arguments,
        definition,
        evidence,
        record.source.source_id,
        run_path,
        {**pinned, **report_assets},
        approved_base_model=approved_base_model,
    )
    return candidate, report_assets


def _evaluation_arguments(
    workflow: JsonObject,
) -> tuple[dict[str, int], dict[str, str]]:
    indexes, command = _evaluation_topology(
        _objects(workflow.get("nodes")), _objects(workflow.get("edges"))
    )
    tokens = shlex.split(command)
    if (
        len(tokens) != 2 + 2 * len(_EVAL_ARGUMENTS)
        or tokens[0] != "python3"
        or set(tokens[2::2]) != _EVAL_ARGUMENTS
        or '--endpoint "$param"' not in command
    ):
        raise ValueError(
            "Archived Eval command does not match the qualified scorer CLI."
        )
    arguments = dict(zip(tokens[2::2], tokens[3::2], strict=True))
    arguments["script"] = tokens[1]
    return indexes, arguments


def _uses_eval_merge(workflow: JsonObject) -> bool:
    try:
        indexes, _ = _evaluation_topology(
            _objects(workflow.get("nodes")), _objects(workflow.get("edges"))
        )
    except ValueError:
        return False
    return _MERGE in indexes


def _bind_evaluation_workflow(
    workflow: JsonObject,
    indexes: dict[str, int],
    arguments: dict[str, str],
    definition: JsonObject,
    evidence: ConsolidationEvidence,
    run_id: str,
    expected_path: str,
    assets: JsonObject,
    *,
    approved_base_model: str | None,
) -> JsonObject:
    model = arguments["--model"]
    run_path = _safe_eval_path(arguments["--report-assets-dir"])
    if (
        not re.fullmatch(r"[a-f0-9]{32}", evidence.conversation_id)
        or arguments["--run-id"] != run_id
        or arguments["--endpoint"] != "$param"
        or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", model)
        or _safe_eval_path(arguments["--output-dir"]) != run_path
        or run_path != expected_path
        or _safe_eval_path(arguments["--dataset-path"])
        != _safe_eval_path(definition.get("input_path"))
    ):
        raise ValueError("Eval command does not match the recorded run and dataset.")

    safe_workflow = deepcopy(workflow)
    nodes = _objects(safe_workflow.get("nodes"))
    lora_eval = _MERGE in indexes
    model_reference = _safe_eval_path(arguments["--model-reference"])
    for node_type, index in indexes.items():
        config = _node_config(nodes[index])
        if config is None:
            raise ValueError("Eval workflow is missing a qualified node configuration.")
        if node_type == _MERGE:
            if _safe_eval_path(config.get("lora_path")) != model_reference:
                raise ValueError("Eval merge and scorer reference different adapters.")
            base_model = _safe_eval_path(config.get("model_path"))
            if approved_base_model and base_model != _safe_eval_path(
                approved_base_model
            ):
                raise ValueError(
                    "Eval merge base model differs from the approved Train base."
                )
            if _safe_eval_path(config.get("output_path")) != f"{run_path}/merged-model":
                raise ValueError("Eval merge output is outside its recorded run.")
            config.update(lora_path="", model_path="", output_path="")
        elif node_type == _SERVE:
            if lora_eval:
                if config.get("model_path") not in (None, ""):
                    raise ValueError(
                        "Eval serving model must come from the merge edge."
                    )
            elif _safe_eval_path(config.get("model_path")) != model_reference:
                raise ValueError("Eval serving node and scorer use different models.")
            else:
                config["model_path"] = ""
        else:
            config["command"] = ""
        if _has_unbound_config(config):
            raise ValueError("Eval workflow contains an unbound Storage path.")

    output_root = (
        f"/workspace/.pyromind-agent/{evidence.conversation_id}/echomind-runs/"
        "{graph_run_id}/{stage_run_id}"
    )
    run_output = f"{output_root}/evaluation"
    bindings: dict[str, str]
    templates: dict[str, str] = {}
    probe_inputs = {
        "candidate_model": "/workspace/probe/candidate",
        "validation_dataset": "/workspace/probe/heldout.jsonl",
    }
    if lora_eval:
        merge_config = f"nodes[{indexes[_MERGE]}].data.config"
        bindings = {
            f"{merge_config}.lora_path": "candidate_model",
            f"{merge_config}.model_path": "base_model",
        }
        templates[f"{merge_config}.output_path"] = f"{output_root}/merged-model"
        probe_inputs["base_model"] = "/workspace/probe/base-model"
    else:
        bindings = {
            f"nodes[{indexes[_SERVE]}].data.config.model_path": "candidate_model"
        }
    output_uri = f"{run_output}/report.json"
    checks = " ".join(
        f"{shlex.quote(path)} {asset['sha256']}"
        for asset in assets.values()
        if isinstance(asset, dict) and isinstance(path := asset.get("path"), str)
    )
    script_path = _safe_eval_path(arguments["script"])
    dataset_path = _safe_eval_path(arguments["--dataset-config"])
    evaluation_path = _safe_eval_path(arguments["--evaluation-config"])
    command_template = (
        f"python3 -c {shlex.quote(_CHECK_EVAL_ASSETS)} {checks} && "
        f"python3 {shlex.quote(script_path)} "
        "--run-id '{graph_run_id}' "
        f'--endpoint "$param" --model {shlex.quote(model)} '
        "--model-reference '{candidate_model}' --dataset-path '{validation_dataset}' "
        f"--dataset-config {shlex.quote(dataset_path)} "
        f"--evaluation-config {shlex.quote(evaluation_path)} "
        f"--output-dir '{run_output}' --report-assets-dir {shlex.quote(run_path)} "
        "&& test -s '{output_uri}'"
    )
    command_path = f"nodes[{indexes[_SCORE]}].data.config.command"
    probe = {"graph_run_id": "probe-run", "stage_run_id": "probe-stage"}
    prepare_workflow_for_submission(
        safe_workflow,
        spec=TrainWorkflowSpec(
            task_name="consolidation-probe",
            conversation_id=evidence.conversation_id,
            cluster="probe",
            workflow=safe_workflow,
            bindings=bindings,
            workflow_templates=templates,
            inputs=probe_inputs,
            output_uri=output_uri.format_map(probe),
            artifact_selection="evaluation_report",
            command_template=command_template,
            command_binding_path=command_path,
            template_values={**probe, "output_uri": output_uri.format_map(probe)},
        ),
    )
    result: JsonObject = {
        "workflow": safe_workflow,
        "workflow_bindings": dict(bindings),
        "command_template": command_template,
        "command_binding_path": command_path,
        "output_uri": output_uri,
        "artifact_selection": "evaluation_report",
        "runtime_sha256": definition["runtime_sha256"],
    }
    if templates:
        result["workflow_templates"] = dict(templates)
    return result


def _safe_eval_path(value: JsonValue) -> str:
    if not isinstance(value, str):
        raise ValueError("Eval requires a Storage path.")
    path = from_storage_api_path(value)
    if not _SAFE_STORAGE_PATH.fullmatch(path):
        raise ValueError("Eval uses a Storage path unsafe for its command template.")
    return path


def _node_config(node: JsonObject) -> JsonObject | None:
    data = node.get("data")
    config = data.get("config") if isinstance(data, dict) else None
    return config if isinstance(config, dict) else None


def _evaluation_topology(
    nodes: list[JsonObject], edges: list[JsonObject]
) -> tuple[dict[str, int], str]:
    indexes: dict[str, int] = {}
    ids: set[str] = set()
    for index, node in enumerate(nodes):
        data = node.get("data")
        if (
            not isinstance(data, dict)
            or not isinstance(node_type := data.get("nodeType"), str)
            or node_type in indexes
            or not isinstance(node_id := node.get("id"), str)
            or node_id in ids
        ):
            raise ValueError("Archived Eval workflow has invalid or duplicate nodes.")
        indexes[node_type] = index
        ids.add(node_id)
    if indexes.keys() not in ({_SERVE, _SCORE}, {_MERGE, _SERVE, _SCORE}):
        raise ValueError(
            "Archived Eval requires inference and scoring with an optional LoRA merge."
        )
    serving, scorer = nodes[indexes[_SERVE]], nodes[indexes[_SCORE]]
    links = [(serving["id"], "endpoint", scorer["id"], "param")]
    if _MERGE in indexes:
        merge = nodes[indexes[_MERGE]]
        links.append((merge["id"], "merged_model_path", serving["id"], "model_path"))
    actual = [
        (
            edge.get("source"),
            edge.get("sourceHandle"),
            edge.get("target"),
            edge.get("targetHandle"),
        )
        for edge in edges
    ]
    config = _node_config(scorer)
    if (
        len(actual) != len(links)
        or any(link not in actual for link in links)
        or config is None
        or not isinstance(command := config.get("command"), str)
    ):
        raise ValueError("Archived Eval has invalid input links between its stages.")
    return indexes, command


def _workflow_receipt(
    receipts: tuple[WorkflowExecutionRequest, ...],
    stage: ConsolidationStageEvidence,
    conversation_id: str,
) -> WorkflowExecutionRequest:
    matches = [
        receipt
        for receipt in receipts
        if receipt.task_id == stage.task_id
        and receipt.status == "submitted"
        and receipt.conversation_id == conversation_id
        and receipt.revision == stage.revision
        and consolidation_definition_sha256(receipt.workflow) == stage.definition_sha256
    ]
    if len(matches) != 1:
        raise ConsolidationEvidenceError("Workflow execution receipt changed")
    return matches[0]


def _source_path(value: str) -> str | None:
    if re.fullmatch(r"version://[rv][0-9]+", value):
        return value
    if not re.fullmatch(r"[\w./-]+", value) or ".." in PurePosixPath(value).parts:
        return None
    return value if _safe_text(value) == value else None


def _dataset_nodes(workflow: JsonObject) -> list[JsonValue]:
    result: list[JsonValue] = []
    for node in _objects(workflow.get("nodes")):
        data = node.get("data")
        if not isinstance(data, dict):
            continue
        config = data.get("config")
        result.append(
            {
                "id": _sanitize(node.get("id")),
                "node_type": _sanitize(data.get("nodeType")),
                "config": _project_fields(config, {"cpu", "memory"})
                if isinstance(config, dict)
                else {},
            }
        )
    return result


def _xyflow_reference(workflow: JsonObject) -> tuple[JsonObject, bool]:
    nodes: list[JsonValue] = []
    has_wandb_reference = False
    for node in _objects(workflow.get("nodes")):
        data = node.get("data")
        if not isinstance(data, dict):
            continue
        archived_config = data.get("config")
        config = (
            _safe_object(archived_config) if isinstance(archived_config, dict) else {}
        )
        if data.get("nodeType") in WANDB_BUILDER_NODE_TYPES and isinstance(
            archived_config, dict
        ):
            key = archived_config.get("wandb_api_key")
            if isinstance(key, str) and (
                key == _WANDB_KEY_MARKER or _WANDB_KEY_PATTERN.fullmatch(key)
            ):
                config["wandb_api_key"] = _WANDB_KEY_MARKER
                has_wandb_reference = True
        nodes.append(
            {
                **_project_fields(node, {"id", "type", "position"}),
                "data": {
                    **_project_fields(data, {"nodeType", "display_name"}),
                    "config": config,
                },
            }
        )
    return (
        {
            **_project_fields(workflow, {"id", "name", "timestamp", "viewport"}),
            "nodes": nodes,
            "edges": [
                _project_fields(
                    edge, {"id", "source", "target", "sourceHandle", "targetHandle"}
                )
                for edge in _objects(workflow.get("edges"))
            ],
        },
        has_wandb_reference,
    )


def _train_graph_inputs(
    candidate: JsonObject,
    *,
    lora_adapter: bool,
) -> tuple[list[JsonObject], list[JsonObject], set[str]] | None:
    nodes = _objects(candidate.get("nodes"))
    edges = _objects(candidate.get("edges"))
    types: dict[str, str] = {}
    data_ports: set[str] = set()
    for node in nodes:
        node_id = node.get("id")
        data = node.get("data")
        if (
            not isinstance(node_id, str)
            or node_id in types
            or not isinstance(data, dict)
        ):
            return None
        node_type = data.get("nodeType")
        config = data.get("config")
        if not isinstance(node_type, str) or not isinstance(config, dict):
            return None
        path_fields = {key for key in config if key.endswith(("path", "_dir", "_uri"))}
        if node_type == _DATA:
            for port in path_fields.intersection(_DATA_INPUTS):
                path = config[port]
                if path is None or path == "":
                    continue
                if not isinstance(path, str):
                    return None
                try:
                    normalize_workspace_path(path)
                except StoragePathError:
                    return None
                data_ports.add(port)
            path_fields.difference_update(_DATA_INPUTS)
        if path_fields != _PATH_FIELDS.get(node_type, set()):
            return None
        types[node_id] = node_type
    kind_nodes = _DATA_KIND_NODES.intersection(types.values())
    if len(kind_nodes) != 1:
        return None
    required_edges = _TRAIN_EDGES | {
        (kind_nodes.pop(), "dataset_kind_config", _DATA, "dataset_kind_config")
    }
    if not lora_adapter or _MERGE in types.values():
        required_edges.add(_TRAIN_MERGE_EDGE)
    required_types = {name for edge in required_edges for name in edge[::2]}
    if Counter(t for t in types.values() if t != _PATH_JOIN) != Counter(required_types):
        return None
    topology = set()
    path_joins = set()
    retained_edges = []
    for edge in edges:
        source, target = edge.get("source"), edge.get("target")
        source_port, target_port = edge.get("sourceHandle"), edge.get("targetHandle")
        if (
            not isinstance(source, str)
            or not isinstance(target, str)
            or not isinstance(source_port, str)
            or not isinstance(target_port, str)
        ):
            return None
        if types.get(source) == _PATH_JOIN:
            if (
                source_port != "joined_path"
                or types.get(target) != _DATA
                or target_port not in _DATA_INPUTS
                or target_port in data_ports
                or source in path_joins
            ):
                return None
            data_ports.add(target_port)
            path_joins.add(source)
        else:
            topology.add(
                (types.get(source), source_port, types.get(target), target_port)
            )
            retained_edges.append(edge)
    if (
        "train_data_path" not in data_ports
        or topology != required_edges
        or len(retained_edges) != len(required_edges)
        or path_joins != {node for node, kind in types.items() if kind == _PATH_JOIN}
    ):
        return None

    retained_nodes = [node for node in nodes if node["id"] not in path_joins]
    if lora_adapter:
        merge_ids = {
            node_id for node_id, node_type in types.items() if node_type == _MERGE
        }
        retained_nodes = [
            node for node in retained_nodes if node["id"] not in merge_ids
        ]
        retained_edges = [
            edge for edge in retained_edges if edge["target"] not in merge_ids
        ]
    return retained_nodes, retained_edges, data_ports


def _train_runtime_candidate(
    workflow: JsonObject,
    conversation_id: str,
    task_id: str,
    *,
    lora_adapter: bool = False,
) -> JsonObject | None:
    if not re.fullmatch(r"[a-f0-9]{32}", conversation_id):
        return None
    candidate = deepcopy(workflow)
    normalize_wandb_builder_nodes(candidate)
    graph_inputs = _train_graph_inputs(candidate, lora_adapter=lora_adapter)
    if graph_inputs is None:
        return None
    retained_nodes, retained_edges, data_ports = graph_inputs
    candidate["nodes"] = list(retained_nodes)
    candidate["edges"] = list(retained_edges)
    positions: dict[str, int] = {}
    for index, node in enumerate(retained_nodes):
        data = node["data"]
        assert isinstance(data, dict)
        node_type = data["nodeType"]
        assert isinstance(node_type, str)
        positions[node_type] = index
        config = data["config"]
        assert isinstance(config, dict)
        for key in _PATH_FIELDS.get(node_type, set()):
            config[key] = ""
        if node_type == _DATA:
            config.update(dict.fromkeys(data_ports, ""))
        if _has_unbound_config(config):
            return None

    output_root = (
        f"/workspace/.pyromind-agent/{conversation_id}/echomind-runs/"
        "{graph_run_id}/{stage_run_id}"
    )
    adapter_root = f"{output_root}/lora"
    output_uri = adapter_root if lora_adapter else f"{output_root}/merged-model"
    selection = "lora_adapter" if lora_adapter else "merged_model"
    output_node = _TRAIN if lora_adapter else _MERGE
    output_node_id = retained_nodes[positions[output_node]]["id"]
    assert isinstance(output_node_id, str)
    bindings = {
        **{
            f"nodes[{positions[_DATA]}].data.config.{port}": role
            for port, role in _DATA_INPUTS.items()
            if port in data_ports
        },
        f"nodes[{positions[_BASE]}].data.config.model_path": "base_model",
    }
    templates: dict[str, str] = {}
    if not lora_adapter:
        bindings[f"nodes[{positions[_MERGE]}].data.config.model_path"] = "base_model"
        templates[f"nodes[{positions[_TRAIN]}].data.config.output_path"] = adapter_root
    probe = {"graph_run_id": "probe-run", "stage_run_id": "probe-stage"}
    try:
        prepare_workflow_for_submission(
            candidate,
            spec=TrainWorkflowSpec(
                task_name="consolidation-probe",
                conversation_id=conversation_id,
                cluster="probe",
                workflow=candidate,
                wandb_credential_task_id=task_id,
                bindings=bindings,
                workflow_templates=templates,
                inputs={key: f"/workspace/probe/{key}" for key in bindings.values()},
                output_uri=output_uri.format_map(probe),
                artifact_selection=selection,
                output_node_id=output_node_id,
                template_values=probe,
            ),
        )
    except (TrainRuntimeError, ValueError):
        return None
    result: JsonObject = {
        "workflow": candidate,
        "workflow_bindings": dict(bindings),
        "output_uri": output_uri,
        "output_node_id": output_node_id,
        "artifact_selection": selection,
        "wandb_credential_task_id": task_id,
    }
    if templates:
        result["workflow_templates"] = dict(templates)
    return result


def _has_unbound_config(value: JsonValue) -> bool:
    if isinstance(value, dict):
        return any(_has_unbound_config(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_unbound_config(item) for item in value)
    return isinstance(value, str) and (
        value == "[redacted]" or value.startswith(("/", "file://", "storage://"))
    )


def _objects(value: JsonValue) -> list[JsonObject]:
    return (
        [entry for entry in value if isinstance(entry, dict)]
        if isinstance(value, list)
        else []
    )


def _project_fields(source: JsonObject, fields: set[str]) -> JsonObject:
    return _safe_object({key: value for key, value in source.items() if key in fields})


def _safe_object(source: JsonObject) -> JsonObject:
    return {
        key: _sanitize(value)
        for key, value in source.items()
        if (normalized := re.sub(r"[^a-z0-9]", "", key.lower())) not in _CODE_FIELDS
        and _SENSITIVE_FIELD.search(normalized) is None
        and _safe_text(key) == key
    }


def _sanitize(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return _safe_object(value)
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return _safe_text(value)
    return value


def _safe_text(value: str) -> str:
    try:
        validate_persisted_payload(value)
    except ValueError:
        return "[redacted]"
    return (
        value
        if redact_graph_failure_text(value, _EMPTY_REQUEST) == value
        else "[redacted]"
    )
