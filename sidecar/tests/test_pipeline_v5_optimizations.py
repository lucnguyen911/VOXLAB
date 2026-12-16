"""Unit & regression tests for Pipeline v5 Optimizations (squeak cleaner, batching, bidirectional pause shaping)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import soundfile as sf

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from voxlab_sidecar import audio_ops, audio_quality, number_normalizer
from voxlab_sidecar.tts.base import Capabilities, SynthesisRequest, TtsEngineAdapter
from voxlab_sidecar.tts.service import TtsService, prepare_spoken_text_for_tts

REAL_TAXES_WAV = (
    r"C:\Users\lucng\.gemini\antigravity\brain\96398f95-e4a3-44bb-919e-939c7acdfaa5"
    r"\.user_uploaded\uploaded_media_1797275981048.wav"
)


class _Ctx:
    cancelled = False

    def progress(self, *_a):
        pass

    def check_cancelled(self):
        pass


def _complex_speech_burst(dur_sec: float, sr: int = 24000, amp: float = 0.45) -> np.ndarray:
    t = np.linspace(0.0, dur_sec, int(round(dur_sec * sr)), endpoint=False, dtype=np.float32)
    wave = (
        0.55 * np.sin(2.0 * np.pi * 195.0 * t)
        + 0.30 * np.sin(2.0 * np.pi * 520.0 * t)
        + 0.15 * np.sin(2.0 * np.pi * 1180.0 * t)
    )
    return (amp * wave).astype(np.float32)


def _squeak_tone(dur_sec: float, sr: int = 24000, freq: float = 3500.0, amp: float = 0.18) -> np.ndarray:
    t = np.linspace(0.0, dur_sec, int(round(dur_sec * sr)), endpoint=False, dtype=np.float32)
    return (amp * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


class TestSqueakCleanerAndLeadingArtifact(unittest.TestCase):
    def test_real_wav_leading_squeak_trimmed_with_speech_intact(self):
        if not os.path.exists(REAL_TAXES_WAV):
            self.skipTest(f"Real sample WAV not available: {REAL_TAXES_WAV}")
        audio, sr = sf.read(REAL_TAXES_WAV, dtype="float32")
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        orig_dur = float(audio.size) / float(sr)

        cleaned, lead_info = audio_ops.detect_and_filter_leading_artifact(audio, sr)
        cleaned2, squeak_info = audio_ops.clean_isolated_squeak_artifacts(cleaned, sr)
        new_dur = float(cleaned2.size) / float(sr)

        self.assertNotEqual(lead_info.get("action"), "none")
        self.assertGreater(orig_dur - new_dur, 0.20)
        self.assertGreater(float(np.max(np.abs(cleaned2))), 0.70)
        self.assertIn("trailingCleaned", squeak_info)

    def test_clean_isolated_squeak_artifacts_trailing_internal_and_fricative_guard(self):
        sr = 24000
        speech1 = _complex_speech_burst(0.55, sr=sr, amp=0.45)
        sil_mid = np.zeros(int(round(0.22 * sr)), dtype=np.float32)
        squeak = _squeak_tone(0.04, sr=sr, freq=3500.0, amp=0.14)
        speech2 = _complex_speech_burst(0.55, sr=sr, amp=0.45)

        # Case 1: trailing narrowband squeak after 180ms silence
        clip_trail = np.concatenate([speech1, np.zeros(int(round(0.18 * sr)), dtype=np.float32), squeak, np.zeros(int(round(0.05 * sr)), dtype=np.float32)])
        out_trail, info_trail = audio_ops.clean_isolated_squeak_artifacts(clip_trail, sr)
        sq_start = speech1.size + int(round(0.18 * sr))
        sq_end = sq_start + squeak.size
        self.assertTrue(bool(info_trail.get("trailingCleaned")))
        self.assertLess(float(np.sqrt(np.mean(out_trail[sq_start:sq_end] ** 2))), 0.01)
        self.assertGreater(float(np.sqrt(np.mean(out_trail[: speech1.size] ** 2))), 0.15)

        # Case 2: internal narrowband squeak inside 480ms silence gap
        clip_internal = np.concatenate([speech1, sil_mid, squeak, sil_mid, speech2])
        out_int, info_int = audio_ops.clean_isolated_squeak_artifacts(clip_internal, sr)
        int_sq0 = speech1.size + sil_mid.size
        int_sq1 = int_sq0 + squeak.size
        self.assertGreaterEqual(int(info_int.get("internalCleaned", 0)), 1)
        self.assertLess(float(np.sqrt(np.mean(out_int[int_sq0:int_sq1] ** 2))), 0.01)
        self.assertGreater(float(np.sqrt(np.mean(out_int[: speech1.size] ** 2))), 0.15)
        self.assertGreater(float(np.sqrt(np.mean(out_int[-speech2.size :] ** 2))), 0.15)

        # Case 3: clean speech + sustained broadband noise (>150ms) should NOT be mistaken for isolated narrowband squeak
        rng = np.random.default_rng(7)
        sustained_broadband = (0.14 * rng.standard_normal(int(round(0.18 * sr)))).astype(np.float32)
        clip_clean = np.concatenate([speech1, sustained_broadband])
        out_clean, info_clean = audio_ops.clean_isolated_squeak_artifacts(clip_clean, sr)
        self.assertEqual(int(info_clean.get("internalCleaned", 0)), 0)
        self.assertGreater(float(np.sqrt(np.mean(out_clean[-sustained_broadband.size :] ** 2))), 0.08)


class TestTtsServiceSynthesizeBatch(unittest.TestCase):
    def test_synthesize_batch_groups_and_preserves_order_with_long_text_fallback(self):
        batch_calls: list[list[str]] = []
        single_calls: list[str] = []

        class _FakeBatchAdapter(TtsEngineAdapter):
            capabilities = Capabilities(
                engine="omnivoice",
                display_name="OmniVoice",
                model_id="omnivoice",
                supported_languages=("*",),
                supports_vietnamese=True,
                supports_voice_clone=True,
                reference_audio_required=False,
                reference_text_required=False,
                supports_cuda=True,
                supports_cpu=True,
                supports_speed=True,
                model_size_mb=3116,
                sample_rate=24000,
            )

            def __init__(self):
                self.device = "cpu"
                self._loaded = True

            @property
            def loaded(self) -> bool:
                return self._loaded

            def load(self, model_dir: str, device: str) -> dict:
                self._loaded = True
                return {}

            def synthesize(self, req: SynthesisRequest):
                single_calls.append(req.text)
                return _complex_speech_burst(0.4, sr=24000), 24000

            def synthesize_batch(self, reqs: list[SynthesisRequest]):
                batch_calls.append([r.text for r in reqs])
                return [(_complex_speech_burst(0.35 + 0.05 * idx, sr=24000), 24000) for idx, _ in enumerate(reqs)]

            def unload(self) -> None:
                self._loaded = False

        with tempfile.TemporaryDirectory() as tmpdir:
            adapter = _FakeBatchAdapter()
            svc = TtsService([adapter])
            svc._active = adapter
            long_text = (
                "First detailed paragraph sentence explores how modern factory automation increases throughput smoothly, "
                "reduces manual error rates across long industrial shifts, and keeps quality high. "
                "Second comprehensive sentence explains why battery cell manufacturing demands strict humidity control, "
                "precise robotic alignment, and automated optical inspection at every station."
            )
            self.assertGreater(len(long_text), 360)

            out_paths = [os.path.join(tmpdir, f"item_{i}.wav") for i in range(4)]
            resp = svc.synthesize_batch(
                "tts.synthesize_batch",
                {
                    "engine": "omnivoice",
                    "language": "en",
                    "punctuationPauses": {
                        "comma": 0.22,
                        "period": 0.65,
                        "questionExclamation": 0.55,
                        "colonSemicolon": 0.4,
                    },
                    "items": [
                        {"text": "Short one.", "outputPath": out_paths[0]},
                        {"text": "Short two.", "outputPath": out_paths[1]},
                        {"text": "Short three.", "outputPath": out_paths[2]},
                        {"text": long_text, "outputPath": out_paths[3]},
                    ],
                },
                _Ctx(),
            )

            results = resp["results"]
            self.assertEqual(len(results), 4)
            # Items 0, 1, 2 were batched in a single adapter.synthesize_batch call
            self.assertEqual(len(batch_calls), 2)  # batch_calls[0] = 3 short items; batch_calls[1] = 2 split sentences from long_text
            self.assertEqual(len(batch_calls[0]), 3)
            self.assertEqual(len(single_calls), 0)
            for idx, p in enumerate(out_paths):
                self.assertTrue(os.path.exists(p), f"Missing output WAV {p}")
                self.assertEqual(results[idx]["outputPath"], p)
            self.assertFalse(results[0]["majorPunctuationSplit"])
            self.assertTrue(results[3]["majorPunctuationSplit"])


class TestBidirectionalPauseShapingAndAssemble(unittest.TestCase):
    def test_assemble_two_way_trim_and_pad_with_target_pause_ms(self):
        sr = 24000
        with tempfile.TemporaryDirectory() as tmpdir:
            sil_350 = np.zeros(int(round(0.35 * sr)), dtype=np.float32)
            sp = _complex_speech_burst(0.5, sr=sr, amp=0.45)
            wav_a = os.path.join(tmpdir, "a.wav")
            wav_b = os.path.join(tmpdir, "b.wav")
            sf.write(wav_a, np.concatenate([sp, sil_350]), sr, subtype="PCM_16")
            sf.write(wav_b, np.concatenate([sil_350, sp]), sr, subtype="PCM_16")

            out_trim = os.path.join(tmpdir, "trimmed.wav")
            res_trim = audio_ops.assemble(
                "audio.assemble",
                {
                    "inputs": [{"path": wav_a, "targetPauseMs": 200}, {"path": wav_b}],
                    "outputPath": out_trim,
                    "format": "wav",
                },
                _Ctx(),
            )
            # Original speech (1.0s) + 0.70s silence would be ~1.70s; 2-way trim targets ~1.20s (allowing 50ms safety pad)
            self.assertLess(res_trim["durationSec"], 1.32)
            self.assertGreater(res_trim["durationSec"], 1.12)

            out_pad = os.path.join(tmpdir, "padded.wav")
            res_pad = audio_ops.assemble(
                "audio.assemble",
                {
                    "inputs": [{"path": wav_a, "targetPauseMs": 950}, {"path": wav_b}],
                    "outputPath": out_pad,
                    "format": "wav",
                },
                _Ctx(),
            )
            self.assertGreaterEqual(res_pad["durationSec"], 1.90)

    def test_shape_internal_punctuation_pauses_trims_excess_breath_gap_and_caps_verify_budget(self):
        sr = 24000
        # 1. Bidirectional trim when gap (>= 0.50s) contains a soft -34 dB breath and exceeds target comma (0.18s)
        sp_word = _complex_speech_burst(0.24, sr=sr, amp=0.42)
        t_br = np.linspace(0.0, 0.52, int(round(0.52 * sr)), endpoint=False, dtype=np.float32)
        soft_breath = (0.015 * np.sin(2.0 * np.pi * 160.0 * t_br)).astype(np.float32)
        audio = np.concatenate([sp_word, np.zeros(int(round(0.03 * sr)), dtype=np.float32), sp_word, soft_breath, sp_word, np.zeros(int(round(0.03 * sr)), dtype=np.float32), sp_word])
        # Word boundaries matching segments above:
        # w0 [0.00, 0.24], w1 [0.27, 0.51], w2 [1.03, 1.27], w3 [1.30, 1.54]
        asr_words = [
            {"word": "Hello", "startSec": 0.00, "endSec": 0.24, "probability": 0.99},
            {"word": "world", "startSec": 0.27, "endSec": 0.51, "probability": 0.99},
            {"word": "goodbye", "startSec": 1.03, "endSec": 1.27, "probability": 0.99},
            {"word": "now", "startSec": 1.30, "endSec": 1.54, "probability": 0.99},
        ]
        shaped, _, edits = audio_ops.shape_internal_punctuation_pauses(
            audio,
            sr,
            "Hello world, goodbye now.",
            {"comma": 0.18, "period": 0.6, "questionExclamation": 0.5, "colonSemicolon": 0.4},
            asr_words,
            speed=1.0,
        )
        self.assertGreaterEqual(len(edits), 1)
        self.assertEqual(edits[0]["mode"], "trim")
        self.assertLess(shaped.size, audio.size - int(round(0.15 * sr)))

        # 2. Verify lexical verification budget is capped at <= 4 calls across >4 tight comma boundaries
        words_text = "One, two, three, four, five, six, seven."
        word_names = ["One", "two", "three", "four", "five", "six", "seven"]
        pieces = []
        w_objs = []
        cur_t = 0.0
        for idx, wn in enumerate(word_names):
            pieces.append(_complex_speech_burst(0.22, sr=sr, amp=0.40))
            w_objs.append({"word": wn, "startSec": cur_t, "endSec": cur_t + 0.22, "probability": 0.99})
            cur_t += 0.22
            if idx < len(word_names) - 1:
                pieces.append(np.zeros(int(round(0.06 * sr)), dtype=np.float32))
                cur_t += 0.06
        tight_audio = np.concatenate(pieces)

        transcribe_calls = 0

        class _CountingWhisper:
            def transcribe(self, *_args, **_kwargs):
                nonlocal transcribe_calls
                transcribe_calls += 1
                seg = SimpleNamespace(
                    words=[
                        SimpleNamespace(word="One", start=0.05, end=0.20, probability=0.99),
                        SimpleNamespace(word="two", start=0.28, end=0.45, probability=0.99),
                    ]
                )
                return [seg], SimpleNamespace(language="en")

        with patch("voxlab_sidecar.audio_quality._run_isolated_whisper_slice_raw", side_effect=lambda *a, **kw: _CountingWhisper().transcribe()):
            audio_ops.shape_internal_punctuation_pauses(
                tight_audio,
                sr,
                words_text,
                {"comma": 0.25, "period": 0.6, "questionExclamation": 0.5, "colonSemicolon": 0.4},
                w_objs,
                speed=1.0,
                whisper_model=object(),
                lang_code="en",
            )
        self.assertLessEqual(transcribe_calls, 4)


class TestHyphenNumberCodesAndCompounds(unittest.TestCase):
    def test_prepare_spoken_text_removes_hyphen_only_on_non_range_number_codes(self):
        c25 = (
            "The redesigned Semi switches completely to Tesla's own larger 46-80 cells "
            "manufactured inside its domestic factory network right alongside the "
            "1.7-million-square-foot Nevada truck plant, feeding a zero-human-touch pack assembly line."
        )
        res = prepare_spoken_text_for_tts(c25, language="en", engine="omnivoice")
        self.assertEqual(res["sourceText"], c25)
        self.assertIn("larger 46 80 cells", res["spokenText"])
        self.assertIn("1.7-million-square-foot", res["spokenText"])
        self.assertIn("zero-human-touch", res["spokenText"])

        # True ranges and statutory citations keep hyphens untouched
        for preserved in ("takes 10-15 minutes to charge", "drops 10-15%", "Public Law 119-21."):
            r = prepare_spoken_text_for_tts(preserved, language="en", engine="omnivoice")
            self.assertEqual(r["spokenText"], preserved)

    def test_chunk25_alignment_and_hyphen_to_misread_detection(self):
        c25 = (
            "The redesigned Semi switches completely to Tesla's own larger 46-80 cells "
            "manufactured inside its domestic factory network right alongside the "
            "1.7-million-square-foot Nevada truck plant, feeding a zero-human-touch pack assembly line."
        )
        base_asr = [
            {"word": "The", "startSec": 0.15, "endSec": 0.45, "probability": 0.95},
            {"word": "redesigned", "startSec": 0.45, "endSec": 0.95, "probability": 0.97},
            {"word": "Semi", "startSec": 0.95, "endSec": 1.30, "probability": 0.85},
            {"word": "switches", "startSec": 1.30, "endSec": 1.70, "probability": 0.90},
            {"word": "completely", "startSec": 1.70, "endSec": 2.20, "probability": 0.97},
            {"word": "to", "startSec": 2.20, "endSec": 2.45, "probability": 0.99},
            {"word": "Tesla's", "startSec": 2.45, "endSec": 2.95, "probability": 0.99},
            {"word": "own", "startSec": 2.95, "endSec": 3.20, "probability": 0.99},
            {"word": "larger", "startSec": 3.20, "endSec": 3.60, "probability": 0.98},
        ]
        tail_asr = [
            {"word": "cells,", "startSec": 4.49, "endSec": 5.03, "probability": 0.95},
            {"word": "manufactured", "startSec": 5.19, "endSec": 5.79, "probability": 0.99},
            {"word": "inside", "startSec": 5.79, "endSec": 6.11, "probability": 0.99},
            {"word": "its", "startSec": 6.11, "endSec": 6.43, "probability": 0.99},
            {"word": "domestic", "startSec": 6.43, "endSec": 6.85, "probability": 0.99},
            {"word": "factory", "startSec": 6.85, "endSec": 7.35, "probability": 0.99},
            {"word": "network,", "startSec": 7.35, "endSec": 7.77, "probability": 0.99},
            {"word": "right", "startSec": 7.91, "endSec": 8.09, "probability": 0.99},
            {"word": "alongside", "startSec": 8.09, "endSec": 8.53, "probability": 0.99},
            {"word": "the", "startSec": 8.53, "endSec": 8.75, "probability": 0.99},
            {"word": "1", "startSec": 8.75, "endSec": 8.99, "probability": 0.99},
            {"word": ".7", "startSec": 8.99, "endSec": 9.59, "probability": 0.99},
            {"word": "million", "startSec": 9.59, "endSec": 9.87, "probability": 0.90},
            {"word": "-square", "startSec": 9.87, "endSec": 10.27, "probability": 0.85},
            {"word": "-foot", "startSec": 10.27, "endSec": 10.52, "probability": 0.99},
            {"word": "Nevada", "startSec": 10.63, "endSec": 10.81, "probability": 0.99},
            {"word": "truck", "startSec": 10.81, "endSec": 11.28, "probability": 0.98},
            {"word": "plant,", "startSec": 11.45, "endSec": 11.66, "probability": 0.99},
            {"word": "feeding", "startSec": 11.98, "endSec": 12.23, "probability": 0.99},
            {"word": "a", "startSec": 12.23, "endSec": 12.43, "probability": 1.00},
            {"word": "zero", "startSec": 12.43, "endSec": 12.75, "probability": 0.91},
            {"word": "-human", "startSec": 12.75, "endSec": 13.11, "probability": 0.97},
            {"word": "-touch", "startSec": 13.11, "endSec": 13.45, "probability": 0.85},
            {"word": "pack", "startSec": 13.45, "endSec": 13.69, "probability": 0.88},
            {"word": "assembly", "startSec": 13.69, "endSec": 14.13, "probability": 0.99},
            {"word": "line.", "startSec": 14.13, "endSec": 14.51, "probability": 0.99},
        ]

        # 1. Both '4680' and '46' '80' pass with ZERO issues (and 1.7-million-square-foot has 0 false warnings)
        for mid_asr in (
            [{"word": "4680", "startSec": 3.65, "endSec": 4.49, "probability": 0.99}],
            [
                {"word": "46", "startSec": 3.65, "endSec": 4.05, "probability": 0.99},
                {"word": "80", "startSec": 4.05, "endSec": 4.49, "probability": 0.99},
            ],
        ):
            raw = audio_quality.analyze_word_alignment_issues(
                c25, base_asr + mid_asr + tail_asr, language="en", core_scope=True, skip_legacy_pauses=True
            )
            core = audio_quality._reduce_to_core_defects(raw, base_asr + mid_asr + tail_asr)
            self.assertEqual(core, [], f"Expected 0 core issues, got {core}")

        # 2. If TTS misreads '46-80' as '46 to 80', Post-QC catches it and preserves through _reduce_to_core_defects
        bad_mid = [
            {"word": "46", "startSec": 3.65, "endSec": 3.95, "probability": 0.99},
            {"word": "to", "startSec": 3.95, "endSec": 4.15, "probability": 0.96},
            {"word": "80", "startSec": 4.15, "endSec": 4.49, "probability": 0.99},
        ]
        bad_asr = base_asr + bad_mid + tail_asr
        raw_bad = audio_quality.analyze_word_alignment_issues(
            c25, bad_asr, language="en", core_scope=True, skip_legacy_pauses=True
        )
        core_bad = audio_quality._reduce_to_core_defects(raw_bad, bad_asr)
        self.assertTrue(
            any(iss.get("code") == "EXTRA_WORD" and iss.get("hyphenNumberToMisread") for iss in core_bad),
            f"Expected hyphenNumberToMisread EXTRA_WORD in {core_bad}",
        )

        # 3. Valid range 'takes 10-15 minutes' read as '10 to 15' has 0 issues
        rng_asr = [
            {"word": "takes", "startSec": 0.1, "endSec": 0.4, "probability": 0.99},
            {"word": "10", "startSec": 0.4, "endSec": 0.7, "probability": 0.99},
            {"word": "to", "startSec": 0.7, "endSec": 0.9, "probability": 0.98},
            {"word": "15", "startSec": 0.9, "endSec": 1.2, "probability": 0.99},
            {"word": "minutes", "startSec": 1.2, "endSec": 1.6, "probability": 0.99},
        ]
        rng_raw = audio_quality.analyze_word_alignment_issues(
            "takes 10-15 minutes", rng_asr, language="en", core_scope=True, skip_legacy_pauses=True
        )
        self.assertEqual(audio_quality._reduce_to_core_defects(rng_raw, rng_asr), [])

        # 4. Also check single-token '1.7-million-square-foot' normalization
        w_single, d_single = audio_quality.tokenize_text_with_delimiters("1.7-million-square-foot plant")
        sp_single = [s.canonical for s in number_normalizer.collapse_number_tokens(w_single, "en", delimiters=d_single)]
        self.assertEqual(sp_single, ["1700000", "square", "foot", "plant"])

    def test_broken_word_pauses_preserves_clean_hyphenated_word_before_comma(self):
        sr = 24000
        dur = 2.0
        t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        w = np.zeros_like(t)
        w[int(0.10 * sr) : int(0.45 * sr)] = 0.20 * np.sin(2.0 * np.pi * 210.0 * t[int(0.10 * sr) : int(0.45 * sr)])
        w[int(0.48 * sr) : int(0.95 * sr)] = 0.22 * np.sin(2.0 * np.pi * 220.0 * t[int(0.48 * sr) : int(0.95 * sr)])
        # 310ms comma pause between 0.95 and 1.26
        w[int(1.26 * sr) : int(1.60 * sr)] = 0.20 * np.sin(2.0 * np.pi * 210.0 * t[int(1.26 * sr) : int(1.60 * sr)])

        text = "totaling 548 kilowatt-hours, then drops."
        asr = [
            {"word": "totaling", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "548", "startSec": 0.48, "endSec": 0.72, "probability": 0.99},
            {"word": "kilowatt-hours,", "startSec": 0.73, "endSec": 0.95, "probability": 0.98},
            {"word": "then", "startSec": 1.26, "endSec": 1.44, "probability": 0.72},
            {"word": "drops.", "startSec": 1.45, "endSec": 1.60, "probability": 0.99},
        ]

        def fake_slice(mono, sample_rate, t0, t1, model, lang, **kw):
            if t1 <= 1.05:
                return [
                    {"word": "548", "startSec": 0.48, "endSec": 0.72, "probability": 0.99},
                    {"word": "kilowatt", "startSec": 0.73, "endSec": 0.84, "probability": 0.96},
                    {"word": "hours", "startSec": 0.84, "endSec": 0.95, "probability": 0.96},
                ]
            return [{"word": "then", "startSec": 1.26, "endSec": 1.44, "probability": 0.95}]

        with patch.object(audio_quality, "_run_isolated_whisper_slice_raw", side_effect=fake_slice):
            iss = audio_quality.detect_broken_word_pauses(
                text, asr, w, sr, whisper_model=object(), language="en", slice_budget=[4]
            )
        self.assertEqual(iss, [])

        # Compound scale+unit hyphenated phrase ('1.7-million-square-foot Nevada') with breath after 'foot'
        text2 = "the 1.7-million-square-foot Nevada truck plant"
        asr2 = [
            {"word": "the", "startSec": 0.10, "endSec": 0.28, "probability": 0.99},
            {"word": "1", "startSec": 0.30, "endSec": 0.42, "probability": 0.99},
            {"word": ".7", "startSec": 0.42, "endSec": 0.62, "probability": 0.99},
            {"word": "million", "startSec": 0.62, "endSec": 0.78, "probability": 0.92},
            {"word": "-square", "startSec": 0.78, "endSec": 0.88, "probability": 0.88},
            {"word": "-foot", "startSec": 0.88, "endSec": 0.95, "probability": 0.98},
            {"word": "Nevada", "startSec": 1.24, "endSec": 1.48, "probability": 0.75},
            {"word": "truck", "startSec": 1.49, "endSec": 1.70, "probability": 0.98},
            {"word": "plant", "startSec": 1.71, "endSec": 1.92, "probability": 0.99},
        ]

        def fake_slice2(mono, sample_rate, t0, t1, model, lang, **kw):
            if t1 <= 1.05:
                return [
                    {"word": "in", "startSec": 0.62, "endSec": 0.74, "probability": 0.80},
                    {"word": "square", "startSec": 0.75, "endSec": 0.86, "probability": 0.92},
                    {"word": "foot.", "startSec": 0.86, "endSec": 0.95, "probability": 0.96},
                ]
            return [
                {"word": "Nevada", "startSec": 1.24, "endSec": 1.48, "probability": 0.96},
                {"word": "truck", "startSec": 1.49, "endSec": 1.70, "probability": 0.98},
            ]

        with patch.object(audio_quality, "_run_isolated_whisper_slice_raw", side_effect=fake_slice2):
            iss2 = audio_quality.detect_broken_word_pauses(
                text2, asr2, w, sr, whisper_model=object(), language="en", slice_budget=[4]
            )
        self.assertEqual(iss2, [])


if __name__ == "__main__":
    unittest.main()
