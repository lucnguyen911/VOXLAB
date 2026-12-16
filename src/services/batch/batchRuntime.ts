/**
 * Production wiring for Batch (Gate E): connects the BatchOrchestrator to the real desktop runtime.
 *
 *   file IO      → Tauri fs_* commands (atomic writes in Rust)
 *   inference    → LocalAiServices → TauriAiBackend → Rust SidecarManager → Python sidecar
 *   collisions   → output-folder listing refreshed before every step (external files are seen)
 *   durability   → queue persisted on structural changes
 *
 * Outside Tauri (browser preview / unit tests) nothing is wired and executors fail explicitly.
 */
import { BatchOrchestrator } from "./batchOrchestrator";
import { resolveJobOutputDirectory } from "./outputResolver";
import { LocalAiServices, type AiFs, type AiRuntimeSettings } from "../ai/localAiServices";
import { TauriAiBackend, isTauriRuntime } from "../ai/tauriBackend";
import { loadAiRuntimeSettings, onAiModelsChanged } from "../ai/aiRuntimeSettings";
import { loadTtsAdvancedSettings } from "../ai/ttsAdvancedSettings";
import { loadCloneVoiceRegistry } from "../ai/cloneVoiceRegistry";
import { resolveUnifiedVoiceReference, ensurePresetVoiceSamples } from "../ai/presetVoiceRegistry";
import { getAppDataDir } from "../storage/tauriFsBridge";
import { ensureGeminiKeyStoreInitialized, geminiKeyPool } from "../translation";
import { extractTextFromDocxBytes } from "../document/scriptLoader";

async function invoke<T>(cmd: string, args: Record<string, unknown>): Promise<T> {
  const core = await import("@tauri-apps/api/core");
  return core.invoke<T>(cmd, args);
}

export const tauriAiFs: AiFs = {
  readText: (path) => invoke<string>("fs_read_text", { path }),
  writeText: (path, content) => invoke<void>("fs_write_text", { path, content }),
  listDir: (path) => invoke<string[]>("fs_list_dir", { path }),
  removeFile: (path) => invoke<void>("fs_remove_file", { path }),
  scratchDir: (name) => invoke<string>("fs_scratch_dir", { name }),
};

/**
 * Reads a script or subtitle file from disk for Batch staging and execution.
 * - For `.docx` files (binary ZIP OpenXML), reads bytes via `fs_read_bytes` and extracts text via `mammoth`.
 * - For plain text / subtitle files (`.txt`, `.md`, `.srt`, `.vtt`), reads UTF-8 text via `fs_read_text` and strips BOM.
 */
export async function readBatchTextOrDocxFile(path: string): Promise<string> {
  const lower = path.toLowerCase();
  const fileName = path.split(/[\\/]/).pop() || path;
  if (lower.endsWith(".doc")) {
    throw new Error(
      "Định dạng .doc (Word 97-2003) cũ không được hỗ trợ. Vui lòng mở tài liệu và chọn Lưu thành (Save As) dạng .docx hoặc .txt."
    );
  }
  if (lower.endsWith(".docx")) {
    const rawBytes = await invoke<ArrayBuffer | Uint8Array | number[]>("fs_read_bytes", {
      path,
    });
    return extractTextFromDocxBytes(rawBytes, fileName);
  }
  const text = await tauriAiFs.readText(path);
  return text.charCodeAt(0) === 0xfeff ? text.slice(1) : text; // strip UTF-8 BOM
}

function normalizeKey(p: string): string {
  return p.replace(/\\/g, "/").toLowerCase();
}

function joinDir(dir: string, name: string): string {
  const d = dir.replace(/[\\/]+$/, "");
  return `${d}/${name}`;
}

/** Synchronous existence oracle backed by directory listings refreshed before each step. */
export class OutputExistenceIndex {
  private known = new Set<string>();

  constructor(private readonly listDir: (dir: string) => Promise<string[]> = tauriAiFs.listDir) {}

  async refresh(dir: string): Promise<void> {
    const names = await this.listDir(dir).catch(() => [] as string[]);
    for (const n of names) this.known.add(normalizeKey(joinDir(dir, n)));
  }

  /** Record a path written by this app so later steps of the same job see it immediately. */
  mark(path: string): void {
    this.known.add(normalizeKey(path));
  }

  exists = (path: string): boolean => this.known.has(normalizeKey(path));
}

let initialized: Promise<LocalAiServices | null> | null = null;
let currentSettings: AiRuntimeSettings | null = null;
let defaultOutputDir = "";

/** Absolute default Batch output folder (Documents/VoxLab/Batch_Export); "" outside Tauri. */
export function getDefaultBatchOutputDir(): string {
  return defaultOutputDir;
}

/** Idempotent. Returns the shared LocalAiServices, or null outside the Tauri runtime. */
export function initBatchRuntime(): Promise<LocalAiServices | null> {
  if (initialized) return initialized;
  initialized = (async () => {
    await ensureGeminiKeyStoreInitialized()
      .then(() => geminiKeyPool.syncBucketsWithStore())
      .catch(() => {});
    if (!isTauriRuntime()) return null;
    currentSettings = await loadAiRuntimeSettings();
    await loadTtsAdvancedSettings();
    try {
      const pathApi = await import("@tauri-apps/api/path");
      defaultOutputDir = await pathApi.join(await pathApi.documentDir(), "VoxLab", "Batch_Export");
    } catch (e) {
      console.warn("Could not determine documentDir via @tauri-apps/api/path:", e);
      defaultOutputDir = "C:/VoxLabOutput";
    }
    await loadCloneVoiceRegistry();
    let appDataDir = "C:/Users/AppData/Roaming/com.voxlab.app";
    try {
      appDataDir = await getAppDataDir();
      await ensurePresetVoiceSamples(appDataDir);
    } catch (e) {
      console.warn("Could not ensure preset voice samples:", e);
    }

    const ai = new LocalAiServices(
      new TauriAiBackend(),
      tauriAiFs,
      () => currentSettings as AiRuntimeSettings,
      (voiceId) => resolveUnifiedVoiceReference(voiceId, appDataDir)
    );

    const orchestrator = BatchOrchestrator.getInstance();
    const index = new OutputExistenceIndex();

    orchestrator.ai = ai;
    orchestrator.fileReader = readBatchTextOrDocxFile;
    orchestrator.fileWriter = async (path, content) => {
      if (typeof content !== "string") {
        await invoke<void>("fs_write_bytes", { path, bytes: Array.from(content) });
      } else {
        await tauriAiFs.writeText(path, content);
      }
      index.mark(path);
    };
    orchestrator.pathExists = index.exists;
    orchestrator.fileStatsReader = async (path) => {
      const st = await invoke<{ size: number; mtimeMs: number } | null>("fs_stat", { path });
      return st ? { size: st.size, mtime: st.mtimeMs } : null;
    };
    orchestrator.beforeStep = async (job) => {
      await index.refresh(resolveJobOutputDirectory(job));
    };
    orchestrator.autoPersist = true;

    onAiModelsChanged(() => {
      void reloadAiRuntimeSettings();
    });
    if (typeof window !== "undefined") {
      window.addEventListener("voxlab_asr_model_changed", () => {
        void reloadAiRuntimeSettings();
      });
    }

    return ai;
  })();
  return initialized;
}

/** Re-read runtime settings (models dir, device, ASR model) after the user changes them. */
export async function reloadAiRuntimeSettings(): Promise<void> {
  if (currentSettings) currentSettings = await loadAiRuntimeSettings();
  await loadTtsAdvancedSettings();
  await loadCloneVoiceRegistry().catch(() => {});
}

export const getSharedAiServices = initBatchRuntime;

function normalizeLocalFilePath(filePath: string): string {
  let cleanPath = filePath;
  if (cleanPath.startsWith("file://")) {
    cleanPath = cleanPath.replace(/^file:\/\/\/?/, "");
    cleanPath = decodeURIComponent(cleanPath);
    if (/^\/[a-zA-Z]:/.test(cleanPath)) {
      cleanPath = cleanPath.slice(1);
    }
  }
  return cleanPath;
}

/** Check whether a local file path exists on disk via Tauri fs_exists. */
export async function checkLocalFileExists(filePath: string): Promise<boolean> {
  if (!isTauriRuntime() || !filePath) return false;
  try {
    return await invoke<boolean>("fs_exists", {
      path: normalizeLocalFilePath(filePath),
    });
  } catch {
    return false;
  }
}

/** Read a file from disk into a Blob URL for webview audio playback using zero-copy binary IPC. */
export async function readAudioFileBlobUrl(filePath: string): Promise<string> {
  const cleanPath = normalizeLocalFilePath(filePath);
  const raw = await invoke<ArrayBuffer | Uint8Array | number[]>("fs_read_bytes", {
    path: cleanPath,
  });
  const ext = cleanPath.toLowerCase().split(".").pop() || "";
  const mimeMap: Record<string, string> = {
    mp3: "audio/mpeg",
    wav: "audio/wav",
    ogg: "audio/ogg",
    flac: "audio/flac",
    m4a: "audio/mp4",
    aac: "audio/aac",
    mp4: "video/mp4",
    mov: "video/quicktime",
    mkv: "video/x-matroska",
    webm: "video/webm",
    avi: "video/x-msvideo",
  };
  const mime = mimeMap[ext] || "audio/wav";
  const blobPart: BlobPart =
    raw instanceof ArrayBuffer
      ? raw
      : raw instanceof Uint8Array
      ? (raw as unknown as BlobPart)
      : new Uint8Array(raw);
  const blob = new Blob([blobPart], { type: mime });
  return URL.createObjectURL(blob);
}

/** Fast header-only WAV probe (< 0.5ms) via Rust without loading audio samples or starting Python sidecar. */
export async function probeWavHeaderFast(filePath: string): Promise<{
  durationSec: number;
  sampleRate: number;
  channels: number;
  sizeBytes: number;
} | null> {
  const cleanPath = normalizeLocalFilePath(filePath);
  if (!cleanPath.toLowerCase().endsWith(".wav")) return null;
  try {
    return await invoke<{
      durationSec: number;
      sampleRate: number;
      channels: number;
      sizeBytes: number;
    } | null>("fs_probe_wav_header", { path: cleanPath });
  } catch {
    return null;
  }
}

/** Open or reveal a file or directory in Windows Explorer. */
export async function showPathInFolder(filePath: string): Promise<void> {
  await invoke<void>("fs_show_in_folder", { path: filePath });
}

export interface WavConcatSegment {
  index: number;
  startSec: number;
  endSec: number;
  durationSec: number;
}

export interface WavConcatResult {
  outputPath: string;
  sampleRate: number;
  durationSec: number;
  segments: WavConcatSegment[];
}

/**
 * Fast-path native Rust PCM_16 mono WAV stitcher (<5ms, zero Python IPC / queue contention).
 * Returns `null` when running outside Tauri or when inputs are non-WAV / mixed sample rates.
 */
export async function concatPcmWavsFast(
  inputs: Array<{ path: string; gapAfterMs?: number }>,
  outputPath: string
): Promise<WavConcatResult | null> {
  if (!isTauriRuntime() || !outputPath.toLowerCase().endsWith(".wav") || inputs.length === 0) {
    return null;
  }
  try {
    return await invoke<WavConcatResult | null>("fs_concat_pcm_wavs", {
      inputs: inputs.map((item) => ({
        path: normalizeLocalFilePath(item.path),
        gapAfterMs: item.gapAfterMs ?? 0,
      })),
      outputPath: normalizeLocalFilePath(outputPath),
    });
  } catch {
    return null;
  }
}

/**
 * Executes `worker(item, index)` over `items` with bounded concurrency (`<= concurrency`).
 * When `concurrency <= 1`, executes strictly sequentially. Aborts cleanly on cancellation or first error.
 */
export async function runBoundedPool<T>(
  items: readonly T[],
  concurrency: number,
  worker: (item: T, index: number) => Promise<void>,
  controls?: {
    isCancelled?: () => boolean;
    waitIfPaused?: () => Promise<void>;
  }
): Promise<{ cancelled: boolean }> {
  const limit = Math.max(1, Math.floor(concurrency || 1));
  if (items.length === 0) return { cancelled: false };
  if (limit === 1) {
    for (let i = 0; i < items.length; i++) {
      if (controls?.isCancelled?.()) return { cancelled: true };
      await worker(items[i], i);
      if (i + 1 < items.length) {
        await controls?.waitIfPaused?.();
        if (controls?.isCancelled?.()) return { cancelled: true };
      }
    }
    return { cancelled: Boolean(controls?.isCancelled?.()) };
  }

  let nextIdx = 0;
  let aborted = false;
  let firstError: unknown = null;

  const runner = async () => {
    while (!aborted) {
      await controls?.waitIfPaused?.();
      if (controls?.isCancelled?.() || aborted) return;
      const idx = nextIdx++;
      if (idx >= items.length) return;
      try {
        await worker(items[idx], idx);
      } catch (err) {
        if (firstError === null) {
          firstError = err;
        }
        aborted = true;
        return;
      }
    }
  };

  await Promise.all(
    Array.from({ length: Math.min(limit, items.length) }, () => runner())
  );
  if (firstError !== null) {
    throw firstError;
  }
  return { cancelled: Boolean(controls?.isCancelled?.()) };
}
