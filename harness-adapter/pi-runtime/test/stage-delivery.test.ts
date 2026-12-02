import assert from "node:assert/strict";
import type { ServerResponse } from "node:http";
import test from "node:test";
import { deliverStage } from "../src/stage-delivery.js";
import { fixture, frame, text } from "./fixtures/no-spin.js";

function toolBatch(response: ServerResponse, ...names: string[]) {
  response.writeHead(200, { "content-type": "text/event-stream" });
  frame(response, { role: "assistant", tool_calls: names.map((name, index) => ({
    index, id: `${name}-${index}`, type: "function",
    function: { name, arguments: JSON.stringify(name === "read_evidence"
      ? { path: "/workspace/metrics.json" }
      : { report: { schema_version: 1 } }) },
  })) });
  frame(response, {}, "tool_calls");
  response.end("data: [DONE]\n\n");
}

test("stage child reads evidence and submits with its own tool set", async t => {
  const calls: string[] = [];
  const { config, peer, requests } = await fixture(t, (body, response) => {
    assert.deepEqual(body.tools.map((v: any) => v.function.name).sort(),
      ["list_evidence", "read_evidence", "submit_report"]);
    if (calls.length === 0) return toolBatch(response, "read_evidence");
    if (calls.length === 1) return toolBatch(response, "submit_report", "read_evidence");
    return text(response, "Delivered");
  });
  peer.request = async (name) => {
    calls.push(name);
    return name === "submit_report" ? { accepted: true } : { text: "score=0.5" };
  };
  assert.deepEqual(await deliverStage({ model: config.model, role: "train_analysis", evidence: {} }, peer), { accepted: true });
  assert.deepEqual(calls, ["read_evidence", "submit_report"]);
  assert.equal(requests.length, 2);
});

for (const scenario of [
  { name: "allows a corrected report", limit: 2, accepted: true, errors: ["metrics", null] },
  { name: "stops after three identical rejections", limit: 3, accepted: false, errors: ["metrics"] },
  { name: "stops after five different rejections", limit: 5, accepted: false,
    errors: ["metrics", "summary", "metrics", "summary", "metrics"] },
]) {
  test(`stage child ${scenario.name}`, async t => {
    let submissions = 0;
    const { config, peer, requests } = await fixture(t, (_body, response) => {
      if (submissions > scenario.limit) return text(response, "Unexpected continuation");
      return toolBatch(response, "submit_report");
    });
    peer.request = async () => {
      const field = scenario.errors[submissions % scenario.errors.length];
      submissions++;
      return field === null ? { accepted: true } : { error: "invalid_report", field };
    };
    assert.deepEqual(
      await deliverStage({ model: config.model, role: "evaluation_analysis", evidence: {} }, peer),
      { accepted: scenario.accepted },
    );
    assert.equal(submissions, scenario.limit);
    assert.equal(requests.length, scenario.limit);
  });
}

test("stage child stops before another tool when the host supersedes delivery", async t => {
  const calls: string[] = [];
  const { config, peer, requests } = await fixture(t, (_body, response) => {
    if (calls.length > 0) return text(response, "Unexpected continuation");
    return toolBatch(response, "read_evidence", "submit_report");
  });
  peer.request = async name => {
    calls.push(name);
    return { error: "delivery_superseded" };
  };
  assert.deepEqual(
    await deliverStage({ model: config.model, role: "evaluation_analysis", evidence: {} }, peer),
    { accepted: false },
  );
  assert.deepEqual(calls, ["read_evidence"]);
  assert.equal(requests.length, 1);
});
