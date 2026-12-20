import React, { useEffect, useState } from "react";
import { AlertCircle, CheckCircle2, Download, Loader2, ShieldCheck, Sparkles, X } from "lucide-react";
import {
  cancelAiModelInstall,
  installAiModel,
  MMS_CTC_MODEL_ID,
  onModelInstallProgress,
  type ModelInstallProgressEvent,
  type ModelStatus,
} from "../../services/ai/aiRuntimeSettings";

interface CtcModelPromptModalProps {
  isOpen: boolean;
  model: ModelStatus | null;
  modelsDir?: string;
  onClose: () => void;
  onInstalled: () => void;
}

export const CtcModelPromptModal: React.FC<CtcModelPromptModalProps> = ({
  isOpen,
  model,
  modelsDir,
  onClose,
  onInstalled,
}) => {
  const [isInstalling, setIsInstalling] = useState(false);
  const [progress, setProgress] = useState<ModelInstallProgressEvent | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [completed, setCompleted] = useState(false);

  useEffect(() => {
    if (!isOpen) {
      setIsInstalling(false);
      setProgress(null);
      setErrorMsg(null);
      setCompleted(false);
      return;
    }
    let unlisten: (() => void) | null = null;
    onModelInstallProgress((ev) => {
      if (ev.modelId === MMS_CTC_MODEL_ID) {
        setProgress(ev);
      }
    })
      .then((fn) => {
        unlisten = fn;
      })
      .catch(() => {});
    return () => {
      if (unlisten) unlisten();
    };
  }, [isOpen]);

  if (!isOpen || !model) return null;

  const pct = isInstalling ? Math.max(1, Math.min(100, Math.round(progress?.pct ?? 1))) : completed ? 100 : 0;
  const sizeLabel = `~${((model.approxSizeMb || 1205) / 1024).toFixed(1)} GB`;

  const handleInstall = async () => {
    if (isInstalling) return;
    setErrorMsg(null);
    setCompleted(false);
    setIsInstalling(true);
    setProgress({
      modelId: MMS_CTC_MODEL_ID,
      status: "installing",
      stage: "preparing",
      pct: 1,
      message: "Đang khởi tạo cài đặt MMS-300M CTC...",
    });
    try {
      await installAiModel(MMS_CTC_MODEL_ID, modelsDir || undefined);
      setIsInstalling(false);
      setCompleted(true);
      onInstalled();
    } catch (err: any) {
      const code = err?.code || "";
      const rawMsg = err?.message || String(err || "Không thể tải mô hình CTC.");
      setIsInstalling(false);
      setProgress(null);
      if (code !== "CANCELLED" && !rawMsg.includes("CANCELLED") && !rawMsg.includes("Đã hủy")) {
        setErrorMsg(rawMsg);
      }
    }
  };

  const handleCancel = async () => {
    await cancelAiModelInstall(MMS_CTC_MODEL_ID);
  };

  return (
    <div className="fixed inset-0 z-[65] bg-black/75 backdrop-blur-xs flex items-center justify-center p-4 animate-in fade-in duration-150 select-none">
      <div className="bg-surface1 border border-borderDefault rounded-2xl w-full max-w-lg shadow-2xl overflow-hidden flex flex-col">
        {/* Header */}
        <div className="px-5 py-4 border-b border-borderDefault bg-surface2/50 flex items-center justify-between gap-3">
          <div className="flex items-center gap-3 min-w-0">
            <div className="w-10 h-10 rounded-xl bg-accent/15 border border-accent/30 flex items-center justify-center shrink-0">
              <Sparkles className="w-5 h-5 text-accent" />
            </div>
            <div className="min-w-0">
              <h3 className="text-sm font-bold text-textPrimary">
                Tải mô hình Hậu kiểm & Căn phụ đề CTC
              </h3>
              <p className="text-[11px] text-textMuted font-mono mt-0.5">
                {model.displayName} • {sizeLabel}
              </p>
            </div>
          </div>

          {!isInstalling && (
            <button
              type="button"
              onClick={onClose}
              className="p-1.5 rounded-lg text-textMuted hover:text-textPrimary hover:bg-surface3 transition-colors cursor-pointer"
              aria-label="Đóng"
            >
              <X className="w-4 h-4" />
            </button>
          )}
        </div>

        {/* Body */}
        <div className="p-5 space-y-4 text-xs">
          <p className="text-textSecondary leading-relaxed">
            Phiên bản <strong className="text-textPrimary">VoxLab v1.1.0</strong> bổ sung mô hình{" "}
            <strong className="text-textPrimary">MMS-300M CTC (đa ngôn ngữ 1.130+ ngôn ngữ)</strong> để:
          </p>
          <ul className="space-y-1.5 pl-4 list-disc text-textSecondary leading-relaxed">
            <li>Hậu kiểm phát âm TTS chính xác hơn mà <strong className="text-textPrimary">không dùng Whisper</strong> (không tự sửa từ đọc lỗi).</li>
            <li>Căn timestamp phụ đề trực tiếp từ kịch bản gốc chuẩn sát từng âm vị.</li>
            <li>Tự động cài bổ sung gói <span className="font-mono text-textPrimary">uroman</span> &amp; <span className="font-mono text-textPrimary">num2words</span> nếu máy nâng cấp từ bản cũ.</li>
          </ul>

          <div className="flex items-start gap-2.5 p-3 rounded-xl bg-surface2/40 border border-borderDefault/70 text-[11px] text-textSecondary leading-relaxed">
            <ShieldCheck className="w-4 h-4 text-emerald-500 shrink-0 mt-0.5" />
            <span>
              Bạn chỉ cần tải một lần ({sizeLabel}, bỏ qua file trùng lặp). Có thể bỏ qua tạm và tải lại bất kỳ lúc nào trong{" "}
              <strong className="text-textPrimary">Cài đặt → Mô hình AI</strong>.
            </span>
          </div>

          {isInstalling && (
            <div className="p-3.5 rounded-xl bg-surface2 border border-borderDefault space-y-2">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-textPrimary font-medium min-w-0">
                  <Loader2 className="w-3.5 h-3.5 text-accent animate-spin shrink-0" />
                  <span className="truncate">{progress?.message || "Đang tải mô hình CTC..."}</span>
                </div>
                <span className="font-mono font-bold text-accent shrink-0">{pct}%</span>
              </div>

              <div className="w-full h-2 bg-surface3 rounded-full overflow-hidden">
                <div
                  className="h-full bg-gradient-to-r from-amber-500 to-orange-500 rounded-full transition-all duration-300"
                  style={{ width: `${pct}%` }}
                />
              </div>

              {(progress?.speedMbps || progress?.totalMb) ? (
                <div className="flex items-center justify-between text-[11px] font-mono text-textMuted pt-0.5">
                  <span>
                    {progress.totalMb && progress.totalMb > 0
                      ? `${(progress.downloadedMb ?? 0).toFixed(1)} / ${progress.totalMb.toFixed(1)} MB`
                      : `${(progress.downloadedMb ?? 0).toFixed(1)} MB`}
                  </span>
                  {progress.speedMbps && progress.speedMbps > 0 ? (
                    <span className="text-accent font-semibold">
                      {progress.speedMbps.toFixed(1)} MB/s
                    </span>
                  ) : null}
                </div>
              ) : null}
            </div>
          )}

          {completed && (
            <div className="flex items-start gap-2 p-3 rounded-xl bg-emerald-500/10 border border-emerald-500/25 text-emerald-600 dark:text-emerald-400">
              <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5" />
              <span className="leading-relaxed">
                Đã cài đặt xong mô hình MMS-300M CTC. Hậu kiểm và căn phụ đề CTC đã sẵn sàng!
              </span>
            </div>
          )}

          {errorMsg && (
            <div className="flex items-start gap-2 p-3 rounded-xl bg-danger/10 border border-danger/25 text-danger">
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
              <span className="leading-relaxed">{errorMsg}</span>
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="px-5 py-3.5 border-t border-borderDefault bg-surface2/40 flex items-center justify-end gap-2">
          {isInstalling ? (
            <button
              type="button"
              onClick={handleCancel}
              className="px-3.5 py-2 rounded-lg bg-danger/10 hover:bg-danger/20 text-danger border border-danger/25 text-xs font-semibold transition-colors cursor-pointer"
            >
              Hủy tải
            </button>
          ) : completed ? (
            <button
              type="button"
              onClick={onClose}
              className="px-4 py-2 rounded-lg bg-accent hover:bg-accent/90 text-white text-xs font-semibold transition-colors cursor-pointer"
            >
              Hoàn tất
            </button>
          ) : (
            <>
              <button
                type="button"
                onClick={onClose}
                className="px-3.5 py-2 rounded-lg bg-surface3 hover:bg-surface2 text-textSecondary border border-borderDefault text-xs font-medium transition-colors cursor-pointer"
              >
                Để sau
              </button>
              <button
                type="button"
                onClick={handleInstall}
                className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-accent hover:bg-accent/90 text-white text-xs font-semibold shadow-sm shadow-accent/25 transition-colors cursor-pointer"
              >
                <Download className="w-3.5 h-3.5" />
                <span>Tải ngay ({sizeLabel})</span>
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
};
