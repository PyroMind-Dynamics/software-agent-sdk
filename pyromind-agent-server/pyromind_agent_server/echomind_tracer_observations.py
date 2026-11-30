from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict
from pyromind_sdk.client.base import PyroMindAPIError

from pyromind_agent_server.echomind_acquisition_runtime import (
    HttpTracerAcquisitionTransport,
)
from pyromind_agent_server.echomind_runtime_access import platform_request_token
from pyromind_agent_server.echomind_runtime_credentials import RuntimeCredentialStore
from pyromind_agent_server.echomind_runtime_slots import (
    EchoMindTracerProvider,
    RuntimeSlotStore,
)
from pyromind_common.tools.utils.platform_env import (
    platform_cluster_route,
    platform_cluster_target,
)
from pyromind_common.tools.utils.pyromind_api_client import (
    get_cached_api_key,
    get_pyromind_api_client,
)
from pyromind_runtime.domain.context import RequestContext


_CACHE_SECONDS = 10
_CACHE_ENTRIES = 64
_HOP_TIMEOUT_SECONDS = 2
_READ_TIMEOUT_SECONDS = 7


class TracerBufferObservation(BaseModel):
    model_config = ConfigDict(frozen=True)

    held: int | None = None
    capacity: int | None = None
    collected: int | None = None
    batch_size: int | None = None
    ready_count: int | None = None
    inflight_count: int | None = None
    current_batch_index: int | None = None
    batch_mode: bool | None = None


class TracerObservation(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Literal["available", "unavailable", "not_bound"]
    resource_id: str | None = None
    checked_at: datetime | None = None
    buffer: TracerBufferObservation | None = None


@dataclass(frozen=True)
class _Binding:
    projects_root: Path
    project_id: str
    owner: str
    cluster: str
    resource_id: str
    endpoint: str | None
    inference_id: str | None
    inference_model: str | None


def _binding(root: Path, project_id: str, owner: str, cluster: str) -> _Binding | None:
    slot = RuntimeSlotStore(root).load_optional(project_id)
    if slot is None:
        return None
    tracer = slot.tracer
    if tracer is None or not (resource_id := tracer.resource_id):
        return None
    serving = slot.serving_inference
    return _Binding(
        projects_root=root,
        project_id=project_id,
        owner=owner,
        cluster=cluster,
        resource_id=resource_id,
        endpoint=tracer.endpoint,
        inference_id=tracer.target_inference_resource_id,
        inference_model=serving.model_uri if serving else None,
    )


def _probe(
    binding: _Binding,
    context: RequestContext,
    credential_store: RuntimeCredentialStore | None,
) -> TracerBufferObservation | None:
    route = platform_cluster_route(binding.cluster)
    env, _ = platform_cluster_target(route)
    if token := platform_request_token(context):
        headers = {"x-cluster": route}
        if context.cookie:
            headers["cookie"] = context.cookie
        if context.authorization:
            headers["authorization"] = context.authorization
        access_key = get_cached_api_key(env, token, headers, _HOP_TIMEOUT_SECONDS)
    else:
        access_key = (
            credential_store.load(binding.owner, route) if credential_store else None
        )
    if not access_key:
        raise PermissionError("Tracer status requires platform credentials.")
    with get_pyromind_api_client(
        env=env,
        cluster=route,
        api_key=access_key,
        timeout=_HOP_TIMEOUT_SECONDS,
        max_retries=0,
    ) as client:
        provider = EchoMindTracerProvider(client=client, cluster=route)
        endpoint = provider.endpoint(binding.resource_id)
        if not binding.endpoint or endpoint != binding.endpoint.rstrip("/"):
            raise ValueError("Tracer endpoint does not match the current binding.")
        proxy_key = provider.secret_key(binding.resource_id)
    if not proxy_key:
        raise PermissionError("Tracer proxy credentials are unavailable.")
    with httpx.Client(timeout=_HOP_TIMEOUT_SECONDS) as proxy:
        status = HttpTracerAcquisitionTransport(client=proxy).status(
            endpoint=endpoint, access_key=proxy_key
        )
    fields = status.model_dump(exclude_unset=True)
    for output, source in (
        ("collected", "collected_data_size"),
        ("batch_size", "buffer_size"),
    ):
        if source in fields:
            fields[output] = fields.pop(source)
    return TracerBufferObservation.model_validate(fields) if fields else None


class TracerObservationReader:
    """Coalesce on-demand reads of each exact Project resource binding."""

    def __init__(self) -> None:
        self._cache: OrderedDict[_Binding, tuple[float, TracerObservation]] = (
            OrderedDict()
        )
        self._inflight: dict[_Binding, asyncio.Task[TracerObservation]] = {}

    async def read(
        self,
        *,
        projects_root: Path,
        project_id: str,
        cluster: str,
        context: RequestContext,
        credential_store: RuntimeCredentialStore | None,
    ) -> TracerObservation:
        scope = (projects_root, project_id, context.user_id, cluster)
        try:
            binding = await asyncio.to_thread(_binding, *scope)
        except (OSError, ValueError):
            return TracerObservation(status="unavailable")
        if binding is None:
            return TracerObservation(status="not_bound")
        if not binding.endpoint:
            return TracerObservation(
                status="unavailable", resource_id=binding.resource_id
            )
        cached = self._cache.get(binding)
        if cached and time.monotonic() < cached[0]:
            self._cache.move_to_end(binding)
            return cached[1]
        task = self._inflight.get(binding)
        if task is None:
            task = asyncio.create_task(
                self._refresh(binding, context, credential_store)
            )
            self._inflight[binding] = task
        try:
            return await asyncio.wait_for(
                asyncio.shield(task), timeout=_READ_TIMEOUT_SECONDS
            )
        except TimeoutError:
            return TracerObservation(
                status="unavailable", resource_id=binding.resource_id
            )

    async def _refresh(
        self,
        binding: _Binding,
        context: RequestContext,
        credential_store: RuntimeCredentialStore | None,
    ) -> TracerObservation:
        try:
            try:
                buffer = await asyncio.to_thread(
                    _probe, binding, context, credential_store
                )
                result = TracerObservation(
                    status="available",
                    resource_id=binding.resource_id,
                    checked_at=datetime.now(UTC),
                    buffer=buffer,
                )
            except (
                httpx.HTTPError,
                PyroMindAPIError,
                OSError,
                RuntimeError,
                ValueError,
            ):
                result = TracerObservation(
                    status="unavailable",
                    resource_id=binding.resource_id,
                    checked_at=datetime.now(UTC),
                )
            try:
                current = await asyncio.to_thread(
                    _binding,
                    binding.projects_root,
                    binding.project_id,
                    binding.owner,
                    binding.cluster,
                )
            except (OSError, ValueError):
                return TracerObservation(status="unavailable")
            if current is None:
                return TracerObservation(status="not_bound")
            if current != binding:
                return TracerObservation(
                    status="unavailable", resource_id=current.resource_id
                )
            self._cache[binding] = (time.monotonic() + _CACHE_SECONDS, result)
            self._cache.move_to_end(binding)
            if len(self._cache) > _CACHE_ENTRIES:
                self._cache.popitem(last=False)
            return result
        finally:
            self._inflight.pop(binding, None)
