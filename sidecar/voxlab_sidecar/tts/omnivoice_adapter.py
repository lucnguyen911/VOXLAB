"""OmniVoice adapter (k2-fsa/OmniVoice). Runtime: `core`."""
from __future__ import annotations

from collections import OrderedDict
import os
import re
import sys
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np
from ..protocol import SidecarError
from .base import (
    Capabilities,
    SynthesisRequest,
    TtsEngineAdapter,
    apply_clamped_extra,
    configure_cuda_backends,
    cuda_available,
    cuda_load_summary,
    release_torch_memory,
    trim_process_working_set,
)

_OMNIVOICE_EXTRA_SPECS = (
    ("num_step", "numStep", int, 4, 128),
    ("guidance_scale", "guidanceScale", float, 1.0, 10.0),
    ("denoise", None, bool, None, None),
    ("position_temperature", "positionTemperature", float, 0.0, 20.0),
    ("class_temperature", "classTemperature", float, 0.0, 5.0),
    ("postprocess_output", "postprocessOutput", bool, None, None),
    ("t_shift", "tShift", float, 0.01, 5.0),
    ("layer_penalty_factor", "layerPenaltyFactor", float, 0.0, 20.0),
    ("preprocess_prompt", "preprocessPrompt", bool, None, None),
    ("pad_duration", "padDuration", float, 0.0, 2.0),
    ("fade_duration", "fadeDuration", float, 0.0, 2.0),
    ("audio_chunk_duration", "audioChunkDuration", float, 5.0, 60.0),
    ("audio_chunk_threshold", "audioChunkThreshold", float, 10.0, 120.0),
)


def _find_default_sample() -> str | None:
    data_dir = os.environ.get("VOXLAB_DATA_DIR", "").strip()
    if data_dir:
        p = os.path.join(data_dir, "voices", "samples", "default_local.mp3")
        if os.path.isfile(p):
            return p
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        portable_p = os.path.abspath(os.path.join(exe_dir, "..", "..", "data", "voices", "samples", "default_local.mp3"))
        if os.path.isfile(portable_p):
            return portable_p
        frozen_p = os.path.join(exe_dir, "models", "default_local.mp3")
        if os.path.isfile(frozen_p):
            return frozen_p
    appdata = os.environ.get("APPDATA")
    if appdata:
        p = os.path.join(appdata, "com.voxlab.app", "voices", "samples", "default_local.mp3")
        if os.path.isfile(p):
            return p
    base = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "public", "audio", "samples", "default_local.mp3")
    )
    if os.path.isfile(base):
        return base
    return None


def _count_en_word_syllables(word: str) -> int:
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return 0
    if len(w) <= 3:
        return 1
    # Normalize common silent-vowel sequences before counting vowel groups
    w = re.sub(r"(?:tion|sion|cion|tious|cious|gion|llion|lion)", "shun", w)
    w = re.sub(r"([bcdfghjklmnpqrstvwxz])e(?=(?:own|share|line|side|time|way|work|make|mate|holder))", r"\1", w)
    groups = re.findall(r"[aeiouy]+", w)
    cnt = len(groups)
    if w.endswith("e") and not w.endswith(("le", "ye")) and cnt > 1:
        cnt -= 1
    elif w.endswith("es") and not re.search(r"(?:[cs]h|[sxz]|ge|ce)es$", w) and cnt > 1:
        cnt -= 1
    elif w.endswith("ed") and not w.endswith(("ted", "ded")) and cnt > 1:
        cnt -= 1
    return max(1, cnt)


def _int_to_en_syllables(n: int) -> int:
    if n < 0:
        n = abs(n)
    if n == 0:
        return 1
    if n < 20:
        # 7 (seven) and 13-19 (thirteen..) are 2 syl, 11 (eleven) is 3 syl, others 1 syl
        if n == 11 or n == 17:
            return 3
        if n == 7 or 13 <= n <= 19:
            return 2
        return 1
    if n < 100:
        tens, rem = divmod(n, 10)
        t_syl = 3 if tens == 7 else 2
        return t_syl + (_int_to_en_syllables(rem) if rem else 0)
    if n < 1000:
        h, rem = divmod(n, 100)
        return _int_to_en_syllables(h) + 2 + (_int_to_en_syllables(rem) if rem else 0)
    if n < 1_000_000:
        k, rem = divmod(n, 1000)
        return _int_to_en_syllables(k) + 2 + (_int_to_en_syllables(rem) if rem else 0)
    m, rem = divmod(n, 1_000_000)
    return _int_to_en_syllables(m) + 2 + (_int_to_en_syllables(rem) if rem else 0)


def _estimate_english_spoken_syllables(text: str) -> int:
    total = 0
    for tok in re.findall(r"[$€£¥]?\d[\d,]*(?:\.\d+)?%?|[A-Za-z]+(?:'[A-Za-z]+)?", text):
        if re.search(r"\d", tok):
            has_currency = tok[0] in "$€£¥"
            has_pct = tok.endswith("%")
            num_str = tok.lstrip("$€£¥").rstrip("%").replace(",", "")
            if "." in num_str:
                int_p, frac_p = num_str.split(".", 1)
                syl = (_int_to_en_syllables(int(int_p)) if int_p.isdigit() else 1) + 1 + max(1, len(frac_p))
            elif num_str.isdigit():
                syl = _int_to_en_syllables(int(num_str))
            else:
                syl = 2
            if has_currency:
                syl += 2  # "dollars"
            if has_pct:
                syl += 2  # "percent"
            total += syl
        else:
            total += _count_en_word_syllables(tok)
    return max(1, total)


def _estimate_punctuation_pause_sec(text: str) -> float:
    stripped = text.strip()
    total = 0.0
    for idx, ch in enumerate(stripped):
        if idx == len(stripped) - 1 and ch in ".!?":
            continue  # trailing punctuation has no following speech pause
        if ch == ",":
            total += 0.20
        elif ch in ";:":
            total += 0.28
        elif ch in ".!?":
            total += 0.45
    return total


_REF_DUR_CACHE_MAX = 32
_REF_DUR_CACHE: OrderedDict[tuple[str, int, int], tuple[float, float] | None] = OrderedDict()
_REF_DUR_CACHE_LOCK = threading.Lock()


def _measure_ref_durations_sec(ref_audio_path: str) -> tuple[float, float] | None:
    """Returns `(outer_active_span_sec, speech_only_sec)` for a reference audio file (cached by file stat)."""
    try:
        abs_path = os.path.abspath(ref_audio_path)
        st = os.stat(abs_path)
        cache_key = (abs_path, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        cache_key = None

    if cache_key is not None:
        with _REF_DUR_CACHE_LOCK:
            if cache_key in _REF_DUR_CACHE:
                _REF_DUR_CACHE.move_to_end(cache_key)
                return _REF_DUR_CACHE[cache_key]

    result: tuple[float, float] | None = None
    try:
        import numpy as np
        import soundfile as sf

        info = sf.info(ref_audio_path)
        raw_dur = float(info.duration)
        if raw_dur >= 1.0:
            data, sr = sf.read(ref_audio_path, dtype="float32", always_2d=True)
            if data.size > 0 and sr > 0:
                mono = data.mean(axis=1)
                frame = max(1, int(round(0.020 * sr)))
                if mono.size < frame:
                    result = (0.95 * raw_dur, 0.90 * raw_dur)
                else:
                    n_frames = mono.size // frame
                    rms = np.sqrt(np.mean(mono[: n_frames * frame].reshape(n_frames, frame) ** 2, axis=1))
                    active_mask = rms >= 0.008
                    active_idx = np.where(active_mask)[0]
                    if active_idx.size == 0:
                        result = (0.95 * raw_dur, 0.90 * raw_dur)
                    else:
                        outer_dur = ((int(active_idx[-1]) - int(active_idx[0]) + 1) * frame) / float(sr)
                        # Bridge 1-frame (20ms) stop closures inside active speech
                        bridged = active_mask.copy()
                        for k in range(1, bridged.size - 1):
                            if not bridged[k] and bridged[k - 1] and bridged[k + 1]:
                                bridged[k] = True
                        speech_only_dur = (int(np.sum(bridged)) * frame) / float(sr)
                        result = (
                            max(1.0, outer_dur) if outer_dur >= 1.0 else (0.95 * raw_dur),
                            max(0.8, speech_only_dur),
                        )
    except Exception:
        result = None

    if cache_key is not None:
        with _REF_DUR_CACHE_LOCK:
            _REF_DUR_CACHE[cache_key] = result
            _REF_DUR_CACHE.move_to_end(cache_key)
            while len(_REF_DUR_CACHE) > _REF_DUR_CACHE_MAX:
                _REF_DUR_CACHE.popitem(last=False)

    return result


def _estimate_calibrated_duration_sec(
    text: str,
    ref_text: str,
    ref_audio_path: str,
    speed: float | None = None,
) -> float | None:
    """Calibrates OmniVoice target duration for Latin/English-dominant text when
    RuleDurationEstimator over-allocates frames (which causes mid-sentence pauses and /s/->/ss/ stretching).
    Returns None when OmniVoice's native estimator is already well-aligned or text is non-English/short.
    """
    if not text or not ref_text or not ref_audio_path or not os.path.isfile(ref_audio_path):
        return None
    words = text.strip().split()
    if len(words) < 4:
        return None
    alpha_chars = [c for c in text if c.isalpha()]
    if not alpha_chars:
        return None
    ascii_alpha = sum(1 for c in alpha_chars if c.isascii())
    if (ascii_alpha / float(len(alpha_chars))) < 0.90:
        return None

    ref_durs = _measure_ref_durations_sec(ref_audio_path)
    if ref_durs is None:
        return None
    ref_outer_dur, ref_speech_dur = ref_durs
    if ref_outer_dur < 1.0 or ref_speech_dur < 0.8:
        return None

    eff_speed = float(speed) if (speed is not None and float(speed) > 0) else 1.0
    ref_syls = _estimate_english_spoken_syllables(ref_text)
    tgt_syls = _estimate_english_spoken_syllables(text)
    tgt_punct_sec = _estimate_punctuation_pause_sec(text)

    ref_syl_rate = max(3.0, min(6.0, ref_syls / ref_speech_dur))
    # Include ~15ms/word micro-closure allowance + punctuation pauses
    cal_dur = ((tgt_syls / ref_syl_rate) + (0.015 * len(words)) + tgt_punct_sec) / eff_speed

    try:
        from omnivoice.utils.duration import RuleDurationEstimator

        est = RuleDurationEstimator()
        ref_tokens = max(1, int(ref_outer_dur * 25.0))
        raw_tokens = max(1, int(est.estimate_duration(text, ref_text, ref_tokens)))
        raw_dur = (raw_tokens / 25.0) / eff_speed
    except Exception:
        return None

    if raw_dur > cal_dur * 1.06:
        min_ratio = 0.78 if len(words) <= 7 else 0.85
        calibrated = max(cal_dur, min_ratio * raw_dur)
        return round(max(0.5, min(300.0, calibrated)), 3)
    return None


class OmniVoiceAdapter(TtsEngineAdapter):
    capabilities = Capabilities(
        engine="omnivoice",
        display_name="OmniVoice",
        model_id="omnivoice",
        supported_languages=("*",),  # 600+ languages, Vietnamese included (docs/languages.md)
        supports_vietnamese=True,
        supports_voice_clone=True,
        reference_audio_required=False,  # "auto" voice mode works without a reference
        # Auto-transcribed locally with faster-whisper if omitted by caller
        reference_text_required=False,
        supports_cuda=True,
        supports_cpu=False,  # not verified on CPU yet
        supports_speed=True,
        model_size_mb=3116,
        sample_rate=24000,
        notes=("Weights CC-BY-NC-4.0; audio tokenizer under Boson Higgs Audio 2 Community License.",),
    )
    python_package = "omnivoice"
    required_files = ("config.json", "model.safetensors", "audio_tokenizer/model.safetensors")

    _VOICE_PROMPT_CACHE_MAX = 16

    def __init__(self) -> None:
        self._model = None
        self.device: str | None = None
        self._voice_prompt_cache: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._prompt_cache_lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _resolve_ref_audio_and_text(self, req: SynthesisRequest) -> tuple[str | None, str | None]:
        if req.ref_audio_path and os.path.isfile(req.ref_audio_path):
            ref_audio = req.ref_audio_path
            ref_txt = (req.ref_text or "").strip()
            if not ref_txt:
                from ..audio_ops import prepare_clone_reference

                ref_audio, ref_txt = prepare_clone_reference(req.ref_audio_path, req.ref_text, language=req.language)
            return ref_audio, ref_txt
        # Fallback to local default sample to guarantee speaker consistency across document chunks
        default_sample = _find_default_sample()
        if default_sample and os.path.isfile(default_sample):
            return default_sample, "Xin chào, đây là bản nghe thử giọng đọc mẫu trên VoxLab."
        return None, None

    def _get_or_create_voice_prompt(
        self,
        ref_audio: str,
        ref_text: str,
        preprocess_prompt: bool,
    ) -> Any | None:
        if self._model is None or not hasattr(self._model, "create_voice_clone_prompt"):
            return None
        try:
            abs_path = os.path.abspath(ref_audio)
            st = os.stat(abs_path)
            cache_key = (abs_path, int(st.st_mtime_ns), int(st.st_size), ref_text, bool(preprocess_prompt))
        except OSError:
            return None

        with self._prompt_cache_lock:
            if cache_key in self._voice_prompt_cache:
                self._voice_prompt_cache.move_to_end(cache_key)
                return self._voice_prompt_cache[cache_key]

        prompt = self._model.create_voice_clone_prompt(
            ref_audio=ref_audio,
            ref_text=ref_text,
            preprocess_prompt=preprocess_prompt,
        )
        with self._prompt_cache_lock:
            self._voice_prompt_cache[cache_key] = prompt
            self._voice_prompt_cache.move_to_end(cache_key)
            while len(self._voice_prompt_cache) > self._VOICE_PROMPT_CACHE_MAX:
                self._voice_prompt_cache.popitem(last=False)
        return prompt

    def load(self, model_dir: str, device: str) -> dict[str, Any]:
        import torch
        from omnivoice import OmniVoice

        if device != "cuda" or not cuda_available():
            raise SidecarError("DEVICE_UNAVAILABLE", "OmniVoice requires CUDA (CPU execution not verified)")

        configure_cuda_backends()

        self._model = OmniVoice.from_pretrained(model_dir, device_map="cuda:0", dtype=torch.float16)
        self.device = device

        # Warm up CUDA kernels so the user's first synthesis is instantaneous (~0.9s)
        try:
            self._model.generate(text="Khởi động", num_step=2)
        except Exception:
            pass

        trim_process_working_set()
        return cuda_load_summary("float16", int(self._model.sampling_rate))

    def synthesize(self, req: SynthesisRequest) -> tuple[np.ndarray, int]:
        import numpy as np
        import torch

        kwargs: dict[str, Any] = {"text": req.text}
        if req.language:
            kwargs["language"] = req.language
        if req.speed is not None:
            kwargs["speed"] = float(req.speed)

        extra = req.extra or {}
        apply_clamped_extra(kwargs, extra, _OMNIVOICE_EXTRA_SPECS)

        ref_audio, ref_txt = self._resolve_ref_audio_and_text(req)
        if ref_audio and ref_txt is not None:
            preprocess_prompt = bool(kwargs.get("preprocess_prompt", True))
            prompt = self._get_or_create_voice_prompt(ref_audio, str(ref_txt), preprocess_prompt)
            if prompt is not None:
                kwargs["voice_clone_prompt"] = prompt
            else:
                kwargs["ref_audio"] = ref_audio
                kwargs["ref_text"] = ref_txt
        else:
            # Deterministic seed fallback if no reference audio exists at all
            torch.manual_seed(42)
            if torch.cuda.is_available():
                torch.cuda.manual_seed_all(42)

        dur = extra.get("duration")
        if dur is not None and str(dur).strip() != "" and str(dur).lower() != "auto":
            try:
                dur_val = float(dur)
                if dur_val > 0:
                    kwargs["duration"] = max(0.1, min(300.0, dur_val))
            except (ValueError, TypeError):
                pass
        elif ref_audio and ref_txt:
            cal_dur = _estimate_calibrated_duration_sec(
                req.text,
                str(ref_txt),
                str(ref_audio),
                speed=req.speed,
            )
            if cal_dur is not None and cal_dur > 0:
                kwargs["duration"] = cal_dur

        audios = self._model.generate(**kwargs)
        return np.asarray(audios[0], dtype=np.float32), int(self._model.sampling_rate)

    def synthesize_batch(self, reqs: list[SynthesisRequest]) -> list[tuple[np.ndarray, int]]:
        import numpy as np
        import torch

        if not reqs:
            return []
        if len(reqs) == 1:
            return [self.synthesize(reqs[0])]

        # Only batch homogeneous requests sharing reference audio and inference extra config
        first = reqs[0]
        first_extra = first.extra or {}
        if not all(
            (r.ref_audio_path == first.ref_audio_path and (r.ref_text or "") == (first.ref_text or "") and (r.extra or {}) == first_extra)
            for r in reqs[1:]
        ):
            return [self.synthesize(r) for r in reqs]

        ref_audio, ref_txt = self._resolve_ref_audio_and_text(first)
        if self._model is None or not hasattr(self._model, "create_voice_clone_prompt"):
            return [self.synthesize(r) for r in reqs]

        batch_kwargs: dict[str, Any] = {"text": [r.text for r in reqs]}
        if any(r.language for r in reqs):
            batch_kwargs["language"] = [r.language for r in reqs]
        if any(r.speed is not None for r in reqs):
            batch_kwargs["speed"] = [float(r.speed) if r.speed is not None else None for r in reqs]

        apply_clamped_extra(batch_kwargs, first_extra, _OMNIVOICE_EXTRA_SPECS)

        if ref_audio and ref_txt is not None:
            preprocess_prompt = bool(batch_kwargs.get("preprocess_prompt", True))
            prompt = self._get_or_create_voice_prompt(ref_audio, str(ref_txt), preprocess_prompt)
            if prompt is not None:
                batch_kwargs["voice_clone_prompt"] = prompt
            else:
                batch_kwargs["ref_audio"] = ref_audio
                batch_kwargs["ref_text"] = ref_txt
        else:
            torch.manual_seed(42)
            if torch.cuda.is_available():
                torch.cuda.manual_seed_all(42)

        dur = first_extra.get("duration")
        if dur is not None and str(dur).strip() != "" and str(dur).lower() != "auto":
            try:
                dur_val = float(dur)
                if dur_val > 0:
                    batch_kwargs["duration"] = max(0.1, min(300.0, dur_val))
            except (ValueError, TypeError):
                pass
        elif ref_audio and ref_txt:
            cal_durs = [
                _estimate_calibrated_duration_sec(r.text, str(ref_txt), str(ref_audio), speed=r.speed)
                for r in reqs
            ]
            if any(d is not None and d > 0 for d in cal_durs):
                batch_kwargs["duration"] = [d if (d is not None and d > 0) else None for d in cal_durs]

        try:
            audios = self._model.generate(**batch_kwargs)
            sr = int(self._model.sampling_rate)
            return [(np.asarray(a, dtype=np.float32), sr) for a in audios]
        except RuntimeError as e:
            if "out of memory" in str(e).lower():
                release_torch_memory()
                return [self.synthesize(r) for r in reqs]
            raise

    def unload(self) -> None:
        self._model = None
        self.device = None
        with self._prompt_cache_lock:
            self._voice_prompt_cache.clear()
        release_torch_memory()
