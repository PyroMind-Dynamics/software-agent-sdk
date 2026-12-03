import type { Context, Message } from "@earendil-works/pi-ai";
import type { ModelRuntime } from "@earendil-works/pi-coding-agent";
import { LangfuseOtelSpanAttributes, startObservation } from "@langfuse/tracing";
import type { LangfuseGeneration, LangfuseSpan, LangfuseTool } from "@langfuse/tracing";
import { isSpanContextValid, TraceFlags, type SpanContext } from "@opentelemetry/api";
import { RandomIdGenerator } from "@opentelemetry/sdk-trace-node";
import { isRecord, type JsonObject, type JsonValue } from "../protocol.js";
import type { JsonlRpcPeer } from "../rpc-peer.js";
import { buildCostDetails, buildUsageDetails, createRuntime, loadConfig, truncateText, type LangfuseConfig } from "./langfuse-plugin.js";
import { observationRunKind, redact } from "./recorder.js";

type StageMode = "stage_delivery" | "stage_analysis";
type ChildObservation = LangfuseGeneration | LangfuseTool;
const REPORT_NAME = "Stage Report";

function observe<T>(record: () => T): T | undefined {
  try {
    return record();
  } catch {
    console.error("[pi-langfuse] Could not record stage observation");
    return undefined;
  }
}

function traceMessage(message: Message): Record<string, unknown> {
  const content = typeof message.content === "string" ? message.content : message.content.filter(
    part => part.type !== "thinking",
  ).map(part => {
    if (part.type === "image") return { type: part.type, mime_type: part.mimeType };
    if (part.type === "toolCall") {
      return { type: part.type, id: part.id, name: part.name, arguments: part.arguments };
    }
    return { type: part.type, text: part.text };
  });
  return {
    role: message.role,
    content,
    ...(message.role === "toolResult" ? {
      tool_call_id: message.toolCallId, tool_name: message.toolName, is_error: message.isError,
    } : {}),
  };
}

function traceModelInput(context: Context): Record<string, unknown> {
  return {
    system_prompt: context.systemPrompt,
    messages: context.messages.map(traceMessage),
    ...(context.tools?.length ? { tools: context.tools } : {}),
  };
}

function traceAttributes(config: LangfuseConfig, conversationId: JsonValue | undefined) {
  return {
    [LangfuseOtelSpanAttributes.TRACE_NAME]: REPORT_NAME,
    [LangfuseOtelSpanAttributes.TRACE_TAGS]: ["pi", ...(observationRunKind() === "scripted_test" ? ["scripted-test"] : [])],
    ...(typeof conversationId === "string" ? { [LangfuseOtelSpanAttributes.TRACE_SESSION_ID]: conversationId } : {}),
    ...(config.userId ? { [LangfuseOtelSpanAttributes.TRACE_USER_ID]: config.userId } : {}),
  };
}

function reportMetadata(input: JsonObject) {
  const userName = process.env.PYROMIND_OBSERVABILITY_USER_NAME?.trim();
  return { ...input, run_kind: observationRunKind(), ...(userName ? { user_name: userName } : {}) };
}

function startReport(input: JsonObject, role: JsonValue | undefined, startTime?: Date): LangfuseSpan {
  return startObservation(REPORT_NAME, {
    input, output: { phase_observation_types: ["Analysis", "Delivery"] },
    metadata: { ...reportMetadata(input), subagent_role: role },
  }, { asType: "agent", startTime });
}

function startPhase(input: JsonObject, role: JsonValue | undefined, phase: string, parent: SpanContext, startTime?: Date): LangfuseSpan {
  return startObservation(phase, {
    input: { ...input, role }, output: { attempt_observation: `${phase} attempt` },
    metadata: { ...reportMetadata(input), subagent_role: role, subagent_phase: phase.toLowerCase() },
  }, { asType: "span", parentSpanContext: parent, startTime });
}

function parentContext(value: JsonValue): SpanContext {
  if (!isRecord(value) || typeof value.traceId !== "string" || typeof value.spanId !== "string") {
    throw new Error("Missing Stage Report phase context");
  }
  const context = { traceId: value.traceId, spanId: value.spanId, traceFlags: TraceFlags.SAMPLED, isRemote: true };
  if (!isSpanContextValid(context)) throw new Error("Invalid Stage Report phase context");
  return context;
}

export async function startStageObservation(mode: StageMode, request: JsonObject, peer: JsonlRpcPeer): Promise<StageObservation | undefined> {
  try {
    const config = loadConfig();
    if (!config) return undefined;
    const phase = mode === "stage_delivery" ? "Delivery" : "Analysis";
    const evidence = isRecord(request.evidence) ? request.evidence : {};
    const modelKey = isRecord(request.model) ? request.model.api_key : undefined;
    const secrets = [config.publicKey, config.secretKey, ...(typeof modelKey === "string" ? [modelKey] : [])];
    const groupInput = {
      conversation_id: request.conversation_id,
      project_id: evidence.project_id,
      plan_sequence: evidence.plan_sequence,
      stage_id: evidence.stage_id,
    };
    const grouped = request.stage_observation_grouped === true;
    const remoteParent = grouped
      ? parentContext(await peer.request("stage.observation.begin", {}, AbortSignal.timeout(500)))
      : undefined;
    const runtime = createRuntime(config, () => traceAttributes(config, request.conversation_id));
    const report = remoteParent ? undefined : startReport(groupInput, request.role);
    const phaseSpan = report && startPhase(groupInput, request.role, phase, report.otelSpan.spanContext());
    const attempt = startObservation(`${phase} attempt`, {
      input: tracePayload({ role: request.role, evidence }, secrets),
      metadata: {
        ...reportMetadata(groupInput),
        subagent_role: request.role,
        job_id: evidence.job_id,
        run_id: evidence.run_id,
        run_ids: evidence.run_ids,
        subagent_phase: phase.toLowerCase(),
      },
    }, { asType: "agent", parentSpanContext: remoteParent ?? phaseSpan?.otelSpan.spanContext() });
    return new StageObservation(attempt, async () => {
      const completed = grouped
        ? peer.request("stage.observation.end", {}, AbortSignal.timeout(500))
          .catch(() => console.error("[pi-langfuse] Could not record stage completion"))
        : undefined;
      phaseSpan?.end();
      report?.end();
      await runtime.provider.shutdown();
      await completed;
    }, secrets);
  } catch {
    console.error("[pi-langfuse] Could not start stage observation");
    return undefined;
  }
}

export async function exportStageReport(request: JsonObject): Promise<void> {
  const config = loadConfig();
  if (!config || !Array.isArray(request.phases) || !request.phases.length) return;
  const groupInput = {
    conversation_id: request.conversation_id,
    project_id: request.project_id,
    plan_sequence: request.plan_sequence,
    stage_id: request.stage_id,
  };
  const root = parentContext({ traceId: request.trace_id, spanId: request.span_id });
  const phases = request.phases.map(phase => {
    if (!isRecord(phase) || (phase.name !== "Analysis" && phase.name !== "Delivery") ||
        typeof phase.start_ms !== "number" || typeof phase.end_ms !== "number" || phase.end_ms < phase.start_ms) {
      throw new Error("Invalid Stage Report phase timing");
    }
    const context = parentContext({ traceId: root.traceId, spanId: phase.span_id });
    return { name: phase.name, role: phase.role, start: phase.start_ms, end: phase.end_ms, spanId: context.spanId };
  });
  const spanIds = [root.spanId, ...phases.map(phase => phase.spanId)];
  const idGenerator = new RandomIdGenerator();
  const runtime = createRuntime(config, () => traceAttributes(config, request.conversation_id), undefined, true, {
    generateTraceId: () => root.traceId,
    generateSpanId: () => spanIds.shift() ?? idGenerator.generateSpanId(),
  });
  try {
    const report = startReport(groupInput, phases[0].role, new Date(Math.min(...phases.map(phase => phase.start))));
    for (const phase of phases) {
      startPhase(groupInput, phase.role, phase.name, report.otelSpan.spanContext(), new Date(phase.start))
        .end(new Date(phase.end));
    }
    report.end(new Date(Math.max(...phases.map(phase => phase.end))));
  } finally {
    await runtime.provider.shutdown();
  }
}

function tracePayload(value: unknown, secrets: readonly string[]): unknown {
  const clean = redact(value, secrets);
  const serialized = JSON.stringify(clean);
  if (serialized === undefined) return null;
  const marked = serialized
    .replace(/data:[^;,"]{0,100};base64,[A-Za-z0-9+/=]+/g, "[inline media]")
    .replace(/https?:\/\/[^\s"\\]+/g, url =>
      /[?&](?:signature|sig|token|access_token|x-amz-signature|x-oss-signature)=/i.test(url)
        ? `${url.split("?")[0]}?[redacted]` : url);
  const { text, meta } = truncateText(marked);
  if (!meta.truncated) return marked === serialized ? clean : JSON.parse(marked);
  const marker = "\n[truncated]\n";
  const remaining = Math.max(0, text.length - marker.length);
  const tailLength = Math.floor(remaining / 3);
  return {
    preview: tailLength ? text.slice(0, remaining - tailLength) + marker + marked.slice(-tailLength) : text,
    ...meta,
  };
}

export class StageObservation {
  private readonly open = new Set<ChildObservation>();
  private closing?: Promise<void>;

  constructor(
    private readonly root: LangfuseSpan,
    private readonly shutdown: () => Promise<void>,
    private readonly secrets: readonly string[],
  ) {}

  wrapModel(runtime: ModelRuntime): void {
    const stream = runtime.streamSimple.bind(runtime);
    runtime.streamSimple = (model, context, options) => {
      if (this.closing) return stream(model, context, options);
      const observation = observe(() => this.root.startObservation("LLM Call", {
        input: tracePayload(traceModelInput(context), this.secrets),
        model: model.id, metadata: { provider: model.provider },
      }, { asType: "generation" }));
      if (!observation) return stream(model, context, options);
      this.open.add(observation);
      try {
        const response = stream(model, context, options);
        void response.result().then(message => {
          if (!this.open.delete(observation)) return;
          const failed = message.stopReason === "error" || message.stopReason === "aborted";
          observe(() => observation.update({
            model: message.model,
            output: tracePayload({ ...traceMessage(message), stop_reason: message.stopReason,
              ...(failed && message.errorMessage ? { error: message.errorMessage } : {}),
            }, this.secrets),
            usageDetails: message.usage ? buildUsageDetails(message.usage) : undefined,
            costDetails: message.usage ? buildCostDetails(message.usage) : undefined,
            ...(failed ? { level: "ERROR", statusMessage: message.stopReason } : {}),
          }));
          observe(() => observation.end());
        }, error => this.fail(observation, "Model stream failed", error));
        return response;
      } catch (error) {
        this.fail(observation, "Model stream failed", error);
        throw error;
      }
    };
  }

  async tool(name: string, args: JsonObject, execute: () => Promise<JsonValue>): Promise<JsonValue> {
    if (this.closing) return execute();
    const observation = observe(() => this.root.startObservation(`Tool: ${name}`, {
      input: tracePayload(args, this.secrets),
      metadata: { tool_name: name },
    }, { asType: "tool" }));
    if (!observation) return execute();
    this.open.add(observation);
    try {
      const result = await execute();
      if (this.open.delete(observation)) {
        const failed = isRecord(result) && Boolean(result.error);
        observe(() => observation.update({
          output: tracePayload(result, this.secrets),
          ...(failed ? { level: "ERROR" as const, statusMessage: "Stage tool rejected the request" } : {}),
        }));
        observe(() => observation.end());
      }
      return result;
    } catch (error) {
      this.fail(observation, "Stage tool failed", error);
      throw error;
    }
  }

  finish(status: "completed" | "error" | "cancelled", result?: JsonObject): Promise<void> {
    return this.closing ??= this.close(status, result);
  }

  private fail(observation: ChildObservation, statusMessage: string, error?: unknown): void {
    if (!this.open.delete(observation)) return;
    observe(() => observation.update({
      level: "ERROR", statusMessage,
      output: tracePayload({ error: error instanceof Error ? error.message : statusMessage }, this.secrets),
    }));
    observe(() => observation.end());
  }

  private async close(status: "completed" | "error" | "cancelled", result?: JsonObject): Promise<void> {
    for (const observation of this.open) this.fail(observation, "Stage ended before observation completed");
    observe(() => this.root.update({ output: tracePayload({ ...result, status }, this.secrets), ...(status === "completed" ? {} : {
      level: status === "error" ? "ERROR" : "WARNING", statusMessage: status,
    }) }));
    observe(() => this.root.end());
    let timer: NodeJS.Timeout | undefined;
    try {
      await Promise.race([
        this.shutdown(),
        new Promise<void>(resolve => { timer = setTimeout(resolve, 3000); }),
      ]);
    } catch {
      console.error("[pi-langfuse] Could not export stage observation");
    } finally {
      clearTimeout(timer);
    }
  }
}
