import React, { useState, useEffect, useMemo, useRef, useCallback } from "react";
import {
  ArrowRight,
  FileAudio,
  Play,
  Pause,
  RefreshCw,
} from "lucide-react";
import { useI18n } from "../i18n/context";
import { VoiceProfile } from "../types/ui";
import {
  DialogueCharacter,
  DialogueGlobalSettings,
  DialogueSegment,
  DEFAULT_DIALOGUE_SETTINGS,
} from "../types/dialogue";
import {
  parseDialogueScript,
  guessGenderFromName,
  stripStageDirections,
} from "../services/dialogue/parser";
import { SAMPLE_VIETNAMESE_DIALOGUE } from "../services/dialogue/sampleScripts";
import {
  assembleMasterAudioBuffer,
  calculateDialogueTimeline,
} from "../services/dialogue/masterAssembly";
import {
  generateDialogueSrt,
  downloadTextFile,
} from "../services/dialogue/srtExporter";
import { downloadAudioBlob } from "../services/audio/masterExport";
import { loadSubtitleSettings } from "../services/subtitle";
import { recordCompletedJobToHistory } from "../services/history/historyManager";
import {
  buildDefaultExportPath,
  saveLastExportDirFromFilePath,
} from "../services/storage/exportDirMemory";
import { exportAlignedDialogueSrt } from "../services/subtitle/masterSubtitleExport";
import { DialogueEditor } from "../components/dialogue/DialogueEditor";
import { DialogueStudio } from "../components/dialogue/DialogueStudio";
import { DialogueInspector } from "../components/dialogue/DialogueInspector";
import { VoiceSelectionModal } from "../components/modals/VoiceSelectionModal";
import { TextNormalizationModal } from "../components/modals/TextNormalizationModal";
import { PronunciationManagerModal } from "../components/modals/PronunciationManagerModal";
import { BottomAudioPlayer, ActiveAudioTrack } from "../components/layout/BottomAudioPlayer";
import { loadScriptFromFile } from "../services/document/scriptLoader";
import { stripPauseTokens } from "../services/pause";
import { sanitizePunctuationPauses } from "../services/pause/punctuationPause";
import { createEffectiveVoiceSnapshot, resolveEffectiveActiveModel } from "../services/providers";
import { synthesizeSpeechCore } from "../services/providers/unifiedSynthesis";
import { groupIndicesByKey } from "../services/dialogue/engineGrouping";
import { getEffectiveRules, prepareSpokenText } from "../services/pronunciation";
import {
  checkLocalFileExists,
  concatPcmWavsFast,
  getSharedAiServices,
  readAudioFileBlobUrl,
} from "../services/batch/batchRuntime";
import { isTauriRuntime } from "../services/ai/tauriBackend";
import {
  saveDialogueSessionBackup,
  loadDialogueSessionBackup,
  hydrateDialogueSegmentsFromDisk,
  loadDialogueWorkingScript,
  saveDialogueWorkingScript,
} from "../services/tts/workspaceSessionStorage";
import { MOCK_VOICES } from "../mock/data";
import {
  QUALITY_VALIDATOR_VERSION,
  shapeAndValidateChunkAudioQuality,
  validateChunkAudioQuality,
  getChunkAudioSignature,
  pickNextOutdatedChunk,
  resolveAutoRevalidatedReview,
  countChunkQualityIssues,
  isChunkError,
} from "../services/audio/qualityValidator";
import {
  checkAsrReadiness,
  applyAsrModelSwitch,
  type AsrReadinessResult,
} from "../services/ai/asrReadiness";
import { AsrReadinessModal } from "../components/modals/AsrReadinessModal";

export interface DialogueWorkspaceProps {
  isActive?: boolean;
  voices: VoiceProfile[];
  onNavigateToClone?: () => void;
}

export const DialogueWorkspace: React.FC<DialogueWorkspaceProps> = ({
  isActive = true,
  voices,
  onNavigateToClone,
}) => {
  const { t } = useI18n();

  // Session script state (ephemeral per-app-launch via sessionStorage)
  const [rawScript, setRawScript] = useState<string>(() =>
    loadDialogueWorkingScript(SAMPLE_VIETNAMESE_DIALOGUE)
  );

  const initialRestoredDialogueRef = useRef<ReturnType<typeof loadDialogueSessionBackup> | undefined>(
    undefined
  );
  if (initialRestoredDialogueRef.current === undefined) {
    initialRestoredDialogueRef.current = loadDialogueSessionBackup(rawScript);
  }

  // Stage management: "prep" (Soạn thảo) vs "studio" (Tạo giọng)
  const [stage, setStage] = useState<"prep" | "studio">(
    () => initialRestoredDialogueRef.current?.stage ?? "prep"
  );

  // Settings state (persisted to localStorage)
  const [settings, setSettings] = useState<DialogueGlobalSettings>(() => {
    try {
      const saved = localStorage.getItem("voxlab_dialogue_settings");
      if (saved) {
        const parsed = JSON.parse(saved);
        const model = parsed.model === "Lingual Speech V2" ? "Omni Voice" : (parsed.model || "Omni Voice");
        
        let turnPauseMinSec = typeof parsed.turnPauseMinSec === "number" ? parsed.turnPauseMinSec : undefined;
        let turnPauseMaxSec = typeof parsed.turnPauseMaxSec === "number" ? parsed.turnPauseMaxSec : undefined;

        // If turn pause min/max are not set, OR both are 0 (from the legacy 0 default placeholder):
        if (
          turnPauseMinSec === undefined ||
          turnPauseMaxSec === undefined ||
          (turnPauseMinSec === 0 && turnPauseMaxSec === 0)
        ) {
          if (typeof parsed.turnPauseSec === "number" && parsed.turnPauseSec > 0) {
            turnPauseMinSec = parsed.turnPauseSec;
            turnPauseMaxSec = parsed.turnPauseSec;
          } else {
            turnPauseMinSec = DEFAULT_DIALOGUE_SETTINGS.turnPauseMinSec;
            turnPauseMaxSec = DEFAULT_DIALOGUE_SETTINGS.turnPauseMaxSec;
          }
        }

        const migratedSettings: DialogueGlobalSettings = {
          ...DEFAULT_DIALOGUE_SETTINGS,
          ...parsed,
          model,
          concurrency: 1, // Override hidden legacy parallel settings.
          turnPauseMinSec,
          turnPauseMaxSec,
          pauses: sanitizePunctuationPauses(parsed.pauses),
        };

        try {
          localStorage.setItem("voxlab_dialogue_settings", JSON.stringify(migratedSettings));
        } catch {}

        return migratedSettings;
      }
    } catch {
      // fallback
    }
    return DEFAULT_DIALOGUE_SETTINGS;
  });

  // Active characters list
  const [characters, setCharacters] = useState<DialogueCharacter[]>(
    () => initialRestoredDialogueRef.current?.characters ?? []
  );

  // Segments list for Studio view (checking each line)
  const [segments, setSegments] = useState<DialogueSegment[]>(
    () => initialRestoredDialogueRef.current?.segments ?? []
  );
  const segmentsRef = useRef<DialogueSegment[]>(segments);
  segmentsRef.current = segments;
  const [selectedSegment, setSelectedSegment] = useState<DialogueSegment | null>(null);

  // Conversion / Generation state
  const [isConverting, setIsConverting] = useState(false);
  const [isPaused, setIsPaused] = useState(false);
  const isPausedRef = useRef(false);
  const [conversionProgress, setConversionProgress] = useState<{ current: number; total: number } | null>(null);

  // Master Audio state
  const [masterAudioUrl, setMasterAudioUrl] = useState<string | null>(null);
  const [masterDurationSec, setMasterDurationSec] = useState<number>(0);
  const [isPlayingMaster, setIsPlayingMaster] = useState(false);
  const [isAssemblingMaster, setIsAssemblingMaster] = useState(false);
  const lastSegmentsSignatureRef = useRef<string>("");

  // Individual segment playback state
  const [activePlayingSegmentId, setActivePlayingSegmentId] = useState<string | null>(null);
  const [isPlayingSegment, setIsPlayingSegment] = useState(false);
  const [activeSegmentTrack, setActiveSegmentTrack] = useState<ActiveAudioTrack | null>(null);
  const segmentAudioRef = useRef<HTMLAudioElement | null>(null);

  // Cancel controller ref
  const cancelRequestedRef = useRef(false);
  const lazyBlobUrlCacheRef = useRef<Map<string, string>>(new Map());
  const pendingPauseShapeRef = useRef<Map<string, boolean>>(new Map());

  const resolveLazyBlobUrl = useCallback(async (filePath: string): Promise<string> => {
    const cached = lazyBlobUrlCacheRef.current.get(filePath);
    if (cached) return cached;
    const url = await readAudioFileBlobUrl(filePath);
    if (url) {
      lazyBlobUrlCacheRef.current.set(filePath, url);
    }
    return url;
  }, []);

  useEffect(() => {
    return () => {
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

  // Voice Selection Modal state
  const [voiceModalOpen, setVoiceModalOpen] = useState(false);
  const [selectedCharIdForVoice, setSelectedCharIdForVoice] = useState<string | null>(null);

  // Normalization and Pronunciation modals state
  const [isNormalizerOpen, setIsNormalizerOpen] = useState(false);
  const [isPronunciationModalOpen, setIsPronunciationModalOpen] = useState(false);
  const lastPronunciationRulesRef = useRef(getEffectiveRules("dialogue"));

  // ASR Quality Check state
  const inFlightValidationsRef = useRef<Set<string>>(new Set());
  const [currentAsrModel, setCurrentAsrModel] = useState<string>(() => loadSubtitleSettings().whisperModel);
  const [asrReadinessPrompt, setAsrReadinessPrompt] = useState<AsrReadinessResult | null>(null);
  const [isAsrPromptOpen, setIsAsrPromptOpen] = useState(false);
  const [pendingGenerationAction, setPendingGenerationAction] = useState<(() => void) | null>(null);
  const [isAsrReady, setIsAsrReady] = useState(true);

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

  useEffect(() => {
    let cancelled = false;
    checkAsrReadiness(currentAsrModel)
      .then((res) => {
        if (!cancelled) {
          setIsAsrReady(res.ready);
        }
      })
      .catch(() => {});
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
    if (typeof window !== "undefined") {
      window.dispatchEvent(new CustomEvent("voxlab_navigate_workspace", { detail: "transcription" }));
    }
  };

  // Helper: Stop current playing audio
  const stopSegmentAudio = useCallback(() => {
    if (segmentAudioRef.current) {
      segmentAudioRef.current.pause();
      segmentAudioRef.current.currentTime = 0;
    }
    setIsPlayingSegment(false);
    setActivePlayingSegmentId(null);
  }, []);

  useEffect(() => {
    if (!isActive) {
      stopSegmentAudio();
      setIsPlayingMaster(false);
    }
  }, [isActive, stopSegmentAudio]);

  useEffect(() => {
    saveDialogueSessionBackup({ stage, rawScript, characters, segments });
  }, [stage, rawScript, characters, segments]);

  const reconcileDialogueScratchAudio = useCallback(async () => {
    if (!isTauriRuntime()) return;
    const snapshot = segmentsRef.current;
    if (!snapshot.some((s) => s.status === "ready")) return;

    const hydrated = await hydrateDialogueSegmentsFromDisk(snapshot, {
      fileExists: (p) => checkLocalFileExists(p),
      readBlobUrl: (p) => readAudioFileBlobUrl(p),
    });

    const hydratedById = new Map(hydrated.map((s) => [s.id, s]));
    const prevPathById = new Map(snapshot.map((s) => [s.id, s.audioFilePath]));

    setSegments((curr) => {
      let anyChanged = false;
      const next = curr.map((s) => {
        const h = hydratedById.get(s.id);
        if (!h || s.status !== "ready" || s.audioFilePath !== prevPathById.get(s.id)) {
          return s;
        }
        if (
          s.status === h.status &&
          s.audioBlobUrl === h.audioBlobUrl &&
          s.audioFilePath === h.audioFilePath
        ) {
          return s;
        }
        anyChanged = true;
        return {
          ...s,
          status: h.status,
          audioBuffer: h.audioBuffer,
          audioBlobUrl: h.audioBlobUrl,
          audioFilePath: h.audioFilePath,
          durationSec: h.durationSec,
          qualityReview: h.qualityReview,
          acknowledgedAt: h.acknowledgedAt,
          acknowledgedAudioSignature: h.acknowledgedAudioSignature,
        };
      });
      if (anyChanged) {
        setMasterAudioUrl(null);
      }
      return anyChanged ? next : curr;
    });
  }, []);

  useEffect(() => {
    void reconcileDialogueScratchAudio();
    if (typeof window !== "undefined") {
      const handleScratchCleared = () => {
        setMasterAudioUrl(null);
        void reconcileDialogueScratchAudio();
      };
      window.addEventListener("voxlab_scratch_cleared", handleScratchCleared);
      return () => window.removeEventListener("voxlab_scratch_cleared", handleScratchCleared);
    }
  }, [reconcileDialogueScratchAudio]);

  // Parse script and maintain character assignments + segments preservation
  useEffect(() => {
    const parseRes = parseDialogueScript(rawScript, characters);

    // Auto-suggest default voice if not yet assigned
    const updatedChars = parseRes.characters.map((c) => {
      if (!c.voiceId && voices.length > 0) {
        const guessedGender = guessGenderFromName(c.name);
        const match = voices.find((v) =>
          guessedGender ? v.gender === guessedGender : true
        );
        return {
          ...c,
          voiceId: match?.id || voices[0].id,
        };
      }
      return c;
    });

    setCharacters(updatedChars);

    // Preserve existing segment audio buffers and quality review when text matches
    setSegments((prevSegments) => {
      const prevMap = new Map(prevSegments.map((s) => [`${s.characterName}_${s.cleanText}`, s]));

      return parseRes.segments.map((newSeg) => {
        const key = `${newSeg.characterName}_${newSeg.cleanText}`;
        const existing = prevMap.get(key);
        if (existing) {
          return {
            ...newSeg,
            status: existing.status,
            audioBuffer: existing.audioBuffer,
            audioBlobUrl: existing.audioBlobUrl,
            audioFilePath: existing.audioFilePath,
            durationSec: existing.durationSec,
            errorMessage: existing.errorMessage,
            effectiveVoiceSnapshot: existing.effectiveVoiceSnapshot,
            qualityReview: existing.qualityReview,
            acknowledgedAt: existing.acknowledgedAt,
            acknowledgedAudioSignature: existing.acknowledgedAudioSignature,
          };
        }
        return newSeg;
      });
    });

    saveDialogueWorkingScript(rawScript);
  }, [rawScript]);

  // Persist settings
  useEffect(() => {
    try {
      localStorage.setItem("voxlab_dialogue_settings", JSON.stringify(settings));
    } catch {
      // ignore
    }
  }, [settings]);

  // Handle script text change in prep stage
  const handleScriptChange = (val: string) => {
    setRawScript(val);
  };

  // Switch from prep to studio stage with explicit segmentation
  const handleSplitAndStudio = () => {
    const parseRes = parseDialogueScript(rawScript, characters);
    if (parseRes.segments.length > 0) {
      setSegments((prev) => {
        const prevMap = new Map(prev.map((s) => [`${s.characterName}_${s.cleanText}`, s]));
        return parseRes.segments.map((seg) => {
          const key = `${seg.characterName}_${seg.cleanText}`;
          const existing = prevMap.get(key);
          if (existing) {
            return {
              ...seg,
              status: existing.status,
              audioBuffer: existing.audioBuffer,
              audioBlobUrl: existing.audioBlobUrl,
              audioFilePath: existing.audioFilePath,
              durationSec: existing.durationSec,
              errorMessage: existing.errorMessage,
              effectiveVoiceSnapshot: existing.effectiveVoiceSnapshot,
              qualityReview: existing.qualityReview,
              acknowledgedAt: existing.acknowledgedAt,
              acknowledgedAudioSignature: existing.acknowledgedAudioSignature,
            };
          }
          return seg;
        });
      });
    }
    setStage("studio");
  };

  // Insert sample dialogue
  const handleUseSample = () => {
    setRawScript(SAMPLE_VIETNAMESE_DIALOGUE);
  };

  // Upload script file via drag-and-drop (.docx, .txt, .md, .srt, .vtt)
  const handleProcessScriptFile = async (file: File) => {
    try {
      const res = await loadScriptFromFile(file);
      if (res.text) {
        setRawScript(res.text);
      }
    } catch (err: any) {
      alert(`Không thể đọc tệp kịch bản: ${err?.message || err}`);
    }
  };

  const handleApplyNormalization = (normalizedText: string, _changeCount: number) => {
    setRawScript(normalizedText);
  };

  // Update global settings
  const handleUpdateSettings = (partial: Partial<DialogueGlobalSettings>) => {
    setSettings((prev) => ({ ...prev, ...partial, concurrency: 1 }));
  };

  // Character voice selection
  const handleOpenVoicePicker = (characterId: string) => {
    setSelectedCharIdForVoice(characterId);
    setVoiceModalOpen(true);
  };

  const handleSelectVoice = (voice: VoiceProfile) => {
    if (!selectedCharIdForVoice) return;
    setCharacters((prev) =>
      prev.map((c) =>
        c.id === selectedCharIdForVoice ? { ...c, voiceId: voice.id } : c
      )
    );
    setVoiceModalOpen(false);
    setSelectedCharIdForVoice(null);
  };

  // Update speed & pitch per character
  const handleUpdateCharacterSpeed = (characterId: string, speed: number) => {
    setCharacters((prev) =>
      prev.map((c) => (c.id === characterId ? { ...c, speed } : c))
    );
  };

  const handleUpdateCharacterPitch = (characterId: string, pitch: number) => {
    setCharacters((prev) =>
      prev.map((c) => (c.id === characterId ? { ...c, pitch } : c))
    );
  };

  // Synthesize single segment with real speech engine + post-TTS ASR Quality Check
  const synthesizeSegmentAudio = async (
    seg: DialogueSegment,
    chars: DialogueCharacter[],
    onProgress?: (pct: number, stage: string) => void,
    deferQc = false
  ): Promise<DialogueSegment> => {
    const char = chars.find((c) => c.id === seg.characterId);
    const speed = char?.speed ?? 1.0;
    const pitch = char?.pitch ?? 1.0;
    const volume = char?.volume ?? 1.0;

    const availableVoices = (voices && voices.length > 0) ? voices : MOCK_VOICES;
    const voiceId = char?.voiceId || availableVoices[0]?.id || "vi-VN-HoaiMyNeural";
    const matchedVoice = availableVoices.find((v) => v.id === voiceId);

    const snapshot = createEffectiveVoiceSnapshot(voiceId, availableVoices, {
      activeModel: resolveEffectiveActiveModel(matchedVoice, settings.model || "Omni Voice"),
      speed,
      pitch,
      volume,
    });

    const cleanSpeechText = stripPauseTokens(seg.cleanText || seg.rawText);
    const res = await synthesizeSpeechCore(cleanSpeechText, snapshot, {
      scope: "dialogue",
      id: `seg_${seg.id}`,
      punctuationPauses: settings.pauses,
      asrModelId: currentAsrModel,
      deferPauseShaping: true,
      skipBlobRead: true,
      onProgress,
    });

    if (deferQc) {
      pendingPauseShapeRef.current.set(seg.id, Boolean(res.majorPunctuationSplit));
      return {
        ...seg,
        status: "ready",
        durationSec: res.durationSec,
        audioBlobUrl: res.blobUrl || undefined,
        audioFilePath: res.outputPath,
        ...(typeof res.leadingSilenceMs === "number"
          ? { leadingSilenceSec: res.leadingSilenceMs / 1000 }
          : {}),
        ...(typeof res.trailingSilenceMs === "number"
          ? { trailingSilenceSec: res.trailingSilenceMs / 1000 }
          : {}),
        errorMessage: undefined,
        effectiveVoiceSnapshot: snapshot,
        acknowledgedAt: undefined,
        acknowledgedAudioSignature: undefined,
        qualityReview: undefined,
      };
    }

    pendingPauseShapeRef.current.delete(seg.id);
    const audioSig = `${res.blobUrl || res.outputPath}::${res.durationSec}`;
    const checkingSeg: DialogueSegment = {
      ...seg,
      status: "ready",
      durationSec: res.durationSec,
      audioBlobUrl: res.blobUrl,
      audioFilePath: res.outputPath,
      ...(typeof res.leadingSilenceMs === "number"
        ? { leadingSilenceSec: res.leadingSilenceMs / 1000 }
        : {}),
      ...(typeof res.trailingSilenceMs === "number"
        ? { trailingSilenceSec: res.trailingSilenceMs / 1000 }
        : {}),
      errorMessage: undefined,
      effectiveVoiceSnapshot: snapshot,
      qualityReview: {
        status: "checking",
        summary: "Đang kiểm tra...",
        issues: [],
        checkedAt: Date.now(),
        audioPath: res.outputPath,
        text: seg.cleanText || seg.rawText,
        validatorVersion: QUALITY_VALIDATOR_VERSION,
        asrModelId: currentAsrModel,
        audioSignature: audioSig,
      },
      acknowledgedAt: undefined,
      acknowledgedAudioSignature: undefined,
    };

    // Update immediately so UI shows WAV is ready and ASR inspection is running
    setSegments((prev) =>
      prev.map((s) => (s.id === seg.id ? checkingSeg : s))
    );

    try {
      const fused = await shapeAndValidateChunkAudioQuality(checkingSeg, {
        language: snapshot.language,
        speed: snapshot.speed,
        asrModelId: currentAsrModel,
        projectId: "dialogue",
        punctuationPauses: settings.pauses,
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
          : checkingSeg.durationSec;
      const nextLeadSec =
        typeof fused.leadingSilenceMs === "number"
          ? fused.leadingSilenceMs / 1000
          : checkingSeg.leadingSilenceSec;
      const nextTrailSec =
        typeof fused.trailingSilenceMs === "number"
          ? fused.trailingSilenceMs / 1000
          : checkingSeg.trailingSilenceSec;
      const resolvedUrl =
        res.blobUrl ||
        (res.outputPath ? await resolveLazyBlobUrl(res.outputPath).catch(() => "") : "");
      const postShapeSeg: DialogueSegment = {
        ...checkingSeg,
        durationSec: nextDuration,
        audioBlobUrl: resolvedUrl,
        ...(typeof nextLeadSec === "number" ? { leadingSilenceSec: nextLeadSec } : {}),
        ...(typeof nextTrailSec === "number" ? { trailingSilenceSec: nextTrailSec } : {}),
      };
      const finalSig = getChunkAudioSignature(postShapeSeg);
      const finalReview = { ...fused.review, audioSignature: finalSig };
      const readySeg: DialogueSegment = { ...postShapeSeg, qualityReview: finalReview };
      setSegments((prev) =>
        prev.map((s) =>
          s.id === seg.id &&
          s.status === "ready" &&
          (s.cleanText || s.rawText) === (checkingSeg.cleanText || checkingSeg.rawText) &&
          getChunkAudioSignature(s) === audioSig
            ? {
                ...s,
                durationSec: nextDuration,
                audioBlobUrl: resolvedUrl || s.audioBlobUrl,
                ...(typeof nextLeadSec === "number" ? { leadingSilenceSec: nextLeadSec } : {}),
                ...(typeof nextTrailSec === "number" ? { trailingSilenceSec: nextTrailSec } : {}),
                qualityReview: finalReview,
              }
            : s
        )
      );
      return readySeg;
    } catch (qErr: any) {
      console.warn("Dialogue segment quality validation error:", qErr);
      const fallbackReview: NonNullable<DialogueSegment["qualityReview"]> = {
        status: "unverified",
        summary: `Chưa kiểm chứng (${qErr?.message || "lỗi hậu kiểm"})`,
        issues: [],
        checkedAt: Date.now(),
        audioPath: res.outputPath,
        text: seg.cleanText || seg.rawText,
        validatorVersion: QUALITY_VALIDATOR_VERSION,
        asrModelId: currentAsrModel,
        audioSignature: audioSig,
      };
      setSegments((prev) =>
        prev.map((s) =>
          s.id === seg.id &&
          s.status === "ready" &&
          (s.cleanText || s.rawText) === (checkingSeg.cleanText || checkingSeg.rawText) &&
          getChunkAudioSignature(s) === audioSig
            ? { ...s, qualityReview: fallbackReview }
            : s
        )
      );
      return {
        ...checkingSeg,
        qualityReview: fallbackReview,
      };
    }
  };

  // Automated Background Quality Validation for Outdated / Unvalidated Segments
  useEffect(() => {
    if (isConverting) return;
    if (!isAsrReady) return;
    if (inFlightValidationsRef.current.size > 0) return;
    if (segments.some((s) => s.qualityReview?.status === "checking")) return;

    const outdatedSeg = pickNextOutdatedChunk(
      segments,
      inFlightValidationsRef.current,
      currentAsrModel,
      isAsrReady
    );

    if (!outdatedSeg) return;

    const audioSig = getChunkAudioSignature(outdatedSeg);
    if (!audioSig) return;
    const inFlightKey = `${audioSig}::${currentAsrModel}`;

    inFlightValidationsRef.current.add(inFlightKey);

    setSegments((prev) =>
      prev.map((s) =>
        s.id === outdatedSeg.id &&
        s.status === "ready" &&
        (s.cleanText || s.rawText) === (outdatedSeg.cleanText || outdatedSeg.rawText) &&
        getChunkAudioSignature(s) === audioSig
          ? {
              ...s,
              qualityReview: {
                status: "checking",
                issues: s.qualityReview?.issues || [],
                metrics: s.qualityReview?.metrics,
                summary: "Đang kiểm tra...",
                checkedAt: Date.now(),
                audioPath: s.audioFilePath,
                text: s.cleanText || s.rawText,
                validatorVersion: QUALITY_VALIDATOR_VERSION,
                asrModelId: currentAsrModel,
                audioSignature: audioSig,
                retryCount: s.qualityReview?.retryCount,
              },
            }
          : s
      )
    );

    const runAutoValidation = async () => {
      try {
        const lang = outdatedSeg.effectiveVoiceSnapshot?.language;
        const speed = outdatedSeg.effectiveVoiceSnapshot?.speed;
        const needsDeferredShape = pendingPauseShapeRef.current.has(outdatedSeg.id);
        const majorAlreadySplit = pendingPauseShapeRef.current.get(outdatedSeg.id) ?? false;
        pendingPauseShapeRef.current.delete(outdatedSeg.id);

        let rawReview: Awaited<ReturnType<typeof validateChunkAudioQuality>>;
        let nextDuration = outdatedSeg.durationSec;
        let nextLeadSec = outdatedSeg.leadingSilenceSec;
        let nextTrailSec = outdatedSeg.trailingSilenceSec;

        if (needsDeferredShape && outdatedSeg.audioFilePath) {
          const fused = await shapeAndValidateChunkAudioQuality(outdatedSeg, {
            language: lang,
            speed,
            asrModelId: currentAsrModel,
            projectId: "dialogue",
            punctuationPauses: settings.pauses,
            majorAlreadySplit,
          });
          if (fused.shaped && outdatedSeg.audioFilePath) {
            const oldUrl = lazyBlobUrlCacheRef.current.get(outdatedSeg.audioFilePath);
            if (oldUrl) {
              try {
                URL.revokeObjectURL(oldUrl);
              } catch {
                // ignore
              }
              lazyBlobUrlCacheRef.current.delete(outdatedSeg.audioFilePath);
            }
          }
          if (typeof fused.durationSec === "number" && fused.durationSec > 0) {
            nextDuration = fused.durationSec;
          }
          if (typeof fused.leadingSilenceMs === "number") {
            nextLeadSec = fused.leadingSilenceMs / 1000;
          }
          if (typeof fused.trailingSilenceMs === "number") {
            nextTrailSec = fused.trailingSilenceMs / 1000;
          }
          rawReview = fused.review;
        } else {
          rawReview = await validateChunkAudioQuality(
            outdatedSeg,
            lang,
            undefined,
            speed,
            currentAsrModel,
            "dialogue"
          );
        }

        const updatedSig = getChunkAudioSignature({ ...outdatedSeg, durationSec: nextDuration });
        const review = resolveAutoRevalidatedReview(
          outdatedSeg.qualityReview,
          { ...rawReview, audioSignature: updatedSig },
          currentAsrModel,
          updatedSig
        );

        inFlightValidationsRef.current.delete(inFlightKey);

        setSegments((prev) =>
          prev.map((s) => {
            if (
              s.id === outdatedSeg.id &&
              s.status === "ready" &&
              (s.cleanText || s.rawText) === (outdatedSeg.cleanText || outdatedSeg.rawText) &&
              getChunkAudioSignature(s) === audioSig
            ) {
              return {
                ...s,
                durationSec: nextDuration,
                ...(typeof nextLeadSec === "number" ? { leadingSilenceSec: nextLeadSec } : {}),
                ...(typeof nextTrailSec === "number" ? { trailingSilenceSec: nextTrailSec } : {}),
                qualityReview: review,
              };
            }
            return s;
          })
        );
      } catch (err: any) {
        console.warn(`[DialogueWorkspace] Auto-validation failed for segment ${outdatedSeg.id}:`, err);
        inFlightValidationsRef.current.delete(inFlightKey);
        setSegments((prev) =>
          prev.map((s) => {
            if (
              s.id === outdatedSeg.id &&
              s.status === "ready" &&
              (s.cleanText || s.rawText) === (outdatedSeg.cleanText || outdatedSeg.rawText) &&
              getChunkAudioSignature(s) === audioSig
            ) {
              return {
                ...s,
                qualityReview: {
                  status: "unverified",
                  summary: `Chưa kiểm chứng (${err?.message || "lỗi kiểm tra"})`,
                  issues: [],
                  checkedAt: Date.now(),
                  audioPath: s.audioFilePath,
                  text: s.cleanText || s.rawText,
                  validatorVersion: QUALITY_VALIDATOR_VERSION,
                  asrModelId: currentAsrModel,
                  audioSignature: audioSig,
                  retryCount: (s.qualityReview?.retryCount ?? outdatedSeg.qualityReview?.retryCount ?? 0) + 1,
                },
              };
            }
            return s;
          })
        );
      } finally {
        inFlightValidationsRef.current.delete(inFlightKey);
      }
    };

    runAutoValidation();
  }, [segments, isConverting, currentAsrModel, isAsrReady]);

  // Reassembles master audio from current ready segments
  const updateMasterAssembly = async (currentSegments: DialogueSegment[]) => {
    const readySegs = currentSegments.filter(
      (s) => s.status === "ready" && (!!s.audioFilePath || !!s.audioBlobUrl || !!s.audioBuffer)
    );
    if (readySegs.length === 0) return;

    const plan = calculateDialogueTimeline(currentSegments, settings);
    const ai = await getSharedAiServices();

    if (ai && readySegs.length === currentSegments.length && readySegs.every((s) => !!s.audioFilePath)) {
      try {
        const masterPath = await ai.scratchPath("dialogue", "dialogue_master_preview.wav");
        const inputs = currentSegments.map((seg, i) => ({
          path: seg.audioFilePath!,
          gapAfterMs: Math.round((plan.timeline[i]?.pauseAfterSec ?? 0) * 1000),
        }));
        const assembleRes = await ai.assemble({
          inputs,
          outputPath: masterPath,
          format: "wav",
          mode: "sequential",
          punctuationPauses: settings.pauses,
        });
        const url = await readAudioFileBlobUrl(assembleRes.outputPath);
        setMasterAudioUrl(url);
        setMasterDurationSec(assembleRes.durationSec);
      } catch (assembleErr) {
        console.warn("Direct master assemble error:", assembleErr);
        const assembly = assembleMasterAudioBuffer(currentSegments, settings, 44100);
        const url = URL.createObjectURL(assembly.blob);
        setMasterAudioUrl(url);
        setMasterDurationSec(assembly.totalDurationSec);
      }
    } else {
      const assembly = assembleMasterAudioBuffer(currentSegments, settings, 44100);
      const url = URL.createObjectURL(assembly.blob);
      setMasterAudioUrl(url);
      setMasterDurationSec(assembly.totalDurationSec);
    }
  };

  // Re-assemble master audio & sync SRT when pause or volume settings change without re-running TTS
  const prevSettingsRef = useRef({
    turnPauseMinSec: settings.turnPauseMinSec,
    turnPauseMaxSec: settings.turnPauseMaxSec,
    sameSpeakerPauseSec: settings.sameSpeakerPauseSec,
    masterVolume: settings.masterVolume,
    exportSrt: settings.exportSrt,
  });

  useEffect(() => {
    const prev = prevSettingsRef.current;
    const hasPauseOrVolumeChanged =
      prev.turnPauseMinSec !== settings.turnPauseMinSec ||
      prev.turnPauseMaxSec !== settings.turnPauseMaxSec ||
      prev.sameSpeakerPauseSec !== settings.sameSpeakerPauseSec ||
      prev.masterVolume !== settings.masterVolume ||
      prev.exportSrt !== settings.exportSrt;

    if (hasPauseOrVolumeChanged) {
      prevSettingsRef.current = {
        turnPauseMinSec: settings.turnPauseMinSec,
        turnPauseMaxSec: settings.turnPauseMaxSec,
        sameSpeakerPauseSec: settings.sameSpeakerPauseSec,
        masterVolume: settings.masterVolume,
        exportSrt: settings.exportSrt,
      };

      const readySegs = segments.filter(
        (s) => s.status === "ready" && (!!s.audioFilePath || !!s.audioBuffer)
      );
      if (readySegs.length > 0 && !isConverting) {
        updateMasterAssembly(segments);
      }
    }
  }, [
    settings.turnPauseMinSec,
    settings.turnPauseMaxSec,
    settings.sameSpeakerPauseSec,
    settings.masterVolume,
    settings.exportSrt,
    segments,
    isConverting,
  ]);

  // Play/Pause single segment audio
  const handlePlaySegment = async (seg: DialogueSegment) => {
    // If this segment is already active, toggle play/pause
    if (activePlayingSegmentId === seg.id) {
      setIsPlayingSegment((prev) => !prev);
      return;
    }

    // Stop master audio if playing
    if (isPlayingMaster) {
      setIsPlayingMaster(false);
    }

    let targetBlobUrl = seg.audioBlobUrl;
    let currentSeg = seg;

    if (!targetBlobUrl && seg.audioFilePath && seg.status === "ready") {
      try {
        targetBlobUrl = await resolveLazyBlobUrl(seg.audioFilePath);
      } catch {
        // fallback below if read failed
      }
    }

    // Synthesize on the fly if not ready yet
    if (!targetBlobUrl || !seg.audioFilePath || seg.status !== "ready") {
      try {
        setSegments((prev) =>
          prev.map((s) => (s.id === seg.id ? { ...s, status: "generating", errorMessage: undefined } : s))
        );
        currentSeg = await synthesizeSegmentAudio(seg, characters);
        targetBlobUrl = currentSeg.audioBlobUrl;
        setSegments((prev) =>
          prev.map((s) => (s.id === seg.id ? currentSeg : s))
        );
      } catch (err: any) {
        console.error("Single segment synthesis error:", err);
        setSegments((prev) =>
          prev.map((s) =>
            s.id === seg.id ? { ...s, status: "failed", errorMessage: String(err?.message || err) } : s
          )
        );
        alert(`Lỗi khi tạo giọng cho lượt thoại: ${err?.message || err}`);
        return;
      }
    }

    const char = characters.find((c) => c.id === currentSeg.characterId);
    const voice = voices.find((v) => v.id === char?.voiceId);
    const speakerName = voice?.name || currentSeg.characterName || "Giọng đọc";
    const track: ActiveAudioTrack = {
      id: `seg_${currentSeg.id}`,
      chunkIndex: currentSeg.index,
      voiceName: speakerName,
      title: `Câu ${currentSeg.index < 10 ? `0${currentSeg.index}` : currentSeg.index} · [${currentSeg.characterName}]`,
      durationSec: currentSeg.durationSec || 4.2,
      audioUrl: targetBlobUrl,
      audioFilePath: currentSeg.audioFilePath,
      text: currentSeg.cleanText || currentSeg.rawText,
    };

    setActiveSegmentTrack(track);
    setActivePlayingSegmentId(currentSeg.id);
    setIsPlayingSegment(true);
  };

  // Regenerate a single segment (Section 9 parity with TTS chunk regenerate)
  const handleRegenerateSegment = async (segmentId: string) => {
    const readiness = await checkAsrReadiness(currentAsrModel);
    if (!readiness.ready) {
      setAsrReadinessPrompt(readiness);
      setIsAsrPromptOpen(true);
      setPendingGenerationAction(() => () => handleRegenerateSegment(segmentId));
      return;
    }

    stopSegmentAudio();
    setSegments((prev) =>
      prev.map((s) =>
        s.id === segmentId ? { ...s, status: "generating", errorMessage: undefined } : s
      )
    );

    try {
      const target = segments.find((s) => s.id === segmentId);
      if (!target) return;

      const synthesized = await synthesizeSegmentAudio(target, characters);

      const nextSegments = segments.map((s) =>
        s.id === segmentId ? synthesized : s
      );
      setSegments(nextSegments);

      // Reassemble master audio if ready segments exist
      const readySegs = nextSegments.filter((s) => s.status === "ready" && s.audioFilePath);
      if (readySegs.length > 0) {
        await updateMasterAssembly(nextSegments);
      }
    } catch (err: any) {
      setSegments((prev) =>
        prev.map((s) =>
          s.id === segmentId
            ? { ...s, status: "failed", errorMessage: String(err?.message || err) }
            : s
        )
      );
      alert(`Lỗi khi tạo lại lượt thoại: ${err?.message || err}`);
    }
  };

  // Inline editing of segment text (marks it as modified and syncs back to rawScript)
  const handleSegmentTextChange = (segmentId: string, newText: string) => {
    setSegments((prev) => {
      const updated = prev.map((s) =>
        s.id === segmentId
          ? {
              ...s,
              rawText: newText,
              cleanText: stripStageDirections(newText),
              status: "modified" as const,
              qualityReview: undefined,
              acknowledgedAudioSignature: undefined,
            }
          : s
      );

      // Reconstruct rawScript preserving speakers
      const reconstructed = updated
        .map((s) => `[${s.characterName}]: ${s.rawText}`)
        .join("\n\n");
      setRawScript(reconstructed);
      saveDialogueWorkingScript(reconstructed);

      return updated;
    });
  };

  const qualityStats = useMemo(() => countChunkQualityIssues(segments), [segments]);

  // Batch regenerate invalid (modified or failed or QC error) segments
  const invalidSegments = useMemo(() => {
    return segments.filter(
      (s) => s.status === "modified" || isChunkError(s)
    );
  }, [segments]);

  const handleRegenerateInvalidSegments = async () => {
    if (invalidSegments.length === 0 || isConverting) return;
    await handleConvertDialogue(invalidSegments.map((s) => s.id));
  };

  const handleRegenerateErrorSegments = async () => {
    if (qualityStats.errorChunks.length === 0 || isConverting) return;
    await handleConvertDialogue(qualityStats.errorChunks.map((s) => s.id));
  };

  const handleRegenerateWarningSegments = async () => {
    if (qualityStats.warningChunks.length === 0 || isConverting) return;
    await handleConvertDialogue(qualityStats.warningChunks.map((s) => s.id));
  };

  // Full Synthesis & Master Assembly Workflow
  const handleConvertDialogue = async (targetSegmentIds?: string[]) => {
    if (isConverting) return;

    const readiness = await checkAsrReadiness(currentAsrModel);
    if (!readiness.ready) {
      setAsrReadinessPrompt(readiness);
      setIsAsrPromptOpen(true);
      setPendingGenerationAction(() => () => handleConvertDialogue(targetSegmentIds));
      return;
    }

    stopSegmentAudio();
    cancelRequestedRef.current = false;

    // Ensure segments are parsed
    const currentSegments = segments.length > 0 ? segments : parseDialogueScript(rawScript, characters).segments;
    if (currentSegments.length === 0) {
      alert("Kịch bản chưa có câu thoại nào. Hãy nhập theo định dạng [Tên]: Lời thoại.");
      return;
    }

    const toProcess = targetSegmentIds
      ? currentSegments.filter((s) => targetSegmentIds.includes(s.id))
      : currentSegments;

    setIsConverting(true);
    setIsPaused(false);
    isPausedRef.current = false;
    setConversionProgress({ current: 0, total: toProcess.length });

    try {
      let updatedSegments = [...currentSegments];
      const deferQc = toProcess.length > 1;
      const synthesizedIds: string[] = [];

      const orderedIndices = groupIndicesByKey(toProcess, (seg) => {
        const char = characters.find((c) => c.id === seg.characterId);
        const availableVoices = voices && voices.length > 0 ? voices : MOCK_VOICES;
        const voiceId = char?.voiceId || availableVoices[0]?.id || "vi-VN-HoaiMyNeural";
        const matchedVoice = availableVoices.find((v) => v.id === voiceId);
        if (matchedVoice?.provider === "edge" || matchedVoice?.provider === "google_translate") {
          return `online:${matchedVoice.provider}`;
        }
        return `local:${resolveEffectiveActiveModel(matchedVoice, settings.model || "Omni Voice")}`;
      });

      for (let step = 0; step < orderedIndices.length; step++) {
        while (isPausedRef.current && !cancelRequestedRef.current) {
          await new Promise((resolve) => setTimeout(resolve, 200));
        }
        if (cancelRequestedRef.current) break;

        const seg = toProcess[orderedIndices[step]];
        setConversionProgress({ current: step + 1, total: orderedIndices.length });

        // Mark segment as generating
        setSegments((prev) =>
          prev.map((s) => (s.id === seg.id ? { ...s, status: "generating" } : s))
        );

        const synthesized = await synthesizeSegmentAudio(seg, characters, undefined, deferQc);
        synthesizedIds.push(seg.id);

        updatedSegments = updatedSegments.map((s) =>
          s.id === seg.id ? synthesized : s
        );
        setSegments(updatedSegments);
      }

      if (!cancelRequestedRef.current && deferQc && synthesizedIds.length > 0) {
        const synthIdSet = new Set(synthesizedIds);
        for (let i = 0; i < updatedSegments.length; i++) {
          while (isPausedRef.current && !cancelRequestedRef.current) {
            await new Promise((resolve) => setTimeout(resolve, 200));
          }
          if (cancelRequestedRef.current) break;

          const seg = updatedSegments[i];
          if (!synthIdSet.has(seg.id) || seg.status !== "ready" || !seg.audioFilePath) continue;

          const majorAlreadySplit = pendingPauseShapeRef.current.get(seg.id) ?? false;
          pendingPauseShapeRef.current.delete(seg.id);
          const checkingSeg: DialogueSegment = {
            ...seg,
            qualityReview: {
              status: "checking",
              summary: "Đang hậu kiểm Whisper...",
              issues: [],
              checkedAt: Date.now(),
              audioPath: seg.audioFilePath,
              text: seg.cleanText || seg.rawText,
              validatorVersion: QUALITY_VALIDATOR_VERSION,
              asrModelId: currentAsrModel,
              audioSignature: getChunkAudioSignature(seg),
            },
          };
          updatedSegments[i] = checkingSeg;
          setSegments([...updatedSegments]);

          try {
            const fused = await shapeAndValidateChunkAudioQuality(checkingSeg, {
              language: seg.effectiveVoiceSnapshot?.language,
              speed: seg.effectiveVoiceSnapshot?.speed,
              asrModelId: currentAsrModel,
              projectId: "dialogue",
              punctuationPauses: settings.pauses,
              majorAlreadySplit,
            });
            if (fused.shaped && seg.audioFilePath) {
              const oldUrl = lazyBlobUrlCacheRef.current.get(seg.audioFilePath);
              if (oldUrl) {
                try {
                  URL.revokeObjectURL(oldUrl);
                } catch {
                  // ignore
                }
                lazyBlobUrlCacheRef.current.delete(seg.audioFilePath);
              }
            }
            const nextDuration =
              typeof fused.durationSec === "number" && fused.durationSec > 0
                ? fused.durationSec
                : seg.durationSec;
            const nextLeadSec =
              typeof fused.leadingSilenceMs === "number"
                ? fused.leadingSilenceMs / 1000
                : seg.leadingSilenceSec;
            const nextTrailSec =
              typeof fused.trailingSilenceMs === "number"
                ? fused.trailingSilenceMs / 1000
                : seg.trailingSilenceSec;
            const nextSegBase: DialogueSegment = {
              ...seg,
              durationSec: nextDuration,
              ...(typeof nextLeadSec === "number" ? { leadingSilenceSec: nextLeadSec } : {}),
              ...(typeof nextTrailSec === "number" ? { trailingSilenceSec: nextTrailSec } : {}),
            };
            const finalSig = getChunkAudioSignature(nextSegBase);
            updatedSegments[i] = {
              ...nextSegBase,
              qualityReview: { ...fused.review, audioSignature: finalSig },
            };
            setSegments([...updatedSegments]);
          } catch (qErr: any) {
            updatedSegments[i] = {
              ...seg,
              qualityReview: {
                status: "unverified",
                summary: `Chưa kiểm chứng (${qErr?.message || "lỗi hậu kiểm"})`,
                issues: [],
                checkedAt: Date.now(),
                audioPath: seg.audioFilePath,
                text: seg.cleanText || seg.rawText,
                validatorVersion: QUALITY_VALIDATOR_VERSION,
                asrModelId: currentAsrModel,
                audioSignature: getChunkAudioSignature(seg),
              },
            };
            setSegments([...updatedSegments]);
          }
        }
      }

      if (!cancelRequestedRef.current) {
        await updateMasterAssembly(updatedSegments);
        setActiveSegmentTrack(null);
        setIsPlayingSegment(false);
        setActivePlayingSegmentId(null);
        setIsPlayingMaster(true);
        // Automatically switch to studio stage so user can check each segment
        setStage("studio");
      }
    } catch (err: any) {
      alert(`Lỗi khi tạo audio hội thoại: ${err?.message || err}`);
    } finally {
      setIsConverting(false);
      setIsPaused(false);
      isPausedRef.current = false;
      setConversionProgress(null);
    }
  };

  const handleTogglePause = () => {
    setIsPaused((prev) => {
      const next = !prev;
      isPausedRef.current = next;
      return next;
    });
  };

  const handleCancelConverting = () => {
    cancelRequestedRef.current = true;
    isPausedRef.current = false;
    setIsPaused(false);
    setIsConverting(false);
    setConversionProgress(null);
  };

  // Export Dialogue Master Audio with Native Dialog & Sidecar on-disk assembly
  const handleExportDialogueAudio = async () => {
    const readySegs = segments.filter((s) => s.status === "ready" && s.audioFilePath);
    if (readySegs.length === 0) {
      alert("Chưa có lượt thoại nào hoàn tất để xuất audio. Vui lòng bấm 'Tạo Audio Hội Thoại' trước.");
      return;
    }

    try {
      let chosenPath: string | null = null;
      if (typeof window !== "undefined" && (window as any).__TAURI_INTERNALS__) {
        try {
          const { save } = await import("@tauri-apps/plugin-dialog");
          chosenPath = await save({
            defaultPath: buildDefaultExportPath("VoxLab_HoiThoai_Master.wav"),
            filters: [
              { name: "Audio WAV (*.wav)", extensions: ["wav"] },
              { name: "Audio MP3 (*.mp3)", extensions: ["mp3"] },
              { name: "Tất cả các tệp (*.*)", extensions: ["*"] },
            ],
          });
          if (!chosenPath) return;
          saveLastExportDirFromFilePath(chosenPath);
        } catch (dialogErr) {
          console.warn("Tauri save dialog error:", dialogErr);
        }
      }

      const plan = calculateDialogueTimeline(readySegs, settings);
      const ai = await getSharedAiServices();

      if (chosenPath && (ai || !chosenPath.toLowerCase().endsWith(".mp3"))) {
        const isMp3 = chosenPath.toLowerCase().endsWith(".mp3");
        let exportedSrtPath: string | null = null;
        let exportedSrtContent: string | undefined;
        const concatInputs = readySegs.map((seg, i) => ({
          path: seg.audioFilePath!,
          gapAfterMs: Math.round((plan.timeline[i]?.pauseAfterSec ?? 0) * 1000),
        }));
        const fastWav = !isMp3 ? await concatPcmWavsFast(concatInputs, chosenPath) : null;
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
            punctuationPauses: settings.pauses,
          });
        }

        if (settings.exportSrt) {
          try {
            const subtitleSettings = loadSubtitleSettings();
            const srt = await exportAlignedDialogueSrt({
              timeline: plan.timeline,
              assembledSegments: fastWav?.segments || assembleRes?.segments,
              masterAudioPath: chosenPath,
              ai,
              aspectRatio: subtitleSettings.aspectRatio,
              maxLines: subtitleSettings.maxLines,
            });
            const srtPath = chosenPath.replace(/\.(wav|mp3)$/i, ".srt");
            exportedSrtPath = srtPath;
            exportedSrtContent = srt;
            const { invoke } = await import("@tauri-apps/api/core");
            await invoke("fs_write_text", {
              path: srtPath,
              content: srt,
            });
          } catch (err: any) {
            console.error("SRT export error:", err);
          }
        }

        try {
          const exportFileName = chosenPath.split(/[\\/]/).pop() || "VoxLab_HoiThoai_Master.wav";
          recordCompletedJobToHistory({
            title: exportFileName,
            category: "dialogue",
            isBatch: false,
            tasks: exportedSrtPath ? ["dialogue", "transcription"] : ["dialogue"],
            durationSec: fastWav?.durationSec ?? plan.totalDurationSec,
            chunkCount: readySegs.length,
            artifacts: [
              {
                filePath: chosenPath,
                type: "audio",
                task: "dialogue",
                label: `Audio Hội thoại Phân vai (${characters.length} nhân vật)`,
                audioDurationSec: fastWav?.durationSec ?? plan.totalDurationSec,
              },
              ...(exportedSrtPath
                ? [
                    {
                      filePath: exportedSrtPath,
                      type: "subtitle" as const,
                      task: "transcription" as const,
                      label: "Phụ đề Hội thoại đồng bộ (.SRT)",
                      subtitleContent: exportedSrtContent,
                      isTimelineSynced: true,
                    },
                  ]
                : []),
            ],
          });
        } catch (histErr) {
          console.warn("Could not record dialogue export to history:", histErr);
        }

        alert(`Đã xuất file âm thanh hội thoại thành công:\n${chosenPath}`);
        return;
      }

      // Browser fallback
      if (masterAudioUrl) {
        const resp = await fetch(masterAudioUrl);
        const blob = await resp.blob();
        downloadAudioBlob(blob, "VoxLab_HoiThoai_Master.wav");
      } else {
        const assembly = assembleMasterAudioBuffer(readySegs, settings, 44100);
        downloadAudioBlob(assembly.blob, "VoxLab_HoiThoai_Master.wav");
      }

      if (settings.exportSrt) {
        const subtitleSettings = loadSubtitleSettings();
        const srt = generateDialogueSrt(plan.timeline, {
          aspectRatio: subtitleSettings.aspectRatio,
          maxLines: subtitleSettings.maxLines,
        });
        downloadTextFile(srt, "VoxLab_HoiThoai_PhuDe.srt");
      }
    } catch (err: any) {
      console.error("Dialogue export error:", err);
      alert(`Lỗi khi xuất audio hội thoại: ${err?.message || err}`);
    }
  };

  // Master audio full preview handler (stitched continuous dialogue across all segments)
  const handlePreviewMasterAudio = async () => {
    if (isConverting || isAssemblingMaster) return;

    if (isPlayingMaster) {
      setIsPlayingMaster(false);
      return;
    }

    // Stop single segment audio playback if active
    stopSegmentAudio();
    setActiveSegmentTrack(null);

    const readySegs = segments.filter(
      (s) => s.status === "ready" && (!!s.audioFilePath || !!s.audioBlobUrl || !!s.audioBuffer)
    );
    if (readySegs.length === 0) {
      alert("Chưa có lượt thoại nào hoàn thành để nghe thử. Vui lòng bấm 'Tạo Audio Hội Thoại' trước.");
      return;
    }

    // Invalidate cached master audio if ready segments changed
    const currentSig = readySegs
      .map((s) => `${s.id}_${s.status}_${s.audioFilePath || s.audioBlobUrl || ""}_${s.durationSec}`)
      .join("|");
    if (lastSegmentsSignatureRef.current !== currentSig) {
      lastSegmentsSignatureRef.current = currentSig;
      setMasterAudioUrl(null);
    }

    try {
      setIsAssemblingMaster(true);
      if (!masterAudioUrl || lastSegmentsSignatureRef.current !== currentSig) {
        lastSegmentsSignatureRef.current = currentSig;
        await updateMasterAssembly(segments);
      }
      setIsPlayingMaster(true);
    } catch (err: any) {
      console.error("Preview dialogue master audio error:", err);
      alert(`Lỗi khi ghép audio nghe thử: ${err?.message || err}`);
    } finally {
      setIsAssemblingMaster(false);
    }
  };

  // Calculate stats for editor
  const stats = useMemo(() => {
    const trimmed = rawScript.trim();
    const wordCount = trimmed ? trimmed.split(/\s+/).length : 0;
    const charCount = rawScript.length;
    return { wordCount, charCount };
  }, [rawScript]);

  // Master audio track for BottomAudioPlayer
  const masterTrack = useMemo(() => {
    if (!masterAudioUrl) return null;
    const readySegs = segments.filter((s) => s.status === "ready");
    const isAllReady = readySegs.length === segments.length && segments.length > 0;
    const title = isAllReady
      ? "Toàn bộ bài hội thoại (Master)"
      : `Toàn bộ đoạn đã tạo (${readySegs.length}/${segments.length})`;

    return {
      id: "dialogue_master_track",
      title,
      voiceName: `${characters.length} nhân vật`,
      durationSec: masterDurationSec,
      audioUrl: masterAudioUrl,
    };
  }, [masterAudioUrl, masterDurationSec, characters.length, segments]);

  return (
    <div className="flex-1 flex flex-col h-full overflow-hidden bg-background">
      {/* Top Header Bar matching TTS Workspace */}
      <div className="h-12 border-b border-borderDefault bg-panel px-3.5 flex items-center justify-between flex-shrink-0 overflow-x-auto gap-2">
        <div className="flex items-center gap-2 flex-shrink-0">
          {/* Stage Switcher: Soạn thảo (Prep) vs Tạo giọng (Studio) */}
          <div className="inline-flex bg-surface2 rounded-lg p-0.5 border border-borderDefault/60 text-xs flex-shrink-0">
            <button
              type="button"
              onClick={() => setStage("prep")}
              className={`px-3 py-1 rounded-md font-medium transition-all whitespace-nowrap cursor-pointer ${
                stage === "prep"
                  ? "bg-surface1 text-textPrimary font-semibold shadow-2xs"
                  : "text-textSecondary hover:text-textPrimary"
              }`}
            >
              Soạn thảo
            </button>
            <button
              type="button"
              onClick={handleSplitAndStudio}
              className={`px-3 py-1 rounded-md font-medium transition-all whitespace-nowrap cursor-pointer ${
                stage === "studio"
                  ? "bg-surface1 text-textPrimary font-semibold shadow-2xs"
                  : "text-textSecondary hover:text-textPrimary"
              }`}
            >
              Tạo giọng
            </button>
          </div>
        </div>

        {/* Action Button Based On Stage */}
        <div className="flex items-center gap-2 flex-shrink-0">
          {stage === "prep" ? (
            rawScript.trim().length > 0 && (
              <button
                type="button"
                onClick={handleSplitAndStudio}
                className="flex items-center gap-1.5 px-3 py-1.5 bg-accent hover:bg-accentHover text-white rounded-lg text-xs font-semibold shadow-xs transition-colors whitespace-nowrap cursor-pointer"
              >
                <span>Chuyển sang tạo giọng</span>
                <ArrowRight className="w-3.5 h-3.5" />
              </button>
            )
          ) : (
            <div className="flex items-center gap-2 flex-shrink-0">
              {/* Preview Master Audio Button */}
              <button
                type="button"
                onClick={handlePreviewMasterAudio}
                disabled={segments.length === 0 || isConverting || isAssemblingMaster}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold shadow-xs transition-colors whitespace-nowrap cursor-pointer ${
                  isPlayingMaster
                    ? "bg-accent text-white shadow-2xs"
                    : "bg-surface2 hover:bg-surface3 text-textPrimary hover:text-accent border border-borderDefault hover:border-accent/40"
                } disabled:opacity-50 disabled:cursor-not-allowed`}
                title="Nghe thử toàn bộ các đoạn hội thoại ghép lại thành một bản thu hoàn chỉnh"
              >
                {isAssemblingMaster ? (
                  <>
                    <RefreshCw className="w-3.5 h-3.5 animate-spin text-accent" />
                    <span>Đang ghép...</span>
                  </>
                ) : isPlayingMaster ? (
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
                disabled={isConverting || segments.length === 0}
                onClick={handleExportDialogueAudio}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold shadow-xs transition-colors whitespace-nowrap cursor-pointer ${
                  isConverting || segments.length === 0
                    ? "bg-surface2 text-textMuted cursor-not-allowed opacity-60 border border-borderDefault"
                    : "bg-surface2 hover:bg-surface3 text-textPrimary hover:text-accent border border-borderDefault hover:border-accent/40"
                }`}
                title={
                  isConverting
                    ? "Đang tạo audio, vui lòng chờ hoàn tất để ghép & xuất"
                    : "Chọn vị trí lưu và xuất file audio master"
                }
              >
                <FileAudio className="w-3.5 h-3.5 text-accent" />
                <span>{t.tts.exportAudio || "Ghép & xuất"}</span>
                {invalidSegments.length > 0 && !isConverting && (
                  <span className="w-1.5 h-1.5 rounded-full bg-warning ml-0.5" title="Có đoạn cần tạo lại trước khi xuất" />
                )}
              </button>
            </div>
          )}
        </div>
      </div>

      {/* Main Workspace Stage Shell with Sidebar */}
      <div className="flex-1 flex overflow-hidden min-h-0">
        {/* Left Center Content: Either Stage 1 (Soạn thảo) or Stage 2 (Tạo giọng) */}
        <div className="flex-1 flex flex-col overflow-hidden min-w-0">
          {stage === "prep" ? (
            /* STAGE 1: SOẠN THẢO (Prep Stage) */
            <div className="flex-1 flex flex-col p-4 space-y-3 overflow-hidden min-w-0">
              <DialogueEditor
                value={rawScript}
                onChange={handleScriptChange}
                characters={characters}
                wordCount={stats.wordCount}
                charCount={stats.charCount}
                onNormalize={() => setIsNormalizerOpen(true)}
                onOpenPronunciation={() => setIsPronunciationModalOpen(true)}
                onUseSample={handleUseSample}
                onUploadFile={handleProcessScriptFile}
                onConvert={() => handleConvertDialogue()}
                isConverting={isConverting}
              />
            </div>
          ) : (
            /* STAGE 2: TẠO GIỌNG (Studio Stage) to inspect & review each segment */
            <DialogueStudio
              segments={segments}
              characters={characters}
              voices={voices}
              selectedSegmentId={selectedSegment?.id || null}
              onSelectSegment={(seg) => setSelectedSegment(seg)}
              activePlayingSegmentId={activePlayingSegmentId}
              isPlayingSegment={isPlayingSegment}
              onPlaySegment={handlePlaySegment}
              onRegenerateSegment={handleRegenerateSegment}
              onSegmentTextChange={handleSegmentTextChange}
              onOpenVoicePickerForCharacter={handleOpenVoicePicker}
              onNavigateToPrep={() => setStage("prep")}
              onDropFile={handleProcessScriptFile}
              onRegenerateInvalid={handleRegenerateInvalidSegments}
              onRegenerateErrors={handleRegenerateErrorSegments}
              onRegenerateWarnings={handleRegenerateWarningSegments}
              isConverting={isConverting}
              bottomPlayer={
                activeSegmentTrack ? (
                  <BottomAudioPlayer
                    track={activeSegmentTrack}
                    isPlaying={isPlayingSegment}
                    onTogglePlay={() => setIsPlayingSegment((p) => !p)}
                    onClose={() => {
                      setIsPlayingSegment(false);
                      setActivePlayingSegmentId(null);
                      setActiveSegmentTrack(null);
                    }}
                    className="mx-0 mb-0"
                  />
                ) : masterTrack ? (
                  <BottomAudioPlayer
                    track={masterTrack}
                    isPlaying={isPlayingMaster}
                    onTogglePlay={() => setIsPlayingMaster((p) => !p)}
                    onClose={() => {
                      setIsPlayingMaster(false);
                      setMasterAudioUrl(null);
                    }}
                    className="mx-0 mb-0"
                  />
                ) : null
              }
            />
          )}
        </div>

        {/* Right Configuration Inspector: Only visible in studio stage (Tạo giọng), matching TTS workspace */}
        {stage === "studio" && (
          <DialogueInspector
            settings={settings}
            onUpdateSettings={handleUpdateSettings}
            characters={characters}
            voices={voices}
            onOpenVoicePicker={handleOpenVoicePicker}
            onUpdateCharacterSpeed={handleUpdateCharacterSpeed}
            onUpdateCharacterPitch={handleUpdateCharacterPitch}
            onUseSample={handleUseSample}
            onConvert={() => handleConvertDialogue()}
            isConverting={isConverting}
            isPaused={isPaused}
            onTogglePause={handleTogglePause}
            onCancel={handleCancelConverting}
            completedCount={conversionProgress?.current || 0}
            totalCount={conversionProgress?.total || segments.length || 0}
            canConvert={segments.length > 0 && characters.length > 0}
            hasGeneratedAudio={segments.some((s) => s.status === "ready" && (!!s.audioFilePath || !!s.audioBlobUrl))}
            convertTooltip={
              segments.some((s) => s.status === "ready" && (!!s.audioFilePath || !!s.audioBlobUrl))
                ? "Chạy lại toàn bộ audio hội thoại (ghi đè kết quả cũ)"
                : "Tạo audio cho toàn bộ lời thoại"
            }
          />
        )}
      </div>

      {/* Voice Selection Modal */}
      <VoiceSelectionModal
        isOpen={voiceModalOpen}
        onClose={() => {
          setVoiceModalOpen(false);
          setSelectedCharIdForVoice(null);
        }}
        voices={voices}
        activeVoiceId={
          selectedCharIdForVoice
            ? characters.find((c) => c.id === selectedCharIdForVoice)?.voiceId || ""
            : ""
        }
        onSelectVoice={handleSelectVoice}
        onNavigateToClone={onNavigateToClone}
        currentModel={settings.model}
      />

      {/* Text Normalization Modal */}
      <TextNormalizationModal
        isOpen={isNormalizerOpen}
        onClose={() => setIsNormalizerOpen(false)}
        originalText={rawScript}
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
        projectId="dialogue"
        onRulesUpdated={() => {
          const prevRules = lastPronunciationRulesRef.current;
          const nextRules = getEffectiveRules("dialogue");
          setSegments((prev) =>
            prev.map((seg) => {
              const beforeSpoken = prepareSpokenText(seg.cleanText, { rules: prevRules }).spokenText;
              const afterSpoken = prepareSpokenText(seg.cleanText, { rules: nextRules }).spokenText;
              if (beforeSpoken !== afterSpoken && seg.status === "ready") {
                return {
                  ...seg,
                  status: "modified" as const,
                  qualityReview: undefined,
                  acknowledgedAudioSignature: undefined,
                };
              }
              return seg;
            })
          );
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
