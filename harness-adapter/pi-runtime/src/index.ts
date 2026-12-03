import { PiAgentRuntime } from "./agent-runtime.js";
import { deliverStage } from "./stage-delivery.js";
import { analyzeStage } from "./stage-analysis.js";
import { JsonlRpcPeer } from "./rpc-peer.js";
import { exportStageReport, startStageObservation, type StageObservation } from "./observability/stage-observation.js";
import type { JsonObject } from "./protocol.js";

const peer = new JsonlRpcPeer(process.stdin, process.stdout);
const runtime = new PiAgentRuntime(peer);
let stageStarted = false;
let observation: StageObservation | undefined;
peer.listen(async (method, params) => {
  if (stageStarted) {
    if (method === "close") {
      await observation?.finish("cancelled");
      return {};
    }
    throw new Error("Stage analysis runner accepts only one request");
  }
  if (method === "start" && params.mode === "stage_report_observations") {
    stageStarted = true;
    await exportStageReport(params);
    return {};
  }
  if (method === "start" && (params.mode === "stage_analysis" || params.mode === "stage_delivery")) {
    stageStarted = true;
    observation = await startStageObservation(params.mode, params, peer);
    let status: "completed" | "error" = "error";
    let result: JsonObject | undefined;
    try {
      result = params.mode === "stage_delivery"
        ? await deliverStage(params, peer, observation) : await analyzeStage(params, observation);
      if (result.accepted !== false) status = "completed";
      return result;
    } catch (error) {
      result = { error: error instanceof Error ? error.message : "Stage runner failed" };
      throw error;
    } finally {
      await observation?.finish(status, result);
    }
  }
  return runtime.handle(method, params);
}).catch((error: unknown) => {
  process.stderr.write(`${error instanceof Error ? error.message : "Pi runner failed"}\n`);
  process.exitCode = 1;
});
