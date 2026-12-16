/**
 * Dialogue Step Executor (TASK-07 / AC-03, AC-04, AC-19)
 *
 * Implements multi-character Dialogue step execution:
 * 1. Parses dialogue script via dialogue/parser.ts.
 * 2. Applies 3-Tier Precedence for character voice assignments:
 *    Character Custom Voice > Dialogue Default Voice > Fallback Voice.
 * 3. Synthesizes individual character segment audio with chunk-level cancellation.
 * 4. Assembles master audio buffer via dialogue/masterAssembly.ts.
 * 5. Exports synchronized speaker-labeled subtitles (.srt / .vtt) via dialogue/srtExporter.ts.
 * 6. Resolves output paths with External Modification Protection and registers artifacts.
 */

import { BatchJob, BatchStepResult, BatchDialogueSnapshot, BatchQcChunkItem } from "../../../types/batch";
import {
  DialogueGlobalSettings,
  DialogueSegment,
  DEFAULT_DIALOGUE_SETTINGS,
} from "../../../types/dialogue";
import { parseDialogueScript } from "../../dialogue/parser";
import { groupIndicesByKey } from "../../dialogue/engineGrouping";
import {
  calculateDialogueTimeline,
  resolveTurnPauseRange,
} from "../../dialogue/masterAssembly";
import { exportAlignedDialogueSrt } from "../../subtitle/masterSubtitleExport";
import { loadSubtitleSettings } from "../../subtitle";
import {
  resolveJobOutputDirectory,
  resolveArtifactPath,
  getFileStem,
  convertSubtitleFormat,
} from "../outputResolver";
import { AiError } from "../../ai/types";
import type { LocalAiServices } from "../../ai/localAiServices";
import { concatPcmWavsFast, runBoundedPool } from "../batchRuntime";
import { getEngineAdvancedSettings } from "../../ai/ttsAdvancedSettings";
import { edgeTtsProvider } from "../../providers/edgeProvider";
import { googleTranslateTtsProvider } from "../../providers/googleProvider";
import {
  resolveBatchVoiceTarget,
  resolveBatchWhisperModelId,
} from "../batchModelResolver";
import { getEffectiveRules } from "../../pronunciation";
import { normalizeText, getDefaultEnabledGroupIds } from "../../normalizer/engine";
import {
  shapeAndValidateChunkAudioQuality,
  countChunkQualityIssues,
} from "../../audio/qualityValidator";

export interface DialogueExecutorOptions {
  scriptContent?: string;
  onProgress?: (progressPct: number, stageMessage?: string) => void;
  isCancelled?: () => boolean;
  waitIfPaused?: () => Promise<void>;
  writeFile?: (path: string, content: Uint8Array | string) => Promise<void>;
  checkPathExists?: (path: string) => boolean;
  /** Local AI runtime (sidecar). Required: there is no simulated synthesis. */
  ai?: LocalAiServices;
}

export class DialogueExecutor {
  /**
   * Executes the Dialogue step for a given BatchJob.
   */
  static async execute(
    job: BatchJob,
    options: DialogueExecutorOptions = {}
  ): Promise<BatchStepResult> {
    const { onProgress, isCancelled, waitIfPaused, writeFile, checkPathExists = () => false, ai } = options;
    const startedAt = Date.now();

    onProgress?.(5, "Đang phân tích cấu trúc phân vai kịch bản hội thoại...");

    // 1. Load script text
    const rawText = options.scriptContent || job.sourceFileName || "";
    if (!rawText.trim()) {
      return {
        task: "dialogue",
        status: "failed",
        progressPct: 0,
        outputArtifactPaths: [],
        error: "Nội dung kịch bản hội thoại trống.",
        startedAt,
        completedAt: Date.now(),
      };
    }

    if (isCancelled?.()) {
      return {
        task: "dialogue",
        status: "cancelled",
        progressPct: 5,
        outputArtifactPaths: [],
        startedAt,
        completedAt: Date.now(),
      };
    }

    // 2. Parse dialogue script
    const parseResult = parseDialogueScript(rawText);
    if (!parseResult.segments || parseResult.segments.length === 0) {
      return {
        task: "dialogue",
        status: "failed",
        progressPct: 10,
        outputArtifactPaths: [],
        error: "Kịch bản không chứa lượt thoại phân vai hợp lệ theo định dạng [Tên nhân vật]: Lời thoại.",
        startedAt,
        completedAt: Date.now(),
      };
    }

    // 3. Resolve Voice Precedence (3-Tier Precedence)
    const dialogueSnapshot: BatchDialogueSnapshot | undefined =
      job.effectiveConfigSnapshot?.tasks.dialogue || job.configOverrides.dialogue;

    const characterVoices = dialogueSnapshot?.characterVoices || {};
    const defaultVoice = dialogueSnapshot?.defaultVoiceId || "vi-VN-HoaiMyNeural";
    const model = dialogueSnapshot?.model || "";
    const speed = dialogueSnapshot?.speed;
    const pitch = dialogueSnapshot?.pitch;
    const volume = dialogueSnapshot?.volume;
    const textSnapshot =
      job.effectiveConfigSnapshot?.tasks.text || job.configOverrides.text;
    const enabledGroupIds = Array.isArray(textSnapshot?.normalizationGroups)
      ? textSnapshot.normalizationGroups
      : getDefaultEnabledGroupIds();
    const applyPronunciationRules = textSnapshot?.applyPronunciationRules !== false;
    const effectiveRules = applyPronunciationRules ? getEffectiveRules("dialogue") : [];
    if (enabledGroupIds.length > 0) {
      for (const seg of parseResult.segments) {
        const normalizedTurn = normalizeText(seg.cleanText, enabledGroupIds, {
          pronunciationRules: effectiveRules,
          projectId: "dialogue",
        }).normalizedText.trim();
        if (normalizedTurn) {
          seg.cleanText = normalizedTurn;
        }
      }
    }
    const fail = (progressPct: number, error: string): BatchStepResult => ({
      task: "dialogue",
      status: "failed",
      progressPct,
      outputArtifactPaths: [],
      error,
      startedAt,
      completedAt: Date.now(),
    });
    const cancelled = (progressPct: number): BatchStepResult => ({
      task: "dialogue",
      status: "cancelled",
      progressPct,
      outputArtifactPaths: [],
      startedAt,
      completedAt: Date.now(),
    });
    if (!ai) {
      return fail(15, "Local AI runtime chưa sẵn sàng (sidecar không khả dụng) — không thể tạo giọng thoại thật.");
    }

    // 4. Synthesize character audio segments (validate every voice first: no silent fallback)
    const segments: DialogueSegment[] = parseResult.segments;
    const totalSegments = segments.length;
    let allOnlineVoices = totalSegments > 0;
    for (const seg of segments) {
      seg.voiceId = characterVoices[seg.characterName] || defaultVoice;
      const target = resolveBatchVoiceTarget(String(seg.voiceId), model);
      if (!target.isOnlineVoice) {
        allOnlineVoices = false;
        try {
          ai.resolveEngine(target.model, seg.voiceId, seg.cleanText);
        } catch (e) {
          return fail(15, `Nhân vật "${seg.characterName}": ${AiError.from(e).message}`);
        }
      }
    }

    const scratchScope = `dlg-${job.id}`.replace(/[^\w-]/g, "_");
    const segmentPaths: string[] = new Array(totalSegments);
    const dialogueConcurrency = allOnlineVoices ? 3 : 1;
    const execIndices = allOnlineVoices
      ? segments.map((_, idx) => idx)
      : groupIndicesByKey(segments, (seg) => {
          const vId = String(seg.voiceId || defaultVoice);
          const t = resolveBatchVoiceTarget(vId, model);
          return t.isOnlineVoice ? "online" : `local:${t.model}`;
        });
    let completedTurns = 0;
    try {
      const dlgRun = await runBoundedPool(
        execIndices,
        dialogueConcurrency,
        async (origIdx) => {
          const seg = segments[origIdx];
          const vId = String(seg.voiceId || defaultVoice);
          const target = resolveBatchVoiceTarget(vId, model);
          const outputPath = await ai.scratchPath(
            scratchScope,
            `turn_${String(origIdx + 1).padStart(4, "0")}.${target.audioExt}`
          );
          let r: {
            durationSec: number;
            outputPath: string;
            leadingSilenceMs?: number;
            trailingSilenceMs?: number;
            majorPunctuationSplit?: boolean;
          };
          if (target.isGoogleVoice) {
            r = await googleTranslateTtsProvider.synthesize({
              voiceId: vId,
              text: seg.cleanText,
              outputPath,
              ...(speed !== undefined ? { speed } : {}),
              pronunciationRules: effectiveRules,
            });
          } else if (target.isEdgeVoice) {
            r = await edgeTtsProvider.synthesize({
              voiceId: vId,
              text: seg.cleanText,
              outputPath,
              ...(speed !== undefined ? { speed } : {}),
              ...(pitch !== undefined ? { pitch } : {}),
              ...(volume !== undefined ? { volume: volume > 2 ? volume / 100 : volume } : {}),
              pronunciationRules: effectiveRules,
            });
          } else {
            r = await ai.synthesize({
              model: target.model,
              voiceId: vId,
              text: seg.cleanText,
              outputPath,
              ...(speed !== undefined ? { speed } : {}),
              advancedSettings: getEngineAdvancedSettings(target.model),
              pronunciationRules: effectiveRules,
              punctuationPauses: dialogueSnapshot?.pauses,
              projectId: "dialogue",
            });
          }
          seg.durationSec = r.durationSec; // real duration → speaker timeline + subtitles
          seg.audioFilePath = r.outputPath;
          if (typeof r.leadingSilenceMs === "number") seg.leadingSilenceSec = r.leadingSilenceMs / 1000;
          if (typeof r.trailingSilenceMs === "number") seg.trailingSilenceSec = r.trailingSilenceMs / 1000;
          (seg as DialogueSegment & { _majorPunctuationSplit?: boolean })._majorPunctuationSplit = Boolean(
            r.majorPunctuationSplit
          );
          seg.status = "ready";
          segmentPaths[origIdx] = r.outputPath;
          completedTurns += 1;
          const pct = Math.floor(15 + (completedTurns / totalSegments) * 50);
          onProgress?.(
            pct,
            `Đang tạo giọng thoại (${seg.characterName}): lượt ${completedTurns}/${totalSegments}...`
          );
        },
        { isCancelled, waitIfPaused }
      );
      if (dlgRun.cancelled) {
        return cancelled(Math.floor(15 + (completedTurns / Math.max(1, totalSegments)) * 50));
      }
    } catch (e) {
      const err = AiError.from(e);
      const curPct = Math.floor(15 + (completedTurns / Math.max(1, totalSegments)) * 50);
      if (err.code === "CANCELLED" || isCancelled?.()) return cancelled(curPct);
      return fail(curPct, `Lỗi tạo giọng thoại lượt ${Math.min(totalSegments, completedTurns + 1)}/${totalSegments}: ${err.message}`);
    }

    // 4b. Dedicated post-TTS Whisper pause-shaping & quality validation pass (avoids TTS <-> ASR GPU model thrashing)
    const transSnapshotForQc =
      job.effectiveConfigSnapshot?.tasks.transcription || job.configOverrides.transcription;
    const effectiveAsrModel = resolveBatchWhisperModelId(
      transSnapshotForQc?.whisperModel || loadSubtitleSettings().whisperModel
    );
    const runFusedDialogueShapeAndQc = async (seg: DialogueSegment) => {
      const majorSplit = Boolean(
        (seg as DialogueSegment & { _majorPunctuationSplit?: boolean })._majorPunctuationSplit
      );
      const fused = await shapeAndValidateChunkAudioQuality(seg, {
        customAi: ai,
        speed,
        asrModelId: effectiveAsrModel,
        projectId: "dialogue",
        punctuationPauses: dialogueSnapshot?.pauses,
        majorAlreadySplit: majorSplit,
      });
      if (typeof fused.durationSec === "number" && fused.durationSec > 0) {
        seg.durationSec = fused.durationSec;
      }
      if (typeof fused.leadingSilenceMs === "number") {
        seg.leadingSilenceSec = fused.leadingSilenceMs / 1000;
      }
      if (typeof fused.trailingSilenceMs === "number") {
        seg.trailingSilenceSec = fused.trailingSilenceMs / 1000;
      }
      seg.qualityReview = fused.review;
    };

    let retriesUsed = 0;
    if (typeof ai.validateAudioQuality === "function" && segments.length > 0) {
      if (segments.length > 1) {
        await waitIfPaused?.();
        if (isCancelled?.()) return cancelled(65);
      }
      onProgress?.(68, "Đang hậu kiểm chất lượng giọng thoại bằng Whisper...");
      for (let i = 0; i < segments.length; i++) {
        const seg = segments[i];
        if (isCancelled?.()) return cancelled(68);
        try {
          await runFusedDialogueShapeAndQc(seg);
        } catch {
          // Non-blocking: quality check failure must not abort batch synthesis
        }
        const qcPct = Math.floor(68 + ((i + 1) / segments.length) * 6);
        onProgress?.(
          qcPct,
          `Đang hậu kiểm Whisper: lượt ${i + 1}/${segments.length}...`
        );
        if (i + 1 < segments.length) {
          await waitIfPaused?.();
          if (isCancelled?.()) return cancelled(qcPct);
        }
      }

      // 4c. Auto-retry flagged dialogue segments up to maxAutoRetries (default 5) when enabled
      const autoRetryEnabled = Boolean(
        job.effectiveConfigSnapshot?.output?.autoRetryFailedChunks ??
          job.outputSnapshot?.autoRetryFailedChunks
      );
      const maxAutoRetries =
        job.effectiveConfigSnapshot?.output?.maxAutoRetries ??
        job.outputSnapshot?.maxAutoRetries ??
        5;

      if (autoRetryEnabled && maxAutoRetries > 0) {
        for (let attempt = 1; attempt <= maxAutoRetries; attempt++) {
          const flaggedIndices: number[] = [];
          segments.forEach((seg, idx) => {
            if (
              seg.qualityReview?.status === "error" ||
              seg.qualityReview?.status === "warning"
            ) {
              flaggedIndices.push(idx);
            }
          });
          if (flaggedIndices.length === 0) {
            break;
          }
          retriesUsed = attempt;
          if (isCancelled?.()) return cancelled(70);
          onProgress?.(
            70,
            `Đang tự động tạo lại ${flaggedIndices.length} lượt thoại lỗi/cảnh báo (Lần ${attempt}/${maxAutoRetries})...`
          );

          // Sub-pass A: Batch synthesize all flagged dialogue segments in this round
          for (const segIdx of flaggedIndices) {
            if (isCancelled?.()) return cancelled(70);
            const seg = segments[segIdx];
            try {
              const vId = String(seg.voiceId || defaultVoice);
              const target = resolveBatchVoiceTarget(vId, model);
              const retryOutputPath = await ai.scratchPath(
                scratchScope,
                `turn_${String(segIdx + 1).padStart(4, "0")}_retry${attempt}.${target.audioExt}`
              );
              let r: {
                durationSec: number;
                outputPath: string;
                leadingSilenceMs?: number;
                trailingSilenceMs?: number;
                majorPunctuationSplit?: boolean;
              };
              if (target.isGoogleVoice) {
                r = await googleTranslateTtsProvider.synthesize({
                  voiceId: vId,
                  text: seg.cleanText,
                  outputPath: retryOutputPath,
                  ...(speed !== undefined ? { speed } : {}),
                  pronunciationRules: effectiveRules,
                });
              } else if (target.isEdgeVoice) {
                r = await edgeTtsProvider.synthesize({
                  voiceId: vId,
                  text: seg.cleanText,
                  outputPath: retryOutputPath,
                  ...(speed !== undefined ? { speed } : {}),
                  ...(pitch !== undefined ? { pitch } : {}),
                  ...(volume !== undefined
                    ? { volume: volume > 2 ? volume / 100 : volume }
                    : {}),
                  pronunciationRules: effectiveRules,
                });
              } else {
                r = await ai.synthesize({
                  model: target.model,
                  voiceId: vId,
                  text: seg.cleanText,
                  outputPath: retryOutputPath,
                  ...(speed !== undefined ? { speed } : {}),
                  advancedSettings: getEngineAdvancedSettings(target.model),
                  pronunciationRules: effectiveRules,
                  punctuationPauses: dialogueSnapshot?.pauses,
                  projectId: "dialogue",
                });
              }
              seg.durationSec = r.durationSec;
              seg.audioFilePath = r.outputPath;
              if (typeof r.leadingSilenceMs === "number") seg.leadingSilenceSec = r.leadingSilenceMs / 1000;
              if (typeof r.trailingSilenceMs === "number") seg.trailingSilenceSec = r.trailingSilenceMs / 1000;
              (seg as DialogueSegment & { _majorPunctuationSplit?: boolean })._majorPunctuationSplit = Boolean(
                r.majorPunctuationSplit
              );
              seg.status = "ready";
              segmentPaths[segIdx] = r.outputPath;
            } catch (e) {
              const err = AiError.from(e);
              if (err.code === "CANCELLED" || isCancelled?.()) return cancelled(70);
              // Non-blocking on retry: preserve previous segment audio if retry synthesis fails
            }
          }

          // Sub-pass B: Batch validate all flagged dialogue segments in this round via Whisper
          onProgress?.(
            72,
            `Đang hậu kiểm lại ${flaggedIndices.length} lượt thoại (Lần ${attempt}/${maxAutoRetries})...`
          );
          for (let rIdx = 0; rIdx < flaggedIndices.length; rIdx++) {
            if (isCancelled?.()) return cancelled(72);
            const seg = segments[flaggedIndices[rIdx]];
            try {
              await runFusedDialogueShapeAndQc(seg);
            } catch {
              // Non-blocking
            }
            const rPct = Math.floor(72 + ((rIdx + 1) / flaggedIndices.length) * 2);
            onProgress?.(
              rPct,
              `Đang hậu kiểm lại (Lần ${attempt}/${maxAutoRetries}): ${rIdx + 1}/${flaggedIndices.length}...`
            );
          }
        }
      }
    }

    // 5. Timeline from real durations + turn-taking pauses
    const pauseRange = resolveTurnPauseRange(dialogueSnapshot);
    const globalSettings: DialogueGlobalSettings = {
      ...DEFAULT_DIALOGUE_SETTINGS,
      model: model || DEFAULT_DIALOGUE_SETTINGS.model,
      masterVolume:
        typeof volume === "number"
          ? volume > 2
            ? volume / 100
            : volume
          : 1.0,
      turnPauseMinSec: pauseRange.minSec,
      turnPauseMaxSec: pauseRange.maxSec,
      sameSpeakerPauseSec: dialogueSnapshot?.sameSpeakerPauseSec ?? 0.3,
      ...(dialogueSnapshot?.pauses ? { pauses: dialogueSnapshot.pauses } : {}),
      exportSrt: dialogueSnapshot?.exportSrt ?? true,
    };
    const assembly = calculateDialogueTimeline(segments, globalSettings);

    // 6. Resolve Output Paths
    const targetAudioFormat = job.outputSnapshot?.outputAudioFormat || "wav";
    const outputDir = resolveJobOutputDirectory(job);
    const baseStem = getFileStem(job.sourceFileName);
    const collisionPolicy = job.outputSnapshot?.collisionPolicy || "auto_rename";

    const audioResolution = resolveArtifactPath({
      outputDir,
      baseName: baseStem,
      extension: targetAudioFormat,
      collisionPolicy,
      checkPathExists,
    });

    const outputArtifactPaths: string[] = [];

    let assembledDialogueSegments:
      | { index: number; startSec: number; endSec: number; durationSec: number }[]
      | undefined;

    if (audioResolution.action !== "skip") {
      onProgress?.(75, "Đang ghép nối âm thanh hội thoại đa nhân vật...");
      const concatInputs = assembly.timeline.map((entry, i) => {
        const gapMs = Math.round(entry.pauseAfterSec * 1000);
        return {
          path: segmentPaths[i],
          gapAfterMs: gapMs,
          ...(i < assembly.timeline.length - 1 ? { targetPauseMs: gapMs } : {}),
        };
      });
      const needsPrecisionTrim = segments.some((seg, i) => {
        if (i >= segments.length - 1) return false;
        const targetMs = concatInputs[i]?.targetPauseMs;
        if (typeof targetMs !== "number") return false;
        const edgeMs = ((seg.trailingSilenceSec ?? 0) + (segments[i + 1]?.leadingSilenceSec ?? 0)) * 1000;
        return edgeMs > targetMs + 30;
      });
      try {
        const fastWav =
          targetAudioFormat === "wav" && !needsPrecisionTrim
            ? await concatPcmWavsFast(concatInputs, audioResolution.resolvedPath)
            : null;
        if (fastWav) {
          assembledDialogueSegments = fastWav.segments;
        } else {
          const assembleRes = await ai.assemble({
            inputs: concatInputs,
            outputPath: audioResolution.resolvedPath,
            format: targetAudioFormat,
            punctuationPauses: dialogueSnapshot?.pauses,
          });
          if (assembleRes?.segments) {
            assembledDialogueSegments = assembleRes.segments;
          }
        }
      } catch (e) {
        const err = AiError.from(e);
        if (err.code === "CANCELLED") return cancelled(75);
        return fail(75, `Lỗi ghép Master audio hội thoại: ${err.message}`);
      }
      outputArtifactPaths.push(audioResolution.resolvedPath);
    }

    // 7. Generate Speaker-labeled Subtitle (.srt / .vtt)
    if (globalSettings.exportSrt) {
      onProgress?.(90, "Đang tạo phụ đề phân vai đồng bộ theo sóng âm...");
      const transSnapshot =
        job.effectiveConfigSnapshot?.tasks.transcription || job.configOverrides.transcription;
      const subSettings = loadSubtitleSettings();
      const masterPathForSub =
        audioResolution.action !== "skip" ? audioResolution.resolvedPath : undefined;
      const srtContent = await exportAlignedDialogueSrt({
        timeline: assembly.timeline,
        assembledSegments: assembledDialogueSegments,
        masterAudioPath: masterPathForSub,
        ai,
        aspectRatio: transSnapshot?.aspectRatio || subSettings.aspectRatio,
        maxLines: transSnapshot?.maxLines || subSettings.maxLines,
      });
      const subFormat = job.outputSnapshot?.outputSubtitleFormat || "srt";
      const finalSubContent =
        subFormat === "vtt"
          ? convertSubtitleFormat(srtContent, "srt", "vtt")
          : srtContent;

      const subResolution = resolveArtifactPath({
        outputDir,
        baseName: baseStem,
        extension: subFormat,
        collisionPolicy,
        checkPathExists,
      });

      if (subResolution.action !== "skip") {
        if (writeFile) {
          await writeFile(subResolution.resolvedPath, finalSubContent);
        }
        outputArtifactPaths.push(subResolution.resolvedPath);
      }
    }

    onProgress?.(100, "Hoàn tất tạo âm thanh và phụ đề phân vai!");

    const qcStats = countChunkQualityIssues(segments);
    const qcWarning =
      qcStats.errorCount > 0 || qcStats.warningCount > 0
        ? retriesUsed > 0
          ? `Hậu kiểm chất lượng Hội thoại (đã tự động tạo lại ${retriesUsed} lần): ${qcStats.errorCount} lượt lỗi, ${qcStats.warningCount} lượt cảnh báo.`
          : `Hậu kiểm chất lượng Hội thoại: ${qcStats.errorCount} lượt lỗi, ${qcStats.warningCount} lượt cảnh báo.`
        : undefined;

    const qcChunks: BatchQcChunkItem[] = segments.map((s) => ({
      id: s.id,
      index: s.index,
      text: s.cleanText || s.rawText,
      originalText: s.rawText,
      characterName: s.characterName,
      voiceId: s.voiceId,
      durationSec: s.durationSec || 0,
      audioFilePath: s.audioFilePath || "",
      ...(s.qualityReview ? { qualityReview: s.qualityReview } : {}),
    }));

    return {
      task: "dialogue",
      status: qcWarning ? "completed_with_warning" : "completed",
      progressPct: 100,
      outputArtifactPaths,
      qcChunks,
      qcStats: {
        totalChunks: segments.length,
        passCount: qcStats.passCount,
        warningCount: qcStats.warningCount,
        errorCount: qcStats.errorCount,
        unverifiedCount: qcStats.unverifiedCount,
      },
      ...(qcWarning ? { warning: qcWarning } : {}),
      startedAt,
      completedAt: Date.now(),
    };
  }
}
