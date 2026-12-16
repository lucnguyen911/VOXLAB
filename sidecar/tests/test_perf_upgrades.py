"""Unit tests for Đợt 1 performance optimizations (caching, batching, fused QC, batched subtitle ASR)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import soundfile as sf

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from voxlab_sidecar import audio_ops, audio_quality, asr_engine
from voxlab_sidecar.tts.base import Capabilities, SynthesisRequest, TtsEngineAdapter
from voxlab_sidecar.tts.chatterbox_adapter import ChatterboxAdapter
from voxlab_sidecar.tts.omnivoice_adapter import OmniVoiceAdapter
from voxlab_sidecar.tts.qwen_adapter import QwenTtsAdapter
from voxlab_sidecar.tts.service import TtsService


def _make_speech_wav(path: str, duration_sec: float = 6.0, sr: int = 24000) -> None:
    t = np.linspace(0.0, duration_sec, int(round(duration_sec * sr)), endpoint=False, dtype=np.float32)
    wave = (0.18 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32)
    sf.write(path, wave, sr, subtype="PCM_16")


class TestOmniVoicePromptCacheAndBatch(unittest.TestCase):
    def test_prompt_cache_reuse_batching_and_oom_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ref_wav = os.path.join(tmpdir, "ref.wav")
            _make_speech_wav(ref_wav, duration_sec=6.0, sr=24000)

            create_calls: list[tuple[str, str, bool]] = []
            gen_calls: list[dict] = []

            class FakeOmniVoiceModel:
                sampling_rate = 24000

                def create_voice_clone_prompt(self, ref_audio, ref_text, preprocess_prompt=True):
                    create_calls.append((ref_audio, ref_text, bool(preprocess_prompt)))
                    return {"prompt_for": os.path.basename(ref_audio), "idx": len(create_calls)}

                def generate(self, **kwargs):
                    gen_calls.append(kwargs)
                    text = kwargs["text"]
                    if isinstance(text, list):
                        return [np.ones(2400, dtype=np.float32) * (i + 1) for i in range(len(text))]
                    return [np.ones(2400, dtype=np.float32)]

            adapter = OmniVoiceAdapter()
            adapter._model = FakeOmniVoiceModel()
            adapter.device = "cuda"

            # 1. Three sequential calls with same ref -> create_voice_clone_prompt called ONCE
            for i in range(3):
                wav, sr = adapter.synthesize(
                    SynthesisRequest(
                        text=f"Sentence number {i}.",
                        language="en",
                        ref_audio_path=ref_wav,
                        ref_text="Reference speaker transcript.",
                    )
                )
                self.assertEqual(sr, 24000)
                self.assertEqual(wav.shape, (2400,))

            self.assertEqual(len(create_calls), 1)
            for call in gen_calls:
                self.assertIn("voice_clone_prompt", call)
                self.assertNotIn("ref_audio", call)
                self.assertNotIn("ref_text", call)

            # 2. Batch synthesis -> 1 generate(text=[...]) call using the cached prompt
            gen_calls.clear()
            reqs = [
                SynthesisRequest(
                    text=f"Batch item {i} is ready.",
                    language="en",
                    ref_audio_path=ref_wav,
                    ref_text="Reference speaker transcript.",
                )
                for i in range(3)
            ]
            batch_out = adapter.synthesize_batch(reqs)
            self.assertEqual(len(batch_out), 3)
            self.assertEqual(len(create_calls), 1)
            self.assertEqual(len(gen_calls), 1)
            self.assertIsInstance(gen_calls[0]["text"], list)
            self.assertEqual(len(gen_calls[0]["text"]), 3)

            # 3. CUDA OOM in batch -> falls back cleanly to sequential synthesize()
            class OomBatchFakeModel(FakeOmniVoiceModel):
                def generate(self, **kwargs):
                    if isinstance(kwargs.get("text"), list):
                        raise RuntimeError("CUDA out of memory")
                    return super().generate(**kwargs)

            adapter._model = OomBatchFakeModel()
            fallback_out = adapter.synthesize_batch(reqs[:2])
            self.assertEqual(len(fallback_out), 2)

            # 4. unload() clears cache
            self.assertGreater(len(adapter._voice_prompt_cache), 0)
            adapter.unload()
            self.assertEqual(len(adapter._voice_prompt_cache), 0)


class TestQwenPromptCacheAndBatch(unittest.TestCase):
    def test_qwen_prompt_cache_and_batch_expand(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ref_wav = os.path.join(tmpdir, "ref_qwen.wav")
            _make_speech_wav(ref_wav, duration_sec=6.0, sr=24000)

            create_calls = 0
            gen_calls: list[dict] = []

            class FakeQwenModel:
                def create_voice_clone_prompt(self, ref_audio, ref_text=None, x_vector_only_mode=False):
                    nonlocal create_calls
                    create_calls += 1
                    return [{"ref_audio": ref_audio, "xvec": bool(x_vector_only_mode)}]

                def generate_voice_clone(self, **kwargs):
                    gen_calls.append(kwargs)
                    txt = kwargs["text"]
                    if isinstance(txt, list):
                        return [np.zeros(2400, dtype=np.float32) for _ in txt], 24000
                    return [np.zeros(2400, dtype=np.float32)], 24000

            adapter = QwenTtsAdapter()
            adapter._model = FakeQwenModel()
            adapter.device = "cuda"

            req = SynthesisRequest(
                text="First sentence.",
                language="en",
                ref_audio_path=ref_wav,
                ref_text="Hello world.",
            )
            adapter.synthesize(req)
            adapter.synthesize(req)
            self.assertEqual(create_calls, 1)
            self.assertIn("voice_clone_prompt", gen_calls[0])
            self.assertNotIn("ref_audio", gen_calls[0])

            out = adapter.synthesize_batch([req, req])
            self.assertEqual(len(out), 2)
            self.assertEqual(create_calls, 1)
            self.assertEqual(len(gen_calls[-1]["voice_clone_prompt"]), 2)
            self.assertEqual(len(gen_calls[-1]["text"]), 2)

            adapter.unload()
            self.assertEqual(len(adapter._voice_prompt_cache), 0)


class TestChatterboxCondsCache(unittest.TestCase):
    def test_chatterbox_caches_conditionals_and_restores_default(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ref_wav = os.path.join(tmpdir, "ref_cb.wav")
            _make_speech_wav(ref_wav, duration_sec=6.0, sr=24000)

            prep_calls: list[str] = []
            gen_calls: list[dict] = []

            class FakeChatterboxModel:
                sr = 24000
                conds = "default_conds"

                def prepare_conditionals(self, wav_fpath, exaggeration=0.0, norm_loudness=True):
                    prep_calls.append(wav_fpath)
                    self.conds = f"cloned_conds::{os.path.basename(wav_fpath)}"

                def generate(self, **kwargs):
                    gen_calls.append({"conds": self.conds, **kwargs})
                    return np.zeros(2400, dtype=np.float32)

            adapter = ChatterboxAdapter()
            adapter._model = FakeChatterboxModel()
            adapter._default_conds = adapter._model.conds
            adapter.device = "cuda"

            # > 400 chars forces ChatterboxAdapter to split into multiple parts
            long_text = " ".join([f"Sentence {i} speaks cleanly across the studio." for i in range(15)])
            self.assertGreater(len(long_text), 400)

            adapter.synthesize(SynthesisRequest(text=long_text, language="en", ref_audio_path=ref_wav))
            adapter.synthesize(SynthesisRequest(text="Short second chunk.", language="en", ref_audio_path=ref_wav))

            self.assertEqual(len(prep_calls), 1)
            self.assertGreaterEqual(len(gen_calls), 3)
            for c in gen_calls:
                self.assertNotIn("audio_prompt_path", c)
                self.assertTrue(str(c["conds"]).startswith("cloned_conds::"))

            # Switching back to no ref audio restores default_conds
            adapter.synthesize(SynthesisRequest(text="Default speaker.", language="en", ref_audio_path=None))
            self.assertEqual(gen_calls[-1]["conds"], "default_conds")


class TestTtsServiceMajorUnitsBatching(unittest.TestCase):
    def test_service_uses_synthesize_batch_when_major_units_split(self):
        batch_calls: list[list[SynthesisRequest]] = []

        class RecordingBatchAdapter(TtsEngineAdapter):
            capabilities = Capabilities(
                engine="dummy_batch",
                display_name="Dummy Batch",
                model_id="dummy-batch",
                supported_languages=("*",),
                supports_vietnamese=True,
                supports_voice_clone=False,
                reference_audio_required=False,
                reference_text_required=False,
                supports_cuda=True,
                supports_cpu=True,
                supports_speed=True,
                model_size_mb=10,
                sample_rate=24000,
            )

            def __init__(self):
                self._loaded = True

            @property
            def loaded(self) -> bool:
                return self._loaded

            def load(self, model_dir: str, device: str) -> dict:
                return {}

            def synthesize(self, req: SynthesisRequest):
                return np.ones(4800, dtype=np.float32) * 0.1, 24000

            def synthesize_batch(self, reqs: list[SynthesisRequest]):
                batch_calls.append(reqs)
                return [(np.ones(4800, dtype=np.float32) * 0.1, 24000) for _ in reqs]

            def unload(self) -> None:
                self._loaded = False

        adapter = RecordingBatchAdapter()
        svc = TtsService([adapter])
        svc._active = adapter
        ctx = MagicMock()
        ctx.cancelled = False

        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. Normal <= 360-char multi-sentence chunk stays whole for narrative context (no Tier 1 split)
            short_wav = os.path.join(tmpdir, "short.wav")
            res_short = svc.synthesize(
                "tts.synthesize",
                {
                    "engine": "dummy_batch",
                    "text": "First sentence is here. Second sentence follows!",
                    "language": "en",
                    "outputPath": short_wav,
                    "punctuationPauses": {
                        "comma": 0.2,
                        "period": 0.6,
                        "questionExclamation": 0.5,
                        "colonSemicolon": 0.4,
                    },
                },
                ctx,
            )
            self.assertTrue(os.path.isfile(short_wav))
            self.assertFalse(res_short["majorPunctuationSplit"])
            self.assertEqual(len(batch_calls), 0)

            # 2. Oversized > 360-char multi-sentence text still triggers safety Tier 1 split + synthesize_batch
            out_wav = os.path.join(tmpdir, "out.wav")
            long_text = (
                "With major industrial factories scaling up rapid domestic battery production across North America "
                "this quarter, local suppliers are racing to lock in raw lithium contracts ahead of the winter season. "
                "Meanwhile, legacy automakers continue struggling with high tooling costs, rigid supplier contracts, "
                "and fragmented dealer networks across multiple regional markets throughout the entire country right now!"
            )
            res = svc.synthesize(
                "tts.synthesize",
                {
                    "engine": "dummy_batch",
                    "text": long_text,
                    "language": "en",
                    "outputPath": out_wav,
                    "punctuationPauses": {
                        "comma": 0.2,
                        "period": 0.6,
                        "questionExclamation": 0.5,
                        "colonSemicolon": 0.4,
                    },
                },
                ctx,
            )
            self.assertTrue(os.path.isfile(out_wav))
            self.assertTrue(res["majorPunctuationSplit"])
            self.assertEqual(len(batch_calls), 1)
            self.assertEqual(len(batch_calls[0]), 2)


class TestShapeAndValidateParity(unittest.TestCase):
    def test_fused_shape_and_validate_matches_two_step_output(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_two_step = os.path.join(tmpdir, "two_step.wav")
            wav_fused = os.path.join(tmpdir, "fused.wav")

            sr = 24000
            dur = 2.0
            t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
            # Active speech across [0.15s..1.80s] with a quiet dip around 0.90s
            env = np.where((t >= 0.15) & (t <= 1.80), 0.2, 0.0).astype(np.float32)
            env[(t >= 0.88) & (t <= 0.96)] = 0.0005
            audio = env * np.sin(2.0 * np.pi * 240.0 * t).astype(np.float32)
            sf.write(wav_two_step, audio, sr, subtype="PCM_16")
            sf.write(wav_fused, audio, sr, subtype="PCM_16")

            fake_words = [
                SimpleNamespace(word=" Hello", start=0.18, end=0.52, probability=0.98),
                SimpleNamespace(word=" world", start=0.53, end=0.88, probability=0.97),
                SimpleNamespace(word=" welcome", start=0.96, end=1.35, probability=0.96),
                SimpleNamespace(word=" home.", start=1.36, end=1.76, probability=0.99),
            ]

            class FakeWhisper:
                def transcribe(self, *_args, **_kwargs):
                    return [SimpleNamespace(text="Hello world welcome home.", words=fake_words)], SimpleNamespace(
                        language="en", duration=dur
                    )

            fake_mgr = MagicMock()
            fake_mgr.current_model_id = "large-v3-turbo"
            fake_mgr.get_or_load.return_value = FakeWhisper()

            ctx = MagicMock()
            ctx.cancelled = False

            pauses = {"comma": 0.25, "period": 0.6, "questionExclamation": 0.5, "colonSemicolon": 0.4}
            text = "Hello world, welcome home."

            with (
                patch("voxlab_sidecar.asr_engine.AsrLifecycleManager.get_instance", return_value=fake_mgr),
                patch("voxlab_sidecar.asr_engine.resolve_whisper_model_dir", return_value=("C:/mock/whisper", "large-v3-turbo")),
            ):
                audio_quality._RECENT_PRIMARY_ASR_CACHE.clear()
                shape_res = audio_ops.enforce_punctuation_pauses(
                    "audio.enforce_punctuation_pauses",
                    {
                        "audioPath": wav_two_step,
                        "text": text,
                        "punctuationPauses": pauses,
                        "language": "en",
                        "speed": 1.0,
                        "asrModelId": "large-v3-turbo",
                    },
                    ctx,
                )
                qc_two_step = audio_quality.validate_audio_quality(
                    audio_path=wav_two_step,
                    text=text,
                    language="en",
                    model_id="large-v3-turbo",
                    speed=1.0,
                )

                audio_quality._RECENT_PRIMARY_ASR_CACHE.clear()
                fused_res = audio_ops.shape_and_validate_audio(
                    "audio.shape_and_validate",
                    {
                        "audioPath": wav_fused,
                        "text": text,
                        "punctuationPauses": pauses,
                        "language": "en",
                        "speed": 1.0,
                        "asrModelId": "large-v3-turbo",
                    },
                    ctx,
                )

            self.assertEqual(fused_res["shaped"], shape_res["shaped"])
            self.assertEqual(fused_res["editsCount"], shape_res["editsCount"])
            self.assertAlmostEqual(fused_res["durationSec"], shape_res["durationSec"], places=3)
            self.assertEqual(fused_res["quality"]["status"], qc_two_step["status"])
            self.assertEqual(fused_res["quality"]["issues"], qc_two_step["issues"])
            self.assertEqual(fused_res["quality"]["summary"], qc_two_step["summary"])


class TestOptionalBatchedTranscription(unittest.TestCase):
    def test_cpu_or_short_uses_standard_transcribe_and_batched_sets_without_timestamps_false(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            short_wav = os.path.join(tmpdir, "short.wav")
            _make_speech_wav(short_wav, duration_sec=5.0, sr=16000)

            model = MagicMock()
            model.transcribe.return_value = ([], SimpleNamespace(language="en", duration=5.0))

            # Short/mock model uses standard model.transcribe
            asr_engine.transcribe_with_optional_batching(
                model, short_wav, device="cuda", language="en", word_timestamps=True, vad_filter=True
            )
            model.transcribe.assert_called_once()

            # Long audio + real WhisperModel path -> BatchedInferencePipeline receives without_timestamps=False
            pipeline_calls: list[dict] = []

            class FakeBatchedPipeline:
                def __init__(self, model):
                    self.model = model

                def transcribe(self, audio_path, **kwargs):
                    pipeline_calls.append({"audio_path": audio_path, **kwargs})
                    return [], SimpleNamespace(language="en", duration=60.0)

            mgr = asr_engine.AsrLifecycleManager.get_instance()
            prev_model = mgr._model
            prev_pipe = mgr._batched_pipeline
            try:
                mgr._model = model
                mgr._batched_pipeline = None
                with (
                    patch("faster_whisper.WhisperModel", type(model)),
                    patch("faster_whisper.BatchedInferencePipeline", FakeBatchedPipeline),
                    patch("voxlab_sidecar.asr_engine._estimate_audio_duration_for_batching", return_value=120.0),
                ):
                    asr_engine.transcribe_with_optional_batching(
                        model,
                        short_wav,
                        device="cuda",
                        language="en",
                        word_timestamps=True,
                        vad_filter=True,
                        batch_size=8,
                    )
                self.assertEqual(len(pipeline_calls), 1)
                self.assertFalse(pipeline_calls[0]["without_timestamps"])
                self.assertTrue(pipeline_calls[0]["word_timestamps"])
                self.assertEqual(pipeline_calls[0]["batch_size"], 8)
            finally:
                mgr._model = prev_model
                mgr._batched_pipeline = prev_pipe


if __name__ == "__main__":
    unittest.main()
