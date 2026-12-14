import React, { useMemo } from "react";
import { FileText, RotateCcw, BookOpen, Settings2 } from "lucide-react";
import { BatchTextSnapshot } from "../../types/batch";
import {
  ALL_NORMALIZER_GROUPS,
  NormalizerGroupId,
  getDefaultEnabledGroupIds,
} from "../../services/normalizer";
import {
  getEffectiveRules,
  loadGlobalRules,
  loadProjectRules,
} from "../../services/pronunciation";

export interface BatchTextConfigPanelProps {
  value: BatchTextSnapshot;
  onChange: (next: BatchTextSnapshot) => void;
  onOpenPronunciationManager: () => void;
  pronunciationRefreshKey?: number;
  compact?: boolean;
}

export const BatchTextConfigPanel: React.FC<BatchTextConfigPanelProps> = ({
  value,
  onChange,
  onOpenPronunciationManager,
  pronunciationRefreshKey = 0,
  compact = false,
}) => {
  const enabledGroups = Array.isArray(value?.normalizationGroups)
    ? value.normalizationGroups
    : getDefaultEnabledGroupIds();
  const applyPronunciation = value?.applyPronunciationRules !== false;

  const { globalCount, projectCount, activeRules } = useMemo(() => {
    const globalList = loadGlobalRules();
    const projectList = loadProjectRules("current");
    const effective = getEffectiveRules("current");
    return {
      globalCount: globalList.length,
      projectCount: projectList.length,
      activeRules: effective,
    };
    // Re-read localStorage pronunciation rules whenever PronunciationManagerModal updates rules
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pronunciationRefreshKey]);

  const handleToggleGroup = (groupId: NormalizerGroupId) => {
    const exists = enabledGroups.includes(groupId);
    const nextGroups = exists
      ? enabledGroups.filter((id) => id !== groupId)
      : [...enabledGroups, groupId];

    // Consistency invariant: enabling the pronunciation normalizer group also turns on master pronunciation application
    const nextApply =
      groupId === "pronunciation" && !exists ? true : applyPronunciation;

    onChange({
      normalizationGroups: nextGroups,
      applyPronunciationRules: nextApply,
    });
  };

  const handleToggleMasterPronunciation = () => {
    const nextApply = !applyPronunciation;
    const nextGroups = nextApply
      ? enabledGroups
      : enabledGroups.filter((id) => id !== "pronunciation");

    onChange({
      normalizationGroups: nextGroups,
      applyPronunciationRules: nextApply,
    });
  };

  const handleRestoreDefault = () => {
    onChange({
      normalizationGroups: getDefaultEnabledGroupIds(),
      applyPronunciationRules: true,
    });
  };

  const previewRules = activeRules.slice(0, 6);
  const extraRulesCount = Math.max(0, activeRules.length - previewRules.length);

  return (
    <div className={compact ? "space-y-4" : "space-y-5"}>
      {/* SECTION 1: CHUẨN HÓA VĂN BẢN */}
      <div className="space-y-2.5">
        <div className="flex items-center justify-between gap-2 flex-wrap">
          <div className="flex items-center gap-2">
            <FileText className="w-3.5 h-3.5 text-accent" />
            <label className="block text-[11px] font-semibold text-textMuted uppercase tracking-wider">
              CHUẨN HÓA VĂN BẢN
            </label>
            <span className="px-1.5 py-0.5 rounded-md bg-accent/15 text-accent font-mono text-[10px] font-semibold">
              {enabledGroups.length}/{ALL_NORMALIZER_GROUPS.length} nhóm đang bật
            </span>
          </div>

          <button
            type="button"
            onClick={handleRestoreDefault}
            className="flex items-center gap-1 text-[11px] text-textMuted hover:text-accent rounded px-1.5 py-0.5 transition-colors cursor-pointer"
            title="Khôi phục bộ quy tắc chuẩn hóa mặc định"
          >
            <RotateCcw className="w-3 h-3" />
            <span>Khôi phục mặc định</span>
          </button>
        </div>

        <p className="text-[11px] text-textMuted leading-relaxed">
          Áp dụng tự động trước bước tách đoạn và tạo giọng đọc cho các tác vụ Hàng loạt (TTS, Hội thoại, Lồng tiếng).
        </p>

        <div className="space-y-2">
          {ALL_NORMALIZER_GROUPS.map((group) => {
            const isChecked = enabledGroups.includes(group.id);
            const isPronunciationGroup = group.id === "pronunciation";

            return (
              <div
                key={group.id}
                onClick={() => handleToggleGroup(group.id)}
                className={`rounded-xl border transition-colors cursor-pointer select-none ${
                  compact ? "p-2.5" : "p-3"
                } ${
                  isChecked
                    ? "bg-accent/5 border-accent/40 hover:bg-accent/10"
                    : "bg-surface2/60 border-borderDefault hover:bg-surface2"
                }`}
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span
                        className={`font-semibold text-xs ${
                          isChecked ? "text-textPrimary" : "text-textSecondary"
                        }`}
                      >
                        {group.name}
                      </span>
                      {isPronunciationGroup && (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            onOpenPronunciationManager();
                          }}
                          className="text-[11px] font-medium text-accent hover:underline px-1.5 py-0.5 rounded bg-accent/10 transition-colors cursor-pointer"
                        >
                          Quản lý
                        </button>
                      )}
                    </div>

                    <p className="text-[11px] text-textMuted mt-0.5 leading-snug">
                      {group.description}
                    </p>

                    {group.example && (
                      <div className="mt-1 text-[10.5px] font-mono text-textSecondary/85 truncate">
                        Ví dụ: {group.example}
                      </div>
                    )}

                    {isPronunciationGroup && (
                      <div className="mt-1.5 text-[11px] font-medium text-textSecondary flex items-center gap-1.5">
                        <span
                          className={`w-1.5 h-1.5 rounded-full ${
                            activeRules.length > 0 ? "bg-accent" : "bg-textMuted/50"
                          }`}
                        />
                        <span>{activeRules.length} quy tắc đang hoạt động</span>
                      </div>
                    )}
                  </div>

                  <button
                    type="button"
                    role="switch"
                    aria-checked={isChecked}
                    aria-label={group.name}
                    onClick={(e) => {
                      e.stopPropagation();
                      handleToggleGroup(group.id);
                    }}
                    className={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus-visible:ring-2 focus-visible:ring-accent mt-0.5 ${
                      isChecked ? "bg-accent" : "bg-surface3"
                    }`}
                  >
                    <span
                      aria-hidden="true"
                      className={`pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow-sm ring-0 transition duration-200 ease-in-out ${
                        isChecked ? "translate-x-4" : "translate-x-0"
                      }`}
                    />
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* SECTION 2: PHÁT ÂM TÙY CHỈNH */}
      <div className="pt-3 border-t border-borderDefault/60 space-y-2.5">
        <div className="flex items-center justify-between gap-2 flex-wrap">
          <div className="flex items-center gap-2">
            <BookOpen className="w-3.5 h-3.5 text-accent" />
            <label className="block text-[11px] font-semibold text-textMuted uppercase tracking-wider">
              PHÁT ÂM TÙY CHỈNH
            </label>
          </div>

          <button
            type="button"
            onClick={onOpenPronunciationManager}
            className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-accent/15 hover:bg-accent/25 border border-accent/30 text-accent text-[11px] font-semibold transition-colors cursor-pointer"
          >
            <Settings2 className="w-3 h-3" />
            <span>Quản lý phát âm</span>
          </button>
        </div>

        <div
          className={`rounded-xl border border-borderDefault bg-surface2/60 space-y-3 ${
            compact ? "p-3" : "p-3.5"
          }`}
        >
          <div className="flex items-center justify-between gap-3">
            <div className="min-w-0">
              <div className="text-xs font-semibold text-textPrimary">
                Áp dụng quy tắc phát âm khi tạo giọng đọc
              </div>
              <div className="text-[11px] text-textMuted mt-0.5">
                Thay thế từ viết tắt, tên riêng hoặc ký hiệu bằng cách đọc mong muốn trước khi tổng hợp.
              </div>
            </div>

            <button
              type="button"
              role="switch"
              aria-checked={applyPronunciation}
              aria-label="Áp dụng quy tắc phát âm khi tạo giọng đọc"
              onClick={handleToggleMasterPronunciation}
              className={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
                applyPronunciation ? "bg-accent" : "bg-surface3"
              }`}
            >
              <span
                aria-hidden="true"
                className={`pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow-sm ring-0 transition duration-200 ease-in-out ${
                  applyPronunciation ? "translate-x-4" : "translate-x-0"
                }`}
              />
            </button>
          </div>

          {/* Live Rule Counts Summary */}
          <div className="flex items-center gap-3 flex-wrap text-[11px] text-textSecondary pt-1 border-t border-borderDefault/50">
            <span>
              Chung: <strong className="text-textPrimary font-mono">{globalCount}</strong>
            </span>
            <span className="text-textMuted">·</span>
            <span>
              Dự án hiện tại:{" "}
              <strong className="text-textPrimary font-mono">{projectCount}</strong>
            </span>
            <span className="text-textMuted">·</span>
            <span>
              Đang bật:{" "}
              <strong className="text-accent font-mono">{activeRules.length}</strong>
            </span>
          </div>

          {/* Compact Preview Chips */}
          {previewRules.length > 0 ? (
            <div className="flex flex-wrap gap-1.5 pt-0.5">
              {previewRules.map((rule) => (
                <span
                  key={rule.id}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-surface1 border border-borderDefault text-[11px] max-w-full"
                >
                  <span className="font-mono font-semibold text-textPrimary truncate max-w-[110px]">
                    {rule.sourceText}
                  </span>
                  <span className="text-textMuted">→</span>
                  <span className="text-accent font-medium truncate max-w-[130px]">
                    {rule.spokenText}
                  </span>
                </span>
              ))}
              {extraRulesCount > 0 && (
                <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-surface3/70 text-[11px] font-medium text-textMuted">
                  +{extraRulesCount} quy tắc khác
                </span>
              )}
            </div>
          ) : (
            <p className="text-[11px] text-textMuted italic">
              Chưa có quy tắc phát âm nào đang bật. Nhấn "Quản lý phát âm" để thêm hoặc bật quy tắc.
            </p>
          )}
        </div>
      </div>
    </div>
  );
};
