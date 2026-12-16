"""Unit tests for OmniVoice short-clause calibration, Post-QC -xes double-/s/, SpaceX split/deep-cut, and skip_legacy_pauses."""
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

from voxlab_sidecar import audio_quality
from voxlab_sidecar.tts.omnivoice_adapter import _estimate_calibrated_duration_sec


def _synth_sib(seg_t: np.ndarray, amp: float = 0.045) -> np.ndarray:
    sig = (
        0.45 * np.sin(2.0 * np.pi * 5200.0 * seg_t)
        + 0.35 * np.sin(2.0 * np.pi * 6200.0 * seg_t)
        + 0.25 * np.sin(2.0 * np.pi * 7400.0 * seg_t)
    )
    return (amp * sig).astype(np.float32)


def _add_vowel(w: np.ndarray, t: np.ndarray, sr: int, st: float, en: float, f1: float = 210.0, f2: float = 520.0, amp: float = 0.20) -> None:
    i0, i1 = int(round(st * sr)), int(round(en * sr))
    seg = t[i0:i1]
    w[i0:i1] += (amp * (0.65 * np.sin(2.0 * np.pi * f1 * seg) + 0.35 * np.sin(2.0 * np.pi * f2 * seg))).astype(np.float32)


class TestSibilantDoubleSEchoes(unittest.TestCase):
    def _build_taxes_case(
        self,
        sr: int,
        *,
        collapsed_vowel: bool,
        with_following_word: bool = False,
        punctuated: bool = False,
    ) -> tuple[np.ndarray, list[dict], str]:
        dur = 2.2
        t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        w = np.zeros_like(t)
        _add_vowel(w, t, sr, 0.10, 0.40, amp=0.18)  # "government"
        _add_vowel(w, t, sr, 0.48, 0.72, amp=0.22)  # /tæ/ in "taxes"
        # /s/ #1 (coda of /ks/)
        s1_st, s1_en = 0.75, 0.83
        w[int(s1_st * sr) : int(s1_en * sr)] += _synth_sib(t[int(s1_st * sr) : int(s1_en * sr)], amp=0.050)

        if collapsed_vowel:
            # Collapsed /ɪ/ -> ~105 ms silent gap, then 180 ms stretched devoiced /s/ #2
            s2_st, s2_en = 0.935, 1.115
            w[int(s2_st * sr) : int(s2_en * sr)] += _synth_sib(t[int(s2_st * sr) : int(s2_en * sr)], amp=0.036)
        else:
            # Clean voiced /ɪ/ + brief voiced /z/ (no collapse, strong low-frequency voicing)
            _add_vowel(w, t, sr, 0.83, 0.91, f1=220.0, f2=480.0, amp=0.11)
            s2_st, s2_en = 0.91, 1.00
            _add_vowel(w, t, sr, s2_st, s2_en, f1=210.0, f2=420.0, amp=0.055)
            w[int(s2_st * sr) : int(s2_en * sr)] += _synth_sib(t[int(s2_st * sr) : int(s2_en * sr)], amp=0.025)

        tax_tok = "taxes," if (with_following_word and punctuated) else ("taxes" if with_following_word else "taxes.")
        asr = [
            {"word": "government", "startSec": 0.10, "endSec": 0.40, "probability": 0.99},
            {"word": tax_tok, "startSec": 0.48, "endSec": round(s2_en, 3), "probability": 0.98},
        ]
        if with_following_word:
            nxt_st = s2_en + 0.36
            _add_vowel(w, t, sr, nxt_st, nxt_st + 0.25, f1=225.0, f2=540.0, amp=0.20)
            asr.append({"word": "which" if punctuated else "creep", "startSec": round(nxt_st, 3), "endSec": round(nxt_st + 0.25, 3), "probability": 0.99})
            text = f"government {tax_tok} {'which' if punctuated else 'creep'}"
        else:
            text = "government taxes."
        return w, asr, text

    def test_pass3c_catches_xes_collapsed_vowel_across_sample_rates_and_ignores_clean(self):
        for sr in (16000, 24000, 48000):
            w_bad, asr_bad, txt = self._build_taxes_case(sr, collapsed_vowel=True, with_following_word=False)
            iss = audio_quality.detect_acoustic_stutter(w_bad, sr, text=txt, asr_words=asr_bad, language="en")
            self.assertEqual(len(iss), 1, f"Expected Pass 3C catch at {sr} Hz, got {iss}")
            self.assertEqual(iss[0]["code"], "SUSPECTED_STUTTER")
            self.assertEqual(iss[0]["words"], ["taxes"])

            w_clean, asr_clean, txt_clean = self._build_taxes_case(sr, collapsed_vowel=False, with_following_word=False)
            iss_clean = audio_quality.detect_acoustic_stutter(w_clean, sr, text=txt_clean, asr_words=asr_clean, language="en")
            self.assertEqual(iss_clean, [], f"False positive on clean taxes at {sr} Hz: {iss_clean}")

    def test_pass3b_catches_mid_sentence_xes_unpunctuated_and_punctuated(self):
        w_unp, asr_unp, txt_unp = self._build_taxes_case(24000, collapsed_vowel=True, with_following_word=True, punctuated=False)
        iss_unp = audio_quality.detect_acoustic_stutter(w_unp, 24000, text=txt_unp, asr_words=asr_unp, language="en")
        self.assertEqual(len(iss_unp), 1, f"Expected Pass 3B unpunctuated catch, got {iss_unp}")
        self.assertEqual(iss_unp[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(iss_unp[0]["words"], ["taxes", "creep"])

        w_pnc, asr_pnc, txt_pnc = self._build_taxes_case(24000, collapsed_vowel=True, with_following_word=True, punctuated=True)
        iss_pnc = audio_quality.detect_acoustic_stutter(w_pnc, 24000, text=txt_pnc, asr_words=asr_pnc, language="en")
        self.assertEqual(len(iss_pnc), 1, f"Expected Pass 3B punctuated catch, got {iss_pnc}")
        self.assertEqual(iss_pnc[0]["words"], ["taxes"])

        w_clean, asr_clean, txt_clean = self._build_taxes_case(24000, collapsed_vowel=False, with_following_word=True, punctuated=False)
        iss_clean = audio_quality.detect_acoustic_stutter(w_clean, 24000, text=txt_clean, asr_words=asr_clean, language="en")
        self.assertEqual(iss_clean, [], f"False positive on clean mid-sentence taxes: {iss_clean}")


class TestSpaceXCompoundSplitAndDeepCut(unittest.TestCase):
    def test_path1_corrupted_compound_split_survives_core_reduction_and_clean_split_passes(self):
        text = "because SpaceX has not published yet."
        asr_bad = [
            {"word": "because", "startSec": 0.14, "endSec": 0.70, "probability": 0.99},
            {"word": "Space", "startSec": 0.80, "endSec": 1.14, "probability": 0.96},
            {"word": "sex", "startSec": 1.34, "endSec": 1.65, "probability": 0.95},
            {"word": "has", "startSec": 1.73, "endSec": 1.91, "probability": 0.99},
            {"word": "not", "startSec": 1.92, "endSec": 2.17, "probability": 0.99},
            {"word": "published", "startSec": 2.26, "endSec": 2.66, "probability": 0.99},
            {"word": "yet.", "startSec": 2.68, "endSec": 2.95, "probability": 0.99},
        ]
        raw_bad = audio_quality.analyze_word_alignment_issues(
            text, asr_bad, language="en", core_scope=True, skip_legacy_pauses=True
        )
        core_bad = audio_quality._reduce_to_core_defects(raw_bad, asr_bad)
        self.assertEqual(len(core_bad), 1, f"Expected corrupted SpaceX split in core defects, got {core_bad}")
        self.assertEqual(core_bad[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(core_bad[0]["words"], ["spacex"])

        asr_clean = [
            {"word": "because", "startSec": 0.14, "endSec": 0.70, "probability": 0.99},
            {"word": "Space", "startSec": 0.80, "endSec": 1.14, "probability": 0.97},
            {"word": "X", "startSec": 1.16, "endSec": 1.48, "probability": 0.96},
            {"word": "has", "startSec": 1.54, "endSec": 1.72, "probability": 0.99},
            {"word": "not", "startSec": 1.73, "endSec": 1.98, "probability": 0.99},
            {"word": "published", "startSec": 2.02, "endSec": 2.42, "probability": 0.99},
            {"word": "yet.", "startSec": 2.44, "endSec": 2.70, "probability": 0.99},
        ]
        raw_clean = audio_quality.analyze_word_alignment_issues(
            text, asr_clean, language="en", core_scope=True, skip_legacy_pauses=True
        )
        core_clean = audio_quality._reduce_to_core_defects(raw_clean, asr_clean)
        self.assertEqual(core_clean, [], f"Clean 'Space X' split should pass, got {core_clean}")

    def test_path2_detect_broken_word_pauses_catches_deep_cut_and_ignores_normal_closure(self):
        sr = 24000
        dur = 2.4
        t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        text = "because SpaceX has published."

        def make_wave_and_asr(gap_dur: float, inside_amp: float = 0.0) -> tuple[np.ndarray, list[dict]]:
            w = np.zeros_like(t)
            _add_vowel(w, t, sr, 0.10, 0.50, amp=0.18)  # "because"
            _add_vowel(w, t, sr, 0.60, 0.92, amp=0.22)  # "Space"
            if inside_amp > 0:
                _add_vowel(w, t, sr, 0.92, 0.92 + gap_dur, f1=180.0, f2=320.0, amp=inside_amp)
            p2_st = 0.92 + gap_dur
            _add_vowel(w, t, sr, p2_st, p2_st + 0.25, amp=0.20)  # "X"/"sex"
            w_end = p2_st + 0.25
            _add_vowel(w, t, sr, w_end + 0.08, w_end + 0.28, amp=0.18)  # "has"
            _add_vowel(w, t, sr, w_end + 0.30, w_end + 0.60, amp=0.18)  # "published"
            asr = [
                {"word": "because", "startSec": 0.10, "endSec": 0.50, "probability": 0.99},
                {"word": "SpaceX", "startSec": 0.60, "endSec": round(w_end, 3), "probability": 0.95},
                {"word": "has", "startSec": round(w_end + 0.08, 3), "endSec": round(w_end + 0.28, 3), "probability": 0.99},
                {"word": "published.", "startSec": round(w_end + 0.30, 3), "endSec": round(w_end + 0.60, 3), "probability": 0.99},
            ]
            return w, asr

        w_bad, asr_bad = make_wave_and_asr(0.19, inside_amp=0.0)

        def fake_slice(mono, sample_rate, t0, t1, model, lang, **kw):
            if t1 < 1.00:
                return [{"word": "Space", "probability": 0.95, "startSec": t0, "endSec": t1}]
            return [{"word": "sex", "probability": 0.95, "startSec": t0, "endSec": t1}]

        with patch.object(audio_quality, "_run_isolated_whisper_slice_raw", side_effect=fake_slice):
            iss = audio_quality.detect_broken_word_pauses(
                text, asr_bad, w_bad, sr, whisper_model=object(), language="en", slice_budget=[4]
            )
        self.assertEqual(len(iss), 1, f"Expected deep mid-word cut flagged, got {iss}")
        self.assertEqual(iss[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(iss[0]["pauseContext"], "intra_word")
        self.assertEqual(iss[0]["words"], ["spacex"])

        # Normal 60ms /k/ closure must NOT trigger
        w_ok, asr_ok = make_wave_and_asr(0.06, inside_amp=0.0)
        with patch.object(audio_quality, "_run_isolated_whisper_slice_raw", side_effect=fake_slice):
            iss_ok = audio_quality.detect_broken_word_pauses(
                text, asr_ok, w_ok, sr, whisper_model=object(), language="en", slice_budget=[4]
            )
        self.assertEqual(iss_ok, [], f"Normal 60ms stop closure should pass, got {iss_ok}")


class TestLegacyPauseSkipMetricAndCalibration(unittest.TestCase):
    def test_skip_legacy_pauses_flag_controls_emission_and_envelope(self):
        sr = 16000
        dur = 2.0
        t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        w = np.zeros_like(t)
        _add_vowel(w, t, sr, 0.10, 0.30, amp=0.18)
        _add_vowel(w, t, sr, 0.32, 0.60, amp=0.20)
        _add_vowel(w, t, sr, 1.08, 1.38, amp=0.20)
        _add_vowel(w, t, sr, 1.40, 1.65, amp=0.18)
        text = "The company owns that kind."
        asr = [
            {"word": "The", "startSec": 0.10, "endSec": 0.30, "probability": 0.99},
            {"word": "company", "startSec": 0.32, "endSec": 0.60, "probability": 0.99},
            {"word": "owns", "startSec": 1.08, "endSec": 1.38, "probability": 0.99},
            {"word": "that", "startSec": 1.40, "endSec": 1.52, "probability": 0.99},
            {"word": "kind.", "startSec": 1.54, "endSec": 1.65, "probability": 0.99},
        ]

        iss_legacy = audio_quality.analyze_word_alignment_issues(
            text, asr, speed=0.95, language="en", audio_data=w, sample_rate=sr, core_scope=True, skip_legacy_pauses=False
        )
        self.assertTrue(any(i["code"] == "ABNORMAL_PAUSE" for i in iss_legacy))

        iss_skipped = audio_quality.analyze_word_alignment_issues(
            text, asr, speed=0.95, language="en", audio_data=w, sample_rate=sr, core_scope=True, skip_legacy_pauses=True
        )
        self.assertEqual(iss_skipped, [])

    def test_validate_audio_quality_reports_accurate_broken_word_secondary_calls(self):
        sr = 24000
        dur = 2.2
        t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        w = np.zeros_like(t)
        _add_vowel(w, t, sr, 0.10, 0.45, amp=0.18)
        _add_vowel(w, t, sr, 0.55, 0.85, amp=0.22)
        _add_vowel(w, t, sr, 1.06, 1.35, amp=0.22)
        _add_vowel(w, t, sr, 1.45, 1.75, amp=0.18)

        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = os.path.join(tmpdir, "sample.wav")
            sf.write(wav_path, w, sr, subtype="PCM_16")

            fake_asr = [
                {"word": "because", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
                {"word": "SpaceX", "startSec": 0.55, "endSec": 1.35, "probability": 0.96},
                {"word": "works.", "startSec": 1.45, "endSec": 1.75, "probability": 0.99},
            ]

            def fake_broken(*args, **kwargs):
                b = kwargs.get("slice_budget")
                if b is not None:
                    b[0] -= 2
                return []

            fake_seg = SimpleNamespace(
                words=[
                    SimpleNamespace(word=x["word"], start=x["startSec"], end=x["endSec"], probability=x["probability"])
                    for x in fake_asr
                ],
                text="because SpaceX works.",
            )
            fake_model = SimpleNamespace(transcribe=lambda *a, **kw: ([fake_seg], SimpleNamespace(language="en", language_probability=0.99)))

            from voxlab_sidecar import asr_engine

            fake_mgr = SimpleNamespace(current_model_id="large-v3-turbo")
            with (
                patch.object(asr_engine, "resolve_whisper_model_dir", return_value=("C:/mock/whisper", "large-v3-turbo")),
                patch.object(asr_engine, "get_shared_whisper_model", return_value=fake_model),
                patch.object(asr_engine.AsrLifecycleManager, "get_instance", return_value=fake_mgr),
                patch.object(audio_quality, "get_cached_primary_asr_words", return_value=None),
                patch.object(audio_quality, "cache_primary_asr_words"),
                patch.object(audio_quality, "detect_acoustic_stutter", return_value=[]),
                patch.object(audio_quality, "verify_whisper_smoothed_stutters", return_value=[]),
                patch.object(audio_quality, "detect_broken_word_pauses", side_effect=fake_broken),
            ):
                res = audio_quality.validate_audio_quality(
                    audio_path=wav_path,
                    text="because SpaceX works.",
                    language="en",
                )
            self.assertEqual(res["metrics"]["secondaryWhisperCalls"], 2)
            self.assertEqual(res["metrics"]["timingMs"]["envelopeMs"], 0.0)

    def test_omnivoice_calibrates_short_5_word_english_clause_and_skips_too_short(self):
        sr = 24000
        ref_wave = np.zeros(int(6.0 * sr), dtype=np.float32)
        t_ref = np.linspace(0.0, 5.2, int(5.2 * sr), endpoint=False, dtype=np.float32)
        ref_wave[int(0.2 * sr) : int(5.4 * sr)] = 0.08 * np.sin(2.0 * np.pi * 220.0 * t_ref)
        ref_txt = "Right below the government taxes we must carefully review every local budget."

        with tempfile.TemporaryDirectory() as tmpdir:
            ref_path = os.path.join(tmpdir, "ref.wav")
            sf.write(ref_path, ref_wave, sr, subtype="PCM_16")

            cal_5 = _estimate_calibrated_duration_sec("right below the government taxes.", ref_txt, ref_path, speed=1.0)
            self.assertIsNotNone(cal_5)
            self.assertLess(cal_5, 2.5)
            self.assertIsNone(_estimate_calibrated_duration_sec("Short sentence.", ref_txt, ref_path, speed=1.0))
            self.assertIsNone(_estimate_calibrated_duration_sec("Xin chào các bạn hôm nay nhé.", ref_txt, ref_path, speed=1.0))


if __name__ == "__main__":
    unittest.main()
