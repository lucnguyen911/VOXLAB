import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { shapeAndValidateChunkAudioQuality } from "../qualityValidator";
import { runBoundedPool } from "../../batch/batchRuntime";
import { makeTestAi } from "../../ai/testing/recordingAiBackend";
import { groupIndicesByKey } from "../../dialogue/engineGrouping";

describe("Performance upgrade guards (fused shape+QC & bounded concurrency pool)", () => {
  it("routes directly to audio.validate_quality when no internal comma/punctuation shaping is needed", async () => {
    const { ai, backend } = makeTestAi();
    const res = await shapeAndValidateChunkAudioQuality(
      {
        id: "c1",
        text: "Simple single sentence without internal punctuation.",
        status: "ready",
        audioFilePath: "C:/scratch/c1.wav",
        durationSec: 2.1,
      },
      {
        customAi: ai,
        punctuationPauses: { comma: 0.2, period: 0.6, questionExclamation: 0.5, colonSemicolon: 0.4 },
      }
    );

    assert.equal(res.review.status, "pass");
    assert.deepEqual(
      backend.methods().filter((m) => m.startsWith("audio.")),
      ["audio.validate_quality"]
    );
  });

  it("uses single audio.shape_and_validate RPC when punctuationPauses applies", async () => {
    const { ai, backend } = makeTestAi({
      validateQualityFor: () => ({
        status: "warning",
        summary: "Vấp từ",
        issues: [{ severity: "warning", code: "SUSPECTED_STUTTER", message: "Vấp từ" }],
      }),
    });

    const res = await shapeAndValidateChunkAudioQuality(
      {
        id: "c2",
        text: "First clause here, and second clause follows.",
        status: "ready",
        audioFilePath: "C:/scratch/c2.wav",
        durationSec: 2.5,
      },
      {
        customAi: ai,
        punctuationPauses: { comma: 0.25, period: 0.6, questionExclamation: 0.5, colonSemicolon: 0.4 },
      }
    );

    assert.equal(res.review.status, "warning");
    assert.equal(res.review.issues[0]?.code, "SUSPECTED_STUTTER");
    assert.deepEqual(
      backend.methods().filter((m) => m.startsWith("audio.")),
      ["audio.shape_and_validate"]
    );
  });

  it("falls back transparently to enforce_punctuation_pauses + validate_quality on UNKNOWN_METHOD", async () => {
    const { ai, backend } = makeTestAi({
      failOn: { method: "audio.shape_and_validate", code: "UNKNOWN_METHOD", message: "unknown method" },
      validateQualityFor: () => ({
        status: "error",
        summary: "Thiếu từ",
        issues: [{ severity: "error", code: "MISSING_WORD", message: "Thiếu từ" }],
      }),
    });

    const res = await shapeAndValidateChunkAudioQuality(
      {
        id: "c3",
        text: "Clause one, clause two.",
        status: "ready",
        audioFilePath: "C:/scratch/c3.wav",
        durationSec: 2.0,
      },
      {
        customAi: ai,
        punctuationPauses: { comma: 0.25, period: 0.6, questionExclamation: 0.5, colonSemicolon: 0.4 },
      }
    );

    assert.equal(res.review.status, "error");
    assert.deepEqual(
      backend.methods().filter((m) => m.startsWith("audio.")),
      ["audio.shape_and_validate", "audio.enforce_punctuation_pauses", "audio.validate_quality"]
    );
  });

  it("runBoundedPool limits concurrency, preserves index ordering, and halts on cancellation", async () => {
    const items = ["a", "b", "c", "d", "e", "f"];
    let inFlight = 0;
    let peakInFlight = 0;
    const seen: Array<{ item: string; index: number }> = [];

    const run1 = await runBoundedPool(items, 3, async (item, index) => {
      inFlight += 1;
      peakInFlight = Math.max(peakInFlight, inFlight);
      await new Promise((r) => setTimeout(r, 15));
      seen.push({ item, index });
      inFlight -= 1;
    });

    assert.equal(run1.cancelled, false);
    assert.ok(peakInFlight >= 2 && peakInFlight <= 3, `Expected peak concurrency 2..3, got ${peakInFlight}`);
    assert.equal(seen.length, 6);
    assert.deepEqual(
      seen.sort((a, b) => a.index - b.index),
      items.map((item, index) => ({ item, index }))
    );

    let cancelFlag = false;
    const processedAfterCancel: number[] = [];
    const run2 = await runBoundedPool(
      items,
      2,
      async (_item, idx) => {
        if (idx === 1) cancelFlag = true;
        processedAfterCancel.push(idx);
        await new Promise((r) => setTimeout(r, 10));
      },
      { isCancelled: () => cancelFlag }
    );
    assert.equal(run2.cancelled, true);
    assert.ok(processedAfterCancel.length < items.length);
  });

  it("LocalAiServices.synthesizeBatch batches homogeneous omnivoice items in slices of 3 and falls back when heterogeneous", async () => {
    const { ai, backend } = makeTestAi({
      durationFor: (t) => Number((0.5 + t.length * 0.05).toFixed(3)),
    });

    const res4 = await ai.synthesizeBatch([
      { model: "omnivoice", voiceId: "v1", text: "One.", outputPath: "C:/scratch/1.wav" },
      { model: "omnivoice", voiceId: "v1", text: "Two words.", outputPath: "C:/scratch/2.wav" },
      { model: "omnivoice", voiceId: "v1", text: "Three words here.", outputPath: "C:/scratch/3.wav" },
      { model: "omnivoice", voiceId: "v1", text: "Fourth item.", outputPath: "C:/scratch/4.wav" },
    ]);

    assert.equal(res4.length, 4);
    assert.equal(res4[0].outputPath, "C:/scratch/1.wav");
    assert.equal(res4[3].outputPath, "C:/scratch/4.wav");
    assert.deepEqual(
      backend.methods().filter((m) => m.startsWith("tts.")),
      ["tts.load", "tts.synthesize_batch", "tts.synthesize"]
    );

    const { ai: ai2, backend: backend2 } = makeTestAi();
    const mixed = await ai2.synthesizeBatch([
      { model: "omnivoice", voiceId: "v1", text: "Alpha.", outputPath: "C:/scratch/a.wav" },
      { model: "omnivoice", voiceId: "v2", text: "Beta.", outputPath: "C:/scratch/b.wav" },
    ]);
    assert.equal(mixed.length, 2);
    assert.deepEqual(
      backend2.methods().filter((m) => m.startsWith("tts.")),
      ["tts.load", "tts.synthesize", "tts.synthesize"]
    );
  });

  it("groupIndicesByKey groups alternating engines consecutively while preserving within-group order", () => {
    const engines = ["A", "B", "A", "B", "C", "A"];
    assert.deepEqual(
      groupIndicesByKey(engines, (e) => e),
      [0, 2, 5, 1, 3, 4]
    );
  });
});
