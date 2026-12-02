import { createHash, randomUUID } from "node:crypto";
import { linkSync, mkdirSync, readFileSync, unlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import type { Context, Message } from "@earendil-works/pi-ai";
import type { ModelRuntime } from "@earendil-works/pi-coding-agent";
import { LangfuseOtelSpanAttributes, startObservation } from "@langfuse/tracing";
import type { LangfuseGeneration, LangfuseSpan, LangfuseTool } from "@langfuse/tracing";
import { isSpanContextValid, TraceFlags, type SpanContext } from "@opentelemetry/api";
import { isRecord, type JsonObject, type JsonValue } from "../protocol.js";
import { buildCostDetails, buildUsageDetails, createRuntime, loadConfig, truncateText } from "./langfuse-plugin.js";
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

function readAnchor(path: string): SpanContext {
  const saved: SpanContext = JSON.parse(readFileSync(path, "utf8"));
  if (!isSpanContextValid(saved)) throw new Error("Invalid stage report span context");
  return { ...saved, traceFlags: TraceFlags.SAMPLED, isRemote: true };
}

function reportAnchor(path: string | undefined, start: () => LangfuseSpan): SpanContext {
  if (path) {
    try {
      return readAnchor(path);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    }
  }
  const span = start();
  const context = span.otelSpan.spanContext();
  if (path) {
    // The first runner publishes the complete context. Other runners reuse it
    // without exporting another observation with the same name and parent.
    const candidate = `${path}.${randomUUID()}.tmp`;
    writeFileSync(candidate, JSON.stringify(context), { mode: 0o600, flag: "wx" });
    try {
      linkSync(candidate, path);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
      return readAnchor(path);
    } finally {
      unlinkSync(candidate);
    }
  }
  span.end();
  return context;
}

export function startStageObservation(mode: StageMode, request: JsonObject): StageObservation | undefined {
  try {
    const config = loadConfig();
    if (!config) return undefined;
    const phase = mode === "stage_delivery" ? "Delivery" : "Analysis";
    const runKind = observationRunKind();
    const userName = process.env.PYROMIND_OBSERVABILITY_USER_NAME?.trim();
    const runtime = createRuntime(config, () => ({
      [LangfuseOtelSpanAttributes.TRACE_NAME]: REPORT_NAME,
      [LangfuseOtelSpanAttributes.TRACE_TAGS]: ["pi", ...(runKind === "scripted_test" ? ["scripted-test"] : [])],
      ...(typeof request.conversation_id === "string" ? {
        [LangfuseOtelSpanAttributes.TRACE_SESSION_ID]: request.conversation_id,
      } : {}),
      ...(config.userId ? { [LangfuseOtelSpanAttributes.TRACE_USER_ID]: config.userId } : {}),
    }));
    const evidence = isRecord(request.evidence) ? request.evidence : {};
    const modelKey = isRecord(request.model) ? request.model.api_key : undefined;
    const secrets = [config.publicKey, config.secretKey, ...(typeof modelKey === "string" ? [modelKey] : [])];
    const metadata = {
      conversation_id: request.conversation_id,
      project_id: evidence.project_id,
      plan_sequence: evidence.plan_sequence,
      stage_id: evidence.stage_id,
      subagent_role: request.role,
      run_kind: runKind,
      ...(userName ? { user_name: userName } : {}),
    };
    const directory = request.stage_observation_directory;
    let group: string | undefined;
    if (typeof directory === "string" && typeof evidence.project_id === "string" &&
        typeof evidence.stage_id === "string" && Number.isSafeInteger(evidence.plan_sequence)) {
      mkdirSync(directory, { recursive: true, mode: 0o700 });
      const identity = createHash("sha256").update(JSON.stringify([
        config.baseUrl, config.publicKey, config.environment, runKind,
        metadata.conversation_id, metadata.project_id, metadata.plan_sequence, metadata.stage_id,
      ])).digest("hex");
      group = join(directory, identity);
    }
    const groupInput = {
      project_id: evidence.project_id,
      conversation_id: request.conversation_id,
      plan_sequence: evidence.plan_sequence,
      stage_id: evidence.stage_id,
    };
    const report = reportAnchor(group && `${group}.root.json`, () =>
      startObservation(REPORT_NAME, {
        input: groupInput, output: { phase_observation_types: ["Analysis", "Delivery"] }, metadata,
      }, { asType: "agent" }));
    const phaseContext = reportAnchor(group && `${group}.${phase}.json`, () =>
      startObservation(phase, {
        input: { ...groupInput, role: request.role },
        output: { attempt_observation: `${phase} attempt` },
        metadata: { ...metadata, subagent_phase: phase.toLowerCase() },
      }, { asType: "span", parentSpanContext: report }));
    const attempt = startObservation(`${phase} attempt`, {
      input: tracePayload({ role: request.role, evidence }, secrets),
      metadata: {
        ...metadata,
        job_id: evidence.job_id,
        run_id: evidence.run_id,
        run_ids: evidence.run_ids,
        subagent_phase: phase.toLowerCase(),
      },
    }, { asType: "agent", parentSpanContext: phaseContext });
    return new StageObservation(attempt, () => runtime.provider.shutdown(), secrets);
  } catch {
    console.error("[pi-langfuse] Could not start stage observation");
    return undefined;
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
