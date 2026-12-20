/**
 * LocalAiServices — the single dependency Batch/TTS/Dialogue/Dubbing use for local inference.
 * Engine-agnostic: callers pass a VoxLab model id; the TtsEngineAdapter registry decides the runtime.
 *
 * Model lifecycle: one TTS model resident at a time (Rust unloads other runtimes on `tts.load`).
 */
import { AiBackend, AiError, AiRuntime, newRequestId } from "./types";
import { PunctuationPauses } from "../../types/ui";
import {
  DevicePreference,
  TtsEngineCapabilities,
  checkEngineSupport,
  resolveLocalEngine,
} from "./ttsEngines";
import { getEngineAdvancedSettings } from "./ttsAdvancedSettings";
import { normalizeWhisperModelId, toWhisperFolderId } from "./aiRuntimeSettings";
import {
  getEffectiveRules,
  PronunciationMappingEntry,
  PronunciationRule,
} from "../pronunciation";

export interface AiFs {
  readText(path: string): Promise<string>;
  writeText(path: string, content: string): Promise<void>;
  listDir(path: string): Promise<string[]>;
  removeFile(path: string): Promise<void>;
  scratchDir(name: string): Promise<string>;
}

export interface AiRuntimeSettings {
  modelsDir: string;
  device: DevicePreference;
  /** Folder name of the faster-whisper model in modelsDir. Dev baseline: "faster-whisper-small". */
  asrModelId: string;
}

export interface VoiceReference {
  refAudioPath: string;
  refText?: string;
  language?: string;
  engine?: string;
}

/** Returns the clone reference for a voice id, or null for an engine's built-in/default voice. */
export type VoiceReferenceResolver = (voiceId: string) => VoiceReference | null;

export interface SynthesizeRequest {
  model: string;
  voiceId: string;
  text: string;
  outputPath: string;
  language?: string;
  speed?: number;
  sampleRate?: number;
  advancedSettings?: Record<string, unknown>;
  pronunciationRules?: PronunciationRule[];
  punctuationPauses?: PunctuationPauses;
  projectId?: string;
  onProgress?: (pct: number, stage: string) => void;
}

export interface SynthesizeResult {
  outputPath: string;
  durationSec: number;
  sampleRate: number;
  engine: string;
  sourceText?: string;
  spokenText?: string;
  pronunciationMapping?: PronunciationMappingEntry[];
  leadingSilenceMs?: number;
  trailingSilenceMs?: number;
  majorPunctuationSplit?: boolean;
}

export interface EnforcePunctuationPausesResult {
  shaped: boolean;
  audioPath: string;
  durationSec: number;
  sampleRate: number;
  leadingSilenceMs?: number;
  trailingSilenceMs?: number;
  editsCount?: number;
  reason?: string;
}

export interface ShapeAndValidateResult extends EnforcePunctuationPausesResult {
  quality: AudioQualityValidationResult;
}

export interface AsrSegment {
  id: number;
  startSec: number;
  endSec: number;
  text: string;
  words?: { startSec: number; endSec: number; word: string; probability: number }[];
}

export interface TranscribeResult {
  language: string;
  languageProbability: number;
  durationSec: number;
  segments: AsrSegment[];
}

export interface AssembleInput {
  path: string;
  gapAfterMs?: number;
  targetPauseMs?: number;
  startSec?: number;
}

export interface AssembleSegmentInfo {
  index: number;
  startSec: number;
  endSec: number;
  durationSec: number;
  leadingTrimSec?: number;
  compactedCuts?: { startSec: number; endSec: number; removedSec: number }[];
}

export interface AssembleResult {
  outputPath: string;
  format: "wav" | "mp3";
  sampleRate: number;
  durationSec: number;
  peakAmplitude: number;
  segments: AssembleSegmentInfo[];
}

export interface AudioQualityValidationResult {
  status: "pass" | "warning" | "error" | "unverified";
  issues: {
    severity: "error" | "warning" | "unverified";
    code: string;
    message: string;
    timeRange?: [number, number];
    words?: [string, string];
    wpm?: number;
  }[];
  metrics?: {
    wpm?: number;
    rawWpm?: number;
    paceVariance?: number;
    detectedWordsCount?: number;
    sourceWordsCount?: number;
  };
  words?: { word: string; startSec: number; endSec: number; probability?: number }[];
  summary: string;
  durationSec: number;
  sampleRate: number;
  checkedAt: number;
  audioPath: string;
  asrModelId?: string;
}

export interface MasterSubtitleCue {
  index: number;
  startSec: number;
  endSec: number;
  text: string;
}

export interface MasterSubtitleResult {
  srt: string;
  cues: MasterSubtitleCue[];
  totalCues: number;
  durationSec?: number;
  language?: string;
  asrModelId?: string;
  validationReport?: Record<string, unknown>;
}

const VI_DIACRITICS = /[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]/i;

/** Minimal guard so an English-only engine is never fed Vietnamese text silently. */
export function detectTextLanguage(text: string): string | undefined {
  return VI_DIACRITICS.test(text) ? "vi" : undefined;
}

function joinPath(dir: string, name: string): string {
  const sep = dir.includes("\\") ? "\\" : "/";
  return dir.endsWith(sep) ? dir + name : dir + sep + name;
}

export class LocalAiServices {
  static readonly autoRefTranscriptCache = new Map<string, string>();
  private loadedTts: { runtime: AiRuntime; key: string } | null = null;
  private loadedAsrKey: string | null = null;
  private active: { runtime: AiRuntime; requestId: string } | null = null;
  private pauseShapeQueue: Promise<unknown> = Promise.resolve();

  constructor(
    private readonly backend: AiBackend,
    readonly fs: AiFs,
    private readonly settings: () => AiRuntimeSettings,
    private readonly resolveVoice: VoiceReferenceResolver = () => null
  ) {}

  /** Throws AiError("UNSUPPORTED") with a user-facing reason — never falls back to another engine. */
  resolveEngine(
    model: string,
    voiceId: string | undefined,
    text: string,
    language?: string,
    speed?: number,
    advancedSettings?: Record<string, unknown>
  ): {
    caps: TtsEngineCapabilities;
    ref: VoiceReference | null;
    language?: string;
  } {
    const resolvedRef = this.resolveVoice(voiceId || "");
    if (typeof voiceId === "string" && voiceId.startsWith("clone_") && !resolvedRef?.refAudioPath) {
      throw new AiError(
        "INPUT_NOT_FOUND",
        "Không tìm thấy tệp âm thanh mẫu của giọng nhân bản đã chọn. Vui lòng chọn lại giọng nhân bản hợp lệ."
      );
    }
    const isKokoroVoiceId =
      typeof voiceId === "string" &&
      (voiceId.startsWith("kokoro_") || /^[ab][fm]_[a-z0-9_]+$/i.test(voiceId));
    const voiceBoundEngine = isKokoroVoiceId ? "kokoro_82m" : resolvedRef?.engine;
    const caps =
      resolveLocalEngine(model) ||
      (voiceBoundEngine ? resolveLocalEngine(voiceBoundEngine) : null);
    if (!caps) {
      throw new AiError("UNSUPPORTED", `Model "${model}" không phải engine local (Kokoro-82M / OmniVoice / Chatterbox Turbo / Qwen TTS).`);
    }
    const advanced = advancedSettings || getEngineAdvancedSettings(caps.engine);
    const xVectorOnly = Boolean(advanced?.x_vector_only_mode ?? advanced?.xVectorOnlyMode);
    const ref = caps.supportsVoiceClone ? resolvedRef : null;
    const isCloneVoiceId = typeof voiceId === "string" && voiceId.startsWith("clone_");
    const lang = language || detectTextLanguage(text) || (isCloneVoiceId ? undefined : ref?.language);
    const check = checkEngineSupport(caps, {
      language: lang,
      hasReferenceAudio: Boolean(ref?.refAudioPath),
      hasReferenceText: Boolean(ref?.refText?.trim()),
      speed,
      device: this.settings().device,
      xVectorOnlyMode: xVectorOnly,
      canAutoTranscribe: true,
    });
    if (!check.ok) throw new AiError("UNSUPPORTED", check.reason || "Engine không hỗ trợ yêu cầu này.");
    return { caps, ref, language: lang };
  }

  private async call<T>(runtime: AiRuntime, method: string, params: Record<string, unknown>,
                        onProgress?: (pct: number, stage: string) => void): Promise<T> {
    const requestId = newRequestId(method.replace(/\W/g, ""));
    this.active = { runtime, requestId };
    try {
      const maxBusyRetries = 30;
      for (let busyAttempt = 0; ; busyAttempt++) {
        try {
          return await this.backend.request<T>(runtime, method, params, {
            requestId,
            onProgress: onProgress ? (p) => onProgress(p.pct, p.stage) : undefined,
          });
        } catch (err) {
          const aiErr = AiError.from(err);
          if (aiErr.code === "BUSY" && busyAttempt < maxBusyRetries) {
            await new Promise((r) => setTimeout(r, Math.min(800, 150 * (busyAttempt + 1))));
            continue;
          }
          throw aiErr;
        }
      }
    } finally {
      if (this.active?.requestId === requestId) this.active = null;
    }
  }

  private async ensureTtsLoaded(caps: TtsEngineCapabilities, onProgress?: (pct: number, stage: string) => void) {
    const s = this.settings();
    const modelDir = joinPath(s.modelsDir, caps.modelId);
    const key = `${caps.engine}|${modelDir}|${s.device}`;
    if (this.loadedTts?.runtime === caps.runtime && this.loadedTts.key === key) return;

    // Model switch lifecycle: unload previous model from VRAM before loading the next one
    if (this.loadedTts) {
      const prev = this.loadedTts;
      this.loadedTts = null;
      try {
        await this.call(prev.runtime, "tts.unload", {}, onProgress);
      } catch {
        // ignore unload error
      }
    }

    // When switching to heavy external TTS runtimes (Qwen/Chatterbox), release Whisper ASR VRAM while keeping CTC hot
    if (caps.runtime !== "core" && this.loadedAsrKey) {
      this.loadedAsrKey = null;
      try {
        await this.call("core", "asr.unload", {}, onProgress);
      } catch {
        // ignore unload error
      }
    }

    await this.call(caps.runtime, "tts.load", { engine: caps.engine, modelDir, device: s.device }, onProgress);
    this.loadedTts = { runtime: caps.runtime, key };
  }

  private async _buildSynthesizeParams(
    req: SynthesizeRequest
  ): Promise<{ caps: TtsEngineCapabilities; params: Record<string, unknown> }> {
    const { caps, ref, language } = this.resolveEngine(
      req.model,
      req.voiceId,
      req.text,
      req.language,
      req.speed,
      req.advancedSettings
    );
    const params: Record<string, unknown> = {
      engine: caps.engine,
      text: req.text,
      outputPath: req.outputPath,
    };
    if (language) params.language = language;
    if (req.voiceId) params.voiceId = req.voiceId;
    if (caps.supportsVoiceClone && ref?.refAudioPath) params.refAudioPath = ref.refAudioPath;
    if (caps.supportsVoiceClone && ref?.refText) params.refText = ref.refText;
    if (req.speed !== undefined && caps.supportsSpeed) params.speed = req.speed;
    if (req.sampleRate !== undefined) params.sampleRate = req.sampleRate;

    const advanced = req.advancedSettings || getEngineAdvancedSettings(caps.engine);
    const effectiveAdvanced: Record<string, unknown> = advanced ? { ...advanced } : {};

    // Auto-transcribe reference audio via `core` (Faster-Whisper) when Qwen ICL mode lacks refText,
    // because the isolated `qwen` runtime does not bundle `faster-whisper`.
    const isQwenIclWithoutTranscript =
      caps.engine === "qwen" &&
      Boolean(params.refAudioPath) &&
      !String(params.refText || "").trim() &&
      !Boolean(effectiveAdvanced.x_vector_only_mode ?? effectiveAdvanced.xVectorOnlyMode);

    if (isQwenIclWithoutTranscript) {
      const refPathKey = String(params.refAudioPath);
      const cachedTranscript = LocalAiServices.autoRefTranscriptCache.get(refPathKey);
      if (cachedTranscript) {
        params.refText = cachedTranscript;
      } else {
        try {
          const tr = await this.transcribe(
            refPathKey,
            ref?.language || "auto",
            false,
            req.onProgress
          );
          // Release ASR VRAM on `core` before loading Qwen3-TTS 1.7B on `qwen`
          try {
            await this.call("core", "asr.unload", {});
            this.loadedAsrKey = null;
          } catch {
            // ignore unload error
          }
          const cleaned = (tr?.segments || [])
            .map((s) => (s.text || "").trim())
            .filter(Boolean)
            .join(" ")
            .trim();
          if (cleaned) {
            params.refText = cleaned;
            LocalAiServices.autoRefTranscriptCache.set(refPathKey, cleaned);
            if (req.voiceId && req.voiceId.startsWith("clone_")) {
              void import("./cloneVoiceRegistry")
                .then(({ updateCloneVoiceMetadata }) =>
                  updateCloneVoiceMetadata(req.voiceId!, { refText: cleaned })
                )
                .catch(() => {});
            }
          } else {
            effectiveAdvanced.x_vector_only_mode = true;
          }
        } catch {
          // If Faster-Whisper model is not installed locally, degrade gracefully to Qwen speaker x-vector mode
          effectiveAdvanced.x_vector_only_mode = true;
        }
      }
    }

    if (Object.keys(effectiveAdvanced).length > 0) {
      params.advancedSettings = effectiveAdvanced;
    }

    const effRules = req.pronunciationRules ?? getEffectiveRules(req.projectId);
    if (effRules && effRules.length > 0) {
      params.pronunciationRules = effRules;
    }
    if (req.punctuationPauses) {
      params.punctuationPauses = req.punctuationPauses;
    }
    return { caps, params };
  }

  async synthesize(req: SynthesizeRequest): Promise<SynthesizeResult> {
    const { caps, params } = await this._buildSynthesizeParams(req);

    for (let attempt = 0; attempt < 2; attempt++) {
      await this.ensureTtsLoaded(caps, req.onProgress);
      try {
        const r = await this.call<SynthesizeResult>(
          caps.runtime, "tts.synthesize", params, req.onProgress);
        return r;
      } catch (e) {
        const err = AiError.from(e);
        // Sidecar restarted (crash/hard cancel) or another runtime took the GPU: reload once.
        if (attempt === 0 && err.code === "MODEL_NOT_LOADED") {
          this.loadedTts = null;
          continue;
        }
        if (err.code === "SIDECAR_CRASHED" || err.code === "CANCELLED") this.loadedTts = null;
        throw err;
      }
    }
    throw new AiError("INTERNAL", "unreachable");
  }

  async synthesizeBatch(
    reqs: SynthesizeRequest[],
    onProgress?: (pct: number, stage: string) => void
  ): Promise<SynthesizeResult[]> {
    if (reqs.length === 0) return [];
    if (reqs.length === 1) return [await this.synthesize(reqs[0])];

    const built: Array<{ caps: TtsEngineCapabilities; params: Record<string, unknown> }> = [];
    for (const req of reqs) {
      built.push(await this._buildSynthesizeParams(req));
    }

    const first = built[0];
    const firstAdvKey = JSON.stringify(first.params.advancedSettings ?? null);
    const eligible =
      (first.caps.engine === "omnivoice" || first.caps.engine === "qwen") &&
      built.every(
        (b) =>
          b.caps.engine === first.caps.engine &&
          b.caps.runtime === first.caps.runtime &&
          b.params.voiceId === first.params.voiceId &&
          b.params.language === first.params.language &&
          b.params.sampleRate === first.params.sampleRate &&
          b.params.refAudioPath === first.params.refAudioPath &&
          b.params.refText === first.params.refText &&
          JSON.stringify(b.params.advancedSettings ?? null) === firstAdvKey
      );

    if (!eligible) {
      const seq: SynthesizeResult[] = [];
      for (const req of reqs) {
        seq.push(await this.synthesize(req));
      }
      return seq;
    }

    const BATCH_SIZE = 3;
    const allResults: SynthesizeResult[] = [];
    for (let offset = 0; offset < built.length; offset += BATCH_SIZE) {
      const slice = built.slice(offset, offset + BATCH_SIZE);
      if (slice.length === 1) {
        allResults.push(await this.synthesize(reqs[offset]));
        continue;
      }

      const head = slice[0].params;
      const caps = slice[0].caps;
      const batchParams: Record<string, unknown> = {
        engine: head.engine,
      };
      for (const k of [
        "language",
        "voiceId",
        "refAudioPath",
        "refText",
        "speed",
        "sampleRate",
        "advancedSettings",
        "pronunciationRules",
        "punctuationPauses",
      ] as const) {
        if (head[k] !== undefined) batchParams[k] = head[k];
      }
      batchParams.items = slice.map((s) => ({
        text: s.params.text,
        outputPath: s.params.outputPath,
        ...(s.params.speed !== undefined ? { speed: s.params.speed } : {}),
        ...(s.params.pronunciationRules ? { pronunciationRules: s.params.pronunciationRules } : {}),
      }));

      let handled = false;
      for (let attempt = 0; attempt < 2; attempt++) {
        await this.ensureTtsLoaded(caps, onProgress);
        try {
          const resp = await this.call<{ results?: SynthesizeResult[] }>(
            caps.runtime,
            "tts.synthesize_batch",
            batchParams,
            onProgress
          );
          if (Array.isArray(resp?.results) && resp.results.length === slice.length) {
            allResults.push(...resp.results);
            handled = true;
          }
          break;
        } catch (e) {
          const err = AiError.from(e);
          if (attempt === 0 && err.code === "MODEL_NOT_LOADED") {
            this.loadedTts = null;
            continue;
          }
          if (err.code === "SIDECAR_CRASHED" || err.code === "CANCELLED") this.loadedTts = null;
          if (err.code === "UNKNOWN_METHOD") {
            break;
          }
          throw err;
        }
      }

      if (!handled) {
        for (let k = 0; k < slice.length; k++) {
          allResults.push(await this.synthesize(reqs[offset + k]));
        }
      }
    }

    return allResults;
  }

  private async releaseExternalTtsIfNeeded(onProgress?: (pct: number, stage: string) => void) {
    if (this.loadedTts && this.loadedTts.runtime !== "core") {
      const prev = this.loadedTts;
      this.loadedTts = null;
      try {
        await this.call(prev.runtime, "tts.unload", {}, onProgress);
      } catch {
        // ignore unload error
      }
    }
  }

  async transcribe(audioPath: string, language: string | "auto", wordTimestamps: boolean,
                   onProgress?: (pct: number, stage: string) => void,
                   asrModelId?: string): Promise<TranscribeResult> {
    await this.releaseExternalTtsIfNeeded(onProgress);
    const s = this.settings();
    const rawModel = asrModelId || s.asrModelId || "large-v3-turbo";
    const canonicalModelId = normalizeWhisperModelId(rawModel);
    const folderName = toWhisperFolderId(rawModel);
    const modelDir = joinPath(s.modelsDir, folderName);
    const key = `${modelDir}|${s.device}`;
    for (let attempt = 0; attempt < 2; attempt++) {
      if (this.loadedAsrKey !== key) {
        await this.call(
          "core",
          "asr.load",
          {
            modelDir,
            modelsDir: s.modelsDir,
            modelId: canonicalModelId,
            device: s.device,
          },
          onProgress
        );
        this.loadedAsrKey = key;
      }
      try {
        return await this.call<TranscribeResult>("core", "asr.transcribe",
          { audioPath, language: language || "auto", wordTimestamps }, onProgress);
      } catch (e) {
        const err = AiError.from(e);
        if (attempt === 0 && err.code === "MODEL_NOT_LOADED") {
          this.loadedAsrKey = null;
          continue;
        }
        if (err.code === "SIDECAR_CRASHED" || err.code === "CANCELLED") this.loadedAsrKey = null;
        throw err;
      }
    }
    throw new AiError("INTERNAL", "unreachable");
  }

  async assemble(params: {
    inputs: AssembleInput[];
    outputPath: string;
    format: "wav" | "mp3";
    mode?: "sequential" | "timeline";
    totalDurationSec?: number;
    sampleRate?: number;
    punctuationPauses?: PunctuationPauses;
  }, onProgress?: (pct: number, stage: string) => void): Promise<AssembleResult> {
    return this.call<AssembleResult>("core", "audio.assemble", {
      sampleRate: 44100,
      ...params,
    }, onProgress);
  }

  async enforcePunctuationPauses(
    params: {
      audioPath: string;
      text: string;
      punctuationPauses: PunctuationPauses;
      language?: string;
      speed?: number;
      majorAlreadySplit?: boolean;
      asrModelId?: string;
    },
    onProgress?: (pct: number, stage: string) => void
  ): Promise<EnforcePunctuationPausesResult> {
    const run = async (): Promise<EnforcePunctuationPausesResult> => {
      const s = this.settings();
      const effectiveModel = normalizeWhisperModelId(
        params.asrModelId || s.asrModelId || "large-v3-turbo"
      );
      return this.call<EnforcePunctuationPausesResult>(
        "core",
        "audio.enforce_punctuation_pauses",
        {
          audioPath: params.audioPath,
          text: params.text,
          punctuationPauses: params.punctuationPauses,
          language: params.language || "auto",
          speed: typeof params.speed === "number" ? params.speed : 1.0,
          majorAlreadySplit: Boolean(params.majorAlreadySplit),
          modelsDir: s.modelsDir,
          modelId: effectiveModel,
          asrModelId: effectiveModel,
        },
        onProgress
      );
    };
    const next = this.pauseShapeQueue.then(run, run);
    this.pauseShapeQueue = next.then(
      () => undefined,
      () => undefined
    );
    return next;
  }

  async shapeAndValidateAudio(
    params: {
      audioPath: string;
      text: string;
      punctuationPauses?: PunctuationPauses;
      language?: string;
      speed?: number;
      majorAlreadySplit?: boolean;
      asrModelId?: string;
      pronunciationRules?: PronunciationRule[];
      pronunciationMapping?: PronunciationMappingEntry[];
      projectId?: string;
    },
    onProgress?: (pct: number, stage: string) => void
  ): Promise<ShapeAndValidateResult> {
    const run = async (): Promise<ShapeAndValidateResult> => {
      const s = this.settings();
      const effectiveModel = normalizeWhisperModelId(
        params.asrModelId || s.asrModelId || "large-v3-turbo"
      );
      const effRules = params.pronunciationRules ?? getEffectiveRules(params.projectId);
      return this.call<ShapeAndValidateResult>(
        "core",
        "audio.shape_and_validate",
        {
          audioPath: params.audioPath,
          text: params.text,
          ...(params.punctuationPauses ? { punctuationPauses: params.punctuationPauses } : {}),
          language: params.language || "auto",
          speed: typeof params.speed === "number" ? params.speed : 1.0,
          majorAlreadySplit: Boolean(params.majorAlreadySplit),
          modelsDir: s.modelsDir,
          modelId: effectiveModel,
          asrModelId: effectiveModel,
          pronunciationRules: effRules,
          ...(params.pronunciationMapping ? { pronunciationMapping: params.pronunciationMapping } : {}),
        },
        onProgress
      );
    };
    const next = this.pauseShapeQueue.then(run, run);
    this.pauseShapeQueue = next.then(
      () => undefined,
      () => undefined
    );
    return next;
  }

  async validateAudioQuality(
    audioPath: string,
    text: string,
    language?: string,
    speed?: number,
    asrModelId?: string,
    onProgress?: (pct: number, stage: string) => void,
    pronunciationRules?: PronunciationRule[],
    pronunciationMapping?: PronunciationMappingEntry[],
    projectId?: string
  ): Promise<AudioQualityValidationResult> {
    const s = this.settings();
    const effectiveModel = normalizeWhisperModelId(
      asrModelId || s.asrModelId || "large-v3-turbo"
    );
    const effRules = pronunciationRules ?? getEffectiveRules(projectId);
    return this.call<AudioQualityValidationResult>(
      "core",
      "audio.validate_quality",
      {
        audioPath,
        text,
        language: language || "auto",
        speed: typeof speed === "number" ? speed : 1.0,
        modelsDir: s.modelsDir,
        modelId: effectiveModel,
        asrModelId: effectiveModel,
        pronunciationRules: effRules,
        ...(pronunciationMapping ? { pronunciationMapping } : {}),
      },
      onProgress
    );
  }

  async probeAudio(audioPath: string): Promise<{
    durationSec: number;
    sampleRate: number;
    channels: number;
    format: string;
    hasAudioTrack?: boolean;
    resolution?: string;
  }> {
    return this.call("core", "audio.probe", { path: audioPath });
  }

  async generateMasterSubtitles(
    params: {
      audioPath: string;
      scriptText?: string;
      language?: string;
      aspectRatio?: "16:9" | "9:16" | "1:1";
      maxLines?: 1 | 2;
      asrModelId?: string;
      chunkCount?: number;
      speechSpeed?: number;
    },
    onProgress?: (pct: number, stage: string) => void
  ): Promise<MasterSubtitleResult> {
    const s = this.settings();
    if (!params.scriptText?.trim()) {
      await this.releaseExternalTtsIfNeeded(onProgress);
    }
    const effectiveModel = normalizeWhisperModelId(
      params.asrModelId || s.asrModelId || "large-v3-turbo"
    );
    return this.call<MasterSubtitleResult>(
      "core",
      "subtitle.generate_srt",
      {
        audioPath: params.audioPath,
        scriptText: params.scriptText,
        language: params.language || "auto",
        aspectRatio: params.aspectRatio || "16:9",
        maxLines: params.maxLines ?? 2,
        modelsDir: s.modelsDir,
        modelId: effectiveModel,
        asrModelId: effectiveModel,
        chunkCount: params.chunkCount ?? 0,
        speechSpeed: typeof params.speechSpeed === "number" ? params.speechSpeed : 1.0,
      },
      onProgress
    );
  }

  async optimizeSubtitlesV2(params: {
    segments: AsrSegment[];
    aspectRatio?: "16:9" | "9:16" | "1:1";
    maxLines?: 1 | 2;
    audioPath?: string;
    scriptText?: string;
    language?: string;
    chunkCount?: number;
  }): Promise<MasterSubtitleResult> {
    const s = this.settings();
    return this.call<MasterSubtitleResult>("core", "subtitle.optimize", {
      segments: params.segments,
      aspectRatio: params.aspectRatio || "16:9",
      maxLines: params.maxLines ?? 2,
      audioPath: params.audioPath,
      scriptText: params.scriptText,
      language: params.language || "en",
      chunkCount: params.chunkCount ?? 0,
      modelsDir: s.modelsDir,
    });
  }

  async alignSubtitleCues(params: {
    cues: Array<{ index: number; startSec: number; endSec: number; text: string }>;
    audioPath: string;
    minDbThreshold?: number;
    alignEnds?: boolean;
  }): Promise<{
    srt: string;
    cues: Array<{ index: number; startSec: number; endSec: number; text: string }>;
    totalCues: number;
  }> {
    return this.call("core", "subtitle.align_cues", {
      cues: params.cues,
      audioPath: params.audioPath,
      minDbThreshold: params.minDbThreshold ?? -28.0,
      alignEnds: params.alignEnds ?? true,
    });
  }

  /** Soft cancel first; if the engine is inside one blocking call, hard-cancel (kill) after graceMs. */
  async cancelActive(graceMs = 1500): Promise<void> {
    const a = this.active;
    if (!a) return;
    await this.backend.cancel(a.runtime, a.requestId, false).catch(() => false);
    await new Promise((r) => setTimeout(r, graceMs));
    if (this.active?.requestId === a.requestId) {
      await this.backend.cancel(a.runtime, a.requestId, true).catch(() => false);
      if (a.runtime === this.loadedTts?.runtime) this.loadedTts = null;
      if (a.runtime === "core") this.loadedAsrKey = null;
    }
  }

  async scratchPath(scope: string, fileName: string): Promise<string> {
    return joinPath(await this.fs.scratchDir(scope), fileName);
  }
}
