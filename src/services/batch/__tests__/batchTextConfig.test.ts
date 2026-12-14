import { describe, it, beforeEach, afterEach } from "node:test";
import assert from "node:assert/strict";
import { BatchJob, BatchTaskConfigMap } from "../../../types/batch";
import {
  getDefaultTaskConfigMap,
  getDefaultOutputSnapshot,
  getDefaultTextSnapshot,
  loadBatchGlobalTextSettings,
  saveBatchGlobalTextSettings,
  resolveEffectiveConfig,
  resolveJobOwnedEffectiveConfig,
  applyGlobalDefaultsToJobs,
} from "../configSnapshotResolver";
import { computeJobConfigDiff } from "../configDiffResolver";
import { TtsExecutor } from "../executors/ttsExecutor";
import { DialogueExecutor } from "../executors/dialogueExecutor";
import { makeTestAi } from "../../ai/testing/recordingAiBackend";
import { saveGlobalRules } from "../../pronunciation/storage";

function createMemoryStorage(): Storage {
  const store = new Map<string, string>();
  return {
    get length() {
      return store.size;
    },
    clear() {
      store.clear();
    },
    getItem(key: string) {
      return store.has(key) ? store.get(key)! : null;
    },
    key(index: number) {
      return Array.from(store.keys())[index] ?? null;
    },
    removeItem(key: string) {
      store.delete(key);
    },
    setItem(key: string, value: string) {
      store.set(key, String(value));
    },
  };
}

function createTextJob(overrides: Partial<BatchTaskConfigMap> = {}, partialJob: Partial<BatchJob> = {}): BatchJob {
  return {
    id: "job-text-cfg-1",
    stage: "queued",
    queueOrder: 1,
    sourceFilePath: "D:/Scripts/sample.txt",
    sourceFileName: "sample.txt",
    sourceFileSize: 256,
    sourceFileMtime: 1000,
    fileKind: "text",
    selectedTasks: ["tts"],
    executionSequence: ["tts"],
    currentStepIndex: 0,
    configOverrides: overrides,
    hasCustomConfig: Object.keys(overrides).length > 0,
    outputSnapshot: {
      ...getDefaultOutputSnapshot(),
      saveInSourceFolder: false,
      resolvedOutputDirectory: "F:/VoxLabExports",
    },
    artifacts: { ownedArtifactPaths: [] },
    status: "waiting",
    progressPct: 0,
    stepResults: {},
    createdAt: 1000,
    ...partialJob,
  };
}

describe("Batch Text Config & Normalization/Pronunciation Wiring", () => {
  const originalWindow = (globalThis as { window?: unknown }).window;

  beforeEach(() => {
    (globalThis as { window?: unknown }).window = {
      localStorage: createMemoryStorage(),
    };
  });

  afterEach(() => {
    if (originalWindow === undefined) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      (globalThis as { window?: unknown }).window = originalWindow;
    }
  });

  it("includes default text config in getDefaultTaskConfigMap and persists explicit empty groups", () => {
    const defaults = getDefaultTaskConfigMap();
    assert.deepEqual(defaults.text?.normalizationGroups, ["whitespace", "punctuation", "unicode"]);
    assert.equal(defaults.text?.applyPronunciationRules, true);

    saveBatchGlobalTextSettings({
      normalizationGroups: [],
      applyPronunciationRules: false,
    });

    const loaded = loadBatchGlobalTextSettings();
    assert.deepEqual(loaded.normalizationGroups, []);
    assert.equal(loaded.applyPronunciationRules, false);
  });

  it("preserves and isolates custom text overrides across resolveEffectiveConfig and applyGlobalDefaultsToJobs", () => {
    const base = getDefaultTaskConfigMap();
    const job1 = createTextJob({}, { id: "job-1" });
    const job2 = createTextJob(
      { text: { normalizationGroups: ["numbers"], applyPronunciationRules: false } },
      { id: "job-2" }
    );

    const newDefaults: BatchTaskConfigMap = {
      ...base,
      text: { normalizationGroups: [], applyPronunciationRules: false },
    };

    const updated = applyGlobalDefaultsToJobs([job1, job2], ["job-1"], newDefaults);
    assert.deepEqual(updated[0].configOverrides.text?.normalizationGroups, []);
    assert.equal(updated[0].configOverrides.text?.applyPronunciationRules, false);
    assert.deepEqual(updated[1].configOverrides.text?.normalizationGroups, ["numbers"]);

    const ownedJob1 = resolveJobOwnedEffectiveConfig(updated[0]);
    assert.deepEqual(ownedJob1.tasks.text?.normalizationGroups, []);
    assert.equal(ownedJob1.tasks.text?.applyPronunciationRules, false);

    const resolved = resolveEffectiveConfig(
      { text: { normalizationGroups: ["whitespace", "unicode"], applyPronunciationRules: true } },
      { text: { normalizationGroups: ["numbers"], applyPronunciationRules: false } }
    );
    assert.deepEqual(resolved.tasks.text?.normalizationGroups, ["numbers"]);
    assert.equal(resolved.tasks.text?.applyPronunciationRules, false);
  });

  it("invalidates speech tasks when tasks.text changes, without invalidating pure transcription/translation jobs", () => {
    const speechSnapshot = resolveEffectiveConfig(getDefaultTaskConfigMap());
    const ttsJob = createTextJob({}, {
      id: "job-tts-diff",
      effectiveConfigSnapshot: speechSnapshot,
    });
    const modifiedWorking = resolveEffectiveConfig({
      ...getDefaultTaskConfigMap(),
      text: {
        normalizationGroups: [...getDefaultTextSnapshot().normalizationGroups, "numbers"],
        applyPronunciationRules: true,
      },
    });
    const ttsDiff = computeJobConfigDiff(ttsJob, modifiedWorking);
    assert.equal(ttsDiff.hasChanged, true);
    assert.equal(ttsDiff.aiConfigChanged, true);
    assert.ok(ttsDiff.changedTasks.includes("tts"));
    assert.ok(ttsDiff.changedFields.includes("tasks.text"));
    assert.equal(ttsDiff.invalidatedFromStep, "tts");
    assert.equal(ttsDiff.recommendedCta, "regenerate");

    const mediaJob = createTextJob({}, {
      id: "job-media-diff",
      fileKind: "media",
      selectedTasks: ["transcription", "translation"],
      executionSequence: ["transcription", "translation"],
      effectiveConfigSnapshot: speechSnapshot,
    });
    const mediaDiff = computeJobConfigDiff(mediaJob, modifiedWorking);
    assert.equal(mediaDiff.hasChanged, false);
    assert.equal(mediaDiff.aiConfigChanged, false);
    assert.equal(mediaDiff.recommendedCta, "retry");
  });

  it("TtsExecutor honors custom normalizationGroups (enabling numbers vs disabling all) and applyPronunciationRules=false", async () => {
    saveGlobalRules([
      {
        id: "r1",
        sourceText: "AI",
        spokenText: "A I",
        enabled: true,
        caseSensitive: true,
        scope: "global",
        createdAt: "2026-01-01T00:00:00Z",
        updatedAt: "2026-01-01T00:00:00Z",
      },
    ]);

    // Case 1: Enable numbers + disable pronunciation rules
    const jobNumbersOn = createTextJob({
      tts: { model: "omnivoice", voiceId: "omnivoice-auto", speed: 1.0, pitch: 0, volume: 100 },
      text: { normalizationGroups: ["numbers"], applyPronunciationRules: false },
    });
    const run1 = makeTestAi();
    const res1 = await TtsExecutor.execute(jobNumbersOn, {
      textContent: "The AI system grew 50%.",
      writeFile: async () => {},
      ai: run1.ai,
    });
    assert.equal(res1.status, "completed", res1.error ?? "");
    const synth1 = run1.backend.calls.find((c) => c.method === "tts.synthesize");
    assert.ok(synth1);
    assert.equal(synth1.params.text, "The AI system grew fifty percent.");
    assert.equal(synth1.params.pronunciationRules, undefined);

    // Case 2: Disable all normalizers ([]) and enable pronunciation rules
    const jobAllOff = createTextJob({
      tts: { model: "omnivoice", voiceId: "omnivoice-auto", speed: 1.0, pitch: 0, volume: 100 },
      text: { normalizationGroups: [], applyPronunciationRules: true },
    });
    const run2 = makeTestAi();
    const res2 = await TtsExecutor.execute(jobAllOff, {
      textContent: "Hello  AI — 50%.",
      writeFile: async () => {},
      ai: run2.ai,
    });
    assert.equal(res2.status, "completed", res2.error ?? "");
    const synth2 = run2.backend.calls.find((c) => c.method === "tts.synthesize");
    assert.ok(synth2);
    assert.equal(synth2.params.text, "Hello  AI — 50%.");
    assert.ok(Array.isArray(synth2.params.pronunciationRules));
    assert.equal((synth2.params.pronunciationRules as unknown[]).length, 1);
  });

  it("DialogueExecutor normalizes dialogue turns via text.normalizationGroups without breaking [Speaker]: labels and honors applyPronunciationRules=false", async () => {
    saveGlobalRules([
      {
        id: "r2",
        sourceText: "EV",
        spokenText: "E V",
        enabled: true,
        caseSensitive: true,
        scope: "global",
        createdAt: "2026-01-01T00:00:00Z",
        updatedAt: "2026-01-01T00:00:00Z",
      },
    ]);

    const voices = (id: string) =>
      id === "voice-nam"
        ? { refAudioPath: "C:/voices/nam.wav", refText: "Hello", language: "en" }
        : null;

    const dlgJob = createTextJob(
      {
        dialogue: {
          model: "omnivoice",
          defaultVoiceId: "voice-nam",
          turnPauseSec: 0.5,
          sameSpeakerPauseSec: 0.3,
          exportSrt: true,
          characterVoices: { Nam: "voice-nam" },
        },
        text: {
          normalizationGroups: ["whitespace", "punctuation", "numbers"],
          applyPronunciationRules: false,
        },
      },
      {
        selectedTasks: ["dialogue"],
        executionSequence: ["dialogue"],
      }
    );

    const writtenFiles = new Map<string, Uint8Array | string>();
    const { ai, backend } = makeTestAi({}, voices);
    const res = await DialogueExecutor.execute(dlgJob, {
      scriptContent: "[Nam]: This EV saves  50%  !",
      writeFile: async (p, c) => {
        writtenFiles.set(p, c);
      },
      ai,
    });
    assert.equal(res.status, "completed", res.error ?? "");
    const synth = backend.calls.find((c) => c.method === "tts.synthesize");
    assert.ok(synth);
    assert.equal(synth.params.text, "This EV saves fifty percent!");
    assert.equal(synth.params.pronunciationRules, undefined);

    const srtPath = res.outputArtifactPaths.find((p) => p.endsWith(".srt"));
    assert.ok(srtPath);
    const srtContent = writtenFiles.get(srtPath!) as string;
    assert.ok(srtContent.includes("[Nam]:"));
  });
});
