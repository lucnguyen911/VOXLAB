import React, { useState, useRef, useEffect, useCallback } from "react";
import {
  Wand2,
  RotateCcw,
  Play,
  Pause,
  RefreshCw,
  FileAudio,
  AlertCircle,
  ArrowRight,
  Layers,
  Languages,
  Clock,
  UploadCloud,
} from "lucide-react";
import { ChunkItem, VoiceProfile, EffectiveVoiceSnapshot } from "../types/ui";
import { INITIAL_SCRIPT, MOCK_VOICES } from "../mock/data";
import { useI18n } from "../i18n/context";
import { batchQueueExecutor } from "../services/concurrencyExecutor";
import {
  createEffectiveVoiceSnapshot,
  resolveEffectiveActiveModel,
} from "../services/providers";
import { TextNormalizationModal } from "../components/modals/TextNormalizationModal";
import { PronunciationManagerModal } from "../components/modals/PronunciationManagerModal";
import { ManualPausePopover } from "../components/popovers/ManualPausePopover";
import { formatPauseToken, splitScriptWithPauses, TTS_SMART_CHUNK_OPTIONS } from "../services/pause";
import {
  validateChunksForExport,
  validateMasterBoundaries,
  mergeMasterAudio,
  assembleMasterAudioAsync,
  downloadAudioBlob,
  generateSrtFromChunks,
  downloadTextBlob,
  computeChunkPausesMs,
  buildTranslatedSrtPath,
  translateSrtContent1to1,
} from "../services/audio/masterExport";
import { loadStoredTtsSettings } from "../components/inspector/TtsInspector";
import {
  loadSubtitleSettings,
  exportToSrt,
} from "../services/subtitle";
import { exportUnifiedMasterSubtitlesFromTts } from "../services/subtitle/masterSubtitleExport";
import { loadTranslationSettings } from "../services/translation";
import { recordCompletedJobToHistory } from "../services/history/historyManager";
import {
  buildDefaultExportPath,
  saveLastExportDirFromFilePath,
} from "../services/storage/exportDirMemory";
import { loadScriptFromFile } from "../services/document/scriptLoader";
import { extractFilesFromDropEvent, useTauriDropZone } from "../services/fileDropHelper";
import {
  checkLocalFileExists,
  concatPcmWavsFast,
  getSharedAiServices,
  readAudioFileBlobUrl,
} from "../services/batch/batchRuntime";
import { isTauriRuntime } from "../services/ai/tauriBackend";
import {
  reconcileChunksPreservingGeneratedAudio,
  saveTtsSessionBackup,
  loadTtsSessionBackup,
  hydrateTtsSessionChunksFromDisk,
  loadTtsWorkingText,
  saveTtsWorkingText,
} from "../services/tts/workspaceSessionStorage";
import {
  synthesizeSpeechCore,
  synthesizeSpeechBatchCore,
  type SynthesisCoreResult,
} from "../services/providers/unifiedSynthesis";
import { resolveLocalEngine } from "../services/ai/ttsEngines";
import { getTargetPauseMs } from "../services/pause/punctuationPause";
import { getEngineAdvancedSettings } from "../services/ai/ttsAdvancedSettings";
import {
  countChunkQualityIssues,
  getChunkAudioSignature,
  shapeAndValidateChunkAudioQuality,
  validateChunkAudioQuality,
  pickNextOutdatedChunk,
  resolveAutoRevalidatedReview,
  markChunksAffectedByPronunciationRules,
  QUALITY_VALIDATOR_VERSION,
} from "../services/audio/qualityValidator";
import { getEffectiveRules } from "../services/pronunciation";
import {
  checkAsrReadiness,
  applyAsrModelSwitch,
  type AsrReadinessResult,
} from "../services/ai/asrReadiness";
import { AsrReadinessModal } from "../components/modals/AsrReadinessModal";
import { TtsChunkCard } from "../components/tts/TtsChunkCard";
import type { WorkspaceId } from "../types/ui";


interface TtsWorkspaceProps {
  onOpenDiffModal?: (original: string, proposed: string) => void;
  onNavigateToWorkspace?: (workspace: WorkspaceId) => void;
  selectedChunk: ChunkItem | null;
  onSelectChunk: (chunk: ChunkItem) => void;
  onTriggerJob: () => void;
  onOpenExportValidation: (invalidChunks: ChunkItem[]) => void;
  isGenerating?: boolean;
  isPaused?: boolean;
  onTogglePause?: () => void;
  onCancel?: () => void;
  concurrency?: number;
  onJobComplete?: () => void;
  onChunkProgress?: (current: number, total: number) => void;
  currentChunkIndex?: number;
  totalChunks?: number;
  activePlayingChunkId?: string | null;
  isPlayingAudio?: boolean;
  onPlayChunk?: (chunk: ChunkItem) => void;
  inspector?: React.ReactNode;
  bottomPlayer?: React.ReactNode;
  exportSrt?: boolean;
  translateSrt?: boolean;
  incomingScript?: string | null;
  onConsumeIncomingScript?: () => void;
  activeModel?: string;
  activeVoiceId?: string;
  voices?: VoiceProfile[];
}

export const TtsWorkspace: React.FC<TtsWorkspaceProps> = ({
  selectedChunk,
  onSelectChunk,
  onNavigateToWorkspace,
  onTriggerJob,
  onOpenExportValidation,
  isGenerating = false,
  isPaused = false,
  onTogglePause,
  onCancel,
  concurrency: _concurrency = 1,
  onJobComplete,
  onChunkProgress,
  currentChunkIndex: _currentChunkIndex = 5,
  totalChunks = 7,
  activePlayingChunkId,
  isPlayingAudio = false,
  onPlayChunk,
  inspector,
  bottomPlayer,
  exportSrt = false,
  translateSrt,
  incomingScript,
  onConsumeIncomingScript,
  activeModel = "OmniVoice",
  activeVoiceId = "edge_vi_hoaimy",
  voices = [],
}) => {
  const { t } = useI18n();
  const [progressStage, setProgressStage] = useState<string>("");

  const [workingText, setWorkingText] = useState(() => loadTtsWorkingText(INITIAL_SCRIPT));

  const initialRestoredSessionRef = useRef<{
    stage: "prep" | "studio";
    chunks: ChunkItem[];
  } | null | undefined>(undefined);
  if (initialRestoredSessionRef.current === undefined) {
    initialRestoredSessionRef.current = loadTtsSessionBackup(workingText);
  }

  const [stage, setStage] = useState<"prep" | "studio">(
    () => initialRestoredSessionRef.current?.stage ?? "prep"
  );
  const [originalText] = useState("");
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const [chunks, setChunks] = useState<ChunkItem[]>(
    () => initialRestoredSessionRef.current?.chunks ?? []
  );
  const chunksRef = useRef<ChunkItem[]>(chunks);
  chunksRef.current = chunks;
  const [playingChunkId, setPlayingChunkId] = useState<string | null>(null);

  React.useEffect(() => {
    if (incomingScript) {
      setWorkingText(incomingScript);
      const parsedIncoming = splitScriptWithPauses(incomingScript, TTS_SMART_CHUNK_OPTIONS);
      setChunks((prev) => reconcileChunksPreservingGeneratedAudio(prev, parsedIncoming));
      setStage("prep");
      if (onConsumeIncomingScript) {
        onConsumeIncomingScript();
      }
    }
  }, [incomingScript, onConsumeIncomingScript]);

  const latestSessionRef = useRef({ stage, workingText, chunks });
  latestSessionRef.current = { stage, workingText, chunks };
  const sessionSaveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lazyBlobUrlCacheRef = useRef<Map<string, string>>(new Map());
  const pendingPauseShapeRef = useRef<Map<string, boolean>>(new Map());

  useEffect(() => {
    if (sessionSaveTimerRef.current) {
      clearTimeout(sessionSaveTimerRef.current);
    }
    sessionSaveTimerRef.current = setTimeout(() => {
      sessionSaveTimerRef.current = null;
      saveTtsSessionBackup(latestSessionRef.current);
    }, 600);
  }, [stage, workingText, chunks]);

  useEffect(() => {
    const flushBackup = () => {
      if (sessionSaveTimerRef.current) {
        clearTimeout(sessionSaveTimerRef.current);
        sessionSaveTimerRef.current = null;
      }
      saveTtsSessionBackup(latestSessionRef.current);
    };
    window.addEventListener("beforeunload", flushBackup);
    return () => {
      window.removeEventListener("beforeunload", flushBackup);
      flushBackup();
      for (const u of lazyBlobUrlCacheRef.current.values()) {
        try {
          URL.revokeObjectURL(u);
        } catch {
          // ignore
        }
      }
      lazyBlobUrlCacheRef.current.clear();
    };
  }, []);

  const reconcileTtsScratchAudio = useCallback(async () => {
    if (!isTauriRuntime()) return;
    const snapshot = chunksRef.current;
    if (!snapshot.some((c) => c.status === "ready")) return;

    const hydrated = await hydrateTtsSessionChunksFromDisk(snapshot, {
      fileExists: (p) => checkLocalFileExists(p),
      readBlobUrl: (p) => readAudioFileBlobUrl(p),
    });

    const hydratedById = new Map(hydrated.map((c) => [c.id, c]));
    const prevPathById = new Map(snapshot.map((c) => [c.id, c.audioFilePath]));

    setChunks((curr) => {
      let anyChanged = false;
      const next = curr.map((c) => {
        const h = hydratedById.get(c.id);
        if (!h || c.status !== "ready" || c.audioFilePath !== prevPathById.get(c.id)) {
          return c;
        }
        if (
          c.status === h.status &&
          c.audioUrl === h.audioUrl &&
          c.audioFilePath === h.audioFilePath
        ) {
          return c;
        }
        anyChanged = true;
        return {
          ...c,
          status: h.status,
          audioUrl: h.audioUrl,
          audioFilePath: h.audioFilePath,
          durationSec: h.durationSec,
          leadingSilenceMs: h.leadingSilenceMs,
          trailingSilenceMs: h.trailingSilenceMs,
          qualityReview: h.qualityReview,
          acknowledgedAt: h.acknowledgedAt,
          acknowledgedAudioSignature: h.acknowledgedAudioSignature,
        };
      });
      if (anyChanged) {
        masterBlobUrlRef.current = null;
      }
      return anyChanged ? next : curr;
    });
  }, []);

  useEffect(() => {
    void reconcileTtsScratchAudio();
    if (typeof window !== "undefined") {
      const handleScratchCleared = () => {
        masterBlobUrlRef.current = null;
        void reconcileTtsScratchAudio();
      };
      window.addEventListener("voxlab_scratch_cleared", handleScratchCleared);
      return () => window.removeEventListener("voxlab_scratch_cleared", handleScratchCleared);
    }
  }, [reconcileTtsScratchAudio]);

  const [isNormalizerOpen, setIsNormalizerOpen] = useState(false);
  const [isPronunciationModalOpen, setIsPronunciationModalOpen] = useState(false);
  const [isPausePopoverOpen, setIsPausePopoverOpen] = useState(false);
  const [completedCount, setCompletedCount] = useState(0);
  const [_skippedCount, setSkippedCount] = useState(0);
  const [batchTotal, setBatchTotal] = useState<number>(0);
  const [_pendingItems, setPendingItems] = useState<number>(0);
  const [_isCompletedState, setIsCompletedState] = useState(false);
  const [generationError, setGenerationError] = useState<{
    chunkId: string;
    chunkIndex: number;
    error: any;
    resolveAction?: (action: "retry" | "skip" | "cancel") => void;
  } | null>(null);

  const effectiveTotal = batchTotal > 0 ? batchTotal : (totalChunks || chunks.length);

  const scriptFileInputRef = useRef<HTMLInputElement>(null);
  const [isDraggingOver, setIsDraggingOver] = useState(false);
  const [isAssemblingMaster, setIsAssemblingMaster] = useState(false);
  const [isExportingMaster, setIsExportingMaster] = useState(false);
  const [exportButtonLabel, setExportButtonLabel] = useState<string>("");
  const [expandedIssuesChunks, setExpandedIssuesChunks] = useState<Record<string, boolean>>({});
  const inFlightValidationsRef = useRef<Set<string>>(new Set());
  const masterBlobUrlRef = useRef<string | null>(null);
  const lastChunksSignatureRef = useRef<string>("");
  const lastPronunciationRulesRef = useRef(getEffectiveRules());
  const [currentAsrModel, setCurrentAsrModel] = useState<string>(() => loadSubtitleSettings().whisperModel);

  useEffect(() => {
    const handleAsrChange = (e: Event) => {
      const custom = e as CustomEvent<string>;
      const model = custom.detail || loadSubtitleSettings().whisperModel;
      setCurrentAsrModel(model);
      inFlightValidationsRef.current.clear();
    };
    if (typeof window !== "undefined") {
      window.addEventListener("voxlab_asr_model_changed", handleAsrChange);
      return () => window.removeEventListener("voxlab_asr_model_changed", handleAsrChange);
    }
  }, []);

  const [asrReadinessPrompt, setAsrReadinessPrompt] = useState<AsrReadinessResult | null>(null);
  const [isAsrPromptOpen, setIsAsrPromptOpen] = useState(false);
  const [pendingGenerationAction, setPendingGenerationAction] = useState<(() => void) | null>(null);
  const [isAsrReady, setIsAsrReady] = useState(true);

  // Synchronize ASR readiness whenever currentAsrModel changes or on mount
  useEffect(() => {
    let cancelled = false;
    checkAsrReadiness(currentAsrModel).then((res) => {
      if (!cancelled) {
        setIsAsrReady(res.ready);
      }
    }).catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [currentAsrModel]);

  const handleSwitchModelAndProceed = async (newModelId: string) => {
    await applyAsrModelSwitch(newModelId);
    setCurrentAsrModel(newModelId);
    setIsAsrReady(true);
    setIsAsrPromptOpen(false);
    setAsrReadinessPrompt(null);
    inFlightValidationsRef.current.clear();
    if (pendingGenerationAction) {
      const action = pendingGenerationAction;
      setPendingGenerationAction(null);
      setTimeout(() => action(), 50);
    }
  };

  const handleNavigateToTranscription = () => {
    setIsAsrPromptOpen(false);
    setPendingGenerationAction(null);
    if (onNavigateToWorkspace) {
      onNavigateToWorkspace("transcription");
    } else if (typeof window !== "undefined") {
      window.dispatchEvent(new CustomEvent("voxlab_navigate_workspace", { detail: "transcription" }));
    }
  };

  const handleProcessScriptFile = async (file: File) => {
    try {
      const result = await loadScriptFromFile(file);
      handleWorkingTextChange(result.text);
    } catch (err: any) {
      console.error("Script file load error:", err);
    } finally {
      if (scriptFileInputRef.current) {
        scriptFileInputRef.current.value = "";
      }
    }
  };

  const editorDropZoneRef = useRef<HTMLDivElement>(null);
  useTauriDropZone(editorDropZoneRef, {
    enabled: stage === "prep",
    allowedExtensions: ["docx", "txt", "md", "srt", "vtt"],
    onDragStateChange: setIsDraggingOver,
    onDropFiles: (files) => {
      const validFile =
        files.find((f) => {
          const ext = f.name.toLowerCase().split(".").pop() || "";
          return ["docx", "txt", "md", "srt", "vtt"].includes(ext);
        }) || files[0];
      if (validFile) {
        handleProcessScriptFile(validFile);
      }
    },
  });

  const handleWorkingTextChange = (text: string) => {
    setWorkingText(text);
    saveTtsWorkingText(text);
  };

  // Deterministic normalization modal open
  const handleNormalize = () => {
    setIsNormalizerOpen(true);
  };

  const handleApplyNormalization = (normalizedText: string, _changeCount: number) => {
    if (textareaRef.current) {
      textareaRef.current.focus();
      textareaRef.current.select();
      const success = document.execCommand("insertText", false, normalizedText);
      if (!success) {
        handleWorkingTextChange(normalizedText);
      } else {
        saveTtsWorkingText(textareaRef.current.value);
      }
    } else {
      handleWorkingTextChange(normalizedText);
    }
  };

  const handleRestoreOriginal = () => {
    handleWorkingTextChange(originalText);
  };

  // Insert manual pause token at cursor position (1-step native Undo/Redo transaction)
  const handleInsertPause = (durationMs: number) => {
    const token = formatPauseToken(durationMs);
    const textarea = textareaRef.current;
    if (textarea) {
      textarea.focus();
      const success = document.execCommand("insertText", false, ` ${token} `);
      if (!success) {
        const start = textarea.selectionStart;
        const end = textarea.selectionEnd;
        const next = workingText.slice(0, start) + ` ${token} ` + workingText.slice(end);
        handleWorkingTextChange(next);
      } else {
        saveTtsWorkingText(textarea.value);
      }
    } else {
      handleWorkingTextChange(`${workingText} ${token}`);
    }
  };

  // Split script into chunks respecting pause boundaries when entering Studio
  const handleSplitAndStudio = () => {
    if (isGenerating) {
      handleCancelGeneration();
    }
    const parsedChunks = splitScriptWithPauses(workingText, TTS_SMART_CHUNK_OPTIONS);
    if (parsedChunks.length > 0) {
      setChunks((prev) => reconcileChunksPreservingGeneratedAudio(prev, parsedChunks));
    } else {
      setChunks([]);
    }
    setStage("studio");
  };

  // Inline chunk text editing (triggers Modified / Stale status and clears old quality review)
  const handleChunkTextChange = (id: string, newText: string) => {
    setChunks((prev) =>
      prev.map((c) =>
        c.id === id ? { ...c, text: newText, status: "modified", qualityReview: undefined } : c
      )
    );
  };

  const handlePlayToggle = (id: string) => {
    setPlayingChunkId(playingChunkId === id ? null : id);
  };

  const resolveLazyBlobUrl = useCallback(async (filePath: string): Promise<string> => {
    const cached = lazyBlobUrlCacheRef.current.get(filePath);
    if (cached) return cached;
    const url = await readAudioFileBlobUrl(filePath);
    if (url) {
      lazyBlobUrlCacheRef.current.set(filePath, url);
    }
    return url;
  }, []);

  // Core real synthesis via provider routing & immutable voice snapshot
  const synthesizeChunkCore = async (
    targetChunk: ChunkItem,
    snapshot: EffectiveVoiceSnapshot,
    onStage?: (stage: string) => void,
    advancedSettings?: Record<string, unknown>,
    synthOptions?: { deferPauseShaping?: boolean; skipBlobRead?: boolean }
  ) => {
    // 1. TRACE VOICE SOURCE (Requirement 1: development-only trace log per chunk)
    if (import.meta.env.DEV) {
      console.log(`[TTS Chunk Synthesize]`, {
        chunkId: targetChunk.id,
        selectedVoiceId: activeVoiceId,
        effectiveVoiceId: snapshot.providerVoiceId || snapshot.voiceId,
        provider: snapshot.provider,
        engine: snapshot.engine,
        model: snapshot.modelId,
        referenceAudioPath: snapshot.refAudioPath,
        advancedSettings,
      });
    }

    return await synthesizeSpeechCore(targetChunk.text, snapshot, {
      scope: "tts",
      id: targetChunk.id,
      punctuationPauses: loadStoredTtsSettings().pauses,
      asrModelId: currentAsrModel,
      advancedSettings,
      deferPauseShaping: synthOptions?.deferPauseShaping,
      skipBlobRead: synthOptions?.skipBlobRead,
      onProgress: (pct, stage) => {
        onStage?.(`${stage} (${pct}%)`);
        setProgressStage(`${stage} (${pct}%)`);
      },
    });
  };

  // Standardized quality assurance pipeline for newly synthesized or regenerated chunks
  // Order: Technical WAV valid -> Immediate UI state: 'ready' + qualityReview: 'checking' -> ASR Validation with timeout -> Final Review
  const processSynthesizedChunkWithQc = async (
    target: ChunkItem,
    res: {
      durationSec: number;
      blobUrl: string;
      outputPath: string;
      leadingSilenceMs?: number;
      trailingSilenceMs?: number;
      majorPunctuationSplit?: boolean;
    },
    voiceSnapshot: EffectiveVoiceSnapshot,
    firstFinishedCallback?: (readyChunk: ChunkItem) => void,
    deferQc = false
  ): Promise<ChunkItem> => {
    const nextRevision = (target.audioRevision ?? 0) + 1;
    const baseChunk: ChunkItem = {
      ...target,
      status: "ready",
      durationSec: res.durationSec,
      audioUrl: res.blobUrl,
      audioFilePath: res.outputPath,
      audioRevision: nextRevision,
      effectiveVoiceSnapshot: voiceSnapshot,
      ...(typeof res.leadingSilenceMs === "number" ? { leadingSilenceMs: res.leadingSilenceMs } : {}),
      ...(typeof res.trailingSilenceMs === "number" ? { trailingSilenceMs: res.trailingSilenceMs } : {}),
      acknowledgedAt: undefined,
      acknowledgedAudioSignature: undefined,
      qualityReview: undefined,
    };

    if (deferQc) {
      pendingPauseShapeRef.current.set(target.id, Boolean(res.majorPunctuationSplit));
      setChunks((prev) =>
        prev.map((c) =>
          c.id === target.id && c.text === target.text ? baseChunk : c
        )
      );
      firstFinishedCallback?.(baseChunk);
      return baseChunk;
    }

    pendingPauseShapeRef.current.delete(target.id);
    const audioSig = getChunkAudioSignature(baseChunk);
    const checkingChunk: ChunkItem = {
      ...baseChunk,
      qualityReview: {
        status: "checking",
        summary: "Đang kiểm tra...",
        issues: [],
        checkedAt: Date.now(),
        audioPath: res.outputPath,
        text: target.text,
        validatorVersion: QUALITY_VALIDATOR_VERSION,
        asrModelId: currentAsrModel,
        audioSignature: audioSig,
      },
    };

    // Update chunk immediately so user sees WAV is ready and ASR inspection has started
    // Guard against overwriting user edits made while synthesis was in progress
    setChunks((prev) =>
      prev.map((c) =>
        c.id === target.id && c.text === target.text ? checkingChunk : c
      )
    );

    try {
      const fused = await shapeAndValidateChunkAudioQuality(checkingChunk, {
        language: voiceSnapshot.language,
        speed: voiceSnapshot.speed,
        asrModelId: currentAsrModel,
        projectId: "current",
        punctuationPauses: loadStoredTtsSettings().pauses,
        majorAlreadySplit: Boolean(res.majorPunctuationSplit),
      });
      if (fused.shaped && res.outputPath) {
        const oldUrl = lazyBlobUrlCacheRef.current.get(res.outputPath);
        if (oldUrl) {
          try {
            URL.revokeObjectURL(oldUrl);
          } catch {
            // ignore
          }
          lazyBlobUrlCacheRef.current.delete(res.outputPath);
        }
      }
      const nextDuration =
        typeof fused.durationSec === "number" && fused.durationSec > 0
          ? fused.durationSec
          : checkingChunk.durationSec;
      const nextLead =
        typeof fused.leadingSilenceMs === "number"
          ? fused.leadingSilenceMs
          : checkingChunk.leadingSilenceMs;
      const nextTrail =
        typeof fused.trailingSilenceMs === "number"
          ? fused.trailingSilenceMs
          : checkingChunk.trailingSilenceMs;
      const resolvedUrl =
        res.blobUrl ||
        (res.outputPath ? await resolveLazyBlobUrl(res.outputPath).catch(() => "") : "");
      const postShapeChunk: ChunkItem = {
        ...checkingChunk,
        durationSec: nextDuration,
        audioUrl: resolvedUrl,
        ...(typeof nextLead === "number" ? { leadingSilenceMs: nextLead } : {}),
        ...(typeof nextTrail === "number" ? { trailingSilenceMs: nextTrail } : {}),
      };
      const postSig = getChunkAudioSignature(postShapeChunk);
      const finalReview = { ...fused.review, audioSignature: postSig };
      const readyChunk: ChunkItem = { ...postShapeChunk, qualityReview: finalReview };
      // Only attach QC result if the chunk's text, status, and initial audio signature have not changed during async validation
      setChunks((prev) =>
        prev.map((c) =>
          c.id === target.id &&
          c.status === "ready" &&
          c.text === checkingChunk.text &&
          getChunkAudioSignature(c) === audioSig
            ? {
                ...c,
                durationSec: nextDuration,
                audioUrl: resolvedUrl || c.audioUrl,
                ...(typeof nextLead === "number" ? { leadingSilenceMs: nextLead } : {}),
                ...(typeof nextTrail === "number" ? { trailingSilenceMs: nextTrail } : {}),
                qualityReview: finalReview,
              }
            : c
        )
      );
      firstFinishedCallback?.(readyChunk);
      return readyChunk;
    } catch (qErr: any) {
      console.warn("Quality validation error:", qErr);
      const fallbackReview: NonNullable<ChunkItem["qualityReview"]> = {
        status: "unverified",
        summary: `Chưa kiểm chứng (${qErr?.message || "lỗi hậu kiểm"})`,
        issues: [],
        checkedAt: Date.now(),
        audioPath: res.outputPath,
        text: target.text,
        validatorVersion: QUALITY_VALIDATOR_VERSION,
        asrModelId: currentAsrModel,
        audioSignature: audioSig,
      };
      const fallbackChunk: ChunkItem = {
        ...checkingChunk,
        qualityReview: fallbackReview,
      };
      setChunks((prev) =>
        prev.map((c) =>
          c.id === target.id &&
          c.status === "ready" &&
          c.text === checkingChunk.text &&
          getChunkAudioSignature(c) === audioSig
            ? { ...c, qualityReview: fallbackReview }
            : c
        )
      );
      firstFinishedCallback?.(fallbackChunk);
      return fallbackChunk;
    }
  };

  // Regenerate single chunk (Section 9: Only targets this chunk, new version becomes current)
  const handleRegenerateChunk = async (id: string) => {
    const target = chunks.find((c) => c.id === id);
    if (!target) return;

    // Pre-flight ASR readiness check
    const readiness = await checkAsrReadiness(currentAsrModel);
    if (!readiness.ready) {
      setAsrReadinessPrompt(readiness);
      setIsAsrPromptOpen(true);
      setPendingGenerationAction(() => () => handleRegenerateChunk(id));
      return;
    }

    const availableVoices = (voices && voices.length > 0) ? voices : MOCK_VOICES;
    const matchedActiveVoice = availableVoices.find((v) => v.id === activeVoiceId);
    const effectiveActiveModel = resolveEffectiveActiveModel(matchedActiveVoice, activeModel);
    const storedSettings = loadStoredTtsSettings();

    // Always construct fresh snapshot from current voice/model/speed settings when available
    const snapshotToUse = matchedActiveVoice
      ? createEffectiveVoiceSnapshot(activeVoiceId, availableVoices, {
          activeModel: effectiveActiveModel,
          speed: storedSettings.speed,
          pitch: storedSettings.pitch,
          volume: storedSettings.volume,
        })
      : target.effectiveVoiceSnapshot ||
        createEffectiveVoiceSnapshot(activeVoiceId, availableVoices, {
          activeModel: effectiveActiveModel,
          speed: storedSettings.speed,
          pitch: storedSettings.pitch,
          volume: storedSettings.volume,
        });

    const targetEngineOrModel = snapshotToUse.modelId || snapshotToUse.engine || effectiveActiveModel || activeModel;
    const singleAdvancedSettings = getEngineAdvancedSettings(targetEngineOrModel);

    setChunks((prev) =>
      prev.map((c) =>
        c.id === id ? { ...c, status: "generating", errorMessage: undefined } : c
      )
    );
    onTriggerJob();
    try {
      const res = await synthesizeChunkCore(
        target,
        snapshotToUse,
        (s) => setProgressStage(s),
        singleAdvancedSettings,
        { deferPauseShaping: true, skipBlobRead: true }
      );
      const readyChunk = await processSynthesizedChunkWithQc(target, res, snapshotToUse);
      onPlayChunk?.(readyChunk);
    } catch (err: any) {
      setChunks((prev) =>
        prev.map((c) =>
          c.id === id ? { ...c, status: "failed", errorMessage: String(err?.message || err) } : c
        )
      );
    } finally {
      setProgressStage("");
      onJobComplete?.();
    }
  };

  // Stable per-card callbacks (latest-ref pattern) so memoized TtsChunkCard instances only
  // re-render when their own chunk/props change, not on every keystroke in another chunk.
  const chunkHandlersRef = useRef({
    onSelectChunk,
    onPlayChunk,
    handlePlayToggle,
    handleRegenerateChunk,
    handleChunkTextChange,
  });
  chunkHandlersRef.current = {
    onSelectChunk,
    onPlayChunk,
    handlePlayToggle,
    handleRegenerateChunk,
    handleChunkTextChange,
  };
  const stableSelectChunk = useCallback((chunk: ChunkItem) => chunkHandlersRef.current.onSelectChunk(chunk), []);
  const stablePlayChunk = useCallback((chunk: ChunkItem) => {
    const playNow = async () => {
      const h = chunkHandlersRef.current;
      let playable = chunk;
      if (!playable.audioUrl && playable.audioFilePath) {
        try {
          const url = await resolveLazyBlobUrl(playable.audioFilePath);
          if (url) {
            playable = { ...playable, audioUrl: url };
          }
        } catch {
          // ignore read error; fallback to chunk
        }
      }
      if (h.onPlayChunk) {
        h.onPlayChunk(playable);
      } else {
        h.handlePlayToggle(playable.id);
      }
    };
    void playNow();
  }, [resolveLazyBlobUrl]);
  const stableRegenerateChunk = useCallback((id: string) => {
    void chunkHandlersRef.current.handleRegenerateChunk(id);
  }, []);
  const stableChunkTextChange = useCallback(
    (id: string, value: string) => chunkHandlersRef.current.handleChunkTextChange(id, value),
    []
  );
  const stableToggleIssues = useCallback((id: string) => {
    setExpandedIssuesChunks((prev) => ({ ...prev, [id]: !prev[id] }));
  }, []);

  const isOnlineBatchGeneratingRef = useRef(false);

  // Automated Background Quality Validation for Outdated / Unvalidated Chunks
  // Triggers when chunks are ready with audio, but review is outdated or missing (e.g. validator version bump or ASR model change)
  // Strictly sequential (concurrency 1), guarded against infinite loops and stale audio races.
  useEffect(() => {
    if (isGenerating) return;
    if (!isAsrReady) return;
    // Enforce global concurrency = 1 across the auto-validation queue so multiple chunks never run Whisper concurrently
    if (inFlightValidationsRef.current.size > 0) return;
    if (chunks.some((c) => c.qualityReview?.status === "checking")) return;

    // Find next ready chunk with outdated review, prioritizing non-pass items
    const outdatedChunk = pickNextOutdatedChunk(
      chunks,
      inFlightValidationsRef.current,
      currentAsrModel,
      isAsrReady
    );

    if (!outdatedChunk) return;

    const audioSig = getChunkAudioSignature(outdatedChunk);
    if (!audioSig) return;
    const inFlightKey = `${audioSig}::${currentAsrModel}`;

    inFlightValidationsRef.current.add(inFlightKey);

    // Update chunk state to "checking" immediately so the UI reflects "Đang kiểm tra..."
    setChunks((prev) =>
      prev.map((c) =>
        c.id === outdatedChunk.id &&
        c.status === "ready" &&
        c.text === outdatedChunk.text &&
        getChunkAudioSignature(c) === audioSig
          ? {
              ...c,
              qualityReview: {
                status: "checking",
                issues: c.qualityReview?.issues || [],
                metrics: c.qualityReview?.metrics,
                summary: "Đang kiểm tra...",
                checkedAt: Date.now(),
                audioPath: c.audioFilePath,
                text: c.text,
                validatorVersion: QUALITY_VALIDATOR_VERSION,
                asrModelId: currentAsrModel,
                audioSignature: audioSig,
                retryCount: c.qualityReview?.retryCount,
              },
            }
          : c
      )
    );

    const runAutoValidation = async () => {
      try {
        const lang = outdatedChunk.effectiveVoiceSnapshot?.language;
        const speed = outdatedChunk.effectiveVoiceSnapshot?.speed;
        const needsDeferredShape = pendingPauseShapeRef.current.has(outdatedChunk.id);
        const majorAlreadySplit = pendingPauseShapeRef.current.get(outdatedChunk.id) ?? false;
        pendingPauseShapeRef.current.delete(outdatedChunk.id);

        let rawReview: Awaited<ReturnType<typeof validateChunkAudioQuality>>;
        let nextDuration = outdatedChunk.durationSec;
        let nextLead = outdatedChunk.leadingSilenceMs;
        let nextTrail = outdatedChunk.trailingSilenceMs;

        if (needsDeferredShape && outdatedChunk.audioFilePath) {
          const fused = await shapeAndValidateChunkAudioQuality(outdatedChunk, {
            language: lang,
            speed,
            asrModelId: currentAsrModel,
            projectId: "current",
            punctuationPauses: loadStoredTtsSettings().pauses,
            majorAlreadySplit,
          });
          if (fused.shaped && outdatedChunk.audioFilePath) {
            const oldUrl = lazyBlobUrlCacheRef.current.get(outdatedChunk.audioFilePath);
            if (oldUrl) {
              try {
                URL.revokeObjectURL(oldUrl);
              } catch {
                // ignore
              }
              lazyBlobUrlCacheRef.current.delete(outdatedChunk.audioFilePath);
            }
          }
          if (typeof fused.durationSec === "number" && fused.durationSec > 0) {
            nextDuration = fused.durationSec;
          }
          if (typeof fused.leadingSilenceMs === "number") {
            nextLead = fused.leadingSilenceMs;
          }
          if (typeof fused.trailingSilenceMs === "number") {
            nextTrail = fused.trailingSilenceMs;
          }
          rawReview = fused.review;
        } else {
          rawReview = await validateChunkAudioQuality(outdatedChunk, lang, undefined, speed, currentAsrModel);
        }

        const updatedSig = getChunkAudioSignature({ ...outdatedChunk, durationSec: nextDuration });
        const review = resolveAutoRevalidatedReview(
          outdatedChunk.qualityReview,
          { ...rawReview, audioSignature: updatedSig },
          currentAsrModel,
          updatedSig
        );

        inFlightValidationsRef.current.delete(inFlightKey);

        // State update only if the chunk still exists and still has the exact same text, status, and audio signature
        setChunks((prev) =>
          prev.map((c) => {
            if (
              c.id === outdatedChunk.id &&
              c.status === "ready" &&
              c.text === outdatedChunk.text &&
              getChunkAudioSignature(c) === audioSig
            ) {
              return {
                ...c,
                durationSec: nextDuration,
                ...(typeof nextLead === "number" ? { leadingSilenceMs: nextLead } : {}),
                ...(typeof nextTrail === "number" ? { trailingSilenceMs: nextTrail } : {}),
                qualityReview: review,
              };
            }
            return c;
          })
        );
      } catch (err: any) {
        console.warn(`[TtsWorkspace] Auto-validation failed for chunk ${outdatedChunk.id}:`, err);
        inFlightValidationsRef.current.delete(inFlightKey);
        setChunks((prev) =>
          prev.map((c) => {
            if (
              c.id === outdatedChunk.id &&
              c.status === "ready" &&
              c.text === outdatedChunk.text &&
              getChunkAudioSignature(c) === audioSig
            ) {
              return {
                ...c,
                qualityReview: {
                  status: "unverified",
                  summary: `Chưa kiểm chứng (${err?.message || "lỗi kiểm tra"})`,
                  issues: [],
                  checkedAt: Date.now(),
                  audioPath: c.audioFilePath,
                  text: c.text,
                  validatorVersion: QUALITY_VALIDATOR_VERSION,
                  asrModelId: currentAsrModel,
                  audioSignature: audioSig,
                  retryCount: (c.qualityReview?.retryCount ?? outdatedChunk.qualityReview?.retryCount ?? 0) + 1,
                },
              };
            }
            return c;
          })
        );
      } finally {
        inFlightValidationsRef.current.delete(inFlightKey);
      }
    };

    runAutoValidation();
  }, [chunks, isGenerating, currentAsrModel, isAsrReady]);

  // Audio quality and validation state
  const qualityStats = countChunkQualityIssues(chunks);
  const errorChunks = qualityStats.errorChunks;
  const warningChunks = qualityStats.warningChunks;

  // Filter chunks that need regeneration / block master export
  const validation = validateChunksForExport(chunks);
  const invalidChunks = validation.invalidChunks;

  // Chunks requiring generation (Rule Section 8: Global button never regenerates Ready)
  const chunksNeedingGeneration = chunks.filter(
    (c) => c.status === "pending" || c.status === "modified" || c.status === "failed" || !c.durationSec || (c as any).isSkipped
  );

  const handleResolveError = (action: "retry" | "skip" | "cancel") => {
    if (generationError?.resolveAction) {
      const resolver = generationError.resolveAction;
      setGenerationError(null);
      if (action === "skip") {
        setSkippedCount((prev) => prev + 1);
      }
      resolver(action);
      if (action === "cancel") {
        handleCancelGeneration();
      }
    }
  };

  const handleCancelGeneration = async () => {
    batchQueueExecutor.cancel();
    try {
      const ai = await getSharedAiServices();
      await ai?.cancelActive();
    } catch (e) {
      console.warn("Cancel AI error:", e);
    }
    setProgressStage("Đã hủy");
    onCancel?.();
  };

  const confirmVoiceScriptCompatibility = (sampleText: string): boolean => {
    if (!isTauriRuntime() || typeof window === "undefined" || typeof window.confirm !== "function") {
      return true;
    }
    const availableVoices = (voices && voices.length > 0) ? voices : MOCK_VOICES;
    const matchedVoice = availableVoices.find((v) => v.id === activeVoiceId);
    if (!matchedVoice || !Array.isArray(matchedVoice.supportedLanguages)) {
      return true;
    }
    const langs = matchedVoice.supportedLanguages.map((l) => l.toLowerCase());
    if (langs.length === 0 || langs.includes("*") || langs.includes("auto")) {
      return true;
    }
    const hasViDiacritics = /[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]/i.test(sampleText);
    const latinWords = sampleText.match(/[A-Za-z]{2,}/g) || [];
    if (!hasViDiacritics && latinWords.length >= 8 && langs.length === 1 && langs[0] === "vi") {
      return window.confirm(
        `Kịch bản hiện tại không có dấu Tiếng Việt nhưng đang chọn giọng đơn ngữ Tiếng Việt "${matchedVoice.name}". Tiếp tục đọc có thể khiến phát âm sai toàn bộ bài.\n\nBạn vẫn muốn tiếp tục đọc bằng giọng "${matchedVoice.name}"?`
      );
    }
    if (hasViDiacritics && !langs.includes("vi")) {
      return window.confirm(
        `Kịch bản hiện tại là Tiếng Việt nhưng giọng "${matchedVoice.name}" chỉ hỗ trợ [${langs.join(", ").toUpperCase()}]. Tiếp tục đọc có thể phát âm sai.\n\nBạn vẫn muốn tiếp tục?`
      );
    }
    return true;
  };

  const buildBatchVoiceSnapshot = (): EffectiveVoiceSnapshot | null => {
    const availableVoices = (voices && voices.length > 0) ? voices : MOCK_VOICES;
    const matchedVoice = availableVoices.find((v) => v.id === activeVoiceId);
    const storedSettings = loadStoredTtsSettings();
    try {
      return createEffectiveVoiceSnapshot(activeVoiceId, availableVoices, {
        activeModel: resolveEffectiveActiveModel(matchedVoice, activeModel),
        speed: storedSettings.speed,
        pitch: storedSettings.pitch,
        volume: storedSettings.volume,
      });
    } catch (err: any) {
      alert(err?.message || "Không thể khởi tạo cấu hình giọng đọc đã chọn.");
      return null;
    }
  };

  // Batch regenerate all invalid chunks using real concurrency executor
  const handleRegenerateInvalidChunks = async () => {
    if (invalidChunks.length === 0 || isGenerating) return;

    // Pre-flight ASR readiness check
    const readiness = await checkAsrReadiness(currentAsrModel);
    if (!readiness.ready) {
      setAsrReadinessPrompt(readiness);
      setIsAsrPromptOpen(true);
      setPendingGenerationAction(() => () => handleRegenerateInvalidChunks());
      return;
    }

    const batchVoiceSnapshot = buildBatchVoiceSnapshot();
    if (!batchVoiceSnapshot) return;
    const batchEngineOrModel = batchVoiceSnapshot.modelId || batchVoiceSnapshot.engine || activeModel;
    const batchAdvancedSettings = getEngineAdvancedSettings(batchEngineOrModel);
    const isOnlineBatch = batchVoiceSnapshot.provider === "edge" || batchVoiceSnapshot.provider === "google_translate";

    setCompletedCount(0);
    setSkippedCount(0);
    setIsCompletedState(false);
    setGenerationError(null);
    batchQueueExecutor.reset();
    isOnlineBatchGeneratingRef.current = isOnlineBatch;
    onTriggerJob();

    const targetIds = invalidChunks.map((c) => c.id);
    const deferQc = targetIds.length > 1;
    setBatchTotal(targetIds.length);
    setPendingItems(targetIds.length);

    let firstFinishedChunk: ChunkItem | null = null;
    try {
      await batchQueueExecutor.runBatch(
        targetIds,
        {
          concurrency: isOnlineBatch ? 3 : 1,
          onWorkerChange: (_active, pending) => {
            setPendingItems(pending ?? 0);
          },
          processItem: async (chunkId) => {
            const target = chunks.find((c) => c.id === chunkId);
            if (!target) return;
            setChunks((prev) =>
              prev.map((c) =>
                c.id === chunkId
                  ? { ...c, status: "generating", errorMessage: undefined }
                  : c
              )
            );
            const res = await synthesizeChunkCore(
              target,
              batchVoiceSnapshot,
              (s) => setProgressStage(s),
              batchAdvancedSettings,
              { deferPauseShaping: true, skipBlobRead: deferQc }
            );
            await processSynthesizedChunkWithQc(
              target,
              res,
              batchVoiceSnapshot,
              (readyChunk) => {
                if (!firstFinishedChunk) {
                  firstFinishedChunk = readyChunk;
                  if (!readyChunk.audioUrl && readyChunk.audioFilePath) {
                    void resolveLazyBlobUrl(readyChunk.audioFilePath)
                      .then((url) => onPlayChunk?.(url ? { ...readyChunk, audioUrl: url } : readyChunk))
                      .catch(() => onPlayChunk?.(readyChunk));
                  } else {
                    onPlayChunk?.(readyChunk);
                  }
                }
              },
              deferQc
            );
          },
          onItemCompleted: (_item, _idx, completed, total) => {
            setCompletedCount(completed);
            onChunkProgress?.(completed, total);
          },
          onItemFailed: async (chunkId, index, err) => {
            setChunks((prev) =>
              prev.map((c) =>
                c.id === chunkId
                  ? {
                      ...c,
                      status: "failed",
                      durationSec: undefined,
                      audioUrl: undefined,
                      audioFilePath: undefined,
                      qualityReview: undefined,
                      errorMessage: String(err?.message || err),
                    }
                  : c
              )
            );
            setGenerationError({
              chunkId,
              chunkIndex: index,
              error: err,
            });
            return "skip" as const;
          },
        }
      );
    } catch (batchErr) {
      console.error("Selective regeneration error:", batchErr);
    } finally {
      isOnlineBatchGeneratingRef.current = false;
      setProgressStage("");
      onJobComplete?.();
    }
  };

  // Regenerate strictly red error chunks (Mandatory requirement: never auto-regenerates yellow warning chunks)
  const handleRegenerateErrorChunks = async () => {
    if (errorChunks.length === 0 || isGenerating) return;

    // Pre-flight ASR readiness check
    const readiness = await checkAsrReadiness(currentAsrModel);
    if (!readiness.ready) {
      setAsrReadinessPrompt(readiness);
      setIsAsrPromptOpen(true);
      setPendingGenerationAction(() => () => handleRegenerateErrorChunks());
      return;
    }

    const batchVoiceSnapshot = buildBatchVoiceSnapshot();
    if (!batchVoiceSnapshot) return;
    const batchEngineOrModel = batchVoiceSnapshot.modelId || batchVoiceSnapshot.engine || activeModel;
    const batchAdvancedSettings = getEngineAdvancedSettings(batchEngineOrModel);
    const isOnlineBatch = batchVoiceSnapshot.provider === "edge" || batchVoiceSnapshot.provider === "google_translate";

    setCompletedCount(0);
    setSkippedCount(0);
    setIsCompletedState(false);
    setGenerationError(null);
    batchQueueExecutor.reset();
    isOnlineBatchGeneratingRef.current = isOnlineBatch;
    onTriggerJob();

    const targetIds = errorChunks.map((c) => c.id);
    const deferQc = targetIds.length > 1;
    setBatchTotal(targetIds.length);
    setPendingItems(targetIds.length);

    let firstFinishedChunk: ChunkItem | null = null;
    try {
      await batchQueueExecutor.runBatch(
        targetIds,
        {
          concurrency: isOnlineBatch ? 3 : 1,
          onWorkerChange: (_active, pending) => {
            setPendingItems(pending ?? 0);
          },
          processItem: async (chunkId) => {
            const target = chunks.find((c) => c.id === chunkId);
            if (!target) return;
            setChunks((prev) =>
              prev.map((c) =>
                c.id === chunkId
                  ? { ...c, status: "generating", errorMessage: undefined }
                  : c
              )
            );
            const res = await synthesizeChunkCore(
              target,
              batchVoiceSnapshot,
              (s) => setProgressStage(s),
              batchAdvancedSettings,
              { deferPauseShaping: true, skipBlobRead: deferQc }
            );
            await processSynthesizedChunkWithQc(
              target,
              res,
              batchVoiceSnapshot,
              (readyChunk) => {
                if (!firstFinishedChunk) {
                  firstFinishedChunk = readyChunk;
                  if (!readyChunk.audioUrl && readyChunk.audioFilePath) {
                    void resolveLazyBlobUrl(readyChunk.audioFilePath)
                      .then((url) => onPlayChunk?.(url ? { ...readyChunk, audioUrl: url } : readyChunk))
                      .catch(() => onPlayChunk?.(readyChunk));
                  } else {
                    onPlayChunk?.(readyChunk);
                  }
                }
              },
              deferQc
            );
          },
          onItemCompleted: (_item, _idx, completed, total) => {
            setCompletedCount(completed);
            onChunkProgress?.(completed, total);
          },
          onItemFailed: async (chunkId, index, err) => {
            setChunks((prev) =>
              prev.map((c) =>
                c.id === chunkId
                  ? {
                      ...c,
                      status: "failed",
                      durationSec: undefined,
                      audioUrl: undefined,
                      audioFilePath: undefined,
                      qualityReview: undefined,
                      errorMessage: String(err?.message || err),
                    }
                  : c
              )
            );
            setGenerationError({
              chunkId,
              chunkIndex: index,
              error: err,
            });
            return "skip" as const;
          },
        }
      );
    } catch (batchErr) {
      console.error("Error chunks regeneration error:", batchErr);
    } finally {
      isOnlineBatchGeneratingRef.current = false;
      setProgressStage("");
      onJobComplete?.();
    }
  };

  // Regenerate strictly yellow warning chunks
  const handleRegenerateWarningChunks = async () => {
    if (warningChunks.length === 0 || isGenerating) return;

    // Pre-flight ASR readiness check
    const readiness = await checkAsrReadiness(currentAsrModel);
    if (!readiness.ready) {
      setAsrReadinessPrompt(readiness);
      setIsAsrPromptOpen(true);
      setPendingGenerationAction(() => () => handleRegenerateWarningChunks());
      return;
    }

    const batchVoiceSnapshot = buildBatchVoiceSnapshot();
    if (!batchVoiceSnapshot) return;
    const batchEngineOrModel = batchVoiceSnapshot.modelId || batchVoiceSnapshot.engine || activeModel;
    const batchAdvancedSettings = getEngineAdvancedSettings(batchEngineOrModel);
    const isOnlineBatch = batchVoiceSnapshot.provider === "edge" || batchVoiceSnapshot.provider === "google_translate";

    setCompletedCount(0);
    setSkippedCount(0);
    setIsCompletedState(false);
    setGenerationError(null);
    batchQueueExecutor.reset();
    isOnlineBatchGeneratingRef.current = isOnlineBatch;
    onTriggerJob();

    const targetIds = warningChunks.map((c) => c.id);
    const deferQc = targetIds.length > 1;
    setBatchTotal(targetIds.length);
    setPendingItems(targetIds.length);

    let firstFinishedChunk: ChunkItem | null = null;
    try {
      await batchQueueExecutor.runBatch(
        targetIds,
        {
          concurrency: isOnlineBatch ? 3 : 1,
          onWorkerChange: (_active, pending) => {
            setPendingItems(pending ?? 0);
          },
          processItem: async (chunkId) => {
            const target = chunks.find((c) => c.id === chunkId);
            if (!target) return;
            setChunks((prev) =>
              prev.map((c) =>
                c.id === chunkId
                  ? { ...c, status: "generating", errorMessage: undefined }
                  : c
              )
            );
            const res = await synthesizeChunkCore(
              target,
              batchVoiceSnapshot,
              (s) => setProgressStage(s),
              batchAdvancedSettings,
              { deferPauseShaping: true, skipBlobRead: deferQc }
            );
            await processSynthesizedChunkWithQc(
              target,
              res,
              batchVoiceSnapshot,
              (readyChunk) => {
                if (!firstFinishedChunk) {
                  firstFinishedChunk = readyChunk;
                  if (!readyChunk.audioUrl && readyChunk.audioFilePath) {
                    void resolveLazyBlobUrl(readyChunk.audioFilePath)
                      .then((url) => onPlayChunk?.(url ? { ...readyChunk, audioUrl: url } : readyChunk))
                      .catch(() => onPlayChunk?.(readyChunk));
                  } else {
                    onPlayChunk?.(readyChunk);
                  }
                }
              },
              deferQc
            );
          },
          onItemCompleted: (_item, _idx, completed, total) => {
            setCompletedCount(completed);
            onChunkProgress?.(completed, total);
          },
          onItemFailed: async (chunkId, index, err) => {
            setChunks((prev) =>
              prev.map((c) =>
                c.id === chunkId
                  ? {
                      ...c,
                      status: "failed",
                      durationSec: undefined,
                      audioUrl: undefined,
                      audioFilePath: undefined,
                      qualityReview: undefined,
                      errorMessage: String(err?.message || err),
                    }
                  : c
              )
            );
            setGenerationError({
              chunkId,
              chunkIndex: index,
              error: err,
            });
            return "skip" as const;
          },
        }
      );
    } catch (batchErr) {
      console.error("Warning chunks regeneration error:", batchErr);
    } finally {
      isOnlineBatchGeneratingRef.current = false;
      setProgressStage("");
      onJobComplete?.();
    }
  };

  // Nút tạo audio: chức năng tạo toàn bộ hoặc tạo lại toàn bộ các đoạn trong kịch bản (ghi đè kết quả cũ)
  const handleGenerateAllAudio = async (customChunks?: ChunkItem[] | unknown) => {
    if (isGenerating) return;
    const validCustom = Array.isArray(customChunks) ? (customChunks as ChunkItem[]) : undefined;
    const targetChunks = validCustom || chunks;
    if (!targetChunks || targetChunks.length === 0) return;

    // Pre-flight script/voice language compatibility check
    const combinedSample = targetChunks.slice(0, 5).map((c) => c.text).join(" ");
    if (!confirmVoiceScriptCompatibility(combinedSample)) {
      return;
    }

    // Pre-flight ASR readiness check
    const readiness = await checkAsrReadiness(currentAsrModel);
    if (!readiness.ready) {
      setAsrReadinessPrompt(readiness);
      setIsAsrPromptOpen(true);
      setPendingGenerationAction(() => () => handleGenerateAllAudio(customChunks));
      return;
    }

    // Requirement 2: Single source of truth immutable snapshot for entire generation run
    const generationVoiceSnapshot = buildBatchVoiceSnapshot();
    if (!generationVoiceSnapshot) return;
    const batchEngineOrModel = generationVoiceSnapshot.modelId || generationVoiceSnapshot.engine || activeModel;
    const batchAdvancedSettings = getEngineAdvancedSettings(batchEngineOrModel);
    const isOnlineBatch =
      generationVoiceSnapshot.provider === "edge" || generationVoiceSnapshot.provider === "google_translate";

    if (validCustom) {
      setChunks(validCustom);
    }
    setCompletedCount(0);
    setSkippedCount(0);
    setIsCompletedState(false);
    setGenerationError(null);
    batchQueueExecutor.reset();
    isOnlineBatchGeneratingRef.current = isOnlineBatch;
    onTriggerJob();

    let firstFinishedChunk: ChunkItem | null = null;
    const targetIds = targetChunks.map((c) => c.id);
    const deferQc = targetIds.length > 1;
    const resolvedLocalEngine = !isOnlineBatch ? (resolveLocalEngine(batchEngineOrModel)?.engine ?? null) : null;
    const isGpuMiniBatchEligible =
      !isOnlineBatch &&
      targetIds.length >= 2 &&
      (generationVoiceSnapshot.provider === "local" || generationVoiceSnapshot.provider === "clone") &&
      (resolvedLocalEngine === "omnivoice" || resolvedLocalEngine === "qwen");
    const prefetchedSynthMap = new Map<string, SynthesisCoreResult>();
    setBatchTotal(targetIds.length);
    setPendingItems(targetIds.length);

    try {
      await batchQueueExecutor.runBatch(
        targetIds,
        {
          concurrency: isOnlineBatch ? 3 : 1,
          onWorkerChange: (_active, pending) => {
            setPendingItems(pending ?? 0);
          },
          processItem: async (chunkId, index) => {
            const target = targetChunks.find((c) => c.id === chunkId) || chunks.find((c) => c.id === chunkId);
            if (!target) return;

            let res: SynthesisCoreResult;
            const prefetched = prefetchedSynthMap.get(chunkId);
            if (prefetched) {
              prefetchedSynthMap.delete(chunkId);
              res = prefetched;
            } else {
              let handledByMiniBatch = false;
              let miniBatchFirstRes: SynthesisCoreResult | null = null;
              if (isGpuMiniBatchEligible) {
                const candidateIds = targetIds.slice(index, Math.min(targetIds.length, index + 3));
                const batchTargets = candidateIds
                  .filter((id) => !prefetchedSynthMap.has(id))
                  .map((id) => targetChunks.find((c) => c.id === id) || chunks.find((c) => c.id === id))
                  .filter((c): c is ChunkItem => Boolean(c));
                if (batchTargets.length >= 2) {
                  const batchIdSet = new Set(batchTargets.map((c) => c.id));
                  setChunks((prev) =>
                    prev.map((c) =>
                      batchIdSet.has(c.id)
                        ? { ...c, status: "generating", errorMessage: undefined }
                        : c
                    )
                  );
                  try {
                    const batchResults = await synthesizeSpeechBatchCore(
                      batchTargets.map((c) => ({ id: c.id, text: c.text })),
                      generationVoiceSnapshot,
                      {
                        scope: "tts",
                        punctuationPauses: loadStoredTtsSettings().pauses,
                        asrModelId: currentAsrModel,
                        advancedSettings: batchAdvancedSettings,
                        deferPauseShaping: true,
                        skipBlobRead: deferQc,
                        onProgress: (pct, stage) => setProgressStage(`${stage} (${pct}%)`),
                      }
                    );
                    for (let k = 1; k < batchTargets.length; k++) {
                      prefetchedSynthMap.set(batchTargets[k].id, batchResults[k]);
                    }
                    miniBatchFirstRes = batchResults[0];
                    handledByMiniBatch = true;
                  } catch (batchSliceErr) {
                    const maybeCode = (batchSliceErr as { code?: unknown })?.code;
                    if (maybeCode === "CANCELLED" || batchQueueExecutor.isQueueCancelled()) {
                      throw batchSliceErr;
                    }
                  }
                }
              }

              if (handledByMiniBatch && miniBatchFirstRes) {
                res = miniBatchFirstRes;
              } else {
                setChunks((prev) =>
                  prev.map((c) =>
                    c.id === chunkId
                      ? { ...c, status: "generating", errorMessage: undefined }
                      : c
                  )
                );
                res = await synthesizeChunkCore(
                  target,
                  generationVoiceSnapshot,
                  (s) => setProgressStage(s),
                  batchAdvancedSettings,
                  { deferPauseShaping: true, skipBlobRead: deferQc }
                );
              }
            }
            await processSynthesizedChunkWithQc(
              target,
              res,
              generationVoiceSnapshot,
              (readyChunk) => {
                if (!firstFinishedChunk) {
                  firstFinishedChunk = readyChunk;
                  if (!readyChunk.audioUrl && readyChunk.audioFilePath) {
                    void resolveLazyBlobUrl(readyChunk.audioFilePath)
                      .then((url) => onPlayChunk?.(url ? { ...readyChunk, audioUrl: url } : readyChunk))
                      .catch(() => onPlayChunk?.(readyChunk));
                  } else {
                    onPlayChunk?.(readyChunk);
                  }
                }
              },
              deferQc
            );
          },
          onItemCompleted: (_item, _idx, completed, total) => {
            setCompletedCount(completed);
            onChunkProgress?.(completed, total);
          },
          onItemFailed: async (chunkId, index, err) => {
            setChunks((prev) =>
              prev.map((c) =>
                c.id === chunkId
                  ? {
                      ...c,
                      status: "failed",
                      durationSec: undefined,
                      audioUrl: undefined,
                      audioFilePath: undefined,
                      qualityReview: undefined,
                      errorMessage: String(err?.message || err),
                    }
                  : c
              )
            );
            setGenerationError({
              chunkId,
              chunkIndex: index,
              error: err,
            });
            return "skip" as const;
          },
        }
      );
    } catch (batchErr) {
      console.error("Batch synthesis error:", batchErr);
    } finally {
      isOnlineBatchGeneratingRef.current = false;
      setProgressStage("");
      onJobComplete?.();
    }
  };

  React.useEffect(() => {
    if (typeof window !== "undefined") {
      (window as any).__VOXLAB_REGENERATE_INVALID__ = handleRegenerateInvalidChunks;
      (window as any).__VOXLAB_REGENERATE_ERRORS__ = handleRegenerateErrorChunks;
      (window as any).__VOXLAB_GENERATE_ALL__ = handleGenerateAllAudio;
      (window as any).__VOXLAB_EXPORT_AUDIO__ = () => handleExportAudio(false);
      (window as any).__VOXLAB_FORCE_EXPORT__ = () => handleExportAudio(true);
      (window as any).__VOXLAB_MERGE_MASTER__ = () =>
        mergeMasterAudio(chunks, {
          projectTitle: "Podcast_Ep12",
          punctuationPauses: loadStoredTtsSettings().pauses,
        });
      (window as any).__VOXLAB_GENERATE_SRT__ = () => {
        const subtitleSettings = loadSubtitleSettings();
        return generateSrtFromChunks(chunks, {
          punctuationPauses: loadStoredTtsSettings().pauses,
          aspectRatio: subtitleSettings.aspectRatio,
          maxLines: subtitleSettings.maxLines,
          optimize: true,
        });
      };
    }
  });

  const isMasterPlaying = activePlayingChunkId === "tts_master_preview" && isPlayingAudio;

  // Master audio full preview handler (stitched continuous speech across all chunks)
  const handlePreviewMasterAudio = async () => {
    if (isGenerating || isAssemblingMaster) return;

    if (isMasterPlaying) {
      onPlayChunk?.({
        id: "tts_master_preview",
        index: 0,
        title: "Toàn bộ bài đọc (Master)",
        status: "ready",
        durationSec: 10,
        audioUrl: masterBlobUrlRef.current || "",
        text: workingText,
      } as any);
      return;
    }

    const readyChunks = chunks.filter((c) => c.status === "ready" && (c.durationSec ?? 0) > 0);
    if (readyChunks.length === 0) {
      alert("Chưa có đoạn audio nào hoàn thành để nghe thử. Vui lòng bấm 'Tạo audio' trước.");
      return;
    }

    // Invalidate cached master audio if ready chunks changed
    const currentSig = readyChunks
      .map((c) => `${c.id}_${c.status}_${c.audioFilePath || c.audioUrl || ""}_${c.durationSec}`)
      .join("|");
    if (lastChunksSignatureRef.current !== currentSig) {
      lastChunksSignatureRef.current = currentSig;
      masterBlobUrlRef.current = null;
    }

    try {
      setIsAssemblingMaster(true);
      let blobUrl = masterBlobUrlRef.current;
      let durationSec = 10;

      if (!blobUrl) {
        const ttsSettings = loadStoredTtsSettings();
        const safeTitle =
          (workingText.slice(0, 30) || "Podcast")
            .replace(/[^\w\s-]/g, "")
            .trim()
            .replace(/\s+/g, "_") || "Audio";

        const hydratedReadyChunks = await Promise.all(
          readyChunks.map(async (c) => {
            if (c.audioUrl || !c.audioFilePath) return c;
            const url = await resolveLazyBlobUrl(c.audioFilePath).catch(() => "");
            return url ? { ...c, audioUrl: url } : c;
          })
        );
        const result = await assembleMasterAudioAsync(hydratedReadyChunks, {
          projectTitle: safeTitle,
          punctuationPauses: ttsSettings.pauses,
        });

        blobUrl = URL.createObjectURL(result.blob);
        durationSec = result.totalDurationSec;
        masterBlobUrlRef.current = blobUrl;
      }

      const isAllReady = readyChunks.length === chunks.length;
      const masterTitle = isAllReady
        ? "Toàn bộ bài đọc (Master)"
        : `Toàn bộ đoạn đã tạo (${readyChunks.length}/${chunks.length})`;

      const masterChunk: ChunkItem = {
        id: "tts_master_preview",
        index: 0,
        title: masterTitle,
        text: readyChunks.map((c) => c.text).join(" ").slice(0, 150) + (workingText.length > 150 ? "..." : ""),
        status: "ready",
        durationSec,
        audioUrl: blobUrl,
        voiceOverrideId: activeVoiceId,
      } as any;

      onPlayChunk?.(masterChunk);
    } catch (err: any) {
      console.error("Preview master audio error:", err);
      alert(`Lỗi khi ghép audio nghe thử: ${err?.message || err}`);
    } finally {
      setIsAssemblingMaster(false);
    }
  };

  // Master audio export execution with user-chosen destination dialog
  const handleExportAudio = async (forcePartial = false) => {
    if (isExportingMaster) return;

    const val = validateChunksForExport(chunks);
    if (!forcePartial && !val.canExport) {
      onOpenExportValidation(val.invalidChunks);
      return;
    }

    const targetChunks = forcePartial
      ? chunks.filter((c) => c.status === "ready" && (c.durationSec ?? 0) > 0)
      : chunks;

    if (targetChunks.length === 0) {
      alert("Chưa có đoạn audio nào hoàn thành để xuất file.");
      return;
    }

    try {
      const ttsSettings = loadStoredTtsSettings();
      const shouldTranslateSrt = exportSrt && (translateSrt ?? !!ttsSettings.translateSrt);
      const safeTitle =
        (workingText.slice(0, 30) || "Podcast")
          .replace(/[^\w\s-]/g, "")
          .trim()
          .replace(/\s+/g, "_") || "Audio";
      const defaultFilename = `VoxLab_${safeTitle}_Master.wav`;

      // 1. Cho phép chọn đường dẫn export (Native File Save Dialog)
      let chosenPath: string | null = null;
      if (typeof window !== "undefined" && (window as any).__TAURI_INTERNALS__) {
        try {
          const { save } = await import("@tauri-apps/plugin-dialog");
          chosenPath = await save({
            defaultPath: buildDefaultExportPath(defaultFilename),
            filters: [
              { name: "Audio WAV (*.wav)", extensions: ["wav"] },
              { name: "Audio MP3 (*.mp3)", extensions: ["mp3"] },
              { name: "Tất cả các tệp (*.*)", extensions: ["*"] },
            ],
          });
          // Nếu người dùng bấm Hủy (Cancel) trong hộp thoại chọn nơi lưu -> dừng, không xuất
          if (!chosenPath) {
            return;
          }
          saveLastExportDirFromFilePath(chosenPath);
        } catch (dialogErr) {
          console.warn("Tauri save dialog error:", dialogErr);
        }
      }

      setIsExportingMaster(true);
      setExportButtonLabel("Đang xuất...");

      const sortedChunks = [...targetChunks].sort((a, b) => a.index - b.index);
      const chunkPausesMs = computeChunkPausesMs(sortedChunks, ttsSettings.pauses);
      const seamWarnings = validateMasterBoundaries(sortedChunks, chunkPausesMs);
      if (seamWarnings.length > 0) {
        console.warn("[MasterExport] Boundary seam warnings detected:", seamWarnings);
      }
      const ai = await getSharedAiServices();
      const allHaveDiskPaths = sortedChunks.every((c) => !!c.audioFilePath);

      // 2. High-performance native assembly on Tauri desktop (<10ms for PCM WAVs)
      if (chosenPath && allHaveDiskPaths) {
        const isMp3 = chosenPath.toLowerCase().endsWith(".mp3");
        setProgressStage("Đang xuất tệp âm thanh...");
        let exportedSrtPath: string | null = null;
        let exportedSrtContent: string | undefined;
        let exportedTranslatedSrtPath: string | null = null;
        let exportedTranslatedSrtContent: string | undefined;
        let exportedTargetLang = "vi";
        let translationExportError: string | null = null;

        const concatInputs = sortedChunks.map((c, i) => {
          const isLast = i === sortedChunks.length - 1;
          const targetPauseMs = !isLast
            ? getTargetPauseMs(c.text, ttsSettings.pauses, c.pauseAfterMs)
            : undefined;
          return {
            path: c.audioFilePath!,
            gapAfterMs: chunkPausesMs[i] || 0,
            ...(typeof targetPauseMs === "number" ? { targetPauseMs } : {}),
          };
        });
        const needsPrecisionTrim = sortedChunks.some((c, i) => {
          if (i >= sortedChunks.length - 1) return false;
          const targetMs = concatInputs[i].targetPauseMs;
          if (typeof targetMs !== "number") return false;
          const edgeMs = (c.trailingSilenceMs ?? 0) + (sortedChunks[i + 1]?.leadingSilenceMs ?? 0);
          return edgeMs > targetMs + 30;
        });

        const fastWav = !isMp3 && !needsPrecisionTrim ? await concatPcmWavsFast(concatInputs, chosenPath) : null;
        let assembleRes: {
          durationSec?: number;
          segments?: { index: number; startSec: number; endSec: number; durationSec: number }[];
        } | null = null;
        if (!fastWav) {
          if (!ai) {
            throw new Error("Dịch vụ xử lý âm thanh cục bộ chưa sẵn sàng.");
          }
          assembleRes = await ai.assemble({
            inputs: concatInputs,
            outputPath: chosenPath,
            format: isMp3 ? "mp3" : "wav",
            mode: "sequential",
            punctuationPauses: ttsSettings.pauses,
          });
        }

        if (exportSrt) {
          const subtitleSettings = loadSubtitleSettings();
          const { invoke } = await import("@tauri-apps/api/core");

          try {
            setProgressStage("Đang đồng bộ & tối ưu phụ đề theo sóng âm...");
            const activeSegments = fastWav?.segments || assembleRes?.segments;
            const subtitleCues = await exportUnifiedMasterSubtitlesFromTts({
              chunks: sortedChunks,
              assembledSegments: activeSegments,
              masterAudioPath: chosenPath,
              ai,
              aspectRatio: subtitleSettings.aspectRatio,
              maxLines: subtitleSettings.maxLines,
              punctuationPauses: ttsSettings.pauses,
              asrModelId: subtitleSettings.whisperModel,
            });
            const srtContent = exportToSrt(subtitleCues);
            const srtPath = chosenPath.replace(/\.(wav|mp3)$/i, ".srt");
            await invoke("fs_write_text", {
              path: srtPath,
              content: srtContent,
            });
            exportedSrtPath = srtPath;
            exportedSrtContent = srtContent;
          } catch (err: any) {
            console.error("SRT export error:", err);
          }

          if (shouldTranslateSrt && exportedSrtContent && exportedSrtContent.trim().length > 0) {
            const transSettings = loadTranslationSettings();
            const targetLang = transSettings.targetLanguage || "vi";
            const providerId = transSettings.translationProviderId || "google";
            exportedTargetLang = targetLang;
            setExportButtonLabel("Đang dịch phụ đề...");
            setProgressStage("Đang dịch phụ đề...");

            try {
              const transRes = await translateSrtContent1to1(exportedSrtContent, {
                targetLanguage: targetLang,
                providerId,
                aspectRatio: subtitleSettings.aspectRatio,
                maxLines: subtitleSettings.maxLines,
                onProgress: (done, total) => {
                  setExportButtonLabel(`Đang dịch ${done}/${total}...`);
                  setProgressStage(`Đang dịch phụ đề (${done}/${total})...`);
                },
              });
              const translatedSrtPath = buildTranslatedSrtPath(chosenPath, targetLang);
              await invoke("fs_write_text", {
                path: translatedSrtPath,
                content: transRes.srt,
              });
              exportedTranslatedSrtPath = translatedSrtPath;
              exportedTranslatedSrtContent = transRes.srt;
            } catch (err: any) {
              console.error("Parallel subtitle translation error:", err);
              translationExportError = err?.message || String(err);
            }
          }
        }
        setProgressStage("");

        try {
          const totalDurSec =
            fastWav?.durationSec ??
            sortedChunks.reduce(
              (acc, c, i) => acc + (c.durationSec || 0) + (chunkPausesMs[i] || 0) / 1000,
              0
            );
          const activeVoiceObj = voices.find((v) => v.id === activeVoiceId);
          const exportFileName = chosenPath.split(/[\\/]/).pop() || `${safeTitle}.wav`;
          const historyTasks: ("tts" | "transcription" | "translation")[] = [
            "tts",
            ...(exportedSrtPath ? ["transcription" as const] : []),
            ...(exportedTranslatedSrtPath ? ["translation" as const] : []),
          ];
          recordCompletedJobToHistory({
            title: exportFileName,
            category: "tts",
            isBatch: false,
            tasks: historyTasks,
            durationSec: totalDurSec,
            chunkCount: sortedChunks.length,
            artifacts: [
              {
                filePath: chosenPath,
                type: "audio",
                task: "tts",
                label: `Audio TTS (${activeVoiceObj?.name || "Master"})`,
                audioDurationSec: totalDurSec,
              },
              ...(exportedSrtPath
                ? [
                    {
                      filePath: exportedSrtPath,
                      type: "subtitle" as const,
                      task: "transcription" as const,
                      label: "Phụ đề đồng bộ TTS (.SRT)",
                      subtitleContent: exportedSrtContent,
                      isTimelineSynced: true,
                    },
                  ]
                : []),
              ...(exportedTranslatedSrtPath
                ? [
                    {
                      filePath: exportedTranslatedSrtPath,
                      type: "subtitle" as const,
                      task: "translation" as const,
                      label: `Phụ đề dịch (.SRT - ${exportedTargetLang.toUpperCase()})`,
                      subtitleContent: exportedTranslatedSrtContent,
                      isTimelineSynced: true,
                    },
                  ]
                : []),
            ],
          });
        } catch (histErr) {
          console.warn("Could not record exported job to history:", histErr);
        }

        if (exportedTranslatedSrtPath) {
          alert(
            `Hoàn tất xuất Audio + SRT + Bản dịch song song:\n• ${chosenPath}\n• ${exportedSrtPath}\n• ${exportedTranslatedSrtPath}`
          );
        } else if (shouldTranslateSrt && translationExportError) {
          alert(
            `Đã xuất Audio + SRT gốc:\n• ${chosenPath}${
              exportedSrtPath ? `\n• ${exportedSrtPath}` : ""
            }\n\n⚠️ Không thể dịch phụ đề: ${translationExportError}`
          );
        } else {
          alert(
            exportSrt
              ? `Hoàn tất xuất WAV + SRT:\n${chosenPath}`
              : `Đã xuất file âm thanh thành công:\n${chosenPath}`
          );
        }
        return;
      }

      // 3. Fallback trình duyệt Web Audio API
      const result = await assembleMasterAudioAsync(chunks, {
        projectTitle: safeTitle,
        punctuationPauses: ttsSettings.pauses,
      });

      if (chosenPath) {
        downloadAudioBlob(result.blob, result.filename);
      } else {
        if (typeof window !== "undefined" && "showSaveFilePicker" in window) {
          try {
            const handle = await (window as any).showSaveFilePicker({
              suggestedName: result.filename,
              types: [{ description: "Audio WAV", accept: { "audio/wav": [".wav"] } }],
            });
            const writable = await handle.createWritable();
            await writable.write(result.blob);
            await writable.close();
            return;
          } catch (e: any) {
            if (e.name === "AbortError") return;
          }
        }
        downloadAudioBlob(result.blob, result.filename);

        if (exportSrt) {
          let srtContent = "";
          const subtitleSettings = loadSubtitleSettings();
          try {
            srtContent = generateSrtFromChunks(chunks, {
              punctuationPauses: ttsSettings.pauses,
              aspectRatio: subtitleSettings.aspectRatio,
              maxLines: subtitleSettings.maxLines,
              optimize: true,
            });
            const srtFilename = result.filename.replace(/\.wav$/i, ".srt");
            downloadTextBlob(srtContent, srtFilename);
          } catch (err: any) {
            console.error("SRT export error:", err);
          }

          if (shouldTranslateSrt && srtContent.trim().length > 0) {
            try {
              const transSettings = loadTranslationSettings();
              const targetLang = transSettings.targetLanguage || "vi";
              const providerId = transSettings.translationProviderId || "google";
              setExportButtonLabel("Đang dịch phụ đề...");
              setProgressStage("Đang dịch phụ đề...");
              const transRes = await translateSrtContent1to1(srtContent, {
                targetLanguage: targetLang,
                providerId,
                aspectRatio: subtitleSettings.aspectRatio,
                maxLines: subtitleSettings.maxLines,
                onProgress: (done, total) => {
                  setExportButtonLabel(`Đang dịch ${done}/${total}...`);
                  setProgressStage(`Đang dịch phụ đề (${done}/${total})...`);
                },
              });
              const translatedSrtFilename = buildTranslatedSrtPath(result.filename, targetLang);
              downloadTextBlob(transRes.srt, translatedSrtFilename);
            } catch (err: any) {
              console.error("Parallel subtitle translation error:", err);
              alert(`Đã xuất Audio + SRT gốc, nhưng không thể dịch phụ đề:\n${err?.message || err}`);
            }
          }
        }
      }
    } catch (err: any) {
      console.error("Master export error:", err);
      alert(`Lỗi khi xuất audio: ${err?.message || err}`);
    } finally {
      setIsExportingMaster(false);
      setExportButtonLabel("");
      setProgressStage("");
    }
  };

  return (
    <div className="flex-1 flex flex-col h-full overflow-hidden bg-background">
      {/* Workspace Subheader & Stage Switcher */}
      <div className="h-12 border-b border-borderDefault bg-panel px-3.5 flex items-center justify-between flex-shrink-0 overflow-x-auto gap-2">
        <div className="flex items-center gap-2 flex-shrink-0">
          <div className="inline-flex bg-surface2 rounded-lg p-0.5 border border-borderDefault/60 text-xs flex-shrink-0">
            <button
              onClick={() => {
                if (isGenerating) {
                  handleCancelGeneration();
                }
                setStage("prep");
              }}
              className={`px-3 py-1 rounded-md font-medium transition-all whitespace-nowrap ${
                stage === "prep"
                  ? "bg-surface1 text-textPrimary font-semibold shadow-2xs"
                  : "text-textSecondary hover:text-textPrimary"
              }`}
            >
              {t.tts.prepStage}
            </button>
            <button
              onClick={() => {
                if (stage === "prep") {
                  const parsedChunks = splitScriptWithPauses(workingText, TTS_SMART_CHUNK_OPTIONS);
                  if (parsedChunks.length > 0) {
                    setChunks((prev) => reconcileChunksPreservingGeneratedAudio(prev, parsedChunks));
                  } else {
                    setChunks([]);
                  }
                }
                setStage("studio");
              }}
              className={`px-3 py-1 rounded-md font-medium transition-all whitespace-nowrap ${
                stage === "studio"
                  ? "bg-surface1 text-textPrimary font-semibold shadow-2xs"
                  : "text-textSecondary hover:text-textPrimary"
              }`}
            >
              {t.tts.studioStage}
            </button>
          </div>
        </div>

        {/* Action button based on stage */}
        <div className="flex items-center gap-2 flex-shrink-0">
          {stage === "prep" ? (
            workingText.trim().length > 0 && (
              <button
                type="button"
                onClick={handleSplitAndStudio}
                className="flex items-center gap-1.5 px-3 py-1.5 bg-accent hover:bg-accentHover text-white rounded-lg text-xs font-semibold shadow-xs transition-colors whitespace-nowrap cursor-pointer"
              >
                <span>{t.tts.splitAndStudio}</span>
                <ArrowRight className="w-3.5 h-3.5" />
              </button>
            )
          ) : (
            <div className="flex items-center gap-2 flex-shrink-0">
              {/* Error banner if runtime generation error occurred */}
              {generationError && (
                <div
                  className="flex items-center gap-2 px-2.5 py-1 bg-danger/15 rounded-md border border-danger/30 text-xs shadow-2xs max-w-[440px]"
                  title={String(generationError.error?.message || generationError.error || "")}
                >
                  <AlertCircle className="w-3.5 h-3.5 text-danger flex-shrink-0" />
                  <span className="font-medium text-danger truncate">
                    Lỗi đoạn {generationError.chunkIndex + 1}/{effectiveTotal}
                    {generationError.error?.message ? `: ${generationError.error.message}` : ""}
                  </span>
                  <button
                    type="button"
                    onClick={() => handleResolveError("retry")}
                    className="px-2 py-0.5 bg-danger/20 hover:bg-danger/30 text-danger rounded font-medium transition-colors cursor-pointer"
                  >
                    Thử lại
                  </button>
                  <button
                    type="button"
                    onClick={() => handleResolveError("skip")}
                    className="px-2 py-0.5 bg-surface2 hover:bg-surface3 text-textSecondary rounded font-medium transition-colors cursor-pointer"
                  >
                    Bỏ qua
                  </button>
                  <button
                    type="button"
                    onClick={() => handleResolveError("cancel")}
                    className="px-2 py-0.5 bg-surface2 hover:bg-surface3 text-textMuted rounded font-medium transition-colors cursor-pointer"
                  >
                    Hủy
                  </button>
                </div>
              )}

              {/* Preview Master Audio Button */}
              <button
                type="button"
                onClick={handlePreviewMasterAudio}
                disabled={chunks.length === 0 || isGenerating || isAssemblingMaster}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold shadow-xs transition-colors whitespace-nowrap cursor-pointer ${
                  isMasterPlaying
                    ? "bg-accent text-white shadow-2xs"
                    : "bg-surface2 hover:bg-surface3 text-textPrimary hover:text-accent border border-borderDefault hover:border-accent/40"
                }`}
                title="Nghe thử toàn bộ các đoạn ghép lại thành một bản thu hoàn chỉnh"
              >
                {isAssemblingMaster ? (
                  <>
                    <RefreshCw className="w-3.5 h-3.5 animate-spin text-accent" />
                    <span>Đang ghép...</span>
                  </>
                ) : isMasterPlaying ? (
                  <>
                    <Pause className="w-3.5 h-3.5 fill-current" />
                    <span>Tạm dừng</span>
                  </>
                ) : (
                  <>
                    <Play className="w-3.5 h-3.5 fill-accent" />
                    <span>Nghe toàn bộ</span>
                  </>
                )}
              </button>

              {/* PERMANENT TOP-RIGHT CTA: Ghép & xuất */}
              <button
                type="button"
                onClick={() => handleExportAudio(false)}
                disabled={chunks.length === 0 || isGenerating || isExportingMaster}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold shadow-xs transition-colors whitespace-nowrap cursor-pointer ${
                  chunks.length === 0 || isGenerating || isExportingMaster
                    ? "bg-surface2 text-textMuted cursor-not-allowed opacity-60 border border-borderDefault"
                    : "bg-surface2 hover:bg-surface3 text-textPrimary hover:text-accent border border-borderDefault hover:border-accent/40"
                }`}
                title={
                  isGenerating
                    ? "Đang tạo audio, vui lòng chờ hoàn tất để ghép & xuất"
                    : isExportingMaster
                    ? exportButtonLabel || "Đang xuất file..."
                    : "Chọn vị trí lưu và xuất file audio master"
                }
              >
                {isExportingMaster ? (
                  <>
                    <RefreshCw className="w-3.5 h-3.5 animate-spin text-accent" />
                    <span>{exportButtonLabel || "Đang xuất..."}</span>
                  </>
                ) : (
                  <>
                    <FileAudio className="w-3.5 h-3.5 text-accent" />
                    <span>{t.tts.exportAudio}</span>
                    {invalidChunks.length > 0 && !isGenerating && (
                      <span
                        className="w-1.5 h-1.5 rounded-full bg-warning ml-0.5"
                        title="Có đoạn cần tạo lại trước khi xuất"
                      />
                    )}
                  </>
                )}
              </button>
            </div>
          )}
        </div>
      </div>

      {/* Main Stage Content */}
      <div className="flex-1 overflow-hidden">
        {stage === "prep" ? (
          /* STAGE 1: TEXT PREPARATION VIEW */
          <div className="h-full flex flex-col p-4 space-y-3 overflow-y-auto w-full">
            {/* Hidden File Input for Script (.docx, .txt, .md, .srt, .vtt) */}
            <input
              type="file"
              ref={scriptFileInputRef}
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (file) {
                  handleProcessScriptFile(file);
                }
              }}
              accept=".docx,.txt,.md,.srt,.vtt,text/plain,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
              className="hidden"
            />

            {/* Toolbar */}
            <div className="flex flex-wrap items-center justify-between gap-2 p-2.5 bg-surface1 rounded-lg border border-borderDefault text-xs">
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => scriptFileInputRef.current?.click()}
                  className="flex items-center gap-1.5 px-3 py-1.5 bg-surface2 hover:bg-surface3 text-textPrimary rounded-md border border-borderDefault transition-colors font-semibold text-xs cursor-pointer shadow-2xs"
                  title="Tải lên tệp hoặc thư mục kịch bản (.docx, .txt, .md, .srt, .vtt)"
                >
                  <UploadCloud className="w-3.5 h-3.5 text-accent" />
                  <span>Tải Lên</span>
                </button>

                <div className="h-4 w-px bg-borderDefault mx-0.5" />

                <button
                  onClick={handleNormalize}
                  className="flex items-center gap-1.5 px-3 py-1.5 bg-surface2 hover:bg-surface3 text-textPrimary rounded-md border border-borderDefault transition-colors font-medium text-xs cursor-pointer"
                  title="Chuẩn hóa ký tự Unicode và khoảng trắng, giữ nguyên số và ký tự kỹ thuật"
                >
                  <Wand2 className="w-3.5 h-3.5 text-accent" />
                  <span>{t.tts.normalize}</span>
                </button>

                <button
                  onClick={() => setIsPronunciationModalOpen(true)}
                  className="flex items-center gap-1.5 px-3 py-1.5 bg-surface2 hover:bg-surface3 text-textPrimary rounded-md border border-borderDefault transition-colors font-medium text-xs"
                  title="Quản lý cách đọc tùy chỉnh cho từ viết tắt, tên riêng và ký hiệu"
                >
                  <Languages className="w-3.5 h-3.5 text-accent" />
                  <span>Phát âm</span>
                </button>

                <div className="relative">
                  <button
                    onClick={() => setIsPausePopoverOpen(!isPausePopoverOpen)}
                    className={`flex items-center gap-1.5 px-3 py-1.5 rounded-md border transition-colors font-medium text-xs ${
                      isPausePopoverOpen
                        ? "bg-accent/15 border-accent text-accent"
                        : "bg-surface2 hover:bg-surface3 text-textPrimary border-borderDefault"
                    }`}
                    title="Chèn khoảng dừng ngắt nghỉ tại vị trí con trỏ"
                  >
                    <Clock className="w-3.5 h-3.5 text-accent" />
                    <span>Thêm khoảng dừng</span>
                  </button>
                  <ManualPausePopover
                    isOpen={isPausePopoverOpen}
                    onClose={() => setIsPausePopoverOpen(false)}
                    onInsertPause={handleInsertPause}
                  />
                </div>
              </div>

              <button
                onClick={handleRestoreOriginal}
                className="flex items-center gap-1.5 px-3 py-1.5 text-textMuted hover:text-textPrimary hover:bg-surface2 rounded-md transition-colors text-xs"
              >
                <RotateCcw className="w-3.5 h-3.5" />
                <span>{t.tts.restoreOriginal}</span>
              </button>
            </div>

            {/* Editor Box */}
            <div
              ref={editorDropZoneRef}
              onDragOver={(e) => {
                e.preventDefault();
                setIsDraggingOver(true);
              }}
              onDragLeave={(e) => {
                if (!e.currentTarget.contains(e.relatedTarget as Node)) {
                  setIsDraggingOver(false);
                }
              }}
              onDrop={async (e) => {
                e.preventDefault();
                setIsDraggingOver(false);
                const files = await extractFilesFromDropEvent(e);
                const validFile =
                  files.find((f) => {
                    const ext = f.name.toLowerCase().split(".").pop() || "";
                    return ["docx", "txt", "md", "srt", "vtt"].includes(ext);
                  }) || files[0];
                if (validFile) {
                  handleProcessScriptFile(validFile);
                }
              }}
              onClick={() => textareaRef.current?.focus()}
              className={`flex-1 flex flex-col min-h-[360px] border rounded-lg overflow-hidden bg-surface1 transition-all cursor-text relative ${
                isDraggingOver
                  ? "border-accent ring-2 ring-accent/30 bg-accent/5"
                  : "border-borderDefault"
              }`}
            >
              {/* Drag Overlay Feedback */}
              {isDraggingOver && (
                <div className="absolute inset-0 z-30 flex flex-col items-center justify-center bg-surface1/90 backdrop-blur-xs pointer-events-none border-2 border-dashed border-accent rounded-lg">
                  <UploadCloud className="w-8 h-8 text-accent animate-bounce mb-2" />
                  <span className="text-sm font-semibold text-textPrimary">Thả file kịch bản vào đây để nạp</span>
                  <span className="text-xs text-textMuted mt-1">Hỗ trợ .docx, .txt, .md, .srt, .vtt</span>
                </div>
              )}

              <div className="px-4 py-2.5 bg-surface2/60 border-b border-borderDefault flex items-center justify-between text-xs text-textSecondary select-none">
                <span className="font-medium text-xs text-textSecondary">
                  {t.tts.prepStage}
                </span>
                <div className="flex items-center gap-3 font-mono text-xs text-textMuted">
                  <span>{workingText.trim() ? workingText.trim().split(/\s+/).length : 0} {t.tts.words}</span>
                  <span>{workingText.length} {t.tts.chars}</span>
                </div>
              </div>

              <textarea
                ref={textareaRef}
                value={workingText}
                onChange={(e) => handleWorkingTextChange(e.target.value)}
                className="flex-1 p-4 bg-transparent text-textPrimary font-sans text-sm leading-relaxed resize-none focus:outline-none cursor-text caret-accent placeholder:text-textMuted/50"
                placeholder="Nhập hoặc thả file kịch bản vào đây..."
              />
            </div>
          </div>
        ) : (
          /* STAGE 2: CHUNK STUDIO VIEW */
          <div className="h-full flex overflow-hidden min-h-0 min-w-0">
            <div className="flex-1 flex flex-col overflow-hidden min-w-0">
            {/* Header info bar with 4 distinct counters: Đạt | Cảnh báo | Lỗi | Chưa kiểm chứng */}
            <div className="flex flex-wrap items-center justify-between text-xs text-textMuted px-4 pt-4 pb-2 gap-2">
              <div className="flex items-center gap-2 flex-wrap">
                <div className="flex items-center gap-1.5 font-mono text-xs">
                  <Layers className="w-3.5 h-3.5 text-accent" />
                  <span className="font-semibold text-textPrimary">
                    {t.tts.sentencesCount.replace("{count}", String(chunks.length))}
                  </span>
                </div>

                <div className="h-3.5 w-px bg-borderDefault mx-1" />

                {/* 4 Status Counters */}
                <div className="flex items-center gap-1.5 font-sans text-xs">
                  <span
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full font-medium bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border border-emerald-500/20"
                    title="Số đoạn đạt chuẩn chất lượng âm thanh"
                  >
                    <span className="w-1.5 h-1.5 rounded-full bg-emerald-500" />
                    <span>Đạt: {qualityStats.passCount}</span>
                  </span>

                  {qualityStats.warningCount > 0 && (
                    <span
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full font-medium bg-amber-500/10 text-amber-600 dark:text-amber-400 border border-amber-500/20"
                      title="Số đoạn có cảnh báo chất lượng"
                    >
                      <span className="w-1.5 h-1.5 rounded-full bg-amber-500" />
                      <span>Cảnh báo: {qualityStats.warningCount}</span>
                    </span>
                  )}

                  {qualityStats.errorCount > 0 && (
                    <span
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full font-medium bg-danger/10 text-danger border border-danger/20"
                      title="Số đoạn bị lỗi âm thanh"
                    >
                      <span className="w-1.5 h-1.5 rounded-full bg-danger" />
                      <span>Lỗi: {qualityStats.errorCount}</span>
                    </span>
                  )}

                  {qualityStats.checkingCount > 0 && (
                    <span
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full font-medium bg-cyan-500/10 text-cyan-400 border border-cyan-500/20 animate-pulse"
                      title="Số đoạn đang được đối chiếu và phân tích chất lượng âm thanh"
                    >
                      <RefreshCw className="w-3 h-3 animate-spin text-cyan-400" />
                      <span>Đang kiểm tra: {qualityStats.checkingCount}</span>
                    </span>
                  )}

                  {qualityStats.unverifiedCount > 0 && (
                    <span
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full font-medium bg-surface3 text-textSecondary border border-borderDefault"
                      title="Số đoạn chưa kiểm chứng (ASR không nhận diện được từ hoặc chưa chạy ASR)"
                    >
                      <span className="w-1.5 h-1.5 rounded-full bg-textMuted" />
                      <span>Chưa kiểm chứng: {qualityStats.unverifiedCount}</span>
                    </span>
                  )}
                </div>
              </div>

              <div className="flex items-center gap-2 text-xs">
                {errorChunks.length > 0 && (
                  <button
                    type="button"
                    onClick={handleRegenerateErrorChunks}
                    disabled={isGenerating}
                    className="flex items-center gap-1.5 px-2.5 py-1 bg-danger hover:bg-danger/90 text-white shadow-xs rounded-md text-xs font-semibold transition-all whitespace-nowrap cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed active:scale-95"
                    title="Chỉ tạo lại các đoạn bị lỗi đỏ"
                  >
                    <RefreshCw className="w-3 h-3 text-white" />
                    <span>Tạo lại {errorChunks.length} lỗi</span>
                  </button>
                )}

                {warningChunks.length > 0 && (
                  <button
                    type="button"
                    onClick={handleRegenerateWarningChunks}
                    disabled={isGenerating}
                    className="flex items-center gap-1.5 px-2.5 py-1 bg-amber-500 hover:bg-amber-600 text-white shadow-xs rounded-md text-xs font-semibold transition-all whitespace-nowrap cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed active:scale-95"
                    title="Chỉ tạo lại các đoạn có cảnh báo chất lượng"
                  >
                    <RefreshCw className="w-3 h-3 text-white" />
                    <span>Tạo lại {warningChunks.length} cảnh báo</span>
                  </button>
                )}

                {chunks.filter((c) => c.status === "modified").length > 0 && (
                  <span className="flex items-center gap-1.5 px-2 py-0.5 rounded-md bg-warning/15 border border-warning/30 text-warning font-semibold">
                    <span className="w-1.5 h-1.5 rounded-full bg-warning" />
                    <span>{t.tts.needsRegenCount.replace("{count}", String(chunks.filter((c) => c.status === "modified").length))}</span>
                  </span>
                )}

                {/* Selective Regeneration Button for modified chunks if no error button shown */}
                {errorChunks.length === 0 && chunks.filter((c) => c.status === "modified").length > 0 && (
                  <button
                    type="button"
                    onClick={handleRegenerateInvalidChunks}
                    disabled={isGenerating}
                    className="flex items-center gap-1.5 px-2.5 py-1 bg-accent hover:bg-accentHover text-white shadow-xs rounded-md text-xs font-semibold transition-all whitespace-nowrap cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed ml-1 active:scale-95"
                    title="Chỉ tạo lại các đoạn đã chỉnh sửa nội dung"
                  >
                    <RefreshCw className="w-3 h-3 text-white" />
                    <span>{t.tts.regenInvalid.replace("{count}", String(chunks.filter((c) => c.status === "modified").length))}</span>
                  </button>
                )}
              </div>
            </div>

            {/* Chunk Cards List */}
            <div className="flex-1 overflow-y-auto px-4 pb-2 space-y-2.5 pr-3">
              {chunks.map((chunk) => (
                <TtsChunkCard
                  key={chunk.id}
                  chunk={chunk}
                  isSelected={selectedChunk?.id === chunk.id}
                  isPlaying={
                    activePlayingChunkId
                      ? activePlayingChunkId === chunk.id && isPlayingAudio
                      : playingChunkId === chunk.id
                  }
                  isIssuesExpanded={Boolean(expandedIssuesChunks[chunk.id])}
                  onSelect={stableSelectChunk}
                  onPlay={stablePlayChunk}
                  onRegenerate={stableRegenerateChunk}
                  onTextChange={stableChunkTextChange}
                  onToggleIssues={stableToggleIssues}
                />
              ))}
            </div>

            {/* Bottom Audio Preview Player (Constrained to Central Workspace Area only) */}
            {bottomPlayer && (
              <div className="mx-3 mb-3 shrink-0">
                {bottomPlayer}
              </div>
            )}
          </div>
          {React.isValidElement(inspector)
            ? React.cloneElement(inspector as React.ReactElement<any>, {
                onGenerateAudio: () => handleGenerateAllAudio(),
                isGenerating: isGenerating,
                canGenerate: chunks.length > 0,
                generateTooltip:
                  chunksNeedingGeneration.length === 0
                    ? "Chạy lại toàn bộ audio (ghi đè kết quả cũ)"
                    : t.tts.generateAudio,
                completedCount: completedCount,
                totalCount: effectiveTotal,
                progressStage: progressStage,
                isPaused: isPaused && batchQueueExecutor.isQueuePaused(),
                onTogglePause: onTogglePause,
                onCancel: handleCancelGeneration,
              })
            : inspector}
        </div>
      )}
      </div>

      {/* Text Normalization Modal */}
      <TextNormalizationModal
        isOpen={isNormalizerOpen}
        onClose={() => setIsNormalizerOpen(false)}
        originalText={workingText}
        onApply={handleApplyNormalization}
        onOpenPronunciationManager={() => {
          setIsNormalizerOpen(false);
          setIsPronunciationModalOpen(true);
        }}
      />

      {/* Pronunciation Manager Modal */}
      <PronunciationManagerModal
        isOpen={isPronunciationModalOpen}
        onClose={() => setIsPronunciationModalOpen(false)}
        onRulesUpdated={() => {
          const nextRules = getEffectiveRules();
          setChunks((prev) => {
            const { updatedChunks } = markChunksAffectedByPronunciationRules(
              prev,
              lastPronunciationRulesRef.current,
              nextRules
            );
            return updatedChunks;
          });
          lastPronunciationRulesRef.current = nextRules;
          inFlightValidationsRef.current.clear();
        }}
      />

      {/* ASR Readiness Pre-flight Modal */}
      <AsrReadinessModal
        isOpen={isAsrPromptOpen}
        onClose={() => {
          setIsAsrPromptOpen(false);
          setPendingGenerationAction(null);
        }}
        readiness={asrReadinessPrompt}
        onSwitchModelAndProceed={handleSwitchModelAndProceed}
        onNavigateToTranscription={handleNavigateToTranscription}
      />
    </div>
  );
};
