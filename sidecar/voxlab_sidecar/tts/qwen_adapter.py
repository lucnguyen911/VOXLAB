"""Qwen3-TTS 1.7B Base adapter (QwenLM/Qwen3-TTS, Qwen/Qwen3-TTS-12Hz-1.7B-Base). Runtime: `qwen`.

Runs in its own venv because qwen-tts pins transformers 4.57.x. The Base variant only does
zero-shot voice cloning, so a reference clip and its transcript are mandatory.
"""
from __future__ import annotations

from collections import OrderedDict
import os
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

# ISO 639-1 → language names accepted by qwen_tts.
LANGUAGE_NAMES = {
    "zh": "Chinese", "en": "English", "ja": "Japanese", "ko": "Korean", "de": "German",
    "fr": "French", "ru": "Russian", "pt": "Portuguese", "es": "Spanish", "it": "Italian",
}

_QWEN_EXTRA_SPECS = (
    ("temperature", None, float, 0.1, 2.0),
    ("top_p", "topP", float, 0.1, 1.0),
    ("top_k", "topK", int, 1, 200),
    ("repetition_penalty", "repetitionPenalty", float, 1.0, 2.0),
    ("do_sample", "doSample", bool, None, None),
    ("subtalker_dosample", "subtalkerDosample", bool, None, None),
    ("subtalker_top_k", "subtalkerTopK", int, 1, 200),
    ("subtalker_top_p", "subtalkerTopP", float, 0.1, 1.0),
    ("subtalker_temperature", "subtalkerTemperature", float, 0.1, 2.0),
    ("max_new_tokens", "maxNewTokens", int, 256, 8192),
    ("non_streaming_mode", "nonStreamingMode", bool, None, None),
)


class QwenTtsAdapter(TtsEngineAdapter):
    capabilities = Capabilities(
        engine="qwen",
        display_name="Qwen3-TTS 1.7B Base",
        model_id="qwen3-tts-1.7b-base",
        supported_languages=tuple(LANGUAGE_NAMES),  # model card: 10 languages, no Vietnamese
        supports_vietnamese=False,
        supports_voice_clone=True,
        reference_audio_required=True,  # Base variant = voice clone only
        reference_text_required=True,   # ICL clone mode needs the reference transcript
        supports_cuda=True,
        supports_cpu=False,  # not verified on CPU
        supports_speed=True,  # pitch-preserving time-stretch postprocessing in TtsService
        model_size_mb=4334,
        sample_rate=24000,
        notes=("No Vietnamese.", "Reference audio and transcript required.", "Weights and code Apache-2.0."),
    )
    python_package = "qwen_tts"
    required_files = (
        "config.json", "generation_config.json", "model.safetensors", "vocab.json", "merges.txt",
        "tokenizer_config.json", "preprocessor_config.json", "speech_tokenizer/model.safetensors",
        "speech_tokenizer/config.json",
    )

    _VOICE_PROMPT_CACHE_MAX = 16

    def __init__(self) -> None:
        self._model = None
        self.device: str | None = None
        self._voice_prompt_cache: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._prompt_cache_lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _get_or_create_voice_prompt(
        self,
        ref_audio_path: str,
        ref_text: str | None,
        x_vector_only_mode: bool,
    ) -> Any | None:
        if self._model is None or not hasattr(self._model, "create_voice_clone_prompt"):
            return None
        try:
            abs_path = os.path.abspath(ref_audio_path)
            st = os.stat(abs_path)
            cache_key = (
                abs_path,
                int(st.st_mtime_ns),
                int(st.st_size),
                (ref_text or ""),
                bool(x_vector_only_mode),
            )
        except OSError:
            return None

        with self._prompt_cache_lock:
            if cache_key in self._voice_prompt_cache:
                self._voice_prompt_cache.move_to_end(cache_key)
                return self._voice_prompt_cache[cache_key]

        prompt_items = self._model.create_voice_clone_prompt(
            ref_audio=ref_audio_path,
            ref_text=ref_text,
            x_vector_only_mode=x_vector_only_mode,
        )
        with self._prompt_cache_lock:
            self._voice_prompt_cache[cache_key] = prompt_items
            self._voice_prompt_cache.move_to_end(cache_key)
            while len(self._voice_prompt_cache) > self._VOICE_PROMPT_CACHE_MAX:
                self._voice_prompt_cache.popitem(last=False)
        return prompt_items

    def load(self, model_dir: str, device: str) -> dict[str, Any]:
        if device != "cuda" or not cuda_available():
            raise SidecarError("DEVICE_UNAVAILABLE", "Qwen3-TTS requires CUDA (CPU execution not verified)")
        import torch
        from qwen_tts import Qwen3TTSModel

        configure_cuda_backends()

        # flash-attn is optional upstream and not available on Windows; use PyTorch SDPA.
        self._model = Qwen3TTSModel.from_pretrained(
            model_dir, device_map="cuda:0", dtype=torch.bfloat16, attn_implementation="sdpa")
        self.device = device
        trim_process_working_set()
        return cuda_load_summary("bfloat16", 24000)

    def synthesize(self, req: SynthesisRequest) -> tuple[np.ndarray, int]:
        import numpy as np

        language = LANGUAGE_NAMES.get(req.language, "Auto") if req.language else "Auto"
        kwargs: dict[str, Any] = {}
        extra = req.extra or {}
        apply_clamped_extra(kwargs, extra, _QWEN_EXTRA_SPECS)

        x_vec = extra.get("x_vector_only_mode", extra.get("xVectorOnlyMode"))
        x_vector_only_mode = bool(x_vec) if x_vec is not None else False

        prompt_items = (
            self._get_or_create_voice_prompt(req.ref_audio_path, req.ref_text, x_vector_only_mode)
            if req.ref_audio_path
            else None
        )
        if prompt_items is not None:
            wavs, sr = self._model.generate_voice_clone(
                text=req.text,
                language=language,
                voice_clone_prompt=prompt_items,
                **kwargs,
            )
        else:
            wavs, sr = self._model.generate_voice_clone(
                text=req.text,
                language=language,
                ref_audio=req.ref_audio_path,
                ref_text=req.ref_text,
                x_vector_only_mode=x_vector_only_mode,
                **kwargs,
            )
        return np.asarray(wavs[0], dtype=np.float32).reshape(-1), int(sr)

    def synthesize_batch(self, reqs: list[SynthesisRequest]) -> list[tuple[np.ndarray, int]]:
        import numpy as np

        if not reqs:
            return []
        if len(reqs) == 1:
            return [self.synthesize(reqs[0])]

        first = reqs[0]
        first_extra = first.extra or {}
        if not first.ref_audio_path or self._model is None or not hasattr(self._model, "create_voice_clone_prompt"):
            return [self.synthesize(r) for r in reqs]
        if not all(
            (r.ref_audio_path == first.ref_audio_path and (r.ref_text or "") == (first.ref_text or "") and (r.extra or {}) == first_extra)
            for r in reqs[1:]
        ):
            return [self.synthesize(r) for r in reqs]

        kwargs: dict[str, Any] = {}
        apply_clamped_extra(kwargs, first_extra, _QWEN_EXTRA_SPECS)
        x_vec = first_extra.get("x_vector_only_mode", first_extra.get("xVectorOnlyMode"))
        x_vector_only_mode = bool(x_vec) if x_vec is not None else False

        prompt_items = self._get_or_create_voice_prompt(first.ref_audio_path, first.ref_text, x_vector_only_mode)
        if prompt_items is None:
            return [self.synthesize(r) for r in reqs]

        # Qwen requires 1 VoiceClonePromptItem per text element in batch mode
        expanded_prompt = list(prompt_items) * len(reqs) if len(prompt_items) == 1 else list(prompt_items)
        languages = [LANGUAGE_NAMES.get(r.language, "Auto") if r.language else "Auto" for r in reqs]
        try:
            wavs, sr = self._model.generate_voice_clone(
                text=[r.text for r in reqs],
                language=languages,
                voice_clone_prompt=expanded_prompt,
                **kwargs,
            )
            sr_int = int(sr)
            return [(np.asarray(w, dtype=np.float32).reshape(-1), sr_int) for w in wavs]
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
