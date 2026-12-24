# Changelog — VoxLab Desktop

All notable changes to **VoxLab** are documented in this file.

## [1.1.2]

- Cảnh báo tiếng xì đầu và cuối đoạn trong hậu kiểm TTS, Hội thoại và Lồng tiếng, kể cả Hàng loạt.

## [1.1.1] — 2026-12-23

- Hậu kiểm và căn phụ đề TTS, Hội thoại bằng CTC MMS-300M trên cả tab riêng và Hàng loạt. Dùng lại mốc từng từ, giữ lời gốc và tên người nói.
- Nếu CTC không căn được, VoxLab báo chưa kiểm chứng và dùng thời lượng đoạn để xuất phụ đề. Audio/video chưa có lời dùng Whisper Large-V3-Turbo.
- Hạ ngưỡng nghỉ trước to, for, from, into, onto xuống 0,40 giây ở tốc độ chuẩn. Bổ sung phát hiện vấp âm đầu sau dấu phẩy.

## [1.1.0] — 2026-12-20

### Added
- **Hậu kiểm Pure-CTC & Căn phụ đề bằng mô hình `MMS-300M` (`mms-300m-1130-forced-aligner`, 0% Whisper)**:
  - Hỗ trợ 1.130+ ngôn ngữ với `num2words` & `uroman`, phát hiện trực tiếp rớt âm cuối (`-s`, `-ed`), thiếu/lặp/méo từ và vấp đầu câu mà không bị Whisper tự sửa từ lỗi.
  - Căn timestamp phụ đề trực tiếp từ kịch bản gốc chuẩn sát âm vị, tự động chuẩn hóa gạch nối chữ viết tắt (`F-S-D` → `FSD`, `A-I` → `AI`, `N-H-T-S-A` → `NHTSA`...) khi xuất SRT.
- **Đăng ký & tự động nhắc tải mô hình CTC cho máy nâng cấp từ bản cũ**:
  - Thêm `MMS-300M CTC Forced Aligner` (~1.2 GB, chỉ tải `model.safetensors`, bỏ qua file `pytorch_model.bin` trùng lặp) vào danh mục mô hình (`Cài đặt → Mô hình AI`) cùng hộp thoại nhắc tải 1 chạm khi khởi động trên máy chưa cài.
  - Tự động bổ sung `uroman` & `num2words` cho runtime `core` khi cài mô hình CTC trên các bản cài cũ.

### Fixed & Improved
- **Tối ưu ngưỡng Hậu kiểm Pure-CTC & giảm bỏ sót lỗi**:
  - Phát hiện thêm tiếng pop/click lớn đầu câu (`t0 >= 0.42s, pre_pk >= 0.50, sil >= 0.14s`) và vấp muộn đầu câu (`t0 >= 0.50s, pre_pk >= 0.20`).
  - Hạ trần khoảng lặng không dấu câu (`pair_threshold`) ở nhánh ranh giới cụm chung từ `0.74s` xuống `0.56s`.
  - Bổ sung **Rule 6b (`ctc_currency_repeat`)** bắt lặp đơn vị tiền tệ cạnh số (`$8,000 dollars and dollars`) và mở rộng bắt đọc méo ở từ bậc số (`million`, `billion`, `trillion`, `thousand`, `hundred`).

## [1.0.10] — 2026-12-14

### Fixed & Improved
- **Cấu hình Chuẩn hóa Văn bản & Quy tắc Phát âm cho Xử lý Hàng loạt (`Batch Text Config`)**:
  - Bổ sung bảng cấu hình chuẩn hóa văn bản theo nhóm (`normalizationGroups`) và công tắc quy tắc phát âm (`applyPronunciationRules`) vào cả **Cài đặt mặc định toàn cục** (`GlobalDefaultsModal`) lẫn **Cấu hình riêng từng tệp** (`PerFileConfigDrawer`), hỗ trợ mở trực tiếp cửa sổ **Quản lý Phát âm** (`PronunciationManagerModal`, `z-[60]`).
  - Đồng bộ trọn vẹn snapshot `tasks.text` vào `configSnapshotResolver`, `configDiffResolver` (tự động đánh dấu làm mới riêng các tác vụ giọng nói khi thay đổi cấu hình văn bản), `batchWorkspaceSync`, các executor (`ttsExecutor`, `dialogueExecutor`, `dubbingExecutor`) và bộ tổng hợp trực tuyến (`edgeProvider`, `googleProvider`).

## [1.0.9] — 2026-12-14

### Fixed & Improved
- **Sửa lỗi nút "Mở thư mục" trên Windows cho tác vụ Hàng loạt & Lịch sử (`fs_show_in_folder`)**:
  - Chuẩn hóa toàn bộ dấu gạch chéo `/` sang `\` trước khi gọi `explorer.exe`, xử lý an toàn đường dẫn thư mục gốc ổ đĩa và tự động fallback sang thư mục cha khi tệp kết quả đã bị di chuyển/xóa.
- **Nâng cấp Hậu kiểm Toàn Diện (`Hậu kiểm v4.5.6`)**:
  - **Bắt lặp cụm từ bị Whisper làm mượt (`REPEATED_WORD`)**: Phát hiện lặp cụm 1–3 từ qua khoảng lặng ngay cả khi Whisper Pass 1 tự lược bỏ cụm lặp và dồn thời lượng vào từ 1 ký tự liền sau (như `"is no longer | no longer a"` bị gộp vào `'a'`), chấm dứt việc gán nhầm thành lỗi đứt trong từ.
  - **Trần im lặng không dấu câu & siết cụm động từ (`UNPUNCTUATED_PAUSE_CEILING_SEC`)**: Phát hiện chính xác các khoảng lặng chết `>= 0.435s` ở vị trí không dấu câu (như `"taxes | creep"`, `"projects | that"`, `"70 | for"`, `"cheap | underground"`, `"proved | cheap"`), bổ sung `"so"` vào nhóm đầu cụm và `"tear"` vào động từ cụm (`"tear | up"`).
  - **Sửa gán nhầm `mode=C` & giảm báo giả từ trôi chảy**: Mở rộng cửa sổ `pre` khi từ kế trước sát ranh giới để không cắt cụt âm tiết đầu (như `"airport | or"` được phân loại đúng là ngắt giữa hai từ thay vì đứt trong từ `"airport"`), và bổ sung đối chứng 2 từ cho các ca nghi vấn vấp đầu từ có độ tin cậy cao (`prob >= 0.98`).
  - **Phát hiện khoảng nghỉ giữa câu quá dài kèm tiếng hít thở**: Bắt các khoảng dừng giữa câu `>= 0.95s` có tiếng hít thở rõ hoặc im lặng quá `>= 1.25s` trong cùng một đoạn audio.
- **Tối ưu thời lượng OmniVoice & làm dịu tiếng hít thở (`Audio Synthesis & Seam Normalization`)**:
  - Bổ sung bộ hiệu chỉnh thời lượng theo nhịp âm tiết giọng mẫu (`_estimate_calibrated_duration_sec`) cho tiếng Anh khi bộ ước lượng mặc định cấp dư khung thời gian (giảm hẳn tình trạng tự chèn khoảng ngắt bất thường và kéo dài/lặp âm xát `/s/` → `/ss/` ở cuối từ).
  - Mở rộng ngưỡng dò tiếng hít thở nội đoạn trong `normalize_internal_breath_seams` (`> -46.5 dB`) để làm dịu các nhịp lấy hơi rõ hơn.

## [1.0.8] — 2026-12-05

### Fixed & Improved
- **Nâng cấp Hậu kiểm Vấp Âm Tiết Đầu Kèm Khoảng Khựng Sâu (`Hậu kiểm v4.5.5`)**:
  - **Bắt lỗi vấp âm tiết đầu hữu thanh kèm khoảng khựng `165–320ms` bị Whisper LM gộp ẩn (`Deep-Hesitation Onset Vowel-Restart`)**: Phát hiện chính xác các nhịp vấp kiểu `"ex- [240ms] excess"` ngay cả khi Whisper gộp thành một từ với độ tin cậy cao (`prob >= 0.99`) hoặc khi bộ tự hiệu chỉnh đẩy âm vấp sang đuôi từ liền trước (`"in ex- | excess"`), đồng thời duy trì ngưỡng năng lượng chuẩn xác cả trong đoạn dài có từ mở đầu âm lượng lớn.
  - **Khôi phục biên phải DTW cắt ngang âm tiết cuối (`Straddled DTW End Recovery`)**: Tự động mở rộng vùng đếm âm tiết/burst qua biên phải bị lệch trái cắt ngang nguyên âm của âm tiết cuối (khi từ kế tiếp vẫn bảo toàn hạt nhân nguyên âm riêng), ngăn chặn việc hụt đếm burst và vẫn giữ nguyên lớp đối chứng lát cắt cô lập chống báo giả.

## [1.0.7] — 2026-11-27

### Fixed & Improved
- **Phiên Làm Việc Tạm Theo Vòng Đời Tiến Trình (`Process-Scoped Ephemeral Workspace Sessions`)**:
  - Giữ nguyên toàn bộ đoạn audio đã đọc, trạng thái Hậu kiểm và kịch bản đang làm việc khi chuyển đổi qua lại giữa các tab trong cùng phiên mở app, nhưng tự động dọn sạch dữ liệu phiên làm việc tạm của tab khi người dùng thoát và khởi động lại ứng dụng.
  - Bảo toàn 100% các cài đặt và dữ liệu bền vững của ứng dụng sau khi khởi động lại (mô hình AI & giọng đọc đang chọn, lịch sử tác vụ, thư viện giọng, cài đặt hệ thống và khóa bản quyền).
- **Ghi Nhớ Giọng Đọc / Mô Hình Đang Chọn & Gia Cố Online Edge TTS (`Voice Persistence & Atomic Edge TTS`)**:
  - Tự động lưu giữ giọng đọc và mô hình TTS đang chọn giữa các lần mở ứng dụng, đồng thời bổ sung kiểm tra tương thích ngôn ngữ kịch bản trước khi tổng hợp.
  - Chuyển quy trình ghi file Edge TTS sang cơ chế nguyên tử (`.tmp` + `os.replace`), bổ sung thử lại theo cấp số nhân và tự động đồng bộ độ lệch giờ máy chủ, ngăn chặn triệt để lỗi sinh tệp MP3 `0-byte`.
- **Nâng cấp Hậu kiểm Tự Hiệu Chỉnh Bất Biến Tham Số & Dò Tạp Âm Rít (`Hậu kiểm v4.5.4`)**:
  - **Tự hiệu chỉnh theo SNR & tốc độ nhả chữ từng câu (`Parameter-Invariant Post-QC`)**: Tự động cân chỉnh ngưỡng khoảng lặng theo nhiễu nền thực tế và tốc độ phát âm nội câu, kết hợp khôi phục tự động cụm từ bị chập mốc DTW / rớt Silero VAD giữa câu, giúp điều chỉnh các thông số nâng cao (`Mức hướng dẫn`, `Nhiệt độ vị trí`, `Khử nhiễu`) không gây bắt nhầm lỗi hoặc bỏ sót lỗi.
  - **Bù trễ mốc thời gian sau ký hiệu tiền tệ & bắt ngắt nhịp cụm khóa chặt (`Currency Shift & Fused Intensifiers`)**: Neo chuẩn lại biên từ khi Whisper gom ký hiệu tiền tệ (`$1,015`, `€`, `£`, `¥`) làm ẩn hộp thời gian của từ đơn vị (`dollars`, `cents`...), đồng thời bổ sung ngưỡng nhạy riêng cho các cụm định lượng nhấn mạnh không thể tách rời (`every single`, `any single`, `no single`, `each single`, `bất kỳ`, `bất cứ`).
  - **Phát hiện tạp âm rít thanh quản / vấp giọng hài tần số cao (`Harmonic Squeak Verifier`)**: Bắt chính xác các xung tạp âm rít hoặc đứt thanh môn bất thường ngay cả khi Whisper có ngữ cảnh gộp ẩn vào từ ngắn với độ tin cậy cao.

## [1.0.6] — 2026-11-27

### Fixed & Improved
- **Giữ Sống Phiên Làm Việc Đa Tab & Khôi Phục Audio Tạm Từ Ổ Đĩa (`Workspace Keep-Alive & Session Recovery`)**:
  - Giữ trạng thái mounted (`Keep-Alive`) cho các tab sản xuất (`TTS`, `Hội thoại`, `Phụ đề`, `Dịch & Lồng tiếng`, `Nhân bản giọng`) khi chuyển qua lại giữa các tab, giữ nguyên 100% danh sách đoạn audio chưa xuất, kết quả Hậu kiểm, vị trí cuộn trang và tiến trình đang chạy ngầm.
  - Bổ sung lưu trữ & tự động khôi phục phiên làm việc từ các tệp `.wav/.mp3` trong thư mục `scratch/` cho Tab TTS và Tab Hội thoại (bao gồm cả bảo toàn các đoạn không đổi khi chuyển `Soạn thảo ↔ Phòng thu` và tự động đồng bộ lại trạng thái khi người dùng dọn bộ nhớ tạm).
- **Bảo toàn Biên Từ Vựng Toàn Cục khi Chèn Nhịp Nghỉ Dấu Câu (`Lexical Boundary Conservation`)**:
  - Nâng cấp `enforce_punctuation_pauses` / `shape_internal_punctuation_pauses` tìm điểm hõm năng lượng tối ưu trên toàn dải hai từ theo tỷ lệ âm tiết và xác minh trực tiếp bằng lát cắt Whisper cô lập trước khi chèn khoảng lặng, ngăn chặn triệt để hiện tượng chèn nhầm khoảng lặng cắt đôi từ khi giọng đọc nối liền không ngắt tại dấu câu (ví dụ `"acceleration, so"`, `"niche,"`, `"according"`, `"and"`).
- **Nâng cấp Hậu kiểm Âm học & Cú pháp Toàn Cục (`Hậu kiểm v4.5.2`)**:
  - **Pass 3A-Onset (Vấp phụ âm tắc/tắc-xát vô thanh đầu từ)**: Bắt chính xác các nhịp vấp bật âm vô thanh bị bỏ dở trước khoảng đóng thanh môn (`"put [ch-] trucks"`, `/tʃ, p, t, k/`) bằng phổ 32 băng tần đồng dạng kết hợp đối chứng lát cắt cô lập.
  - **Hậu kiểm Đứt Từ Hai Chiều (`Bidirectional Broken-Word Detection`)**: Mở rộng bộ dò đứt từ sang cả 3 dạng hình học (giữa từ, đứt tiền tố sang từ trước, đứt hậu tố sang từ sau kể cả từ đơn âm tiết và qua dấu phẩy).
  - **Liên kết Cú pháp Chặt & Kháng Tụt Xác Suất Từ Chức Năng (`Syntactic Cohesion`)**: Thống nhất phân loại các cặp cú pháp gắn kết chặt (liên từ `or/and/but/nor`, mạo từ, giới từ, trợ động từ, đại từ + động từ) và hạ sàn xác suất cho từ chức năng ngắn đã khớp 1:1 với kịch bản, chấm dứt việc bỏ lọt khoảng ngắt sai sau liên từ/từ nối (`"...month, or | [360ms] | more than..."`).
- **Đồng bộ Phụ đề Nội Đoạn Chính Xác Từng Mẫu & Bảo Vệ Phụ Âm Đầu (`Subtitle Sync v2.3`)**:
  - **Bù trừ cắt gọt nội đoạn (`leadingTrimSec` + `compactedCuts`)**: Ghi nhận chính xác độ dài cắt đầu đoạn và các nhát thu gọn tiếng lấy hơi nội bộ trong `ai.assemble` để dịch chuyển mốc thời gian từng từ trước khi xuất SRT, xóa bỏ hoàn toàn độ trễ phụ đề `+400..+625ms` ở nửa sau bài dài.
  - **Bảo vệ cụm âm xát đầu câu & đồng bộ tạo lại chunk lẻ**: Neo lùi điểm bắt đầu giọng nói qua phụ âm xát vô thanh đầu câu (`/sp/` trong `"Speaking"`) để không cắt lẹm âm `/s/`, đồng thời lưu giữ khoảng lặng riêng từng chunk và ưu tiên ghép PCM WAV trực tiếp trong cửa sổ Hậu kiểm Hàng loạt.

## [1.0.5] — 2026-11-26

### Fixed & Improved
- **Đồng nhất Bước Cuối Xuất Phụ Đề theo chuẩn `Audio-Factory` (`Subtitle Sync v2.2`)**:
  - **Khử hoàn toàn lỗi trôi lệch tích lũy trên bài dài (`0.000s` drift)**: Lấy trực tiếp mốc biên thực tế `[startSec, endSec, durationSec]` từ bộ ghép file Master Audio (`fastWav.segments` / `assembleRes.segments`) thay vì cộng dồn khoảng lặng ước tính, chấm dứt hiện tượng phụ đề chạy sớm gần `5 giây` ở cuối bài 25–60 phút.
  - **Hợp nhất cổng tối ưu Word-level DP (`exportUnifiedMasterSubtitlesFromTts`) cho Tab TTS, Tab Phụ đề, Hội thoại và Hàng loạt**: Tự động ánh xạ `qualityReview.words` vào đúng timeline Master Audio để chạy bộ tối ưu Python `optimize_subtitles_v2` trong `~0.1s` (hoặc tự động chạy `generateMasterSubtitles` nếu tắt Hậu kiểm), giữ chuẩn cả định dạng số/viết tắt (`$400`, `$4,800`, `2026`, `AI`, `G20`) lẫn danh từ riêng trong kịch bản.
  - **Chuẩn hóa khổ phụ đề 1 dòng (`max_lines = 1`) theo `Audio-Factory`**: Mở khổ `16:9` 1 dòng lên `target_width=36, max_width=42, max_words=14` (`1:1` 1 dòng: `28/35`; `9:16` 1 dòng: `26/32`) kèm luật `SEMANTIC_OVERFLOW` và bảo vệ cụm trạng từ chỉ mức độ (`very closely`), loại bỏ hoàn toàn các cue chớp `< 0.8s` và `CPS > 20`.
- **Đồng bộ 100% Hậu kiểm (`v4.5.0`) giữa Tab TTS, Tab Hội thoại và Tab Hàng loạt**:
  - Đồng bộ `QUALITY_VALIDATOR_VERSION = "4.5.0"`, bổ sung chuẩn hóa nhịp nghỉ dấu câu (`enforcePunctuationPauses`) trước khi Hậu kiểm ở nhánh Hàng loạt Hội thoại, truyền thống nhất model Whisper đã chọn và khóa chống ghi đè kết quả bất đồng bộ khi người dùng sửa câu thoại.

## [1.0.4] — 2026-11-24

### Fixed & Improved
- **Kháng tiếng lấy hơi `< -30 dBFS` & Đồng bộ Phụ đề chính xác theo Waveform (`Subtitle Sync v2.1`)**:
  - **Tách hoàn toàn bộ dò sóng âm Phụ đề khỏi ngưỡng siêu nhạy của Hậu kiểm**: Xây dựng bộ đo bao năng lượng giọng nói kháng tiếng lấy hơi (`_compute_speech_envelope`, `_find_breath_immune_onset`, `_find_breath_immune_offset`) với sàn cứng `>= -28/-30 dBFS`, loại bỏ hoàn toàn lỗi đặt mốc phụ đề sớm `250–500ms` vào tiếng lấy hơi (`-48..-32 dBFS`) trong khi vẫn bảo toàn phụ âm gió thật đầu/cuối từ (`/s/, /f/, /ʃ/, /kʰ/`).
  - **Cắt gọn điểm kết thúc (`end`) & bỏ nối cầu qua khoảng nghỉ**: Ngăn bộ làm mượt kéo lùi điểm bắt đầu phụ đề sớm vào khoảng lặng (`<= 40ms` lead-in) và chỉ nối khoảng hở `< 80ms` khi đọc liền mạch, không dính đuôi phụ đề vào tiếng lấy hơi câu sau.
  - **Hỗ trợ căn sóng âm trực tiếp cho file Video (`.mp4/.mov/.mkv`) & bật Silero VAD**: Bổ sung giải mã audio qua `PyAV` cho container video và bật `vad_filter=True` cho Whisper khi bóc băng Master.
  - **Đồng bộ căn sóng âm cho cả xuất SRT ở Tab TTS & Xử lý Hàng loạt**: Đăng ký RPC nhẹ `subtitle.align_cues` căn chỉnh trực tiếp các cue TTS trên file Master Audio vừa ghép.
- **Nâng cấp Hậu kiểm Phát âm Lặp âm gió `/s/` (`Hậu kiểm v4.5.0`)**:
  - Bắt chính xác lỗi lặp 2 dấu `/s/` trên các từ đuôi `-sks / -sts / -sps` (như `"tasks"` bị nuốt âm `/k/` thành `"tass-sss"`) kể cả khi đứng trước dấu câu hoặc cuối câu, sử dụng phổ 32 băng tần bất biến theo độ dài (`_sibilant_spec32`) và đo ngưỡng đỉnh âm gió thuần (`ZCR >= 0.42`).

## [1.0.3] — 2026-11-24

### Added & Improved
- **Đồng bộ Timestamp Phụ đề chuẩn từng mili-giây (`Subtitle Sync v2.0`)**:
  - **Re-anchor biên từ theo năng lượng sóng âm (`_reanchor_words_with_waveform`)**: Tích hợp bộ căn chỉnh biên từ âm học từ `Audio-Factory` vào quy trình tạo phụ đề Master (`optimize_subtitles_v2`), khử hoàn toàn hiện tượng Whisper đặt mốc bắt đầu sớm `150–500ms` vào vùng im lặng hoặc hơi thở.
  - **Bắt điểm khởi âm bằng ngưỡng nhiễu nền thích ứng (`align_cues_to_audio_onset`)**: Tính ngưỡng nhiễu nền tự động (`10th percentile` RMS) kết hợp kiểm tra duy trì năng lượng giọng nói (`lookahead confirmation`) trong cửa sổ `800ms`, gỡ bỏ khóa cứng `min(word_start)` và tuyệt đối không vay lấn thời gian sang từ đang đọc của câu kế tiếp.
  - **Đồng bộ trực tiếp Word Timestamps từ Hậu kiểm sang TTS / Hàng loạt**: Lưu lại danh sách mốc thời gian từng từ đã re-anchor trong Hậu kiểm (`qualityReview.words`) và kết quả `segments` từ `ai.assemble` để gán timestamp chính xác cho từng mệnh đề phụ đề mà không cần chờ chạy lại ASR lần 2.

### Fixed
- **Nâng cấp Hậu kiểm Ngắt nghỉ Cú pháp (`Hậu kiểm v4.4.9`)**:
  - Bắt lỗi ngắt nghỉ bất thường giữa cụm chủ ngữ ngắn sau dấu phẩy và vị ngữ (`Every single year, the gas pump | quietly drains`), giữa ngoại động từ và trạng từ ước lượng trước tân ngữ số (`drains | roughly $2,400`), và giữa tân ngữ số lượng/tiền tệ với cụm giới từ bổ nghĩa liền sau (`$2,400 | out of`).

## [1.0.2] — 2026-11-23

### Fixed
- **Nâng cấp Hậu kiểm Âm học & Ngắt nghỉ (`Hậu kiểm v4.4.8`)**:
  - **Pass 3B (Lặp / kéo dài âm gió `/s/`)**: Mở rộng kiểm tra cho từ đứng trước số đếm (`specialists one`), bỏ qua gợn hơi thở nhẹ (`< -47 dB`) trong khoảng lặng sau âm gió, bổ sung ngưỡng bảo vệ ngữ âm cho đuôi kép `-sts / -sks / -sps`, và hỗ trợ bắt âm gió lặp tách rời giữa hai từ liền nhau cùng có âm gió (`...-s | s-...`).
  - **Ngắt nghỉ bất thường trong cụm (`ABNORMAL_PAUSE`)**: Bắt lỗi ngắt nghỉ sau lượng từ nhỏ bổ nghĩa trực tiếp cho danh từ (`one | metro area`) và cụm ngoại động từ V-ing + tính từ bổ nghĩa trước danh từ (`seeing top | medical specialists`), bao gồm cả trường hợp tiếng bật âm tắc yếu (`/p, t, k/`) tách đôi khoảng lặng.
  - **Khử cảnh báo giả do cắt biên từ nối liền**: Kiểm tra lại lát cắt 2 từ liên tục ở Step 3 khi biên phải của từ đa âm tiết bị cắt xuyên qua vùng sóng đang nói (khắc phục cảnh báo giả `"highway"` nghe thành `"Hi"`).

## [1.0.1] — 2026-11-22

### Added
- **Cài đặt thư mục Cache (bộ nhớ tạm)**:
  - Cho phép chọn thư mục Cache tùy chỉnh và khôi phục về mặc định (`<app_data>/scratch`) trong **Cài đặt → Chung**.
  - Đồng bộ toàn bộ `fs_scratch_dir`, sidecar (`TMP`/`TEMP`/`HF_HOME`/`TORCH_HOME`), installer và updater qua `settings/storage.json`, kèm kiểm tra an toàn đường dẫn & tệp đánh dấu `.voxlab-cache` để bảo vệ dữ liệu người dùng khi dọn bộ nhớ tạm.

### Fixed
- **Hậu kiểm Âm học (Pass 3B)**:
  - Bổ sung phát hiện lỗi lặp âm gió tách rời ở cuối từ (*detached coda sibilant echo*, ví dụ `/s/` lặp tách rời giữa hai từ không dấu câu) mà không làm ảnh hưởng đến các bộ dò hậu kiểm khác.

## [1.0.0] — 2026-11-15 (Initial Official Release)

### Added
- **Unified AI Voice, Subtitle, Dubbing & 5-Task Batch Studio**:
  - Full production workspaces for **Text to Speech**, **Hội thoại (Multi-Speaker Dialogue)**, **Voice Clone**, **Voice Library**, **Phụ đề (Whisper ASR)**, **Dịch & Lồng tiếng (WSOLA `1.20x` + Elastic Ripple Shift + Translation Gom Repair)**, and **Hàng loạt (5-Task Batch Queue)** with synchronized local (`Kokoro-82M`), cloned (`OmniVoice`, `Chatterbox Turbo`, `Qwen3-TTS 1.7B`), and online (`Edge TTS`, `Google Cloud TTS`) voices.
- **Acoustic & Lexical Post-QC Engine (`Hậu kiểm v4.4.6`)**:
  - 4-layer anti-ASR-mishearing protection: context-free vocabulary `hotwords`, General American flapped-`/ɾ/` homophones + compound/loanword normalization, waveform-energy word-boundary re-anchoring (`reanchor_asr_word_timestamps`), and context-aware isolated-slice verification (`verify_suspect_slice_in_context`).
  - Waveform envelope bridge validation (`measure_gap_acoustic_bridge_metrics`) + intra-word pause precision eliminating false `ABNORMAL_PAUSE` alerts on connected prosody while catching real hesitations, stutters, repeats, and swallowed words, with automatic background re-validation.
  - Canonical numeric/decimal/scale/unit & acronym span alignment (`number_normalizer.py`, `pronunciation.py`, `spokenTextNormalizer.ts`, `audio_quality.py`) preventing false missing-word alerts on spelled-out numbers, decimals, currency/units, and abbreviations.
- **Prosodic Punctuation Pause Shaping, Unified Subtitle Inspector & Preview Export**:
  - Real intra-chunk and inter-chunk prosodic punctuation pause shaping (`NGẮT NGHỈ`: `,`, `.`, `?!`, `:;`) across Local, Clone, and Online engines on both full runs, Merge & Export (`Ghép & xuất`), and single-chunk Regenerate (`Tạo lại`).
  - Unified **Phụ đề** inspector across TTS & Dialogue (`Mô hình`, `Tỷ lệ khung hình`, `Số dòng tối đa`, and parallel subtitle translation `Dịch phụ đề`) plus native OS Save As picker on `BottomAudioPlayer`.
- **Adaptive Container-Query Layout, Zero-Python Client Bootstrap & Commercial Security**:
  - Full-app responsive auto-scaling via CSS `@container` queries and fluid `clamp(...)` panels across **Lịch sử**, **Hàng loạt**, **Dịch & Lồng tiếng**, sidebars, drawers, and bottom audio player so tables and controls never overlap in compact windows.
  - Bundled standalone `uv.exe` + hardware-aware installer (`NVIDIA CUDA` vs `CPU`) with pre-bundled `Kokoro-82M` (`int8` ONNX) and manual model management in **Cài đặt → Mô hình**.
  - 4-layer Commercial Security Architecture (polymorphic Rust string cipher, `HMAC-SHA256` DPAPI license vault, mutual Host↔Sidecar `HMAC` handshake + PyArmor/BLAKE2b 256-bit sidecar vault, and hardened WebView2 CSP).
