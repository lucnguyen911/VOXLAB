"""Tests for audio quality validation and abnormal pause detection."""
from __future__ import annotations

import os
import tempfile
import unittest
import numpy as np
import soundfile as sf
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from voxlab_sidecar import audio_quality


def _create_wav(path: str, duration_sec: float, sr: int = 24000, silence: bool = False, freq: float = 440.0) -> None:
    sample_count = int(duration_sec * sr)
    if silence:
        data = np.zeros(sample_count, dtype=np.float32)
    else:
        t = np.arange(sample_count) / sr
        data = (0.4 * np.sin(2 * np.pi * freq * t)).astype(np.float32)
    sf.write(path, data, sr, subtype="PCM_16")


class AudioQualityTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="voxlab-quality-")

    def test_edge_whistles_are_reported_even_without_ctc(self):
        for sr in (16000, 24000, 48000):
            with self.subTest(sr=sr):
                # Match the 130 ms detached tone and 80 ms gap in 001.wav.
                t = np.arange(round(sr * 0.13)) / sr
                whistle = 0.07 * np.sin(2 * np.pi * (2650 * t - 900 * t**2))
                speech = 0.2 * np.sin(2 * np.pi * 220 * np.arange(sr) / sr)
                gap = np.zeros(round(sr * 0.08))
                pad = np.zeros(sr)
                wave = np.concatenate([pad, whistle, gap, speech, gap, whistle, pad])
                path = os.path.join(self.dir, "edge.wav")
                sf.write(path, wave, sr)
                result = audio_quality.validate_audio_quality(path, "Some usage.", force_skip_whisper=True)
                self.assertEqual(result["status"], "warning")
                self.assertEqual(
                    [(i["code"], i["timeRange"]) for i in result["issues"]],
                    [("LEADING_NOISE", [1.0, 1.13]), ("TRAILING_NOISE", [2.29, 2.42])],
                )

    def test_short_closure_and_broad_fricatives_are_preserved(self):
        sr = 24000
        speech = 0.2 * np.sin(2 * np.pi * 220 * np.arange(sr) / sr)
        t = np.arange(2400) / sr
        tone = 0.07 * np.sin(2 * np.pi * 2600 * t)
        contiguous = np.concatenate([tone, np.zeros(960), speech, np.zeros(960), tone])
        self.assertEqual(audio_quality.detect_edge_noise(contiguous, sr, "Change."), [])
        rng = np.random.default_rng(42)
        spectrum = np.fft.rfft(rng.standard_normal(t.size))
        spectrum[:200] = 0
        hiss = 0.05 * np.fft.irfft(spectrum)
        detached = np.concatenate([hiss, np.zeros(4800), speech, np.zeros(4800), hiss])
        for text in ("Six weeks.", "Change.", "Such usage.", "Fresh fish.", "Zero tax."):
            self.assertEqual(audio_quality.detect_edge_noise(detached, sr, text), [], text)
        issues = audio_quality.detect_edge_noise(detached, sr, "One day.")
        self.assertEqual([i["code"] for i in issues], ["LEADING_NOISE", "TRAILING_NOISE"])

    def test_tesla_internal_pause_detected_even_when_asr_word_matches(self):
        """A clear mid-word silent break (Te ... sla) must not be silently PASS."""
        sr = 16000
        left = 0.18 * np.sin(2 * np.pi * 240 * np.arange(int(0.24 * sr)) / sr)
        right = 0.18 * np.sin(2 * np.pi * 330 * np.arange(int(0.25 * sr)) / sr)
        wave = np.concatenate([
            np.zeros(int(0.15 * sr)), left,
            np.zeros(int(0.20 * sr)), right,
            np.zeros(int(0.15 * sr)),
        ]).astype(np.float32)
        words = [{"word": "Tesla", "startSec": 0.15, "endSec": 0.84, "probability": 0.98}]
        issues = audio_quality.detect_intra_word_pause(wave, sr, "Tesla", words)
        self.assertEqual(len(issues), 1, issues)
        self.assertEqual(issues[0]["code"], "SUSPICIOUS_INTRA_PAUSE")
        self.assertEqual(issues[0]["words"], ["tesla"])

        # A normal continuous word or a 40ms consonant closure is not a 200ms glitch.
        smooth = np.concatenate([np.zeros(int(0.15 * sr)), left, right, np.zeros(int(0.15 * sr))]).astype(np.float32)
        smooth_words = [{"word": "Tesla", "startSec": 0.15, "endSec": 0.64, "probability": 0.98}]
        self.assertEqual(audio_quality.detect_intra_word_pause(smooth, sr, "Tesla", smooth_words), [])
        short_pause = np.concatenate([
            np.zeros(int(0.15 * sr)), left, np.zeros(int(0.04 * sr)),
            right, np.zeros(int(0.15 * sr)),
        ]).astype(np.float32)
        short_words = [{"word": "Tesla", "startSec": 0.15, "endSec": 0.68, "probability": 0.98}]
        self.assertEqual(audio_quality.detect_intra_word_pause(short_pause, sr, "Tesla", short_words), [])

    def test_numeric_mismatch_secondary_asr_can_clear_or_mark_ambiguous(self):
        """1.2 != 0.2, but a conflicting Whisper number is not definitive TTS evidence."""
        from types import SimpleNamespace

        class SliceModel:
            def __init__(self, recognized):
                self.recognized = recognized

            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=w, start=i * 0.2, end=(i + 1) * 0.2, probability=0.95)
                    for i, w in enumerate(self.recognized.split())
                ]
                return [SimpleNamespace(text=self.recognized, words=words)], None

        sr = 16000
        waveform = np.zeros(sr * 2, dtype=np.float32)
        primary = [{"word": "0.2", "startSec": 0.4, "endSec": 0.9, "probability": 0.80}]
        correct = audio_quality._numeric_mismatch_review(
            "1.2", "0.2", primary, 0, 1, SliceModel("one point two"),
            waveform, sr, "en", 2.0,
        )
        self.assertIsNone(correct, "Second recognition of 1.2 must clear primary false warning")
        ambiguous = audio_quality._numeric_mismatch_review(
            "1.2", "0.2", primary, 0, 1, SliceModel("zero point two"),
            waveform, sr, "en", 2.0,
        )
        self.assertEqual(ambiguous["severity"], "unverified")
        self.assertEqual(ambiguous["code"], "UNVERIFIED_NUMBER")
        self.assertNotEqual(ambiguous["severity"], "warning")

        real_error = audio_quality._numeric_mismatch_review(
            "2.8", "2.4", primary, 0, 1, SliceModel("two point four"),
            waveform, sr, "en", 2.0,
        )
        self.assertEqual(real_error["code"], "SUSPECTED_MISPRONUNCIATION")
        self.assertEqual(real_error["severity"], "warning")

    def test_one_million_asr_dotted_digits_does_not_warn(self):
        text = "Sales reached one million dollars"
        words = [
            {"word": "Sales", "startSec": 0.10, "endSec": 0.35, "probability": 0.99},
            {"word": "reached", "startSec": 0.36, "endSec": 0.70, "probability": 0.99},
            {"word": "1.000.000", "startSec": 0.71, "endSec": 1.35, "probability": 0.99},
            {"word": "dollars", "startSec": 1.36, "endSec": 1.72, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, words, language="en")
        self.assertEqual(issues, [], issues)

        # Whisper sometimes yields one dotted integer across multiple BPE words.
        fragments = [
            {"word": "Sales", "startSec": 0.10, "endSec": 0.35, "probability": 0.99},
            {"word": "reached", "startSec": 0.36, "endSec": 0.70, "probability": 0.99},
            {"word": "1.", "startSec": 0.71, "endSec": 0.85, "probability": 0.99},
            {"word": "000.", "startSec": 0.86, "endSec": 1.05, "probability": 0.99},
            {"word": "000", "startSec": 1.06, "endSec": 1.35, "probability": 0.99},
            {"word": "dollars", "startSec": 1.36, "endSec": 1.72, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text, fragments, language="en"), [])

    def test_missing_file_returns_error(self):
        fake_path = os.path.join(self.dir, "missing.wav")
        res = audio_quality.validate_audio_quality(fake_path, text="Hello world")
        self.assertEqual(res["status"], "error")
        self.assertTrue(any(i["code"] == "FILE_NOT_FOUND" for i in res["issues"]))

    def test_empty_file_returns_error(self):
        empty_path = os.path.join(self.dir, "empty.wav")
        with open(empty_path, "wb") as f:
            f.write(b"")
        res = audio_quality.validate_audio_quality(empty_path, text="Hello world")
        self.assertEqual(res["status"], "error")
        self.assertTrue(any(i["code"] == "FILE_EMPTY" for i in res["issues"]))

    def test_corrupt_file_returns_error(self):
        corrupt_path = os.path.join(self.dir, "corrupt.wav")
        with open(corrupt_path, "wb") as f:
            f.write(b"NOT_A_VALID_WAV_HEADER_DATA_123456789")
        res = audio_quality.validate_audio_quality(corrupt_path, text="Hello world")
        self.assertEqual(res["status"], "error")
        self.assertTrue(any(i["code"] == "FILE_CORRUPTED" for i in res["issues"]))

    def test_duration_too_short_returns_error(self):
        short_path = os.path.join(self.dir, "short.wav")
        _create_wav(short_path, 0.1, sr=24000)
        res = audio_quality.validate_audio_quality(short_path, text="Hello world from VoxLab")
        self.assertEqual(res["status"], "error")
        self.assertTrue(any(i["code"] == "DURATION_TOO_SHORT" for i in res["issues"]))

    def test_silent_audio_returns_error(self):
        silent_path = os.path.join(self.dir, "silent.wav")
        _create_wav(silent_path, 2.0, sr=24000, silence=True)
        res = audio_quality.validate_audio_quality(silent_path, text="Hello world from VoxLab")
        self.assertEqual(res["status"], "error")
        self.assertTrue(any(i["code"] == "AUDIO_SILENT" for i in res["issues"]))

    def test_unverified_when_whisper_unavailable(self):
        valid_path = os.path.join(self.dir, "valid.wav")
        _create_wav(valid_path, 2.5, sr=24000)
        res = audio_quality.validate_audio_quality(
            valid_path,
            text="Hello world from VoxLab",
            models_dir=os.path.join(self.dir, "non_existent_models_dir"),
            force_skip_whisper=True,
        )
        # Technical audio checks pass, but without whisper it must be unverified, not falsely pass
        self.assertEqual(res["status"], "unverified")
        self.assertEqual(len(res["issues"]), 0)

    def test_abnormal_pause_detection_between_words_without_punctuation(self):
        # Text: "staggering cost of moving freight on diesel fuel, an economic burden"
        text = "It is the staggering cost of moving freight on diesel fuel, an economic burden baked into every physical product sold across the nation."

        # Simulate ASR words where between 'diesel' and 'fuel' there is a 0.58s gap
        mock_words = [
            {"word": "It", "startSec": 0.1, "endSec": 0.25, "probability": 0.95},
            {"word": "is", "startSec": 0.26, "endSec": 0.35, "probability": 0.95},
            {"word": "the", "startSec": 0.36, "endSec": 0.50, "probability": 0.95},
            {"word": "staggering", "startSec": 0.55, "endSec": 1.10, "probability": 0.95},
            {"word": "cost", "startSec": 1.15, "endSec": 1.45, "probability": 0.95},
            {"word": "of", "startSec": 1.46, "endSec": 1.60, "probability": 0.95},
            {"word": "moving", "startSec": 1.65, "endSec": 2.05, "probability": 0.95},
            {"word": "freight", "startSec": 2.10, "endSec": 2.50, "probability": 0.95},
            {"word": "on", "startSec": 2.55, "endSec": 2.70, "probability": 0.95},
            {"word": "diesel", "startSec": 2.75, "endSec": 3.15, "probability": 0.95},
            # Gap of 0.58s between diesel (end 3.15) and fuel (start 3.73) without punctuation in text!
            {"word": "fuel,", "startSec": 3.73, "endSec": 4.10, "probability": 0.95},
            # Gap of 0.65s after fuel, because of comma -> expected and natural!
            {"word": "an", "startSec": 4.75, "endSec": 4.90, "probability": 0.95},
            {"word": "economic", "startSec": 4.95, "endSec": 5.40, "probability": 0.95},
            {"word": "burden", "startSec": 5.45, "endSec": 5.85, "probability": 0.95},
        ]

        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        # Should detect exactly 1 issue: between diesel and fuel!
        self.assertEqual(len(issues), 1)
        issue = issues[0]
        self.assertEqual(issue["severity"], "warning")
        self.assertEqual(issue["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issue["words"], ["diesel", "fuel"])
        self.assertAlmostEqual(issue["timeRange"][0], 3.15, places=2)
        self.assertAlmostEqual(issue["timeRange"][1], 3.73, places=2)
        self.assertIn("diesel", issue["message"])
        self.assertIn("fuel", issue["message"])
        self.assertIn("0.58", issue["message"])

    def test_natural_pauses_at_commas_and_periods_are_not_flagged(self):
        text = "Hello world, this is VoxLab. We are testing natural pauses; please enjoy!"
        mock_words = [
            {"word": "Hello", "startSec": 0.1, "endSec": 0.4, "probability": 0.98},
            {"word": "world,", "startSec": 0.45, "endSec": 0.8, "probability": 0.98},
            # 0.7s gap at comma -> natural!
            {"word": "this", "startSec": 1.5, "endSec": 1.7, "probability": 0.98},
            {"word": "is", "startSec": 1.72, "endSec": 1.85, "probability": 0.98},
            {"word": "VoxLab.", "startSec": 1.88, "endSec": 2.4, "probability": 0.98},
            # 1.0s gap at period -> natural!
            {"word": "We", "startSec": 3.4, "endSec": 3.6, "probability": 0.98},
            {"word": "are", "startSec": 3.62, "endSec": 3.75, "probability": 0.98},
            {"word": "testing", "startSec": 3.78, "endSec": 4.15, "probability": 0.98},
            {"word": "natural", "startSec": 4.18, "endSec": 4.55, "probability": 0.98},
            {"word": "pauses;", "startSec": 4.58, "endSec": 5.0, "probability": 0.98},
            # 0.8s gap at semicolon -> natural!
            {"word": "please", "startSec": 5.8, "endSec": 6.1, "probability": 0.98},
            {"word": "enjoy!", "startSec": 6.15, "endSec": 6.6, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 0)

    def test_repeated_words_flagged_as_warning(self):
        text = "This is a normal test."
        mock_words = [
            {"word": "This", "startSec": 0.1, "endSec": 0.4, "probability": 0.98},
            {"word": "is", "startSec": 0.45, "endSec": 0.6, "probability": 0.98},
            {"word": "test", "startSec": 0.65, "endSec": 0.9, "probability": 0.98},
            {"word": "test", "startSec": 0.95, "endSec": 1.2, "probability": 0.98},
            {"word": "test", "startSec": 1.25, "endSec": 1.5, "probability": 0.98},
            {"word": "test", "startSec": 1.55, "endSec": 1.8, "probability": 0.98},
            {"word": "test", "startSec": 1.85, "endSec": 2.1, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertTrue(any(i["code"] in ("REPEATED_WORD", "REPEATED_WORDS", "SUSPECTED_STUTTER") for i in issues))

    def test_mandatory_diesel_fuel_natural_gap_is_not_flagged(self):
        """Mandatory requirement: No abnormal pause flagged between 'diesel' and 'fuel' under normal flow."""
        text = "It is the staggering cost of moving freight on diesel fuel, an economic burden baked into every physical product sold across the nation."
        mock_words = [
            {"word": "It", "startSec": 0.1, "endSec": 0.3, "probability": 0.98},
            {"word": "is", "startSec": 0.32, "endSec": 0.45, "probability": 0.98},
            {"word": "the", "startSec": 0.48, "endSec": 0.6, "probability": 0.98},
            {"word": "staggering", "startSec": 0.62, "endSec": 1.2, "probability": 0.98},
            {"word": "cost", "startSec": 1.25, "endSec": 1.55, "probability": 0.98},
            {"word": "of", "startSec": 1.58, "endSec": 1.7, "probability": 0.98},
            {"word": "moving", "startSec": 1.72, "endSec": 2.1, "probability": 0.98},
            {"word": "freight", "startSec": 2.15, "endSec": 2.5, "probability": 0.98},
            {"word": "on", "startSec": 2.55, "endSec": 2.7, "probability": 0.98},
            # Normal conversational transition between diesel and fuel (0.08s gap):
            {"word": "diesel", "startSec": 2.75, "endSec": 3.15, "probability": 0.98},
            {"word": "fuel,", "startSec": 3.23, "endSec": 3.65, "probability": 0.98},
            # Natural 0.60s pause after comma:
            {"word": "an", "startSec": 4.25, "endSec": 4.4, "probability": 0.98},
            {"word": "economic", "startSec": 4.45, "endSec": 4.9, "probability": 0.98},
            {"word": "burden", "startSec": 4.95, "endSec": 5.35, "probability": 0.98},
            {"word": "baked", "startSec": 5.4, "endSec": 5.75, "probability": 0.98},
            {"word": "into", "startSec": 5.8, "endSec": 6.05, "probability": 0.98},
            {"word": "every", "startSec": 6.1, "endSec": 6.4, "probability": 0.98},
            {"word": "physical", "startSec": 6.45, "endSec": 6.85, "probability": 0.98},
            {"word": "product", "startSec": 6.9, "endSec": 7.3, "probability": 0.98},
            {"word": "sold", "startSec": 7.35, "endSec": 7.65, "probability": 0.98},
            {"word": "across", "startSec": 7.7, "endSec": 8.05, "probability": 0.98},
            {"word": "the", "startSec": 8.1, "endSec": 8.25, "probability": 0.98},
            {"word": "nation.", "startSec": 8.3, "endSec": 8.75, "probability": 0.98},
        ]
        issues, metrics = audio_quality.analyze_word_alignment_issues(
            text, mock_words, audio_duration_sec=9.0, return_metrics=True
        )
        self.assertEqual(len(issues), 0)
        self.assertGreater(metrics["wpm"], 100)
        self.assertLess(metrics["wpm"], 200)

    def test_rapid_pace_warning_and_normalization(self):
        # 16 words spoken in 2.5s -> 384 raw WPM
        text = "This is a rapidly synthesized sentence that speaks far too fast for comfortable human listening."
        mock_words = [
            {"word": w, "startSec": i * 0.15, "endSec": (i * 0.15) + 0.12, "probability": 0.95}
            for i, w in enumerate(text.split())
        ]
        # At speed=1.0 -> effective WPM is ~384 in metrics, but per requirement NO standalone RAPID_PACE warning issue is emitted
        issues, metrics = audio_quality.analyze_word_alignment_issues(
            text, mock_words, speed=1.0, language="en", audio_duration_sec=2.5, return_metrics=True
        )
        self.assertFalse(any(i["code"] == "RAPID_PACE" for i in issues))
        self.assertGreater(metrics["wpm"], 300)

        # When user deliberately chose speed=2.0x -> normalized effective WPM is 192
        issues_fast, metrics_fast = audio_quality.analyze_word_alignment_issues(
            text, mock_words, speed=2.0, language="en", audio_duration_sec=2.5, return_metrics=True
        )
        self.assertFalse(any(i["code"] == "RAPID_PACE" for i in issues_fast))
        self.assertAlmostEqual(metrics_fast["wpm"], metrics["rawWpm"] / 2.0, places=1)

    def test_crowded_words_detection(self):
        """Crowded or rushed adjacent words do not generate standalone warnings outside the 5 required groups."""
        text = "We observe rapid crowded syllables in this sentence."
        # "rapid", "crowded", "syllables" are 3 consecutive words with dur < 0.09 and gap <= 0.02
        mock_words = [
            {"word": "We", "startSec": 0.1, "endSec": 0.25, "probability": 0.95},
            {"word": "observe", "startSec": 0.28, "endSec": 0.5, "probability": 0.95},
            {"word": "rapid", "startSec": 0.52, "endSec": 0.59, "probability": 0.90},      # dur 0.07s
            {"word": "crowded", "startSec": 0.60, "endSec": 0.67, "probability": 0.90},    # gap 0.01s, dur 0.07s
            {"word": "syllables", "startSec": 0.68, "endSec": 0.75, "probability": 0.90},  # gap 0.01s, dur 0.07s
            {"word": "in", "startSec": 0.85, "endSec": 0.95, "probability": 0.95},
            {"word": "this", "startSec": 0.98, "endSec": 1.15, "probability": 0.95},
            {"word": "sentence.", "startSec": 1.2, "endSec": 1.6, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        crowded_issues = [i for i in issues if i["code"] == "CROWDED_WORDS"]
        self.assertEqual(len(crowded_issues), 0)

    def test_possible_omission_detection(self):
        text = "This algorithm delivers remarkable stability for speech."
        # In ASR, "remarkable" (10 chars >= 4) is completely missing, and surrounding gap is 0.05s < 0.12s
        mock_words = [
            {"word": "This", "startSec": 0.1, "endSec": 0.35, "probability": 0.98},
            {"word": "algorithm", "startSec": 0.4, "endSec": 0.85, "probability": 0.98},
            {"word": "delivers", "startSec": 0.9, "endSec": 1.35, "probability": 0.95},
            # "remarkable" was swallowed here! delivers ends at 1.35, stability starts at 1.40 (gap = 0.05s)
            {"word": "stability", "startSec": 1.40, "endSec": 1.85, "probability": 0.95},
            {"word": "for", "startSec": 1.9, "endSec": 2.05, "probability": 0.98},
            {"word": "speech.", "startSec": 2.1, "endSec": 2.5, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        omission_issues = [i for i in issues if i["code"] in ("MISSING_WORD", "POSSIBLE_OMISSION")]
        self.assertEqual(len(omission_issues), 1)
        self.assertEqual(omission_issues[0]["words"], ["remarkable"])
        self.assertIn("remarkable", omission_issues[0]["message"])

    def test_mandatory_stutter_at_that_comfortable(self):
        """Mandatory requirement: 'that comfortable' in script vs 'that that comfortable' in ASR flags stutter at 00:47."""
        nevada_text = "Out in the Nevada desert, that comfortable certainty just shattered."
        nevada_asr = [
            {"word": "Out", "startSec": 45.5, "endSec": 45.8, "probability": 0.95},
            {"word": "in", "startSec": 45.8, "endSec": 46.0, "probability": 0.95},
            {"word": "the", "startSec": 46.0, "endSec": 46.2, "probability": 0.95},
            {"word": "Nevada", "startSec": 46.2, "endSec": 46.8, "probability": 0.95},
            {"word": "desert,", "startSec": 46.8, "endSec": 47.4, "probability": 0.95},
            {"word": "that", "startSec": 47.6, "endSec": 48.06, "probability": 0.775},
            {"word": "that", "startSec": 48.06, "endSec": 48.20, "probability": 0.855},
            {"word": "comfortable", "startSec": 48.20, "endSec": 48.56, "probability": 0.967},
            {"word": "certainty", "startSec": 48.6, "endSec": 49.2, "probability": 0.95},
            {"word": "just", "startSec": 49.2, "endSec": 49.6, "probability": 0.95},
            {"word": "shattered.", "startSec": 49.6, "endSec": 50.4, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(nevada_text, nevada_asr)
        self.assertEqual(len(issues), 1)
        stutter_issue = issues[0]
        self.assertEqual(stutter_issue["severity"], "warning")
        self.assertEqual(stutter_issue["code"], "SUSPECTED_STUTTER")
        self.assertIn("that comfortable", stutter_issue["message"])
        self.assertIn("00:47", stutter_issue["message"])

    def test_mandatory_intentional_repetition_not_flagged(self):
        """Mandatory requirement: 'that that is correct' present in both script and ASR must not be flagged."""
        text = "I know that that is correct."
        mock_words = [
            {"word": "I", "startSec": 0.1, "endSec": 0.3, "probability": 0.98},
            {"word": "know", "startSec": 0.35, "endSec": 0.6, "probability": 0.98},
            {"word": "that", "startSec": 0.65, "endSec": 0.9, "probability": 0.98},
            {"word": "that", "startSec": 0.95, "endSec": 1.2, "probability": 0.98},
            {"word": "is", "startSec": 1.25, "endSec": 1.4, "probability": 0.98},
            {"word": "correct.", "startSec": 1.45, "endSec": 1.9, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 0)

    def test_mandatory_diesel_fuel_abnormal_pause(self):
        """Mandatory requirement: 'moving freight on diesel fuel' with 0.58s unpunctuated pause flags ABNORMAL_PAUSE."""
        text = "moving freight on diesel fuel"
        mock_words = [
            {"word": "moving", "startSec": 0.5, "endSec": 1.0, "probability": 0.95},
            {"word": "freight", "startSec": 1.05, "endSec": 1.5, "probability": 0.95},
            {"word": "on", "startSec": 1.55, "endSec": 1.8, "probability": 0.95},
            {"word": "diesel", "startSec": 1.85, "endSec": 2.25, "probability": 0.95},
            # 0.58s gap between diesel and fuel without punctuation in script
            {"word": "fuel", "startSec": 2.83, "endSec": 3.3, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], "ABNORMAL_PAUSE")
        self.assertIn("diesel", issues[0]["message"])
        self.assertIn("fuel", issues[0]["message"])
        self.assertIn("0.58", issues[0]["message"])

    def test_mandatory_diesel_fuel_missing_freight(self):
        """Mandatory requirement: 'moving freight on diesel fuel' with swallowed 'freight' flags MISSING_WORD."""
        text = "moving freight on diesel fuel"
        mock_words = [
            {"word": "moving", "startSec": 0.5, "endSec": 1.0, "probability": 0.95},
            # 'freight' omitted: gap 0.05s < 0.18s between moving and on
            {"word": "on", "startSec": 1.05, "endSec": 1.3, "probability": 0.95},
            {"word": "diesel", "startSec": 1.35, "endSec": 1.75, "probability": 0.95},
            {"word": "fuel", "startSec": 1.8, "endSec": 2.2, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], "MISSING_WORD")
        self.assertIn("freight", issues[0]["message"])

    def test_mandatory_homophone_sysco_cisco_not_flagged(self):
        """Mandatory requirement: Homophones / phonetic equivalences like PepsiCo, Sysco vs Cisco are not flagged."""
        text = "Companies like PepsiCo, Sysco, and others."
        mock_words = [
            {"word": "Companies", "startSec": 0.1, "endSec": 0.6, "probability": 0.95},
            {"word": "like", "startSec": 0.65, "endSec": 0.9, "probability": 0.95},
            {"word": "PepsiCo,", "startSec": 0.95, "endSec": 1.5, "probability": 0.95},
            {"word": "Cisco,", "startSec": 1.8, "endSec": 2.2, "probability": 0.95},
            {"word": "and", "startSec": 2.4, "endSec": 2.55, "probability": 0.95},
            {"word": "others.", "startSec": 2.6, "endSec": 3.0, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 0)

    def test_mandatory_numbers_and_contractions_not_flagged(self):
        """Mandatory requirement: Numbers (10 vs ten) and contractions (cannot vs can't) are not flagged."""
        text = "I have 10 ideas and cannot wait."
        mock_words = [
            {"word": "I", "startSec": 0.1, "endSec": 0.25, "probability": 0.98},
            {"word": "have", "startSec": 0.28, "endSec": 0.45, "probability": 0.98},
            {"word": "ten", "startSec": 0.48, "endSec": 0.75, "probability": 0.98},
            {"word": "ideas", "startSec": 0.78, "endSec": 1.15, "probability": 0.98},
            {"word": "and", "startSec": 1.18, "endSec": 1.30, "probability": 0.98},
            {"word": "can't", "startSec": 1.32, "endSec": 1.65, "probability": 0.98},
            {"word": "wait.", "startSec": 1.68, "endSec": 2.05, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 0)

    def test_rapid_response_mobile_service_swallowed(self):
        """Mandatory requirement from SPEC: 'rapid response mobile service' where 'mobile'
        is swallowed/merged with 'response' into ASR 'responsible' must flag SUSPECTED_SWALLOWED."""
        text = "Tesla cannot scale home robotics without building a vast nationwide rapid response mobile service network across North America."
        mock_words = [
            {"word": "Tesla", "startSec": 0.1, "endSec": 0.5, "probability": 0.95},
            {"word": "cannot", "startSec": 0.52, "endSec": 0.9, "probability": 0.95},
            {"word": "scale", "startSec": 0.92, "endSec": 1.25, "probability": 0.95},
            {"word": "home", "startSec": 1.28, "endSec": 1.55, "probability": 0.95},
            {"word": "robotics", "startSec": 1.58, "endSec": 2.1, "probability": 0.95},
            {"word": "without", "startSec": 2.15, "endSec": 2.45, "probability": 0.95},
            {"word": "building", "startSec": 2.48, "endSec": 2.85, "probability": 0.95},
            {"word": "a", "startSec": 2.88, "endSec": 2.95, "probability": 0.95},
            {"word": "vast", "startSec": 2.98, "endSec": 3.3, "probability": 0.95},
            {"word": "nationwide", "startSec": 3.35, "endSec": 3.85, "probability": 0.95},
            {"word": "rapid", "startSec": 3.9, "endSec": 4.25, "probability": 0.95},
            # Here: 'response mobile' was pronounced dính/nuốt and ASR returns 'responsible' at 4.28-4.85
            {"word": "responsible", "startSec": 4.28, "endSec": 4.85, "probability": 0.92},
            {"word": "service", "startSec": 4.88, "endSec": 5.25, "probability": 0.95},
            {"word": "network", "startSec": 5.28, "endSec": 5.7, "probability": 0.95},
            {"word": "across", "startSec": 5.72, "endSec": 6.05, "probability": 0.95},
            {"word": "North", "startSec": 6.1, "endSec": 6.4, "probability": 0.95},
            {"word": "America.", "startSec": 6.42, "endSec": 6.9, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 1)
        swallowed = issues[0]
        self.assertEqual(swallowed["severity"], "warning")
        self.assertEqual(swallowed["code"], "SUSPECTED_SWALLOWED")
        self.assertIn("response mobile service", swallowed["message"])
        self.assertIn("00:04", swallowed["message"])
        self.assertIn("Vui lòng nghe lại", swallowed["message"])

    def test_partial_syllable_truncation(self):
        """Mandatory requirement: Incomplete pronunciation / truncated syllable like 'mobile' -> 'mo' flags PARTIAL_PRONUNCIATION."""
        text = "rapid response mobile service"
        mock_words = [
            {"word": "rapid", "startSec": 0.1, "endSec": 0.4, "probability": 0.95},
            {"word": "response", "startSec": 0.45, "endSec": 0.85, "probability": 0.95},
            # Truncated syllable: 'mo' instead of 'mobile'
            {"word": "mo", "startSec": 0.88, "endSec": 1.05, "probability": 0.88},
            {"word": "service", "startSec": 1.08, "endSec": 1.5, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 1)
        trunc = issues[0]
        self.assertEqual(trunc["severity"], "warning")
        self.assertEqual(trunc["code"], "PARTIAL_PRONUNCIATION")
        self.assertIn("mo", trunc["message"])
        self.assertIn("00:00", trunc["message"])

    def test_proper_nouns_not_falsely_flagged(self):
        """Proper nouns with slight phonetic transliteration differences must not be flagged as swallowed words."""
        text = "Visiting Nevada and Tokyo with Elon."
        mock_words = [
            {"word": "Visiting", "startSec": 0.1, "endSec": 0.5, "probability": 0.95},
            {"word": "Navada", "startSec": 0.55, "endSec": 0.95, "probability": 0.95},
            {"word": "and", "startSec": 0.98, "endSec": 1.1, "probability": 0.95},
            {"word": "Tokyo", "startSec": 1.15, "endSec": 1.5, "probability": 0.95},
            {"word": "with", "startSec": 1.52, "endSec": 1.7, "probability": 0.95},
            {"word": "Elon.", "startSec": 1.75, "endSec": 2.1, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 0)

    def test_vietnamese_diacritics_not_falsely_flagged(self):
        """Vietnamese unaccented ASR variations (tieng Viet vs tiếng Việt) must not be flagged as swallowed words."""
        text = "Hệ thống nhận diện giọng nói tiếng Việt."
        mock_words = [
            {"word": "Hệ", "startSec": 0.1, "endSec": 0.3, "probability": 0.95},
            {"word": "thống", "startSec": 0.32, "endSec": 0.6, "probability": 0.95},
            {"word": "nhận", "startSec": 0.62, "endSec": 0.85, "probability": 0.95},
            {"word": "diện", "startSec": 0.88, "endSec": 1.1, "probability": 0.95},
            {"word": "giọng", "startSec": 1.12, "endSec": 1.35, "probability": 0.95},
            {"word": "nói", "startSec": 1.38, "endSec": 1.6, "probability": 0.95},
            {"word": "tieng", "startSec": 1.62, "endSec": 1.9, "probability": 0.95},
            {"word": "Viet.", "startSec": 1.92, "endSec": 2.2, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="vi")
        self.assertEqual(len(issues), 0)

    def test_clarity_time_stretch(self):
        from voxlab_sidecar.audio_ops import apply_clarity_time_stretch
        # Create 1 second of 440Hz test sine tone
        sr = 22050
        t = np.linspace(0, 1.0, sr, endpoint=False, dtype=np.float32)
        sine = np.sin(2 * np.pi * 440 * t)

        stretched = apply_clarity_time_stretch(sine, sr=sr, rate=0.95)
        # Should be stretched by ~5.26%
        ratio = len(stretched) / len(sine)
        self.assertGreater(ratio, 1.04)
        self.assertLess(ratio, 1.07)
        self.assertLessEqual(float(np.max(np.abs(stretched))), 1.0)

    def test_case_a_extra_word_carrier_hallucination(self):
        """Case A: ASR has 'It's inside an industrial plant' when text is 'Inside an industrial plant...'."""
        text = "Inside an industrial plant, hazards are governed by corporate insurance policies and clear workers compensation statutes."
        mock_words = [
            {"word": "It's", "startSec": 0.05, "endSec": 0.25, "probability": 0.88},
            {"word": "inside", "startSec": 0.28, "endSec": 0.65, "probability": 0.95},
            {"word": "an", "startSec": 0.68, "endSec": 0.80, "probability": 0.95},
            {"word": "industrial", "startSec": 0.85, "endSec": 1.40, "probability": 0.95},
            {"word": "plant,", "startSec": 1.45, "endSec": 1.85, "probability": 0.95},
            {"word": "hazards", "startSec": 1.95, "endSec": 2.45, "probability": 0.95},
            {"word": "are", "startSec": 2.50, "endSec": 2.65, "probability": 0.95},
            {"word": "governed", "startSec": 2.70, "endSec": 3.10, "probability": 0.95},
            {"word": "by", "startSec": 3.15, "endSec": 3.30, "probability": 0.95},
            {"word": "corporate", "startSec": 3.35, "endSec": 3.85, "probability": 0.95},
            {"word": "insurance", "startSec": 3.90, "endSec": 4.40, "probability": 0.95},
            {"word": "policies", "startSec": 4.45, "endSec": 4.95, "probability": 0.95},
            {"word": "and", "startSec": 5.00, "endSec": 5.15, "probability": 0.95},
            {"word": "clear", "startSec": 5.20, "endSec": 5.55, "probability": 0.95},
            {"word": "workers", "startSec": 5.60, "endSec": 6.00, "probability": 0.95},
            {"word": "compensation", "startSec": 6.05, "endSec": 6.75, "probability": 0.95},
            {"word": "statutes.", "startSec": 6.80, "endSec": 7.40, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, audio_duration_sec=7.5)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["severity"], "warning")
        self.assertEqual(issues[0]["code"], "EXTRA_WORD")
        self.assertIn("Nghi vấn phát âm thừa từ 'It's' trước 'Inside'", issues[0]["message"])
        self.assertIn("00:00", issues[0]["message"])

    def test_case_a_exact_match_clean(self):
        """Case A clean: When script contains 'It's inside an industrial plant', no extra word warning is flagged."""
        text = "It's inside an industrial plant, hazards are governed by corporate insurance policies."
        mock_words = [
            {"word": "It's", "startSec": 0.05, "endSec": 0.25, "probability": 0.95},
            {"word": "inside", "startSec": 0.28, "endSec": 0.65, "probability": 0.95},
            {"word": "an", "startSec": 0.68, "endSec": 0.80, "probability": 0.95},
            {"word": "industrial", "startSec": 0.85, "endSec": 1.40, "probability": 0.95},
            {"word": "plant,", "startSec": 1.45, "endSec": 1.85, "probability": 0.95},
            {"word": "hazards", "startSec": 1.95, "endSec": 2.45, "probability": 0.95},
            {"word": "are", "startSec": 2.50, "endSec": 2.65, "probability": 0.95},
            {"word": "governed", "startSec": 2.70, "endSec": 3.10, "probability": 0.95},
            {"word": "by", "startSec": 3.15, "endSec": 3.30, "probability": 0.95},
            {"word": "corporate", "startSec": 3.35, "endSec": 3.85, "probability": 0.95},
            {"word": "insurance", "startSec": 3.90, "endSec": 4.40, "probability": 0.95},
            {"word": "policies.", "startSec": 4.45, "endSec": 4.95, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, audio_duration_sec=5.0)
        self.assertEqual(len(issues), 0)

    def test_case_b_unexpected_letter_spelling_bot_t(self):
        """Case B: 'Comment BOT if' vs ASR 'Comment Bot T if' flags UNEXPECTED_LETTER_SPELLING."""
        text = "Comment BOT if you would trust a twenty five thousand dollar Tesla Optimus robot in your home."
        mock_words = [
            {"word": "Comment", "startSec": 0.10, "endSec": 0.50, "probability": 0.95},
            {"word": "Bot", "startSec": 0.55, "endSec": 0.90, "probability": 0.95},
            # Extra single letter 'T' detected after 'BOT'
            {"word": "T", "startSec": 0.95, "endSec": 1.15, "probability": 0.85},
            {"word": "if", "startSec": 1.20, "endSec": 1.35, "probability": 0.95},
            {"word": "you", "startSec": 1.40, "endSec": 1.55, "probability": 0.95},
            {"word": "would", "startSec": 1.60, "endSec": 1.80, "probability": 0.95},
            {"word": "trust", "startSec": 1.85, "endSec": 2.20, "probability": 0.95},
            {"word": "a", "startSec": 2.25, "endSec": 2.35, "probability": 0.95},
            {"word": "twenty", "startSec": 2.40, "endSec": 2.75, "probability": 0.95},
            {"word": "five", "startSec": 2.80, "endSec": 3.10, "probability": 0.95},
            {"word": "thousand", "startSec": 3.15, "endSec": 3.55, "probability": 0.95},
            {"word": "dollar", "startSec": 3.60, "endSec": 3.95, "probability": 0.95},
            {"word": "Tesla", "startSec": 4.00, "endSec": 4.35, "probability": 0.95},
            {"word": "Optimus", "startSec": 4.40, "endSec": 4.85, "probability": 0.95},
            {"word": "robot", "startSec": 4.90, "endSec": 5.25, "probability": 0.95},
            {"word": "in", "startSec": 5.30, "endSec": 5.45, "probability": 0.95},
            {"word": "your", "startSec": 5.50, "endSec": 5.65, "probability": 0.95},
            {"word": "home.", "startSec": 5.70, "endSec": 6.10, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, audio_duration_sec=6.2)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["severity"], "warning")
        self.assertEqual(issues[0]["code"], "UNEXPECTED_LETTER_SPELLING")
        self.assertIn("Nghi vấn sinh thêm chữ cái 'T' sau 'BOT'", issues[0]["message"])
        self.assertIn("00:00", issues[0]["message"])

    def test_case_b_exact_match_clean(self):
        """Case B clean: When BOT is pronounced cleanly as a word, no warning is flagged."""
        text = "Comment BOT if you would trust a robot in your home."
        mock_words = [
            {"word": "Comment", "startSec": 0.10, "endSec": 0.50, "probability": 0.95},
            {"word": "BOT", "startSec": 0.55, "endSec": 0.90, "probability": 0.95},
            {"word": "if", "startSec": 0.95, "endSec": 1.15, "probability": 0.95},
            {"word": "you", "startSec": 1.20, "endSec": 1.35, "probability": 0.95},
            {"word": "would", "startSec": 1.40, "endSec": 1.60, "probability": 0.95},
            {"word": "trust", "startSec": 1.65, "endSec": 2.00, "probability": 0.95},
            {"word": "a", "startSec": 2.05, "endSec": 2.15, "probability": 0.95},
            {"word": "robot", "startSec": 2.20, "endSec": 2.55, "probability": 0.95},
            {"word": "in", "startSec": 2.60, "endSec": 2.75, "probability": 0.95},
            {"word": "your", "startSec": 2.80, "endSec": 2.95, "probability": 0.95},
            {"word": "home.", "startSec": 3.00, "endSec": 3.40, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, audio_duration_sec=3.5)
        self.assertEqual(len(issues), 0)

    def test_case_b_human_exact_match_clean(self):
        """Common uppercase words like 'HUMAN' are read normally and not flagged."""
        text = "Comment HUMAN if you agree with this statement."
        mock_words = [
            {"word": "Comment", "startSec": 0.10, "endSec": 0.50, "probability": 0.95},
            {"word": "HUMAN", "startSec": 0.55, "endSec": 0.95, "probability": 0.95},
            {"word": "if", "startSec": 1.00, "endSec": 1.20, "probability": 0.95},
            {"word": "you", "startSec": 1.25, "endSec": 1.40, "probability": 0.95},
            {"word": "agree", "startSec": 1.45, "endSec": 1.80, "probability": 0.95},
            {"word": "with", "startSec": 1.85, "endSec": 2.00, "probability": 0.95},
            {"word": "this", "startSec": 2.05, "endSec": 2.25, "probability": 0.95},
            {"word": "statement.", "startSec": 2.30, "endSec": 2.85, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, audio_duration_sec=3.0)
        self.assertEqual(len(issues), 0)

    def test_real_acronyms_spelled_clean(self):
        """Real acronyms like USA, FBI, AI spelled out by TTS/ASR do not trigger false warnings."""
        text = "The USA and FBI utilize advanced AI models for safety."
        mock_words = [
            {"word": "The", "startSec": 0.1, "endSec": 0.25, "probability": 0.95},
            {"word": "U", "startSec": 0.3, "endSec": 0.45, "probability": 0.95},
            {"word": "S", "startSec": 0.5, "endSec": 0.65, "probability": 0.95},
            {"word": "A", "startSec": 0.7, "endSec": 0.85, "probability": 0.95},
            {"word": "and", "startSec": 0.9, "endSec": 1.05, "probability": 0.95},
            {"word": "F", "startSec": 1.1, "endSec": 1.25, "probability": 0.95},
            {"word": "B", "startSec": 1.3, "endSec": 1.45, "probability": 0.95},
            {"word": "I", "startSec": 1.5, "endSec": 1.65, "probability": 0.95},
            {"word": "utilize", "startSec": 1.7, "endSec": 2.10, "probability": 0.95},
            {"word": "advanced", "startSec": 2.15, "endSec": 2.60, "probability": 0.95},
            {"word": "A", "startSec": 2.65, "endSec": 2.80, "probability": 0.95},
            {"word": "I", "startSec": 2.85, "endSec": 3.00, "probability": 0.95},
            {"word": "models", "startSec": 3.05, "endSec": 3.45, "probability": 0.95},
            {"word": "for", "startSec": 3.50, "endSec": 3.65, "probability": 0.95},
            {"word": "safety.", "startSec": 3.70, "endSec": 4.10, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, audio_duration_sec=4.2)
        self.assertEqual(len(issues), 0)

    def test_empty_asr_words_returns_unverified(self):
        """When Whisper returns 0 words on valid audio, validation status must be unverified, NOT pass."""
        valid_path = os.path.join(self.dir, "valid_speech.wav")
        _create_wav(valid_path, 2.5, sr=24000)

        # Mock whisper model returning empty segments
        class MockEmptyWhisper:
            def transcribe(self, *args, **kwargs):
                return [], None

        from unittest.mock import patch
        with patch("voxlab_sidecar.asr_engine.get_shared_whisper_model", return_value=MockEmptyWhisper()):
            with patch("voxlab_sidecar.asr_engine.find_whisper_model_dir", return_value="/mock/dir"):
                res = audio_quality.validate_audio_quality(valid_path, text="This is a test of empty recognition data")
                self.assertEqual(res["status"], "unverified")
                self.assertIn("CTC", res["summary"])

    def test_low_coverage_returns_unverified(self):
        """When ASR coverage is < 20% on sentences with >= 6 words, status must be unverified."""
        valid_path = os.path.join(self.dir, "valid_speech_cov.wav")
        _create_wav(valid_path, 3.5, sr=24000)

        class MockWord:
            def __init__(self, word, start, end):
                self.word = word
                self.start = start
                self.end = end
                self.probability = 0.95

        class MockSegment:
            def __init__(self):
                self.words = [MockWord("This", 0.1, 0.4)]

        class MockLowCoverageWhisper:
            def transcribe(self, *args, **kwargs):
                return [MockSegment()], None

        from unittest.mock import patch
        with patch("voxlab_sidecar.asr_engine.get_shared_whisper_model", return_value=MockLowCoverageWhisper()):
            with patch("voxlab_sidecar.asr_engine.find_whisper_model_dir", return_value="/mock/dir"):
                # 10 words in script, only 1 detected (10% coverage < 20%)
                text = "This is a full sentence with ten words in total here"
                res = audio_quality.validate_audio_quality(valid_path, text=text)
                self.assertEqual(res["status"], "unverified")
                self.assertIn("CTC", res["summary"])

    def test_speed_scaled_abnormal_pause(self):
        """Pause threshold scales inversely with playback speed."""
        text = "moving freight on diesel fuel without pause"
        # 0.40s gap between diesel (end 1.5) and fuel (start 1.9)
        mock_words = [
            {"word": "moving", "startSec": 0.1, "endSec": 0.4, "probability": 0.95},
            {"word": "freight", "startSec": 0.45, "endSec": 0.8, "probability": 0.95},
            {"word": "on", "startSec": 0.85, "endSec": 1.0, "probability": 0.95},
            {"word": "diesel", "startSec": 1.05, "endSec": 1.5, "probability": 0.95},
            {"word": "fuel", "startSec": 1.90, "endSec": 2.2, "probability": 0.95},
            {"word": "without", "startSec": 2.25, "endSec": 2.6, "probability": 0.95},
            {"word": "pause", "startSec": 2.65, "endSec": 3.0, "probability": 0.95},
        ]
        # At speed=1.0: threshold is 0.50s -> 0.40s gap is NOT flagged
        issues_1x = audio_quality.analyze_word_alignment_issues(text, mock_words, speed=1.0)
        self.assertEqual(len(issues_1x), 0)

        # At speed=1.5: threshold is max(0.35, 0.50 / 1.5) = 0.35s -> 0.40s gap IS flagged
        issues_1_5x = audio_quality.analyze_word_alignment_issues(text, mock_words, speed=1.5)
        self.assertEqual(len(issues_1_5x), 1)
        self.assertEqual(issues_1_5x[0]["code"], "ABNORMAL_PAUSE")

    def test_line_break_in_delimiters_not_flagged_as_abnormal_pause(self):
        """Newlines in script are natural boundaries and do not trigger abnormal pause warnings."""
        text = "First line here\nSecond line follows"
        # 0.70s pause at newline between "here" and "Second"
        mock_words = [
            {"word": "First", "startSec": 0.1, "endSec": 0.4, "probability": 0.95},
            {"word": "line", "startSec": 0.45, "endSec": 0.7, "probability": 0.95},
            {"word": "here", "startSec": 0.75, "endSec": 1.0, "probability": 0.95},
            {"word": "Second", "startSec": 1.70, "endSec": 2.0, "probability": 0.95},
            {"word": "line", "startSec": 2.05, "endSec": 2.3, "probability": 0.95},
            {"word": "follows", "startSec": 2.35, "endSec": 2.7, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 0)

    def test_detect_acoustic_stutter_flags_repeated_syllables(self):
        """Acoustic stutter with short bursts and valley dip is detected via waveform."""
        sr = 24000
        # Create burst 1 (100ms 440Hz), silence valley (60ms), burst 2 (100ms 440Hz)
        t_burst = np.arange(int(0.10 * sr)) / sr
        burst = (0.35 * np.sin(2 * np.pi * 440 * t_burst)).astype(np.float32)
        valley = np.zeros(int(0.06 * sr), dtype=np.float32)
        audio = np.concatenate([np.zeros(int(0.1 * sr), dtype=np.float32), burst, valley, burst, np.zeros(int(0.1 * sr), dtype=np.float32)])

        stutters = audio_quality.detect_acoustic_stutter(audio, sr, text="single word")
        self.assertEqual(len(stutters), 1)
        self.assertEqual(stutters[0]["code"], "SUSPECTED_STUTTER")

    def test_detect_acoustic_stutter_ignores_vowel_elongation(self):
        """Continuous vowel elongation without energy dips is not flagged as stutter."""
        sr = 24000
        # Continuous uninterrupted 440Hz tone (300ms)
        t = np.arange(int(0.30 * sr)) / sr
        audio = (0.35 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)

        stutters = audio_quality.detect_acoustic_stutter(audio, sr, text="sooooo")
        self.assertEqual(len(stutters), 0)

    def test_detect_acoustic_stutter_ignores_intentional_script_repetition(self):
        """Intentional repetition in the script (e.g. 'that that') is not flagged as stutter."""
        sr = 24000
        t_burst = np.arange(int(0.10 * sr)) / sr
        burst = (0.35 * np.sin(2 * np.pi * 440 * t_burst)).astype(np.float32)
        valley = np.zeros(int(0.06 * sr), dtype=np.float32)
        audio = np.concatenate([np.zeros(int(0.1 * sr), dtype=np.float32), burst, valley, burst, np.zeros(int(0.1 * sr), dtype=np.float32)])

        mock_words = [
            {"word": "that", "startSec": 0.1, "endSec": 0.2, "probability": 0.95},
            {"word": "that", "startSec": 0.26, "endSec": 0.36, "probability": 0.95},
        ]
        # Text has intentional "that that"
        stutters = audio_quality.detect_acoustic_stutter(audio, sr, text="I said that that is correct", asr_words=mock_words)
        self.assertEqual(len(stutters), 0)

    def test_master_boundary_assembly_checks(self):
        """Master audio sequential assembly warns on excessive silence gap (>4.0s) and non-zero edges."""
        from voxlab_sidecar.audio_ops import assemble
        from voxlab_sidecar.server import RequestContext

        p1 = os.path.join(self.dir, "clip1.wav")
        p2 = os.path.join(self.dir, "clip2.wav")
        out = os.path.join(self.dir, "master.wav")

        # Clip 1 has a high amplitude cut at the end (0.35)
        sr = 44100
        data1 = np.ones(4410, dtype=np.float32) * 0.35
        sf.write(p1, data1, sr, subtype="PCM_16")

        # Clip 2 is normal
        data2 = np.zeros(4410, dtype=np.float32)
        sf.write(p2, data2, sr, subtype="PCM_16")

        class _MockCtx:
            cancelled = False
            def progress(self, *_a): pass
            def check_cancelled(self): pass

        ctx = _MockCtx()
        res = assemble("audio_ops.assemble", {
            "inputs": [
                {"path": p1, "gapAfterMs": 4500},  # > 4000ms excessive silence
                {"path": p2, "gapAfterMs": 0},
            ],
            "outputPath": out,
            "mode": "sequential",
        }, ctx)

        warnings = res.get("boundaryWarnings", [])
        self.assertTrue(any(w["type"] == "gap_too_long" for w in warnings))
        self.assertTrue(any(w["type"] == "click_pop_risk" for w in warnings))

    def test_vietnamese_phonetic_equivalence_gi_d_and_tr_ch(self):
        """Vietnamese phonetic variants (giọng vs dọng, trên vs chên) are equivalent and do not trigger swallowed/missing warnings."""
        text = "bản nghe thử giọng đọc mẫu trên VoxLab"
        mock_words = [
            {"word": "bản", "startSec": 0.1, "endSec": 0.3, "probability": 0.95},
            {"word": "nghe", "startSec": 0.35, "endSec": 0.55, "probability": 0.95},
            {"word": "thử", "startSec": 0.6, "endSec": 0.8, "probability": 0.95},
            {"word": "dọng", "startSec": 0.85, "endSec": 1.1, "probability": 0.95}, # giọng -> dọng
            {"word": "đọc", "startSec": 1.15, "endSec": 1.35, "probability": 0.95},
            {"word": "mẫu", "startSec": 1.4, "endSec": 1.6, "probability": 0.95},
            {"word": "chên", "startSec": 1.65, "endSec": 1.85, "probability": 0.95}, # trên -> chên
            {"word": "VoxLab", "startSec": 1.9, "endSec": 2.4, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 0)

    def test_loanword_podcast_equivalence(self):
        """Loanword 'podcast' recognized as 'cốt các' does not trigger swallowed warnings."""
        text = "Trong tập podcast ngày hôm nay"
        mock_words = [
            {"word": "Trong", "startSec": 0.1, "endSec": 0.3, "probability": 0.95},
            {"word": "tập", "startSec": 0.35, "endSec": 0.5, "probability": 0.95},
            {"word": "cốt", "startSec": 0.55, "endSec": 0.75, "probability": 0.95},
            {"word": "các", "startSec": 0.8, "endSec": 0.95, "probability": 0.95},
            {"word": "ngày", "startSec": 1.0, "endSec": 1.2, "probability": 0.95},
            {"word": "hôm", "startSec": 1.25, "endSec": 1.45, "probability": 0.95},
            {"word": "nay", "startSec": 1.5, "endSec": 1.7, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 0)

    def test_whisper_youtube_hallucination_filtered(self):
        """Whisper boilerplate hallucination tokens (e.g. subscribe, ghiền mì gõ) are filtered out and not flagged as EXTRA_WORD."""
        text = "chúng ta sẽ cùng khám phá"
        mock_words = [
            {"word": "subscribe", "startSec": 0.1, "endSec": 0.4, "probability": 0.95},
            {"word": "kênh", "startSec": 0.45, "endSec": 0.7, "probability": 0.95},
            {"word": "chúng", "startSec": 1.0, "endSec": 1.2, "probability": 0.95},
            {"word": "ta", "startSec": 1.25, "endSec": 1.4, "probability": 0.95},
            {"word": "sẽ", "startSec": 1.45, "endSec": 1.6, "probability": 0.95},
            {"word": "cùng", "startSec": 1.65, "endSec": 1.85, "probability": 0.95},
            {"word": "khám", "startSec": 1.9, "endSec": 2.1, "probability": 0.95},
            {"word": "phá", "startSec": 2.15, "endSec": 2.35, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 0)

    def test_prosodic_conjunction_pauses_not_flagged(self):
        """Natural pauses (<= 0.70s) before/after conjunctions like 'và' or 'that' are not flagged as abnormal pause."""
        text_vi = "Chúng ta tiếp tục và hoàn thành nhiệm vụ"
        mock_vi = [
            {"word": "Chúng", "startSec": 0.1, "endSec": 0.3, "probability": 0.95},
            {"word": "ta", "startSec": 0.35, "endSec": 0.5, "probability": 0.95},
            {"word": "tiếp", "startSec": 0.55, "endSec": 0.75, "probability": 0.95},
            {"word": "tục", "startSec": 0.80, "endSec": 1.0, "probability": 0.95},
            # 0.65s natural breath before conjunction 'và'
            {"word": "và", "startSec": 1.65, "endSec": 1.8, "probability": 0.95},
            {"word": "hoàn", "startSec": 1.85, "endSec": 2.05, "probability": 0.95},
            {"word": "thành", "startSec": 2.1, "endSec": 2.3, "probability": 0.95},
            {"word": "nhiệm", "startSec": 2.35, "endSec": 2.55, "probability": 0.95},
            {"word": "vụ", "startSec": 2.6, "endSec": 2.8, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text_vi, mock_vi)
        self.assertEqual(len(issues), 0)

    def test_two_tier_stutter_between_different_script_words_not_flagged(self):
        """Burst candidates spanning across two different words from the script are discarded by Tier 2 verification."""
        sr = 24000
        # Two harmonic bursts (e.g. 100ms 440Hz), valley 50ms
        t_burst = np.arange(int(0.10 * sr)) / sr
        burst = (0.35 * np.sin(2 * np.pi * 440 * t_burst)).astype(np.float32)
        valley = np.zeros(int(0.05 * sr), dtype=np.float32)
        audio = np.concatenate([np.zeros(int(0.1 * sr), dtype=np.float32), burst, valley, burst, np.zeros(int(0.1 * sr), dtype=np.float32)])

        # ASR confirms burst 1 belongs to "thử" and burst 2 belongs to "giọng"
        mock_words = [
            {"word": "thử", "startSec": 0.08, "endSec": 0.22, "probability": 0.95},
            {"word": "giọng", "startSec": 0.24, "endSec": 0.38, "probability": 0.95},
        ]
        stutters = audio_quality.detect_acoustic_stutter(audio, sr, text="thử giọng", asr_words=mock_words)
        self.assertEqual(len(stutters), 0)

    def test_mispronunciation_detection_steering_vs_steelering(self):
        """Test 11 case: 'steering' pronounced with intrusive syllable as 'steelering' is detected as SUSPECTED_MISPRONUNCIATION."""
        text = "The steering wheel provides accurate feedback."
        mock_words = [
            {"word": "The", "startSec": 0.1, "endSec": 0.25, "probability": 0.95},
            {"word": "steelering", "startSec": 0.3, "endSec": 0.85, "probability": 0.92},
            {"word": "wheel", "startSec": 0.9, "endSec": 1.15, "probability": 0.95},
            {"word": "provides", "startSec": 1.2, "endSec": 1.55, "probability": 0.95},
            {"word": "accurate", "startSec": 1.6, "endSec": 1.95, "probability": 0.95},
            {"word": "feedback.", "startSec": 2.0, "endSec": 2.45, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], "SUSPECTED_MISPRONUNCIATION")
        self.assertIn("steering", issues[0]["words"])
        self.assertIn("steelering", issues[0]["words"])

    def test_extra_word_detection_should_test_11(self):
        """Test 11 case: extra spoken word 'should' in 'so you never miss a single update' is detected as EXTRA_WORD."""
        text = "so you never miss a single update"
        mock_words = [
            {"word": "so", "startSec": 0.1, "endSec": 0.25, "probability": 0.95},
            {"word": "you", "startSec": 0.26, "endSec": 0.40, "probability": 0.95},
            {"word": "should", "startSec": 0.45, "endSec": 0.70, "probability": 0.88},
            {"word": "never", "startSec": 0.75, "endSec": 1.00, "probability": 0.95},
            {"word": "miss", "startSec": 1.05, "endSec": 1.25, "probability": 0.95},
            {"word": "a", "startSec": 1.26, "endSec": 1.35, "probability": 0.95},
            {"word": "single", "startSec": 1.40, "endSec": 1.70, "probability": 0.95},
            {"word": "update", "startSec": 1.75, "endSec": 2.10, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], "EXTRA_WORD")
        self.assertEqual(issues[0]["words"], ["should"])

    def test_extra_word_detection_eat_test_10(self):
        """Test 10 case: extra spoken word 'Eat' outside script is detected as EXTRA_WORD."""
        text = "Inside an industrial plant, hazards are governed by policies."
        mock_words = [
            {"word": "Inside", "startSec": 0.1, "endSec": 0.4, "probability": 0.95},
            {"word": "Eat", "startSec": 0.45, "endSec": 0.75, "probability": 0.85},
            {"word": "an", "startSec": 0.8, "endSec": 0.95, "probability": 0.95},
            {"word": "industrial", "startSec": 1.0, "endSec": 1.5, "probability": 0.95},
            {"word": "plant,", "startSec": 1.55, "endSec": 1.9, "probability": 0.95},
            {"word": "hazards", "startSec": 2.0, "endSec": 2.4, "probability": 0.95},
            {"word": "are", "startSec": 2.45, "endSec": 2.6, "probability": 0.95},
            {"word": "governed", "startSec": 2.65, "endSec": 3.0, "probability": 0.95},
            {"word": "by", "startSec": 3.05, "endSec": 3.2, "probability": 0.95},
            {"word": "policies.", "startSec": 3.25, "endSec": 3.7, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], "EXTRA_WORD")
        self.assertEqual(issues[0]["words"], ["eat"])

    def test_intentional_repetition_in_script_not_flagged(self):
        """Intentional repeat in script (e.g. 'that that') is not flagged as stutter or duplicate."""
        text = "He knew that that was the right answer."
        mock_words = [
            {"word": "He", "startSec": 0.1, "endSec": 0.3, "probability": 0.95},
            {"word": "knew", "startSec": 0.35, "endSec": 0.6, "probability": 0.95},
            {"word": "that", "startSec": 0.65, "endSec": 0.85, "probability": 0.95},
            {"word": "that", "startSec": 0.9, "endSec": 1.1, "probability": 0.95},
            {"word": "was", "startSec": 1.15, "endSec": 1.3, "probability": 0.95},
            {"word": "the", "startSec": 1.35, "endSec": 1.45, "probability": 0.95},
            {"word": "right", "startSec": 1.5, "endSec": 1.75, "probability": 0.95},
            {"word": "answer.", "startSec": 1.8, "endSec": 2.2, "probability": 0.95},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words)
        self.assertEqual(len(issues), 0)

    def test_compound_numbers_three_hundred_and_fifty_five_not_flagged(self):
        """Verifies that compound number words matching digit representations are not flagged as swallowed."""
        # English: 'three hundred' vs '300'
        text_en = "Now picture roughly three hundred cars filling it row after row."
        asr_en = [
            {"word": "Now", "startSec": 0.1, "endSec": 0.3, "probability": 0.98},
            {"word": "picture", "startSec": 0.35, "endSec": 0.7, "probability": 0.98},
            {"word": "roughly", "startSec": 0.75, "endSec": 1.1, "probability": 0.98},
            {"word": "300", "startSec": 1.15, "endSec": 1.6, "probability": 0.98},
            {"word": "cars", "startSec": 1.65, "endSec": 1.95, "probability": 0.98},
            {"word": "filling", "startSec": 2.0, "endSec": 2.3, "probability": 0.98},
            {"word": "it", "startSec": 2.35, "endSec": 2.45, "probability": 0.98},
            {"word": "row", "startSec": 2.5, "endSec": 2.7, "probability": 0.98},
            {"word": "after", "startSec": 2.75, "endSec": 2.95, "probability": 0.98},
            {"word": "row.", "startSec": 3.0, "endSec": 3.3, "probability": 0.98},
        ]
        issues_en = audio_quality.analyze_word_alignment_issues(text_en, asr_en, language="en")
        self.assertEqual(len(issues_en), 0, f"Expected 0 issues for three hundred -> 300, got: {issues_en}")

        # English: 'fifty five' vs '55'
        text_55 = "every American over fifty five should answer before these cars arrive."
        asr_55 = [
            {"word": "every", "startSec": 0.1, "endSec": 0.35, "probability": 0.98},
            {"word": "American", "startSec": 0.4, "endSec": 0.8, "probability": 0.98},
            {"word": "over", "startSec": 0.85, "endSec": 1.1, "probability": 0.98},
            {"word": "55", "startSec": 1.15, "endSec": 1.5, "probability": 0.98},
            {"word": "should", "startSec": 1.55, "endSec": 1.75, "probability": 0.98},
            {"word": "answer", "startSec": 1.8, "endSec": 2.1, "probability": 0.98},
            {"word": "before", "startSec": 2.15, "endSec": 2.4, "probability": 0.98},
            {"word": "these", "startSec": 2.45, "endSec": 2.65, "probability": 0.98},
            {"word": "cars", "startSec": 2.7, "endSec": 2.95, "probability": 0.98},
            {"word": "arrive.", "startSec": 3.0, "endSec": 3.4, "probability": 0.98},
        ]
        issues_55 = audio_quality.analyze_word_alignment_issues(text_55, asr_55, language="en")
        self.assertEqual(len(issues_55), 0, f"Expected 0 issues for fifty five -> 55, got: {issues_55}")

        # Vietnamese: 'ba trăm' vs '300'
        text_vi = "khoảng ba trăm chiếc xe xếp hàng."
        asr_vi = [
            {"word": "khoảng", "startSec": 0.1, "endSec": 0.4, "probability": 0.98},
            {"word": "300", "startSec": 0.45, "endSec": 0.85, "probability": 0.98},
            {"word": "chiếc", "startSec": 0.9, "endSec": 1.15, "probability": 0.98},
            {"word": "xe", "startSec": 1.2, "endSec": 1.45, "probability": 0.98},
            {"word": "xếp", "startSec": 1.5, "endSec": 1.75, "probability": 0.98},
            {"word": "hàng.", "startSec": 1.8, "endSec": 2.1, "probability": 0.98},
        ]
        issues_vi = audio_quality.analyze_word_alignment_issues(text_vi, asr_vi, language="vi")
        self.assertEqual(len(issues_vi), 0, f"Expected 0 issues for ba trăm -> 300, got: {issues_vi}")

    def test_multisyllabic_words_children_and_over_no_false_stutter(self):
        """Clean multisyllabic words (children, over) with natural syllable bursts do not trigger stutter warnings."""
        sr = 24000
        # Create audio with two bursts simulating syllables of 'children'
        t_burst = np.arange(int(0.10 * sr)) / sr
        burst = (0.35 * np.sin(2 * np.pi * 440 * t_burst)).astype(np.float32)
        gap = np.zeros(int(0.04 * sr), dtype=np.float32)
        audio = np.concatenate([np.zeros(int(0.1 * sr), dtype=np.float32), burst, gap, burst, np.zeros(int(0.1 * sr), dtype=np.float32)])

        # ASR recognizes a single multisyllabic word 'children' spanning the duration
        mock_words = [
            {"word": "children", "startSec": 0.08, "endSec": 0.36, "probability": 0.99},
        ]
        issues = audio_quality.detect_acoustic_stutter(audio, sr, text="children", asr_words=mock_words)
        self.assertEqual(len(issues), 0, f"Expected 0 issues for multisyllabic 'children', got: {issues}")

        # ASR recognizes 'over'
        mock_words_over = [
            {"word": "over", "startSec": 0.08, "endSec": 0.36, "probability": 0.97},
        ]
        issues_over = audio_quality.detect_acoustic_stutter(audio, sr, text="over", asr_words=mock_words_over)
        self.assertEqual(len(issues_over), 0, f"Expected 0 issues for multisyllabic 'over', got: {issues_over}")

    def test_swallowed_number_part_detected(self):
        """When a word of a compound number is swallowed, SUSPECTED_SWALLOWED is correctly raised."""
        # 'three hundred' in text, but ASR only captured 'three' (omitted 'hundred')
        text = "roughly three hundred cars"
        mock_words = [
            {"word": "roughly", "startSec": 0.1, "endSec": 0.4, "probability": 0.98},
            {"word": "three", "startSec": 0.45, "endSec": 0.75, "probability": 0.98},
            {"word": "cars", "startSec": 0.8, "endSec": 1.1, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        self.assertTrue(
            any(i["code"] in ("SUSPECTED_SWALLOWED", "MISSING_WORD") and "hundred" in i.get("words", []) for i in issues),
            f"Expected swallowed hundred, got: {issues}",
        )

        # 'fifty five' in text, but ASR only captured '50' (omitted 'five')
        text_55 = "American over fifty five should answer"
        mock_words_50 = [
            {"word": "American", "startSec": 0.1, "endSec": 0.5, "probability": 0.98},
            {"word": "over", "startSec": 0.55, "endSec": 0.8, "probability": 0.98},
            {"word": "50", "startSec": 0.85, "endSec": 1.1, "probability": 0.98},
            {"word": "should", "startSec": 1.15, "endSec": 1.45, "probability": 0.98},
            {"word": "answer", "startSec": 1.5, "endSec": 1.85, "probability": 0.98},
        ]
        issues_50 = audio_quality.analyze_word_alignment_issues(text_55, mock_words_50, language="en")
        self.assertTrue(
            any(i["code"] in ("SUSPECTED_SWALLOWED", "MISSING_WORD") and "five" in i.get("words", []) for i in issues_50),
            f"Expected swallowed five, got: {issues_50}",
        )

    def test_non_equivalent_numbers_detected(self):
        """Non-equivalent numbers (300 vs 50) are not marked equivalent and trigger warning."""
        text = "roughly three hundred cars"
        mock_words = [
            {"word": "roughly", "startSec": 0.1, "endSec": 0.4, "probability": 0.98},
            {"word": "50", "startSec": 0.45, "endSec": 0.75, "probability": 0.98},
            {"word": "cars", "startSec": 0.8, "endSec": 1.1, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        self.assertTrue(
            any(i["code"] in ("SUSPECTED_SWALLOWED", "SUSPECTED_MISPRONUNCIATION") for i in issues),
            f"Expected issue for 300 vs 50, got: {issues}",
        )

    def test_row_after_row_no_false_stutter(self):
        """Valid repetitions with intervening words like 'row after row' are not flagged as stutter."""
        text = "Picture roughly three hundred cars filling it, row after row, and not one of them has a steering wheel."
        sr = 24000
        t_burst = np.arange(int(0.12 * sr)) / sr
        burst = (0.35 * np.sin(2 * np.pi * 300 * t_burst)).astype(np.float32)

        audio = np.concatenate([
            np.zeros(int(0.05 * sr), dtype=np.float32),
            burst,
            np.zeros(int(0.10 * sr), dtype=np.float32),
            burst,
            np.zeros(int(0.1 * sr), dtype=np.float32)
        ])

        asr_words = [
            {"word": "Picture", "startSec": 0.0, "endSec": 0.3, "probability": 0.98},
            {"word": "roughly", "startSec": 0.35, "endSec": 0.6, "probability": 0.98},
            {"word": "300", "startSec": 0.65, "endSec": 0.9, "probability": 0.98},
            {"word": "cars", "startSec": 0.95, "endSec": 1.2, "probability": 0.98},
            {"word": "filling", "startSec": 1.25, "endSec": 1.5, "probability": 0.98},
            {"word": "it,", "startSec": 1.55, "endSec": 1.7, "probability": 0.98},
            {"word": "row", "startSec": 1.75, "endSec": 1.95, "probability": 0.98},
            {"word": "after", "startSec": 2.0, "endSec": 2.2, "probability": 0.98},
            {"word": "row,", "startSec": 2.25, "endSec": 2.45, "probability": 0.98},
            {"word": "and", "startSec": 2.5, "endSec": 2.6, "probability": 0.98},
            {"word": "not", "startSec": 2.65, "endSec": 2.8, "probability": 0.98},
            {"word": "one", "startSec": 2.85, "endSec": 3.0, "probability": 0.98},
            {"word": "of", "startSec": 3.05, "endSec": 3.15, "probability": 0.98},
            {"word": "them", "startSec": 3.2, "endSec": 3.35, "probability": 0.98},
            {"word": "has", "startSec": 3.4, "endSec": 3.55, "probability": 0.98},
            {"word": "a", "startSec": 3.6, "endSec": 3.65, "probability": 0.98},
            {"word": "steering", "startSec": 3.7, "endSec": 4.0, "probability": 0.98},
            {"word": "wheel.", "startSec": 4.05, "endSec": 4.3, "probability": 0.98},
        ]
        # Alignment check
        align_issues = audio_quality.analyze_word_alignment_issues(text, asr_words, language="en")
        self.assertEqual(len(align_issues), 0, f"Expected 0 alignment issues for row after row, got: {align_issues}")

        # Acoustic stutter check
        stutter_issues = audio_quality.detect_acoustic_stutter(audio, sr, text=text, asr_words=asr_words, language="en")
        self.assertEqual(len(stutter_issues), 0, f"Expected 0 stutter issues for row after row, got: {stutter_issues}")

    def test_row_row_after_row_flags_stutter(self):
        """Unintended consecutive repetition 'row row after row' flags warning."""
        text = "Picture roughly three hundred cars filling it, row after row, and not one of them has a steering wheel."
        asr_words_repeat = [
            {"word": "row", "startSec": 0.1, "endSec": 0.3, "probability": 0.98},
            {"word": "row", "startSec": 0.35, "endSec": 0.55, "probability": 0.98},
            {"word": "after", "startSec": 0.6, "endSec": 0.8, "probability": 0.98},
            {"word": "row,", "startSec": 0.85, "endSec": 1.05, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues("row after row", asr_words_repeat, language="en")
        self.assertTrue(
            any(i["code"] in ("REPEATED_WORD", "SUSPECTED_STUTTER") and "row" in i.get("words", []) for i in issues),
            f"Expected repeated row detected, got: {issues}",
        )

    def test_excessive_repeat_that_that_that_flags_repetition(self):
        """When text has 'that that' (2x) but ASR has 'that that that' (3x), the extra repeat is flagged."""
        text = "I know that that is true."
        mock_words = [
            {"word": "I", "startSec": 0.1, "endSec": 0.3, "probability": 0.98},
            {"word": "know", "startSec": 0.35, "endSec": 0.6, "probability": 0.98},
            {"word": "that", "startSec": 0.65, "endSec": 0.85, "probability": 0.98},
            {"word": "that", "startSec": 0.9, "endSec": 1.1, "probability": 0.98},
            {"word": "that", "startSec": 1.15, "endSec": 1.35, "probability": 0.98},
            {"word": "is", "startSec": 1.4, "endSec": 1.55, "probability": 0.98},
            {"word": "true.", "startSec": 1.6, "endSec": 1.9, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        self.assertTrue(
            any(i["code"] in ("REPEATED_WORD", "SUSPECTED_STUTTER") and "that" in i.get("words", []) for i in issues),
            f"Expected repeated that detected for 3x, got: {issues}",
        )

    def test_comma_number_sequence_alignment(self):
        """Comma-separated numbers like 'sixty nine, one hundred twenty six, one hundred fifty eight' align cleanly."""
        text = "sixty nine, one hundred twenty six, one hundred fifty eight"
        asr_words = [
            {"word": "69,", "startSec": 0.1, "endSec": 0.5, "probability": 0.99},
            {"word": "126,", "startSec": 0.6, "endSec": 1.1, "probability": 0.99},
            {"word": "158", "startSec": 1.2, "endSec": 1.8, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, asr_words, language="en")
        self.assertEqual(len(issues), 0, f"Expected 0 issues for comma number sequence, got: {issues}")

    def test_chunk_30_decimal_separated_numbers_no_false_warning(self):
        """Chunk 30 scenario: TTS speaks all 5 decimal numbers correctly, ASR transcribes as separated numbers.
        Zero false 'Thiếu từ' (MISSING_WORD/SUSPECTED_SWALLOWED) warnings must be generated.
        """
        text = "zero point eight and two point eight plus one point four then four point two and thirteen point five"
        mock_words = [
            {"word": "0", "startSec": 0.1, "endSec": 0.40, "probability": 0.98},
            {"word": "8", "startSec": 0.55, "endSec": 0.85, "probability": 0.98},
            {"word": "and", "startSec": 0.90, "endSec": 1.05, "probability": 0.98},
            {"word": "2", "startSec": 1.15, "endSec": 1.45, "probability": 0.98},
            {"word": "8", "startSec": 1.60, "endSec": 1.90, "probability": 0.98},
            {"word": "plus", "startSec": 1.95, "endSec": 2.20, "probability": 0.98},
            {"word": "1", "startSec": 2.30, "endSec": 2.55, "probability": 0.98},
            {"word": "4", "startSec": 2.70, "endSec": 2.95, "probability": 0.98},
            {"word": "then", "startSec": 3.00, "endSec": 3.20, "probability": 0.98},
            {"word": "4", "startSec": 3.30, "endSec": 3.55, "probability": 0.98},
            {"word": "2", "startSec": 3.70, "endSec": 3.95, "probability": 0.98},
            {"word": "and", "startSec": 4.00, "endSec": 4.15, "probability": 0.98},
            {"word": "13", "startSec": 4.25, "endSec": 4.65, "probability": 0.98},
            {"word": "5", "startSec": 4.80, "endSec": 5.15, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en", audio_duration_sec=5.3)
        self.assertEqual(len(issues), 0, f"Expected 0 issues for Chunk 30 decimals, got: {issues}")

    def test_single_decimals_separated_asr_no_false_warning(self):
        """Single decimal expressions in English and Vietnamese matching separated ASR output."""
        cases = [
            ("zero point eight", [{"word": "0", "startSec": 0.1, "endSec": 0.4, "probability": 0.98}, {"word": "8", "startSec": 0.55, "endSec": 0.85, "probability": 0.98}], "en"),
            ("two point eight", [{"word": "2", "startSec": 0.1, "endSec": 0.35, "probability": 0.98}, {"word": "8", "startSec": 0.5, "endSec": 0.8, "probability": 0.98}], "en"),
            ("thirteen point five", [{"word": "13", "startSec": 0.1, "endSec": 0.45, "probability": 0.98}, {"word": "5", "startSec": 0.6, "endSec": 0.9, "probability": 0.98}], "en"),
            ("không phẩy tám", [{"word": "0", "startSec": 0.1, "endSec": 0.35, "probability": 0.98}, {"word": "8", "startSec": 0.5, "endSec": 0.8, "probability": 0.98}], "vi"),
            ("0.8", [{"word": "0", "startSec": 0.1, "endSec": 0.35, "probability": 0.98}, {"word": "8", "startSec": 0.5, "endSec": 0.8, "probability": 0.98}], "en"),
            ("0,8", [{"word": "0", "startSec": 0.1, "endSec": 0.35, "probability": 0.98}, {"word": "8", "startSec": 0.5, "endSec": 0.8, "probability": 0.98}], "vi"),
        ]
        for phrase, asr_w, lang in cases:
            issues = audio_quality.analyze_word_alignment_issues(phrase, asr_w, language=lang, audio_duration_sec=1.0)
            self.assertEqual(len(issues), 0, f"Expected 0 issues for '{phrase}', got: {issues}")

    def test_decimal_actual_swallowed_point_flags_missing_word(self):
        """When TTS actually swallows or omits 'point' (says 'zero eight' with tight gap and short duration),
        a MISSING_WORD or SUSPECTED_SWALLOWED warning must be emitted.
        """
        text = "zero point eight"
        mock_words = [
            {"word": "0", "startSec": 0.1, "endSec": 0.25, "probability": 0.98},
            {"word": "8", "startSec": 0.28, "endSec": 0.42, "probability": 0.98},  # gap 0.03s, total 0.32s!
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en", audio_duration_sec=0.5)
        self.assertTrue(
            any(i["code"] in ("MISSING_WORD", "SUSPECTED_SWALLOWED") and "point" in i.get("words", []) for i in issues),
            f"Expected missing point detected for swallowed audio, got: {issues}",
        )

    def test_decimal_mispronunciation_wrong_numbers_flagged(self):
        """When digits differ (e.g. 'two point eight' but ASR transcribes '2 4' or '2.4'),
        SUSPECTED_MISPRONUNCIATION must be flagged.
        """
        text = "two point eight"
        # Case A: Separated wrong digits '2 4'
        asr_separated = [
            {"word": "2", "startSec": 0.1, "endSec": 0.35, "probability": 0.98},
            {"word": "4", "startSec": 0.5, "endSec": 0.8, "probability": 0.98},
        ]
        issues_a = audio_quality.analyze_word_alignment_issues(text, asr_separated, language="en")
        self.assertTrue(
            any(i["code"] == "SUSPECTED_MISPRONUNCIATION" for i in issues_a),
            f"Expected mispronunciation for 2.8 vs 2 4, got: {issues_a}",
        )

        # Case B: Single token wrong decimal '2.4'
        asr_single = [
            {"word": "2.4", "startSec": 0.1, "endSec": 0.6, "probability": 0.98},
        ]
        issues_b = audio_quality.analyze_word_alignment_issues(text, asr_single, language="en")
        self.assertTrue(
            any(i["code"] == "SUSPECTED_MISPRONUNCIATION" for i in issues_b),
            f"Expected mispronunciation for 2.8 vs 2.4, got: {issues_b}",
        )

    def test_decimal_repetition_and_extra_word_flagged(self):
        """When ASR transcribes repetition or extra word inside decimal expression, warnings must be emitted."""
        # Repetition 'zero point point eight'
        text_rep = "zero point eight"
        asr_rep = [
            {"word": "zero", "startSec": 0.1, "endSec": 0.3, "probability": 0.98},
            {"word": "point", "startSec": 0.35, "endSec": 0.55, "probability": 0.98},
            {"word": "point", "startSec": 0.6, "endSec": 0.8, "probability": 0.98},
            {"word": "eight", "startSec": 0.85, "endSec": 1.1, "probability": 0.98},
        ]
        issues_rep = audio_quality.analyze_word_alignment_issues(text_rep, asr_rep, language="en")
        self.assertTrue(
            any(i["code"] in ("REPEATED_WORD", "SUSPECTED_STUTTER") and "point" in i.get("words", []) for i in issues_rep),
            f"Expected repeated point detected, got: {issues_rep}",
        )

        # Extra word 'zero should point eight'
        text_extra = "zero point eight"
        asr_extra = [
            {"word": "zero", "startSec": 0.1, "endSec": 0.3, "probability": 0.98},
            {"word": "should", "startSec": 0.35, "endSec": 0.6, "probability": 0.98},
            {"word": "point", "startSec": 0.65, "endSec": 0.85, "probability": 0.98},
            {"word": "eight", "startSec": 0.9, "endSec": 1.15, "probability": 0.98},
        ]
        issues_extra = audio_quality.analyze_word_alignment_issues(text_extra, asr_extra, language="en")
        self.assertTrue(
            any(i["code"] == "EXTRA_WORD" and "should" in i.get("words", []) for i in issues_extra),
            f"Expected extra word 'should' detected, got: {issues_extra}",
        )

    def test_slow_reading_swallowed_point_flagged_with_audio_waveform(self):
        """CRITICAL TEST (User Prompt Section 10 - Group B):
        When TTS says 'zero eight' SLOWLY (e.g. total duration 1.0s, gap 0.25s with silence/pause),
        it must NEVER falsely pass as 'Đạt' merely because duration is long!
        Hypothesis B (omission) must be confirmed and MISSING_WORD must be emitted.
        """
        text = "zero point eight"
        sr = 16000
        # 1.1s total audio:
        # 0.0 - 0.1s: lead-in
        # 0.1 - 0.45s: speech for "0"
        # 0.45 - 0.70s: silent pause between "0" and "8" (RMS ~ 0.0)
        # 0.70 - 1.05s: speech for "8"
        total_samples = int(1.15 * sr)
        audio = np.zeros(total_samples, dtype=np.float32)
        # Add tone for "0"
        t_zero = np.arange(int(0.35 * sr)) / sr
        audio[int(0.1 * sr) : int(0.45 * sr)] = (0.3 * np.sin(2 * np.pi * 300 * t_zero)).astype(np.float32)
        # Silent gap: int(0.45 * sr) to int(0.70 * sr) is 0.0
        # Add tone for "8"
        t_eight = np.arange(int(0.35 * sr)) / sr
        audio[int(0.70 * sr) : int(1.05 * sr)] = (0.3 * np.sin(2 * np.pi * 350 * t_eight)).astype(np.float32)

        mock_words = [
            {"word": "0", "startSec": 0.10, "endSec": 0.45, "probability": 0.98},
            {"word": "8", "startSec": 0.70, "endSec": 1.05, "probability": 0.98},
        ]
        # In commit bb4e813, total_dec_dur = 0.95s >= 0.54s and gap = 0.25s >= 0.12s caused false pass!
        # With new Two-Hypothesis logic, silent gap without separator audio MUST flag MISSING_WORD:
        issues = audio_quality.analyze_word_alignment_issues(
            text,
            mock_words,
            language="en",
            audio_duration_sec=1.15,
            audio_data=audio,
            sample_rate=sr,
        )
        self.assertTrue(
            any(i["code"] in ("MISSING_WORD", "SUSPECTED_SWALLOWED") and "point" in i.get("words", []) for i in issues),
            f"Expected missing point detected on slow reading with silent pause, got: {issues}",
        )

    def test_two_hypothesis_slice_transcription_evaluation(self):
        """Simulate second-pass whisper transcription on audio slice:
        - When slice transcription detects 'point' or '0.8': Hypothesis A confirmed -> PASS.
        - When slice transcription detects 'zero eight' without separator (even slow): Hypothesis B confirmed -> MISSING_WORD.
        """
        text = "zero point eight"
        sr = 16000
        audio = np.zeros(int(1.2 * sr), dtype=np.float32)

        # Mock whisper segment and result helper
        class MockWord:
            def __init__(self, w):
                self.word = w

        class MockSeg:
            def __init__(self, text, words):
                self.text = text
                self.words = [MockWord(w) for w in words]

        class MockWhisperFull:
            def transcribe(self, audio_file, **kwargs):
                return [MockSeg("0.8", ["0.8"])], {}

        class MockWhisperOmission:
            def transcribe(self, audio_file, **kwargs):
                return [MockSeg("zero eight", ["zero", "eight"])], {}

        mock_words = [
            {"word": "0", "startSec": 0.10, "endSec": 0.40, "probability": 0.98},
            {"word": "8", "startSec": 0.65, "endSec": 0.95, "probability": 0.98},
        ]

        # Case 1: Slice re-transcription proves Hypothesis A (0.8 / point pronounced) -> PASS
        issues_pass = audio_quality.analyze_word_alignment_issues(
            text,
            mock_words,
            language="en",
            audio_duration_sec=1.2,
            audio_data=audio,
            sample_rate=sr,
            whisper_model=MockWhisperFull(),
        )
        self.assertEqual(len(issues_pass), 0, f"Expected 0 issues when slice proves Hypothesis A, got: {issues_pass}")

        # Case 2: Slice re-transcription proves Hypothesis B (only 'zero eight' pronounced) -> MISSING_WORD
        issues_fail = audio_quality.analyze_word_alignment_issues(
            text,
            mock_words,
            language="en",
            audio_duration_sec=1.2,
            audio_data=audio,
            sample_rate=sr,
            whisper_model=MockWhisperOmission(),
        )
        self.assertTrue(
            any(i["code"] in ("MISSING_WORD", "SUSPECTED_SWALLOWED") and "point" in i.get("words", []) for i in issues_fail),
            f"Expected missing point when slice proves omission, got: {issues_fail}",
        )

    def test_group_b_all_swallowed_decimals_flagged_both_fast_and_slow(self):
        """User Prompt Section 10 - Group B:
        - zero point eight -> zero eight (fast & slow)
        - two point eight -> two eight (fast & slow)
        - thirteen point five -> thirteen five (fast & slow)
        All must be flagged as MISSING_WORD.
        """
        cases = [
            ("zero point eight", "0", "8", "point"),
            ("two point eight", "2", "8", "point"),
            ("thirteen point five", "13", "5", "point"),
        ]
        sr = 16000

        class MockWhisperOmission:
            def transcribe(self, audio_file, **kwargs):
                return [], {}

        for phrase, w_num, f_num, sep in cases:
            # Sub-case: Fast reading (tight gap 0.04s, total 0.30s)
            mock_fast = [
                {"word": w_num, "startSec": 0.10, "endSec": 0.22, "probability": 0.98},
                {"word": f_num, "startSec": 0.26, "endSec": 0.40, "probability": 0.98},
            ]
            issues_fast = audio_quality.analyze_word_alignment_issues(
                phrase, mock_fast, language="en", audio_duration_sec=0.5
            )
            self.assertTrue(
                any(i["code"] in ("MISSING_WORD", "SUSPECTED_SWALLOWED") and sep in i.get("words", []) for i in issues_fast),
                f"Fast omitted '{phrase}' must flag missing separator, got: {issues_fast}",
            )

            # Sub-case: Slow reading (gap 0.25s silence, total 1.0s)
            audio_slow = np.zeros(int(1.2 * sr), dtype=np.float32)
            mock_slow = [
                {"word": w_num, "startSec": 0.10, "endSec": 0.45, "probability": 0.98},
                {"word": f_num, "startSec": 0.70, "endSec": 1.05, "probability": 0.98},
            ]
            issues_slow = audio_quality.analyze_word_alignment_issues(
                phrase,
                mock_slow,
                language="en",
                audio_duration_sec=1.2,
                audio_data=audio_slow,
                sample_rate=sr,
            )
            self.assertTrue(
                any(i["code"] in ("MISSING_WORD", "SUSPECTED_SWALLOWED") and sep in i.get("words", []) for i in issues_slow),
                f"Slow omitted '{phrase}' must flag missing separator, got: {issues_slow}",
            )

    def test_unverified_status_hierarchy_when_ambiguous(self):
        """When evidence cannot verify separator and model is missing with acoustic energy present,
        status must be 'unverified', never falsely 'pass'.
        """
        text = "zero point eight"
        sr = 16000
        # Audio with non-zero noise in the gap, but no whisper model to verify:
        audio = np.zeros(int(1.2 * sr), dtype=np.float32)
        # Put moderate noise in the gap:
        audio[int(0.45 * sr) : int(0.65 * sr)] = (0.05 * np.random.randn(int(0.20 * sr))).astype(np.float32)

        mock_words = [
            {"word": "0", "startSec": 0.10, "endSec": 0.45, "probability": 0.98},
            {"word": "8", "startSec": 0.65, "endSec": 1.00, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(
            text,
            mock_words,
            language="en",
            audio_duration_sec=1.2,
            audio_data=audio,
            sample_rate=sr,
            whisper_model=None,  # No model available to verify
        )
        self.assertTrue(
            any(i.get("severity") == "unverified" for i in issues),
            f"Expected unverified status when ambiguous without model, got: {issues}",
        )

    def test_phase_a_number_currency_range_unit_equivalences_no_false_warnings(self):
        """Phase A mandatory equivalences: BPE-split thousands, ranges, currency, units, spoken digits, possessives."""
        cases = [
            (
                "Up to eighty two thousand pounds",
                [
                    {"word": "Up", "startSec": 0.1, "endSec": 0.25, "probability": 0.99},
                    {"word": "to", "startSec": 0.26, "endSec": 0.35, "probability": 0.99},
                    {"word": "82", "startSec": 0.40, "endSec": 0.70, "probability": 0.99},
                    {"word": ",000", "startSec": 0.72, "endSec": 1.05, "probability": 0.99},
                    {"word": "pounds", "startSec": 1.10, "endSec": 1.45, "probability": 0.99},
                ],
            ),
            (
                "About two thousand eight hundred cycles",
                [
                    {"word": "About", "startSec": 0.1, "endSec": 0.35, "probability": 0.99},
                    {"word": "2", "startSec": 0.40, "endSec": 0.60, "probability": 0.99},
                    {"word": ",800", "startSec": 0.62, "endSec": 0.95, "probability": 0.99},
                    {"word": "cycles", "startSec": 1.00, "endSec": 1.40, "probability": 0.99},
                ],
            ),
            (
                "Delivering seven to eight thousand units",
                [
                    {"word": "Delivering", "startSec": 0.1, "endSec": 0.5, "probability": 0.99},
                    {"word": "7", "startSec": 0.55, "endSec": 0.70, "probability": 0.99},
                    {"word": ",000", "startSec": 0.72, "endSec": 0.90, "probability": 0.99},
                    {"word": "to", "startSec": 0.92, "endSec": 1.05, "probability": 0.99},
                    {"word": "8", "startSec": 1.08, "endSec": 1.25, "probability": 0.99},
                    {"word": ",000", "startSec": 1.27, "endSec": 1.55, "probability": 0.99},
                    {"word": "units", "startSec": 1.60, "endSec": 1.95, "probability": 0.99},
                ],
            ),
            (
                "Slashes energy costs by sixty to seventy percent",
                [
                    {"word": "Slashes", "startSec": 0.1, "endSec": 0.4, "probability": 0.99},
                    {"word": "energy", "startSec": 0.45, "endSec": 0.75, "probability": 0.99},
                    {"word": "costs", "startSec": 0.80, "endSec": 1.05, "probability": 0.99},
                    {"word": "by", "startSec": 1.08, "endSec": 1.20, "probability": 0.99},
                    {"word": "60", "startSec": 1.25, "endSec": 1.55, "probability": 0.99},
                    {"word": "-70", "startSec": 1.60, "endSec": 1.95, "probability": 0.99},
                    {"word": "%", "startSec": 1.98, "endSec": 2.30, "probability": 0.99},
                ],
            ),
            (
                "Over seven hundred and seventy million miles",
                [
                    {"word": "Over", "startSec": 0.1, "endSec": 0.35, "probability": 0.99},
                    {"word": "770", "startSec": 0.40, "endSec": 0.95, "probability": 0.99},
                    {"word": "million", "startSec": 0.98, "endSec": 1.35, "probability": 0.99},
                    {"word": "miles", "startSec": 1.40, "endSec": 1.75, "probability": 0.99},
                ],
            ),
            (
                "Priced at two hundred and ninety thousand dollars",
                [
                    {"word": "Priced", "startSec": 0.1, "endSec": 0.4, "probability": 0.99},
                    {"word": "at", "startSec": 0.42, "endSec": 0.55, "probability": 0.99},
                    {"word": "$290", "startSec": 0.60, "endSec": 1.10, "probability": 0.99},
                    {"word": ",000", "startSec": 1.12, "endSec": 1.50, "probability": 0.99},
                ],
            ),
            (
                "Multiply that by one point five five kilowatt hours per unit",
                [
                    {"word": "Multiply", "startSec": 0.1, "endSec": 0.45, "probability": 0.99},
                    {"word": "that", "startSec": 0.48, "endSec": 0.65, "probability": 0.99},
                    {"word": "by", "startSec": 0.68, "endSec": 0.80, "probability": 0.99},
                    {"word": "1", "startSec": 0.85, "endSec": 1.05, "probability": 0.99},
                    {"word": ".55", "startSec": 1.25, "endSec": 1.65, "probability": 0.99},
                    {"word": "kWh", "startSec": 1.70, "endSec": 2.25, "probability": 0.99},
                    {"word": "per", "startSec": 2.30, "endSec": 2.45, "probability": 0.99},
                    {"word": "unit", "startSec": 2.50, "endSec": 2.85, "probability": 0.99},
                ],
            ),
            (
                "Built around the four six eight zero cell architecture",
                [
                    {"word": "Built", "startSec": 0.1, "endSec": 0.35, "probability": 0.99},
                    {"word": "around", "startSec": 0.38, "endSec": 0.65, "probability": 0.99},
                    {"word": "the", "startSec": 0.68, "endSec": 0.80, "probability": 0.99},
                    {"word": "4680", "startSec": 0.85, "endSec": 1.65, "probability": 0.99},
                    {"word": "cell", "startSec": 1.70, "endSec": 1.95, "probability": 0.99},
                    {"word": "architecture", "startSec": 2.00, "endSec": 2.55, "probability": 0.99},
                ],
            ),
            (
                "Supply of Tesla's fifty thousand dollar trucks",
                [
                    {"word": "Supply", "startSec": 0.1, "endSec": 0.45, "probability": 0.99},
                    {"word": "of", "startSec": 0.48, "endSec": 0.60, "probability": 0.99},
                    {"word": "Tesla's", "startSec": 0.65, "endSec": 1.05, "probability": 0.99},
                    {"word": "50", "startSec": 1.10, "endSec": 1.35, "probability": 0.99},
                    {"word": ",000", "startSec": 1.38, "endSec": 1.70, "probability": 0.99},
                    {"word": "trucks", "startSec": 1.75, "endSec": 2.15, "probability": 0.99},
                ],
            ),
        ]
        for text, mock_words in cases:
            issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
            self.assertEqual(len(issues), 0, f"Expected 0 issues for '{text}', got: {issues}")

    def test_repeated_digit_numbers_55_88_no_false_stutter(self):
        """Multi-digit numbers with repeated digits like '55' and '88' must never trigger intra-word stutter."""
        sr = 24000
        t_burst = np.arange(int(0.10 * sr)) / sr
        burst = (0.35 * np.sin(2 * np.pi * 440 * t_burst)).astype(np.float32)
        valley = np.zeros(int(0.05 * sr), dtype=np.float32)
        audio = np.concatenate([np.zeros(int(0.1 * sr), dtype=np.float32), burst, valley, burst, np.zeros(int(0.1 * sr), dtype=np.float32)])

        for num_str, phrase in [("55", "fifty five"), ("88", "eighty eight")]:
            asr_words = [{"word": num_str, "startSec": 0.08, "endSec": 0.38, "probability": 0.99}]
            stutters = audio_quality.detect_acoustic_stutter(audio, sr, text=phrase, asr_words=asr_words, language="en")
            self.assertEqual(len(stutters), 0, f"Expected 0 stutter issues for '{num_str}', got: {stutters}")

    def test_wrong_cardinal_number_8200_vs_8300_flagged(self):
        """Wrong cardinal numbers (e.g. 8,300 spoken instead of 8,200) must flag SUSPECTED_MISPRONUNCIATION."""
        text = "The total weight is eight thousand two hundred pounds"
        mock_words = [
            {"word": "The", "startSec": 0.1, "endSec": 0.25, "probability": 0.99},
            {"word": "total", "startSec": 0.28, "endSec": 0.55, "probability": 0.99},
            {"word": "weight", "startSec": 0.58, "endSec": 0.85, "probability": 0.99},
            {"word": "is", "startSec": 0.88, "endSec": 1.00, "probability": 0.99},
            {"word": "8", "startSec": 1.05, "endSec": 1.30, "probability": 0.99},
            {"word": ",300", "startSec": 1.32, "endSec": 1.75, "probability": 0.99},
            {"word": "pounds", "startSec": 1.80, "endSec": 2.20, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        self.assertEqual(len(issues), 1, f"Expected 1 issue for 8200 vs 8300, got: {issues}")
        self.assertEqual(issues[0]["code"], "SUSPECTED_MISPRONUNCIATION")
        self.assertIn("8200", issues[0]["words"])
        self.assertIn("8300", issues[0]["words"])
        self.assertTrue(issues[0].get("sourceExcerpt"))
        self.assertTrue(issues[0].get("asrRawExcerpt"))
        self.assertTrue(issues[0].get("asrNormalizedExcerpt"))
        self.assertEqual(issues[0].get("tokenSource"), "primary_asr")

    def test_currency_dollars_and_cents_chunk37_no_false_missing_cents(self):
        """Regression test for Chunk 37: spoken 'five thousand nine hundred and twenty two dollars and fifty cents'
        and 'eight hundred and sixty two dollars and fifty cents' transcribed by Whisper as BPE tokens
        ['$5', ',922', '.50'] and ['$862', '.50.'] must not flag 'cents' as MISSING_WORD."""
        text = (
            "Through their Peak-Time Payback program, eligible homeowners can receive an initial upfront "
            "incentive of up to five thousand nine hundred and twenty two dollars and fifty cents just for "
            "installing a Powerwall Three and enrolling. On top of that, the program offers annual bill "
            "credits of up to eight hundred and sixty two dollars and fifty cents."
        )
        raw_tokens = [
            "Through", "their", "Peak", "-Time", "Payback", "program,", "eligible", "homeowners",
            "can", "receive", "an", "initial", "upfront", "incentive", "of", "up", "to",
            "$5", ",922", ".50", "just", "for", "installing", "a", "Powerwall", "3", "and",
            "enrolling.", "On", "top", "of", "that,", "the", "program", "offers", "annual",
            "bill", "credits", "of", "up", "to", "$862", ".50.",
        ]
        mock_words = [
            {
                "word": tok,
                "startSec": round(0.1 + idx * 0.35, 3),
                "endSec": round(0.1 + idx * 0.35 + 0.30, 3),
                "probability": 0.99,
            }
            for idx, tok in enumerate(raw_tokens)
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        self.assertEqual(len(issues), 0, f"Expected 0 issues for Chunk 37 dollars and cents, got: {issues}")

    def test_acronym_missing_letters_gvec_spoken_as_gv_flagged(self):
        """Regression test for Chunk 37 (27.3s): when 'GVEC' in script is only spoken as 'GV' (missing 'EC')
        while 'five thousand nine hundred and twenty two dollars and fifty cents' is spoken in full,
        QC must flag 'GVEC' / 'EC' as MISSING_WORD and must NOT falsely flag 'cents'."""
        text = (
            "Take a look at the GVEC cooperative in Texas as a prime example. "
            "Through their Peak-Time Payback program, eligible homeowners can receive an initial upfront "
            "incentive of up to five thousand nine hundred and twenty two dollars and fifty cents just for "
            "installing a Powerwall Three and enrolling. On top of that, the program offers annual bill "
            "credits of up to eight hundred and sixty two dollars and fifty cents."
        )
        raw_tokens = [
            "take", "a", "look", "at", "the", "GV", "Cooperative", "in", "Texas", "as", "a", "prime", "example.",
            "Through", "their", "Peak", "Time", "Payback", "program,", "eligible", "homeowners",
            "can", "receive", "an", "initial", "upfront", "incentive", "of", "up", "to",
            "$5", ",922", ".50", "just", "for", "installing", "a", "Powerwall", "3", "and",
            "enrolling.", "On", "top", "of", "that,", "the", "program", "offers", "annual",
            "bill", "credits", "of", "up", "to", "$862", ".50.",
        ]
        mock_words = [
            {
                "word": tok,
                "startSec": round(0.1 + idx * 0.35, 3),
                "endSec": round(0.1 + idx * 0.35 + 0.30, 3),
                "probability": 0.98,
            }
            for idx, tok in enumerate(raw_tokens)
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        self.assertEqual(len(issues), 1, f"Expected 1 issue for GVEC -> GV, got: {issues}")
        self.assertEqual(issues[0]["code"], "MISSING_WORD")
        self.assertIn("GVEC", issues[0]["words"])
        self.assertIn("EC", issues[0]["words"])
        self.assertNotIn("cents", issues[0]["words"])

    def test_whisper_hallucinated_comma_does_not_exempt_abnormal_pause(self):
        """Tầng 2 - Yêu cầu A: Punctuation generated by Whisper (e.g. 'diesel,') that does NOT exist
        in source text must never be used to exempt an abnormal pause, even if mapping is uncertain."""
        text = "The system relies on clean battery storage across the grid"
        # Whisper mistranscribes 'clean' slightly or leaves a unmapped token and adds a comma on 'battery,'
        mock_words = [
            {"word": "The", "startSec": 0.10, "endSec": 0.25, "probability": 0.98},
            {"word": "system", "startSec": 0.28, "endSec": 0.65, "probability": 0.98},
            {"word": "relies", "startSec": 0.68, "endSec": 1.05, "probability": 0.98},
            {"word": "on", "startSec": 1.08, "endSec": 1.22, "probability": 0.98},
            {"word": "cleen", "startSec": 1.25, "endSec": 1.55, "probability": 0.95},
            {"word": "battery,", "startSec": 1.58, "endSec": 2.00, "probability": 0.95},
            # 0.52s pause after 'battery,' where Whisper added a comma not in source text
            {"word": "storage", "startSec": 2.52, "endSec": 2.95, "probability": 0.98},
            {"word": "across", "startSec": 2.98, "endSec": 3.30, "probability": 0.98},
            {"word": "the", "startSec": 3.32, "endSec": 3.45, "probability": 0.98},
            {"word": "grid", "startSec": 3.48, "endSec": 3.85, "probability": 0.98},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        pause_issues = [i for i in issues if i["code"] == "ABNORMAL_PAUSE"]
        self.assertEqual(len(pause_issues), 1, f"Expected 1 ABNORMAL_PAUSE, got: {issues}")
        self.assertIn("battery", pause_issues[0]["words"])
        self.assertIn("storage", pause_issues[0]["words"])

    def test_protected_entity_and_sandwiched_pause_powerwall_3_are_flagged(self):
        """Tầng 2 - Yêu cầu B: Detects abnormal pause inside protected entity 'Powerwall 3'
        and sandwiched short version token 'Powerwall ... 3 ... are' with waveform silence verification."""
        text = "And systems like the Tesla Powerwall 3 are suddenly at the center of the conversation."
        sr = 16000
        # Build a 20s waveform with speech energy except for silence windows at [16.12s, 16.36s] (240ms)
        # and [16.72s, 17.08s] (360ms), matching the real defect in sample 15.
        t = np.arange(int(20.0 * sr)) / sr
        audio = (0.12 * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)
        audio[int(16.12 * sr) : int(16.36 * sr)] = 0.0
        audio[int(16.72 * sr) : int(17.08 * sr)] = 0.0

        mock_words = [
            {"word": "And", "startSec": 13.72, "endSec": 13.90, "probability": 0.99},
            {"word": "systems", "startSec": 13.90, "endSec": 14.34, "probability": 0.99},
            {"word": "like", "startSec": 14.34, "endSec": 14.66, "probability": 0.99},
            {"word": "the", "startSec": 14.66, "endSec": 14.94, "probability": 0.99},
            {"word": "Tesla", "startSec": 14.94, "endSec": 15.42, "probability": 0.99},
            {"word": "Powerwall,", "startSec": 15.42, "endSec": 16.08, "probability": 0.98},
            {"word": "3,", "startSec": 16.20, "endSec": 16.52, "probability": 0.65},
            {"word": "are", "startSec": 16.80, "endSec": 17.18, "probability": 1.00},
            {"word": "suddenly", "startSec": 17.18, "endSec": 17.64, "probability": 0.99},
            {"word": "at", "startSec": 17.64, "endSec": 17.82, "probability": 0.99},
            {"word": "the", "startSec": 17.82, "endSec": 17.92, "probability": 0.99},
            {"word": "center", "startSec": 17.92, "endSec": 18.30, "probability": 0.99},
            {"word": "of", "startSec": 18.30, "endSec": 18.44, "probability": 0.99},
            {"word": "the", "startSec": 18.44, "endSec": 18.54, "probability": 0.99},
            {"word": "conversation.", "startSec": 18.54, "endSec": 19.30, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(
            text,
            mock_words,
            language="en",
            audio_duration_sec=20.0,
            audio_data=audio,
            sample_rate=sr,
        )
        pause_issues = [i for i in issues if i["code"] == "ABNORMAL_PAUSE"]
        self.assertEqual(len(pause_issues), 1, f"Expected 1 sandwiched ABNORMAL_PAUSE issue, got: {issues}")
        iss = pause_issues[0]
        self.assertEqual(iss["words"], ["powerwall", "3", "are"])
        self.assertIn("protected_entity", iss.get("pauseContext", ""))

    def test_fluent_powerwall_3_does_not_flag_false_positive(self):
        """Fluent reading of 'Tesla Powerwall 3 are' with normal coarticulation must not trigger ABNORMAL_PAUSE."""
        text = "And systems like the Tesla Powerwall 3 are suddenly at the center of the conversation."
        mock_words = [
            {"word": "And", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "systems", "startSec": 0.26, "endSec": 0.65, "probability": 0.99},
            {"word": "like", "startSec": 0.66, "endSec": 0.90, "probability": 0.99},
            {"word": "the", "startSec": 0.91, "endSec": 1.05, "probability": 0.99},
            {"word": "Tesla", "startSec": 1.06, "endSec": 1.45, "probability": 0.99},
            {"word": "Powerwall", "startSec": 1.46, "endSec": 2.00, "probability": 0.99},
            {"word": "3", "startSec": 2.04, "endSec": 2.35, "probability": 0.99},
            {"word": "are", "startSec": 2.38, "endSec": 2.55, "probability": 0.99},
            {"word": "suddenly", "startSec": 2.58, "endSec": 3.00, "probability": 0.99},
            {"word": "at", "startSec": 3.02, "endSec": 3.15, "probability": 0.99},
            {"word": "the", "startSec": 3.16, "endSec": 3.28, "probability": 0.99},
            {"word": "center", "startSec": 3.30, "endSec": 3.65, "probability": 0.99},
            {"word": "of", "startSec": 3.66, "endSec": 3.78, "probability": 0.99},
            {"word": "the", "startSec": 3.79, "endSec": 3.90, "probability": 0.99},
            {"word": "conversation.", "startSec": 3.92, "endSec": 4.55, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        self.assertEqual(len(issues), 0, f"Expected 0 issues for fluent Powerwall 3, got: {issues}")

    def test_acronym_gvec_spelled_all_four_letters_passes(self):
        """GVEC spoken as G-V-E-C in order passes with 0 issues."""
        text = "Take a look at the GVEC cooperative in Texas."
        mock_words = [
            {"word": "Take", "startSec": 0.10, "endSec": 0.30, "probability": 0.99},
            {"word": "a", "startSec": 0.32, "endSec": 0.40, "probability": 0.99},
            {"word": "look", "startSec": 0.42, "endSec": 0.65, "probability": 0.99},
            {"word": "at", "startSec": 0.68, "endSec": 0.80, "probability": 0.99},
            {"word": "the", "startSec": 0.82, "endSec": 0.95, "probability": 0.99},
            {"word": "G", "startSec": 1.00, "endSec": 1.22, "probability": 0.95},
            {"word": "V", "startSec": 1.25, "endSec": 1.48, "probability": 0.95},
            {"word": "E", "startSec": 1.50, "endSec": 1.72, "probability": 0.95},
            {"word": "C", "startSec": 1.75, "endSec": 2.02, "probability": 0.96},
            {"word": "cooperative", "startSec": 2.08, "endSec": 2.65, "probability": 0.99},
            {"word": "in", "startSec": 2.68, "endSec": 2.82, "probability": 0.99},
            {"word": "Texas.", "startSec": 2.85, "endSec": 3.30, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        self.assertEqual(len(issues), 0, f"Expected 0 issues when GVEC is spelled G V E C, got: {issues}")

    def test_acronym_gvec_blended_syllable_gvec_ek_or_gvac_key_flagged(self):
        """GVEC spoken as partial syllable blend ('G V ek' or 'GVAC Key') must flag SUSPECTED_MISPRONUNCIATION."""
        text = "Take a look at the GVEC cooperative in Texas."
        for bad_tokens in (
            [
                {"word": "G", "startSec": 1.00, "endSec": 1.22, "probability": 0.92},
                {"word": "V", "startSec": 1.25, "endSec": 1.45, "probability": 0.92},
                {"word": "ek", "startSec": 1.48, "endSec": 1.75, "probability": 0.88},
            ],
            [
                {"word": "GVAC", "startSec": 0.88, "endSec": 1.56, "probability": 0.65},
                {"word": "Key", "startSec": 1.56, "endSec": 1.74, "probability": 0.59},
            ],
        ):
            mock_words = [
                {"word": "Take", "startSec": 0.10, "endSec": 0.30, "probability": 0.99},
                {"word": "a", "startSec": 0.32, "endSec": 0.40, "probability": 0.99},
                {"word": "look", "startSec": 0.42, "endSec": 0.60, "probability": 0.99},
                {"word": "at", "startSec": 0.62, "endSec": 0.72, "probability": 0.99},
                {"word": "the", "startSec": 0.74, "endSec": 0.85, "probability": 0.99},
                *bad_tokens,
                {"word": "cooperative", "startSec": 1.80, "endSec": 2.40, "probability": 0.99},
                {"word": "in", "startSec": 2.45, "endSec": 2.60, "probability": 0.99},
                {"word": "Texas.", "startSec": 2.65, "endSec": 3.10, "probability": 0.99},
            ]
            issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
            self.assertEqual(len(issues), 1, f"Expected 1 issue for {bad_tokens}, got: {issues}")
            self.assertEqual(issues[0]["code"], "SUSPECTED_MISPRONUNCIATION")
            self.assertIn("GVEC", issues[0]["words"])

    def test_acronym_vpp_missing_or_extra_repeated_letter_flagged(self):
        """VPP spoken as 'V P' (missing second P) or 'V P P P' (extra P) must be flagged."""
        text = "Enrolling in a VPP helps stabilize the grid."
        # 1. Missing repeated letter: V P
        words_missing = [
            {"word": "Enrolling", "startSec": 0.10, "endSec": 0.55, "probability": 0.99},
            {"word": "in", "startSec": 0.58, "endSec": 0.70, "probability": 0.99},
            {"word": "a", "startSec": 0.72, "endSec": 0.82, "probability": 0.99},
            {"word": "V", "startSec": 0.85, "endSec": 1.05, "probability": 0.95},
            {"word": "P", "startSec": 1.08, "endSec": 1.28, "probability": 0.95},
            {"word": "helps", "startSec": 1.35, "endSec": 1.70, "probability": 0.99},
            {"word": "stabilize", "startSec": 1.75, "endSec": 2.30, "probability": 0.99},
            {"word": "the", "startSec": 2.35, "endSec": 2.48, "probability": 0.99},
            {"word": "grid.", "startSec": 2.50, "endSec": 2.90, "probability": 0.99},
        ]
        issues_missing = audio_quality.analyze_word_alignment_issues(text, words_missing, language="en")
        self.assertEqual(len(issues_missing), 1, f"Expected 1 issue for VPP -> V P, got: {issues_missing}")
        self.assertEqual(issues_missing[0]["code"], "MISSING_WORD")
        self.assertIn("VPP", issues_missing[0]["words"])

        # 2. Extra repeated letter: V P P P
        words_extra = [
            {"word": "Enrolling", "startSec": 0.10, "endSec": 0.55, "probability": 0.99},
            {"word": "in", "startSec": 0.58, "endSec": 0.70, "probability": 0.99},
            {"word": "a", "startSec": 0.72, "endSec": 0.82, "probability": 0.99},
            {"word": "V", "startSec": 0.85, "endSec": 1.05, "probability": 0.95},
            {"word": "P", "startSec": 1.08, "endSec": 1.28, "probability": 0.95},
            {"word": "P", "startSec": 1.30, "endSec": 1.50, "probability": 0.95},
            {"word": "P", "startSec": 1.52, "endSec": 1.72, "probability": 0.95},
            {"word": "helps", "startSec": 1.78, "endSec": 2.10, "probability": 0.99},
            {"word": "stabilize", "startSec": 2.15, "endSec": 2.70, "probability": 0.99},
            {"word": "the", "startSec": 2.75, "endSec": 2.88, "probability": 0.99},
            {"word": "grid.", "startSec": 2.90, "endSec": 3.30, "probability": 0.99},
        ]
        issues_extra = audio_quality.analyze_word_alignment_issues(text, words_extra, language="en")
        self.assertEqual(len(issues_extra), 1, f"Expected 1 issue for VPP -> V P P P, got: {issues_extra}")
        self.assertIn(issues_extra[0]["code"], ("REPEATED_WORD", "SUSPECTED_STUTTER"))
        self.assertIn("VPP", issues_extra[0]["words"])

    def test_acronym_who_spoken_as_pronoun_who_flagged(self):
        """Organization 'WHO' spoken as ordinary pronoun 'who' must flag SUSPECTED_MISPRONUNCIATION."""
        text = "The WHO issued a new global report today."
        mock_words = [
            {"word": "The", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "who", "startSec": 0.26, "endSec": 0.50, "probability": 0.96},
            {"word": "issued", "startSec": 0.55, "endSec": 0.95, "probability": 0.99},
            {"word": "a", "startSec": 0.98, "endSec": 1.08, "probability": 0.99},
            {"word": "new", "startSec": 1.10, "endSec": 1.35, "probability": 0.99},
            {"word": "global", "startSec": 1.38, "endSec": 1.78, "probability": 0.99},
            {"word": "report", "startSec": 1.80, "endSec": 2.20, "probability": 0.99},
            {"word": "today.", "startSec": 2.25, "endSec": 2.70, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        self.assertEqual(len(issues), 1, f"Expected 1 issue for WHO -> who, got: {issues}")
        self.assertEqual(issues[0]["code"], "SUSPECTED_MISPRONUNCIATION")
        self.assertIn("WHO", issues[0]["words"])

    def test_acronym_low_asr_confidence_returns_unverified(self):
        """When ASR transcribes 'GVEC' with low probability and no isolated audio slice is available,
        QC must return UNVERIFIED_ACRONYM (severity='unverified') with timeRange instead of falsely passing."""
        text = "The GVEC cooperative is in Texas."
        mock_words = [
            {"word": "The", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            # Low probability (0.55 < 0.72) and compressed duration (0.35s < 0.68s expected for 4 letters)
            {"word": "GVEC", "startSec": 0.28, "endSec": 0.63, "probability": 0.55},
            {"word": "cooperative", "startSec": 0.68, "endSec": 1.25, "probability": 0.99},
            {"word": "is", "startSec": 1.28, "endSec": 1.42, "probability": 0.99},
            {"word": "in", "startSec": 1.45, "endSec": 1.58, "probability": 0.99},
            {"word": "Texas.", "startSec": 1.60, "endSec": 2.05, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, mock_words, language="en")
        self.assertEqual(len(issues), 1, f"Expected 1 UNVERIFIED_ACRONYM issue, got: {issues}")
        self.assertEqual(issues[0]["code"], "UNVERIFIED_ACRONYM")
        self.assertEqual(issues[0]["severity"], "unverified")
        self.assertEqual(issues[0]["timeRange"], [0.28, 0.63])

    def test_alphanumeric_and_dashed_number_alignment(self):
        """Spoken alphanumeric codes ('Section twenty five D' vs 'Section 25D') and dashed laws
        ('Public Law one hundred and nineteen dash twenty one' vs 'Public Law 119-21') must pass with 0 false warnings,
        while genuine numeric mispronunciations ('20D' instead of 'twenty five D') must still warn."""
        text = (
            "Also known as Section twenty five D. "
            "Specifically Public Law one hundred and nineteen dash twenty one."
        )
        mock_words_ok = [
            {"word": "Also", "startSec": 0.10, "endSec": 0.35, "probability": 0.99},
            {"word": "known", "startSec": 0.36, "endSec": 0.60, "probability": 0.99},
            {"word": "as", "startSec": 0.61, "endSec": 0.75, "probability": 0.99},
            {"word": "Section", "startSec": 0.76, "endSec": 1.15, "probability": 0.99},
            {"word": "25D.", "startSec": 1.16, "endSec": 1.85, "probability": 0.99},
            {"word": "Specifically", "startSec": 2.00, "endSec": 2.65, "probability": 0.99},
            {"word": "Public", "startSec": 2.66, "endSec": 3.00, "probability": 0.99},
            {"word": "Law", "startSec": 3.01, "endSec": 3.25, "probability": 0.99},
            {"word": "119-21.", "startSec": 3.26, "endSec": 4.50, "probability": 0.99},
        ]
        issues_ok = audio_quality.analyze_word_alignment_issues(text, mock_words_ok, language="en")
        self.assertEqual(len(issues_ok), 0, f"Expected 0 issues for 25D and 119-21, got: {issues_ok}")

        # Now simulate TTS swallowing 'five' ('20D' instead of 'twenty five D')
        mock_words_swallowed = [
            {"word": "Also", "startSec": 0.10, "endSec": 0.35, "probability": 0.99},
            {"word": "known", "startSec": 0.36, "endSec": 0.60, "probability": 0.99},
            {"word": "as", "startSec": 0.61, "endSec": 0.75, "probability": 0.99},
            {"word": "Section", "startSec": 0.76, "endSec": 1.15, "probability": 0.99},
            {"word": "20D.", "startSec": 1.16, "endSec": 1.85, "probability": 0.99},
            {"word": "Specifically", "startSec": 2.00, "endSec": 2.65, "probability": 0.99},
            {"word": "Public", "startSec": 2.66, "endSec": 3.00, "probability": 0.99},
            {"word": "Law", "startSec": 3.01, "endSec": 3.25, "probability": 0.99},
            {"word": "119-21.", "startSec": 3.26, "endSec": 4.50, "probability": 0.99},
        ]
        issues_swallowed = audio_quality.analyze_word_alignment_issues(text, mock_words_swallowed, language="en")
        self.assertEqual(len(issues_swallowed), 1, f"Expected 1 issue for 20D vs twenty five D, got: {issues_swallowed}")
        self.assertEqual(issues_swallowed[0]["code"], "SUSPECTED_SWALLOWED")

        # Now simulate TTS misreading 'twenty five D' as '15D'
        mock_words_wrong_num = [
            {"word": "Also", "startSec": 0.10, "endSec": 0.35, "probability": 0.99},
            {"word": "known", "startSec": 0.36, "endSec": 0.60, "probability": 0.99},
            {"word": "as", "startSec": 0.61, "endSec": 0.75, "probability": 0.99},
            {"word": "Section", "startSec": 0.76, "endSec": 1.15, "probability": 0.99},
            {"word": "15D.", "startSec": 1.16, "endSec": 1.85, "probability": 0.99},
            {"word": "Specifically", "startSec": 2.00, "endSec": 2.65, "probability": 0.99},
            {"word": "Public", "startSec": 2.66, "endSec": 3.00, "probability": 0.99},
            {"word": "Law", "startSec": 3.01, "endSec": 3.25, "probability": 0.99},
            {"word": "119-21.", "startSec": 3.26, "endSec": 4.50, "probability": 0.99},
        ]
        issues_wrong = audio_quality.analyze_word_alignment_issues(text, mock_words_wrong_num, language="en")
        self.assertEqual(len(issues_wrong), 1, f"Expected 1 issue for 15D vs twenty five D, got: {issues_wrong}")
        self.assertEqual(issues_wrong[0]["code"], "SUSPECTED_MISPRONUNCIATION")

    def test_trailing_whisper_hallucination_vs_real_extra_word(self):
        """Zero-duration or silent trailing Whisper hallucinations ('Thank you.' at 30.04-30.04s) must not
        trigger EXTRA_WORD, while a genuine extra spoken word with real duration and energy must still flag EXTRA_WORD."""
        text = "Waiting and hoping for help to arrive."
        mock_words_hallucination = [
            {"word": "Waiting", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "and", "startSec": 0.46, "endSec": 0.60, "probability": 0.99},
            {"word": "hoping", "startSec": 0.61, "endSec": 0.95, "probability": 0.99},
            {"word": "for", "startSec": 0.96, "endSec": 1.15, "probability": 0.99},
            {"word": "help", "startSec": 1.16, "endSec": 1.45, "probability": 0.99},
            {"word": "to", "startSec": 1.46, "endSec": 1.60, "probability": 0.99},
            {"word": "arrive.", "startSec": 1.61, "endSec": 2.10, "probability": 0.99},
            {"word": "Thank", "startSec": 3.04, "endSec": 3.04, "probability": 0.35},
            {"word": "you.", "startSec": 3.04, "endSec": 3.04, "probability": 0.85},
        ]
        issues_halluc = audio_quality.analyze_word_alignment_issues(text, mock_words_hallucination, language="en")
        self.assertEqual(len(issues_halluc), 0, f"Expected 0 issues for trailing 0.00s 'Thank you.', got: {issues_halluc}")

        # Now simulate a real spoken extra word 'now' at the end with real duration (0.28s)
        mock_words_real_extra = [
            {"word": "Waiting", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "and", "startSec": 0.46, "endSec": 0.60, "probability": 0.99},
            {"word": "hoping", "startSec": 0.61, "endSec": 0.95, "probability": 0.99},
            {"word": "for", "startSec": 0.96, "endSec": 1.15, "probability": 0.99},
            {"word": "help", "startSec": 1.16, "endSec": 1.45, "probability": 0.99},
            {"word": "to", "startSec": 1.46, "endSec": 1.60, "probability": 0.99},
            {"word": "arrive", "startSec": 1.61, "endSec": 2.10, "probability": 0.99},
            {"word": "now.", "startSec": 2.15, "endSec": 2.43, "probability": 0.90},
        ]
        issues_real = audio_quality.analyze_word_alignment_issues(text, mock_words_real_extra, language="en")
        self.assertEqual(len(issues_real), 1, f"Expected 1 EXTRA_WORD issue for real extra word 'now', got: {issues_real}")
        self.assertEqual(issues_real[0]["code"], "EXTRA_WORD")

    def test_homophone_and_scientific_compound_alignment(self):
        """Exact homophones ('sealing' vs 'ceiling') and valid compound splits ('piezoresistive' -> 'piezo resistive')
        must pass without false warnings, while stem mispronunciation ('piezoresistive' -> 'piezo assistive')
        must emit a single SUSPECTED_MISPRONUNCIATION warning instead of two EXTRA_WORD warnings."""
        text_seal = "With water resistant sealing for Optimus."
        asr_seal = [
            {"word": "With", "startSec": 0.10, "endSec": 0.30, "probability": 0.99},
            {"word": "water", "startSec": 0.31, "endSec": 0.60, "probability": 0.99},
            {"word": "-resistant", "startSec": 0.61, "endSec": 1.10, "probability": 0.99},
            {"word": "ceiling,", "startSec": 1.11, "endSec": 1.55, "probability": 0.99},
            {"word": "for", "startSec": 1.56, "endSec": 1.70, "probability": 0.99},
            {"word": "Optimus.", "startSec": 1.71, "endSec": 2.20, "probability": 0.99},
        ]
        issues_seal = audio_quality.analyze_word_alignment_issues(text_seal, asr_seal, language="en")
        self.assertEqual(len(issues_seal), 0, f"Expected 0 issues for homophone sealing/ceiling, got: {issues_seal}")

        text_piezo = "Uses multi layer piezoresistive materials."
        asr_piezo_ok = [
            {"word": "Uses", "startSec": 0.10, "endSec": 0.40, "probability": 0.99},
            {"word": "multi", "startSec": 0.41, "endSec": 0.70, "probability": 0.99},
            {"word": "-layer", "startSec": 0.71, "endSec": 1.00, "probability": 0.99},
            {"word": "piezo", "startSec": 1.01, "endSec": 1.40, "probability": 0.99},
            {"word": "-resistive", "startSec": 1.41, "endSec": 1.95, "probability": 0.99},
            {"word": "materials.", "startSec": 1.96, "endSec": 2.50, "probability": 0.99},
        ]
        issues_piezo_ok = audio_quality.analyze_word_alignment_issues(text_piezo, asr_piezo_ok, language="en")
        self.assertEqual(len(issues_piezo_ok), 0, f"Expected 0 issues for piezo -resistive, got: {issues_piezo_ok}")

        asr_piezo_bad = [
            {"word": "Uses", "startSec": 0.10, "endSec": 0.40, "probability": 0.99},
            {"word": "multi", "startSec": 0.41, "endSec": 0.70, "probability": 0.99},
            {"word": "-layer", "startSec": 0.71, "endSec": 1.00, "probability": 0.99},
            {"word": "piezo", "startSec": 1.01, "endSec": 1.40, "probability": 0.99},
            {"word": "-assistive", "startSec": 1.41, "endSec": 1.95, "probability": 0.99},
            {"word": "materials.", "startSec": 1.96, "endSec": 2.50, "probability": 0.99},
        ]
        issues_piezo_bad = audio_quality.analyze_word_alignment_issues(text_piezo, asr_piezo_bad, language="en")
        self.assertEqual(len(issues_piezo_bad), 1, f"Expected 1 SUSPECTED_MISPRONUNCIATION issue, got: {issues_piezo_bad}")
        self.assertEqual(issues_piezo_bad[0]["code"], "SUSPECTED_MISPRONUNCIATION")

    def test_standalone_cents_and_between_hundred_thousand_alignment(self):
        """Regression test for Chunk #17 ('thirty to forty cents per mile', 'thirty five cents per mile'
        where Whisper formats as '$0.30', '$0.35') and Chunk #26 ('between seven hundred and one thousand nanometers'
        where Whisper formats as 'between 700 and 1,000 nanometers')."""
        text_17 = (
            "A total service price of thirty to forty cents per mile, "
            "and a thirty thousand dollar robotaxi operating for thirty five cents per mile."
        )
        asr_17 = [
            {"word": "A", "startSec": 0.10, "endSec": 0.20, "probability": 0.99},
            {"word": "total", "startSec": 0.21, "endSec": 0.50, "probability": 0.99},
            {"word": "service", "startSec": 0.51, "endSec": 0.85, "probability": 0.99},
            {"word": "price", "startSec": 0.86, "endSec": 1.15, "probability": 0.99},
            {"word": "of", "startSec": 1.16, "endSec": 1.30, "probability": 0.99},
            {"word": "$0", "startSec": 1.31, "endSec": 1.50, "probability": 0.99},
            {"word": ".30", "startSec": 1.51, "endSec": 1.75, "probability": 0.99},
            {"word": "to", "startSec": 1.76, "endSec": 1.90, "probability": 0.99},
            {"word": "40", "startSec": 1.91, "endSec": 2.20, "probability": 0.99},
            {"word": "cents", "startSec": 2.21, "endSec": 2.50, "probability": 0.99},
            {"word": "per", "startSec": 2.51, "endSec": 2.65, "probability": 0.99},
            {"word": "mile,", "startSec": 2.66, "endSec": 3.00, "probability": 0.99},
            {"word": "and", "startSec": 3.10, "endSec": 3.25, "probability": 0.99},
            {"word": "a", "startSec": 3.26, "endSec": 3.35, "probability": 0.99},
            {"word": "$30", "startSec": 3.36, "endSec": 3.65, "probability": 0.99},
            {"word": ",000", "startSec": 3.66, "endSec": 3.95, "probability": 0.99},
            {"word": "robotaxi", "startSec": 3.96, "endSec": 4.50, "probability": 0.99},
            {"word": "operating", "startSec": 4.51, "endSec": 4.95, "probability": 0.99},
            {"word": "for", "startSec": 4.96, "endSec": 5.10, "probability": 0.99},
            {"word": "$0", "startSec": 5.11, "endSec": 5.35, "probability": 0.99},
            {"word": ".35", "startSec": 5.36, "endSec": 5.70, "probability": 0.99},
            {"word": "per", "startSec": 5.71, "endSec": 5.85, "probability": 0.99},
            {"word": "mile.", "startSec": 5.86, "endSec": 6.20, "probability": 0.99},
        ]
        issues_17 = audio_quality.analyze_word_alignment_issues(text_17, asr_17, language="en")
        self.assertEqual(len(issues_17), 0, f"Expected 0 issues for Chunk #17 cents alignment, got: {issues_17}")

        text_26 = "Allowing the sensors to capture Near Infrared between seven hundred and one thousand nanometers."
        asr_26 = [
            {"word": "Allowing", "startSec": 0.10, "endSec": 0.50, "probability": 0.99},
            {"word": "the", "startSec": 0.51, "endSec": 0.65, "probability": 0.99},
            {"word": "sensors", "startSec": 0.66, "endSec": 1.10, "probability": 0.99},
            {"word": "to", "startSec": 1.11, "endSec": 1.25, "probability": 0.99},
            {"word": "capture", "startSec": 1.26, "endSec": 1.65, "probability": 0.99},
            {"word": "Near", "startSec": 1.66, "endSec": 1.95, "probability": 0.99},
            {"word": "Infrared", "startSec": 1.96, "endSec": 2.45, "probability": 0.99},
            {"word": "between", "startSec": 2.46, "endSec": 2.85, "probability": 0.99},
            {"word": "700", "startSec": 2.86, "endSec": 3.30, "probability": 0.99},
            {"word": "and", "startSec": 3.31, "endSec": 3.45, "probability": 0.99},
            {"word": "1", "startSec": 3.46, "endSec": 3.65, "probability": 0.99},
            {"word": ",000", "startSec": 3.66, "endSec": 3.95, "probability": 0.99},
            {"word": "nanometers.", "startSec": 3.96, "endSec": 4.60, "probability": 0.99},
        ]
        issues_26 = audio_quality.analyze_word_alignment_issues(text_26, asr_26, language="en")
        self.assertEqual(len(issues_26), 0, f"Expected 0 issues for Chunk #26 between 700 and 1,000, got: {issues_26}")

    def test_low_confidence_equal_word_slice_verification(self):
        """When Whisper's LM auto-corrects a truncated word ('Austin' spoken as 'Austs', prob=0.49),
        targeted slice re-transcription detects the truncation ('Aust...') while passing valid low-prob
        BPE case variants ('Silicon' -> 'silicon')."""
        from types import SimpleNamespace

        class MockSliceWhisper:
            def __init__(self, slice_words):
                self.slice_words = slice_words

            def transcribe(self, *args, **kwargs):
                seg = SimpleNamespace(
                    text=" ".join(w[0] for w in self.slice_words),
                    words=[SimpleNamespace(word=w[0], probability=w[1], start=0.1, end=0.4) for w in self.slice_words],
                )
                return [seg], None

        sr = 16000
        dummy_audio = (0.2 * np.sin(2 * np.pi * 440.0 * (np.arange(sr * 8) / sr))).astype(np.float32)
        text = "Cybercabs in Austin last month."
        asr_words = [
            {"word": "Cybercabs", "startSec": 0.10, "endSec": 0.80, "probability": 0.98},
            {"word": "in", "startSec": 0.85, "endSec": 1.10, "probability": 0.99},
            {"word": "Austin", "startSec": 1.12, "endSec": 1.54, "probability": 0.493},
            {"word": "last", "startSec": 1.56, "endSec": 1.90, "probability": 0.98},
            {"word": "month.", "startSec": 1.92, "endSec": 2.35, "probability": 0.99},
        ]

        # 1. Context-free slice reveals truncated 'Aust...' -> flags PARTIAL_PRONUNCIATION
        mock_trunc = MockSliceWhisper([("In", 0.58), ("Aust...", 0.58)])
        issues_trunc = audio_quality.analyze_word_alignment_issues(
            text,
            asr_words,
            language="en",
            audio_data=dummy_audio,
            sample_rate=sr,
            whisper_model=mock_trunc,
            audio_duration_sec=8.0,
        )
        self.assertEqual(len(issues_trunc), 1, f"Expected 1 issue for truncated Austin, got: {issues_trunc}")
        self.assertEqual(issues_trunc[0]["code"], "PARTIAL_PRONUNCIATION")
        self.assertEqual(issues_trunc[0]["words"], ["austin", "aust"])

        # 2. Context-free slice confirms 'Austin' -> 0 issues
        mock_ok = MockSliceWhisper([("In", 0.78), ("Austin", 0.85)])
        issues_ok = audio_quality.analyze_word_alignment_issues(
            text,
            asr_words,
            language="en",
            audio_data=dummy_audio,
            sample_rate=sr,
            whisper_model=mock_ok,
            audio_duration_sec=8.0,
        )
        self.assertEqual(len(issues_ok), 0, f"Expected 0 issues when slice confirms Austin, got: {issues_ok}")

    def test_decimal_point_with_trailing_one_second_unit(self):
        """Regression test for Chunk #39 ('the zero point eight one second rocket Roadster')
        where Whisper formats 'zero point eight one second' as ['0', '.8', 'one', '-second']."""
        text = "Type Option A if you believe the zero point eight one second rocket Roadster is an absolute masterpiece."
        asr_words = [
            {"word": "Type", "startSec": 0.00, "endSec": 0.30, "probability": 0.86},
            {"word": "option", "startSec": 0.30, "endSec": 0.76, "probability": 0.72},
            {"word": "A", "startSec": 0.76, "endSec": 1.24, "probability": 0.95},
            {"word": "if", "startSec": 1.24, "endSec": 1.72, "probability": 0.91},
            {"word": "you", "startSec": 1.72, "endSec": 1.84, "probability": 1.00},
            {"word": "believe", "startSec": 1.84, "endSec": 2.26, "probability": 0.99},
            {"word": "the", "startSec": 2.26, "endSec": 2.46, "probability": 0.99},
            {"word": "0", "startSec": 2.46, "endSec": 2.74, "probability": 0.99},
            {"word": ".8", "startSec": 2.74, "endSec": 3.28, "probability": 0.93},
            {"word": "one", "startSec": 3.28, "endSec": 3.60, "probability": 0.66},
            {"word": "-second", "startSec": 3.60, "endSec": 3.96, "probability": 0.97},
            {"word": "Rocket", "startSec": 3.96, "endSec": 4.32, "probability": 0.62},
            {"word": "Roadster", "startSec": 4.32, "endSec": 4.86, "probability": 0.99},
            {"word": "is", "startSec": 4.86, "endSec": 5.42, "probability": 0.99},
            {"word": "an", "startSec": 5.42, "endSec": 5.58, "probability": 1.00},
            {"word": "absolute", "startSec": 5.58, "endSec": 6.20, "probability": 1.00},
            {"word": "masterpiece.", "startSec": 6.20, "endSec": 6.80, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, asr_words, language="en")
        self.assertEqual(len(issues), 0, f"Expected 0 issues for 'zero point eight one second', got: {issues}")

    def test_group_a_stutter_and_intraword_breaks_v290(self):
        # 1. Suffix stutter ("generates" -> "generates rates")
        text = "The turbine generates clean power."
        asr_words = [
            {"word": "The", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "turbine", "startSec": 0.26, "endSec": 0.65, "probability": 0.99},
            {"word": "generates", "startSec": 0.66, "endSec": 1.15, "probability": 0.95},
            {"word": "rates", "startSec": 1.18, "endSec": 1.48, "probability": 0.88},
            {"word": "clean", "startSec": 1.50, "endSec": 1.80, "probability": 0.99},
            {"word": "power.", "startSec": 1.82, "endSec": 2.20, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, asr_words, language="en")
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], "SUSPECTED_STUTTER")

        # 2. Intra-word multi-burst stutter ("Tesla" spoken "Te - xì - la" with 3 voiced bursts in 0.82s)
        sr = 16000
        wave = np.zeros(sr * 2, dtype=np.float32)
        t_burst = np.arange(int(0.16 * sr)) / sr
        burst_sig = (0.35 * np.sin(2 * np.pi * 220.0 * t_burst)).astype(np.float32)
        # 3 distinct bursts inside [0.20s, 1.02s] separated by 80ms low-energy valleys
        for offset_sec in (0.22, 0.48, 0.76):
            s = int(offset_sec * sr)
            wave[s:s + len(burst_sig)] = burst_sig
        # Add slight noise in valleys so it's not pure zero silence, testing multi-burst detector
        wave[int(0.38 * sr):int(0.48 * sr)] = 0.015
        wave[int(0.64 * sr):int(0.76 * sr)] = 0.015

        intra_issues = audio_quality.detect_intra_word_pause(
            wave,
            sr,
            "Tesla builds electric cars",
            [{"word": "Tesla", "startSec": 0.20, "endSec": 1.02, "probability": 0.55}],
        )
        self.assertEqual(len(intra_issues), 1, f"Expected 1 intra-word issue for Te-xi-la, got {intra_issues}")
        self.assertIn(intra_issues[0]["code"], ("SUSPECTED_STUTTER", "SUSPICIOUS_INTRA_PAUSE"))

    def test_group_b_swallowed_short_and_function_words_v290(self):
        # Short/function words ("can", "and", "đã", "sẽ") must NOT be blindly ignored when swallowed
        text_en = "Drivers can charge quickly and safely."
        asr_en = [
            {"word": "Drivers", "startSec": 0.10, "endSec": 0.55, "probability": 0.99},
            # "can" swallowed with 0.18s gap
            {"word": "charge", "startSec": 0.73, "endSec": 1.10, "probability": 0.99},
            {"word": "quickly", "startSec": 1.12, "endSec": 1.50, "probability": 0.99},
            # "and" swallowed with 0.20s gap
            {"word": "safely.", "startSec": 1.70, "endSec": 2.15, "probability": 0.99},
        ]
        issues_en = audio_quality.analyze_word_alignment_issues(text_en, asr_en, language="en")
        missing_words_en = [w for iss in issues_en if iss["code"] == "MISSING_WORD" for w in iss["words"]]
        self.assertIn("can", missing_words_en)
        self.assertIn("and", missing_words_en)

        text_vi = "Hệ thống đã hoạt động và sẽ ổn định."
        asr_vi = [
            {"word": "Hệ", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "thống", "startSec": 0.26, "endSec": 0.50, "probability": 0.99},
            # "đã" swallowed
            {"word": "hoạt", "startSec": 0.68, "endSec": 0.90, "probability": 0.99},
            {"word": "động", "startSec": 0.91, "endSec": 1.15, "probability": 0.99},
            {"word": "và", "startSec": 1.16, "endSec": 1.30, "probability": 0.99},
            # "sẽ" swallowed
            {"word": "ổn", "startSec": 1.48, "endSec": 1.70, "probability": 0.99},
            {"word": "định.", "startSec": 1.71, "endSec": 2.00, "probability": 0.99},
        ]
        issues_vi = audio_quality.analyze_word_alignment_issues(text_vi, asr_vi, language="vi")
        missing_words_vi = [w for iss in issues_vi if iss["code"] == "MISSING_WORD" for w in iss["words"]]
        self.assertIn("đã", missing_words_vi)
        self.assertIn("sẽ", missing_words_vi)

    def test_group_c_extra_words_vs_hallucination_v290(self):
        # Common standalone words ("like", "share", "video", "kênh") must NOT be treated as hallucinations
        for word in ("like", "share", "video", "kênh"):
            self.assertFalse(
                audio_quality.is_whisper_hallucination(word),
                f"Standalone common word '{word}' must not be classified as Whisper hallucination",
            )
        # Multi-word boilerplate hallucinations ARE still classified as hallucinations
        self.assertTrue(audio_quality.is_whisper_hallucination("thank you for watching"))
        self.assertTrue(audio_quality.is_whisper_hallucination("hãy đăng ký kênh"))

        # Extra spoken "video" in middle of sentence is flagged as EXTRA_WORD
        text = "This system records high resolution clips."
        asr_words = [
            {"word": "This", "startSec": 0.10, "endSec": 0.30, "probability": 0.99},
            {"word": "system", "startSec": 0.31, "endSec": 0.65, "probability": 0.99},
            {"word": "records", "startSec": 0.66, "endSec": 1.05, "probability": 0.99},
            {"word": "video", "startSec": 1.06, "endSec": 1.40, "probability": 0.92},
            {"word": "high", "startSec": 1.41, "endSec": 1.65, "probability": 0.99},
            {"word": "resolution", "startSec": 1.66, "endSec": 2.15, "probability": 0.99},
            {"word": "clips.", "startSec": 2.16, "endSec": 2.55, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, asr_words, language="en")
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], "EXTRA_WORD")
        self.assertIn("video", issues[0]["words"])

    def test_group_d_mispronunciation_and_tone_strictness_v290(self):
        # Distinct words with edit distance 1 must NOT be equivalent
        self.assertFalse(audio_quality.are_words_equivalent("ship", "shop"))
        self.assertFalse(audio_quality.are_words_equivalent("could", "cold"))
        self.assertFalse(audio_quality.are_words_equivalent("bàn", "bán"))
        self.assertFalse(audio_quality.are_words_equivalent("mẹ", "mẻ"))

        # Legitimate spelling variants and i/y homophones remain equivalent
        self.assertTrue(audio_quality.are_words_equivalent("color", "colour"))
        self.assertTrue(audio_quality.are_words_equivalent("center", "centre"))
        self.assertTrue(audio_quality.are_words_equivalent("kĩ", "kỹ"))

        # High-confidence replacement ("ship" -> "shop") emits SUSPECTED_MISPRONUNCIATION
        text = "They will ship the battery tomorrow."
        asr_high = [
            {"word": "They", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "will", "startSec": 0.26, "endSec": 0.45, "probability": 0.99},
            {"word": "shop", "startSec": 0.46, "endSec": 0.80, "probability": 0.91},
            {"word": "the", "startSec": 0.81, "endSec": 0.95, "probability": 0.99},
            {"word": "battery", "startSec": 0.96, "endSec": 1.40, "probability": 0.99},
            {"word": "tomorrow.", "startSec": 1.41, "endSec": 1.90, "probability": 0.99},
        ]
        issues_high = audio_quality.analyze_word_alignment_issues(text, asr_high, language="en")
        self.assertEqual(len(issues_high), 1)
        self.assertEqual(issues_high[0]["code"], "SUSPECTED_MISPRONUNCIATION")

        # Low-confidence replacement ("ship" -> "shop", prob=0.30) emits UNVERIFIED_WORD
        asr_low = [dict(w) for w in asr_high]
        asr_low[2]["probability"] = 0.30
        issues_low = audio_quality.analyze_word_alignment_issues(text, asr_low, language="en")
        self.assertEqual(len(issues_low), 1)
        self.assertEqual(issues_low[0]["code"], "UNVERIFIED_WORD")
        self.assertEqual(issues_low[0]["severity"], "unverified")

    def test_group_e_abnormal_pause_conjunctions_and_soft_newlines_v290(self):
        # 1. Pause AFTER a conjunction ("and [0.55s] the") is unnatural and must be flagged
        text = "We tested the motor and the inverter today."
        asr_after_conj = [
            {"word": "We", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "tested", "startSec": 0.26, "endSec": 0.60, "probability": 0.99},
            {"word": "the", "startSec": 0.61, "endSec": 0.75, "probability": 0.99},
            {"word": "motor", "startSec": 0.76, "endSec": 1.15, "probability": 0.99},
            {"word": "and", "startSec": 1.16, "endSec": 1.35, "probability": 0.99},
            # 0.55s unnatural pause AFTER 'and'
            {"word": "the", "startSec": 1.90, "endSec": 2.05, "probability": 0.99},
            {"word": "inverter", "startSec": 2.06, "endSec": 2.50, "probability": 0.99},
            {"word": "today.", "startSec": 2.51, "endSec": 2.90, "probability": 0.99},
        ]
        issues_after = audio_quality.analyze_word_alignment_issues(text, asr_after_conj, language="en")
        self.assertEqual(len(issues_after), 1)
        self.assertEqual(issues_after[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues_after[0]["words"], ["and", "the"])

        # 2. Soft single newline mid-phrase ("diesel\nfuel") with 0.58s pause is still flagged
        text_nl = "Moving freight on diesel\nfuel across the country."
        asr_nl = [
            {"word": "Moving", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "freight", "startSec": 0.46, "endSec": 0.80, "probability": 0.99},
            {"word": "on", "startSec": 0.81, "endSec": 0.95, "probability": 0.99},
            {"word": "diesel", "startSec": 0.96, "endSec": 1.35, "probability": 0.99},
            {"word": "fuel", "startSec": 1.93, "endSec": 2.30, "probability": 0.99},
            {"word": "across", "startSec": 2.31, "endSec": 2.65, "probability": 0.99},
            {"word": "the", "startSec": 2.66, "endSec": 2.80, "probability": 0.99},
            {"word": "country.", "startSec": 2.81, "endSec": 3.25, "probability": 0.99},
        ]
        issues_nl = audio_quality.analyze_word_alignment_issues(text_nl, asr_nl, language="en")
        self.assertEqual(len(issues_nl), 1)
        self.assertEqual(issues_nl[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues_nl[0]["words"], ["diesel", "fuel"])

    def test_section_3_bounded_slice_budget_v290(self):
        from types import SimpleNamespace

        call_count = 0

        class CountingWhisper:
            def transcribe(self, *args, **kwargs):
                nonlocal call_count
                call_count += 1
                seg = SimpleNamespace(
                    text="word",
                    words=[SimpleNamespace(word="word", probability=0.90, start=0.1, end=0.3)],
                )
                return [seg], None

        sr = 16000
        dummy_audio = (0.2 * np.sin(2 * np.pi * 440.0 * (np.arange(sr * 10) / sr))).astype(np.float32)
        text = "Alpha Beta Gamma Delta Epsilon Zeta Eta."
        # 6 low-confidence equal words -> slice re-transcription must be capped at MAX_SECONDARY_SLICE_CHECKS (3)
        words = ["Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta", "Eta."]
        asr_words = [
            {"word": w, "startSec": i * 0.6 + 0.1, "endSec": (i + 1) * 0.6, "probability": 0.40}
            for i, w in enumerate(words)
        ]
        audio_quality.analyze_word_alignment_issues(
            text,
            asr_words,
            language="en",
            audio_data=dummy_audio,
            sample_rate=sr,
            whisper_model=CountingWhisper(),
            audio_duration_sec=10.0,
        )
        self.assertLessEqual(call_count, audio_quality.MAX_SECONDARY_SLICE_CHECKS)
        self.assertEqual(call_count, 3)

    def test_v300_acoustic_boundary_valley_attribution_when_asr_gap_zero(self):
        # Whisper DTW absorbs a 0.45s inter-word silence between 'down' and 'to' into 'while'/'to'
        # so asr_gap == 0.00s, yet actual waveform has a 0.45s silent valley.
        sr = 16000
        wave = np.zeros(sr * 4, dtype=np.float32)
        t_frame = np.arange(sr * 4) / sr
        carrier = (0.25 * np.sin(2 * np.pi * 210.0 * t_frame)).astype(np.float32)
        # Active speech regions:
        # 'bringing' [0.20, 0.55], 'weight' [0.58, 0.88], 'down' [0.90, 1.25],
        # [0.45s SILENCE in 1.25..1.70], 'to' [1.70, 1.92], 'below' [1.95, 2.30]
        for s_sec, e_sec in ((0.20, 0.55), (0.58, 0.88), (0.90, 1.25), (1.70, 1.92), (1.95, 2.30)):
            wave[int(s_sec * sr):int(e_sec * sr)] = carrier[int(s_sec * sr):int(e_sec * sr)]

        text = "bringing weight down to below"
        # Whisper sets endSec of 'down' == startSec of 'to' == 1.25 (or stretches 'down' to 1.68)
        asr_words = [
            {"word": "bringing", "startSec": 0.20, "endSec": 0.56, "probability": 0.99},
            {"word": "weight", "startSec": 0.56, "endSec": 0.89, "probability": 0.99},
            {"word": "down", "startSec": 0.90, "endSec": 1.26, "probability": 0.99},
            {"word": "to", "startSec": 1.26, "endSec": 1.92, "probability": 0.99},
            {"word": "below", "startSec": 1.93, "endSec": 2.30, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(
            text, asr_words, language="en", audio_data=wave, sample_rate=sr, audio_duration_sec=3.0
        )
        pause_issues = [i for i in issues if i["code"] == "ABNORMAL_PAUSE"]
        self.assertEqual(len(pause_issues), 1, f"Expected 1 ABNORMAL_PAUSE for down->to, got {issues}")
        self.assertEqual(pause_issues[0]["words"], ["down", "to"])
        self.assertEqual(pause_issues[0]["pauseContext"], "tight_preposition")

        # Must NOT misclassify the inter-word silence as an intra-word break
        intra = audio_quality.detect_intra_word_pause(wave, sr, text, asr_words)
        self.assertEqual(len(intra), 0, f"Expected 0 false intra-word pauses, got {intra}")

    def test_v300_choppy_phrase_clustering_and_cohesion_tiers(self):
        # 1. Multi-pause staccato sequence ("consolidate [0.43s] between [0.31s] 200 and [0.40s] 300")
        # clusters into a single choppy_phrase ABNORMAL_PAUSE warning.
        text = "designed to consolidate between 200 and 300 stamped parts."
        asr_choppy = [
            {"word": "designed", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "to", "startSec": 0.46, "endSec": 0.60, "probability": 0.99},
            {"word": "consolidate", "startSec": 0.62, "endSec": 1.15, "probability": 0.99},
            {"word": "between", "startSec": 1.58, "endSec": 1.95, "probability": 0.99},
            {"word": "200", "startSec": 2.26, "endSec": 2.65, "probability": 0.99},
            {"word": "and", "startSec": 3.05, "endSec": 3.25, "probability": 0.99},
            {"word": "300", "startSec": 3.27, "endSec": 3.65, "probability": 0.99},
            {"word": "stamped", "startSec": 3.90, "endSec": 4.25, "probability": 0.99},
            {"word": "parts.", "startSec": 4.27, "endSec": 4.65, "probability": 0.99},
        ]
        issues_choppy = audio_quality.analyze_word_alignment_issues(text, asr_choppy, language="en")
        self.assertEqual(len(issues_choppy), 1, f"Expected 1 clustered choppy_phrase issue, got {issues_choppy}")
        self.assertEqual(issues_choppy[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues_choppy[0]["pauseContext"], "choppy_phrase")
        self.assertIn("consolidate between 200 and 300 stamped", issues_choppy[0]["message"])

        # 2. Natural subject-predicate pause ("named Henry Kaiser [0.38s] tore up") must pass with 0 warnings
        text_kaiser = "Then an industrialist named Henry Kaiser tore up the sequential playbook."
        asr_kaiser = [
            {"word": "Then", "startSec": 0.10, "endSec": 0.35, "probability": 0.99},
            {"word": "an", "startSec": 0.36, "endSec": 0.50, "probability": 0.99},
            {"word": "industrialist", "startSec": 0.52, "endSec": 1.25, "probability": 0.99},
            {"word": "named", "startSec": 1.27, "endSec": 1.55, "probability": 0.99},
            {"word": "Henry", "startSec": 1.57, "endSec": 1.92, "probability": 0.99},
            {"word": "Kaiser", "startSec": 1.94, "endSec": 2.35, "probability": 0.99},
            # 0.38s natural subject-predicate prosodic boundary
            {"word": "tore", "startSec": 2.73, "endSec": 3.00, "probability": 0.99},
            {"word": "up", "startSec": 3.02, "endSec": 3.18, "probability": 0.99},
            {"word": "the", "startSec": 3.20, "endSec": 3.32, "probability": 0.99},
            {"word": "sequential", "startSec": 3.34, "endSec": 3.85, "probability": 0.99},
            {"word": "playbook.", "startSec": 3.87, "endSec": 4.35, "probability": 0.99},
        ]
        issues_kaiser = audio_quality.analyze_word_alignment_issues(text_kaiser, asr_kaiser, language="en")
        self.assertEqual(len(issues_kaiser), 0, f"Expected 0 issues for natural Kaiser->tore pause, got {issues_kaiser}")

    def test_v300_consonant_cluster_words_no_false_stutter(self):
        # Words with internal stop closures / plural fricatives ('platforms', 'cycles', 'spend', 'Xpeng', 'blocks', 'pounds')
        # have brief 30-45ms consonant dips or high-ZCR fricative bursts; they must NOT trigger SUSPECTED_STUTTER.
        sr = 16000
        wave = np.zeros(sr * 2, dtype=np.float32)
        t = np.arange(sr * 2) / sr
        vowel = (0.30 * np.sin(2 * np.pi * 190.0 * t)).astype(np.float32)
        rng = np.random.default_rng(42)
        fric = (0.12 * rng.standard_normal(sr * 2)).astype(np.float32)

        # Construct 'platforms' in [0.20, 0.92]:
        # 'plat' vowel [0.22, 0.36], 35ms /t/ closure [0.36, 0.395], 'form' vowel [0.395, 0.56],
        # high-ZCR /s/ fricative [0.56, 0.68], plus trailing silence [0.68, 0.92]
        wave[int(0.22 * sr):int(0.36 * sr)] = vowel[int(0.22 * sr):int(0.36 * sr)]
        wave[int(0.395 * sr):int(0.56 * sr)] = vowel[int(0.395 * sr):int(0.56 * sr)]
        wave[int(0.56 * sr):int(0.68 * sr)] = fric[int(0.56 * sr):int(0.68 * sr)]

        for w_token in ("platforms", "cycles", "spend", "Xpeng", "castings", "stamped", "blocks", "pounds", "stations"):
            intra = audio_quality.detect_intra_word_pause(
                wave,
                sr,
                f"Testing {w_token} in production",
                [{"word": w_token, "startSec": 0.20, "endSec": 0.92, "probability": 0.95}],
            )
            self.assertEqual(len(intra), 0, f"Expected 0 false stutter for '{w_token}', got {intra}")

    def test_v300_compound_proper_splits_and_coarticulatory_assimilation(self):
        # 1. Compound proper-noun split: 'Gigafactory' <-> ['Geiga', 'Factory']
        text_giga = "Inside the Shanghai Gigafactory today."
        asr_giga = [
            {"word": "Inside", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "the", "startSec": 0.46, "endSec": 0.58, "probability": 0.99},
            {"word": "Shanghai", "startSec": 0.60, "endSec": 1.10, "probability": 0.99},
            {"word": "Geiga", "startSec": 1.12, "endSec": 1.45, "probability": 0.90},
            {"word": "Factory", "startSec": 1.46, "endSec": 1.90, "probability": 0.95},
            {"word": "today.", "startSec": 1.92, "endSec": 2.30, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text_giga, asr_giga, language="en"), [])

        # 2. Coarticulatory sibilant assimilation ('arm sideways' -> 'arms sideways')
        # and stop assimilation ('straighten bent' -> 'straightened bent')
        text_assim = "Swing the arm sideways to straighten bent frames."
        asr_assim = [
            {"word": "Swing", "startSec": 0.10, "endSec": 0.40, "probability": 0.99},
            {"word": "the", "startSec": 0.41, "endSec": 0.52, "probability": 0.99},
            {"word": "arms", "startSec": 0.53, "endSec": 0.82, "probability": 0.92},
            {"word": "sideways", "startSec": 0.83, "endSec": 1.30, "probability": 0.99},
            {"word": "to", "startSec": 1.31, "endSec": 1.42, "probability": 0.99},
            {"word": "straightened", "startSec": 1.43, "endSec": 1.95, "probability": 0.91},
            {"word": "bent", "startSec": 1.96, "endSec": 2.25, "probability": 0.99},
            {"word": "frames.", "startSec": 2.26, "endSec": 2.65, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text_assim, asr_assim, language="en"), [])

        # 3. Unit abbreviations ('forty kilograms' <-> '40 kg') and Roman numerals ('World War Two' <-> 'World War II')
        text_units = "During World War Two, the shell weighed forty kilograms."
        asr_units = [
            {"word": "During", "startSec": 0.10, "endSec": 0.40, "probability": 0.99},
            {"word": "World", "startSec": 0.41, "endSec": 0.70, "probability": 0.99},
            {"word": "War", "startSec": 0.71, "endSec": 0.95, "probability": 0.99},
            {"word": "II,", "startSec": 0.96, "endSec": 1.30, "probability": 0.99},
            {"word": "the", "startSec": 1.50, "endSec": 1.62, "probability": 0.99},
            {"word": "shell", "startSec": 1.63, "endSec": 1.95, "probability": 0.99},
            {"word": "weighed", "startSec": 1.96, "endSec": 2.30, "probability": 0.99},
            {"word": "40", "startSec": 2.31, "endSec": 2.65, "probability": 0.99},
            {"word": "kg.", "startSec": 2.66, "endSec": 3.10, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text_units, asr_units, language="en"), [])


    def test_v310_sandwiched_token_does_not_flag_constituent_initial_preposition_or_conjunction(self):
        # 1. 'costs [0.38s] by [0.22s] 50%' (Chunk 38): 'by' introduces PP '[by 50%]' after NP object 'costs' -> PASS
        text_38 = "slash vehicle manufacturing costs by fifty percent"
        asr_38 = [
            {"word": "slash", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "vehicle", "startSec": 0.46, "endSec": 0.90, "probability": 0.99},
            {"word": "manufacturing", "startSec": 0.91, "endSec": 1.60, "probability": 0.99},
            {"word": "costs", "startSec": 1.61, "endSec": 2.00, "probability": 0.99},
            {"word": "by", "startSec": 2.38, "endSec": 2.55, "probability": 0.99},
            {"word": "50%", "startSec": 2.77, "endSec": 3.30, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text_38, asr_38, language="en"), [])

        # 2. 'oven [0.42s] for [0.19s] hours' (Chunk 17): 'for' introduces PP '[for hours]' -> PASS
        text_17 = "bake it inside a heat treatment oven for hours"
        asr_17 = [
            {"word": "bake", "startSec": 0.10, "endSec": 0.35, "probability": 0.99},
            {"word": "it", "startSec": 0.36, "endSec": 0.48, "probability": 0.99},
            {"word": "inside", "startSec": 0.49, "endSec": 0.85, "probability": 0.99},
            {"word": "a", "startSec": 0.86, "endSec": 0.95, "probability": 0.99},
            {"word": "heat", "startSec": 0.96, "endSec": 1.25, "probability": 0.99},
            {"word": "treatment", "startSec": 1.26, "endSec": 1.70, "probability": 0.99},
            {"word": "oven", "startSec": 1.71, "endSec": 2.10, "probability": 0.99},
            {"word": "for", "startSec": 2.52, "endSec": 2.68, "probability": 0.99},
            {"word": "hours", "startSec": 2.87, "endSec": 3.35, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text_17, asr_17, language="en"), [])

        # 3. Genuine sandwiched number token inside tight NP ('this [0.26s] 50 [0.19s] ,000') -> WARNING
        text_24 = "this fifty thousand ton system"
        asr_24 = [
            {"word": "this", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "50", "startSec": 0.51, "endSec": 0.72, "probability": 0.99},
            {"word": ",000", "startSec": 0.91, "endSec": 1.15, "probability": 0.99},
            {"word": "-ton", "startSec": 1.16, "endSec": 1.32, "probability": 0.99},
            {"word": "system", "startSec": 1.33, "endSec": 1.60, "probability": 0.99},
        ]
        issues_24 = audio_quality.analyze_word_alignment_issues(text_24, asr_24, language="en")
        self.assertEqual(len(issues_24), 1)
        self.assertEqual(issues_24[0]["pauseContext"], "sandwiched_token")

    def test_v310_choppy_phrase_does_not_chain_across_prosodic_boundaries_or_sum_threshold(self):
        # 1. 'hailing [0.22s] costs [0.44s] down to' (Chunk 38) -> PASS
        text_38b = "pushing autonomous ride hailing costs down to twenty cents"
        asr_38b = [
            {"word": "pushing", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "autonomous", "startSec": 0.46, "endSec": 1.10, "probability": 0.99},
            {"word": "ride", "startSec": 1.11, "endSec": 1.40, "probability": 0.99},
            {"word": "-hailing", "startSec": 1.41, "endSec": 1.80, "probability": 0.99},
            {"word": "costs", "startSec": 2.02, "endSec": 2.40, "probability": 0.99},
            {"word": "down", "startSec": 2.84, "endSec": 3.10, "probability": 0.99},
            {"word": "to", "startSec": 3.12, "endSec": 3.25, "probability": 0.99},
            {"word": "20", "startSec": 3.26, "endSec": 3.60, "probability": 0.99},
            {"word": "cents", "startSec": 3.61, "endSec": 4.00, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text_38b, asr_38b, language="en"), [])

        # 2. 'crack [0.43s] meant [0.30s] throwing' and 'study [0.48s] testing Tesla's [0.30s] mega-castings [0.29s] against' (Chunk 40) -> PASS
        text_40 = "a single crack meant throwing away the car in a study testing Tesla's mega castings against frames"
        asr_40 = [
            {"word": "a", "startSec": 0.10, "endSec": 0.20, "probability": 0.99},
            {"word": "single", "startSec": 0.21, "endSec": 0.55, "probability": 0.99},
            {"word": "crack", "startSec": 0.56, "endSec": 0.95, "probability": 0.99},
            {"word": "meant", "startSec": 1.38, "endSec": 1.65, "probability": 0.99},
            {"word": "throwing", "startSec": 1.95, "endSec": 2.35, "probability": 0.99},
            {"word": "away", "startSec": 2.36, "endSec": 2.65, "probability": 0.99},
            {"word": "the", "startSec": 2.66, "endSec": 2.78, "probability": 0.99},
            {"word": "car", "startSec": 2.79, "endSec": 3.10, "probability": 0.99},
            {"word": "in", "startSec": 3.12, "endSec": 3.25, "probability": 0.99},
            {"word": "a", "startSec": 3.26, "endSec": 3.35, "probability": 0.99},
            {"word": "study", "startSec": 3.36, "endSec": 3.75, "probability": 0.99},
            {"word": "testing", "startSec": 4.23, "endSec": 4.65, "probability": 0.99},
            {"word": "Tesla's", "startSec": 4.66, "endSec": 5.10, "probability": 0.99},
            {"word": "mega-castings", "startSec": 5.40, "endSec": 6.15, "probability": 0.99},
            {"word": "against", "startSec": 6.44, "endSec": 6.85, "probability": 0.99},
            {"word": "frames", "startSec": 6.86, "endSec": 7.30, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text_40, asr_40, language="en"), [])

    def test_v310_bidirectional_acoustic_valley_attribution_and_intra_word_break(self):
        # Multi-word utterance where 'Tesla' [0.60 - 1.35] has a genuine 0.19s mid-word silent break [0.85 - 1.04]
        # surrounded by >= 0.20s active speech on both sides: must NOT be stolen as inter-word pause and MUST be
        # flagged as SUSPICIOUS_INTRA_PAUSE.
        sr = 16000
        wave = np.zeros(int(sr * 2.2), dtype=np.float32)
        t = np.arange(wave.size) / sr
        carrier = (0.28 * np.sin(2 * np.pi * 185.0 * t)).astype(np.float32)
        # 'Testing' [0.15 - 0.52]
        wave[int(0.15 * sr):int(0.52 * sr)] = carrier[int(0.15 * sr):int(0.52 * sr)]
        # 'Te-' [0.60 - 0.85]
        wave[int(0.60 * sr):int(0.85 * sr)] = carrier[int(0.60 * sr):int(0.85 * sr)]
        # mid-word silent break [0.85 - 1.04] (0.19s)
        # '-sla' [1.04 - 1.32]
        wave[int(1.04 * sr):int(1.32 * sr)] = carrier[int(1.04 * sr):int(1.32 * sr)]
        # 'today' [1.40 - 1.85]
        wave[int(1.40 * sr):int(1.85 * sr)] = carrier[int(1.40 * sr):int(1.85 * sr)]

        text = "Testing Tesla today"
        asr_words = [
            {"word": "Testing", "startSec": 0.15, "endSec": 0.52, "probability": 0.99},
            {"word": "Tesla", "startSec": 0.60, "endSec": 1.32, "probability": 0.95},
            {"word": "today", "startSec": 1.40, "endSec": 1.85, "probability": 0.99},
        ]
        intra_issues = audio_quality.detect_intra_word_pause(wave, sr, text, asr_words)
        self.assertEqual(len(intra_issues), 1, f"Expected 1 SUSPICIOUS_INTRA_PAUSE for mid-word break in Tesla, got {intra_issues}")
        self.assertEqual(intra_issues[0]["code"], "SUSPICIOUS_INTRA_PAUSE")
        self.assertEqual(intra_issues[0]["words"], ["tesla"])

    def test_v310_mapping_uncertain_downgrades_moderate_pause_to_unverified(self):
        # When an ASR token is unmapped (due to mispronunciation 'shift' -> 'lift') and followed by a 0.56s pause,
        # the pause is downgraded to UNVERIFIED_PAUSE (severity='unverified') rather than a second WARNING.
        text = "That single architectural shift rapidly shrinks the floor"
        asr_words = [
            {"word": "That", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "single", "startSec": 0.26, "endSec": 0.50, "probability": 0.99},
            {"word": "architectural", "startSec": 0.51, "endSec": 1.05, "probability": 0.99},
            {"word": "lift", "startSec": 1.06, "endSec": 1.40, "probability": 0.95},
            {"word": "rapidly", "startSec": 1.96, "endSec": 2.35, "probability": 0.99},
            {"word": "shrinks", "startSec": 2.36, "endSec": 2.70, "probability": 0.99},
            {"word": "the", "startSec": 2.71, "endSec": 2.82, "probability": 0.99},
            {"word": "floor", "startSec": 2.83, "endSec": 3.15, "probability": 0.99},
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, asr_words, language="en")
        warn_issues = [i for i in issues if i["severity"] == "warning"]
        unv_issues = [i for i in issues if i["severity"] == "unverified"]
        self.assertEqual(len(warn_issues), 1)
        self.assertEqual(warn_issues[0]["code"], "SUSPECTED_MISPRONUNCIATION")
        self.assertEqual(len(unv_issues), 1)
        self.assertEqual(unv_issues[0]["code"], "UNVERIFIED_PAUSE")

    def test_v310_coarticulatory_doubled_consonant_ed_before_dental_and_alphanumeric_code(self):
        # 1. 'flipped the' -> ASR 'flip the' (1-syllable doubled-consonant -ed before dental 'th') -> PASS
        text_flip = "and the findings flipped the narrative"
        asr_flip = [
            {"word": "and", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "the", "startSec": 0.26, "endSec": 0.38, "probability": 0.99},
            {"word": "findings", "startSec": 0.39, "endSec": 0.85, "probability": 0.99},
            {"word": "flip", "startSec": 0.86, "endSec": 1.20, "probability": 0.72},
            {"word": "the", "startSec": 1.21, "endSec": 1.35, "probability": 0.99},
            {"word": "narrative", "startSec": 1.36, "endSec": 1.90, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text_flip, asr_flip, language="en"), [])

        # 2. 'eighty eight S six P layout' -> ASR '88S6P layout' -> PASS
        text_code = "cells in an eighty eight S six P layout"
        asr_code = [
            {"word": "cells", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "in", "startSec": 0.46, "endSec": 0.60, "probability": 0.99},
            {"word": "an", "startSec": 0.61, "endSec": 0.75, "probability": 0.99},
            {"word": "88S6P", "startSec": 0.76, "endSec": 1.95, "probability": 0.95},
            {"word": "layout", "startSec": 1.96, "endSec": 2.40, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text_code, asr_code, language="en"), [])

    def test_v320_syntactic_boundary_classification_and_tight_cohesion(self):
        # Section 1.1 & 1.2: Tight grammatical pairs ('want to', 'you can', 'need to', 'can generate', 'from 60', 'between 200')
        # must NEVER be classified as Prosodic Phrase Boundaries (NATURAL_BOUNDARY 0.62s); they must be TIGHT_COHESION.
        tight_cases = [
            ("We want to build faster.", 1, 2, "want", "to", 0.33),
            ("So you can see the difference.", 1, 2, "you", "can", 0.33),
            ("Engineers need to test the die.", 1, 2, "need", "to", 0.33),
            ("This press can generate massive force.", 2, 3, "can", "generate", 0.33),
            ("Dropping weight from 60 kilograms.", 2, 3, "from", "60", 0.33),
            ("Consolidate between 200 and 300 parts.", 1, 2, "between", "200", 0.33),
        ]
        for sent, idx1, idx2, w1, w2, gap_sec in tight_cases:
            src_w, delims, _ = audio_quality.tokenize_text_with_spans(sent)
            src_clean = [audio_quality.clean_word(w) for w in src_w]
            self.assertFalse(
                audio_quality.is_prosodic_phrase_boundary(src_w, src_clean, idx1, idx2, w1, w2),
                f"Expected is_prosodic_phrase_boundary=False for '{w1} ... {w2}' in '{sent}'",
            )
            syn = audio_quality.evaluate_syntactic_boundary(
                src_w, src_clean, delims, idx1, idx2, w1, w2, eff_speed=1.0, default_min_pause=0.50
            )
            self.assertEqual(syn["classification"], "TIGHT_COHESION", f"Expected TIGHT_COHESION for '{w1} {w2}', got {syn}")
            self.assertLessEqual(syn["threshold_sec"], 0.28)

            # Verify that a 0.33s pause between w1 and w2 triggers ABNORMAL_PAUSE
            asr_words = []
            t_cur = 0.10
            for k, tok in enumerate(src_w):
                asr_words.append({"word": tok, "startSec": round(t_cur, 3), "endSec": round(t_cur + 0.25, 3), "probability": 0.99})
                t_cur += 0.26 + (gap_sec if k == idx1 else 0.0)
            issues = audio_quality.analyze_word_alignment_issues(sent, asr_words, language="en")
            self.assertEqual(len(issues), 1, f"Expected 1 ABNORMAL_PAUSE for '{w1} [{gap_sec}s] {w2}', got {issues}")
            self.assertEqual(issues[0]["code"], "ABNORMAL_PAUSE")

        # Verify UNCERTAIN_BOUNDARY when source mapping is None (never gets 0.62s NATURAL_BOUNDARY exemption)
        src_w, delims, _ = audio_quality.tokenize_text_with_spans("A press named Idra to build castings.")
        src_clean = [audio_quality.clean_word(w) for w in src_w]
        syn_mapped = audio_quality.evaluate_syntactic_boundary(src_w, src_clean, delims, 3, 4, "Idra", "to")
        self.assertEqual(syn_mapped["classification"], "NATURAL_BOUNDARY")
        syn_unmapped = audio_quality.evaluate_syntactic_boundary(src_w, src_clean, delims, None, None, "Idra", "to")
        self.assertEqual(syn_unmapped["classification"], "UNCERTAIN_BOUNDARY")
        self.assertLessEqual(syn_unmapped["threshold_sec"], 0.50)

    def test_v320_sandwiched_token_3word_structure_and_choppy_phrase_continuity(self):
        # Section 2.1 & 2.2:
        # 1) 'down [0.23s] to [0.22s] 20' (function word 'to' inside tight constituent on both sides) -> WARNING
        text_down = "bringing costs down to twenty dollars"
        asr_down = [
            {"word": "bringing", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "costs", "startSec": 0.46, "endSec": 0.80, "probability": 0.99},
            {"word": "down", "startSec": 0.81, "endSec": 1.10, "probability": 0.99},
            {"word": "to", "startSec": 1.33, "endSec": 1.48, "probability": 0.99},
            {"word": "20", "startSec": 1.70, "endSec": 2.00, "probability": 0.99},
            {"word": "dollars", "startSec": 2.01, "endSec": 2.45, "probability": 0.99},
        ]
        issues_down = audio_quality.analyze_word_alignment_issues(text_down, asr_down, language="en")
        self.assertEqual(len(issues_down), 1)
        self.assertEqual(issues_down[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues_down[0]["pauseContext"], "sandwiched_token")
        self.assertEqual(issues_down[0]["words"], ["down", "to", "20"])

        # 2) 'in [0.22s] the [0.22s] car' (article 'the' inside tight PP on both sides) -> WARNING
        text_car = "sitting in the car today"
        asr_car = [
            {"word": "sitting", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "in", "startSec": 0.46, "endSec": 0.62, "probability": 0.99},
            {"word": "the", "startSec": 0.84, "endSec": 0.98, "probability": 0.99},
            {"word": "car", "startSec": 1.20, "endSec": 1.55, "probability": 0.99},
            {"word": "today", "startSec": 1.56, "endSec": 1.95, "probability": 0.99},
        ]
        issues_car = audio_quality.analyze_word_alignment_issues(text_car, asr_car, language="en")
        self.assertEqual(len(issues_car), 1)
        self.assertEqual(issues_car[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues_car[0]["pauseContext"], "sandwiched_token")
        self.assertEqual(issues_car[0]["words"], ["in", "the", "car"])

        # 3) Choppy phrase inside tight numeric range ('between [0.25s] 200 [0.25s] and [0.25s] 300') -> WARNING (choppy_phrase)
        text_choppy = "designed to consolidate between two hundred and three hundred stamped parts"
        asr_choppy = [
            {"word": "designed", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "to", "startSec": 0.46, "endSec": 0.58, "probability": 0.99},
            {"word": "consolidate", "startSec": 0.59, "endSec": 1.15, "probability": 0.99},
            {"word": "between", "startSec": 1.16, "endSec": 1.50, "probability": 0.99},
            {"word": "200", "startSec": 1.75, "endSec": 2.10, "probability": 0.99},
            {"word": "and", "startSec": 2.35, "endSec": 2.50, "probability": 0.99},
            {"word": "300", "startSec": 2.75, "endSec": 3.15, "probability": 0.99},
            {"word": "stamped", "startSec": 3.16, "endSec": 3.55, "probability": 0.99},
            {"word": "parts", "startSec": 3.56, "endSec": 3.95, "probability": 0.99},
        ]
        issues_choppy = audio_quality.analyze_word_alignment_issues(text_choppy, asr_choppy, language="en")
        self.assertEqual(len(issues_choppy), 1)
        self.assertEqual(issues_choppy[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues_choppy[0]["pauseContext"], "choppy_phrase")

    def test_v320_content_omission_articles_large_gaps_and_hallucinations(self):
        # Section 3.1: Swallowed article 'a' ('building a vast network' -> 'building vast network') must be flagged as MISSING_WORD
        text_art = "without building a vast network"
        asr_art = [
            {"word": "without", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "building", "startSec": 0.46, "endSec": 0.85, "probability": 0.99},
            {"word": "vast", "startSec": 1.05, "endSec": 1.40, "probability": 0.99},
            {"word": "network", "startSec": 1.41, "endSec": 1.85, "probability": 0.99},
        ]
        issues_art = audio_quality.analyze_word_alignment_issues(text_art, asr_art, language="en")
        self.assertEqual(len(issues_art), 1)
        self.assertEqual(issues_art[0]["code"], "MISSING_WORD")
        self.assertEqual(issues_art[0]["words"], ["a"])

        # Merged token ('a part' -> 'apart') is NOT a missing word
        text_merged = "keep the panels a part during curing"
        asr_merged = [
            {"word": "keep", "startSec": 0.10, "endSec": 0.35, "probability": 0.99},
            {"word": "the", "startSec": 0.36, "endSec": 0.48, "probability": 0.99},
            {"word": "panels", "startSec": 0.49, "endSec": 0.85, "probability": 0.99},
            {"word": "apart", "startSec": 0.86, "endSec": 1.25, "probability": 0.99},
            {"word": "during", "startSec": 1.26, "endSec": 1.55, "probability": 0.99},
            {"word": "curing", "startSec": 1.56, "endSec": 1.95, "probability": 0.99},
        ]
        self.assertEqual(audio_quality.analyze_word_alignment_issues(text_merged, asr_merged, language="en"), [])

        # Section 3.2: Missing word with a LARGE gap (>= 0.85s, e.g. 1.20s) must still be flagged as MISSING_WORD
        text_gap = "The liquid metal flows rapidly through heated pipes."
        asr_gap = [
            {"word": "The", "startSec": 0.10, "endSec": 0.22, "probability": 0.99},
            {"word": "liquid", "startSec": 0.23, "endSec": 0.55, "probability": 0.99},
            {"word": "metal", "startSec": 0.56, "endSec": 0.90, "probability": 0.99},
            # 'flows' omitted with a 1.20s gap [0.90 - 2.10]
            {"word": "rapidly", "startSec": 2.10, "endSec": 2.55, "probability": 0.99},
            {"word": "through", "startSec": 2.56, "endSec": 2.85, "probability": 0.99},
            {"word": "heated", "startSec": 2.86, "endSec": 3.20, "probability": 0.99},
            {"word": "pipes.", "startSec": 3.21, "endSec": 3.65, "probability": 0.99},
        ]
        issues_gap = audio_quality.analyze_word_alignment_issues(text_gap, asr_gap, language="en")
        missing_codes = [i for i in issues_gap if i["code"] == "MISSING_WORD" and i["words"] == ["flows"]]
        self.assertEqual(len(missing_codes), 1)

        # Section 3.3: Extra phrase matching hallucination boilerplate ('thank you') WITH real sustained speech energy -> EXTRA_WORD
        sr = 16000
        t = np.arange(int(sr * 2.5)) / sr
        speech_wave = (0.18 * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)
        text_hall = "The test is complete."
        asr_hall = [
            {"word": "The", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "test", "startSec": 0.26, "endSec": 0.55, "probability": 0.99},
            {"word": "is", "startSec": 0.56, "endSec": 0.70, "probability": 0.99},
            {"word": "complete.", "startSec": 0.71, "endSec": 1.15, "probability": 0.99},
            {"word": "Thank", "startSec": 1.25, "endSec": 1.55, "probability": 0.92},
            {"word": "you.", "startSec": 1.56, "endSec": 1.90, "probability": 0.92},
        ]
        issues_hall_voiced = audio_quality.analyze_word_alignment_issues(
            text_hall, asr_hall, language="en", audio_data=speech_wave, sample_rate=sr
        )
        extra_voiced = [i for i in issues_hall_voiced if i["code"] == "EXTRA_WORD"]
        self.assertTrue(len(extra_voiced) >= 1, f"Expected EXTRA_WORD when 'Thank you' has real speech energy, got {issues_hall_voiced}")

        # When trailing region [1.25 - 1.90s] is silent on the waveform, 'Thank you' is filtered as Whisper hallucination
        silent_tail_wave = speech_wave.copy()
        silent_tail_wave[int(1.20 * sr):] = 0.0
        issues_hall_silent = audio_quality.analyze_word_alignment_issues(
            text_hall, asr_hall, language="en", audio_data=silent_tail_wave, sample_rate=sr
        )
        self.assertEqual([i for i in issues_hall_silent if i["code"] == "EXTRA_WORD"], [])

    def test_v320_proper_noun_skeleton_assimilation_and_decimal_slice_budget(self):
        # Section 3.4: Proper noun consonant skeleton preservation
        # 'Nevada' -> 'Navada' (skeleton 'nvd' == 'nvd', 3 syl) -> PASS
        self.assertTrue(audio_quality._is_valid_proper_noun_transliteration("nevada", "navada"))
        # 'Cerabeads' -> 'Cerabeds' (skeleton 'srbds' == 'srbds', 3 syl) -> PASS
        self.assertTrue(audio_quality._is_valid_proper_noun_transliteration("cerabeads", "cerabeds"))
        # 'Tesla' -> 'Tessa' (skeleton 'tsl' != 'ts') -> FALSE (must be flagged as SUSPECTED_MISPRONUNCIATION!)
        self.assertFalse(audio_quality._is_valid_proper_noun_transliteration("tesla", "tessa"))

        text_tesla = "Inside the Tesla factory today."
        asr_tessa = [
            {"word": "Inside", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": "the", "startSec": 0.46, "endSec": 0.58, "probability": 0.99},
            {"word": "Tessa", "startSec": 0.59, "endSec": 1.00, "probability": 0.90},
            {"word": "factory", "startSec": 1.01, "endSec": 1.45, "probability": 0.99},
            {"word": "today.", "startSec": 1.46, "endSec": 1.85, "probability": 0.99},
        ]
        issues_tessa = audio_quality.analyze_word_alignment_issues(text_tesla, asr_tessa, language="en")
        self.assertEqual(len(issues_tessa), 1)
        self.assertEqual(issues_tessa[0]["code"], "SUSPECTED_MISPRONUNCIATION")
        self.assertEqual(issues_tessa[0]["words"], ["tesla", "tessa"])

        # Section 3.5: 'wanted the' -> 'want the' (2 syllables vs 1 syllable) must NOT be exempted as assimilation
        text_wanted = "They wanted the new battery."
        asr_want = [
            {"word": "They", "startSec": 0.10, "endSec": 0.30, "probability": 0.99},
            {"word": "want", "startSec": 0.31, "endSec": 0.65, "probability": 0.85},
            {"word": "the", "startSec": 0.66, "endSec": 0.80, "probability": 0.99},
            {"word": "new", "startSec": 0.81, "endSec": 1.05, "probability": 0.99},
            {"word": "battery.", "startSec": 1.06, "endSec": 1.55, "probability": 0.99},
        ]
        issues_want = audio_quality.analyze_word_alignment_issues(text_wanted, asr_want, language="en")
        self.assertEqual(len(issues_want), 1)

        # 'and expansion' -> 'an expansion' after a 0.34s comma pause -> SUSPECTED_MISPRONUNCIATION
        text_and = "in a month, and expansion into Dallas"
        asr_an = [
            {"word": "in", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "a", "startSec": 0.26, "endSec": 0.36, "probability": 0.99},
            {"word": "month,", "startSec": 0.37, "endSec": 0.70, "probability": 0.99},
            {"word": "an", "startSec": 1.04, "endSec": 1.34, "probability": 0.83},
            {"word": "expansion", "startSec": 1.35, "endSec": 1.90, "probability": 0.99},
            {"word": "into", "startSec": 1.91, "endSec": 2.20, "probability": 0.99},
            {"word": "Dallas", "startSec": 2.21, "endSec": 2.65, "probability": 0.99},
        ]
        issues_an = audio_quality.analyze_word_alignment_issues(text_and, asr_an, language="en")
        self.assertEqual(len(issues_an), 1)
        self.assertEqual(issues_an[0]["code"], "SUSPECTED_MISPRONUNCIATION")
        self.assertEqual(issues_an[0]["words"], ["and", "an"])

        # Section 3.6: _numeric_mismatch_review returns UNVERIFIED_NUMBER when slice_budget is exhausted ([0])
        # or when '1.2' vs '0.2' is compared without a second pass
        sr = 16000
        dummy_wave = np.ones(sr * 2, dtype=np.float32) * 0.05
        asr_num = [{"word": "2.4", "startSec": 0.20, "endSec": 0.70, "probability": 0.85}]
        exhausted_budget = [0]
        res_exhausted = audio_quality._numeric_mismatch_review(
            expected="2.8",
            observed="2.4",
            asr_words=asr_num,
            j1=0,
            j2=1,
            whisper_model=object(),
            audio_data=dummy_wave,
            sample_rate=sr,
            language="en",
            total_dur=2.0,
            slice_budget=exhausted_budget,
        )
        self.assertIsNotNone(res_exhausted)
        self.assertEqual(res_exhausted["code"], "UNVERIFIED_NUMBER")
        self.assertEqual(res_exhausted["severity"], "unverified")

        res_1_0 = audio_quality._numeric_mismatch_review(
            expected="1.2",
            observed="0.2",
            asr_words=[{"word": "0.2", "startSec": 0.20, "endSec": 0.70, "probability": 0.90}],
            j1=0,
            j2=1,
            whisper_model=None,
            audio_data=None,
            sample_rate=sr,
            language="en",
            total_dur=2.0,
        )
        self.assertIsNotNone(res_1_0)
        self.assertEqual(res_1_0["code"], "UNVERIFIED_NUMBER")

    def test_v320_unvoiced_fricative_onset_and_short_word_intra_pause(self):
        # Section 4.1: Unvoiced labiodental fricative '/f/' onset (rms ~ 0.0012, zcr >= 0.45) before voiced vowel
        # must be masked as speech onset so 'at 400' does not trigger a false ABNORMAL_PAUSE
        sr = 16000
        wave = np.zeros(int(sr * 2.0), dtype=np.float32)
        t = np.arange(wave.size) / sr
        voiced = (0.18 * np.sin(2 * np.pi * 190.0 * t)).astype(np.float32)
        # 'at' [0.20 - 0.45]
        wave[int(0.20 * sr):int(0.45 * sr)] = voiced[int(0.20 * sr):int(0.45 * sr)]
        # 0.06s true silence [0.45 - 0.51]
        # '/f/' unvoiced fricative onset [0.51 - 0.78] with rms ~ 0.0012 and high ZCR (~0.60)
        alt = np.where((np.arange(int(0.27 * sr)) % 2) == 0, 0.0012, -0.0012).astype(np.float32)
        wave[int(0.51 * sr):int(0.78 * sr)] = alt
        # '400' voiced nucleus [0.78 - 1.35]
        wave[int(0.78 * sr):int(1.35 * sr)] = voiced[int(0.78 * sr):int(1.35 * sr)]

        env = audio_quality.compute_acoustic_envelope(wave, sr)
        asr_f = [
            {"word": "at", "startSec": 0.20, "endSec": 0.45, "probability": 0.99},
            {"word": "400", "startSec": 0.78, "endSec": 1.35, "probability": 0.99},
        ]
        issues_f = audio_quality.analyze_word_alignment_issues(
            "at four hundred", asr_f, language="en", audio_data=wave, sample_rate=sr, envelope=env
        )
        self.assertEqual(issues_f, [], f"Expected 0 false pause for '/f/' onset before 400, got {issues_f}")

        # Section 4.2: Short 3-letter word ('car') with genuine mid-word silent break (0.20s inside 0.62s word) -> SUSPICIOUS_INTRA_PAUSE
        wave_car = np.zeros(int(sr * 1.5), dtype=np.float32)
        t_car = np.arange(wave_car.size) / sr
        carrier_car = (0.22 * np.sin(2 * np.pi * 180.0 * t_car)).astype(np.float32)
        # 'ca-' [0.20 - 0.41] (210ms active)
        wave_car[int(0.20 * sr):int(0.41 * sr)] = carrier_car[int(0.20 * sr):int(0.41 * sr)]
        # silent break [0.41 - 0.61] (200ms silence)
        # '-r' [0.61 - 0.82] (210ms active)
        wave_car[int(0.61 * sr):int(0.82 * sr)] = carrier_car[int(0.61 * sr):int(0.82 * sr)]
        asr_car_intra = [{"word": "car", "startSec": 0.20, "endSec": 0.82, "probability": 0.95}]
        intra_car = audio_quality.detect_intra_word_pause(wave_car, sr, "car", asr_car_intra)
        self.assertEqual(len(intra_car), 1)
        self.assertEqual(intra_car[0]["code"], "SUSPICIOUS_INTRA_PAUSE")
        self.assertEqual(intra_car[0]["words"], ["car"])

    def test_v330_missing_article_continuous_speech_no_false_pass(self):
        # Section 1.1: 'building a vast network' spoken as 'building vast network' with continuous energy (gap=0.02s)
        # MUST NOT be exempted merely because gap < 0.05s or boundary RMS >= 0.022!
        from types import SimpleNamespace

        sr = 16000
        wave = np.zeros(int(sr * 2.2), dtype=np.float32)
        t = np.arange(wave.size) / sr
        carrier = (0.24 * np.sin(2 * np.pi * 195.0 * t)).astype(np.float32)
        # Construct 3 vowel nuclei across 'building' (2 syllables: [0.46..0.63], [0.66..0.84]) and 'vast' (1 syllable: [0.86..1.25])
        # with continuous energy across the 0.02s boundary [0.84..0.86], so liaison_rms > 0.05 but NO 4th vowel nucleus for 'a'
        for s_sec, e_sec in ((0.10, 0.44), (0.46, 0.63), (0.66, 0.84), (0.86, 1.25), (1.27, 1.75)):
            wave[int(s_sec * sr):int(e_sec * sr)] = carrier[int(s_sec * sr):int(e_sec * sr)]
        wave[int(0.83 * sr):int(0.87 * sr)] = carrier[int(0.83 * sr):int(0.87 * sr)] * 0.65

        text = "without building a vast network"
        asr_words = [
            {"word": "without", "startSec": 0.10, "endSec": 0.44, "probability": 0.99},
            {"word": "building", "startSec": 0.46, "endSec": 0.84, "probability": 0.99},
            {"word": "vast", "startSec": 0.86, "endSec": 1.25, "probability": 0.99},
            {"word": "network", "startSec": 1.27, "endSec": 1.75, "probability": 0.99},
        ]
        issues_no_a = audio_quality.analyze_word_alignment_issues(
            text, asr_words, language="en", audio_data=wave, sample_rate=sr, audio_duration_sec=2.2
        )
        self.assertEqual(len(issues_no_a), 1, f"Expected MISSING_WORD for omitted 'a' in continuous speech, got {issues_no_a}")
        self.assertEqual(issues_no_a[0]["code"], "MISSING_WORD")
        self.assertEqual(issues_no_a[0]["severity"], "warning")
        self.assertEqual(issues_no_a[0]["words"], ["a"])

        # Now add a 4th distinct vowel nucleus at [0.84..0.93] ('a') separated by dips so observed_nuclei == 4:
        # Without a secondary Whisper model, it must emit UNVERIFIED_WORD (never silent PASS).
        wave_4nuc = np.zeros(int(sr * 2.2), dtype=np.float32)
        for s_sec, e_sec in ((0.10, 0.44), (0.46, 0.60), (0.64, 0.78), (0.82, 0.93), (0.97, 1.25), (1.27, 1.75)):
            wave_4nuc[int(s_sec * sr):int(e_sec * sr)] = carrier[int(s_sec * sr):int(e_sec * sr)]
        issues_unv = audio_quality.analyze_word_alignment_issues(
            text, asr_words, language="en", audio_data=wave_4nuc, sample_rate=sr, audio_duration_sec=2.2
        )
        self.assertEqual(len(issues_unv), 1)
        self.assertEqual(issues_unv[0]["code"], "UNVERIFIED_WORD")
        self.assertEqual(issues_unv[0]["severity"], "unverified")

        # When secondary Whisper slice confirms 'building a vast', it passes with 0 issues:
        class MockConfirmWhisper:
            def transcribe(self, *args, **kwargs):
                seg = SimpleNamespace(
                    text="building a vast",
                    words=[
                        SimpleNamespace(word="building", probability=0.95, start=0.1, end=0.4),
                        SimpleNamespace(word="a", probability=0.92, start=0.41, end=0.50),
                        SimpleNamespace(word="vast", probability=0.96, start=0.51, end=0.85),
                    ],
                )
                return [seg], None

        issues_confirmed = audio_quality.analyze_word_alignment_issues(
            text,
            asr_words,
            language="en",
            audio_data=wave_4nuc,
            sample_rate=sr,
            whisper_model=MockConfirmWhisper(),
            audio_duration_sec=2.2,
        )
        self.assertEqual(issues_confirmed, [])

    def test_v330_clause_subject_structure_and_verb_boundaries(self):
        # Section 2.1:
        # 1) Short 1-3 word Subject NP + Aux/Modal/Copula -> TIGHT_COHESION (threshold <= 0.28s)
        short_subj_aux_cases = [
            ("The motor is running smoothly.", 1, 2, "motor", "is", 0.34),
            ("The system can handle peak loads.", 1, 2, "system", "can", 0.34),
            ("The electric motor is ready.", 2, 3, "motor", "is", 0.34),
        ]
        for sent, idx1, idx2, w1, w2, gap_sec in short_subj_aux_cases:
            src_w, delims, _ = audio_quality.tokenize_text_with_spans(sent)
            src_clean = [audio_quality.clean_word(w) for w in src_w]
            syn = audio_quality.evaluate_syntactic_boundary(src_w, src_clean, delims, idx1, idx2, w1, w2)
            self.assertEqual(syn["classification"], "TIGHT_COHESION", f"Expected TIGHT_COHESION for '{w1} | {w2}' in '{sent}', got {syn}")
            self.assertLessEqual(syn["threshold_sec"], 0.28 if idx1 <= 1 else 0.32)

            asr_words = []
            t_cur = 0.10
            for k, tok in enumerate(src_w):
                asr_words.append({"word": tok, "startSec": round(t_cur, 3), "endSec": round(t_cur + 0.25, 3), "probability": 0.99})
                t_cur += 0.26 + (gap_sec if k == idx1 else 0.0)
            issues = audio_quality.analyze_word_alignment_issues(sent, asr_words, language="en")
            self.assertEqual(len(issues), 1, f"Expected ABNORMAL_PAUSE for '{w1} [{gap_sec}s] {w2}' in '{sent}', got {issues}")
            self.assertEqual(issues[0]["code"], "ABNORMAL_PAUSE")

        # 2) Short 1-2 word Subject NP + Lexical Finite Verb -> TIGHT_COHESION (threshold <= 0.30s)
        short_subj_verb_cases = [
            ("The machine produces clean energy.", 1, 2, "machine", "produces", 0.35),
            ("This motor generates high torque.", 1, 2, "motor", "generates", 0.35),
            ("Tesla builds electric vehicles.", 0, 1, "Tesla", "builds", 0.35),
        ]
        for sent, idx1, idx2, w1, w2, gap_sec in short_subj_verb_cases:
            src_w, delims, _ = audio_quality.tokenize_text_with_spans(sent)
            src_clean = [audio_quality.clean_word(w) for w in src_w]
            syn = audio_quality.evaluate_syntactic_boundary(src_w, src_clean, delims, idx1, idx2, w1, w2)
            self.assertEqual(syn["classification"], "TIGHT_COHESION", f"Expected TIGHT_COHESION for '{w1} | {w2}' in '{sent}', got {syn}")
            self.assertLessEqual(syn["threshold_sec"], 0.30)

        # 3) 3-word unmodified Subject NP + Lexical Verb -> UNCERTAIN_BOUNDARY (threshold <= 0.50s, NOT 0.62s)
        src_3w, delims_3w, _ = audio_quality.tokenize_text_with_spans("The electric motor produces high torque.")
        clean_3w = [audio_quality.clean_word(w) for w in src_3w]
        syn_3w = audio_quality.evaluate_syntactic_boundary(src_3w, clean_3w, delims_3w, 2, 3, "motor", "produces")
        self.assertEqual(syn_3w["classification"], "UNCERTAIN_BOUNDARY")
        self.assertLessEqual(syn_3w["threshold_sec"], 0.50)

        # 4) Heavy branching Subject NP with post-nominal modifier -> NATURAL_BOUNDARY (0.62s)
        src_heavy, delims_heavy, _ = audio_quality.tokenize_text_with_spans(
            "The massive casting machine in Shanghai produces single-piece rear frames."
        )
        clean_heavy = [audio_quality.clean_word(w) for w in src_heavy]
        syn_heavy = audio_quality.evaluate_syntactic_boundary(src_heavy, clean_heavy, delims_heavy, 5, 6, "Shanghai", "produces")
        self.assertEqual(syn_heavy["classification"], "NATURAL_BOUNDARY")

    def test_v330_choppy_phrase_requires_whole_phrase_discontinuity(self):
        # Section 2.3: Two ~0.23s pauses inside a phrase where active words are long/fluent
        # (low discontinuity_ratio and pause_to_speech_ratio < 0.28) must NOT trigger a choppy_phrase WARNING.
        text_fluent = "engineers carefully calibrated specialized manufacturing equipment today"
        asr_fluent = [
            {"word": "engineers", "startSec": 0.10, "endSec": 0.85, "probability": 0.99},
            {"word": "carefully", "startSec": 0.86, "endSec": 1.65, "probability": 0.99},
            # 0.23s pause
            {"word": "calibrated", "startSec": 1.88, "endSec": 2.75, "probability": 0.99},
            # 0.23s pause
            {"word": "specialized", "startSec": 2.98, "endSec": 3.85, "probability": 0.99},
            {"word": "manufacturing", "startSec": 3.86, "endSec": 4.75, "probability": 0.99},
            {"word": "equipment", "startSec": 4.76, "endSec": 5.45, "probability": 0.99},
            {"word": "today", "startSec": 5.46, "endSec": 5.95, "probability": 0.99},
        ]
        issues_fluent = audio_quality.analyze_word_alignment_issues(text_fluent, asr_fluent, language="en")
        warn_fluent = [i for i in issues_fluent if i["severity"] == "warning"]
        self.assertEqual(warn_fluent, [], f"Expected 0 warnings for low-discontinuity 2x0.23s pauses, got {warn_fluent}")

    def test_v330_coarticulatory_assimilation_strictness_and_deduplication(self):
        # Section 1.2:
        # 1) High-confidence missing -d ('flipped the' -> 'flip the' with prob=0.96 and no audio evidence) -> WARNING
        text_flip = "and the findings flipped the narrative"
        asr_flip_high = [
            {"word": "and", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "the", "startSec": 0.26, "endSec": 0.38, "probability": 0.99},
            {"word": "findings", "startSec": 0.39, "endSec": 0.85, "probability": 0.99},
            {"word": "flip", "startSec": 0.86, "endSec": 1.20, "probability": 0.96},
            {"word": "the", "startSec": 1.21, "endSec": 1.35, "probability": 0.99},
            {"word": "narrative", "startSec": 1.36, "endSec": 1.90, "probability": 0.99},
        ]
        issues_flip_high = audio_quality.analyze_word_alignment_issues(text_flip, asr_flip_high, language="en")
        self.assertEqual(len(issues_flip_high), 1)
        self.assertEqual(issues_flip_high[0]["code"], "SUSPECTED_MISPRONUNCIATION")

        # 2) Non-homorganic missing -ed ('walked back' -> 'walk back' before labial 'b') -> WARNING even at low prob
        text_walk = "They walked back to the station."
        asr_walk = [
            {"word": "They", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "walk", "startSec": 0.26, "endSec": 0.58, "probability": 0.72},
            {"word": "back", "startSec": 0.59, "endSec": 0.88, "probability": 0.99},
            {"word": "to", "startSec": 0.89, "endSec": 1.02, "probability": 0.99},
            {"word": "the", "startSec": 1.03, "endSec": 1.15, "probability": 0.99},
            {"word": "station.", "startSec": 1.16, "endSec": 1.65, "probability": 0.99},
        ]
        issues_walk = audio_quality.analyze_word_alignment_issues(text_walk, asr_walk, language="en")
        self.assertEqual(len(issues_walk), 1)
        self.assertEqual(issues_walk[0]["code"], "SUSPECTED_MISPRONUNCIATION")

        # 3) Stage 3 Decision Deduplicator collapses overlapping issues on the same span
        raw_issues = [
            {
                "code": "UNVERIFIED_PAUSE",
                "severity": "unverified",
                "message": "Unverified pause",
                "startSec": 1.10,
                "endSec": 1.45,
                "words": ["motor", "produces"],
            },
            {
                "code": "ABNORMAL_PAUSE",
                "severity": "warning",
                "message": "Abnormal pause",
                "startSec": 1.12,
                "endSec": 1.44,
                "words": ["motor", "produces"],
            },
        ]
        deduped = audio_quality._deduplicate_quality_issues(raw_issues)
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(deduped[0]["severity"], "warning")

    def test_v340_omitted_word_whisper_non_independence_and_clitic_recovery(self):
        # Sections 1.1 & 1.2:
        # Two runs of Whisper on the same audio are NOT two independent sources.
        # If secondary Whisper repeats the omission on a slice where the waveform has
        # verified reduced-clitic vowel acoustics ('building a vast network' spoken with 'a'),
        # it must recover PASS rather than falsely flagging MISSING_WORD.
        from types import SimpleNamespace

        sr = 16000
        wave_with_a = np.zeros(int(sr * 2.2), dtype=np.float32)
        t = np.arange(wave_with_a.size) / sr
        carrier = (0.24 * np.sin(2 * np.pi * 195.0 * t)).astype(np.float32)
        # 4 distinct vowel nuclei across 'building' [0.46..0.76], 'a' [0.80..0.90], 'vast' [0.94..1.25]
        # with sustained voiced vocalic bridge at the boundary [0.77..0.90]
        for s_sec, e_sec in ((0.10, 0.44), (0.46, 0.60), (0.63, 0.76), (0.79, 0.90), (0.94, 1.25), (1.27, 1.75)):
            wave_with_a[int(s_sec * sr):int(e_sec * sr)] = carrier[int(s_sec * sr):int(e_sec * sr)]

        text = "without building a vast network"
        asr_words = [
            {"word": "without", "startSec": 0.10, "endSec": 0.44, "probability": 0.99},
            {"word": "building", "startSec": 0.46, "endSec": 0.84, "probability": 0.99},
            {"word": "vast", "startSec": 0.86, "endSec": 1.25, "probability": 0.99},
            {"word": "network", "startSec": 1.27, "endSec": 1.75, "probability": 0.99},
        ]

        class MockRepeatingOmissionWhisper:
            def transcribe(self, *args, **kwargs):
                seg = SimpleNamespace(
                    text="building vast",
                    words=[
                        SimpleNamespace(word="building", probability=0.95, start=0.1, end=0.45),
                        SimpleNamespace(word="vast", probability=0.95, start=0.46, end=0.85),
                    ],
                )
                return [seg], None

        # 1) Reduced clitic 'a' with verified 4-nucleus + vocalic bridge waveform recovers PASS even when secondary Whisper repeats omission
        issues_clitic_recovered = audio_quality.analyze_word_alignment_issues(
            text,
            asr_words,
            language="en",
            audio_data=wave_with_a,
            sample_rate=sr,
            whisper_model=MockRepeatingOmissionWhisper(),
            audio_duration_sec=2.2,
        )
        self.assertEqual(issues_clitic_recovered, [])

        # 2) Non-clitic function word ('can') where waveform has unattributed speech energy in the gap
        #    but secondary Whisper repeats the omission -> must return UNVERIFIED_WORD (not MISSING_WORD or silent PASS)
        text_can = "they can generate power"
        asr_can = [
            {"word": "they", "startSec": 0.10, "endSec": 0.40, "probability": 0.99},
            # 0.18s gap [0.40..0.58] filled with speech energy
            {"word": "generate", "startSec": 0.58, "endSec": 1.15, "probability": 0.99},
            {"word": "power", "startSec": 1.16, "endSec": 1.60, "probability": 0.99},
        ]
        wave_can_energy = carrier[:int(sr * 1.8)].copy()
        issues_can_conflict = audio_quality.analyze_word_alignment_issues(
            text_can,
            asr_can,
            language="en",
            audio_data=wave_can_energy,
            sample_rate=sr,
            whisper_model=MockRepeatingOmissionWhisper(),
            audio_duration_sec=1.8,
        )
        self.assertEqual(len(issues_can_conflict), 1)
        self.assertEqual(issues_can_conflict[0]["code"], "UNVERIFIED_WORD")
        self.assertEqual(issues_can_conflict[0]["severity"], "unverified")

        # 3) Genuine omission of 'can' and 'has' when gap has no extra speech/syllable energy -> MISSING_WORD (WARNING)
        wave_can_silent_gap = wave_can_energy.copy()
        wave_can_silent_gap[int(0.40 * sr):int(0.58 * sr)] = 0.0
        issues_can_missing = audio_quality.analyze_word_alignment_issues(
            text_can,
            asr_can,
            language="en",
            audio_data=wave_can_silent_gap,
            sample_rate=sr,
            whisper_model=MockRepeatingOmissionWhisper(),
            audio_duration_sec=1.8,
        )
        self.assertEqual(len(issues_can_missing), 1)
        self.assertEqual(issues_can_missing[0]["code"], "MISSING_WORD")
        self.assertEqual(issues_can_missing[0]["severity"], "warning")
        self.assertEqual(issues_can_missing[0]["words"], ["can"])

        text_has = "the system has improved"
        asr_has = [
            {"word": "the", "startSec": 0.10, "endSec": 0.22, "probability": 0.99},
            {"word": "system", "startSec": 0.23, "endSec": 0.65, "probability": 0.99},
            {"word": "improved", "startSec": 0.67, "endSec": 1.20, "probability": 0.99},
        ]
        issues_has_missing = audio_quality.analyze_word_alignment_issues(text_has, asr_has, language="en")
        self.assertEqual(len(issues_has_missing), 1)
        self.assertEqual(issues_has_missing[0]["code"], "MISSING_WORD")
        self.assertEqual(issues_has_missing[0]["words"], ["has"])

    def test_v340_coarticulatory_assimilation_requires_acoustic_phoneme_evidence(self):
        # Section 1.3:
        # 1) Single-consonant -ed omission before dental/alveolar ('walked to' -> 'walk to' with prob=0.72)
        #    must NOT be auto-passed by a generic w_prob < 0.82 rule!
        text_walk_to = "They walked to the station."
        asr_walk_to = [
            {"word": "They", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "walk", "startSec": 0.26, "endSec": 0.58, "probability": 0.72},
            {"word": "to", "startSec": 0.59, "endSec": 0.72, "probability": 0.99},
            {"word": "the", "startSec": 0.73, "endSec": 0.85, "probability": 0.99},
            {"word": "station.", "startSec": 0.86, "endSec": 1.35, "probability": 0.99},
        ]
        issues_walk_to = audio_quality.analyze_word_alignment_issues(text_walk_to, asr_walk_to, language="en")
        self.assertEqual(len(issues_walk_to), 1)
        self.assertEqual(issues_walk_to[0]["code"], "SUSPECTED_MISPRONUNCIATION")
        self.assertEqual(issues_walk_to[0]["words"], ["walked", "walk"])

        # 2) Doubled-stop stem ('flipped the' -> 'flip the') WITH real waveform:
        #    - When continuous vowel energy fills the boundary without any stop-closure hold, it MUST flag SUSPECTED_MISPRONUNCIATION.
        #    - When a genuine >= 20ms low-energy stop-closure hold exists at [t_end - 0.04, next_start], it passes.
        sr = 16000
        t = np.arange(int(sr * 2.0)) / sr
        continuous_vowel = (0.25 * np.sin(2 * np.pi * 190.0 * t)).astype(np.float32)
        text_flip = "and the findings flipped the narrative"
        asr_flip = [
            {"word": "and", "startSec": 0.10, "endSec": 0.25, "probability": 0.99},
            {"word": "the", "startSec": 0.26, "endSec": 0.38, "probability": 0.99},
            {"word": "findings", "startSec": 0.39, "endSec": 0.85, "probability": 0.99},
            {"word": "flip", "startSec": 0.86, "endSec": 1.20, "probability": 0.72},
            {"word": "the", "startSec": 1.21, "endSec": 1.35, "probability": 0.99},
            {"word": "narrative", "startSec": 1.36, "endSec": 1.90, "probability": 0.99},
        ]
        issues_no_closure = audio_quality.analyze_word_alignment_issues(
            text_flip, asr_flip, language="en", audio_data=continuous_vowel, sample_rate=sr
        )
        self.assertEqual(len(issues_no_closure), 1)
        self.assertEqual(issues_no_closure[0]["code"], "SUSPECTED_MISPRONUNCIATION")

        wave_with_closure = continuous_vowel.copy()
        # Insert a 35ms stop closure hold at the end of 'flipped' [1.165..1.200]
        wave_with_closure[int(1.165 * sr):int(1.205 * sr)] = 0.002
        issues_with_closure = audio_quality.analyze_word_alignment_issues(
            text_flip, asr_flip, language="en", audio_data=wave_with_closure, sample_rate=sr
        )
        self.assertEqual(issues_with_closure, [])

    def test_v340_transcript_independent_acoustic_stutter_and_onset_restart(self):
        # Section 2.2:
        # 1) Intra-word syllable repetition ('mo-mo-mobile' / 'mo-mobile') where Whisper normalizes
        #    the word text to 'mobile' (no hyphen in ASR text!) MUST still be detected as SUSPECTED_STUTTER.
        sr = 16000
        wave_stut = np.zeros(int(sr * 2.0), dtype=np.float32)
        t = np.arange(wave_stut.size) / sr
        syl_mo = (0.28 * np.sin(2 * np.pi * 185.0 * t)).astype(np.float32)
        syl_bile = (0.26 * np.sin(2 * np.pi * 240.0 * t)).astype(np.float32)
        # 'mo-' [0.40..0.52], valley [0.52..0.58], 'mo-' [0.58..0.70], valley [0.70..0.75], '-bile' [0.75..0.95]
        # Total 3 voiced bursts inside 'mobile' (expected_syl == 2)
        wave_stut[int(0.40 * sr):int(0.52 * sr)] = syl_mo[int(0.40 * sr):int(0.52 * sr)]
        wave_stut[int(0.58 * sr):int(0.70 * sr)] = syl_mo[int(0.58 * sr):int(0.70 * sr)]
        wave_stut[int(0.75 * sr):int(0.95 * sr)] = syl_bile[int(0.75 * sr):int(0.95 * sr)]

        asr_normalized = [
            {"word": "mobile", "startSec": 0.38, "endSec": 0.98, "probability": 0.92},
        ]
        stutters_intra = audio_quality.detect_acoustic_stutter(
            wave_stut, sr, text="mobile", asr_words=asr_normalized, language="en"
        )
        self.assertEqual(len(stutters_intra), 1, f"Expected SUSPECTED_STUTTER on normalized 'mobile', got {stutters_intra}")
        self.assertEqual(stutters_intra[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(stutters_intra[0]["words"], ["mobile"])

        # 2) Cut-and-restart onset stutter where Whisper aligns 'mobile' starting at the 2nd burst [0.58..0.98],
        #    leaving the 1st burst 'mo-' [0.40..0.52] unaligned in the gap before 'mobile':
        asr_onset_shifted = [
            {"word": "mobile", "startSec": 0.58, "endSec": 0.98, "probability": 0.92},
        ]
        stutters_onset = audio_quality.detect_acoustic_stutter(
            wave_stut, sr, text="mobile", asr_words=asr_onset_shifted, language="en"
        )
        self.assertEqual(len(stutters_onset), 1, f"Expected SUSPECTED_STUTTER on onset-shifted 'mobile', got {stutters_onset}")
        self.assertEqual(stutters_onset[0]["code"], "SUSPECTED_STUTTER")

        # 3) Normal 2-syllable 'mobile' (only 2 voiced bursts: 'mo' + 'bile') must NOT trigger false stutter
        wave_clean = np.zeros(int(sr * 2.0), dtype=np.float32)
        wave_clean[int(0.58 * sr):int(0.70 * sr)] = syl_mo[int(0.58 * sr):int(0.70 * sr)]
        wave_clean[int(0.75 * sr):int(0.95 * sr)] = syl_bile[int(0.75 * sr):int(0.95 * sr)]
        stutters_clean = audio_quality.detect_acoustic_stutter(
            wave_clean, sr, text="mobile", asr_words=asr_onset_shifted, language="en"
        )
        self.assertEqual(stutters_clean, [])

    def test_v340_introductory_pp_and_preposition_boundary_refinements(self):
        # Section 2.3:
        # 1) Introductory PP before a short subject ('In the factory the motor is running')
        #    must recognize 'the motor' (len=2) as a short tight subject before 'is', NOT a 5-word heavy NP!
        sent_intro = "In the factory the motor is running smoothly."
        src_w, delims, _ = audio_quality.tokenize_text_with_spans(sent_intro)
        src_clean = [audio_quality.clean_word(w) for w in src_w]
        syn_intro = audio_quality.evaluate_syntactic_boundary(src_w, src_clean, delims, 4, 5, "motor", "is")
        self.assertEqual(syn_intro["classification"], "TIGHT_COHESION")
        self.assertLessEqual(syn_intro["threshold_sec"], 0.28)
        self.assertIn("rule_score", syn_intro)
        self.assertNotIn("confidence", syn_intro)

        # 2) Short clause-initial NP before an attributive preposition ('The motor | in the car is broken')
        #    must be UNCERTAIN_BOUNDARY (0.50s), NOT NATURAL_BOUNDARY (0.62s)
        sent_short_pp = "The motor in the car is broken."
        sw2, del2, _ = audio_quality.tokenize_text_with_spans(sent_short_pp)
        sc2 = [audio_quality.clean_word(w) for w in sw2]
        syn_short_pp = audio_quality.evaluate_syntactic_boundary(sw2, sc2, del2, 1, 2, "motor", "in")
        self.assertEqual(syn_short_pp["classification"], "UNCERTAIN_BOUNDARY")
        self.assertLessEqual(syn_short_pp["threshold_sec"], 0.50)

    def test_v340_deduplication_preserves_multi_error_chunks_and_combines_evidence(self):
        # Section 3.1 & 3.2:
        # 1) Three distinct errors in the same phrase (mispronunciation + abnormal pause + repeated word,
        #    or two adjacent mispronunciations, or an inter-word pause + non-overlapping intra-word break)
        #    must ALL be preserved without dropping any error.
        multi_issues = [
            {
                "code": "SUSPECTED_MISPRONUNCIATION",
                "severity": "warning",
                "message": "Mispronounced 'Tesla'",
                "timeRange": [0.50, 0.85],
                "words": ["tesla", "tessa"],
                "evidence": "align_replace:tesla->tessa",
            },
            {
                "code": "ABNORMAL_PAUSE",
                "severity": "warning",
                "message": "Pause between 'Tesla' and 'builds'",
                "timeRange": [0.85, 1.25],
                "words": ["tesla", "builds"],
                "evidence": "pause=0.40s",
            },
            {
                "code": "SUSPICIOUS_INTRA_PAUSE",
                "severity": "warning",
                "message": "Intra-word break inside 'builds'",
                "timeRange": [1.35, 1.55],
                "words": ["builds"],
                "evidence": "intra_silence=0.20s",
            },
            {
                "code": "REPEATED_WORD",
                "severity": "warning",
                "message": "Repeated 'builds'",
                "timeRange": [1.26, 1.85],
                "words": ["builds"],
                "evidence": "asr_repeat:builds",
            },
        ]
        deduped_multi = audio_quality._deduplicate_quality_issues(multi_issues)
        self.assertEqual(len(deduped_multi), 4, f"Expected all 4 distinct defects preserved, got {deduped_multi}")

        # 2) Two adjacent boundary pauses ('a | b' and 'b | c') that share pivot word 'b' must NOT be merged into one
        adj_pauses = [
            {
                "code": "ABNORMAL_PAUSE",
                "severity": "warning",
                "message": "Pause 1",
                "timeRange": [0.40, 0.75],
                "words": ["alpha", "beta"],
                "evidence": "p1=0.35s",
            },
            {
                "code": "ABNORMAL_PAUSE",
                "severity": "warning",
                "message": "Pause 2",
                "timeRange": [0.95, 1.35],
                "words": ["beta", "gamma"],
                "evidence": "p2=0.40s",
            },
        ]
        self.assertEqual(len(audio_quality._deduplicate_quality_issues(adj_pauses)), 2)

        # 3) Same physical stutter detected by both ASR alignment (REPEATED_WORD) and waveform burst (SUSPECTED_STUTTER)
        #    merges into 1 issue AND combines their evidence strings.
        same_stutter = [
            {
                "code": "REPEATED_WORD",
                "severity": "warning",
                "message": "Repeated mobile",
                "timeRange": [0.40, 0.95],
                "words": ["mobile"],
                "evidence": "asr_insert_repeat:mobile",
            },
            {
                "code": "SUSPECTED_STUTTER",
                "severity": "warning",
                "message": "Acoustic stutter mobile",
                "timeRange": [0.42, 0.72],
                "words": ["mobile"],
                "evidence": "burst_cos_sim=0.95",
            },
        ]
        merged_stut = audio_quality._deduplicate_quality_issues(same_stutter)
        self.assertEqual(len(merged_stut), 1)
        self.assertIn("asr_insert_repeat:mobile", merged_stut[0]["evidence"])
        self.assertIn("burst_cos_sim=0.95", merged_stut[0]["evidence"])

        # 4) Exhausted slice_budget ([0]) in _verify_low_confidence_equal_word returns UNVERIFIED_WORD, never None (PASS)
        exhausted_res = audio_quality._verify_low_confidence_equal_word(
            source_words=["Testing", "manufacturing", "today"],
            source_words_clean=["testing", "manufacturing", "today"],
            src_idx=1,
            w_obj={"word": "manufacturing", "startSec": 0.50, "endSec": 1.20, "probability": 0.42},
            audio_data=np.zeros(16000 * 2, dtype=np.float32),
            sample_rate=16000,
            audio_path=None,
            whisper_model=object(),
            language="en",
            total_dur=2.0,
            slice_budget=[0],
        )
        self.assertIsNotNone(exhausted_res)
        self.assertEqual(exhausted_res["code"], "UNVERIFIED_WORD")
        self.assertEqual(exhausted_res["severity"], "unverified")
        self.assertEqual(exhausted_res["unverifiedReason"], "slice_budget_exhausted")

    def test_v340_whisper_suppressed_whole_word_repetition(self):
        # Regression test for whole-word repetition ("throttle throttle its data speeds")
        # where Whisper's language model suppresses the second "throttle" token and stretches
        # the following word ("its" = 0.76s) over the valley + repeated "throttle".
        sr = 16000
        wave = np.zeros(int(sr * 6.0), dtype=np.float32)
        t_word = np.arange(int(0.30 * sr)) / sr
        # Two-syllable contoured burst for "throttle" (0.30s)
        env = np.ones_like(t_word) * 0.24
        env[int(0.14 * sr) : int(0.17 * sr)] = 0.11
        word_sig = (
            env * (0.65 * np.sin(2 * np.pi * 175.0 * t_word) + 0.35 * np.sin(2 * np.pi * 525.0 * t_word))
        ).astype(np.float32)
        # First "throttle" at [3.58 .. 3.88], second "throttle" at [4.10 .. 4.40] (0.22s valley)
        wave[int(3.58 * sr) : int(3.88 * sr)] = word_sig
        wave[int(4.10 * sr) : int(4.40 * sr)] = word_sig

        asr_words = [
            {"word": "networks,", "startSec": 2.78, "endSec": 3.30, "probability": 0.99},
            {"word": "throttle", "startSec": 3.54, "endSec": 3.84, "probability": 0.99},
            {"word": "its", "startSec": 3.84, "endSec": 4.60, "probability": 0.99},
            {"word": "data", "startSec": 4.60, "endSec": 4.82, "probability": 0.99},
        ]
        script = "They could refuse to certify the device on their networks, throttle its data speeds."
        issues = audio_quality.detect_acoustic_stutter(wave, sr, text=script, asr_words=asr_words, language="en")
        rep_issues = [i for i in issues if i["code"] == "REPEATED_WORD"]
        self.assertEqual(len(rep_issues), 1, f"Expected REPEATED_WORD for 'throttle', got {issues}")
        self.assertEqual(rep_issues[0]["words"], ["throttle"])


    def test_v350_core_scope_minor_variants_and_abbreviations(self):
        # Formatting / inflection noise is never a defect under the v3.5.0 core scope
        for src, asr in (("dollar", "dollars"), ("musks", "musk"), ("faced", "face"),
                         ("enemies", "enemys"), ("eighty", "80"), ("milliampere", "mAh")[:2]):
            if src == "milliampere":
                continue
            self.assertTrue(audio_quality._is_minor_word_variant(src, asr), f"{src}/{asr}")
        self.assertTrue(audio_quality._is_minor_word_variant("and", "an"))
        self.assertTrue(audio_quality._is_minor_word_variant("kg", "kilometers"))
        self.assertTrue(audio_quality._is_minor_word_variant("deionized", "dionized"))
        self.assertFalse(audio_quality._is_minor_word_variant("shift", "lift"))
        self.assertFalse(audio_quality._is_minor_word_variant("eighty", "dalfs"))

        self.assertTrue(audio_quality._renders_as_abbreviation(["a", "t", "and", "t"], "AT&T"))
        self.assertTrue(audio_quality._renders_as_abbreviation(["milliampere", "hour"], "mAh"))
        self.assertTrue(audio_quality._renders_as_abbreviation(["f", "t", "c"], "FTC"))
        # Two-letter tokens are too ambiguous to be treated as abbreviations ("AT" must not absorb "at the")
        self.assertFalse(audio_quality._looks_like_abbreviation("AT"))
        self.assertFalse(audio_quality._explains_by_abbreviation(["at", "the"], [" AT"], "en"))
        self.assertTrue(audio_quality._explains_by_abbreviation(["a", "t", "and", "t"], [" AT", " &T,"], "en"))

        # Script 'A T and T' read correctly but written 'AT&T' by Whisper must not raise a missing-word warning
        text = "Three carriers, Verizon, A T and T, and T Mobile, control the towers."
        asr_tokens = ["Three", "carriers,", "Verizon,", "AT", "&T,", "and", "T", "Mobile,", "control", "the", "towers."]
        asr_words = [
            {"word": " " + w, "startSec": round(0.3 * k, 2), "endSec": round(0.3 * k + 0.28, 2), "probability": 0.99}
            for k, w in enumerate(asr_tokens)
        ]
        issues = audio_quality.analyze_word_alignment_issues(text, asr_words, core_scope=True)
        core = audio_quality._reduce_to_core_defects(issues, asr_words)
        self.assertEqual(core, [], f"Unexpected core defects for AT&T rendering: {core}")

    def test_v350_reduce_to_core_defects_mapping(self):
        asr_words = [
            {"word": " your", "startSec": 24.80, "endSec": 25.02, "probability": 1.0},
            {"word": " DALF's", "startSec": 25.02, "endSec": 25.98, "probability": 0.76},
            {"word": " $80s", "startSec": 25.98, "endSec": 26.84, "probability": 0.70},
            {"word": " store", "startSec": 30.00, "endSec": 30.30, "probability": 1.0},
            {"word": " an", "startSec": 30.40, "endSec": 30.50, "probability": 1.0},
            {"word": " iPhone", "startSec": 30.50, "endSec": 30.90, "probability": 1.0},
            {"word": " 18", "startSec": 30.90, "endSec": 31.20, "probability": 1.0},
            {"word": " Pro,", "startSec": 31.20, "endSec": 31.50, "probability": 1.0},
            {"word": " an", "startSec": 31.88, "endSec": 32.16, "probability": 1.0},
            {"word": " iPhone", "startSec": 32.16, "endSec": 32.54, "probability": 1.0},
            {"word": " 18,", "startSec": 32.54, "endSec": 33.12, "probability": 1.0},
            {"word": " really", "startSec": 34.00, "endSec": 34.30, "probability": 0.99},
            {"word": " lift", "startSec": 36.00, "endSec": 36.30, "probability": 0.97},
        ]
        issues = [
            {"severity": "warning", "code": "ABNORMAL_PAUSE", "message": "pause", "words": ["a", "b"], "timeRange": [1.0, 1.6]},
            {"severity": "unverified", "code": "UNVERIFIED_WORD", "message": "unv", "words": ["x"], "timeRange": [2.0, 2.0]},
            {"severity": "warning", "code": "SUSPECTED_MISPRONUNCIATION", "message": "m1", "words": ["eighty", "dalfs"], "timeRange": [25.02, 25.98]},
            {"severity": "warning", "code": "SUSPECTED_MISPRONUNCIATION", "message": "m2", "words": ["dollar", "80s"], "timeRange": [25.98, 26.84]},
            {"severity": "warning", "code": "SUSPECTED_SWALLOWED", "message": "sw", "words": ["and", "finance", "a", "flagship", "device"], "timeRange": [30.30, 30.30]},
            {"severity": "warning", "code": "EXTRA_WORD", "message": "e1", "words": ["an"], "timeRange": [31.88, 32.16]},
            {"severity": "warning", "code": "EXTRA_WORD", "message": "e2", "words": ["iphone"], "timeRange": [32.16, 32.54]},
            {"severity": "warning", "code": "EXTRA_WORD", "message": "e3", "words": ["18"], "timeRange": [32.54, 33.12]},
            {"severity": "warning", "code": "EXTRA_WORD", "message": "e4", "words": ["really"], "timeRange": [34.00, 34.30]},
            {"severity": "warning", "code": "SUSPECTED_MISPRONUNCIATION", "message": "m3", "words": ["shift", "lift"], "timeRange": [36.00, 36.30]},
            {"severity": "error", "code": "AUDIO_SILENT", "message": "silent", "words": [], "timeRange": [0.0, 0.0]},
        ]
        core = audio_quality._reduce_to_core_defects(issues, asr_words)
        codes = [(i["code"], tuple(i.get("words", []))) for i in core]
        self.assertIn(("AUDIO_SILENT", ()), codes)
        # v3.6.0: number reading ('eighty dollar' heard as "DALF's $80s") is outside the QC scope
        stutters = [i for i in core if i["code"] == "SUSPECTED_STUTTER"]
        self.assertEqual(stutters, [])
        # Multi-word swallow -> MISSING_WORD
        self.assertIn(("MISSING_WORD", ("and", "finance", "a", "flagship", "device")), codes)
        # Inserted 'an iPhone 18' duplicates the adjacent phrase -> REPEATED_WORD; isolated 'really' is dropped
        self.assertIn(("REPEATED_WORD", ("an", "iphone", "18")), codes)
        self.assertFalse(any("really" in w for _, w in codes))
        # High-confidence substitution 'shift' -> 'lift' (0.97) is not reported as a stumble
        self.assertFalse(any("shift" in w for _, w in codes))
        self.assertFalse(any(c in ("ABNORMAL_PAUSE", "UNVERIFIED_WORD") for c, _ in codes))


    def _phrase_audio(self, words_with_gaps, sr=16000):
        """Builds a tone-per-word waveform; each entry is (word, duration, gap_after)."""
        t = 0.10
        chunks = [np.zeros(int(0.10 * sr), dtype=np.float32)]
        asr_words = []
        for k, (word, dur, gap) in enumerate(words_with_gaps):
            tt = np.arange(int(dur * sr)) / sr
            chunks.append((0.25 * np.sin(2 * np.pi * (180.0 + 15 * k) * tt)).astype(np.float32))
            asr_words.append({"word": " " + word, "startSec": round(t, 3), "endSec": round(t + dur, 3), "probability": 0.98})
            t += dur
            if gap > 0:
                chunks.append(np.zeros(int(gap * sr), dtype=np.float32))
                t += gap
        chunks.append(np.zeros(int(0.2 * sr), dtype=np.float32))
        return np.concatenate(chunks), sr, asr_words

    def test_v360_phrase_internal_pause_vietnamese_example(self):
        # 'hôm nay / tôi đi chợ' is natural phrasing; 'hôm nay tôi đi / chợ' splits a verb from its complement.
        text = "Hôm nay tôi đi chợ."
        ok_audio, sr, ok_words = self._phrase_audio(
            [("Hôm", 0.2, 0.0), ("nay", 0.2, 0.40), ("tôi", 0.2, 0.0), ("đi", 0.2, 0.0), ("chợ", 0.25, 0.0)]
        )
        self.assertEqual(audio_quality.detect_phrase_internal_pauses(text, ok_words, ok_audio, sr), [])

        bad_audio, sr, bad_words = self._phrase_audio(
            [("Hôm", 0.2, 0.0), ("nay", 0.2, 0.0), ("tôi", 0.2, 0.0), ("đi", 0.2, 0.40), ("chợ", 0.25, 0.0)]
        )
        issues = audio_quality.detect_phrase_internal_pauses(text, bad_words, bad_audio, sr)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues[0]["words"], ["đi", "chợ"])
        self.assertEqual(issues[0]["pauseContext"], "phrase_internal")

    def test_v360_phrase_internal_pause_english_scope(self):
        text = "Actuators control the landing gear below forty knots."
        # Pause after determiner 'the' -> flagged
        audio, sr, words = self._phrase_audio(
            [("Actuators", 0.4, 0.0), ("control", 0.3, 0.0), ("the", 0.12, 0.40), ("landing", 0.3, 0.0),
             ("gear", 0.25, 0.0), ("below", 0.25, 0.0), ("forty", 0.25, 0.0), ("knots.", 0.3, 0.0)]
        )
        issues = audio_quality.detect_phrase_internal_pauses(text, words, audio, sr)
        self.assertEqual([i["words"] for i in issues], [["the", "landing"]])
        # Pause between subject and verb (natural constituent boundary) -> not flagged
        audio, sr, words = self._phrase_audio(
            [("Actuators", 0.4, 0.40), ("control", 0.3, 0.0), ("the", 0.12, 0.0), ("landing", 0.3, 0.0),
             ("gear", 0.25, 0.0), ("below", 0.25, 0.0), ("forty", 0.25, 0.0), ("knots.", 0.3, 0.0)]
        )
        self.assertEqual(audio_quality.detect_phrase_internal_pauses(text, words, audio, sr), [])
        # Pause next to a number ('below | forty') is outside scope (number reading is not checked)
        audio, sr, words = self._phrase_audio(
            [("Actuators", 0.4, 0.0), ("control", 0.3, 0.0), ("the", 0.12, 0.0), ("landing", 0.3, 0.0),
             ("gear", 0.25, 0.0), ("below", 0.25, 0.40), ("forty", 0.25, 0.0), ("knots.", 0.3, 0.0)]
        )
        self.assertEqual(audio_quality.detect_phrase_internal_pauses(text, words, audio, sr), [])
        # Short hesitation (0.15s) after a head word stays below the threshold
        audio, sr, words = self._phrase_audio(
            [("Actuators", 0.4, 0.0), ("control", 0.3, 0.0), ("the", 0.12, 0.15), ("landing", 0.3, 0.0),
             ("gear", 0.25, 0.0), ("below", 0.25, 0.0), ("forty", 0.25, 0.0), ("knots.", 0.3, 0.0)]
        )
        self.assertEqual(audio_quality.detect_phrase_internal_pauses(text, words, audio, sr), [])
        # 'from above | with' : a pause before a new prepositional phrase is natural phrasing
        text2 = "Robots drop parts straight down from above with total freedom."
        audio, sr, words = self._phrase_audio(
            [("Robots", 0.3, 0.0), ("drop", 0.2, 0.0), ("parts", 0.25, 0.0), ("straight", 0.25, 0.0),
             ("down", 0.2, 0.0), ("from", 0.15, 0.0), ("above", 0.25, 0.40), ("with", 0.15, 0.0),
             ("total", 0.25, 0.0), ("freedom.", 0.3, 0.0)]
        )
        self.assertEqual(audio_quality.detect_phrase_internal_pauses(text2, words, audio, sr), [])

    def test_v360_reducer_drops_number_findings_and_legacy_pauses(self):
        asr_words = [{"word": " DALF's", "startSec": 1.0, "endSec": 1.5, "probability": 0.6}]
        issues = [
            {"severity": "warning", "code": "SUSPECTED_MISPRONUNCIATION", "message": "m", "words": ["eighty", "dalfs"], "timeRange": [1.0, 1.5]},
            {"severity": "warning", "code": "MISSING_WORD", "message": "m", "words": ["point"], "timeRange": [2.0, 2.0]},
            {"severity": "warning", "code": "ABNORMAL_PAUSE", "message": "p", "words": ["the", "earth"], "timeRange": [3.0, 3.3], "pauseContext": "tight_determiner"},
            {"severity": "warning", "code": "ABNORMAL_PAUSE", "message": "p", "words": ["the", "earth"], "timeRange": [3.0, 3.3], "pauseContext": "phrase_internal"},
        ]
        core = audio_quality._reduce_to_core_defects(issues, asr_words)
        self.assertEqual([(i["code"], i.get("pauseContext")) for i in core], [("ABNORMAL_PAUSE", "phrase_internal")])


    def test_v370_misplaced_comma_pause(self):
        # TTS moved the comma pause one word early: "Every single | month, seventy dollars"
        text = "Every single month, seventy dollars vanish."
        bad_audio, sr, bad_words = self._phrase_audio(
            [("Every", 0.30, 0.0), ("single", 0.30, 0.08), ("month,", 0.30, 0.0),
             ("$70", 0.35, 0.0), ("dollars", 0.30, 0.0), ("vanish.", 0.35, 0.0)]
        )
        issues = audio_quality.detect_misplaced_punctuation_pauses(text, bad_words, bad_audio, sr)
        self.assertEqual(len(issues), 1, issues)
        self.assertEqual(issues[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues[0]["pauseContext"], "misplaced_pause")
        self.assertEqual(issues[0]["words"], ["single", "month"])

        # Correct reading: no break before 'month', normal pause at the comma -> nothing reported
        ok_audio, sr, ok_words = self._phrase_audio(
            [("Every", 0.30, 0.0), ("single", 0.30, 0.0), ("month,", 0.30, 0.25),
             ("$70", 0.35, 0.0), ("dollars", 0.30, 0.0), ("vanish.", 0.35, 0.0)]
        )
        self.assertEqual(audio_quality.detect_misplaced_punctuation_pauses(text, ok_words, ok_audio, sr), [])

        # A small gap before 'month' while the comma pause is still present is normal connected speech
        mixed_audio, sr, mixed_words = self._phrase_audio(
            [("Every", 0.30, 0.0), ("single", 0.30, 0.08), ("month,", 0.30, 0.25),
             ("$70", 0.35, 0.0), ("dollars", 0.30, 0.0), ("vanish.", 0.35, 0.0)]
        )
        self.assertEqual(audio_quality.detect_misplaced_punctuation_pauses(text, mixed_words, mixed_audio, sr), [])

        # Comma read through without any earlier break: not a misplaced pause (not reported)
        flat_audio, sr, flat_words = self._phrase_audio(
            [("Every", 0.30, 0.0), ("single", 0.30, 0.0), ("month,", 0.30, 0.0),
             ("$70", 0.35, 0.0), ("dollars", 0.30, 0.0), ("vanish.", 0.35, 0.0)]
        )
        self.assertEqual(audio_quality.detect_misplaced_punctuation_pauses(text, flat_words, flat_audio, sr), [])

        # The core-scope reducer keeps misplaced-pause findings
        core = audio_quality._reduce_to_core_defects(issues, bad_words)
        self.assertEqual([i.get("pauseContext") for i in core], ["misplaced_pause"])

    def test_v380_phrase_internal_pause_temporal_prepositions_and_tight_modifier_noun(self):
        # 1. Temporal preposition 'after | Tesla's' must not be split
        text_after = "For six straight years after Tesla's presentation."
        bad_after, sr, words_after = self._phrase_audio(
            [("For", 0.20, 0.0), ("six", 0.25, 0.0), ("straight", 0.25, 0.0), ("years", 0.25, 0.0),
             ("after", 0.22, 0.39), ("Tesla's", 0.35, 0.0), ("presentation.", 0.45, 0.0)]
        )
        issues_after = audio_quality.detect_phrase_internal_pauses(text_after, words_after, bad_after, sr)
        self.assertEqual([i["words"] for i in issues_after], [["after", "teslas"]])

        # 2. Tight PP modifier+noun 'at industrial | scale' with Whisper boundary shifted 0.12s early
        text_mod = "Machines are roaring at industrial scale today."
        bad_mod, sr, words_mod = self._phrase_audio(
            [("Machines", 0.30, 0.0), ("are", 0.15, 0.0), ("roaring", 0.30, 0.0), ("at", 0.15, 0.0),
             ("industrial", 0.36, 0.32), ("scale", 0.32, 0.0), ("today.", 0.30, 0.0)]
        )
        # Simulate Whisper placing the 'industrial'/'scale' boundary 120ms before the actual silence starts
        ind_idx = next(idx for idx, w in enumerate(words_mod) if "industrial" in w["word"])
        true_end = words_mod[ind_idx]["endSec"]
        words_mod[ind_idx]["endSec"] = round(true_end - 0.12, 3)
        words_mod[ind_idx + 1]["startSec"] = round(true_end - 0.12, 3)
        issues_mod = audio_quality.detect_phrase_internal_pauses(text_mod, words_mod, bad_mod, sr)
        self.assertEqual([i["words"] for i in issues_mod], [["industrial", "scale"]])

        # 3. Natural phrasing pauses must NOT be flagged:
        #    - 'pulled off | behind closed doors' (pause before preposition opener 'behind')
        #    - 'and rival executives | mocked the cell' (pause between plural subject and finite verb)
        text_ok1 = "Tesla just pulled off behind closed doors."
        ok1_audio, sr, ok1_words = self._phrase_audio(
            [("Tesla", 0.28, 0.0), ("just", 0.20, 0.0), ("pulled", 0.25, 0.0), ("off", 0.22, 0.41),
             ("behind", 0.25, 0.0), ("closed", 0.25, 0.0), ("doors.", 0.30, 0.0)]
        )
        self.assertEqual(audio_quality.detect_phrase_internal_pauses(text_ok1, ok1_words, ok1_audio, sr), [])

        text_ok2 = "Pundits and rival executives mocked the cell."
        ok2_audio, sr, ok2_words = self._phrase_audio(
            [("Pundits", 0.30, 0.0), ("and", 0.15, 0.0), ("rival", 0.25, 0.0), ("executives", 0.38, 0.49),
             ("mocked", 0.28, 0.0), ("the", 0.14, 0.0), ("cell.", 0.28, 0.0)]
        )
        self.assertEqual(audio_quality.detect_phrase_internal_pauses(text_ok2, ok2_words, ok2_audio, sr), [])

    def test_v380_verify_whisper_smoothed_stutters_catches_double_burst_and_garble_without_fp(self):
        sr = 16000

        class _FakeWord:
            def __init__(self, word: str, probability: float):
                self.word = word
                self.probability = probability

        class _FakeSeg:
            def __init__(self, words):
                self.words = words

        class _QueuedSliceWhisper:
            def __init__(self, responses):
                self._responses = list(responses)
                self.calls = 0

            def transcribe(self, *_args, **_kwargs):
                words = self._responses[self.calls] if self.calls < len(self._responses) else []
                self.calls += 1
                return [_FakeSeg([_FakeWord(w, p) for w, p in words])], None

        # Case A: Single-syllable double-burst stutter ('The da— day' smoothed by full-sentence ASR to 'day')
        t_burst1 = np.arange(int(0.12 * sr)) / sr
        t_burst2 = np.arange(int(0.22 * sr)) / sr
        harmonic1 = (0.28 * np.sin(2 * np.pi * 220.0 * t_burst1) + 0.14 * np.sin(2 * np.pi * 660.0 * t_burst1)).astype(np.float32)
        harmonic2 = (0.30 * np.sin(2 * np.pi * 220.0 * t_burst2) + 0.15 * np.sin(2 * np.pi * 660.0 * t_burst2)).astype(np.float32)
        wave_a = np.concatenate([
            np.zeros(int(0.10 * sr), dtype=np.float32),
            0.22 * np.sin(2 * np.pi * 180.0 * (np.arange(int(0.16 * sr)) / sr)).astype(np.float32),  # 'The'
            np.zeros(int(0.04 * sr), dtype=np.float32),
            harmonic1,  # 'da-'
            np.zeros(int(0.16 * sr), dtype=np.float32),  # stutter valley
            harmonic2,  # 'day'
            np.zeros(int(0.04 * sr), dtype=np.float32),
            0.22 * np.sin(2 * np.pi * 200.0 * (np.arange(int(0.30 * sr)) / sr)).astype(np.float32),  # 'expires'
            np.zeros(int(0.15 * sr), dtype=np.float32),
        ])
        asr_a = [
            {"word": " The", "startSec": 0.10, "endSec": 0.26, "probability": 0.99},
            {"word": " day", "startSec": 0.30, "endSec": 0.80, "probability": 0.91},
            {"word": " expires.", "startSec": 0.84, "endSec": 1.14, "probability": 0.99},
        ]
        model_a = _QueuedSliceWhisper([[(" Da", 0.27), ("-day", 0.53)]])
        issues_a = audio_quality.verify_whisper_smoothed_stutters(
            "The day expires.", asr_a, wave_a, sr, model_a, language="en", slice_budget=[3]
        )
        self.assertEqual(len(issues_a), 1, issues_a)
        self.assertEqual(issues_a[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(issues_a[0]["words"], ["day"])

        # Case B: Moderate-confidence glottal-cut garble ("Tesla's" -> "test lists") flagged,
        # while low-confidence clean word ("Battery" after "2020" -> neighbor bleed "20" + "battery") is cleared!
        tone_ok = lambda dur, f: (0.25 * np.sin(2 * np.pi * f * (np.arange(int(dur * sr)) / sr))).astype(np.float32)
        tesla_part1 = tone_ok(0.26, 210.0)
        tesla_cut = np.zeros(int(0.09 * sr), dtype=np.float32)  # 90ms glottal cut inside word
        tesla_part2 = tone_ok(0.28, 240.0)
        wave_b = np.concatenate([
            np.zeros(int(0.10 * sr), dtype=np.float32),
            tone_ok(0.22, 180.0),                         # 'after' [0.10..0.32]
            np.zeros(int(0.05 * sr), dtype=np.float32),
            tesla_part1, tesla_cut, tesla_part2,          # "Tesla's" [0.37..1.00]
            np.zeros(int(0.04 * sr), dtype=np.float32),
            tone_ok(0.36, 195.0),                         # '2020' [1.04..1.40]
            np.zeros(int(0.03 * sr), dtype=np.float32),
            tone_ok(0.42, 215.0),                         # 'Battery' [1.43..1.85]
            np.zeros(int(0.04 * sr), dtype=np.float32),
            tone_ok(0.28, 185.0),                         # 'Day.' [1.89..2.17]
            np.zeros(int(0.15 * sr), dtype=np.float32),
        ])
        asr_b = [
            {"word": " after", "startSec": 0.10, "endSec": 0.32, "probability": 0.98},
            {"word": " Tesla's", "startSec": 0.37, "endSec": 1.00, "probability": 0.73},
            {"word": " 2020", "startSec": 1.04, "endSec": 1.40, "probability": 0.97},
            {"word": " Battery", "startSec": 1.43, "endSec": 1.85, "probability": 0.13},
            {"word": " Day.", "startSec": 1.89, "endSec": 2.17, "probability": 0.99},
        ]
        # Candidate priority sorts by (trigger_a, probability), so 'Battery' (p=0.13) runs first, then "Tesla's" (p=0.73)
        model_b = _QueuedSliceWhisper([
            [(" 20", 0.91), (" battery", 0.75)],
            [(" test", 0.62), (" lists", 0.78)],
        ])
        issues_b = audio_quality.verify_whisper_smoothed_stutters(
            "after Tesla's 2020 Battery Day.", asr_b, wave_b, sr, model_b, language="en", slice_budget=[4]
        )
        self.assertEqual(model_b.calls, 2)
        self.assertEqual([i["words"] for i in issues_b], [["teslas"]])

    def test_v390_triple_a_acronym_and_embedded_clause_pause_precision(self):
        # 1. 'Triple A' in script vs 'AAA' in Whisper ASR must align cleanly with zero false MISSING_WORD
        text = (
            "Compare thirty cents a mile against Triple A data showing "
            "the average American already spends over seventy five cents per mile "
            "just owning a personal car."
        )
        audio, sr, asr_words = self._phrase_audio([
            ("Compare", 0.32, 0.0),
            ("30", 0.25, 0.0),
            ("cents", 0.25, 0.0),
            ("a", 0.12, 0.0),
            ("mile", 0.25, 0.0),
            ("against", 0.28, 0.0),
            ("AAA", 0.32, 0.0),
            ("data", 0.30, 0.0),
            ("showing", 0.30, 0.37),   # awkward mid-clause break #1: 'showing | the'
            ("the", 0.14, 0.0),
            ("average", 0.30, 0.0),
            ("American", 0.36, 0.44),  # awkward embedded-clause subject-predicate break #2: 'American | already'
            ("already", 0.32, 0.0),
            ("spends", 0.30, 0.0),
            ("over", 0.25, 0.0),
            ("75", 0.32, 0.0),
            ("cents", 0.28, 0.0),
            ("per", 0.18, 0.0),
            ("mile", 0.28, 0.38),      # natural post-clause breath before 'just owning a personal car' -> NOT flagged
            ("just", 0.26, 0.0),
            ("owning", 0.28, 0.0),
            ("a", 0.12, 0.0),
            ("personal", 0.30, 0.0),
            ("car.", 0.32, 0.0),
        ])
        align_issues = audio_quality.analyze_word_alignment_issues(
            text, asr_words, language="en", audio_data=audio, sample_rate=sr, core_scope=True
        )
        core_issues = audio_quality._reduce_to_core_defects(align_issues, asr_words)
        self.assertEqual(
            [i for i in core_issues if i["code"] == "MISSING_WORD"],
            [],
            f"Triple A vs AAA should not trigger MISSING_WORD: {core_issues}",
        )

        # 2. Phrase-internal pause check must catch BOTH 'showing | the' and 'American | already'
        #    while NOT falsely flagging 'mile | just'
        pause_issues = audio_quality.detect_phrase_internal_pauses(text, asr_words, audio, sr)
        self.assertEqual(
            [i["words"] for i in pause_issues],
            [["showing", "the"], ["american", "already"]],
            f"Expected exact awkward pauses without 'mile just' false positive: {pause_issues}",
        )

        # 3. Guard: 'per kilowatt | hour' (true multi-word unit) MUST still be caught,
        #    hyphenated 'Triple-A' <-> 'AAA' and reverse 'AAA' <-> 'Triple A' align cleanly,
        #    and Vietnamese 'rằng | người' complementizer split is caught.
        unit_text = "Batteries cost fifty dollars per kilowatt hour today."
        unit_audio, sr, unit_words = self._phrase_audio([
            ("Batteries", 0.30, 0.0), ("cost", 0.25, 0.0), ("50", 0.25, 0.0), ("dollars", 0.28, 0.0),
            ("per", 0.16, 0.0), ("kilowatt", 0.32, 0.36), ("hour", 0.28, 0.0), ("today.", 0.30, 0.0),
        ])
        unit_pauses = audio_quality.detect_phrase_internal_pauses(unit_text, unit_words, unit_audio, sr)
        self.assertEqual([i["words"] for i in unit_pauses], [["kilowatt", "hour"]])

        hyph_audio, sr, hyph_asr = self._phrase_audio([
            ("New", 0.22, 0.0), ("AAA", 0.30, 0.0), ("ratings", 0.30, 0.0),
        ])
        hyph_issues = audio_quality._reduce_to_core_defects(
            audio_quality.analyze_word_alignment_issues(
                "New Triple-A ratings", hyph_asr, language="en", audio_data=hyph_audio, sample_rate=sr, core_scope=True
            ),
            hyph_asr,
        )
        self.assertEqual(hyph_issues, [])

        vi_text = "Báo cáo cho thấy rằng người dùng rất hài lòng."
        vi_audio, sr, vi_words = self._phrase_audio([
            ("Báo", 0.22, 0.0), ("cáo", 0.22, 0.0), ("cho", 0.20, 0.0), ("thấy", 0.24, 0.0),
            ("rằng", 0.22, 0.38), ("người", 0.24, 0.0), ("dùng", 0.24, 0.0),
            ("rất", 0.20, 0.0), ("hài", 0.22, 0.0), ("lòng.", 0.26, 0.0),
        ])
        vi_pauses = audio_quality.detect_phrase_internal_pauses(vi_text, vi_words, vi_audio, sr)
        self.assertEqual([i["words"] for i in vi_pauses], [["rằng", "người"]])

    def test_v400_reanchor_eliminates_large_v3_left_shift_false_pauses(self):
        sr = 16000
        tone = lambda dur, f=210.0: (0.25 * np.sin(2 * np.pi * f * (np.arange(int(round(dur * sr))) / sr))).astype(np.float32)
        sil = lambda dur: np.zeros(int(round(dur * sr)), dtype=np.float32)

        # 1. Segment 17 reproduction: natural pause BEFORE 'and' (after 'months'), zero pause between 'and' and 'face',
        #    with Whisper Large V3 systematic -170ms..-300ms left-shifted word timestamps.
        text_17 = "fourteen months and face a repair bill."
        wave_17 = np.concatenate([
            sil(0.10),
            tone(0.35, 190.0),  # 'fourteen' [0.10..0.45]
            tone(0.58, 200.0),  # 'months'   [0.45..1.03]
            sil(0.43),          # natural breath BEFORE 'and' [1.03..1.46]
            tone(0.14, 215.0),  # 'and'      [1.46..1.60]
            tone(0.29, 225.0),  # 'face'     [1.60..1.89]
            tone(0.10, 205.0),  # 'a'        [1.89..1.99]
            tone(0.32, 210.0),  # 'repair'   [1.99..2.31]
            tone(0.34, 195.0),  # 'bill.'    [2.31..2.65]
            sil(0.15),
        ])
        v3_words_17 = [
            {"word": " fourteen", "startSec": 0.02, "endSec": 0.29, "probability": 0.99},
            {"word": " months", "startSec": 0.29, "endSec": 0.73, "probability": 0.99},
            {"word": " and", "startSec": 0.73, "endSec": 1.43, "probability": 0.98},
            {"word": " face", "startSec": 1.43, "endSec": 1.77, "probability": 0.99},
            {"word": " a", "startSec": 1.77, "endSec": 1.88, "probability": 0.99},
            {"word": " repair", "startSec": 1.88, "endSec": 2.18, "probability": 0.99},
            {"word": " bill.", "startSec": 2.18, "endSec": 2.48, "probability": 0.99},
        ]
        reanchored_17 = audio_quality.reanchor_asr_word_timestamps(v3_words_17, wave_17, sr, text=text_17)
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(text_17, reanchored_17, wave_17, sr),
            [],
        )

        # 2. Segment 16 reproduction: 'components, [360ms] custom actuators, [70ms] and delicate'
        #    with Whisper Large V3 left-shifted timestamps.
        text_16 = "components, custom actuators, and delicate sensors."
        wave_16 = np.concatenate([
            sil(0.10),
            tone(0.64, 195.0),  # 'components,' [0.10..0.74]
            sil(0.36),          # comma 1 pause [0.74..1.10]
            tone(0.32, 210.0),  # 'custom'      [1.10..1.42]
            tone(0.80, 220.0),  # 'actuators,'  [1.42..2.22]
            sil(0.07),          # comma 2 pause [2.22..2.29]
            tone(0.13, 205.0),  # 'and'         [2.29..2.42]
            tone(0.38, 215.0),  # 'delicate'    [2.42..2.80]
            tone(0.42, 195.0),  # 'sensors.'    [2.80..3.22]
            sil(0.15),
        ])
        v3_words_16 = [
            {"word": " components,", "startSec": 0.02, "endSec": 0.32, "probability": 0.99},
            {"word": " custom", "startSec": 0.72, "endSec": 1.32, "probability": 0.99},
            {"word": " actuators,", "startSec": 1.32, "endSec": 2.04, "probability": 0.99},
            {"word": " and", "startSec": 2.12, "endSec": 2.34, "probability": 0.98},
            {"word": " delicate", "startSec": 2.34, "endSec": 2.68, "probability": 0.99},
            {"word": " sensors.", "startSec": 2.68, "endSec": 3.04, "probability": 0.99},
        ]
        reanchored_16 = audio_quality.reanchor_asr_word_timestamps(v3_words_16, wave_16, sr, text=text_16)
        self.assertEqual(
            audio_quality.detect_misplaced_punctuation_pauses(text_16, reanchored_16, wave_16, sr),
            [],
        )

        # 3. Counter-test: REAL illegal pause AFTER 'and' ('months and | [430ms] | face') with V3 left-shift MUST still warn!
        wave_bad = np.concatenate([
            sil(0.10),
            tone(0.55, 200.0),  # 'months' [0.10..0.65]
            tone(0.18, 215.0),  # 'and'    [0.65..0.83]
            sil(0.43),          # ILLEGAL pause AFTER 'and' [0.83..1.26]
            tone(0.32, 225.0),  # 'face'   [1.26..1.58]
            tone(0.35, 195.0),  # 'bill.'  [1.58..1.93]
            sil(0.15),
        ])
        v3_words_bad = [
            {"word": " months", "startSec": 0.04, "endSec": 0.50, "probability": 0.99},
            {"word": " and", "startSec": 0.50, "endSec": 0.68, "probability": 0.98},
            {"word": " face", "startSec": 0.68, "endSec": 1.44, "probability": 0.99},
            {"word": " bill.", "startSec": 1.44, "endSec": 1.78, "probability": 0.99},
        ]
        reanchored_bad = audio_quality.reanchor_asr_word_timestamps(v3_words_bad, wave_bad, sr, text="months and face bill.")
        bad_issues = audio_quality.detect_phrase_internal_pauses("months and face bill.", reanchored_bad, wave_bad, sr)
        self.assertEqual([i["words"] for i in bad_issues], [["and", "face"]])

    def test_v400_skipped_clause_comma_caught_without_false_positive_on_list_comma(self):
        # 1. Rushed clause-dividing comma (0ms pause between two full clauses) -> caught as skipped_comma
        rushed_text = "When stiff knees make hauling laundry impossible, families face a brutal financial trap."
        rushed_audio, sr, rushed_words = self._phrase_audio([
            ("When", 0.20, 0.0), ("stiff", 0.22, 0.0), ("knees", 0.24, 0.0), ("make", 0.20, 0.0),
            ("hauling", 0.26, 0.0), ("laundry", 0.28, 0.0), ("impossible,", 0.36, 0.0),
            ("families", 0.28, 0.0), ("face", 0.22, 0.0), ("a", 0.10, 0.0),
            ("brutal", 0.24, 0.0), ("financial", 0.30, 0.0), ("trap.", 0.28, 0.0),
        ])
        skipped = audio_quality.detect_skipped_clause_pauses(rushed_text, rushed_words, rushed_audio, sr)
        self.assertEqual(len(skipped), 1, skipped)
        self.assertEqual(skipped[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(skipped[0]["pauseContext"], "skipped_comma")
        self.assertEqual(skipped[0]["words"], ["impossible", "families"])

        # Same sentence with a normal 180ms comma pause -> 0 warnings
        ok_audio, sr, ok_words = self._phrase_audio([
            ("When", 0.20, 0.0), ("stiff", 0.22, 0.0), ("knees", 0.24, 0.0), ("make", 0.20, 0.0),
            ("hauling", 0.26, 0.0), ("laundry", 0.28, 0.0), ("impossible,", 0.36, 0.18),
            ("families", 0.28, 0.0), ("face", 0.22, 0.0), ("a", 0.10, 0.0),
            ("brutal", 0.24, 0.0), ("financial", 0.30, 0.0), ("trap.", 0.28, 0.0),
        ])
        self.assertEqual(audio_quality.detect_skipped_clause_pauses(rushed_text, ok_words, ok_audio, sr), [])

        # Same sentence with a 120ms breathy pause (RMS ~0.015, above absolute 0.012 floor) -> 0 warnings
        breathy_audio = ok_audio.copy()
        b_s = int(ok_words[6]["endSec"] * sr)
        b_e = int(ok_words[7]["startSec"] * sr)
        t_br = np.arange(max(0, b_e - b_s)) / sr
        breathy_audio[b_s:b_e] = (0.016 * np.sin(2 * np.pi * 140.0 * t_br)).astype(np.float32)
        breathy_words = [dict(w) for w in ok_words]
        breathy_words[6]["endSec"] = breathy_words[7]["startSec"]  # Even if ASR stretches e1 to s2
        self.assertEqual(audio_quality.detect_skipped_clause_pauses(rushed_text, breathy_words, breathy_audio, sr), [])

        # Oxford comma ', and' with light 60ms micro-break -> 0 warnings
        list_text = "Optimus packs components, custom actuators, and delicate sensors inside."
        list_audio, sr, list_words = self._phrase_audio([
            ("Optimus", 0.30, 0.0), ("packs", 0.24, 0.0), ("components,", 0.34, 0.22),
            ("custom", 0.24, 0.0), ("actuators,", 0.36, 0.06), ("and", 0.14, 0.0),
            ("delicate", 0.28, 0.0), ("sensors", 0.28, 0.0), ("inside.", 0.28, 0.0),
        ])
        self.assertEqual(audio_quality.detect_skipped_clause_pauses(list_text, list_words, list_audio, sr), [])

    def test_v400_homophones_compound_splits_and_vi_en_code_switching_no_false_alarm(self):
        # 1. English homophones with different initial letters ('whole'/'hole', 'one'/'won', 'suite'/'sweet', 'hour'/'our')
        self.assertTrue(audio_quality.are_words_equivalent("whole", "hole"))
        self.assertTrue(audio_quality.are_words_equivalent("suite", "sweet"))
        self.assertTrue(audio_quality.are_words_equivalent("leased", "least"))
        self.assertTrue(audio_quality.are_words_equivalent("hour", "our"))
        self.assertTrue(audio_quality.are_words_equivalent("raiding", "rating"))
        self.assertTrue(audio_quality.are_words_equivalent("medal", "metal"))
        self.assertFalse(audio_quality.are_words_equivalent("ship", "shop"))
        self.assertFalse(audio_quality.are_words_equivalent("bàn", "bán"))

        # 2. Open vs closed compound words ('all right' <-> 'alright', 'first hand' <-> 'firsthand')
        comp_audio, sr, comp_asr = self._phrase_audio([
            ("Everything", 0.28, 0.0), ("is", 0.14, 0.0), ("alright", 0.34, 0.0),
            ("when", 0.18, 0.0), ("seen", 0.22, 0.0), ("firsthand.", 0.38, 0.0),
        ])
        comp_issues = audio_quality._reduce_to_core_defects(
            audio_quality.analyze_word_alignment_issues(
                "Everything is all right when seen first hand.",
                comp_asr, language="en", audio_data=comp_audio, sample_rate=sr, core_scope=True,
            ),
            comp_asr,
        )
        self.assertEqual(comp_issues, [])

        # 3. Vietnamese-English code-switching ('sale'->'xêu', 'voucher'->'vao chờ', 'livestream'->'lai chim', 'setup'->'sét ấp')
        vi_audio, sr, vi_asr = self._phrase_audio([
            ("Săn", 0.22, 0.0), ("xêu", 0.24, 0.0), ("áp", 0.20, 0.0), ("mã", 0.20, 0.0),
            ("vao", 0.20, 0.0), ("chờ", 0.22, 0.0), ("khi", 0.18, 0.0), ("sét", 0.20, 0.0),
            ("ấp", 0.20, 0.0), ("lai", 0.22, 0.0), ("chim.", 0.24, 0.0),
        ])
        vi_issues = audio_quality._reduce_to_core_defects(
            audio_quality.analyze_word_alignment_issues(
                "Săn sale áp mã voucher khi setup livestream.",
                vi_asr, language="vi", audio_data=vi_audio, sample_rate=sr, core_scope=True,
            ),
            vi_asr,
        )
        self.assertEqual(vi_issues, [])

    def test_v400_lexicon_guided_arbitration_clears_asr_mishearing_keeps_real_garble(self):
        from types import SimpleNamespace

        class LexiconMockModel:
            def __init__(self, reply_word: str, reply_prob: float):
                self.reply_word = reply_word
                self.reply_prob = reply_prob
                self.last_hotwords = None

            def transcribe(self, _path, **kwargs):
                self.last_hotwords = kwargs.get("hotwords")
                w = SimpleNamespace(word=" " + self.reply_word, start=0.18, end=0.52, probability=self.reply_prob)
                return [SimpleNamespace(text=self.reply_word, words=[w])], None

        # Case A: Clean waveform on 'chisel', primary ASR misheard 'sizzle' (prob=0.58), lexicon-guided slice confirms 'chisel' (prob=0.93) -> PASS
        audio_ok, sr, asr_ok = self._phrase_audio([
            ("At", 0.14, 0.0), ("the", 0.12, 0.0), ("sizzle", 0.36, 0.0), ("workshop.", 0.42, 0.0),
        ])
        asr_ok[2]["probability"] = 0.58
        mock_ok = LexiconMockModel("chisel", 0.93)
        raw_ok = audio_quality.analyze_word_alignment_issues(
            "At the chisel workshop.", asr_ok, language="en", audio_data=audio_ok, sample_rate=sr,
            whisper_model=mock_ok, slice_budget=[2], core_scope=True,
        )
        self.assertEqual(audio_quality._reduce_to_core_defects(raw_ok, asr_ok), [])
        self.assertIn("chisel", str(mock_ok.last_hotwords or ""))

        # Case B: Real mispronunciation 'Tesla' spoken as 'Tessa' (prob=0.62), lexicon-guided slice still hears 'Tessa' -> WARNING kept!
        audio_bad, sr, asr_bad = self._phrase_audio([
            ("Buying", 0.24, 0.0), ("Tessa", 0.34, 0.0), ("cars.", 0.30, 0.0),
        ])
        asr_bad[1]["probability"] = 0.62
        mock_bad = LexiconMockModel("Tessa", 0.88)
        raw_bad = audio_quality.analyze_word_alignment_issues(
            "Buying Tesla cars.", asr_bad, language="en", audio_data=audio_bad, sample_rate=sr,
            whisper_model=mock_bad, slice_budget=[2], core_scope=True,
        )
        kept_bad = audio_quality._reduce_to_core_defects(raw_bad, asr_bad)
        self.assertEqual(len(kept_bad), 1, kept_bad)
        self.assertEqual(kept_bad[0]["code"], "SUSPECTED_STUTTER")

    def test_v400_short_word_smoothed_repeat_caught_and_hallucination_repeat_ignored(self):
        from types import SimpleNamespace

        class RepeatSliceModel:
            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=" in", start=0.18, end=0.34, probability=0.92),
                    SimpleNamespace(word=" in", start=0.41, end=0.58, probability=0.94),
                ]
                return [SimpleNamespace(text="in in", words=words)], None

        sr = 16000
        t_b = np.arange(int(0.16 * sr)) / sr
        burst = (0.28 * np.sin(2 * np.pi * 210.0 * t_b) + 0.12 * np.sin(2 * np.pi * 630.0 * t_b)).astype(np.float32)
        wave_rep = np.concatenate([
            np.zeros(int(0.10 * sr), dtype=np.float32),
            0.22 * np.sin(2 * np.pi * 185.0 * (np.arange(int(0.24 * sr)) / sr)).astype(np.float32),  # 'live'
            np.zeros(int(0.03 * sr), dtype=np.float32),
            burst,                                          # 'in' #1
            np.zeros(int(0.07 * sr), dtype=np.float32),     # 70ms valley
            burst,                                          # 'in' #2
            np.zeros(int(0.03 * sr), dtype=np.float32),
            0.22 * np.sin(2 * np.pi * 200.0 * (np.arange(int(0.32 * sr)) / sr)).astype(np.float32),  # 'peace.'
            np.zeros(int(0.15 * sr), dtype=np.float32),
        ])
        asr_rep = [
            {"word": " live", "startSec": 0.10, "endSec": 0.34, "probability": 0.99},
            {"word": " in", "startSec": 0.37, "endSec": 0.76, "probability": 0.89},
            {"word": " peace.", "startSec": 0.79, "endSec": 1.11, "probability": 0.99},
        ]
        rep_issues = audio_quality.verify_whisper_smoothed_stutters(
            "live in peace.", asr_rep, wave_rep, sr, RepeatSliceModel(), language="en", slice_budget=[2]
        )
        self.assertEqual(len(rep_issues), 1, rep_issues)
        self.assertEqual(rep_issues[0]["code"], "REPEATED_WORD")
        self.assertEqual(rep_issues[0]["words"], ["in"])

        # Low-probability silent hallucination duplicate 'the' (p=0.20, 40ms in dead silence) -> ignored
        clean_wave, sr, clean_asr = self._phrase_audio([
            ("Open", 0.26, 0.20), ("the", 0.14, 0.0), ("door.", 0.30, 0.0),
        ])
        hallucinated_asr = [
            clean_asr[0],
            {"word": " the", "startSec": 0.40, "endSec": 0.44, "probability": 0.20},  # inside the 0.20s silence gap!
            clean_asr[1],
            clean_asr[2],
        ]
        hal_issues = audio_quality._reduce_to_core_defects(
            audio_quality.analyze_word_alignment_issues(
                "Open the door.", hallucinated_asr, language="en", audio_data=clean_wave, sample_rate=sr, core_scope=True
            ),
            hallucinated_asr,
        )
        self.assertEqual(hal_issues, [])

    def test_v400_shuffled_hotwords_extracts_proper_nouns_without_sentence_order(self):
        hw = audio_quality.extract_qc_vocabulary_hotwords(
            "Then at the Baron Investment Conference, Elon Musk showed Optimus electromechanical actuators.",
            language="en",
        )
        self.assertIn("Baron", hw)
        self.assertIn("Optimus", hw)
        self.assertIn("electromechanical", hw)
        self.assertIn("actuators", hw)
        self.assertNotIn(" the ", f" {hw} ")
        self.assertNotIn("Baron Investment Conference", hw)

    def test_v400_short_word_before_punctuation_pause_never_blames_preceding_preposition(self):
        # Regression: 'about it: rent the robot.' where 'it' is 55ms followed by a 0.72s colon pause.
        # Previously _boundary_silence_run_sec had touch_hi = start2 + 0.06 > end2, grabbing the 0.72s
        # silence AFTER 'it:' and false-flagging 'about | it' as a phrase_internal ABNORMAL_PAUSE!
        wave, sr, asr_words = self._phrase_audio([
            ("Nobody", 0.28, 0.02),
            ("talks", 0.24, 0.02),
            ("honestly", 0.34, 0.02),
            ("about", 0.26, 0.04),
            ("it:", 0.055, 0.72),
            ("rent", 0.25, 0.02),
            ("the", 0.12, 0.02),
            ("robot.", 0.32, 0.0),
        ])
        issues = audio_quality.detect_phrase_internal_pauses(
            "Nobody talks honestly about it: rent the robot.", asr_words, wave, sr
        )
        self.assertEqual(issues, [])

        # Contrast: genuine 0.55s pause BETWEEN 'about' and 'it:' MUST STILL BE CAUGHT!
        wave_bad, sr_bad, asr_bad = self._phrase_audio([
            ("Nobody", 0.28, 0.02),
            ("talks", 0.24, 0.02),
            ("honestly", 0.34, 0.02),
            ("about", 0.26, 0.55),
            ("it:", 0.06, 0.40),
            ("rent", 0.25, 0.02),
            ("the", 0.12, 0.02),
            ("robot.", 0.32, 0.0),
        ])
        issues_bad = audio_quality.detect_phrase_internal_pauses(
            "Nobody talks honestly about it: rent the robot.", asr_bad, wave_bad, sr_bad
        )
        self.assertEqual([i["words"] for i in issues_bad], [["about", "it"]])

    def test_v400_stutter_verifier_ignores_large_v3_right_bleed_into_next_words(self):
        # Regression: Whisper Large V3 stretches 'rent' bbox [0.05..0.56] across 'the' and 'rob-'
        # in 'rent the robot.', so isolated slice hears 'Rent the rope'. Must NOT flag SUSPECTED_STUTTER!
        from types import SimpleNamespace

        wave, sr, _ = self._phrase_audio([
            ("rent", 0.22, 0.08),
            ("the", 0.09, 0.04),
            ("robot.", 0.30, 0.0),
        ])
        stretched_asr = [
            {"word": " rent", "startSec": 0.05, "endSec": 0.56, "probability": 0.96},
            {"word": " the", "startSec": 0.56, "endSec": 0.62, "probability": 0.98},
            {"word": " robot.", "startSec": 0.62, "endSec": 0.78, "probability": 0.99},
        ]

        class BleedSliceModel:
            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=" Rent", start=0.18, end=0.40, probability=0.95),
                    SimpleNamespace(word=" the", start=0.41, end=0.50, probability=0.95),
                    SimpleNamespace(word=" rope", start=0.51, end=0.68, probability=0.82),
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        issues = audio_quality.verify_whisper_smoothed_stutters(
            "rent the robot.", stretched_asr, wave, sr, BleedSliceModel(), language="en", slice_budget=[2]
        )
        self.assertEqual(issues, [])

    def test_v400_reanchor_tail_stretched_punctuated_word_snaps_after_not_before(self):
        # Regression: Whisper Turbo stretches `"it:"`'s trailing bbox across the 0.85s colon pause
        # right up to `"rent"` (`about [0.65..0.90], it: [0.90..1.90], rent [1.90..2.18]`).
        # `reanchor_asr_word_timestamps` must snap the 0.85s pause AFTER `"it:"` (`it: | rent`),
        # never BEFORE `"it:"` (`about | it`)!
        text = "Nobody talks honestly about it: rent the robot."
        wave, sr, true_asr = self._phrase_audio([
            ("Nobody", 0.24, 0.0),
            ("talks", 0.20, 0.0),
            ("honestly", 0.28, 0.0),
            ("about", 0.22, 0.0),
            ("it:", 0.14, 0.85),
            ("rent", 0.25, 0.02),
            ("the", 0.12, 0.02),
            ("robot.", 0.32, 0.0),
        ])
        tail_stretched_asr = [dict(w) for w in true_asr]
        # Stretch `it:` endSec right across the 0.85s colon silence up to `rent`'s startSec
        tail_stretched_asr[4]["endSec"] = tail_stretched_asr[5]["startSec"]

        reanchored = audio_quality.reanchor_asr_word_timestamps(
            tail_stretched_asr, wave, sr, text=text
        )
        issues = audio_quality.detect_phrase_internal_pauses(text, reanchored, wave, sr)
        self.assertEqual(issues, [], f"Expected 0 false pause issues after re-anchoring tail-stretched 'it:', got {issues}")
        self.assertGreaterEqual(
            reanchored[5]["startSec"] - reanchored[4]["endSec"],
            0.78,
            f"Expected >=0.78s snapped pause between 'it:' and 'rent', got {reanchored[4]} -> {reanchored[5]}",
        )

    def test_v401_reanchor_never_shifts_post_word_pause_or_stop_closures_onto_prev_word(self):
        # 1. Chunk 61: 0.40s pause is AFTER 'unit' ('the rental unit [0.40s] eventually stepping'),
        #    while raw ASR slightly stretches 'unit' endSec into the pause [8.16..8.54] and 'eventually' starts at 8.70.
        text_61 = (
            "By forcing twenty thousand machines to make mistakes, "
            "Tesla ensures that the rental unit eventually stepping onto your rug already possesses millions of hours of proven coordination."
        )
        wave_61, sr, true_61 = self._phrase_audio([
            ("By", 0.16, 0.0), ("forcing", 0.28, 0.0), ("20,000", 0.44, 0.0), ("machines", 0.34, 0.0),
            ("to", 0.12, 0.0), ("make", 0.20, 0.0), ("mistakes,", 0.38, 0.28),
            ("Tesla", 0.28, 0.0), ("ensures", 0.32, 0.0), ("that", 0.14, 0.0),
            ("the", 0.12, 0.0), ("rental", 0.26, 0.0), ("unit", 0.28, 0.40),
            ("eventually", 0.38, 0.0), ("stepping", 0.32, 0.0), ("onto", 0.22, 0.0), ("your", 0.14, 0.0), ("rug", 0.24, 0.0),
            ("already", 0.30, 0.0), ("possesses", 0.40, 0.0), ("millions", 0.32, 0.0),
            ("of", 0.14, 0.0), ("hours", 0.30, 0.36), ("of", 0.14, 0.0), ("proven", 0.30, 0.0), ("coordination.", 0.46, 0.28),
        ])
        raw_61 = [dict(w) for w in true_61]
        # Simulate Turbo raw timestamps: 'unit' (idx 12) slightly trails into pause (+0.12s),
        # 'hours' (idx 22) slightly trails into pause (+0.14s), and final word ends 0.25s before waveform tail
        raw_61[12]["endSec"] = round(raw_61[12]["endSec"] + 0.12, 3)
        raw_61[22]["endSec"] = round(raw_61[22]["endSec"] + 0.14, 3)
        # Add trailing vowel energy on final word so last_speech_sec > raw_61[-1]['endSec'] by +0.26s
        tail_s = int(true_61[-1]["endSec"] * sr)
        tail_len = min(int(0.24 * sr), len(wave_61) - tail_s)
        if tail_len > 0:
            t_tail = np.arange(tail_len) / sr
            wave_61[tail_s : tail_s + tail_len] = (0.18 * np.sin(2 * np.pi * 190.0 * t_tail)).astype(np.float32)

        re_61 = audio_quality.reanchor_asr_word_timestamps(raw_61, wave_61, sr, text=text_61)
        issues_61 = audio_quality.detect_phrase_internal_pauses(text_61, re_61, wave_61, sr, speed=0.95)
        flagged_pairs = [i["words"] for i in issues_61]
        self.assertNotIn(["rental", "unit"], flagged_pairs, f"False pause shift onto 'rental unit': {issues_61}")
        self.assertNotIn(["of", "hours"], flagged_pairs, f"False pause shift onto 'of hours': {issues_61}")

        # 2. Chunk 04: 75ms stop closure inside 'IRS' must NOT stretch 'the' across 'IR-'
        text_04 = "Handing thousands in taxes to the I R S for an unproven machine."
        wave_04, sr, true_04 = self._phrase_audio([
            ("Handing", 0.28, 0.0), ("thousands", 0.34, 0.0), ("in", 0.12, 0.0), ("taxes", 0.30, 0.0),
            ("to", 0.12, 0.0), ("the", 0.13, 0.0), ("IRS", 0.48, 0.0),
            ("for", 0.16, 0.0), ("an", 0.12, 0.0), ("unproven", 0.36, 0.0), ("machine.", 0.34, 0.0),
        ])
        # Carve an 80ms intra-word closure inside 'IRS' (320ms after 'IRS' start)
        irs_st = true_04[6]["startSec"]
        c0, c1 = int((irs_st + 0.30) * sr), int((irs_st + 0.38) * sr)
        wave_04[c0:c1] = 0.0
        re_04 = audio_quality.reanchor_asr_word_timestamps(true_04, wave_04, sr, text=text_04)
        self.assertLessEqual(
            re_04[5]["endSec"] - re_04[5]["startSec"],
            0.22,
            f"'the' must not swallow 'IRS' up to intra-word stop closure: {re_04[5]} -> {re_04[6]}",
        )

    def test_v401_heavy_subject_np_before_unlisted_3sg_verb_and_post_comma_or_modifier(self):
        # 1. Chunk 57: 9-word coordinated Subject NP before unlisted 3sg verb 'owns' -> natural prosodic boundary (0 warnings)
        text_57 = "No traditional appliance maker or software company on earth owns that kind of manufacturing muscle."
        wave_57, sr, asr_57 = self._phrase_audio([
            ("No", 0.18, 0.0), ("traditional", 0.36, 0.0), ("appliance", 0.34, 0.0), ("maker", 0.26, 0.0),
            ("or", 0.14, 0.0), ("software", 0.30, 0.0), ("company", 0.28, 0.0), ("on", 0.14, 0.0),
            ("earth", 0.26, 0.44), ("owns", 0.30, 0.0), ("that", 0.16, 0.0), ("kind", 0.22, 0.0),
            ("of", 0.12, 0.0), ("manufacturing", 0.42, 0.0), ("muscle.", 0.32, 0.0),
        ])
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(text_57, asr_57, wave_57, sr, speed=0.95),
            [],
        )
        raw_align_57 = audio_quality._reduce_to_core_defects(
            audio_quality.analyze_word_alignment_issues(
                text_57, asr_57, speed=0.95, language="en", audio_data=wave_57, sample_rate=sr, core_scope=True
            ),
            asr_57,
        )
        self.assertEqual(raw_align_57, [])

        # Contrast: Short unmodified subject 'The company [0.48s] owns' MUST still be flagged!
        short_text = "The company owns that kind of manufacturing muscle."
        wave_short, sr, asr_short = self._phrase_audio([
            ("The", 0.12, 0.0), ("company", 0.30, 0.48), ("owns", 0.30, 0.0), ("that", 0.16, 0.0),
            ("kind", 0.22, 0.0), ("of", 0.12, 0.0), ("manufacturing", 0.42, 0.0), ("muscle.", 0.32, 0.0),
        ])
        short_align = audio_quality.analyze_word_alignment_issues(
            short_text, asr_short, speed=0.95, language="en", audio_data=wave_short, sample_rate=sr, core_scope=True
        )
        self.assertTrue(any(i["code"] == "ABNORMAL_PAUSE" and i["words"] == ["company", "owns"] for i in short_align), short_align)

        # 2. Chunk 14 & Chunk 63: ', or [0.40s] roughly forty one cents' -> rhythmic emphasis pause <= 0.50s allowed
        text_or = "Help drops under ten dollars a day, or roughly forty one cents an hour."
        wave_or, sr, asr_or = self._phrase_audio([
            ("Help", 0.22, 0.0), ("drops", 0.24, 0.0), ("under", 0.22, 0.0), ("$10", 0.52, 0.0),
            ("a", 0.10, 0.0), ("day,", 0.26, 0.28), ("or", 0.18, 0.40), ("roughly", 0.32, 0.0),
            ("41", 0.34, 0.0), ("cents", 0.26, 0.0), ("an", 0.12, 0.0), ("hour.", 0.28, 0.0),
        ])
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(text_or, asr_or, wave_or, sr, speed=0.95),
            [],
        )

    def test_v401_stutter_verifier_ignores_censored_2word_bleed_acronym_bleed_and_coronal_variant(self):
        from types import SimpleNamespace

        # 1. Chunk 28: 'shear force,' where isolated slice returns ['Sheer', 'f***ing'] (censored /f/ bleed)
        wave_28, sr, _ = self._phrase_audio([
            ("micro", 0.28, 0.0), ("vibrations,", 0.42, 0.20),
            ("shear", 0.24, 0.03), ("force,", 0.34, 0.20), ("and", 0.16, 0.0), ("slippage.", 0.36, 0.0),
        ])
        # Give 'shear' 2 envelope peaks due to bbox slightly touching 'f-' of 'force' across the 30ms gap
        asr_28 = [
            {"word": " micro", "startSec": 0.05, "endSec": 0.33, "probability": 0.99},
            {"word": " vibrations,", "startSec": 0.33, "endSec": 0.75, "probability": 0.99},
            {"word": " shear", "startSec": 0.95, "endSec": 1.36, "probability": 0.82},
            {"word": " force,", "startSec": 1.36, "endSec": 1.60, "probability": 0.99},
            {"word": " and", "startSec": 1.80, "endSec": 1.96, "probability": 0.99},
            {"word": " slippage.", "startSec": 1.96, "endSec": 2.32, "probability": 0.99},
        ]

        class CensoredBleedModel:
            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=" Sheer", start=0.18, end=0.44, probability=0.91),
                    SimpleNamespace(word=" f***ing", start=0.45, end=0.66, probability=0.64),
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        issues_28 = audio_quality.verify_whisper_smoothed_stutters(
            "micro vibrations, shear force, and slippage.",
            asr_28, wave_28, sr, CensoredBleedModel(), language="en", slice_budget=[2],
        )
        self.assertEqual(issues_28, [], f"Expected 0 issues for 'Sheer f***ing' bleed on 'shear force', got {issues_28}")

        # 2. Chunk 20: 'Optimus' with normal 65ms /pt/ stop closure where isolated slice hears 'Optimist'
        wave_20, sr, _ = self._phrase_audio([
            ("reports", 0.30, 0.0), ("that", 0.14, 0.0), ("Optimus", 0.48, 0.0), ("generation", 0.42, 0.0),
        ])
        wave_20[int(0.62 * sr) : int(0.685 * sr)] = 0.0  # normal /pt/ voiceless stop closure (vcut=65ms)
        asr_20 = [
            {"word": " reports", "startSec": 0.05, "endSec": 0.35, "probability": 0.99},
            {"word": " that", "startSec": 0.35, "endSec": 0.49, "probability": 0.99},
            {"word": " Optimus", "startSec": 0.49, "endSec": 0.97, "probability": 0.73},
            {"word": " generation", "startSec": 0.97, "endSec": 1.39, "probability": 0.99},
        ]

        class OptimistModel:
            def transcribe(self, *_args, **_kwargs):
                words = [SimpleNamespace(word=" Optimist", start=0.18, end=0.62, probability=0.84)]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        issues_20 = audio_quality.verify_whisper_smoothed_stutters(
            "reports that Optimus generation",
            asr_20, wave_20, sr, OptimistModel(), language="en", slice_budget=[2],
        )
        self.assertEqual(issues_20, [], f"Expected 0 issues for isolated 'Optimist' near-homophone, got {issues_20}")

    def test_v401_swallowed_currency_unit_dollars_caught_even_when_whisper_hallucinates_dollar_sign(self):
        from types import SimpleNamespace

        text = (
            "At two hundred ninety nine dollars a month, "
            "chore help drops under ten dollars a day, or forty one cents an hour."
        )
        # Case A (Large V3): Whisper outputs '10s' (no '$', no 'dollars') when TTS said 'tins a day'
        wave_a, sr, asr_a = self._phrase_audio([
            ("At", 0.14, 0.0), ("$299", 0.95, 0.0), ("a", 0.10, 0.0), ("month,", 0.28, 0.25),
            ("chore", 0.24, 0.0), ("help", 0.22, 0.0), ("drops", 0.24, 0.0), ("under", 0.22, 0.0),
            ("10s", 0.28, 0.0), ("a", 0.10, 0.0), ("day,", 0.24, 0.25),
            ("or", 0.14, 0.0), ("41", 0.30, 0.0), ("cents", 0.26, 0.0), ("an", 0.10, 0.0), ("hour.", 0.28, 0.0),
        ])

        class NoDollarSliceModel:
            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=" under", start=0.18, end=0.40, probability=0.98),
                    SimpleNamespace(word=" 10", start=0.40, end=0.68, probability=0.83),
                    SimpleNamespace(word=" a", start=0.68, end=0.78, probability=0.95),
                    SimpleNamespace(word=" day", start=0.78, end=1.02, probability=0.99),
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        issues_a = audio_quality.analyze_word_alignment_issues(
            text, asr_a, speed=0.95, language="en", audio_data=wave_a, sample_rate=sr,
            whisper_model=NoDollarSliceModel(), slice_budget=[3], core_scope=True,
        )
        missing_a = [w for i in issues_a if i["code"] in ("MISSING_WORD", "SUSPECTED_SWALLOWED") for w in i["words"]]
        self.assertIn("dollars", missing_a, f"Expected swallowed 'dollars' to be caught on '10s', got {issues_a}")

        # Case B (Large V3 Turbo): Whisper contextual LM hallucinates '$10' (dur=0.28s, prob=0.61) on 'tins',
        # while isolated slice without context hears 'under 10 a day' -> MUST catch missing 'dollars'!
        asr_b = [dict(w) for w in asr_a]
        asr_b[8] = {"word": " $10", "startSec": asr_a[8]["startSec"], "endSec": asr_a[8]["endSec"], "probability": 0.61}
        issues_b = audio_quality.analyze_word_alignment_issues(
            text, asr_b, speed=0.95, language="en", audio_data=wave_a, sample_rate=sr,
            whisper_model=NoDollarSliceModel(), slice_budget=[3], core_scope=True,
        )
        issues_b = audio_quality._reduce_to_core_defects(issues_b, asr_b)
        missing_b = [w for i in issues_b if i["code"] in ("MISSING_WORD", "SUSPECTED_SWALLOWED") for w in i["words"]]
        self.assertIn("dollars", missing_b, f"Expected swallowed 'dollars' to be caught when '$10' is 0.28s, got {issues_b}")
        # Ensure normal '$299' (0.95s, prob=0.99) is NOT falsely flagged!
        self.assertEqual(len([i for i in issues_b if "dollars" in i.get("words", [])]), 1, issues_b)

    def test_v402_whisper_v3_straddled_left_shift_reanchors_to_np_vp_boundary(self):
        # Whisper Large V3 can shift a 1-syllable modal/auxiliary ('can', 'have') left across an NP-VP pause
        # so the silence island [1.07, 1.48] straddles can.endSec == jog.startSec == 1.24 while 'can jog'
        # are spoken continuously after 1.48. Re-anchoring must snap the pause onto 'three | can'.
        text = "Optimus generation three can jog across a floor."
        wave, sr, _ = self._phrase_audio([
            ("Optimus", 0.36, 0.0),
            ("generation", 0.44, 0.0),
            ("three", 0.27, 0.41),  # [0.80..1.07] speech, [1.07..1.48] NP-VP pause
            ("can", 0.14, 0.0),     # [1.48..1.62]
            ("jog", 0.34, 0.0),     # [1.62..1.96]
            ("across", 0.32, 0.0),
            ("a", 0.10, 0.0),
            ("floor.", 0.32, 0.0),
        ])
        shifted_v3_words = [
            {"word": " Optimus", "startSec": 0.00, "endSec": 0.34, "probability": 0.99},
            {"word": " generation", "startSec": 0.34, "endSec": 0.72, "probability": 0.99},
            {"word": " 3", "startSec": 0.72, "endSec": 0.88, "probability": 0.98},
            {"word": " can", "startSec": 0.88, "endSec": 1.24, "probability": 0.99},
            {"word": " jog", "startSec": 1.24, "endSec": 1.94, "probability": 0.99},
            {"word": " across", "startSec": 1.94, "endSec": 2.28, "probability": 0.99},
            {"word": " a", "startSec": 2.28, "endSec": 2.38, "probability": 0.99},
            {"word": " floor.", "startSec": 2.38, "endSec": 2.70, "probability": 0.99},
        ]
        reanchored = audio_quality.reanchor_asr_word_timestamps(shifted_v3_words, wave, sr, text=text)
        self.assertGreaterEqual(reanchored[3]["startSec"] - reanchored[2]["endSec"], 0.35, reanchored)
        issues = audio_quality.detect_phrase_internal_pauses(text, reanchored, wave, sr, speed=0.95)
        self.assertEqual(issues, [], f"Expected zero false abnormal pause on 'can jog', got {issues}")

    def test_v420_spelled_decimal_asr_mishearing_never_triggers_false_missing_words(self):
        # Regression: When script writes numbers as words ('eight point five') and Whisper ASR mishears
        # unreleased /t/ as '0.5', '.5', 'a 0.5', or '0.5x', Post-QC must NEVER emit false MISSING_WORD
        # warnings ('an eight five', 'at eight five', 'eight five times'), while preserving real missing
        # content words, real swallowed 'dollars', and real word repetitions.
        clean_cases = [
            (
                "delivering eight point five boost",
                [("delivering", 0.10, 0.48, 0.99), ("0.5", 0.48, 0.96, 0.91), ("boost", 0.96, 1.32, 0.99)],
            ),
            (
                "delivering eight point five boost",
                [("delivering", 0.10, 0.48, 0.99), (".5", 0.48, 0.96, 0.91), ("boost", 0.96, 1.32, 0.99)],
            ),
            (
                "delivering an eight point five boost",
                [("delivering", 0.10, 0.48, 0.99), ("0.5", 0.48, 1.04, 0.91), ("boost", 1.04, 1.40, 0.99)],
            ),
            (
                "priced at eight point five per month",
                [
                    ("priced", 0.10, 0.45, 0.99),
                    ("a", 0.45, 0.56, 0.84),
                    ("0.5", 0.56, 1.04, 0.92),
                    ("per", 1.04, 1.22, 0.99),
                    ("month", 1.22, 1.55, 0.99),
                ],
            ),
            (
                "grew eight point five times faster",
                [("grew", 0.10, 0.38, 0.99), ("0.5x", 0.38, 0.92, 0.92), ("faster", 0.92, 1.30, 0.99)],
            ),
            (
                "Tesla's eight point five million dollar line",
                [("Tesla", 0.10, 0.44, 0.96), ("$0.5M", 0.44, 1.28, 0.89), ("line", 1.28, 1.62, 0.99)],
            ),
        ]
        for txt, toks in clean_cases:
            asr = [
                {"word": " " + w, "startSec": s, "endSec": e, "probability": p}
                for w, s, e, p in toks
            ]
            raw = audio_quality.analyze_word_alignment_issues(txt, asr, language="en", core_scope=True)
            core = audio_quality._reduce_to_core_defects(raw, asr)
            self.assertEqual(core, [], f"Expected 0 false warnings for '{txt}', got {core}")

        # Real missing content word immediately before a misheard number MUST still flag ONLY the content word
        asr_missing_content = [
            {"word": " 0.5", "startSec": 0.48, "endSec": 0.96, "probability": 0.94},
            {"word": " boost", "startSec": 0.96, "endSec": 1.32, "probability": 0.99},
        ]
        raw_miss = audio_quality.analyze_word_alignment_issues(
            "delivering eight point five boost", asr_missing_content, language="en", core_scope=True
        )
        core_miss = audio_quality._reduce_to_core_defects(raw_miss, asr_missing_content)
        self.assertEqual(len(core_miss), 1, core_miss)
        self.assertEqual(core_miss[0]["code"], "MISSING_WORD")
        self.assertEqual(core_miss[0]["words"], ["delivering"])

        # Real word repetition inside a misheard number MUST still be reported
        asr_rep_num = [
            {"word": " delivering", "startSec": 0.10, "endSec": 0.48, "probability": 0.99},
            {"word": " zero", "startSec": 0.48, "endSec": 0.68, "probability": 0.95},
            {"word": " point", "startSec": 0.68, "endSec": 0.88, "probability": 0.95},
            {"word": " point", "startSec": 0.88, "endSec": 1.08, "probability": 0.95},
            {"word": " five", "startSec": 1.08, "endSec": 1.30, "probability": 0.95},
        ]
        raw_rep = audio_quality.analyze_word_alignment_issues(
            "delivering eight point five", asr_rep_num, language="en", core_scope=True
        )
        core_rep = audio_quality._reduce_to_core_defects(raw_rep, asr_rep_num)
        self.assertEqual(len(core_rep), 1, core_rep)
        self.assertIn(core_rep[0]["code"], ("REPEATED_WORD", "SUSPECTED_STUTTER"))

    def test_v430_distributive_rate_unit_and_pp_intensifier_no_false_pause(self):
        # 1. Seg 41: '$40,000 a year [0.37s] straight out of...' -> natural clause-adjunct pause
        seg41_text = (
            "Just four hours of daily chore assistance can drain more than "
            "forty thousand dollars a year straight out of a four zero one K nest egg."
        )
        wave_41, sr, asr_41 = self._phrase_audio([
            ("Just", 0.16, 0.0), ("four", 0.22, 0.0), ("hours", 0.28, 0.0), ("of", 0.12, 0.0),
            ("daily", 0.28, 0.0), ("chore", 0.24, 0.0), ("assistance", 0.42, 0.0),
            ("can", 0.14, 0.0), ("drain", 0.26, 0.0), ("more", 0.20, 0.0), ("than", 0.16, 0.0),
            ("forty", 0.24, 0.0), ("thousand", 0.30, 0.0), ("dollars", 0.30, 0.0),
            ("a", 0.10, 0.0), ("year", 0.24, 0.37),
            ("straight", 0.32, 0.0), ("out", 0.16, 0.0), ("of", 0.12, 0.0), ("a", 0.10, 0.0),
            ("four", 0.20, 0.0), ("zero", 0.22, 0.0), ("one", 0.18, 0.0), ("K", 0.20, 0.0),
            ("nest", 0.24, 0.0), ("egg.", 0.26, 0.0),
        ])
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(seg41_text, asr_41, wave_41, sr, speed=1.0),
            [],
        )

        # Digit-formatted ASR ($40,000) variant must also pass
        wave_41d, sr, asr_41d = self._phrase_audio([
            ("Just", 0.16, 0.0), ("four", 0.22, 0.0), ("hours", 0.28, 0.0), ("of", 0.12, 0.0),
            ("daily", 0.28, 0.0), ("chore", 0.24, 0.0), ("assistance", 0.42, 0.0),
            ("can", 0.14, 0.0), ("drain", 0.26, 0.0), ("more", 0.20, 0.0), ("than", 0.16, 0.0),
            ("$40,000", 0.72, 0.0), ("a", 0.10, 0.0), ("year", 0.24, 0.37),
            ("straight", 0.32, 0.0), ("out", 0.16, 0.0), ("of", 0.12, 0.0), ("a", 0.10, 0.0),
            ("401k", 0.55, 0.0), ("nest", 0.24, 0.0), ("egg.", 0.26, 0.0),
        ])
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(seg41_text, asr_41d, wave_41d, sr, speed=1.0),
            [],
        )

        # 2. Distributive rate unit + participial adjunct, and verb + PP-intensifier opener
        ok_cases = [
            (
                "Roughly three hundred dollars a month starting Monday.",
                [
                    ("Roughly", 0.26, 0.0), ("three", 0.20, 0.0), ("hundred", 0.28, 0.0),
                    ("dollars", 0.28, 0.0), ("a", 0.10, 0.0), ("month", 0.26, 0.36),
                    ("starting", 0.30, 0.0), ("Monday.", 0.30, 0.0),
                ],
            ),
            (
                "She walked straight into the room.",
                [
                    ("She", 0.16, 0.0), ("walked", 0.26, 0.36), ("straight", 0.30, 0.0),
                    ("into", 0.18, 0.0), ("the", 0.12, 0.0), ("room.", 0.26, 0.0),
                ],
            ),
            (
                "Money came right out of pocket.",
                [
                    ("Money", 0.24, 0.0), ("came", 0.22, 0.36), ("right", 0.22, 0.0),
                    ("out", 0.16, 0.0), ("of", 0.12, 0.0), ("pocket.", 0.28, 0.0),
                ],
            ),
        ]
        for txt, spec in ok_cases:
            w, s_rate, a_w = self._phrase_audio(spec)
            self.assertEqual(
                audio_quality.detect_phrase_internal_pauses(txt, a_w, w, s_rate),
                [],
                f"Expected 0 false pauses for '{txt}'",
            )

        # 3. Contrast cases that MUST still flag ABNORMAL_PAUSE
        bad_cases = [
            (
                "Protect the right to vote.",
                [
                    ("Protect", 0.28, 0.0), ("the", 0.12, 0.36), ("right", 0.24, 0.0),
                    ("to", 0.12, 0.0), ("vote.", 0.26, 0.0),
                ],
                ["the", "right"],
            ),
            (
                "He needs to find a day job soon.",
                [
                    ("He", 0.14, 0.0), ("needs", 0.24, 0.0), ("to", 0.12, 0.0),
                    ("find", 0.22, 0.0), ("a", 0.10, 0.0), ("day", 0.22, 0.36),
                    ("job", 0.24, 0.0), ("soon.", 0.26, 0.0),
                ],
                ["day", "job"],
            ),
            (
                "Available on a multi year lease.",
                [
                    ("Available", 0.34, 0.0), ("on", 0.12, 0.0), ("a", 0.10, 0.0),
                    ("multi", 0.26, 0.36), ("year", 0.24, 0.0), ("lease.", 0.26, 0.0),
                ],
                ["multi", "year"],
            ),
        ]
        for txt, spec, expected_pair in bad_cases:
            w, s_rate, a_w = self._phrase_audio(spec)
            issues = audio_quality.detect_phrase_internal_pauses(txt, a_w, w, s_rate)
            self.assertTrue(
                any(i["code"] == "ABNORMAL_PAUSE" and i["words"] == expected_pair for i in issues),
                f"Expected ABNORMAL_PAUSE {expected_pair} for '{txt}', got {issues}",
            )

    def test_v430_attributive_percent_head_noun_pause_flagged_while_adjunct_and_internal_exempt(self):
        # 1. Attributive 'percent | <head_noun>' inside an NP/PP MUST be flagged across ASR variants
        seg69_like = "Officials project a five hundred percent expansion of the tax base."
        asr_specs = [
            # Digit + BPE low-prob 'percent' (prob ~ 0.29 after high-prob '500')
            [
                ("Officials", 0.34, 0.0, 0.98), ("project", 0.30, 0.0, 0.98), ("a", 0.10, 0.0, 0.98),
                ("500", 0.45, 0.0, 0.99), ("percent", 0.30, 0.35, 0.29),
                ("expansion", 0.38, 0.0, 0.99), ("of", 0.12, 0.0, 0.99), ("the", 0.12, 0.0, 0.99),
                ("tax", 0.24, 0.0, 0.99), ("base.", 0.28, 0.0, 0.99),
            ],
            # Merged '500%'
            [
                ("Officials", 0.34, 0.0, 0.98), ("project", 0.30, 0.0, 0.98), ("a", 0.10, 0.0, 0.98),
                ("500%", 0.65, 0.35, 0.98),
                ("expansion", 0.38, 0.0, 0.99), ("of", 0.12, 0.0, 0.99), ("the", 0.12, 0.0, 0.99),
                ("tax", 0.24, 0.0, 0.99), ("base.", 0.28, 0.0, 0.99),
            ],
            # Spelled 'five hundred percent'
            [
                ("Officials", 0.34, 0.0, 0.98), ("project", 0.30, 0.0, 0.98), ("a", 0.10, 0.0, 0.98),
                ("five", 0.22, 0.0, 0.99), ("hundred", 0.28, 0.0, 0.99), ("percent", 0.30, 0.35, 0.95),
                ("expansion", 0.38, 0.0, 0.99), ("of", 0.12, 0.0, 0.99), ("the", 0.12, 0.0, 0.99),
                ("tax", 0.24, 0.0, 0.99), ("base.", 0.28, 0.0, 0.99),
            ],
        ]
        for spec in asr_specs:
            w, sr, asr_toks = self._phrase_audio([(wd, dur, gap) for wd, dur, gap, _ in spec])
            for tok, (_, _, _, prob) in zip(asr_toks, spec):
                tok["probability"] = prob
            issues = audio_quality.detect_phrase_internal_pauses(seg69_like, asr_toks, w, sr)
            self.assertEqual(len(issues), 1, f"Expected 1 ABNORMAL_PAUSE for {spec}, got {issues}")
            self.assertEqual(issues[0]["words"], ["percent", "expansion"])

        # Additional attributive NP/PP patterns (including plural head noun and pre-modified NP)
        flagged_pct_cases = [
            (
                "The twenty percent tariff hit imports.",
                [
                    ("The", 0.12, 0.0), ("twenty", 0.26, 0.0), ("percent", 0.28, 0.35),
                    ("tariff", 0.28, 0.0), ("hit", 0.18, 0.0), ("imports.", 0.30, 0.0),
                ],
                ["percent", "tariff"],
            ),
            (
                "Operating with ninety nine percent accuracy every day.",
                [
                    ("Operating", 0.34, 0.0), ("with", 0.14, 0.0), ("ninety", 0.24, 0.0),
                    ("nine", 0.20, 0.0), ("percent", 0.28, 0.35), ("accuracy", 0.34, 0.0),
                    ("every", 0.22, 0.0), ("day.", 0.26, 0.0),
                ],
                ["percent", "accuracy"],
            ),
            (
                "An estimated twenty percent increase in output.",
                [
                    ("An", 0.12, 0.0), ("estimated", 0.34, 0.0), ("twenty", 0.24, 0.0),
                    ("percent", 0.28, 0.35), ("increase", 0.30, 0.0),
                    ("in", 0.12, 0.0), ("output.", 0.28, 0.0),
                ],
                ["percent", "increase"],
            ),
        ]
        for txt, spec, pair in flagged_pct_cases:
            w, sr, asr_toks = self._phrase_audio(spec)
            issues = audio_quality.detect_phrase_internal_pauses(txt, asr_toks, w, sr)
            self.assertTrue(
                any(i["code"] == "ABNORMAL_PAUSE" and i["words"] == pair for i in issues),
                f"Expected {pair} ABNORMAL_PAUSE for '{txt}', got {issues}",
            )

        # 2. Internal number pauses and post-verbal / differential adjuncts MUST remain exempt
        exempt_cases = [
            (
                seg69_like,
                [
                    ("Officials", 0.34, 0.0), ("project", 0.30, 0.0), ("a", 0.10, 0.0),
                    ("five", 0.22, 0.36), ("hundred", 0.28, 0.0), ("percent", 0.30, 0.0),
                    ("expansion", 0.38, 0.0), ("of", 0.12, 0.0), ("the", 0.12, 0.0),
                    ("tax", 0.24, 0.0), ("base.", 0.28, 0.0),
                ],
            ),
            (
                seg69_like,
                [
                    ("Officials", 0.34, 0.0), ("project", 0.30, 0.0), ("a", 0.10, 0.0),
                    ("five", 0.22, 0.0), ("hundred", 0.28, 0.36), ("percent", 0.30, 0.0),
                    ("expansion", 0.38, 0.0), ("of", 0.12, 0.0), ("the", 0.12, 0.0),
                    ("tax", 0.24, 0.0), ("base.", 0.28, 0.0),
                ],
            ),
            (
                "Costs dropped twenty percent last year.",
                [
                    ("Costs", 0.24, 0.0), ("dropped", 0.28, 0.0), ("twenty", 0.24, 0.0),
                    ("percent", 0.28, 0.38), ("last", 0.22, 0.0), ("year.", 0.26, 0.0),
                ],
            ),
            (
                "The plant cut costs by fifty percent nationwide.",
                [
                    ("The", 0.12, 0.0), ("plant", 0.26, 0.0), ("cut", 0.18, 0.0),
                    ("costs", 0.24, 0.0), ("by", 0.14, 0.0), ("fifty", 0.24, 0.0),
                    ("percent", 0.28, 0.38), ("nationwide.", 0.36, 0.0),
                ],
            ),
            (
                "Revenue grew ten percent faster than expected.",
                [
                    ("Revenue", 0.30, 0.0), ("grew", 0.20, 0.0), ("ten", 0.20, 0.0),
                    ("percent", 0.28, 0.38), ("faster", 0.28, 0.0),
                    ("than", 0.14, 0.0), ("expected.", 0.34, 0.0),
                ],
            ),
        ]
        for txt, spec in exempt_cases:
            w, sr, asr_toks = self._phrase_audio(spec)
            issues = audio_quality.detect_phrase_internal_pauses(txt, asr_toks, w, sr)
            self.assertEqual(issues, [], f"Expected 0 exempt issues for '{txt}', got {issues}")

    def test_v430_stutter_stop_closure_bleed_and_coarticulation_vs_real_intrusive_stop(self):
        from types import SimpleNamespace

        # 1. Seg 60: 'tech' (prob=0.79, dur=0.26s, normal 95ms /k/ stop closure) must NOT trigger slice ASR
        wave_60, sr, asr_60 = self._phrase_audio([
            ("endless", 0.32, 0.0), ("monthly", 0.32, 0.0), ("tech", 0.26, 0.0), ("surcharges", 0.42, 0.0),
        ])
        tech_st = asr_60[2]["startSec"]
        wave_60[int((tech_st + 0.09) * sr) : int((tech_st + 0.185) * sr)] = 0.0
        asr_60[2]["probability"] = 0.79

        class SpyModel:
            def __init__(self, tokens=None):
                self.calls = 0
                self._tokens = tokens or []

            def transcribe(self, *_args, **_kwargs):
                self.calls += 1
                words = [
                    SimpleNamespace(word=wd, start=0.18 + 0.15 * idx, end=0.33 + 0.15 * idx, probability=prob)
                    for idx, (wd, prob) in enumerate(self._tokens)
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        spy_60_t1 = SpyModel([(" We", 0.15), (" text.", 0.91)])
        issues_60_t1 = audio_quality.verify_whisper_smoothed_stutters(
            "endless monthly tech surcharges", asr_60, wave_60, sr, spy_60_t1, language="en", slice_budget=[2]
        )
        self.assertEqual(issues_60_t1, [])
        self.assertEqual(spy_60_t1.calls, 0, "Voiceless stop closure <=115ms on 'tech' should not trigger slice ASR")

        # 2. Seg 60 Tier 2: low prob forces slice; slice hears ['We', 'text.'] -> cleared via left bleed + coarticulation
        asr_60_low = [dict(w) for w in asr_60]
        asr_60_low[2]["probability"] = 0.50

        class FixedSliceModel:
            def __init__(self, tokens):
                self._tokens = tokens

            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=wd, start=0.18 + 0.15 * idx, end=0.33 + 0.15 * idx, probability=prob)
                    for idx, (wd, prob) in enumerate(self._tokens)
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        issues_60_t2 = audio_quality.verify_whisper_smoothed_stutters(
            "endless monthly tech surcharges",
            asr_60_low, wave_60, sr,
            FixedSliceModel([(" We", 0.15), (" text.", 0.91)]),
            language="en", slice_budget=[2],
        )
        self.assertEqual(issues_60_t2, [], f"Expected 0 issues for 'We text.' on 'monthly tech surcharges', got {issues_60_t2}")

        # 3. Seg 42: 'Giga' (prob=0.31) where slice hears 'Jigatex.' or 'Jigga' -> cleared; real stutter flagged
        wave_42, sr, asr_42 = self._phrase_audio([
            ("Modeling", 0.34, 0.0), ("Giga", 0.32, 0.0), ("Texas", 0.36, 0.0),
        ])
        asr_42[1]["probability"] = 0.31
        for slice_toks in ([(" Jigatex.", 0.62)], [(" Jigga", 0.55)], [(" Jig", 0.52), (" it.", 0.25)]):
            issues_42 = audio_quality.verify_whisper_smoothed_stutters(
                "Modeling Giga Texas",
                asr_42, wave_42, sr,
                FixedSliceModel(slice_toks),
                language="en", slice_budget=[2],
            )
            self.assertEqual(issues_42, [], f"Expected 0 issues for {slice_toks} on 'Modeling Giga Texas', got {issues_42}")

        issues_42_bad = audio_quality.verify_whisper_smoothed_stutters(
            "Modeling Giga Texas",
            asr_42, wave_42, sr,
            FixedSliceModel([(" Gi", 0.75), (" -giga", 0.88)]),
            language="en", slice_budget=[2],
        )
        self.assertEqual(len(issues_42_bad), 1, issues_42_bad)
        self.assertEqual(issues_42_bad[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(issues_42_bad[0]["words"], ["giga"])

        # 4. Seg 67 TP: 'Under the signed schedule' (prob=0.59, 75ms intrusive stop, 'signed' has NO voiceless plosive)
        wave_67, sr, asr_67 = self._phrase_audio([
            ("Under", 0.24, 0.0), ("the", 0.12, 0.0), ("signed", 0.42, 0.0), ("schedule", 0.38, 0.0),
        ])
        sig_st = asr_67[2]["startSec"]
        wave_67[int((sig_st + 0.14) * sr) : int((sig_st + 0.215) * sr)] = 0.0
        asr_67[2]["probability"] = 0.59
        for bad_toks in ([(" Steins", 0.65)], [(" Stein.", 0.74)]):
            issues_67 = audio_quality.verify_whisper_smoothed_stutters(
                "Under the signed schedule",
                asr_67, wave_67, sr,
                FixedSliceModel(bad_toks),
                language="en", slice_budget=[2],
            )
            self.assertEqual(len(issues_67), 1, f"Expected TP SUSPECTED_STUTTER on 'signed' for {bad_toks}, got {issues_67}")
            self.assertEqual(issues_67[0]["code"], "SUSPECTED_STUTTER")
            self.assertEqual(issues_67[0]["words"], ["signed"])

    def test_v430_pronunciation_giga_hard_g_and_custom_rule_override(self):
        from voxlab_sidecar import pronunciation

        res_en = pronunciation.prepare_spoken_text_and_mapping(
            "Modeling Giga Texas and Gigafactory", language="en"
        )
        self.assertEqual(res_en["sourceText"], "Modeling Giga Texas and Gigafactory")
        self.assertEqual(res_en["spokenText"], "Modeling Gigga Texas and Gigafactory")
        self.assertEqual(res_en["pronunciationMapping"], [])

        res_caps = pronunciation.prepare_spoken_text_and_mapping("MODELING GIGA TEXAS.", language="en")
        self.assertEqual(res_caps["spokenText"], "Modeling gigga texas.")

        res_caps_start = pronunciation.prepare_spoken_text_and_mapping("GIGA TEXAS IS HUGE.", language="en")
        self.assertEqual(res_caps_start["spokenText"], "Gigga texas is huge.")

        res_custom = pronunciation.prepare_spoken_text_and_mapping(
            "Modeling Giga Texas",
            language="en",
            custom_rules=[{
                "sourceText": "Giga",
                "spokenText": "Jiga",
                "enabled": True,
                "caseSensitive": False,
                "scope": "project",
            }],
        )
        self.assertEqual(res_custom["spokenText"], "Modeling Jiga Texas")

        res_vi = pronunciation.prepare_spoken_text_and_mapping("Mô hình Giga Texas", language="vi")
        self.assertEqual(res_vi["spokenText"], "Mô hình Giga Texas")

    def test_v440_irregular_finite_verbs_and_contextual_verb_homographs_pause_exemption(self):
        src_words = "Even the capital behind the pitch broke Wall Street records".split()
        src_clean = [audio_quality.clean_word(w) for w in src_words]
        delimiters = [""] * len(src_words)

        self.assertTrue(
            audio_quality.is_prosodic_phrase_boundary(
                src_words, src_clean, 5, 6, "pitch", "broke", delimiters
            )
        )
        # Ensure detect_phrase_internal_pauses exempts heavy-subject -> irregular past verb & contextual 'set'
        spec_broke = [
            (w, 0.24, 0.36 if i == 5 else 0.0)
            for i, w in enumerate("Even the capital behind the pitch broke Wall Street records.".split())
        ]
        w_b, sr_b, asr_b = self._phrase_audio(spec_broke)
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(
                "Even the capital behind the pitch broke Wall Street records.", asr_b, w_b, sr_b
            ),
            [],
        )

        # Contextual invariant homograph: 'set' as finite verb vs noun in tight NP ('pitch deck')
        set_verb_words = "Even the capital behind the project set a record".split()
        set_verb_clean = [audio_quality.clean_word(w) for w in set_verb_words]
        self.assertTrue(
            audio_quality.is_prosodic_phrase_boundary(
                set_verb_words, set_verb_clean, 5, 6, "project", "set", [""] * len(set_verb_words)
            )
        )
        spec_set = [
            (w, 0.24, 0.36 if i == 5 else 0.0)
            for i, w in enumerate("Even the capital behind the project set a record.".split())
        ]
        w_s, sr_s, asr_s = self._phrase_audio(spec_set)
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(
                "Even the capital behind the project set a record.", asr_s, w_s, sr_s
            ),
            [],
        )

        set_noun_words = "The old television set is broken today".split()
        set_noun_clean = [audio_quality.clean_word(w) for w in set_noun_words]
        self.assertFalse(
            audio_quality.is_prosodic_phrase_boundary(
                set_noun_words, set_noun_clean, 2, 3, "television", "set", [""] * len(set_noun_words)
            )
        )

        # Tight noun+noun ('pitch | deck') must STILL flag ABNORMAL_PAUSE
        spec_nn = [
            ("The", 0.14, 0.0), ("team", 0.24, 0.0), ("signed", 0.28, 0.0),
            ("a", 0.10, 0.0), ("pitch", 0.26, 0.36), ("deck", 0.28, 0.0), ("yesterday.", 0.34, 0.0),
        ]
        w_nn, sr_nn, asr_nn = self._phrase_audio(spec_nn)
        issues_nn = audio_quality.detect_phrase_internal_pauses(
            "The team signed a pitch deck yesterday.", asr_nn, w_nn, sr_nn
        )
        self.assertTrue(
            any(it["code"] == "ABNORMAL_PAUSE" and it["words"] == ["pitch", "deck"] for it in issues_nn),
            f"Expected ABNORMAL_PAUSE on ['pitch', 'deck'], got {issues_nn}",
        )

    def test_v440_contraction_homophones_inflection_stems_and_function_word_guard(self):
        from types import SimpleNamespace

        for a, b in [
            ("there", "they're"),
            ("there", "their"),
            ("your", "you're"),
            ("where", "wear"),
            ("whose", "who's"),
            ("new", "knew"),
            ("passed", "past"),
            ("larger", "large"),
            ("driving", "drive"),
            ("easier", "easy"),
            ("bigger", "big"),
        ]:
            self.assertTrue(audio_quality._is_minor_word_variant(a, b), f"Expected minor variant for {a} / {b}")

        self.assertFalse(audio_quality._is_minor_word_variant("shift", "lift"))
        self.assertFalse(audio_quality._is_minor_word_variant("eighty", "dalfs"))

        # Closed-class 4+ letter function words must not trigger Step 3 unconfirmed garble warnings
        wave, sr, asr_words = self._phrase_audio([
            ("There", 0.24, 0.0), ("is", 0.16, 0.0), ("hope.", 0.36, 0.0),
        ])
        asr_words[0]["probability"] = 0.62

        class FixedSliceModel:
            def __init__(self, tokens):
                self._tokens = tokens

            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=wd, start=0.12 + 0.15 * idx, end=0.26 + 0.15 * idx, probability=prob)
                    for idx, (wd, prob) in enumerate(self._tokens)
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        issues = audio_quality.verify_whisper_smoothed_stutters(
            "There is hope.",
            asr_words,
            wave,
            sr,
            FixedSliceModel([(" whose", 0.65)]),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(issues, [])

    def test_v440_onset_vowel_restart_stutter_detected_intra_and_cross_boundary(self):
        sr = 16000
        dur = 1.50
        n_samples = int(sr * dur)
        t = np.linspace(0, dur, n_samples, endpoint=False, dtype=np.float32)

        def add_tone(buf: np.ndarray, st: float, en: float, f1: float, amp: float = 0.22):
            i0, i1 = int(st * sr), int(en * sr)
            seg_t = t[i0:i1] - st
            sig = np.sin(2 * np.pi * f1 * seg_t) + 0.45 * np.sin(2 * np.pi * (f1 * 3.0) * seg_t)
            # Soft 6ms fade to prevent spectral click
            fade = min(int(0.006 * sr), (i1 - i0) // 4)
            if fade >= 2:
                env = np.ones(i1 - i0, dtype=np.float32)
                env[:fade] = np.linspace(0.0, 1.0, fade, dtype=np.float32)
                env[-fade:] = np.linspace(1.0, 0.0, fade, dtype=np.float32)
                sig = sig * env
            buf[i0:i1] += (amp * sig).astype(np.float32)

        # Case A & B: "covers luh- roughly ..." -> burst1 [0.40..0.54] + 130ms valley + burst2 [0.67..0.81] + -ly [0.85..0.99]
        wave_bad = np.zeros(n_samples, dtype=np.float32)
        add_tone(wave_bad, 0.02, 0.34, 210.0, amp=0.16)
        add_tone(wave_bad, 0.40, 0.54, 240.0, amp=0.22)
        add_tone(wave_bad, 0.67, 0.81, 240.0, amp=0.22)
        add_tone(wave_bad, 0.85, 0.99, 320.0, amp=0.22)
        add_tone(wave_bad, 1.05, 1.38, 360.0, amp=0.16)

        asr_intra = [
            {"word": "covers", "startSec": 0.02, "endSec": 0.35, "probability": 0.96},
            {"word": "roughly", "startSec": 0.38, "endSec": 1.00, "probability": 0.92},
            {"word": "six", "startSec": 1.05, "endSec": 1.38, "probability": 0.98},
        ]
        stutters_intra = audio_quality.detect_acoustic_stutter(
            wave_bad, sr, text="covers roughly six", asr_words=asr_intra
        )
        self.assertTrue(
            any(i["code"] == "SUSPECTED_STUTTER" and i["words"] == ["roughly"] for i in stutters_intra),
            f"Expected intra-word onset vowel-restart stutter on 'roughly', got {stutters_intra}",
        )

        # Cross-boundary (large-v3 puts b2 at the start of "6.5" right after w1_end=0.69)
        asr_cross = [
            {"word": "covers", "startSec": 0.02, "endSec": 0.35, "probability": 0.96},
            {"word": "roughly", "startSec": 0.38, "endSec": 0.69, "probability": 0.85},
            {"word": "6.5", "startSec": 0.69, "endSec": 1.25, "probability": 0.95},
        ]
        stutters_cross = audio_quality.detect_acoustic_stutter(
            wave_bad, sr, text="covers roughly six and a half", asr_words=asr_cross
        )
        self.assertTrue(
            any(i["code"] == "SUSPECTED_STUTTER" and i["words"] == ["roughly"] for i in stutters_cross),
            f"Expected cross-boundary onset vowel-restart stutter on 'roughly', got {stutters_cross}",
        )

        # Clean 2-syllable "roughly" (no extra burst, short dip <= 25ms) -> []
        wave_clean = np.zeros(n_samples, dtype=np.float32)
        add_tone(wave_clean, 0.02, 0.34, 210.0, amp=0.16)
        add_tone(wave_clean, 0.40, 0.56, 240.0, amp=0.22)
        add_tone(wave_clean, 0.58, 0.74, 340.0, amp=0.22)
        add_tone(wave_clean, 0.82, 1.15, 360.0, amp=0.16)
        asr_clean = [
            {"word": "covers", "startSec": 0.02, "endSec": 0.35, "probability": 0.96},
            {"word": "roughly", "startSec": 0.38, "endSec": 0.76, "probability": 0.96},
            {"word": "six", "startSec": 0.82, "endSec": 1.15, "probability": 0.98},
        ]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(wave_clean, sr, text="covers roughly six", asr_words=asr_clean),
            [],
        )

    def test_v440_left_sibilant_bleed_intrusive_plural_sibilant_and_coda_stem_trim(self):
        from types import SimpleNamespace

        class FixedSliceModel:
            def __init__(self, tokens):
                self._tokens = tokens

            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=wd, start=0.12 + 0.15 * idx, end=0.26 + 0.15 * idx, probability=prob)
                    for idx, (wd, prob) in enumerate(self._tokens)
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        # 1. Coda-stem equivalence with -a schwa / low-prob bleed ('a silicon.' / 'plus silica')
        wave_si, sr, asr_si = self._phrase_audio([
            ("Tesla", 0.32, 0.0), ("silicon", 0.38, 0.0), ("is", 0.18, 0.0),
        ])
        asr_si[1]["probability"] = 0.44
        for toks in ([(" a", 0.55), (" silicon.", 0.48)], [(" plus", 0.09), (" silica", 0.44)]):
            res = audio_quality.verify_whisper_smoothed_stutters(
                "Tesla silicon is", asr_si, wave_si, sr, FixedSliceModel(toks), language="en", slice_budget=[2]
            )
            self.assertEqual(res, [], f"Expected 0 issues for {toks} on 'Tesla silicon is', got {res}")

        # 2. Texas -> assembly (genuine >=50ms high-ZCR post-word intrusive sibilant vs clean voiced coda)
        dur = 1.50
        n_samp = int(sr * dur)
        t = np.linspace(0, dur, n_samp, endpoint=False, dtype=np.float32)

        def voiced_seg(st: float, en: float) -> np.ndarray:
            out = np.zeros(n_samp, dtype=np.float32)
            i0, i1 = int(st * sr), int(en * sr)
            out[i0:i1] = (0.24 * np.sin(2 * np.pi * 220.0 * t[i0:i1])).astype(np.float32)
            return out

        def sib_seg(st: float, en: float) -> np.ndarray:
            out = np.zeros(n_samp, dtype=np.float32)
            i0, i1 = int(st * sr), int(en * sr)
            out[i0:i1] = (0.09 * np.sin(2 * np.pi * 5000.0 * t[i0:i1])).astype(np.float32)
            return out

        wave_asm_bad = (
            voiced_seg(0.02, 0.36)
            + sib_seg(0.36, 0.42)       # trailing -s of "Texas"
            + voiced_seg(0.46, 0.90)    # voiced body of "assembly"
            + sib_seg(0.90, 0.98)       # 80ms intrusive /z/ sibilant
            + voiced_seg(1.04, 1.42)    # "lines"
        )
        asr_asm = [
            {"word": "Texas", "startSec": 0.02, "endSec": 0.42, "probability": 0.96},
            {"word": "assembly", "startSec": 0.45, "endSec": 0.99, "probability": 0.66},
            {"word": "lines", "startSec": 1.04, "endSec": 1.42, "probability": 0.95},
        ]
        issues_asm_bad = audio_quality.verify_whisper_smoothed_stutters(
            "Texas assembly lines",
            asr_asm,
            wave_asm_bad,
            sr,
            FixedSliceModel([(" Assemblies.", 0.73)]),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(len(issues_asm_bad), 1, issues_asm_bad)
        self.assertEqual(issues_asm_bad[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(issues_asm_bad[0]["words"], ["assembly"])

        # Without the post-word acoustic sibilant, minor plural noise clears cleanly
        wave_asm_clean = voiced_seg(0.02, 0.36) + sib_seg(0.36, 0.42) + voiced_seg(0.46, 0.92) + voiced_seg(1.04, 1.42)
        asr_asm_clean = [
            {"word": "Texas", "startSec": 0.02, "endSec": 0.42, "probability": 0.96},
            {"word": "assembly", "startSec": 0.45, "endSec": 0.92, "probability": 0.66},
            {"word": "lines", "startSec": 1.04, "endSec": 1.42, "probability": 0.95},
        ]
        issues_asm_clean = audio_quality.verify_whisper_smoothed_stutters(
            "Texas assembly lines",
            asr_asm_clean,
            wave_asm_clean,
            sr,
            FixedSliceModel([(" Assemblies.", 0.73)]),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(issues_asm_clean, [])

        # 3. Disyllabic double-sibilant previous word ('Texas': -x- + -a- + -s) before word with
        # internal sibilant ('assembly': a- + -ss- + -embly + /z/) and left-shifted large-v3 timestamps
        import soundfile as sf

        wave_asm_v3 = (
            voiced_seg(0.02, 0.22)      # "Te-"
            + sib_seg(0.22, 0.28)       # "-x-" (1st post-onset sibilant of "Texas")
            + voiced_seg(0.28, 0.33)    # "-a-" (50ms unstressed vowel)
            + sib_seg(0.33, 0.41)       # "-s"  (2nd post-onset sibilant of "Texas")
            + voiced_seg(0.42, 0.47)    # "a-"  (initial vowel of "assembly")
            + sib_seg(0.47, 0.55)       # "-ss-" (internal sibilant of "assembly")
            + voiced_seg(0.55, 0.90)    # "-embly" voiced body
            + sib_seg(0.90, 0.98)       # 80ms intrusive /z/ sibilant
            + voiced_seg(1.00, 1.42)    # "lines"
        )
        asr_asm_v3 = [
            {"word": "Texas", "startSec": 0.02, "endSec": 0.30, "probability": 0.96},
            {"word": "assembly", "startSec": 0.30, "endSec": 0.74, "probability": 0.63},
            {"word": "lines", "startSec": 0.74, "endSec": 1.06, "probability": 0.95},
        ]
        captured_clips: list[np.ndarray] = []

        class RecordingSliceModel(FixedSliceModel):
            def transcribe(self, wav_path, *args, **kwargs):
                clip_arr, _ = sf.read(wav_path, dtype="float32")
                captured_clips.append(clip_arr)
                return super().transcribe(wav_path, *args, **kwargs)

        issues_asm_v3 = audio_quality.verify_whisper_smoothed_stutters(
            "Texas assembly lines",
            asr_asm_v3,
            wave_asm_v3,
            sr,
            RecordingSliceModel([(" Assemblies.", 0.73)]),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(len(issues_asm_v3), 1, issues_asm_v3)
        self.assertEqual(issues_asm_v3[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(issues_asm_v3[0]["words"], ["assembly"])
        self.assertEqual(len(captured_clips), 1)
        pad_n = int(0.18 * sr)
        raw_slice = captured_clips[0][pad_n:-pad_n]
        raw_dur = raw_slice.size / float(sr)
        # Raw clip starts around 0.41-0.42s and ends at ~0.99s -> ~0.55-0.61s (neither truncated at 0.74s nor starting at 0.30s/-a-)
        self.assertGreaterEqual(raw_dur, 0.50, f"Intrusive sibilant truncated on left-shifted v3 slice: {raw_dur:.3f}s")
        self.assertLessEqual(raw_dur, 0.63, f"Left sibilant bleed (-x-/-a-/-s) not trimmed: {raw_dur:.3f}s")
        # Tail of raw slice contains >=5 frames of intrusive sibilant energy (high ZCR)
        tail_frames = [
            raw_slice[i : i + int(0.025 * sr)]
            for i in range(max(0, raw_slice.size - int(0.14 * sr)), max(0, raw_slice.size - int(0.025 * sr)), int(0.010 * sr))
        ]
        tail_sib_frames = sum(
            1 for fr in tail_frames
            if float(np.sqrt(np.mean(fr * fr))) >= 0.015 and float(np.mean(fr[:-1] * fr[1:] < 0)) >= 0.42
        )
        self.assertGreaterEqual(tail_sib_frames, 5, f"Expected intrusive sibilant preserved at end of slice, got {tail_sib_frames} frames")

    def test_v441_onset_vowel_restart_rejects_voiceless_obstruent_valley_and_coda_bursts(self):
        sr = 16000
        dur = 1.60
        n_samples = int(sr * dur)
        t = np.linspace(0, dur, n_samples, endpoint=False, dtype=np.float32)

        def add_harmonic(buf: np.ndarray, st: float, en: float, f1: float, amp: float = 0.22, fade_ms: float = 6.0):
            i0, i1 = int(st * sr), int(en * sr)
            seg_t = t[i0:i1] - st
            sig = np.sin(2 * np.pi * f1 * seg_t) + 0.45 * np.sin(2 * np.pi * (f1 * 3.0) * seg_t)
            fade = min(int(fade_ms * 0.001 * sr), max(1, (i1 - i0) // 4))
            if fade >= 2:
                env = np.ones(i1 - i0, dtype=np.float32)
                env[:fade] = np.linspace(0.0, 1.0, fade, dtype=np.float32)
                env[-fade:] = np.linspace(1.0, 0.0, fade, dtype=np.float32)
                sig = sig * env
            buf[i0:i1] += (amp * sig).astype(np.float32)

        def add_voiceless(buf: np.ndarray, st: float, en: float, amp: float = 0.018):
            i0, i1 = int(st * sr), int(en * sr)
            seg_t = t[i0:i1] - st
            buf[i0:i1] += (amp * np.sin(2 * np.pi * 5000.0 * seg_t)).astype(np.float32)

        # 1. Voiceless obstruent (/s/ or /k/) inside 100ms valley between two onset-near similar vowel bursts
        #    Must be rejected both intra-word ("processors") and cross-boundary ("silicon | abundance").
        wave_obs = np.zeros(n_samples, dtype=np.float32)
        add_harmonic(wave_obs, 0.02, 0.28, 210.0, amp=0.16)
        add_harmonic(wave_obs, 0.36, 0.50, 240.0, amp=0.22)   # b1 near w_st
        add_voiceless(wave_obs, 0.52, 0.60, amp=0.018)        # voiceless obstruent in ~110ms valley
        add_harmonic(wave_obs, 0.63, 0.77, 240.0, amp=0.22)   # b2
        add_harmonic(wave_obs, 0.82, 0.96, 330.0, amp=0.18)
        add_harmonic(wave_obs, 1.00, 1.14, 360.0, amp=0.18)
        add_harmonic(wave_obs, 1.20, 1.40, 360.0, amp=0.16)

        asr_intra_obs = [
            {"word": "replacement", "startSec": 0.02, "endSec": 0.30, "probability": 0.96},
            {"word": "processors", "startSec": 0.32, "endSec": 1.17, "probability": 0.90},
            {"word": "forever", "startSec": 1.20, "endSec": 1.42, "probability": 0.98},
        ]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_obs, sr, text="replacement processors forever", asr_words=asr_intra_obs
            ),
            [],
        )

        asr_cross_obs = [
            {"word": "domestic", "startSec": 0.02, "endSec": 0.30, "probability": 0.96},
            {"word": "silicon", "startSec": 0.32, "endSec": 0.62, "probability": 0.92},
            {"word": "abundance", "startSec": 0.62, "endSec": 1.42, "probability": 0.94},
        ]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_obs, sr, text="domestic silicon abundance", asr_words=asr_cross_obs
            ),
            [],
        )

        # 2. Word-final coda burst (>0.26s past w1_st, preceded by 2 voiced syllables) + next word onset
        #    across a completely silent 100ms valley must ALSO be rejected.
        wave_coda = np.zeros(n_samples, dtype=np.float32)
        add_harmonic(wave_coda, 0.08, 0.24, 190.0, amp=0.18)  # syl 1 ("re-")
        add_harmonic(wave_coda, 0.28, 0.44, 310.0, amp=0.18)  # syl 2 ("-place-")
        add_harmonic(wave_coda, 0.64, 0.78, 240.0, amp=0.22)  # b1: coda ("-ment", 0.58s past w1_st)
        add_harmonic(wave_coda, 0.88, 1.02, 240.0, amp=0.22)  # b2: next word onset ("pro-")
        add_harmonic(wave_coda, 1.06, 1.22, 340.0, amp=0.18)
        add_harmonic(wave_coda, 1.26, 1.44, 360.0, amp=0.18)

        asr_coda_cross = [
            {"word": "replacement", "startSec": 0.06, "endSec": 0.86, "probability": 0.94},
            {"word": "processors", "startSec": 0.86, "endSec": 1.46, "probability": 0.94},
        ]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_coda, sr, text="replacement processors", asr_words=asr_coda_cross
            ),
            [],
        )

        # 3. Genuine cross-boundary onset vowel restart ("covers roughly six", non-digit word2)
        #    where trailing quiet in word2 lowers pair p75 (merging pair_nuclei to 3) while
        #    distinct voiced bursts in [w1_st, w2_en] count 4 >= exp_syl_pair + 1: MUST flag ["roughly"].
        wave_stut = np.zeros(n_samples, dtype=np.float32)
        add_harmonic(wave_stut, 0.04, 0.22, 180.0, amp=0.34)
        add_harmonic(wave_stut, 0.34, 0.48, 240.0, amp=0.24, fade_ms=0.0)
        add_harmonic(wave_stut, 0.48, 0.60, 240.0, amp=0.032, fade_ms=0.0)
        add_harmonic(wave_stut, 0.60, 0.74, 240.0, amp=0.24, fade_ms=0.0)
        add_harmonic(wave_stut, 0.80, 0.90, 320.0, amp=0.14)
        add_harmonic(wave_stut, 0.98, 1.08, 360.0, amp=0.14)

        asr_stut = [
            {"word": "covers", "startSec": 0.02, "endSec": 0.28, "probability": 0.98},
            {"word": "roughly", "startSec": 0.28, "endSec": 0.65, "probability": 0.88},
            {"word": "six", "startSec": 0.65, "endSec": 1.54, "probability": 0.95},
        ]
        stut_issues = audio_quality.detect_acoustic_stutter(
            wave_stut, sr, text="covers roughly six", asr_words=asr_stut
        )
        self.assertEqual(len(stut_issues), 1)
        self.assertEqual(stut_issues[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(stut_issues[0]["words"], ["roughly"])

    def test_v441_silent_stop_closure_barrier_post_rebound_valley_and_left_liaison(self):
        import soundfile as sf
        from types import SimpleNamespace

        sr = 16000
        dur = 1.60
        n_samp = int(sr * dur)
        t = np.linspace(0, dur, n_samp, endpoint=False, dtype=np.float32)

        def voiced_seg(st: float, en: float, amp: float = 0.24) -> np.ndarray:
            out = np.zeros(n_samp, dtype=np.float32)
            i0, i1 = int(st * sr), int(en * sr)
            out[i0:i1] = (amp * np.sin(2 * np.pi * 220.0 * t[i0:i1])).astype(np.float32)
            return out

        def high_zcr_seg(st: float, en: float, amp: float = 0.09) -> np.ndarray:
            out = np.zeros(n_samp, dtype=np.float32)
            i0, i1 = int(st * sr), int(en * sr)
            out[i0:i1] = (amp * np.sin(2 * np.pi * 5000.0 * t[i0:i1])).astype(np.float32)
            return out

        # Case A: "SpaceX's Terafab arrangement" — 50ms dead-silent /t/ stop closure [0.38..0.43]
        # separates trailing -s [0.31..0.38] from Terafab /t^h/ burst [0.43..0.48].
        wave_t = (
            voiced_seg(0.02, 0.20)       # "Space-"
            + high_zcr_seg(0.20, 0.26)   # "-x-"
            + voiced_seg(0.26, 0.31)     # "-e-"
            + high_zcr_seg(0.31, 0.38)   # "-s"
            + high_zcr_seg(0.43, 0.48)   # /t^h/ aspiration burst of "Terafab" after [0.38..0.43] silence
            + voiced_seg(0.48, 0.92)     # "-erafab"
            + voiced_seg(0.98, 1.38)     # "arrangement"
        )
        asr_t = [
            {"word": " SpaceX's", "startSec": 0.02, "endSec": 0.48, "probability": 0.95},
            {"word": " Terafab", "startSec": 0.48, "endSec": 0.92, "probability": 0.48},
            {"word": " arrangement", "startSec": 0.98, "endSec": 1.38, "probability": 0.97},
        ]

        class PlosivePreservingSliceModel:
            def __init__(self):
                self.captured = []

            def transcribe(self, wav_path, *args, **kwargs):
                clip_arr, _ = sf.read(wav_path, dtype="float32")
                self.captured.append(clip_arr)
                pad_n = int(0.18 * sr)
                raw = clip_arr[pad_n:-pad_n]
                lead = raw[: min(raw.size, int(0.11 * sr))]
                sib_frames = sum(
                    1
                    for i in range(0, max(0, lead.size - int(0.025 * sr) + 1), int(0.010 * sr))
                    if float(np.sqrt(np.mean(lead[i : i + int(0.025 * sr)] ** 2))) >= 0.015
                    and float(np.mean(lead[i : i + int(0.025 * sr) - 1] * lead[i + 1 : i + int(0.025 * sr)] < 0)) >= 0.35
                )
                tok = " Terafab." if sib_frames >= 3 else " parafab."
                words = [SimpleNamespace(word=tok, start=0.18, end=0.58, probability=0.68)]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        model_t = PlosivePreservingSliceModel()
        iss_t = audio_quality.verify_whisper_smoothed_stutters(
            "SpaceX's Terafab arrangement", asr_t, wave_t, sr, model_t, language="en", slice_budget=[2]
        )
        self.assertEqual(iss_t, [], f"Expected /t^h/ burst preserved past silent closure barrier, got {iss_t}")
        self.assertEqual(len(model_t.captured), 1)

        # Case B: Post-rebound valley extension ("Type Option A" on left-shifted ASR where w_en sits at /p/ closure)
        wave_opt = (
            voiced_seg(0.02, 0.30)       # "Type"
            + voiced_seg(0.34, 0.52)     # "Op-"
            + voiced_seg(0.58, 0.76)     # "-tion" after [0.52..0.58] /p/ closure
            + voiced_seg(0.76, 0.80, amp=0.025)  # brief post-rebound valley between "Option" and "A"
            + voiced_seg(0.80, 1.26)     # "A"
        )
        asr_opt = [
            {"word": " Type", "startSec": 0.02, "endSec": 0.32, "probability": 0.96},
            {"word": " Option", "startSec": 0.34, "endSec": 0.56, "probability": 0.50},
            {"word": " A", "startSec": 0.56, "endSec": 1.26, "probability": 0.96},
        ]

        class LengthCheckingSliceModel:
            def __init__(self, tok: str = " Option"):
                self._tok = tok
                self.captured_durs = []

            def transcribe(self, wav_path, *args, **kwargs):
                clip_arr, _ = sf.read(wav_path, dtype="float32")
                pad_n = int(0.18 * sr)
                raw_dur = (clip_arr.size - 2 * pad_n) / float(sr)
                self.captured_durs.append(raw_dur)
                tok = self._tok if raw_dur >= 0.38 else " Up"
                words = [SimpleNamespace(word=tok, start=0.18, end=0.52, probability=0.68)]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        model_opt = LengthCheckingSliceModel()
        iss_opt = audio_quality.verify_whisper_smoothed_stutters(
            "Type Option A", asr_opt, wave_opt, sr, model_opt, language="en", slice_budget=[2]
        )
        self.assertEqual(iss_opt, [], f"Expected post-rebound valley extension to capture full 'Option', got {iss_opt}")
        self.assertEqual(len(model_opt.captured_durs), 1)
        self.assertGreaterEqual(model_opt.captured_durs[0], 0.38)

        # Case C: Left consonant liaison ("Type Option" -> "Boption"/"Poption", "make arrangements" -> "Garrangements")
        wave_lia, sr_l, asr_lia = self._phrase_audio([
            ("Type", 0.26, 0.0), ("Option", 0.36, 0.0), ("A.", 0.26, 0.0),
        ])
        asr_lia[1]["probability"] = 0.52

        class FixedSliceModel:
            def __init__(self, tokens):
                self._tokens = tokens

            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=wd, start=0.18 + 0.14 * idx, end=0.32 + 0.14 * idx, probability=prob)
                    for idx, (wd, prob) in enumerate(self._tokens)
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        for lia_tok in (" Boption", " Poption"):
            iss_lia = audio_quality.verify_whisper_smoothed_stutters(
                "Type Option A.", asr_lia, wave_lia, sr_l, FixedSliceModel([(lia_tok, 0.66)]), language="en", slice_budget=[2]
            )
            self.assertEqual(iss_lia, [], f"Expected left liaison '{lia_tok}' to clear 'Option', got {iss_lia}")

        wave_arr, sr_a, asr_arr = self._phrase_audio([
            ("make", 0.26, 0.0), ("arrangements", 0.42, 0.0), ("now.", 0.26, 0.0),
        ])
        asr_arr[1]["probability"] = 0.52
        self.assertEqual(
            audio_quality.verify_whisper_smoothed_stutters(
                "make arrangements now.",
                asr_arr,
                wave_arr,
                sr_a,
                FixedSliceModel([(" Garrangements", 0.65)]),
                language="en",
                slice_budget=[2],
            ),
            [],
        )

    def test_v441_recover_unaligned_words_leading_prefix_no_vad_splice_and_true_omission_guard(self):
        import soundfile as sf
        from types import SimpleNamespace

        wave, sr, _ = self._phrase_audio([
            ("Type", 0.30, 0.05),
            ("Option", 0.32, 0.02),
            ("A", 0.30, 0.04),
            ("if", 0.24, 0.02),
            ("you", 0.24, 0.02),
            ("think.", 0.32, 0.0),
        ])
        wav_path = os.path.join(self.dir, "lead_prefix_v441.wav")
        sf.write(wav_path, wave, sr, subtype="PCM_16")
        dur = round(wave.size / float(sr), 3)

        class StubLeadingModel:
            def __init__(self, words_spec):
                self.calls = 0
                self._spec = words_spec

            def transcribe(self, *_args, **_kwargs):
                self.calls += 1
                words = [
                    SimpleNamespace(word=wd, start=st, end=en, probability=pr)
                    for wd, st, en, pr in self._spec
                ]
                return [SimpleNamespace(words=words, text=" ".join(w[0].strip() for w in self._spec))], SimpleNamespace(language="en")

        # Subcase 1: VAD swallowed "Type" and emitted 0.0000-prob "Option" anchored later.
        det_collapsed = [
            {"word": " Option", "startSec": 0.24, "endSec": 0.76, "probability": 0.0},
            {"word": " A", "startSec": 0.78, "endSec": 1.08, "probability": 0.99},
            {"word": " if", "startSec": 1.12, "endSec": 1.36, "probability": 0.98},
            {"word": " you", "startSec": 1.38, "endSec": 1.62, "probability": 0.99},
            {"word": " think.", "startSec": 1.64, "endSec": 1.96, "probability": 0.99},
        ]
        stub_ok = StubLeadingModel([
            (" Type", 0.08, 0.40, 0.99),
            (" Option", 0.45, 0.77, 0.56),
            (" A", 0.79, 1.09, 0.99),
            (" if", 1.12, 1.36, 0.98),
        ])
        spliced = audio_quality.recover_unaligned_words(
            wav_path,
            det_collapsed,
            dur,
            stub_ok,
            language="en",
            slice_budget=[3],
            audio_data=wave,
            sample_rate=sr,
            text="Type Option A if you think.",
        )
        self.assertEqual(stub_ok.calls, 1)
        self.assertEqual(
            [audio_quality.clean_word(w["word"]) for w in spliced],
            ["type", "option", "a", "if", "you", "think"],
        )

        # Subcase 2: True omission of leading word ("Type" genuinely absent in audio) must NOT fabricate it
        det_omitted = [
            {"word": " Option", "startSec": 0.10, "endSec": 0.42, "probability": 0.96},
            {"word": " A", "startSec": 0.44, "endSec": 0.74, "probability": 0.99},
            {"word": " if", "startSec": 0.78, "endSec": 1.02, "probability": 0.98},
            {"word": " you", "startSec": 1.04, "endSec": 1.28, "probability": 0.99},
            {"word": " think.", "startSec": 1.30, "endSec": 1.62, "probability": 0.99},
        ]
        stub_missing = StubLeadingModel([
            (" Option", 0.10, 0.42, 0.97),
            (" A", 0.44, 0.74, 0.99),
            (" if", 0.78, 1.02, 0.98),
        ])
        not_fabricated = audio_quality.recover_unaligned_words(
            wav_path,
            det_omitted,
            dur,
            stub_missing,
            language="en",
            slice_budget=[3],
            audio_data=wave,
            sample_rate=sr,
            text="Type Option A if you think.",
        )
        self.assertEqual(
            [audio_quality.clean_word(w["word"]) for w in not_fabricated],
            ["option", "a", "if", "you", "think"],
        )
        raw_miss = audio_quality.analyze_word_alignment_issues(
            "Type Option A if you think.", not_fabricated, language="en", core_scope=True
        )
        core_miss = audio_quality._reduce_to_core_defects(raw_miss, not_fabricated)
        self.assertTrue(
            any(it["code"] == "MISSING_WORD" and "type" in it.get("words", []) for it in core_miss),
            f"Expected MISSING_WORD for genuinely omitted 'type', got {core_miss}",
        )

    def test_v442_phonetic_key_nse_nts_homophones_and_lexicon_bleed_trim(self):
        # 1. English /ns/ <-> /nts/ exact homophone pairs (-nse <-> -nts)
        for w_nse, w_nts in [
            ("assistance", "assistants"),
            ("patience", "patients"),
            ("presence", "presents"),
            ("instance", "instants"),
            ("residence", "residents"),
        ]:
            self.assertTrue(
                audio_quality.are_words_equivalent(w_nse, w_nts),
                f"Expected exact /ns/~/nts/ homophones '{w_nse}' == '{w_nts}'",
            )
        # Distinct words must never collapse
        for w_a, w_b in [
            ("assistance", "assist"),
            ("expense", "experts"),
            ("sense", "since"),
            ("patience", "patient"),
        ]:
            self.assertFalse(
                audio_quality.are_words_equivalent(w_a, w_b),
                f"Distinct words '{w_a}' vs '{w_b}' must remain separate",
            )

        # 2. _verify_asr_substitution_with_lexicon trims left/right neighbor bleed while preserving stutters
        from types import SimpleNamespace

        wave, sr, asr_words = self._phrase_audio([
            ("chore", 0.30, 0.0),
            ("assistance", 0.42, 0.0),
            ("now", 0.28, 0.0),
        ])
        t_st = asr_words[1]["startSec"]
        t_en = asr_words[1]["endSec"]
        dur = round(wave.size / float(sr), 3)

        class BleedSliceModel:
            def __init__(self, tokens):
                self._tokens = tokens

            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=wd, start=0.10 + 0.14 * idx, end=0.22 + 0.14 * idx, probability=pr)
                    for idx, (wd, pr) in enumerate(self._tokens)
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        ok_bleed = audio_quality._verify_asr_substitution_with_lexicon(
            raw_src_word="assistance",
            src_clean="assistance",
            t_start=t_st,
            t_end=t_en,
            w_prob=0.78,
            audio_data=wave,
            sample_rate=sr,
            whisper_model=BleedSliceModel([(" or", 0.646), (" assistance", 0.936)]),
            language="en",
            total_dur=dur,
            slice_budget=[2],
            secondary_reasons=[],
            prev_src_clean="chore",
            next_src_clean="now",
        )
        self.assertTrue(ok_bleed, "Expected left bleed 'or' from 'chore' trimmed before verifying 'assistance'")

        # Genuine onset stutter must NOT be trimmed as neighbor bleed
        bad_stut = audio_quality._verify_asr_substitution_with_lexicon(
            raw_src_word="assistance",
            src_clean="assistance",
            t_start=t_st,
            t_end=t_en,
            w_prob=0.68,
            audio_data=wave,
            sample_rate=sr,
            whisper_model=BleedSliceModel([(" ass", 0.58), (" assistance", 0.91)]),
            language="en",
            total_dur=dur,
            slice_budget=[2],
            secondary_reasons=[],
            prev_src_clean="chore",
            next_src_clean="now",
        )
        self.assertFalse(bad_stut, "Prefix stutter 'ass assistance' must NOT be trimmed as neighbor bleed")

    def test_v442_recover_unaligned_words_flush_zero_onset_pad_and_non_overlapping_splice(self):
        import soundfile as sf
        from types import SimpleNamespace

        sr = 16000
        dur = 2.00
        n_samp = int(sr * dur)
        t = np.linspace(0, dur, n_samp, endpoint=False, dtype=np.float32)
        wave = np.zeros(n_samp, dtype=np.float32)
        # Flush-zero onset at 0.015s (NO 0.10s leading zeros like _phrase_audio)
        for st, en, freq in [
            (0.015, 0.24, 220.0),  # "Type"
            (0.26, 0.56, 250.0),   # "Option"
            (0.58, 0.86, 230.0),   # "A"
            (0.90, 1.14, 210.0),   # "if"
            (1.16, 1.40, 210.0),   # "you"
            (1.42, 1.76, 240.0),   # "think"
        ]:
            i0, i1 = int(st * sr), int(en * sr)
            wave[i0:i1] = (0.24 * np.sin(2 * np.pi * freq * (t[i0:i1] - st))).astype(np.float32)

        wav_path = os.path.join(self.dir, "flush_zero_v442.wav")
        sf.write(wav_path, wave, sr, subtype="PCM_16")

        class PadInspectLeadingModel:
            def transcribe(self, path_arg, *_args, **_kwargs):
                arr, _ = sf.read(path_arg, dtype="float32")
                # Count leading near-zero samples before first active signal
                active_idx = int(np.argmax(np.abs(arr) >= 0.025))
                lead_sil_sec = active_idx / float(sr)
                # Simulate Whisper dropping "Type" unless padded >= 0.20s; shift returned timestamps by lead pad
                pad_off = lead_sil_sec - 0.015
                if lead_sil_sec >= 0.20:
                    spec = [
                        (" Type", pad_off + 0.00, pad_off + 0.24, 0.88),
                        (" Option", pad_off + 0.24, pad_off + 0.56, 0.45),
                        (" A", pad_off + 0.56, pad_off + 0.88, 0.98),
                        (" if", pad_off + 0.88, pad_off + 1.14, 0.97),
                    ]
                else:
                    spec = [
                        (" Option", 0.00, 0.30, 0.0),
                        (" A", 0.58, 0.86, 0.98),
                    ]
                words = [SimpleNamespace(word=wd, start=st, end=en, probability=pr) for wd, st, en, pr in spec]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        det_collapsed = [
            {"word": " Option", "startSec": 0.00, "endSec": 0.30, "probability": 0.0},
            {"word": " A", "startSec": 0.58, "endSec": 0.86, "probability": 0.98},
            {"word": " if", "startSec": 0.90, "endSec": 1.14, "probability": 0.97},
            {"word": " you", "startSec": 1.16, "endSec": 1.40, "probability": 0.99},
            {"word": " think.", "startSec": 1.42, "endSec": 1.76, "probability": 0.99},
        ]
        spliced = audio_quality.recover_unaligned_words(
            wav_path,
            det_collapsed,
            dur,
            PadInspectLeadingModel(),
            language="en",
            slice_budget=[3],
            audio_data=wave,
            sample_rate=sr,
            text="Type Option A if you think.",
        )
        self.assertEqual(
            [audio_quality.clean_word(w["word"]) for w in spliced],
            ["type", "option", "a", "if", "you", "think"],
        )
        self.assertLess(spliced[0]["startSec"], 0.08, f"Expected lead_pad_sec subtracted from spliced[0]: {spliced[0]}")

        # Subcase 2: Non-overlapping splice guard skips overlapping anchor (`prev_pref_en > det_j_st + 0.06`)
        wave_cont = wave.copy()
        wave_cont[int(0.56 * sr) : int(0.58 * sr)] = wave_cont[int(0.54 * sr)]
        class OverlapAnchorModel:
            def transcribe(self, path_arg, *_args, **_kwargs):
                arr, _ = sf.read(path_arg, dtype="float32")
                active_idx = int(np.argmax(np.abs(arr) >= 0.025))
                pad_off = max(0.0, active_idx / float(sr) - 0.015)
                spec = [
                    (" Type", pad_off + 0.00, pad_off + 0.24, 0.88),
                    (" Option", pad_off + 0.24, pad_off + 0.72, 0.75),  # extends past det[1] startSec=0.56!
                    (" A", pad_off + 0.72, pad_off + 0.88, 0.97),
                    (" if", pad_off + 0.90, pad_off + 1.14, 0.97),
                ]
                words = [SimpleNamespace(word=wd, start=st, end=en, probability=pr) for wd, st, en, pr in spec]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        det_overlap = [
            {"word": " Option", "startSec": 0.00, "endSec": 0.30, "probability": 0.0},
            {"word": " A", "startSec": 0.56, "endSec": 0.86, "probability": 0.98},
            {"word": " if", "startSec": 0.90, "endSec": 1.14, "probability": 0.97},
            {"word": " you", "startSec": 1.16, "endSec": 1.40, "probability": 0.99},
            {"word": " think.", "startSec": 1.42, "endSec": 1.76, "probability": 0.99},
        ]
        spliced_clean = audio_quality.recover_unaligned_words(
            wav_path,
            det_overlap,
            dur,
            OverlapAnchorModel(),
            language="en",
            slice_budget=[3],
            audio_data=wave_cont,
            sample_rate=sr,
            text="Type Option A if you think.",
        )
        for idx_w in range(1, len(spliced_clean)):
            self.assertLessEqual(
                float(spliced_clean[idx_w - 1]["endSec"]),
                float(spliced_clean[idx_w]["startSec"]) + 0.06,
                f"Overlapping timestamps across splice boundary: {spliced_clean[idx_w - 1]} -> {spliced_clean[idx_w]}",
            )

    def test_v442_homorganic_cluster_stop_masking_and_non_homorganic_guard(self):
        from types import SimpleNamespace
        import soundfile as sf

        sr = 16000
        dur = 1.40
        n_samp = int(sr * dur)
        t = np.linspace(0, dur, n_samp, endpoint=False, dtype=np.float32)

        def vseg(st: float, en: float, amp: float = 0.22) -> np.ndarray:
            buf = np.zeros(n_samp, dtype=np.float32)
            i0, i1 = int(st * sr), int(en * sr)
            buf[i0:i1] = (amp * np.sin(2 * np.pi * 220.0 * t[i0:i1])).astype(np.float32)
            return buf

        def fseg(st: float, en: float, amp: float = 0.08) -> np.ndarray:
            buf = np.zeros(n_samp, dtype=np.float32)
            i0, i1 = int(st * sr), int(en * sr)
            buf[i0:i1] = (amp * np.sin(2 * np.pi * 5200.0 * t[i0:i1])).astype(np.float32)
            return buf

        # 1. Case 4 Homorganic cluster-final stop masking ("lithography mask creation", /sk#k/)
        wave_cluster = (
            vseg(0.02, 0.38)       # "lithography" ending with -y
            + vseg(0.40, 0.62)     # "ma-" vowel of "mask"
            + fseg(0.62, 0.69)     # "-s-" fricative of "mask"
            # [0.69..0.725]: 35ms silent homorganic velar /k/ closure
            + fseg(0.725, 0.76)    # /k/ release
            + vseg(0.76, 1.24)     # "creation"
        )
        asr_cluster = [
            {"word": " lithography", "startSec": 0.02, "endSec": 0.38, "probability": 0.96},
            {"word": " mass", "startSec": 0.40, "endSec": 0.71, "probability": 0.61},
            {"word": " creation", "startSec": 0.72, "endSec": 1.24, "probability": 0.97},
        ]
        dec_ok, _ = audio_quality._evaluate_coarticulatory_assimilation(
            sw="mask",
            aw="mass",
            next_src_w="creation",
            t_start=0.40,
            t_end=0.71,
            w_prob=0.61,
            gap_to_next_asr=0.01,
            gap_from_prev_asr=0.02,
            asr_words=asr_cluster,
            j1=1,
            audio_data=wave_cluster,
            sample_rate=sr,
            whisper_model=None,
            language="en",
            total_dur=dur,
            eff_speed=1.0,
            slice_budget=None,
        )
        self.assertEqual(dec_ok, "pass", "Expected homorganic velar cluster masking ('mask creation' -> 'mass') to pass")

        # Homorganic alveolar cluster (/st#t/, "fast track" -> "fas track")
        dec_st, _ = audio_quality._evaluate_coarticulatory_assimilation(
            sw="fast",
            aw="fas",
            next_src_w="track",
            t_start=0.40,
            t_end=0.71,
            w_prob=0.64,
            gap_to_next_asr=0.01,
            gap_from_prev_asr=0.02,
            asr_words=asr_cluster,
            j1=1,
            audio_data=wave_cluster,
            sample_rate=sr,
            whisper_model=None,
            language="en",
            total_dur=dur,
            eff_speed=1.0,
            slice_budget=None,
        )
        self.assertEqual(dec_st, "pass", "Expected homorganic alveolar cluster masking ('fast track' -> 'fas') to pass")

        # Non-homorganic guard: "mask fabrication" (/k/ vs /f/) MUST NOT pass
        dec_non_hom, _ = audio_quality._evaluate_coarticulatory_assimilation(
            sw="mask",
            aw="mass",
            next_src_w="fabrication",
            t_start=0.40,
            t_end=0.71,
            w_prob=0.61,
            gap_to_next_asr=0.01,
            gap_from_prev_asr=0.02,
            asr_words=asr_cluster,
            j1=1,
            audio_data=wave_cluster,
            sample_rate=sr,
            whisper_model=None,
            language="en",
            total_dur=dur,
            eff_speed=1.0,
            slice_budget=None,
        )
        self.assertNotEqual(dec_non_hom, "pass", "Non-homorganic 'mask fabrication' must not auto-pass")

        # Continuous waveform without closure guard MUST NOT pass
        wave_no_clos = vseg(0.02, 0.38) + vseg(0.40, 1.24)
        dec_no_clos, _ = audio_quality._evaluate_coarticulatory_assimilation(
            sw="mask",
            aw="mass",
            next_src_w="creation",
            t_start=0.40,
            t_end=0.71,
            w_prob=0.61,
            gap_to_next_asr=0.01,
            gap_from_prev_asr=0.02,
            asr_words=asr_cluster,
            j1=1,
            audio_data=wave_no_clos,
            sample_rate=sr,
            whisper_model=None,
            language="en",
            total_dur=dur,
            eff_speed=1.0,
            slice_budget=None,
        )
        self.assertNotEqual(dec_no_clos, "pass", "Cluster stop masking without boundary closure must not pass")

        # 2. verify_whisper_smoothed_stutters: left-shifted w_en extends to /k/ closure + trims -y -> -ee bleed
        asr_v3_shift = [
            {"word": " lithography", "startSec": 0.02, "endSec": 0.38, "probability": 0.96},
            {"word": " mask", "startSec": 0.40, "endSec": 0.56, "probability": 0.50},
            {"word": " creation", "startSec": 0.56, "endSec": 1.24, "probability": 0.96},
        ]

        class RightClosureInspectModel:
            def __init__(self):
                self.durs = []

            def transcribe(self, path_arg, *_args, **_kwargs):
                clip_arr, _ = sf.read(path_arg, dtype="float32")
                pad_n = int(0.18 * sr)
                raw_dur = (clip_arr.size - 2 * pad_n) / float(sr)
                self.durs.append(raw_dur)
                if raw_dur >= 0.30:
                    spec = [(" Fee", 0.34, 0.12, 0.22), (" mask.", 0.80, 0.24, 0.46)]
                else:
                    spec = [(" photolithography", 0.48, 0.12, 0.38)]  # 6 syllables hallucination
                words = [SimpleNamespace(word=wd, start=st, end=en, probability=pr) for wd, pr, st, en in spec]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        model_rc = RightClosureInspectModel()
        iss_rc = audio_quality.verify_whisper_smoothed_stutters(
            "lithography mask creation",
            asr_v3_shift,
            wave_cluster,
            sr,
            model_rc,
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(iss_rc, [], f"Expected right-closure extension + '-y -> Fee' left trim to clear, got {iss_rc}")
        self.assertEqual(len(model_rc.durs), 1)
        self.assertGreaterEqual(model_rc.durs[0], 0.30, f"Right bound failed to extend past left-shifted w_en: {model_rc.durs}")

    def test_v442_vstop_onset_closure_rejects_prev_voiced_syllable_and_finds_shifted_closure(self):
        from types import SimpleNamespace
        import soundfile as sf

        sr = 16000
        dur = 1.55
        n_samp = int(sr * dur)
        t = np.linspace(0, dur, n_samp, endpoint=False, dtype=np.float32)

        def vseg(st: float, en: float, amp: float = 0.22) -> np.ndarray:
            buf = np.zeros(n_samp, dtype=np.float32)
            i0, i1 = int(st * sr), int(en * sr)
            buf[i0:i1] = (amp * np.sin(2 * np.pi * 220.0 * t[i0:i1])).astype(np.float32)
            return buf

        def sibseg(st: float, en: float, amp: float = 0.09) -> np.ndarray:
            buf = np.zeros(n_samp, dtype=np.float32)
            i0, i1 = int(st * sr), int(en * sr)
            buf[i0:i1] = (amp * np.sin(2 * np.pi * 5000.0 * t[i0:i1])).astype(np.float32)
            return buf

        # "Austin Terafab unveiling":
        # - 0.24..0.27: Austin's internal /t/ closure
        # - 0.27..0.44: "-in" loud voiced vowel (Whisper sets speech_onset early at 0.35s!)
        # - 0.44..0.47: Terafab's TRUE initial /t/ closure
        # - 0.47..0.52: Terafab /t^h/ burst + "-erafab" [0.52..0.96]
        wave_at = (
            vseg(0.02, 0.24)
            # [0.24..0.27]: Austin internal /t/ closure
            + vseg(0.27, 0.44)
            # [0.44..0.47]: Terafab true initial /t/ closure
            + sibseg(0.47, 0.52)
            + vseg(0.52, 0.96)
            + vseg(1.00, 1.44)
        )
        asr_at = [
            {"word": " Austin", "startSec": 0.02, "endSec": 0.35, "probability": 0.95},
            {"word": " Terafab", "startSec": 0.35, "endSec": 0.96, "probability": 0.38},
            {"word": " unveiling", "startSec": 1.00, "endSec": 1.44, "probability": 0.97},
        ]

        class OnsetInspectModel:
            def transcribe(self, path_arg, *_args, **_kwargs):
                clip_arr, _ = sf.read(path_arg, dtype="float32")
                pad_n = int(0.18 * sr)
                raw = clip_arr[pad_n:-pad_n]
                # Check if leading 140ms of slice still includes Austin's "-in" low-ZCR voiced vowel before /t^h/ burst
                win_len = int(0.025 * sr)
                hop = int(0.010 * sr)
                lead = raw[: min(raw.size, int(0.16 * sr))]
                voiced_lead_frames = sum(
                    1
                    for i in range(0, max(0, lead.size - win_len + 1), hop)
                    if float(np.sqrt(np.mean(lead[i : i + win_len] ** 2))) >= 0.030
                    and float(np.mean(lead[i : i + win_len - 1] * lead[i + 1 : i + win_len] < 0)) < 0.18
                )
                if voiced_lead_frames >= 4:
                    spec = [(" Dintera", 0.56, 0.12, 0.36), (" Fab", 0.84, 0.38, 0.58)]
                else:
                    spec = [(" Terafab", 0.68, 0.12, 0.56)]
                words = [SimpleNamespace(word=wd, start=st, end=en, probability=pr) for wd, pr, st, en in spec]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        iss_at = audio_quality.verify_whisper_smoothed_stutters(
            "Austin Terafab unveiling",
            asr_at,
            wave_at,
            sr,
            OnsetInspectModel(),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(iss_at, [], f"Expected shifted closure at 0.44..0.47s to skip Austin's '-in' vowel, got {iss_at}")

        # Regression guard (B3-Seg72): quiet pre-voicing ramp (amp=0.032, rms~0.0226) after /t^h/ burst
        # before stressed vowel must NOT trigger syllabic barrier and clip /t^h/.
        wave_spx = (
            vseg(0.02, 0.24)
            + sibseg(0.24, 0.32, amp=0.08)   # "-X's"
            # [0.32..0.37]: 50ms silent /t/ closure
            + sibseg(0.37, 0.42, amp=0.09)   # /t^h/ aspiration burst
            + vseg(0.42, 0.48, amp=0.032)    # 60ms quiet pre-voicing ramp into vowel
            + vseg(0.48, 0.92, amp=0.24)     # stressed "-erafab" vowel
            + vseg(0.98, 1.40, amp=0.22)     # "arrangement"
        )
        asr_spx = [
            {"word": " SpaceX's", "startSec": 0.02, "endSec": 0.42, "probability": 0.96},
            {"word": " Terafab", "startSec": 0.42, "endSec": 0.92, "probability": 0.54},
            {"word": " arrangement", "startSec": 0.98, "endSec": 1.40, "probability": 0.99},
        ]

        class PlosiveKeepModel:
            def transcribe(self, path_arg, *_args, **_kwargs):
                clip_arr, _ = sf.read(path_arg, dtype="float32")
                pad_n = int(0.18 * sr)
                raw = clip_arr[pad_n:-pad_n]
                lead = raw[: min(raw.size, int(0.12 * sr))]
                win_len = int(0.025 * sr)
                hop = int(0.010 * sr)
                sib_frames = sum(
                    1
                    for i in range(0, max(0, lead.size - win_len + 1), hop)
                    if float(np.sqrt(np.mean(lead[i : i + win_len] ** 2))) >= 0.015
                    and float(np.mean(lead[i : i + win_len - 1] * lead[i + 1 : i + win_len] < 0)) >= 0.35
                )
                tok = " Terafab" if sib_frames >= 3 else " parafab"
                words = [SimpleNamespace(word=tok, start=0.18, end=0.58, probability=0.68)]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        iss_spx = audio_quality.verify_whisper_smoothed_stutters(
            "SpaceX's Terafab arrangement",
            asr_spx,
            wave_spx,
            sr,
            PlosiveKeepModel(),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(iss_spx, [], f"Quiet pre-voicing ramp must not block silent closure / /t^h/ burst, got {iss_spx}")

        # Subcase B: _matches_with_fused_left_liaison handles coda-syllable bleed ("Dintera Fab" after "Austin")
        class FixedDinteraModel:
            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=" Dintera", start=0.12, end=0.36, probability=0.55),
                    SimpleNamespace(word=" Fab", start=0.38, end=0.58, probability=0.82),
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        iss_lia = audio_quality.verify_whisper_smoothed_stutters(
            "Austin Terafab unveiling",
            asr_at,
            wave_at,
            sr,
            FixedDinteraModel(),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(iss_lia, [], f"Expected unstressed coda-syllable bleed 'Dintera Fab' after 'Austin' cleared, got {iss_lia}")

        # Negative stutter guard: genuine onset stutter "Te Terafab" must still flag SUSPECTED_STUTTER
        class RealStutterModel:
            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=" Te", start=0.12, end=0.26, probability=0.52),
                    SimpleNamespace(word= " Terafab", start=0.28, end=0.58, probability=0.88),
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        iss_real = audio_quality.verify_whisper_smoothed_stutters(
            "Austin Terafab unveiling",
            asr_at,
            wave_at,
            sr,
            RealStutterModel(),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(len(iss_real), 1, f"Expected real stutter 'Te Terafab' still flagged, got {iss_real}")
        self.assertEqual(iss_real[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(iss_real[0]["words"], ["terafab"])

    def test_v443_estimate_expected_syllables_ces_ges_oes_and_stutter_slice_clear(self):
        from types import SimpleNamespace

        # 1. English syllabic -ces/-ges/-oes plurals & 3rd-person singulars must keep their syllable
        for w, exp in (
            ("convinces", 3),
            ("services", 3),
            ("surfaces", 3),
            ("sentences", 3),
            ("challenges", 3),
            ("potatoes", 3),
            ("advantages", 4),
            ("percentages", 4),
            ("prices", 2),
            ("changes", 2),
            ("clauses", 2),
            ("heroes", 2),
            ("clause", 1),
            ("makes", 1),
            ("types", 1),
            ("shares", 1),
        ):
            self.assertEqual(
                audio_quality._estimate_expected_syllables(w),
                exp,
                f"Unexpected syllable count for {w!r}",
            )

        # 2. Clean 3-syllable 'convinces' [0.50..1.02] where syl 1 & 2 share nasal spectral shape must not flag
        sr = 16000
        dur = 1.40
        n_samp = int(sr * dur)
        t = np.linspace(0, dur, n_samp, endpoint=False, dtype=np.float32)
        wave = np.zeros(n_samp, dtype=np.float32)

        def add_tone(st: float, en: float, f1: float, f2: float, amp: float = 0.24) -> None:
            i0, i1 = int(st * sr), int(en * sr)
            seg_t = t[i0:i1]
            sig = (0.65 * np.sin(2 * np.pi * f1 * seg_t) + 0.35 * np.sin(2 * np.pi * f2 * seg_t)).astype(np.float32)
            fn = min(int(0.008 * sr), sig.size // 4)
            if fn >= 2:
                r = np.linspace(0.0, 1.0, fn, dtype=np.float32)
                sig[:fn] *= r
                sig[-fn:] *= r[::-1]
            wave[i0:i1] += amp * sig

        add_tone(0.10, 0.36, 290.0, 580.0, amp=0.20)  # "clause"
        add_tone(0.52, 0.64, 190.0, 380.0, amp=0.24)  # "con-"
        add_tone(0.69, 0.81, 190.0, 380.0, amp=0.24)  # "-vin-" (0.05s nasal closure valley)
        add_tone(0.90, 1.00, 260.0, 520.0, amp=0.18)  # "-ces"
        add_tone(1.06, 1.24, 230.0, 460.0, amp=0.18)  # "you"

        asr_words = [
            {"word": " clause", "startSec": 0.10, "endSec": 0.36, "probability": 0.999},
            {"word": " convinces", "startSec": 0.50, "endSec": 1.02, "probability": 0.999},
            {"word": " you", "startSec": 1.06, "endSec": 1.24, "probability": 1.0},
        ]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave, sr, text="clause convinces you", asr_words=asr_words, language="en"
            ),
            [],
        )

        # 3. Tier-2 whisper_model guard clears high-confidence equal-matched Pass 1 false triggers,
        #    while preserving confirmed stutters
        wave_int = np.zeros(n_samp, dtype=np.float32)
        t_int = t

        def add_int(st: float, en: float, f1: float, f2: float, amp: float = 0.24) -> None:
            i0, i1 = int(st * sr), int(en * sr)
            seg_t = t_int[i0:i1]
            sig = (0.65 * np.sin(2 * np.pi * f1 * seg_t) + 0.35 * np.sin(2 * np.pi * f2 * seg_t)).astype(np.float32)
            wave_int[i0:i1] += amp * sig

        add_int(0.04, 0.16, 300.0, 600.0, amp=0.20)  # "we"
        add_int(0.22, 0.34, 190.0, 380.0, amp=0.24)  # b1
        add_int(0.39, 0.51, 190.0, 380.0, amp=0.24)  # b2 (0.05s valley)
        add_int(0.56, 0.68, 190.0, 380.0, amp=0.24)  # b3 -> 3 bursts inside 2-syllable 'intend'
        add_int(0.76, 0.96, 310.0, 620.0, amp=0.20)  # "now"
        asr_int = [
            {"word": " we", "startSec": 0.04, "endSec": 0.16, "probability": 0.99},
            {"word": " intend", "startSec": 0.20, "endSec": 0.70, "probability": 0.99},
            {"word": " now", "startSec": 0.76, "endSec": 0.96, "probability": 0.99},
        ]

        class CleanIntendModel:
            def transcribe(self, *_args, **_kwargs):
                words = [SimpleNamespace(word=" intend", start=0.20, end=0.62, probability=0.88)]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        class StutteredIntendModel:
            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=" in", start=0.20, end=0.34, probability=0.65),
                    SimpleNamespace(word=" intend", start=0.38, end=0.68, probability=0.85),
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_int,
                sr,
                text="we intend now",
                asr_words=asr_int,
                language="en",
                whisper_model=CleanIntendModel(),
                slice_budget=[2],
            ),
            [],
        )
        stut_confirmed = audio_quality.detect_acoustic_stutter(
            wave_int,
            sr,
            text="we intend now",
            asr_words=asr_int,
            language="en",
            whisper_model=StutteredIntendModel(),
            slice_budget=[2],
        )
        self.assertEqual(len(stut_confirmed), 1, f"Expected stutter confirmed, got {stut_confirmed}")
        self.assertEqual(stut_confirmed[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(stut_confirmed[0]["words"], ["intend"])

    def test_v443_pass2_whole_word_repeat_rejects_voiceless_onset_swap_out_and_keeps_real_repeat(self):
        sr = 24000
        dur = 2.0
        n_samp = int(sr * dur)
        t = np.linspace(0, dur, n_samp, endpoint=False, dtype=np.float32)

        def voiced(buf: np.ndarray, st: float, en: float, f1: float, f2: float, amp: float) -> None:
            i0, i1 = int(st * sr), int(en * sr)
            seg_t = t[i0:i1]
            sig = (0.65 * np.sin(2 * np.pi * f1 * seg_t) + 0.35 * np.sin(2 * np.pi * f2 * seg_t)).astype(np.float32)
            buf[i0:i1] += amp * sig

        # Subcase A: "to swap out a worn" where /sw/ is 170ms low-energy high-ZCR fricative + /a/ 160ms + /p/ closure 80ms + /au/ 160ms
        wave_swap = np.zeros(n_samp, dtype=np.float32)
        voiced(wave_swap, 0.08, 0.16, 180.0, 540.0, amp=0.14)  # "to"
        i_s0, i_s1 = int(0.18 * sr), int(0.35 * sr)
        wave_swap[i_s0:i_s1] = (0.048 * np.sin(2 * np.pi * 6200.0 * t[i_s0:i_s1])).astype(np.float32)  # /sw/ voiceless fricative (zcr ~ 0.52, rms ~ 0.034 < wb_speech_thresh)
        voiced(wave_swap, 0.36, 0.52, 200.0, 600.0, amp=0.34)  # /a/ vowel in "swap"
        # [0.52 .. 0.60]: silent /p/ closure
        voiced(wave_swap, 0.60, 0.76, 200.0, 600.0, amp=0.28)  # /au/ vowel in "out"
        voiced(wave_swap, 0.87, 1.02, 310.0, 740.0, amp=0.14)  # "a"
        voiced(wave_swap, 1.04, 1.38, 260.0, 680.0, amp=0.18)  # "worn"

        asr_swap = [
            {"word": " to", "startSec": 0.08, "endSec": 0.18, "probability": 0.999},
            {"word": " swap", "startSec": 0.18, "endSec": 0.55, "probability": 0.999},
            {"word": " out", "startSec": 0.55, "endSec": 0.79, "probability": 0.9995},
            {"word": " a", "startSec": 0.79, "endSec": 1.02, "probability": 1.0},
            {"word": " worn", "startSec": 1.02, "endSec": 1.38, "probability": 0.97},
        ]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_swap, sr, text="to swap out a worn", asr_words=asr_swap, language="en"
            ),
            [],
            "Clean 'swap out' with voiceless /sw/ onset + /p/ closure must not false-trigger REPEATED_WORD 'out'",
        )

        # Subcase B: Positive guard — genuine backward-absorbed repeat "for out out" MUST still flag REPEATED_WORD 'out'
        wave_rep = np.zeros(n_samp, dtype=np.float32)
        voiced(wave_rep, 0.22, 0.42, 300.0, 900.0, amp=0.14)   # voiced "for"
        voiced(wave_rep, 0.48, 0.76, 200.0, 600.0, amp=0.30)   # "out" #1 (absorbed into 'for' span)
        # [0.76 .. 0.84]: 80ms valley
        voiced(wave_rep, 0.84, 1.12, 200.0, 600.0, amp=0.30)   # "out" #2
        asr_rep = [
            {"word": " for", "startSec": 0.20, "endSec": 0.78, "probability": 0.92},
            {"word": " out", "startSec": 0.78, "endSec": 1.12, "probability": 0.98},
        ]
        rep_issues = audio_quality.detect_acoustic_stutter(
            wave_rep, sr, text="for out", asr_words=asr_rep, language="en"
        )
        rep_only = [i for i in rep_issues if i["code"] == "REPEATED_WORD"]
        self.assertEqual(len(rep_only), 1, f"Expected genuine backward-absorbed repeat 'out' flagged, got {rep_issues}")
        self.assertEqual(rep_only[0]["words"], ["out"])

    def test_v443_twin_span_disjoint_slice_catches_coarticulated_whole_word_repeat(self):
        from types import SimpleNamespace

        sr = 16000
        dur = 2.20
        n_samp = int(sr * dur)
        wave = np.zeros(n_samp, dtype=np.float32)

        def add_voiced_block(st: float, en: float, f1: float, f2: float, env: np.ndarray | float) -> None:
            i0, i1 = int(st * sr), int(en * sr)
            t_loc = np.arange(i1 - i0, dtype=np.float32) / sr
            raw = (
                0.60 * np.sin(2 * np.pi * f1 * t_loc)
                + 0.28 * np.sin(2 * np.pi * f2 * t_loc)
                + 0.12 * np.sin(2 * np.pi * (2.0 * f2) * t_loc)
            ).astype(np.float32)
            wave[i0:i1] += raw * env

        # 0.30s two-syllable voiced envelope with non-silent sonorant boundaries (like "legal")
        n_leg = int(0.30 * sr)
        x_leg = np.linspace(0.0, 1.0, n_leg, dtype=np.float32)
        env_leg = (
            0.075
            + 0.22 * np.exp(-((x_leg - 0.27) / 0.13) ** 2)
            + 0.19 * np.exp(-((x_leg - 0.75) / 0.13) ** 2)
        ).astype(np.float32)

        add_voiced_block(0.04, 0.24, 310.0, 620.0, 0.18)       # "thirty"
        add_voiced_block(0.26, 0.46, 270.0, 540.0, 0.18)       # "day"
        add_voiced_block(0.50, 0.80, 180.0, 360.0, env_leg)    # "legal" #1
        add_voiced_block(0.80, 1.10, 180.0, 360.0, env_leg)    # "legal" #2 (continuously voiced /l/ boundary!)
        add_voiced_block(1.12, 1.44, 270.0, 810.0, 0.20)       # "exit"
        add_voiced_block(1.48, 1.80, 340.0, 680.0, 0.16)       # "clause"

        asr_words = [
            {"word": " thirty", "startSec": 0.04, "endSec": 0.24, "probability": 0.99},
            {"word": " day", "startSec": 0.26, "endSec": 0.46, "probability": 0.99},
            {"word": " legal", "startSec": 0.50, "endSec": 0.80, "probability": 0.98},
            {"word": " exit", "startSec": 0.80, "endSec": 1.44, "probability": 0.995},
            {"word": " clause", "startSec": 1.48, "endSec": 1.80, "probability": 0.99},
        ]

        class TwinLegalModel:
            def transcribe(self, path_arg, *_args, **_kwargs):
                clip_arr, _ = sf.read(path_arg, dtype="float32")
                # pad = 0.18s each side -> clip1 ~ 0.34s raw (~0.70s total), clip2 ~ 0.64s raw (~1.00s total)
                raw_dur = (clip_arr.size - int(0.36 * sr)) / float(sr)
                if raw_dur < 0.48:
                    words = [SimpleNamespace(word=" Illegal.", start=0.18, end=0.48, probability=0.66)]
                else:
                    words = [
                        SimpleNamespace(word=" Legal", start=0.18, end=0.46, probability=0.58),
                        SimpleNamespace(word=" exit.", start=0.46, end=0.78, probability=0.79),
                    ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        class CleanNoRepeatModel:
            def transcribe(self, path_arg, *_args, **_kwargs):
                clip_arr, _ = sf.read(path_arg, dtype="float32")
                raw_dur = (clip_arr.size - int(0.36 * sr)) / float(sr)
                if raw_dur < 0.48:
                    words = [SimpleNamespace(word=" legal", start=0.18, end=0.48, probability=0.90)]
                else:
                    words = [SimpleNamespace(word=" exit.", start=0.18, end=0.58, probability=0.92)]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        # Subcase A: Coarticulated repeated "legal legal" caught as REPEATED_WORD even with prob >= 0.98
        iss_a = audio_quality.verify_whisper_smoothed_stutters(
            "thirty day legal exit clause",
            asr_words,
            wave,
            sr,
            TwinLegalModel(),
            language="en",
            slice_budget=[2],
        )
        rep_a = [i for i in iss_a if i["code"] == "REPEATED_WORD"]
        self.assertEqual(len(rep_a), 1, f"Expected REPEATED_WORD 'legal', got {iss_a}")
        self.assertEqual(rep_a[0]["words"], ["legal"])

        # Subcase B: Intentional script repeat "legal legal" must NOT flag
        asr_words_int = [
            {"word": " thirty", "startSec": 0.04, "endSec": 0.24, "probability": 0.99},
            {"word": " day", "startSec": 0.26, "endSec": 0.46, "probability": 0.99},
            {"word": " legal", "startSec": 0.50, "endSec": 0.80, "probability": 0.98},
            {"word": " legal", "startSec": 0.80, "endSec": 1.10, "probability": 0.98},
            {"word": " exit", "startSec": 1.12, "endSec": 1.44, "probability": 0.995},
            {"word": " clause", "startSec": 1.48, "endSec": 1.80, "probability": 0.99},
        ]
        self.assertEqual(
            audio_quality.verify_whisper_smoothed_stutters(
                "thirty day legal legal exit clause",
                asr_words_int,
                wave,
                sr,
                TwinLegalModel(),
                language="en",
                slice_budget=[2],
            ),
            [],
        )

        # Subcase C: Clean disjoint slice verification returning no second 'legal' must NOT flag
        self.assertEqual(
            audio_quality.verify_whisper_smoothed_stutters(
                "thirty day legal exit clause",
                asr_words,
                wave,
                sr,
                CleanNoRepeatModel(),
                language="en",
                slice_budget=[2],
            ),
            [],
        )

    def test_v444_homophones_crews_cruz_and_exact_pairs(self):
        for a, b in (
            ("crews", "cruz"),
            ("crews", "cruise"),
            ("brows", "browse"),
            ("days", "daze"),
            ("ways", "weighs"),
            ("rows", "rose"),
            ("knows", "nose"),
            ("blew", "blue"),
            ("flew", "flu"),
            ("chews", "choose"),
            ("board", "bored"),
            ("poured", "pored"),
            ("soar", "sore"),
            ("core", "corps"),
            ("pole", "poll"),
            ("stake", "steak"),
            ("mail", "male"),
            ("tail", "tale"),
            ("sail", "sale"),
            ("pain", "pane"),
            ("hall", "haul"),
        ):
            self.assertTrue(audio_quality.are_words_equivalent(a, b), f"Expected {a} ~= {b}")
            self.assertTrue(audio_quality.are_words_equivalent(b, a), f"Expected {b} ~= {a}")

        for a, b in (("crews", "claws"), ("rows", "rules"), ("board", "broad"), ("pain", "pine")):
            self.assertFalse(audio_quality.are_words_equivalent(a, b), f"Expected {a} != {b}")

    def test_v444_isolated_slice_clears_stutter_ignores_neighbor_coda_bleed(self):
        from types import SimpleNamespace

        sr = 24000
        dur = 1.60
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        wave = np.zeros_like(t)

        def add_block(st: float, en: float, f1: float, f2: float, amp: float = 0.24) -> None:
            i0, i1 = int(st * sr), int(en * sr)
            seg_t = t[i0:i1]
            sig = (0.65 * np.sin(2 * np.pi * f1 * seg_t) + 0.35 * np.sin(2 * np.pi * f2 * seg_t)).astype(np.float32)
            wave[i0:i1] += amp * sig

        add_block(0.06, 0.34, 280.0, 640.0, amp=0.20)  # "decade"
        # 4 bursts inside 3-syllable "reinventing" (w_dur=0.74 >= 0.66) -> Pass 1 trigger
        for b_st, b_en in ((0.40, 0.53), (0.58, 0.71), (0.76, 0.89), (0.94, 1.07)):
            add_block(b_st, b_en, 195.0, 420.0, amp=0.25)
        add_block(1.16, 1.36, 300.0, 600.0, amp=0.20)  # "today"

        asr_words = [
            {"word": " decade", "startSec": 0.06, "endSec": 0.36, "probability": 0.99},
            {"word": " reinventing", "startSec": 0.38, "endSec": 1.12, "probability": 0.99},
            {"word": " today", "startSec": 1.16, "endSec": 1.36, "probability": 0.99},
        ]

        class BleedModel:
            def __init__(self, tokens):
                self._tokens = tokens

            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=wd, start=st, end=en, probability=pr)
                    for wd, st, en, pr in self._tokens
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        # Left neighbor coda bleed ("It" p=0.30 from /d/, "Kate" p=0.31 devoiced /-kət/ from 'decade')
        # and right neighbor onset bleed ("to" p=0.28 from 'today') must trim cleanly
        for bleed_tokens in (
            [(" It", 0.14, 0.22, 0.30), (" reinventing", 0.24, 0.82, 0.92)],
            [(" Kate", 0.14, 0.22, 0.31), (" reinventing", 0.24, 0.82, 0.96)],
            [(" reinventing", 0.18, 0.72, 0.91), (" to", 0.74, 0.84, 0.28)],
        ):
            self.assertEqual(
                audio_quality.detect_acoustic_stutter(
                    wave,
                    sr,
                    text="decade reinventing today",
                    asr_words=asr_words,
                    language="en",
                    whisper_model=BleedModel(bleed_tokens),
                    slice_budget=[2],
                ),
                [],
                f"Expected neighbor bleed {bleed_tokens} cleared",
            )

        # Genuine onset prefix stutter must NEVER be trimmed away as bleed
        bad = audio_quality.detect_acoustic_stutter(
            wave,
            sr,
            text="decade reinventing today",
            asr_words=asr_words,
            language="en",
            whisper_model=BleedModel([(" re", 0.16, 0.26, 0.32), (" reinventing", 0.28, 0.84, 0.90)]),
            slice_budget=[2],
        )
        self.assertGreaterEqual(len(bad), 1, f"Expected stutter preserved for 're reinventing', got {bad}")
        self.assertTrue(
            all(i["code"] == "SUSPECTED_STUTTER" and i["words"] == ["reinventing"] for i in bad),
            bad,
        )

        # Low-confidence smoothed single-token slice (< min_clear_prob) must NOT clear genuine acoustic stutter
        low_prob_bad = audio_quality.detect_acoustic_stutter(
            wave,
            sr,
            text="decade reinventing today",
            asr_words=asr_words,
            language="en",
            whisper_model=BleedModel([(" reinventing", 0.18, 0.82, 0.47)]),
            slice_budget=[2],
        )
        self.assertGreaterEqual(len(low_prob_bad), 1, f"Expected low-prob smoothed slice preserved, got {low_prob_bad}")
        self.assertTrue(
            all(i["code"] == "SUSPECTED_STUTTER" and i["words"] == ["reinventing"] for i in low_prob_bad),
            low_prob_bad,
        )

    def test_v444_reanchor_does_not_strand_word_on_unvoiced_sibilant_coda(self):
        sr = 24000
        dur = 2.10
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        def build_base_wave() -> np.ndarray:
            w = np.zeros_like(t)

            def add_v(st: float, en: float, f1: float, f2: float, amp: float = 0.22) -> None:
                i0, i1 = int(st * sr), int(en * sr)
                seg = t[i0:i1]
                w[i0:i1] += amp * (0.65 * np.sin(2 * np.pi * f1 * seg) + 0.35 * np.sin(2 * np.pi * f2 * seg)).astype(np.float32)

            add_v(0.08, 0.28, 220.0, 560.0, amp=0.18)  # "its"
            add_v(0.32, 0.66, 200.0, 520.0, amp=0.22)  # "targets" vowel stem
            # 80ms unvoiced high-ZCR /ts/ coda at [0.66..0.74]
            s0, s1 = int(0.66 * sr), int(0.74 * sr)
            w[s0:s1] = (0.042 * np.sin(2 * np.pi * 6100.0 * t[s0:s1])).astype(np.float32)
            return w

        text = "its targets or not done"
        # Subcase A: [targets + /ts/] -> [0.36s silence] -> ["or" + "not" fluent together]
        # Whisper stretches "or" start onto /ts/ at 0.66s; reanchor must NOT strand "or" before the pause
        wave_a = build_base_wave()
        for st, en, f1, f2 in ((1.10, 1.28, 180.0, 500.0), (1.28, 1.56, 210.0, 620.0), (1.60, 1.92, 240.0, 580.0)):
            i0, i1 = int(st * sr), int(en * sr)
            seg = t[i0:i1]
            wave_a[i0:i1] += 0.22 * (0.65 * np.sin(2 * np.pi * f1 * seg) + 0.35 * np.sin(2 * np.pi * f2 * seg)).astype(np.float32)

        asr_a = [
            {"word": " its", "startSec": 0.08, "endSec": 0.30, "probability": 0.99},
            {"word": " targets", "startSec": 0.32, "endSec": 0.66, "probability": 0.99},
            {"word": " or", "startSec": 0.66, "endSec": 1.28, "probability": 0.98},
            {"word": " not", "startSec": 1.28, "endSec": 1.56, "probability": 0.99},
            {"word": " done", "startSec": 1.60, "endSec": 1.92, "probability": 0.99},
        ]
        reanchored_a = audio_quality.reanchor_asr_word_timestamps(asr_a, wave_a, sr, text=text)
        self.assertGreaterEqual(
            reanchored_a[2]["startSec"],
            1.02,
            f"Expected 'or' shifted past unvoiced /ts/ and silence pause, got {reanchored_a}",
        )
        pauses_a = audio_quality.detect_phrase_internal_pauses(text, reanchored_a, wave_a, sr, speed=1.0)
        self.assertEqual(pauses_a, [], f"Expected zero false abnormal pause on 'or not', got {pauses_a}")

        # Subcase B: Positive guard — genuine voiced "or" BEFORE 0.38s pause before "not" STILL flags
        wave_b = build_base_wave()
        for st, en, f1, f2 in ((0.76, 0.92, 180.0, 500.0), (1.30, 1.58, 210.0, 620.0), (1.62, 1.94, 240.0, 580.0)):
            i0, i1 = int(st * sr), int(en * sr)
            seg = t[i0:i1]
            wave_b[i0:i1] += 0.22 * (0.65 * np.sin(2 * np.pi * f1 * seg) + 0.35 * np.sin(2 * np.pi * f2 * seg)).astype(np.float32)

        asr_b = [
            {"word": " its", "startSec": 0.08, "endSec": 0.30, "probability": 0.99},
            {"word": " targets", "startSec": 0.32, "endSec": 0.74, "probability": 0.99},
            {"word": " or", "startSec": 0.76, "endSec": 0.92, "probability": 0.99},
            {"word": " not", "startSec": 1.30, "endSec": 1.58, "probability": 0.99},
            {"word": " done", "startSec": 1.62, "endSec": 1.94, "probability": 0.99},
        ]
        reanchored_b = audio_quality.reanchor_asr_word_timestamps(asr_b, wave_b, sr, text=text)
        pauses_b = audio_quality.detect_phrase_internal_pauses(text, reanchored_b, wave_b, sr, speed=1.0)
        self.assertTrue(
            any(iss["words"] == ["or", "not"] for iss in pauses_b),
            f"Expected real pause between voiced 'or' and 'not' flagged, got {pauses_b}",
        )

    def test_v444_post_comma_meaning_heavy_subject_exempt_while_short_garden_path_flagged(self):
        # Subcase A: Heavy >= 4-word embedded subject tolerates breathing pause up to 0.45s
        text_heavy = "Tests confirming the new local campus could operate well."
        audio_ok, sr, words_ok = self._phrase_audio(
            [
                ("Tests", 0.22, 0.0),
                ("confirming", 0.28, 0.0),
                ("the", 0.14, 0.0),
                ("new", 0.18, 0.0),
                ("local", 0.22, 0.0),
                ("campus", 0.26, 0.38),
                ("could", 0.20, 0.0),
                ("operate", 0.26, 0.0),
                ("well", 0.22, 0.0),
            ]
        )
        self.assertEqual(audio_quality.detect_phrase_internal_pauses(text_heavy, words_ok, audio_ok, sr), [])

        audio_too_long, sr, words_too_long = self._phrase_audio(
            [
                ("Tests", 0.22, 0.0),
                ("confirming", 0.28, 0.0),
                ("the", 0.14, 0.0),
                ("new", 0.18, 0.0),
                ("local", 0.22, 0.0),
                ("campus", 0.26, 0.52),
                ("could", 0.20, 0.0),
                ("operate", 0.26, 0.0),
                ("well", 0.22, 0.0),
            ]
        )
        heavy_long = audio_quality.detect_phrase_internal_pauses(text_heavy, words_too_long, audio_too_long, sr)
        self.assertTrue(any(i["words"] == ["campus", "could"] for i in heavy_long), heavy_long)

        # Subcase B: Post-punctuation participial connector ', meaning' with >= 3-word subject is exempt
        text_meaning = "The upgrade arrived, meaning older regional power grids stay stable."
        audio_m, sr, words_m = self._phrase_audio(
            [
                ("The", 0.14, 0.0),
                ("upgrade", 0.24, 0.0),
                ("arrived,", 0.24, 0.15),
                ("meaning", 0.24, 0.0),
                ("older", 0.20, 0.0),
                ("regional", 0.24, 0.0),
                ("power", 0.22, 0.0),
                ("grids", 0.22, 0.38),
                ("stay", 0.20, 0.0),
                ("stable", 0.24, 0.0),
            ]
        )
        self.assertEqual(audio_quality.detect_phrase_internal_pauses(text_meaning, words_m, audio_m, sr), [])

        # Subcase C: Short embedded subject ('a local store' -> 3 words, < 9 syllables) still flags abnormal pause before 'could'
        text_short = "Tests showing a local store could close."
        audio_s, sr, words_s = self._phrase_audio(
            [
                ("Tests", 0.22, 0.0),
                ("showing", 0.24, 0.0),
                ("a", 0.12, 0.0),
                ("local", 0.20, 0.0),
                ("store", 0.22, 0.40),
                ("could", 0.20, 0.0),
                ("close", 0.24, 0.0),
            ]
        )
        short_issues = audio_quality.detect_phrase_internal_pauses(text_short, words_s, audio_s, sr)
        self.assertTrue(any(i["words"] == ["store", "could"] for i in short_issues), short_issues)

    def test_v444_intra_word_cluster_hitch_explicitly_caught_and_clean_ref_passes(self):
        from types import SimpleNamespace

        sr = 24000
        dur = 1.90
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        def build_explicitly(hitch: bool) -> tuple[np.ndarray, list[dict]]:
            w = np.zeros_like(t)

            def add_v(st: float, en: float, f1: float, f2: float, amp: float = 0.22) -> None:
                i0, i1 = int(st * sr), int(en * sr)
                seg = t[i0:i1]
                w[i0:i1] += amp * (0.65 * np.sin(2 * np.pi * f1 * seg) + 0.35 * np.sin(2 * np.pi * f2 * seg)).astype(np.float32)

            def add_glide(st: float, en: float, f1_a: float, f1_b: float, f2_a: float, f2_b: float, amp: float = 0.22) -> None:
                i0, i1 = int(st * sr), int(en * sr)
                n_loc = i1 - i0
                ph1 = 2.0 * np.pi * np.cumsum(np.linspace(f1_a, f1_b, n_loc, dtype=np.float64)) / float(sr)
                ph2 = 2.0 * np.pi * np.cumsum(np.linspace(f2_a, f2_b, n_loc, dtype=np.float64)) / float(sr)
                w[i0:i1] += (amp * (0.65 * np.sin(ph1) + 0.35 * np.sin(ph2))).astype(np.float32)

            add_v(0.06, 0.20, 340.0, 880.0, amp=0.18)  # "the"
            add_v(0.24, 0.56, (175.0 if hitch else 680.0), (450.0 if hitch else 1950.0), amp=0.20)  # "prospectus"
            if hitch:
                # /ɪk/ voiced nucleus [0.60..0.72], then >= 0.30s unvoiced cluster stall with >= 6 frames sibilant + silence, then /splɪsɪtli/ voiced [1.04..1.42]
                add_v(0.60, 0.72, 220.0, 580.0, amp=0.22)
                s0, s1 = int(0.75 * sr), int(0.87 * sr)
                w[s0:s1] = (0.045 * np.sin(2 * np.pi * 6200.0 * t[s0:s1])).astype(np.float32)
                add_v(1.04, 1.42, 210.0, 540.0, amp=0.22)
                add_v(1.48, 1.76, 295.0, 740.0, amp=0.19)  # "warned"
                asr = [
                    {"word": " the", "startSec": 0.06, "endSec": 0.20, "probability": 0.99},
                    {"word": " prospectus", "startSec": 0.24, "endSec": 0.56, "probability": 0.99},
                    # Deliberately compress w_en=1.02 and stretch next word [1.02..1.76] to exercise c_ext_end
                    {"word": " explicitly", "startSec": 0.60, "endSec": 1.02, "probability": 0.96},
                    {"word": " warned", "startSec": 1.02, "endSec": 1.76, "probability": 0.99},
                ]
            else:
                add_glide(0.60, 1.06, 185.0, 265.0, 470.0, 670.0, amp=0.22)  # "explicitly"
                add_v(1.10, 1.38, 295.0, 740.0, amp=0.19)  # "warned"
                asr = [
                    {"word": " the", "startSec": 0.06, "endSec": 0.20, "probability": 0.99},
                    {"word": " prospectus", "startSec": 0.24, "endSec": 0.56, "probability": 0.99},
                    {"word": " explicitly", "startSec": 0.60, "endSec": 1.06, "probability": 0.98},
                    {"word": " warned", "startSec": 1.10, "endSec": 1.38, "probability": 0.99},
                ]
            return w, asr

        class TriggerCModel:
            def __init__(self, tokens):
                self._tokens = tokens

            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=wd, start=st, end=en, probability=pr)
                    for wd, st, en, pr in self._tokens
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        wave_bad, asr_bad = build_explicitly(hitch=True)
        for obs_tokens in (
            [(" ik", 0.16, 0.28, 0.55), (" explicitly", 0.52, 0.92, 0.90)],
            [(" It's", 0.16, 0.28, 0.65), (" explicitly", 0.52, 0.92, 0.99)],
        ):
            bad_issues = audio_quality.verify_whisper_smoothed_stutters(
                "the prospectus explicitly warned",
                asr_bad,
                wave_bad,
                sr,
                TriggerCModel(obs_tokens),
                language="en",
                slice_budget=[2],
            )
            self.assertEqual(len(bad_issues), 1, f"Expected trigger_c to flag 'explicitly' for {obs_tokens}, got {bad_issues}")
            self.assertEqual(bad_issues[0]["code"], "SUSPECTED_STUTTER")
            self.assertEqual(bad_issues[0]["words"], ["explicitly"])

        wave_ref, asr_ref = build_explicitly(hitch=False)
        ref_issues = audio_quality.verify_whisper_smoothed_stutters(
            "the prospectus explicitly warned",
            asr_ref,
            wave_ref,
            sr,
            TriggerCModel([(" explicitly", 0.18, 0.64, 0.94)]),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(ref_issues, [], f"Expected clean reference 'explicitly' to pass, got {ref_issues}")

    def test_v444_inter_word_detached_double_click_hitch_caught_and_punctuated_or_single_release_exempt(self):
        sr = 24000
        dur = 1.60
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        def build_inter_word(clicks: list[tuple[float, float]]) -> tuple[np.ndarray, list[dict]]:
            w = np.zeros_like(t)

            def add_v(st: float, en: float, f1: float, f2: float, amp: float = 0.22) -> None:
                i0, i1 = int(st * sr), int(en * sr)
                seg = t[i0:i1]
                w[i0:i1] += amp * (0.65 * np.sin(2 * np.pi * f1 * seg) + 0.35 * np.sin(2 * np.pi * f2 * seg)).astype(np.float32)

            add_v(0.06, 0.24, 230.0, 520.0, amp=0.20)  # "photos"
            add_v(0.28, 0.54, 210.0, 500.0, amp=0.22)  # "revealed" -> end voiced at 0.54
            for c_st, c_en in clicks:
                c0, c1 = int(c_st * sr), int(c_en * sr)
                w[c0:c1] = (0.018 * np.sin(2 * np.pi * 5600.0 * t[c0:c1])).astype(np.float32)
            # "acres" voiced starts at 0.86 -> vv_gap = 0.32s in [0.24, 0.55]
            add_v(0.86, 1.18, 220.0, 540.0, amp=0.22)
            add_v(1.22, 1.44, 200.0, 480.0, amp=0.18)  # "of"
            asr = [
                {"word": " photos", "startSec": 0.06, "endSec": 0.24, "probability": 0.99},
                {"word": " revealed", "startSec": 0.28, "endSec": 0.56, "probability": 0.99},
                {"word": " acres", "startSec": 0.85, "endSec": 1.18, "probability": 0.99},
                {"word": " of", "startSec": 1.22, "endSec": 1.44, "probability": 0.99},
            ]
            return w, asr

        # Two detached clicks at [0.58..0.61] and [0.66..0.69] -> pre_sil=0.04s, post_sil=0.17s
        double_clicks = [(0.58, 0.61), (0.66, 0.69)]
        wave_bad, asr_bad = build_inter_word(double_clicks)
        bad_issues = audio_quality.detect_acoustic_stutter(
            wave_bad, sr, text="photos revealed acres of", asr_words=asr_bad, language="en"
        )
        self.assertEqual(len(bad_issues), 1, f"Expected Pass 3 double-click hitch caught, got {bad_issues}")
        self.assertEqual(bad_issues[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(bad_issues[0]["words"], ["revealed", "acres"])

        # Exempt when separated by punctuation ("revealed, acres")
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_bad, sr, text="photos revealed, acres of", asr_words=asr_bad, language="en"
            ),
            [],
        )

        # Exempt when only a single normal stop-release click is present
        wave_single, asr_single = build_inter_word([(0.58, 0.61)])
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_single, sr, text="photos revealed acres of", asr_words=asr_single, language="en"
            ),
            [],
        )

    def test_v446_inter_word_detached_coda_sibilant_echo_caught_without_false_positives(self):
        sr = 24000
        dur = 1.65
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        def _synth_sibilant(seg_t: np.ndarray, amp: float) -> np.ndarray:
            # High-frequency energy (5.2–8.4 kHz) matching unvoiced /s/ acoustics (high ZCR, hf_ratio >= 0.65)
            sig = (
                0.45 * np.sin(2 * np.pi * 5400.0 * seg_t)
                + 0.35 * np.sin(2 * np.pi * 6700.0 * seg_t)
                + 0.25 * np.sin(2 * np.pi * 8100.0 * seg_t)
            )
            return (amp * sig).astype(np.float32)

        def _synth_breath(seg_t: np.ndarray, amp: float) -> np.ndarray:
            # Low/mid-frequency breath / inhale energy (350–1600 Hz)
            sig = (
                0.55 * np.sin(2 * np.pi * 420.0 * seg_t)
                + 0.45 * np.sin(2 * np.pi * 980.0 * seg_t)
                + 0.25 * np.sin(2 * np.pi * 1550.0 * seg_t)
            )
            return (amp * sig).astype(np.float32)

        def build_case(
            detached_kind: str = "sibilant",
            detached_span: tuple[float, float] | None = (0.625, 0.805),
            we_start: float = 1.02,
            w1_raw: str = " unless",
            w2_raw: str = " we",
        ) -> tuple[np.ndarray, list[dict]]:
            w = np.zeros_like(t)

            def add_v(st: float, en: float, f1: float, f2: float, amp: float = 0.20) -> None:
                i0, i1 = int(st * sr), int(en * sr)
                seg = t[i0:i1]
                w[i0:i1] += amp * (0.65 * np.sin(2 * np.pi * f1 * seg) + 0.35 * np.sin(2 * np.pi * f2 * seg)).astype(np.float32)

            # "Unless": voiced nucleus [0.12..0.42], natural coda /s/ [0.42..0.55]
            add_v(0.12, 0.42, 210.0, 520.0, amp=0.20)
            c0, c1 = int(0.42 * sr), int(0.55 * sr)
            w[c0:c1] += _synth_sibilant(t[c0:c1], amp=0.075)

            if detached_span is not None:
                d0, d1 = int(detached_span[0] * sr), int(detached_span[1] * sr)
                if detached_kind == "sibilant":
                    w[d0:d1] += _synth_sibilant(t[d0:d1], amp=0.055)
                elif detached_kind == "breath":
                    w[d0:d1] += _synth_breath(t[d0:d1], amp=0.055)

            # "we" [we_start..we_start+0.18], "can" [+0.20..+0.44]
            add_v(we_start, we_start + 0.18, 220.0, 540.0, amp=0.20)
            add_v(we_start + 0.20, we_start + 0.44, 200.0, 490.0, amp=0.18)

            asr = [
                {"word": w1_raw, "startSec": 0.115, "endSec": 0.805 if detached_span else 0.56, "probability": 0.885},
                {"word": w2_raw, "startSec": we_start, "endSec": we_start + 0.18, "probability": 0.998},
                {"word": " can", "startSec": we_start + 0.20, "endSec": we_start + 0.44, "probability": 0.999},
            ]
            return w, asr

        # 1. Positive: detached coda /s/ echo [0.625..0.805] followed by 215ms silence before "we"
        wave_bad, asr_bad = build_case(detached_kind="sibilant", detached_span=(0.625, 0.805), we_start=1.02)
        bad_issues = audio_quality.detect_acoustic_stutter(
            wave_bad, sr, text="Unless we can", asr_words=asr_bad, language="en"
        )
        self.assertEqual(len(bad_issues), 1, f"Expected Pass 3B detached coda /s/ echo caught, got {bad_issues}")
        self.assertEqual(bad_issues[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(bad_issues[0]["words"], ["unless", "we"])
        self.assertAlmostEqual(bad_issues[0]["timeRange"][0], 0.625, delta=0.03)

        # 2. Negative 1: clean "Unless" with continuous /s/ + 280ms silence (no detached second /s/)
        wave_clean, asr_clean = build_case(detached_span=None, we_start=0.83)
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_clean, sr, text="Unless we can", asr_words=asr_clean, language="en"
            ),
            [],
        )

        # 3. Negative 2: punctuated boundary ("Unless, we can")
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_bad, sr, text="Unless, we can", asr_words=asr_bad, language="en"
            ),
            [],
        )

        # 4. Adjacent sibilant pair ("Unless she can"):
        #    4a. Normal connected speech (continuous /s/+/sh/ without valley) -> NOT flagged
        wave_she_conn, asr_she_conn = build_case(detached_span=None, we_start=0.58, w2_raw=" she")
        sh0, sh1 = int(0.55 * sr), int(0.58 * sr)
        wave_she_conn[sh0:sh1] += _synth_sibilant(t[sh0:sh1], amp=0.060)
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_she_conn, sr, text="Unless she can", asr_words=asr_she_conn, language="en"
            ),
            [],
        )
        #    4b. Normal paused speech ("Unless | [250ms] | [sh-]she can", onset /sh/ attached to "she") -> NOT flagged
        wave_she_pause, asr_she_pause = build_case(detached_span=None, we_start=0.92, w2_raw=" she")
        sh_p0, sh_p1 = int(0.80 * sr), int(0.92 * sr)
        wave_she_pause[sh_p0:sh_p1] += _synth_sibilant(t[sh_p0:sh_p1], amp=0.060)
        asr_she_pause[1]["startSec"] = 0.80
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_she_pause, sr, text="Unless she can", asr_words=asr_she_pause, language="en"
            ),
            [],
        )
        #    4c. Genuine detached coda /s/ echo isolated between two silences ("Unless — [75ms] — sss — [215ms] — she") -> CAUGHT
        wave_she_bad, asr_she_bad = build_case(detached_kind="sibilant", detached_span=(0.625, 0.805), we_start=1.02, w2_raw=" she")
        she_bad_issues = audio_quality.detect_acoustic_stutter(
            wave_she_bad, sr, text="Unless she can", asr_words=asr_she_bad, language="en"
        )
        self.assertEqual(len(she_bad_issues), 1, f"Expected detached /s/ echo on 'Unless she' caught, got {she_bad_issues}")
        self.assertEqual(she_bad_issues[0]["words"], ["unless", "she"])

        # 5. Negative 4: broadband/low-mid breath noise instead of high-frequency sibilant
        wave_breath, asr_breath = build_case(detached_kind="breath", detached_span=(0.625, 0.805), we_start=1.02)
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_breath, sr, text="Unless we can", asr_words=asr_breath, language="en"
            ),
            [],
        )

        # 6. Negative 5: w1 does not end in a sibilant ("until we can")
        wave_nonsib, asr_nonsib = build_case(detached_kind="sibilant", detached_span=(0.625, 0.805), we_start=1.02, w1_raw=" until")
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_nonsib, sr, text="until we can", asr_words=asr_nonsib, language="en"
            ),
            [],
        )

        # 7. Negative 6: high-ZCR burst immediately before w2 (post_sil < 0.04s)
        wave_adj, asr_adj = build_case(detached_kind="sibilant", detached_span=(0.625, 0.805), we_start=0.825)
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_adj, sr, text="Unless we can", asr_words=asr_adj, language="en"
            ),
            [],
        )

    def test_v447_specialists_sts_sibilant_one_metro_pause_and_highway_pair_clear(self):
        sr = 24000
        dur = 1.90
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        def _synth_sibilant(seg_t: np.ndarray, amp: float) -> np.ndarray:
            sig = (
                0.45 * np.sin(2 * np.pi * 5500.0 * seg_t)
                + 0.35 * np.sin(2 * np.pi * 6800.0 * seg_t)
                + 0.25 * np.sin(2 * np.pi * 8200.0 * seg_t)
            )
            return (amp * sig).astype(np.float32)

        def _add_voiced(w: np.ndarray, st: float, en: float, f1: float = 210.0, f2: float = 520.0, amp: float = 0.20) -> None:
            i0, i1 = int(st * sr), int(en * sr)
            seg = t[i0:i1]
            w[i0:i1] += amp * (0.65 * np.sin(2 * np.pi * f1 * seg) + 0.35 * np.sin(2 * np.pi * f2 * seg)).astype(np.float32)

        # --- Part A: Pass 3B on "-sts" followed by numeric word "one" with soft -47 dB breath ---
        def build_specialists_one(coda1_dur: float, coda2_dur: float, add_soft_breath: bool = True) -> tuple[np.ndarray, list[dict]]:
            w = np.zeros_like(t)
            _add_voiced(w, 0.08, 0.38, amp=0.20)  # "specialists" voiced stem
            s1_st, s1_en = 0.38, 0.38 + coda1_dur
            w[int(s1_st * sr) : int(s1_en * sr)] += _synth_sibilant(t[int(s1_st * sr) : int(s1_en * sr)], amp=0.065)
            # /t/ closure valley = 55ms raw zero gap -> 45ms measured at 15ms sliding window
            s2_st = s1_en + 0.055
            s2_en = s2_st + coda2_dur
            w[int(s2_st * sr) : int(s2_en * sr)] += _synth_sibilant(t[int(s2_st * sr) : int(s2_en * sr)], amp=0.060)
            if add_soft_breath:
                # Soft -47 dB breath ripple (RMS ~0.0045, low ZCR) inside post-coda gap
                b0, b1 = int((s2_en + 0.055) * sr), int((s2_en + 0.28) * sr)
                w[b0:b1] += (0.006 * np.sin(2 * np.pi * 650.0 * t[b0:b1])).astype(np.float32)
            one_st = s2_en + 0.415
            _add_voiced(w, one_st, one_st + 0.19, f1=225.0, f2=560.0, amp=0.20)  # "one"
            _add_voiced(w, one_st + 0.22, one_st + 0.46, f1=200.0, f2=480.0, amp=0.19)  # "metro"
            asr = [
                {"word": " specialists", "startSec": 0.08, "endSec": s2_en, "probability": 0.99},
                {"word": " one", "startSec": one_st, "endSec": one_st + 0.19, "probability": 0.99},
                {"word": " metro", "startSec": one_st + 0.22, "endSec": one_st + 0.46, "probability": 0.99},
            ]
            return w, asr

        # A1. Positive: elongated double-/s/ coda (155ms + 45ms + 170ms = 370ms) + soft breath -> CAUGHT
        w_sts_bad, asr_sts_bad = build_specialists_one(0.155, 0.170, add_soft_breath=True)
        sts_issues = audio_quality.detect_acoustic_stutter(
            w_sts_bad, sr, text="specialists one metro", asr_words=asr_sts_bad, language="en"
        )
        self.assertEqual(len(sts_issues), 1, f"Expected elongated '-sts' coda before 'one' caught, got {sts_issues}")
        self.assertEqual(sts_issues[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(sts_issues[0]["words"], ["specialists", "one"])

        # A2. Negative: concise natural "-sts" coda (75ms + 45ms + 75ms = 195ms) -> NOT flagged
        w_sts_ok, asr_sts_ok = build_specialists_one(0.075, 0.075, add_soft_breath=True)
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                w_sts_ok, sr, text="specialists one metro", asr_words=asr_sts_ok, language="en"
            ),
            [],
        )

        # --- Part B: detect_phrase_internal_pauses on small cardinal quantifier + noun ("one | metro") ---
        w_pause = np.zeros_like(t)
        _add_voiced(w_pause, 0.08, 0.42, amp=0.20)  # word 0
        _add_voiced(w_pause, 0.45, 0.65, amp=0.20)  # "one"
        # 330ms silence gap [0.65..0.98]
        _add_voiced(w_pause, 0.98, 1.32, amp=0.20)  # word 2
        _add_voiced(w_pause, 1.35, 1.62, amp=0.20)  # word 3

        asr_one_metro = [
            {"word": " specialists", "startSec": 0.08, "endSec": 0.42, "probability": 0.99},
            {"word": " one", "startSec": 0.45, "endSec": 0.65, "probability": 0.99},
            {"word": " metro", "startSec": 0.98, "endSec": 1.32, "probability": 0.99},
            {"word": " area", "startSec": 1.35, "endSec": 1.62, "probability": 0.99},
        ]
        p_issues = audio_quality.detect_phrase_internal_pauses(
            "specialists one metro area", asr_one_metro, w_pause, sr, speed=1.0
        )
        self.assertEqual(len(p_issues), 1, f"Expected 'one | metro' pause caught, got {p_issues}")
        self.assertEqual(p_issues[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(p_issues[0]["words"], ["one", "metro"])

        # Negative B1: label head ("part one | introduction") -> NOT flagged
        asr_part_one = [
            {"word": " part", "startSec": 0.08, "endSec": 0.42, "probability": 0.99},
            {"word": " one", "startSec": 0.45, "endSec": 0.65, "probability": 0.99},
            {"word": " introduction", "startSec": 0.98, "endSec": 1.32, "probability": 0.99},
            {"word": " overview", "startSec": 1.35, "endSec": 1.62, "probability": 0.99},
        ]
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses("part one introduction overview", asr_part_one, w_pause, sr, speed=1.0),
            [],
        )

        # Negative B2: pronoun head ("the one | company") -> NOT flagged
        asr_the_one = [
            {"word": " the", "startSec": 0.08, "endSec": 0.42, "probability": 0.99},
            {"word": " one", "startSec": 0.45, "endSec": 0.65, "probability": 0.99},
            {"word": " company", "startSec": 0.98, "endSec": 1.32, "probability": 0.99},
            {"word": " grew", "startSec": 1.35, "endSec": 1.62, "probability": 0.99},
        ]
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses("the one company grew", asr_the_one, w_pause, sr, speed=1.0),
            [],
        )

        # --- Part C: verify_whisper_smoothed_stutters Step 3 right-boundary truncation pair re-verify ---
        from types import SimpleNamespace

        w_hw = np.zeros_like(t)
        _add_voiced(w_hw, 0.06, 0.42, amp=0.20)  # "reason"
        # "high-" [0.56..0.79], continuous /w/ glide dip [0.79..0.82] (RMS ~0.075 >= 0.025), "-way" [0.82..1.00], "dread" [1.02..1.42]
        _add_voiced(w_hw, 0.56, 0.79, f1=220.0, f2=540.0, amp=0.20)
        _add_voiced(w_hw, 0.79, 0.82, f1=200.0, f2=480.0, amp=0.11)
        _add_voiced(w_hw, 0.82, 1.00, f1=235.0, f2=570.0, amp=0.22)
        _add_voiced(w_hw, 1.02, 1.42, f1=210.0, f2=500.0, amp=0.20)
        asr_hw = [
            {"word": " reason:", "startSec": 0.06, "endSec": 0.42, "probability": 0.99},
            # Left-shifted primary w_en=0.82 cuts between "high-" and "-way" with degraded prob=0.48
            {"word": " highway", "startSec": 0.56, "endSec": 0.82, "probability": 0.48},
            {"word": " dread.", "startSec": 0.82, "endSec": 1.42, "probability": 0.99},
        ]

        class PairVerifyModel:
            def __init__(self, first_tokens, pair_tokens):
                self._responses = [first_tokens, pair_tokens]
                self.calls = 0

            def transcribe(self, *_args, **_kwargs):
                idx = min(self.calls, len(self._responses) - 1)
                self.calls += 1
                words = [
                    SimpleNamespace(word=wd, start=st, end=en, probability=pr)
                    for wd, st, en, pr in self._responses[idx]
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        # C1. Clean connected "highway dread": truncated single-word slice hears "Hi.", 2-word slice hears "Highway Dread" -> CLEARED
        clean_model = PairVerifyModel(
            [(" Hi.", 0.18, 0.42, 0.34)],
            [(" Highway", 0.18, 0.62, 0.69), (" Dread", 0.62, 1.04, 0.97)],
        )
        hw_clean_issues = audio_quality.verify_whisper_smoothed_stutters(
            "reason: highway dread.", asr_hw, w_hw, sr, clean_model, language="en", slice_budget=[4]
        )
        self.assertEqual(hw_clean_issues, [], f"Expected truncated 'highway' cleared by 2-word verify, got {hw_clean_issues}")
        self.assertEqual(clean_model.calls, 2)

        # C2. Genuine stutter "hi-highway dread": 2-word slice hears 3 tokens ("Hi", "highway", "dread") -> STILL FLAGGED
        stutter_model = PairVerifyModel(
            [(" Hi.", 0.18, 0.42, 0.48)],
            [(" Hi", 0.18, 0.34, 0.55), (" highway", 0.36, 0.72, 0.85), (" dread", 0.74, 1.04, 0.96)],
        )
        hw_bad_issues = audio_quality.verify_whisper_smoothed_stutters(
            "reason: highway dread.", asr_hw, w_hw, sr, stutter_model, language="en", slice_budget=[4]
        )
        self.assertEqual(len(hw_bad_issues), 1, f"Expected genuine stutter on 'highway' preserved, got {hw_bad_issues}")
        self.assertEqual(hw_bad_issues[0]["words"], ["highway"])

    def test_v448_tight_participle_modifier_and_stop_release_bridged_pause(self):
        sr = 24000
        dur = 1.90
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        def _add_voiced(w: np.ndarray, st: float, en: float, f1: float = 215.0, f2: float = 530.0, amp: float = 0.25) -> None:
            i0, i1 = int(st * sr), int(en * sr)
            seg = t[i0:i1]
            w[i0:i1] += amp * (0.65 * np.sin(2 * np.pi * f1 * seg) + 0.35 * np.sin(2 * np.pi * f2 * seg)).astype(np.float32)

        def build_top_medical(post_release_sil: float) -> tuple[np.ndarray, list[dict]]:
            w = np.zeros_like(t)
            _add_voiced(w, 0.05, 0.14, amp=0.22)  # "or"
            _add_voiced(w, 0.16, 0.44, amp=0.24)  # "seeing"
            _add_voiced(w, 0.48, 0.72, amp=0.35)  # "top" vowel (RMS ~0.18)
            # 55ms /p/ stop closure [0.72..0.775], then 60ms weak /p/ release puff [0.775..0.835] (RMS ~0.015, low ZCR)
            p0, p1 = int(0.775 * sr), int(0.835 * sr)
            w[p0:p1] += (0.022 * np.sin(2 * np.pi * 320.0 * t[p0:p1])).astype(np.float32)
            med_st = 0.835 + post_release_sil
            _add_voiced(w, med_st, med_st + 0.30, amp=0.24)  # "medical"
            _add_voiced(w, med_st + 0.32, med_st + 0.68, amp=0.22)  # "specialists"
            asr = [
                {"word": " or", "startSec": 0.05, "endSec": 0.14, "probability": 0.99},
                {"word": " seeing", "startSec": 0.16, "endSec": 0.44, "probability": 0.99},
                {"word": " top", "startSec": 0.48, "endSec": 0.835, "probability": 1.00},
                {"word": " medical", "startSec": med_st, "endSec": med_st + 0.30, "probability": 1.00},
                {"word": " specialists", "startSec": med_st + 0.32, "endSec": med_st + 0.68, "probability": 1.00},
            ]
            return w, asr

        # 1. Positive: 55ms /p/ closure + 60ms weak /p/ puff + 220ms dead silence = 335ms break -> CAUGHT
        w_bad, asr_bad = build_top_medical(post_release_sil=0.22)
        issues = audio_quality.detect_phrase_internal_pauses(
            "or seeing top medical specialists", asr_bad, w_bad, sr, speed=1.0
        )
        self.assertEqual(len(issues), 1, f"Expected 'top | medical' stop-bridged pause caught, got {issues}")
        self.assertEqual(issues[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues[0]["words"], ["top", "medical"])

        # 2. Negative 1: short post-release gap (100ms) -> total ~215ms < 0.30s -> NOT flagged
        w_ok, asr_ok = build_top_medical(post_release_sil=0.10)
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(
                "or seeing top medical specialists", asr_ok, w_ok, sr, speed=1.0
            ),
            [],
        )

        # 3. Negative 2: linking participle predicative complement ("staying strong | medical teams") -> NOT flagged
        asr_link = [
            {"word": " while", "startSec": 0.05, "endSec": 0.14, "probability": 0.99},
            {"word": " staying", "startSec": 0.16, "endSec": 0.44, "probability": 0.99},
            {"word": " strong", "startSec": 0.48, "endSec": 0.835, "probability": 1.00},
            {"word": " medical", "startSec": 1.055, "endSec": 1.355, "probability": 1.00},
            {"word": " teams", "startSec": 1.375, "endSec": 1.735, "probability": 1.00},
        ]
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(
                "while staying strong medical teams", asr_link, w_bad, sr, speed=1.0
            ),
            [],
        )

        # 4. Negative 3: non-modifier noun after participle ("making profit | medical teams") -> NOT flagged
        asr_noun = [
            {"word": " while", "startSec": 0.05, "endSec": 0.14, "probability": 0.99},
            {"word": " making", "startSec": 0.16, "endSec": 0.44, "probability": 0.99},
            {"word": " profit", "startSec": 0.48, "endSec": 0.835, "probability": 1.00},
            {"word": " medical", "startSec": 1.055, "endSec": 1.355, "probability": 1.00},
            {"word": " teams", "startSec": 1.375, "endSec": 1.735, "probability": 1.00},
        ]
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(
                "while making profit medical teams", asr_noun, w_bad, sr, speed=1.0
            ),
            [],
        )

        # 5. Negative 4: punctuated boundary ("or seeing top, medical specialists") -> NOT flagged
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(
                "or seeing top, medical specialists", asr_bad, w_bad, sr, speed=1.0
            ),
            [],
        )

    def test_v449_post_comma_short_subject_verb_approx_and_quant_obj_prep_pauses(self):
        sr = 24000
        dur = 9.0
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        def _add_voiced(w: np.ndarray, st: float, en: float, f1: float = 215.0, f2: float = 530.0, amp: float = 0.24) -> None:
            i0, i1 = int(st * sr), int(en * sr)
            seg = t[i0:i1]
            w[i0:i1] += amp * (0.65 * np.sin(2 * np.pi * f1 * seg) + 0.35 * np.sin(2 * np.pi * f2 * seg)).astype(np.float32)

        def build_gaspump_case(
            pause_after_pump: float = 0.36,
            pause_after_drains: float = 0.39,
            pause_after_num: float = 0.70,
        ) -> tuple[np.ndarray, list[dict]]:
            w = np.zeros_like(t)
            spec = [
                (" Every", 0.25, 0.02),
                (" single", 0.25, 0.02),
                (" year,", 0.30, 0.31),
                (" the", 0.10, 0.02),
                (" gas", 0.24, 0.02),
                (" pump", 0.24, pause_after_pump),
                (" quietly", 0.34, 0.02),
                (" drains", 0.32, pause_after_drains),
                (" roughly", 0.34, 0.02),
                (" $2,400", 0.65, pause_after_num),
                (" out", 0.18, 0.02),
                (" of", 0.14, 0.02),
                (" the", 0.10, 0.02),
                (" budget.", 0.35, 0.05),
            ]
            asr = []
            cur = 0.10
            for tok, d_tok, gap_after in spec:
                _add_voiced(w, cur, cur + d_tok)
                asr.append({"word": tok, "startSec": round(cur, 3), "endSec": round(cur + d_tok, 3), "probability": 0.99})
                cur += d_tok + gap_after
            return w, asr

        text = "Every single year, the gas pump quietly drains roughly $2,400 out of the budget."

        # 1. Positive: all 3 unpunctuated clause/predicate breaks caught
        w_bad, asr_bad = build_gaspump_case(0.36, 0.39, 0.70)
        issues = audio_quality.detect_phrase_internal_pauses(text, asr_bad, w_bad, sr, speed=1.0)
        self.assertEqual(len(issues), 3, f"Expected 3 phrase-internal pause issues, got {issues}")
        self.assertEqual([iss["words"] for iss in issues], [["pump", "quietly"], ["drains", "roughly"], ["2.400", "out"]])

        # 2. Negative 1: fluent reading (short natural transitions; 0.38s pause before 'out of' is < 0.50s threshold)
        w_fluent, asr_fluent = build_gaspump_case(0.05, 0.05, 0.38)
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(text, asr_fluent, w_fluent, sr, speed=1.0),
            [],
        )

        # 3. Negative 2: punctuated boundaries exempt
        text_punct = "Every single year, the gas pump, quietly drains, roughly $2,400, out of the budget."
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(text_punct, asr_bad, w_bad, sr, speed=1.0),
            [],
        )

    def test_v450_sks_double_sibilant_echo_tasks_punctuated_and_utterance_final(self):
        sr = 24000
        dur = 2.0
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        def _synth_sib(seg_t: np.ndarray, amp: float) -> np.ndarray:
            sig = (
                0.45 * np.sin(2 * np.pi * 5500.0 * seg_t)
                + 0.35 * np.sin(2 * np.pi * 6800.0 * seg_t)
                + 0.25 * np.sin(2 * np.pi * 8200.0 * seg_t)
            )
            return (amp * sig).astype(np.float32)

        def _add_v(w: np.ndarray, st: float, en: float, f1: float = 210.0, f2: float = 520.0, amp: float = 0.20) -> None:
            i0, i1 = int(st * sr), int(en * sr)
            seg = t[i0:i1]
            w[i0:i1] += amp * (0.65 * np.sin(2 * np.pi * f1 * seg) + 0.35 * np.sin(2 * np.pi * f2 * seg)).astype(np.float32)

        def build_tasks_case(
            coda1_dur: float = 0.075,
            raw_gap: float = 0.055,
            coda2_dur: float = 0.105,
            coda2_amp: float = 0.060,
            with_next_word: bool = True,
        ) -> tuple[np.ndarray, list[dict]]:
            w = np.zeros_like(t)
            _add_v(w, 0.08, 0.34, amp=0.20)  # "daily"
            _add_v(w, 0.36, 0.62, amp=0.22)  # "tasks" voiced vowel /tæ/
            s1_st, s1_en = 0.62, 0.62 + coda1_dur
            w[int(s1_st * sr) : int(s1_en * sr)] += _synth_sib(t[int(s1_st * sr) : int(s1_en * sr)], amp=0.065)
            s2_st = s1_en + raw_gap
            s2_en = s2_st + coda2_dur
            w[int(s2_st * sr) : int(s2_en * sr)] += _synth_sib(t[int(s2_st * sr) : int(s2_en * sr)], amp=coda2_amp)
            asr = [
                {"word": " daily", "startSec": 0.08, "endSec": 0.34, "probability": 0.99},
                {"word": " tasks", "startSec": 0.36, "endSec": round(s2_en, 3), "probability": 0.99},
            ]
            if with_next_word:
                w2_st = s2_en + 0.34
                _add_v(w, w2_st, w2_st + 0.24, f1=225.0, f2=560.0, amp=0.20)
                asr.append({"word": " where", "startSec": round(w2_st, 3), "endSec": round(w2_st + 0.24, 3), "probability": 0.99})
            return w, asr

        # 1. Unpunctuated "daily tasks where" with swallowed /k/ and 105ms second /s/ -> CAUGHT
        w_bad, asr_bad = build_tasks_case(0.075, 0.055, 0.105, 0.060, with_next_word=True)
        iss_unpunct = audio_quality.detect_acoustic_stutter(w_bad, sr, text="daily tasks where", asr_words=asr_bad, language="en")
        self.assertEqual(len(iss_unpunct), 1, f"Expected double /s/ on 'tasks where' caught, got {iss_unpunct}")
        self.assertEqual(iss_unpunct[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(iss_unpunct[0]["words"], ["tasks", "where"])

        # 2. Punctuated "daily tasks, where" -> CAUGHT on ["tasks"]
        iss_punct = audio_quality.detect_acoustic_stutter(w_bad, sr, text="daily tasks, where", asr_words=asr_bad, language="en")
        self.assertEqual(len(iss_punct), 1, f"Expected double /s/ on 'tasks, where' caught, got {iss_punct}")
        self.assertEqual(iss_punct[0]["words"], ["tasks"])

        # 3. Utterance-final "daily tasks." -> CAUGHT on ["tasks"]
        w_final, asr_final = build_tasks_case(0.075, 0.055, 0.105, 0.060, with_next_word=False)
        iss_final = audio_quality.detect_acoustic_stutter(w_final, sr, text="daily tasks.", asr_words=asr_final, language="en")
        self.assertEqual(len(iss_final), 1, f"Expected utterance-final double /s/ on 'tasks.' caught, got {iss_final}")
        self.assertEqual(iss_final[0]["words"], ["tasks"])

        # 4. Clean tight /k/ closure (25ms raw -> 15ms measured < 40ms) -> NOT flagged
        w_tight, asr_tight = build_tasks_case(0.075, 0.025, 0.095, 0.050, with_next_word=True)
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(w_tight, sr, text="daily tasks where", asr_words=asr_tight, language="en"),
            [],
        )

    def test_v445_timestamp_formatting_trim_and_message_sync(self):
        self.assertEqual(audio_quality.format_timestamp(0.0), "00:00.0")
        self.assertEqual(audio_quality.format_timestamp(-0.3), "00:00.0")
        self.assertEqual(audio_quality.format_timestamp(0.95), "00:00.9")
        self.assertEqual(audio_quality.format_timestamp(6.68), "00:06.6")
        self.assertEqual(audio_quality.format_timestamp(59.99), "00:59.9")
        self.assertEqual(audio_quality.format_timestamp(60.0), "01:00.0")

        sr = 24000
        dur = 3.0
        w = np.zeros(int(sr * dur), dtype=np.float32)
        t = np.linspace(0, 0.5, int(sr * 0.5), endpoint=False, dtype=np.float32)
        # Leading silence [1.00..1.35], speech starts at 1.35s
        i0 = int(1.35 * sr)
        w[i0 : i0 + t.size] = 0.20 * np.sin(2 * np.pi * 240.0 * t)
        issues = [{
            "severity": "warning",
            "code": "SUSPECTED_STUTTER",
            "message": 'Nghi vấn vấp / đọc không rõ từ "flooding" — khoảng 00:01.0. Vui lòng nghe lại.',
            "words": ["flooding"],
            "timeRange": [1.00, 1.85],
        }]
        audio_quality._refine_and_sync_issue_timestamps(issues, w, sr)
        self.assertGreaterEqual(issues[0]["timeRange"][0], 1.30)
        self.assertLessEqual(issues[0]["timeRange"][0], 1.37)
        expected_ts = audio_quality.format_timestamp(issues[0]["timeRange"][0])
        self.assertIn(f"khoảng {expected_ts}", issues[0]["message"])

    def test_v445_proper_noun_transliteration_and_phonetic_echo(self):
        self.assertTrue(audio_quality._is_valid_proper_noun_transliteration("munro", "monroe"))
        self.assertTrue(audio_quality._is_valid_proper_noun_transliteration("elluswamy", "eliswami"))
        self.assertFalse(audio_quality._is_valid_proper_noun_transliteration("tesla", "tessa"))

        self.assertTrue(audio_quality._is_phonetic_echo_fragment("heably", "capability"))
        self.assertTrue(audio_quality._is_phonetic_echo_fragment("kibli", "capability"))
        self.assertFalse(audio_quality._is_phonetic_echo_fragment("still", "capability"))
        self.assertFalse(audio_quality._is_phonetic_echo_fragment("is", "capability"))

    def test_v445_closed_compound_split_clearance_vs_stutter(self):
        sr = 24000
        dur = 1.60
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        wave = np.zeros_like(t)
        s0, s1 = int(0.30 * sr), int(1.10 * sr)
        wave[s0:s1] = 0.22 * np.sin(2 * np.pi * 220.0 * t[: s1 - s0])

        class CompoundModel:
            def __init__(self, tokens):
                self.tokens = tokens

            def transcribe(self, *args, **kwargs):
                class W:
                    def __init__(self, tok, prob, st, en):
                        self.word = tok
                        self.probability = prob
                        self.start = st
                        self.end = en

                class Seg:
                    def __init__(self, toks):
                        self.words = [W(tk, pr, 0.20 + i * 0.25, 0.42 + i * 0.25) for i, (tk, pr) in enumerate(toks)]

                return [Seg(self.tokens)], None

        asr_comp = [
            {"word": " America's", "startSec": 0.05, "endSec": 0.28, "probability": 0.96},
            {"word": " bestselling", "startSec": 0.30, "endSec": 1.10, "probability": 0.48},
            {"word": " pickup", "startSec": 1.15, "endSec": 1.50, "probability": 0.97},
        ]
        # "Best" + "-selling" joins cleanly to "bestselling" -> cleared
        comp_issues = audio_quality.verify_whisper_smoothed_stutters(
            "America's bestselling pickup",
            asr_comp,
            wave,
            sr,
            CompoundModel([("Best", 0.72), ("-selling", 0.85)]),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(comp_issues, [])

        # Genuine stutter "The sel- -selling" still flagged (not a valid compound word)
        asr_sell = [
            {"word": " The", "startSec": 0.05, "endSec": 0.25, "probability": 0.96},
            {"word": " selling", "startSec": 0.30, "endSec": 1.10, "probability": 0.45},
        ]
        sell_issues = audio_quality.verify_whisper_smoothed_stutters(
            "The selling",
            asr_sell,
            wave,
            sr,
            CompoundModel([(" sel", 0.65), ("-selling", 0.80)]),
            language="en",
            slice_budget=[2],
        )
        self.assertEqual(len(sell_issues), 1)
        self.assertEqual(sell_issues[0]["words"], ["selling"])

    def test_v445_recover_degenerate_asr_loops_filters_zero_prob_ghost(self):
        words = [
            {"word": " door", "startSec": 16.42, "endSec": 16.88, "probability": 0.99},
            {"word": " to", "startSec": 16.88, "endSec": 17.06, "probability": 0.99},
            {"word": " to", "startSec": 17.06, "endSec": 17.08, "probability": 0.0},
            {"word": "-to", "startSec": 17.08, "endSec": 17.10, "probability": 0.88},
            {"word": " door", "startSec": 17.10, "endSec": 17.32, "probability": 0.99},
            {"word": " freedom.", "startSec": 17.32, "endSec": 17.60, "probability": 0.99},
        ]
        cleaned = audio_quality.recover_degenerate_asr_loops(None, words, 18.0, None)
        self.assertEqual([w["word"].strip() for w in cleaned], ["door", "to", "door", "freedom."])

        # Also test at_tail loop recovery (run_e == len(words) - 2) without suffix duplication or left bleed overlap
        sr = 16000
        wave = np.zeros(int(2.20 * sr), dtype=np.float32)

        class TailLoopModel:
            def transcribe(self, *args, **kwargs):
                class W:
                    def __init__(self, tok, prob, st, en):
                        self.word = tok
                        self.probability = prob
                        self.start = st
                        self.end = en

                class Seg:
                    def __init__(self):
                        # span_start = 0.75, pad_sec = 0.24 => abs = 0.51 + rel
                        self.words = [
                            W(" door", 0.99, 0.24, 0.34),       # abs [0.75..0.85] -> overlaps prev door [0.45..0.85]
                            W(" or", 0.79, 0.25, 0.36),         # abs [0.76..0.87] -> left bleed of door
                            W("-to", 0.99, 0.36, 0.56),         # abs [0.87..1.07]
                            W("-door", 0.99, 0.56, 1.14),       # abs [1.07..1.65]
                            W(" freedom.", 0.99, 1.14, 1.54),   # abs [1.65..2.05]
                        ]

                return [Seg()], None

        tail_words = [
            {"word": " complete", "startSec": 0.05, "endSec": 0.45, "probability": 0.99},
            {"word": " door", "startSec": 0.45, "endSec": 0.85, "probability": 0.99},
            {"word": "-to", "startSec": 0.85, "endSec": 1.05, "probability": 0.85},
            {"word": "-to", "startSec": 1.05, "endSec": 1.25, "probability": 0.88},
            {"word": "-to", "startSec": 1.25, "endSec": 1.45, "probability": 0.90},
            {"word": "-to", "startSec": 1.45, "endSec": 1.65, "probability": 0.92},
            {"word": " freedom.", "startSec": 1.65, "endSec": 2.05, "probability": 0.95},
        ]
        recovered = audio_quality.recover_degenerate_asr_loops(
            None,
            tail_words,
            2.20,
            TailLoopModel(),
            language="en",
            audio_data=wave,
            sample_rate=sr,
            text="complete door to door freedom.",
        )
        self.assertEqual([w["word"].strip() for w in recovered], ["complete", "door", "-to", "-door", "freedom."])

    def test_v445_pre_numeral_tight_modifier_pause_caught(self):
        sr = 24000
        dur = 2.0
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        wave = np.zeros_like(t)
        # "full" at [0.10..0.42], silence [0.42..0.92] (0.50s), "twenty" at [0.92..1.35], "four" at [1.35..1.75]
        for s_t, e_t in [(0.10, 0.42), (0.92, 1.35), (1.35, 1.75)]:
            i0, i1 = int(s_t * sr), int(e_t * sr)
            wave[i0:i1] = 0.22 * np.sin(2 * np.pi * 230.0 * t[i0:i1])
        asr = [
            {"word": " full", "startSec": 0.10, "endSec": 0.42, "probability": 0.98},
            {"word": " 24", "startSec": 0.92, "endSec": 1.75, "probability": 0.98},
        ]
        issues = audio_quality.detect_phrase_internal_pauses(
            "full twenty four", asr, wave, sr, min_pause_sec=0.35
        )
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues[0]["words"], ["full", "twenty"])
        self.assertGreaterEqual(issues[0]["timeRange"][0], 0.40)
        self.assertLessEqual(issues[0]["timeRange"][0], 0.46)

    def test_v446_broken_word_pause_place_b_and_place_a_caught(self):
        sr = 24000
        dur = 1.6
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        class SeqMockModel:
            def __init__(self, responses):
                self.responses = list(responses)
                self.calls = 0

            def transcribe(self, *args, **kwargs):
                class W:
                    def __init__(self, tok, prob, st, en):
                        self.word = tok
                        self.probability = prob
                        self.start = st
                        self.end = en

                class Seg:
                    def __init__(self, toks):
                        self.words = [
                            W(tk, pr, 0.20 + i * 0.12, 0.30 + i * 0.12)
                            for i, (tk, pr) in enumerate(toks)
                        ]

                idx = min(self.calls, len(self.responses) - 1)
                self.calls += 1
                return [Seg(self.responses[idx])], None

        # Place B: "this eigh- [0.27s silence] -teen cent" absorbed across 'this' | '$0.18'
        wave_b = np.zeros_like(t)
        for s_t, e_t in [(0.05, 0.46), (0.73, 0.81), (0.81, 1.21)]:
            i0, i1 = int(s_t * sr), int(e_t * sr)
            wave_b[i0:i1] = 0.22 * np.sin(2 * np.pi * 230.0 * t[i0:i1])
        asr_b = [
            {"word": " this", "startSec": 0.05, "endSec": 0.46, "probability": 0.99},
            {"word": " $0", "startSec": 0.73, "endSec": 0.81, "probability": 0.70},
            {"word": ".18", "startSec": 0.81, "endSec": 1.21, "probability": 0.98},
        ]
        model_b = SeqMockModel([
            [("this", 0.99), ("eight.", 0.79)],
            [("$0", 0.63), (".15.", 0.71)],
        ])
        issues_b = audio_quality.detect_broken_word_pauses(
            "this eighteen cent",
            asr_b,
            wave_b,
            sr,
            whisper_model=model_b,
            language="en",
            slice_budget=[3],
        )
        self.assertEqual(len(issues_b), 1)
        self.assertEqual(issues_b[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues_b[0]["pauseContext"], "intra_word")
        self.assertEqual(issues_b[0]["words"], ["eighteen"])
        self.assertEqual(issues_b[0]["timeRange"], [0.46, 0.73])
        self.assertIn("khoảng 00:00.4", issues_b[0]["message"])

        # Place A: internal 0.30s dead silence inside 'understand'
        wave_a = np.zeros_like(t)
        for s_t, e_t in [(0.05, 0.28), (0.30, 0.45), (0.75, 1.05), (1.06, 1.35)]:
            i0, i1 = int(s_t * sr), int(e_t * sr)
            wave_a[i0:i1] = 0.22 * np.sin(2 * np.pi * 220.0 * t[i0:i1])
        asr_a = [
            {"word": " We", "startSec": 0.05, "endSec": 0.28, "probability": 0.99},
            {"word": " understand", "startSec": 0.30, "endSec": 1.05, "probability": 0.94},
            {"word": " now", "startSec": 1.06, "endSec": 1.35, "probability": 0.99},
        ]
        model_a = SeqMockModel([
            [("We", 0.98), ("under", 0.75)],
            [("stand", 0.80)],
        ])
        issues_a = audio_quality.detect_broken_word_pauses(
            "We understand now",
            asr_a,
            wave_a,
            sr,
            whisper_model=model_a,
            language="en",
            slice_budget=[3],
        )
        self.assertEqual(len(issues_a), 1)
        self.assertEqual(issues_a[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues_a[0]["pauseContext"], "intra_word")
        self.assertEqual(issues_a[0]["words"], ["understand"])
        self.assertAlmostEqual(issues_a[0]["timeRange"][0], 0.45, delta=0.015)
        self.assertAlmostEqual(issues_a[0]["timeRange"][1], 0.75, delta=0.020)

    def test_v446_broken_word_pause_rejects_boundary_bleed_and_scale_pauses_and_catches_compound_tens(self):
        sr = 24000
        dur = 1.8
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        class SeqMockModel:
            def __init__(self, responses):
                self.responses = list(responses)
                self.calls = 0

            def transcribe(self, *args, **kwargs):
                class W:
                    def __init__(self, tok, prob, st, en):
                        self.word = tok
                        self.probability = prob
                        self.start = st
                        self.end = en

                class Seg:
                    def __init__(self, toks):
                        self.words = [
                            W(tk, pr, 0.20 + i * 0.12, 0.30 + i * 0.12)
                            for i, (tk, pr) in enumerate(toks)
                        ]

                idx = min(self.calls, len(self.responses) - 1)
                self.calls += 1
                return [Seg(self.responses[idx])], None

        # 1) Normal inter-word pause absorbed before 'remembers': pre-slice completes '55.' -> no flag & 1 slice call
        wave_bleed = np.zeros_like(t)
        for s_t, e_t in [(0.05, 0.48), (0.85, 1.40)]:
            i0, i1 = int(s_t * sr), int(e_t * sr)
            wave_bleed[i0:i1] = 0.22 * np.sin(2 * np.pi * 220.0 * t[i0:i1])
        asr_bleed = [
            {"word": " 55", "startSec": 0.05, "endSec": 0.48, "probability": 0.99},
            {"word": " remembers", "startSec": 0.85, "endSec": 1.40, "probability": 0.84},
        ]
        model_bleed = SeqMockModel([
            [("55.", 0.95)],
            [("Remember", 0.90)],
        ])
        issues_bleed = audio_quality.detect_broken_word_pauses(
            "fifty five remembers",
            asr_bleed,
            wave_bleed,
            sr,
            whisper_model=model_bleed,
            language="en",
            slice_budget=[3],
        )
        self.assertEqual(issues_bleed, [])
        self.assertEqual(model_bleed.calls, 1)

        # 2) Multi-word number natural scale pause ("two thousand | 770") -> no flag
        wave_scale = np.zeros_like(t)
        for s_t, e_t in [(0.05, 0.24), (0.25, 0.60), (0.90, 1.35)]:
            i0, i1 = int(s_t * sr), int(e_t * sr)
            wave_scale[i0:i1] = 0.22 * np.sin(2 * np.pi * 220.0 * t[i0:i1])
        asr_scale = [
            {"word": " a", "startSec": 0.05, "endSec": 0.24, "probability": 0.99},
            {"word": " 2,770", "startSec": 0.25, "endSec": 1.35, "probability": 0.98},
        ]
        model_scale = SeqMockModel([
            [("a", 0.96), ("2000", 0.92)],
            [("770", 0.91)],
        ])
        issues_scale = audio_quality.detect_broken_word_pauses(
            "a two thousand seven hundred seventy",
            asr_scale,
            wave_scale,
            sr,
            whisper_model=model_scale,
            language="en",
            slice_budget=[3],
        )
        self.assertEqual(issues_scale, [])

        # 3) Tight compound tens-ones split ("full twenty | [0.32s] | four") -> ABNORMAL_PAUSE ['twenty', 'four']
        wave_comp = np.zeros_like(t)
        for s_t, e_t in [(0.05, 0.30), (0.30, 0.60), (0.92, 1.25)]:
            i0, i1 = int(s_t * sr), int(e_t * sr)
            wave_comp[i0:i1] = 0.22 * np.sin(2 * np.pi * 220.0 * t[i0:i1])
        asr_comp = [
            {"word": " full", "startSec": 0.05, "endSec": 0.30, "probability": 0.99},
            {"word": " 24", "startSec": 0.30, "endSec": 1.25, "probability": 0.98},
        ]
        model_comp = SeqMockModel([
            [("full", 0.98), ("20", 0.90)],
            [("4", 0.92)],
        ])
        issues_comp = audio_quality.detect_broken_word_pauses(
            "full twenty four",
            asr_comp,
            wave_comp,
            sr,
            whisper_model=model_comp,
            language="en",
            slice_budget=[3],
        )
        self.assertEqual(len(issues_comp), 1)
        self.assertEqual(issues_comp[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(issues_comp[0]["pauseContext"], "intra_word")
        self.assertEqual(issues_comp[0]["words"], ["twenty", "four"])

    def test_v446_tight_determiner_before_numeral_and_core_reduction(self):
        sr = 24000
        dur = 2.2
        t = np.linspace(0, dur, int(sr * dur), endpoint=False, dtype=np.float32)

        def _make_wave(spans):
            w = np.zeros_like(t)
            for s_t, e_t in spans:
                i0, i1 = int(s_t * sr), int(e_t * sr)
                w[i0:i1] = 0.22 * np.sin(2 * np.pi * 220.0 * t[i0:i1])
            return w

        # 1) "whether this | [0.38s] | eighteen" -> flagged
        w1 = _make_wave([(0.05, 0.32), (0.32, 0.55), (0.93, 1.35)])
        asr1 = [
            {"word": " whether", "startSec": 0.05, "endSec": 0.32, "probability": 0.99},
            {"word": " this", "startSec": 0.32, "endSec": 0.55, "probability": 0.99},
            {"word": " 18", "startSec": 0.93, "endSec": 1.35, "probability": 0.99},
        ]
        iss1 = audio_quality.detect_phrase_internal_pauses("whether this eighteen", asr1, w1, sr, min_pause_sec=0.30)
        self.assertEqual([(i["code"], i["words"]) for i in iss1], [("ABNORMAL_PAUSE", ["this", "eighteen"])])

        # 2) "under the | [0.38s] | thirty" -> flagged
        w2 = _make_wave([(0.05, 0.32), (0.32, 0.55), (0.93, 1.35)])
        asr2 = [
            {"word": " under", "startSec": 0.05, "endSec": 0.32, "probability": 0.99},
            {"word": " the", "startSec": 0.32, "endSec": 0.55, "probability": 0.99},
            {"word": " 30", "startSec": 0.93, "endSec": 1.35, "probability": 0.99},
        ]
        iss2 = audio_quality.detect_phrase_internal_pauses("under the thirty", asr2, w2, sr, min_pause_sec=0.30)
        self.assertEqual([(i["code"], i["words"]) for i in iss2], [("ABNORMAL_PAUSE", ["the", "thirty"])])

        # 3) "remembers this | [0.38s] | twenty years later" -> exempt demonstrative object before temporal adjunct
        w3 = _make_wave([(0.05, 0.35), (0.35, 0.55), (0.93, 1.30), (1.30, 1.60), (1.60, 1.90)])
        asr3 = [
            {"word": " remembers", "startSec": 0.05, "endSec": 0.35, "probability": 0.99},
            {"word": " this", "startSec": 0.35, "endSec": 0.55, "probability": 0.99},
            {"word": " 20", "startSec": 0.93, "endSec": 1.30, "probability": 0.99},
            {"word": " years", "startSec": 1.30, "endSec": 1.60, "probability": 0.99},
            {"word": " later", "startSec": 1.60, "endSec": 1.90, "probability": 0.99},
        ]
        iss3 = audio_quality.detect_phrase_internal_pauses("remembers this twenty years later", asr3, w3, sr, min_pause_sec=0.30)
        self.assertEqual(iss3, [])

        # 4) _reduce_to_core_defects preserves intra_word ABNORMAL_PAUSE
        core = audio_quality._reduce_to_core_defects(
            [{
                "severity": "warning",
                "code": "ABNORMAL_PAUSE",
                "message": "broken eighteen",
                "words": ["eighteen"],
                "timeRange": [1.38, 1.65],
                "pauseContext": "intra_word",
            }],
            asr1,
        )
        self.assertEqual(len(core), 1)
        self.assertEqual(core[0]["pauseContext"], "intra_word")

    def test_v451_aborted_voiceless_affricate_onset_stutter_put_trucks(self):
        sr = 24000
        dur = 3.2
        t = np.arange(int(sr * dur), dtype=np.float32) / sr

        def _voiced(s_sec: float, e_sec: float, f0: float = 195.0, amp: float = 0.26) -> tuple[int, int, np.ndarray]:
            i0, i1 = int(round(s_sec * sr)), int(round(e_sec * sr))
            seg_t = t[i0:i1] - s_sec
            win = np.ones_like(seg_t)
            fade = min(len(seg_t) // 4, int(0.010 * sr))
            if fade > 1:
                win[:fade] = np.linspace(0.0, 1.0, fade, dtype=np.float32)
                win[-fade:] = np.linspace(1.0, 0.0, fade, dtype=np.float32)
            sig = (amp * win * (0.65 * np.sin(2 * np.pi * f0 * seg_t) + 0.35 * np.sin(2 * np.pi * 2 * f0 * seg_t))).astype(np.float32)
            return i0, i1, sig

        def _affricate_burst(n: int, amp: float, f_a: float = 4300.0, f_b: float = 5900.0) -> np.ndarray:
            bt = np.arange(n, dtype=np.float32) / sr
            env = np.sin(np.pi * np.linspace(0.08, 0.92, n, dtype=np.float32))
            return (
                amp
                * env
                * (
                    0.55 * np.sin(2 * np.pi * f_a * bt)
                    + 0.30 * np.sin(2 * np.pi * f_b * bt + 0.6)
                    + 0.15 * np.sin(2 * np.pi * 7100.0 * bt + 1.3)
                )
            ).astype(np.float32)

        # 1) Positive: "to put [ch-] trucks, we" with Whisper LM smoothing (prob=0.997)
        wave_stutter = np.zeros_like(t)
        for s_t, e_t in [(0.95, 1.12), (1.14, 1.38), (1.40, 1.54), (2.40, 2.62)]:
            i0, i1, vs = _voiced(s_t, e_t)
            wave_stutter[i0:i1] = vs
        # "put" vowel [1.57 .. 1.665]
        i0, i1, vs_put = _voiced(1.57, 1.665, f0=190.0, amp=0.28)
        wave_stutter[i0:i1] = vs_put
        # Closure 1 [1.665 .. 1.730] (65ms dead silence)
        # Aborted /tʃ/ burst 1 [1.730 .. 1.775] (45ms, RMS ~ 0.036, ZCR ~ 0.39)
        b1_s, b1_e = int(round(1.730 * sr)), int(round(1.775 * sr))
        wave_stutter[b1_s:b1_e] = _affricate_burst(b1_e - b1_s, amp=0.082)
        # Hard airstream cut [1.775 .. 1.830] (55ms dead silence)
        # Attached /tʃɹ/ onset 2 [1.830 .. 1.915] (85ms, homologous spectrum, RMS ~ 0.052) + "trucks" vowel [1.915 .. 2.24]
        b2_s, b2_e = int(round(1.830 * sr)), int(round(1.915 * sr))
        wave_stutter[b2_s:b2_e] = _affricate_burst(b2_e - b2_s, amp=0.115)
        i0, i1, vs_tr = _voiced(1.915, 2.24, f0=182.0, amp=0.26)
        wave_stutter[i0:i1] = vs_tr

        script = "going to put trucks, we"
        asr_smoothed = [
            {"word": " going", "startSec": 0.95, "endSec": 1.38, "probability": 0.99},
            {"word": " to", "startSec": 1.40, "endSec": 1.54, "probability": 0.99},
            {"word": " put", "startSec": 1.57, "endSec": 1.71, "probability": 0.993},
            {"word": " trucks,", "startSec": 1.71, "endSec": 2.27, "probability": 0.997},
            {"word": " we", "startSec": 2.40, "endSec": 2.62, "probability": 0.99},
        ]
        stut_pos = audio_quality.detect_acoustic_stutter(
            wave_stutter, sr, text=script, asr_words=asr_smoothed, language="en"
        )
        self.assertEqual(len(stut_pos), 1, f"Expected SUSPECTED_STUTTER on 'put [ch-] trucks', got {stut_pos}")
        self.assertEqual(stut_pos[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(stut_pos[0]["words"], ["put", "trucks"])

        # 2) Negative A: Fluent "put trucks," (no aborted pre-burst) -> 0 issues
        wave_fluent = wave_stutter.copy()
        wave_fluent[b1_s:b1_e] = 0.0
        stut_fluent = audio_quality.detect_acoustic_stutter(
            wave_fluent, sr, text=script, asr_words=asr_smoothed, language="en"
        )
        self.assertEqual(stut_fluent, [])

        # 3) Negative B: Fluent "st-" cluster ("carriers stop": 140ms /s/ + 50ms /t/ closure + 20ms /t/ burst) -> 0 issues
        wave_st = np.zeros_like(t)
        i0, i1, vs_c = _voiced(1.20, 1.65, f0=190.0, amp=0.26)
        wave_st[i0:i1] = vs_c
        s_i0, s_i1 = int(round(1.70 * sr)), int(round(1.84 * sr))
        wave_st[s_i0:s_i1] = _affricate_burst(s_i1 - s_i0, amp=0.090, f_a=6200.0, f_b=7600.0)
        t_i0, t_i1 = int(round(1.89 * sr)), int(round(1.91 * sr))
        wave_st[t_i0:t_i1] = _affricate_burst(t_i1 - t_i0, amp=0.085, f_a=4200.0, f_b=5800.0)
        i0, i1, vs_st = _voiced(1.91, 2.25, f0=185.0, amp=0.26)
        wave_st[i0:i1] = vs_st
        asr_st = [
            {"word": " carriers", "startSec": 1.20, "endSec": 1.68, "probability": 0.99},
            {"word": " stop", "startSec": 1.70, "endSec": 2.26, "probability": 0.99},
        ]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(wave_st, sr, text="carriers stop", asr_words=asr_st, language="en"),
            [],
        )

        # 4) Negative C: Weak heterologous coda -k release ("Musk chose": 20ms weak 1.9kHz -k release + 85ms /tʃ/) -> 0 issues
        wave_mc = np.zeros_like(t)
        i0, i1, vs_m = _voiced(1.30, 1.65, f0=190.0, amp=0.26)
        wave_mc[i0:i1] = vs_m
        k_i0, k_i1 = int(round(1.705 * sr)), int(round(1.725 * sr))
        wave_mc[k_i0:k_i1] = _affricate_burst(k_i1 - k_i0, amp=0.025, f_a=1900.0, f_b=2700.0)
        ch_i0, ch_i1 = int(round(1.785 * sr)), int(round(1.875 * sr))
        wave_mc[ch_i0:ch_i1] = _affricate_burst(ch_i1 - ch_i0, amp=0.140, f_a=4500.0, f_b=6200.0)
        i0, i1, vs_ch = _voiced(1.875, 2.25, f0=185.0, amp=0.26)
        wave_mc[i0:i1] = vs_ch
        asr_mc = [
            {"word": " Musk", "startSec": 1.30, "endSec": 1.73, "probability": 0.99},
            {"word": " chose", "startSec": 1.78, "endSec": 2.26, "probability": 0.99},
        ]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(wave_mc, sr, text="Musk chose", asr_words=asr_mc, language="en"),
            [],
        )

        # 5) Isolated Whisper slice interaction:
        #    - Extra middle phantom token ("put the trucks.") confirms SUSPECTED_STUTTER
        #    - Clean high-confidence 2-token match ("put trucks.") clears borderline candidate
        from types import SimpleNamespace

        class _MockPhantomWhisper:
            def transcribe(self, *_a, **_kw):
                return [
                    SimpleNamespace(
                        words=[
                            SimpleNamespace(word=" put", start=0.05, end=0.22, probability=0.99),
                            SimpleNamespace(word=" the", start=0.23, end=0.38, probability=0.29),
                            SimpleNamespace(word=" trucks.", start=0.39, end=0.88, probability=0.95),
                        ]
                    )
                ], None

        class _MockCleanWhisper:
            def transcribe(self, *_a, **_kw):
                return [
                    SimpleNamespace(
                        words=[
                            SimpleNamespace(word=" put", start=0.05, end=0.25, probability=0.97),
                            SimpleNamespace(word=" trucks.", start=0.28, end=0.85, probability=0.98),
                        ]
                    )
                ], None

        confirmed = audio_quality.detect_acoustic_stutter(
            wave_stutter,
            sr,
            text=script,
            asr_words=asr_smoothed,
            language="en",
            whisper_model=_MockPhantomWhisper(),
            slice_budget=[3],
        )
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(confirmed[0]["words"], ["put", "trucks"])

        cleared = audio_quality.detect_acoustic_stutter(
            wave_stutter,
            sr,
            text=script,
            asr_words=asr_smoothed,
            language="en",
            whisper_model=_MockCleanWhisper(),
            slice_budget=[3],
        )
        self.assertEqual(cleared, [])

    def test_v452_pillar2_universal_bidirectional_broken_word_across_punctuated_and_monosyllable_neighbors(self):
        from types import SimpleNamespace

        sr = 24000
        t = np.arange(int(sr * 2.4), dtype=np.float32) / sr

        def _burst(w: np.ndarray, s_t: float, e_t: float, f0: float = 210.0) -> None:
            i0, i1 = int(round(s_t * sr)), int(round(e_t * sr))
            w[i0:i1] = (0.24 * np.sin(2 * np.pi * f0 * t[i0:i1])).astype(np.float32)

        # 1) Mode C: Suffix severed across comma onto a 1-syllable neighbor ("more acceleration, so" -> "accelerat- | [0.30s] | -tion so")
        w_mode_c = np.zeros_like(t)
        _burst(w_mode_c, 0.10, 0.38, 190.0)   # "more"
        _burst(w_mode_c, 0.38, 0.92, 215.0)   # "accelerat-" (truncated 5-syl word)
        # [0.92 .. 1.22] 0.30s dead silence!
        _burst(w_mode_c, 1.22, 1.43, 260.0)   # severed "-tion"
        _burst(w_mode_c, 1.46, 1.72, 195.0)   # "so" (bloated 0.50s 2-nucleus span [1.22..1.72])
        asr_mode_c = [
            {"word": " more", "startSec": 0.10, "endSec": 0.38, "probability": 0.99},
            {"word": " acceleration,", "startSec": 0.38, "endSec": 0.92, "probability": 0.999},
            {"word": " so", "startSec": 1.22, "endSec": 1.72, "probability": 0.999},
        ]

        class _SeqSliceWhisper:
            def __init__(self, responses):
                self._responses = list(responses)
                self.idx = 0

            def transcribe(self, *_a, **_kw):
                toks = self._responses[min(self.idx, len(self._responses) - 1)]
                self.idx += 1
                return [
                    SimpleNamespace(
                        words=[
                            SimpleNamespace(word=txt, start=0.20 + 0.2 * k, end=0.38 + 0.2 * k, probability=pr)
                            for k, (txt, pr) in enumerate(toks)
                        ]
                    )
                ], None

        # Pre-slice hears truncated/mismatched or post-slice hears bloated/low-prob "so" (0.36) due to "-tion so"
        model_c = _SeqSliceWhisper([
            [("more", 0.95), ("accelerate", 0.72)],
            [("so", 0.36)],
        ])
        iss_c = audio_quality.detect_broken_word_pauses(
            "more acceleration, so",
            asr_mode_c,
            w_mode_c,
            sr,
            whisper_model=model_c,
            language="en",
            slice_budget=[4],
        )
        self.assertEqual(len(iss_c), 1, f"Expected broken word 'acceleration' across comma, got {iss_c}")
        self.assertEqual(iss_c[0]["code"], "ABNORMAL_PAUSE")
        self.assertEqual(iss_c[0]["pauseContext"], "intra_word")
        self.assertEqual(iss_c[0]["words"], ["acceleration"])

        # 2) Mode B: Prefix severed across comma onto previous word ("table, according to" -> "table a- | [0.32s] | -ccording to")
        w_mode_b = np.zeros_like(t)
        _burst(w_mode_b, 0.12, 0.52, 200.0)   # "table"
        _burst(w_mode_b, 0.54, 0.70, 250.0)   # severed "a-" absorbed into "table,"
        # [0.70 .. 1.02] 0.32s dead silence!
        _burst(w_mode_b, 1.02, 1.38, 215.0)   # "-ccording"
        _burst(w_mode_b, 1.38, 1.56, 195.0)   # "to"
        asr_mode_b = [
            {"word": " table,", "startSec": 0.12, "endSec": 0.70, "probability": 0.99},
            {"word": " according", "startSec": 1.02, "endSec": 1.38, "probability": 0.99},
            {"word": " to", "startSec": 1.38, "endSec": 1.56, "probability": 0.99},
        ]
        model_b = _SeqSliceWhisper([
            [("table", 0.96), ("a", 0.62)],
            [("cording", 0.68), ("to", 0.98)],
        ])
        iss_b = audio_quality.detect_broken_word_pauses(
            "table, according to",
            asr_mode_b,
            w_mode_b,
            sr,
            whisper_model=model_b,
            language="en",
            slice_budget=[4],
        )
        self.assertEqual(len(iss_b), 1, f"Expected broken word 'according' across comma, got {iss_b}")
        self.assertEqual(iss_b[0]["words"], ["according"])

        # 3) Clean comma pause ("more acceleration, [0.30s] so") -> 0 issues
        w_clean = np.zeros_like(t)
        _burst(w_clean, 0.10, 0.35, 190.0)
        _burst(w_clean, 0.35, 1.18, 215.0)   # full 0.83s "acceleration"
        _burst(w_clean, 1.48, 1.70, 195.0)   # clean 0.22s 1-syllable "so"
        asr_clean = [
            {"word": " more", "startSec": 0.10, "endSec": 0.35, "probability": 0.99},
            {"word": " acceleration,", "startSec": 0.35, "endSec": 1.18, "probability": 0.99},
            {"word": " so", "startSec": 1.48, "endSec": 1.70, "probability": 0.99},
        ]
        model_clean = _SeqSliceWhisper([
            [("more", 0.98), ("acceleration,", 0.98)],
            [("so", 0.98)],
        ])
        self.assertEqual(
            audio_quality.detect_broken_word_pauses(
                "more acceleration, so", asr_clean, w_clean, sr, whisper_model=model_clean, language="en", slice_budget=[4]
            ),
            [],
        )

    def test_v452_pillar3_isolated_function_word_prob_resilience_and_tight_syntactic_cohesion(self):
        sr = 24000
        t = np.arange(int(sr * 3.0), dtype=np.float32) / sr

        def _make_wave(spans):
            w = np.zeros_like(t)
            for s_t, e_t in spans:
                i0, i1 = int(round(s_t * sr)), int(round(e_t * sr))
                w[i0:i1] = (0.24 * np.sin(2 * np.pi * 205.0 * t[i0:i1])).astype(np.float32)
            return w

        # 1) Isolated coordinator "or" after comma with low Whisper prob (0.38 < 0.50) followed by 0.36s silence before "more"
        w_or = _make_wave([(0.10, 0.40), (0.40, 0.78), (1.33, 1.63), (1.99, 2.25), (2.25, 2.52)])
        asr_or = [
            {"word": " single", "startSec": 0.10, "endSec": 0.40, "probability": 0.99},
            {"word": " month,", "startSec": 0.40, "endSec": 0.78, "probability": 0.99},
            {"word": " or", "startSec": 1.33, "endSec": 1.63, "probability": 0.38},
            {"word": " more", "startSec": 1.99, "endSec": 2.25, "probability": 0.99},
            {"word": " than", "startSec": 2.25, "endSec": 2.52, "probability": 0.99},
        ]
        iss_or = audio_quality.detect_phrase_internal_pauses(
            "single month, or more than", asr_or, w_or, sr, speed=1.0
        )
        self.assertEqual([(i["code"], i["words"]) for i in iss_or], [("ABNORMAL_PAUSE", ["or", "more"])])

        # 2) Tight syntactic cohesion (pronoun + modal: "you [0.35s] can") even with low prob on "can" (0.35)
        w_yc = _make_wave([(0.15, 0.40), (0.75, 1.00), (1.00, 1.45)])
        asr_yc = [
            {"word": " you", "startSec": 0.15, "endSec": 0.40, "probability": 0.98},
            {"word": " can", "startSec": 0.75, "endSec": 1.00, "probability": 0.35},
            {"word": " unlock", "startSec": 1.00, "endSec": 1.45, "probability": 0.99},
        ]
        iss_yc = audio_quality.detect_phrase_internal_pauses("you can unlock", asr_yc, w_yc, sr, speed=1.0)
        self.assertEqual([(i["code"], i["words"]) for i in iss_yc], [("ABNORMAL_PAUSE", ["you", "can"])])

        # 3) Vietnamese isolated coordinator ("tháng, hoặc [0.36s] hơn") with low prob on "hoặc" (0.34)
        w_vi = _make_wave([(0.10, 0.45), (0.95, 1.25), (1.61, 1.95)])
        asr_vi = [
            {"word": " tháng,", "startSec": 0.10, "endSec": 0.45, "probability": 0.99},
            {"word": " hoặc", "startSec": 0.95, "endSec": 1.25, "probability": 0.34},
            {"word": " hơn", "startSec": 1.61, "endSec": 1.95, "probability": 0.99},
        ]
        iss_vi = audio_quality.detect_phrase_internal_pauses("tháng, hoặc hơn", asr_vi, w_vi, sr, speed=1.0)
        self.assertEqual([(i["code"], i["words"]) for i in iss_vi], [("ABNORMAL_PAUSE", ["hoặc", "hơn"])])

    def test_v453_parameter_invariant_post_qc(self):
        from types import SimpleNamespace

        sr = 24000

        # 1) Dynamic SNR Silence Calibration:
        #    When denoise=False leaves a steady low-frequency room floor (RMS ~ 0.0135 > legacy 0.012)
        #    while active speech is loud (amp=0.45, RMS ~ 0.318), a real 0.36s phrase-internal break
        #    ("you [0.36s] can") must STILL be caught without missing defects!
        t3 = np.arange(int(sr * 2.2), dtype=np.float32) / sr
        rng = np.random.default_rng(42)
        # Low-ZCR hum floor (RMS ~ 0.0135 > 0.012) + loud voiced speech (amp=0.48)
        w_noisy = (0.019 * np.sin(2 * np.pi * 60.0 * t3) + 0.001 * rng.standard_normal(t3.size)).astype(np.float32)
        for s_t, e_t, f_hz in [(0.15, 0.42, 195.0), (0.78, 1.05, 210.0), (1.05, 1.55, 200.0)]:
            i0, i1 = int(round(s_t * sr)), int(round(e_t * sr))
            w_noisy[i0:i1] += (0.48 * np.sin(2 * np.pi * f_hz * t3[i0:i1])).astype(np.float32)
        asr_noisy = [
            {"word": " you", "startSec": 0.15, "endSec": 0.42, "probability": 0.98},
            {"word": " can", "startSec": 0.78, "endSec": 1.05, "probability": 0.95},
            {"word": " unlock", "startSec": 1.05, "endSec": 1.55, "probability": 0.99},
        ]
        iss_noisy = audio_quality.detect_phrase_internal_pauses(
            "you can unlock", asr_noisy, w_noisy, sr, speed=1.0
        )
        self.assertEqual(
            [(i["code"], i["words"]) for i in iss_noisy],
            [("ABNORMAL_PAUSE", ["you", "can"])],
            f"Dynamic SNR calibration must catch real pause even with 0.0135 hum floor, got {iss_noisy}",
        )

        # 2) Two-Sided Lexical Completion Invariance & Major Punctuation Guard:
        #    (a) Sentence-ending period ("check cleanliness. [0.40s] That left") must NEVER trigger broken-word
        #        nor consume slice_budget!
        t4 = np.arange(int(sr * 3.0), dtype=np.float32) / sr
        w_period = np.zeros_like(t4)
        for s_t, e_t in [(0.10, 0.38), (0.38, 1.05), (1.45, 1.92), (1.92, 2.25)]:
            i0, i1 = int(round(s_t * sr)), int(round(e_t * sr))
            w_period[i0:i1] = (0.26 * np.sin(2 * np.pi * 205.0 * t4[i0:i1])).astype(np.float32)
        asr_period = [
            {"word": " check", "startSec": 0.10, "endSec": 0.38, "probability": 0.99},
            {"word": " cleanliness.", "startSec": 0.38, "endSec": 1.05, "probability": 0.98},
            {"word": " That", "startSec": 1.45, "endSec": 1.92, "probability": 0.62},
            {"word": " left", "startSec": 1.92, "endSec": 2.25, "probability": 0.99},
        ]

        class _CountingWhisper:
            def __init__(self, responses):
                self.calls = 0
                self.last_hotwords = None
                self._responses = responses

            def transcribe(self, _path, **kwargs):
                self.last_hotwords = kwargs.get("hotwords")
                toks = self._responses[min(self.calls, len(self._responses) - 1)]
                self.calls += 1
                return [
                    SimpleNamespace(
                        words=[
                            SimpleNamespace(word=txt, start=0.20 + 0.2 * k, end=0.38 + 0.2 * k, probability=pr)
                            for k, (txt, pr) in enumerate(toks)
                        ]
                    )
                ], None

        budget_p = [4]
        m_period = _CountingWhisper([[("Cleanliness.", 0.95)], [("That", 0.42), ("left", 0.98)]])
        iss_period = audio_quality.detect_broken_word_pauses(
            "check cleanliness. That left",
            asr_period,
            w_period,
            sr,
            whisper_model=m_period,
            language="en",
            slice_budget=budget_p,
        )
        self.assertEqual(iss_period, [])
        self.assertEqual(budget_p[0], 4, "Major period boundary must not waste broken-word slice budget")

        #    (b) Natural clause boundary ("American city [0.47s] as its") where pre-slice hears full "city."
        #        and post-slice hears "as" with low isolated prob (0.28) + "commercial [0.26s] Cybercab" -> 0 issues!
        w_clause = np.zeros_like(t4)
        for s_t, e_t in [(0.10, 0.55), (0.55, 0.98), (1.45, 1.88), (1.88, 2.20)]:
            i0, i1 = int(round(s_t * sr)), int(round(e_t * sr))
            w_clause[i0:i1] = (0.26 * np.sin(2 * np.pi * 205.0 * t4[i0:i1])).astype(np.float32)
        asr_clause = [
            {"word": " American", "startSec": 0.10, "endSec": 0.55, "probability": 0.99},
            {"word": " city", "startSec": 0.55, "endSec": 0.98, "probability": 0.98},
            {"word": " as", "startSec": 1.45, "endSec": 1.88, "probability": 0.70},
            {"word": " its", "startSec": 1.88, "endSec": 2.20, "probability": 0.99},
        ]
        m_clause = _CountingWhisper([
            [("American", 0.98), ("city.", 0.96)],
            [("as", 0.28), ("its", 0.95)],
        ])
        self.assertEqual(
            audio_quality.detect_broken_word_pauses(
                "American city as its", asr_clause, w_clause, sr, whisper_model=m_clause, language="en", slice_budget=[4]
            ),
            [],
        )

        asr_cyber = [
            {"word": " brought", "startSec": 0.10, "endSec": 0.55, "probability": 0.99},
            {"word": " commercial", "startSec": 0.55, "endSec": 0.98, "probability": 0.98},
            {"word": " Cybercab", "startSec": 1.24, "endSec": 1.88, "probability": 0.72},
            {"word": " rides", "startSec": 1.88, "endSec": 2.20, "probability": 0.99},
        ]
        m_cyber = _CountingWhisper([
            [("commercial", 0.95)],
            [("Cybercap", 0.66)],
        ])
        self.assertEqual(
            audio_quality.detect_broken_word_pauses(
                "brought commercial Cybercab rides",
                asr_cyber,
                w_clause,
                sr,
                whisper_model=m_cyber,
                language="en",
                slice_budget=[4],
            ),
            [],
        )

        # 3) Mid-Chunk Silero VAD Dropout Recovery (< 1.20s, e.g. 1.05s "rolls into a dark"):
        #    Active speech inside [1.00, 2.05] dropped by primary VAD must be cleared by isolated vad_filter=False slice!
        t5 = np.arange(int(sr * 3.2), dtype=np.float32) / sr
        w_vad = np.zeros_like(t5)
        for s_t, e_t in [(0.15, 0.55), (0.55, 1.00), (1.05, 2.00), (2.05, 2.55), (2.55, 2.95)]:
            i0, i1 = int(round(s_t * sr)), int(round(e_t * sr))
            w_vad[i0:i1] = (0.28 * np.sin(2 * np.pi * 210.0 * t5[i0:i1])).astype(np.float32)
        asr_vad_dropped = [
            {"word": " makes", "startSec": 0.15, "endSec": 0.55, "probability": 0.99},
            {"word": " nothing", "startSec": 0.55, "endSec": 1.00, "probability": 0.96},
            # "rolls into a dark" [1.05 .. 2.00] dropped by aggressive primary VAD (gap = 1.05s < 1.20s)!
            {"word": " corner", "startSec": 2.05, "endSec": 2.55, "probability": 0.97},
            {"word": " before", "startSec": 2.55, "endSec": 2.95, "probability": 0.99},
        ]
        m_vad_rescue = _CountingWhisper([
            [
                ("nothing", 0.97),
                ("rolls", 0.94),
                ("into", 0.96),
                ("a", 0.92),
                ("dark", 0.95),
                ("corner", 0.98),
            ]
        ])
        iss_vad = audio_quality.analyze_word_alignment_issues(
            "makes nothing rolls into a dark corner before",
            asr_vad_dropped,
            speed=1.0,
            language="en",
            audio_duration_sec=3.2,
            audio_data=w_vad,
            sample_rate=sr,
            whisper_model=m_vad_rescue,
            slice_budget=[4],
            core_scope=True,
        )
        self.assertEqual(
            [i for i in iss_vad if i["code"] in ("MISSING_WORD", "SUSPECTED_SWALLOWED")],
            [],
            f"Active-speech VAD dropout must be rescued by isolated slice, got {iss_vad}",
        )

        # 4) Mid-Chunk DTW Timestamp-Pileup Collapse Recovery (large-v3-turbo zero-duration 8.76..8.76 pileup):
        asr_dtw_pileup = [
            {"word": " makes", "startSec": 0.15, "endSec": 0.55, "probability": 0.99},
            {"word": " nothing", "startSec": 0.55, "endSec": 1.00, "probability": 0.99},
            {"word": " to", "startSec": 1.00, "endSec": 1.25, "probability": 0.00},
            {"word": " make", "startSec": 1.25, "endSec": 1.25, "probability": 0.04},
            {"word": " sure", "startSec": 1.25, "endSec": 1.25, "probability": 0.49},
            {"word": " nothing", "startSec": 1.25, "endSec": 1.25, "probability": 0.85},
            {"word": " to", "startSec": 1.25, "endSec": 1.55, "probability": 0.02},
            {"word": " drive.", "startSec": 1.55, "endSec": 2.05, "probability": 0.00},
            {"word": " corner", "startSec": 2.05, "endSec": 2.55, "probability": 0.97},
            {"word": " before", "startSec": 2.55, "endSec": 2.95, "probability": 0.99},
        ]
        m_dtw_rescue = _CountingWhisper([
            [
                ("rolls", 0.98),
                ("into", 0.99),
                ("a", 0.96),
                ("dark", 0.99),
            ]
        ])
        recovered_dtw = audio_quality.recover_degenerate_asr_loops(
            None,
            asr_dtw_pileup,
            3.2,
            m_dtw_rescue,
            language="en",
            slice_budget=[3],
            audio_data=w_vad,
            sample_rate=sr,
            text="makes nothing rolls into a dark corner before",
        )
        self.assertEqual(
            [audio_quality.clean_word(w["word"]) for w in recovered_dtw],
            ["makes", "nothing", "rolls", "into", "a", "dark", "corner", "before"],
        )

    def test_v454_currency_shift_fused_intensifier_pause_and_harmonic_squeak(self):
        from types import SimpleNamespace

        sr = 24000

        # 1) Prefix-currency ('$1', ',015') swallowing spoken "dollars" [0.92..1.50s] + 0.20s pause [1.51..1.71s]
        #    + "every" ("ev-" [1.72..1.84s], /r/ dip [1.85..1.99s], "-ry" [2.00..2.22s])
        #    + 0.195s dead pause [2.23..2.425s]
        #    + "single" (/s/ [2.43..2.56s], "-ingle" [2.57..2.77s]) + "month," [2.78..3.22s].
        t_cur = np.arange(int(sr * 4.2), dtype=np.float32) / sr
        w_cur = np.zeros_like(t_cur)

        def _put_voiced(buf: np.ndarray, t_arr: np.ndarray, s_t: float, e_t: float, amp: float, f0_hz: float = 145.0) -> None:
            i0, i1 = int(round(s_t * sr)), int(round(e_t * sr))
            seg_t = t_arr[i0:i1]
            buf[i0:i1] = (
                amp * (0.72 * np.sin(2 * np.pi * f0_hz * seg_t) + 0.28 * np.sin(2 * np.pi * (2.0 * f0_hz) * seg_t))
            ).astype(np.float32)

        def _put_sib(buf: np.ndarray, t_arr: np.ndarray, s_t: float, e_t: float, amp: float = 0.045) -> None:
            i0, i1 = int(round(s_t * sr)), int(round(e_t * sr))
            seg_t = t_arr[i0:i1]
            buf[i0:i1] = (amp * np.sin(2 * np.pi * 6200.0 * seg_t)).astype(np.float32)

        _put_voiced(w_cur, t_cur, 0.10, 0.84, 0.24)          # "one thousand fifteen" ($1,015 digits)
        _put_voiced(w_cur, t_cur, 0.88, 1.45, 0.25)          # spoken "dollars" (no separate Whisper token!)
        _put_sib(w_cur, t_cur, 1.45, 1.50, 0.032)            # /z/ coda of "dollars"
        # [1.51 .. 1.71]: 0.20s silence after "dollars"
        _put_voiced(w_cur, t_cur, 1.72, 1.85, 0.34)          # "EV-"
        _put_voiced(w_cur, t_cur, 1.85, 2.00, 0.052)         # voiced /r/ glide inside "every" (rms ~ 0.034)
        _put_voiced(w_cur, t_cur, 2.00, 2.22, 0.15)          # "-ry"
        # [2.23 .. 2.425]: 0.195s dead pause right after "every" before "single"!
        _put_sib(w_cur, t_cur, 2.43, 2.56, 0.045)            # /s/ onset of "single"
        _put_voiced(w_cur, t_cur, 2.57, 2.77, 0.28)          # "-ingle"
        _put_voiced(w_cur, t_cur, 2.78, 3.22, 0.29)          # "month,"
        # [3.23 .. 3.65]: comma pause
        _put_voiced(w_cur, t_cur, 3.66, 3.92, 0.24)          # "or"

        raw_cur_asr = [
            {"word": " $1", "startSec": 0.10, "endSec": 0.42, "probability": 0.999},
            {"word": ",015", "startSec": 0.42, "endSec": 0.92, "probability": 1.000},
            {"word": " every", "startSec": 0.92, "endSec": 2.00, "probability": 0.998},
            {"word": " single", "startSec": 2.00, "endSec": 2.78, "probability": 1.000},
            {"word": " month,", "startSec": 2.78, "endSec": 3.23, "probability": 1.000},
            {"word": " or", "startSec": 3.66, "endSec": 3.92, "probability": 1.000},
        ]
        txt_cur = "one thousand fifteen dollars every single month, or"
        reanchored_cur = audio_quality.reanchor_asr_word_timestamps(
            raw_cur_asr, w_cur, sr, text=txt_cur
        )
        every_w = reanchored_cur[2]
        single_w = reanchored_cur[3]
        self.assertGreaterEqual(every_w["startSec"], 1.68, f"Expected 'every' snapped past 'dollars' pause, got {reanchored_cur}")
        self.assertAlmostEqual(every_w["endSec"], 2.22, delta=0.04)
        self.assertAlmostEqual(single_w["startSec"], 2.42, delta=0.04)

        pauses_cur = audio_quality.detect_phrase_internal_pauses(
            txt_cur, reanchored_cur, w_cur, sr, speed=1.0
        )
        self.assertEqual(
            [(i["code"], i["words"]) for i in pauses_cur],
            [("ABNORMAL_PAUSE", ["every", "single"])],
            f"Expected abnormal pause inside fused 'every single', got {pauses_cur}",
        )

        # Negative guard 1a: seamless "every single month" (no pause) + loose preposition "in [0.20s] senior" (< 0.30s) -> 0 issues
        t_clean = np.arange(int(sr * 3.0), dtype=np.float32) / sr
        w_clean_p = np.zeros_like(t_clean)
        _put_voiced(w_clean_p, t_clean, 0.15, 0.52, 0.25)    # "every"
        _put_sib(w_clean_p, t_clean, 0.53, 0.65, 0.045)      # /s/ of "single" (only 10ms transition)
        _put_voiced(w_clean_p, t_clean, 0.65, 0.92, 0.26)    # "-ingle"
        _put_voiced(w_clean_p, t_clean, 0.93, 1.32, 0.26)    # "month"
        _put_voiced(w_clean_p, t_clean, 1.40, 1.62, 0.24)    # "in"
        # [1.62 .. 1.82]: 0.20s micro-pause before "senior" (< 0.30s standard head-word threshold)
        _put_sib(w_clean_p, t_clean, 1.82, 1.94, 0.045)
        _put_voiced(w_clean_p, t_clean, 1.94, 2.38, 0.25)    # "senior"
        asr_clean_p = [
            {"word": " every", "startSec": 0.15, "endSec": 0.52, "probability": 0.99},
            {"word": " single", "startSec": 0.53, "endSec": 0.92, "probability": 0.99},
            {"word": " month", "startSec": 0.93, "endSec": 1.32, "probability": 0.99},
            {"word": " in", "startSec": 1.40, "endSec": 1.62, "probability": 0.99},
            {"word": " senior", "startSec": 1.82, "endSec": 2.38, "probability": 0.99},
        ]
        self.assertEqual(
            audio_quality.detect_phrase_internal_pauses(
                "every single month in senior", asr_clean_p, w_clean_p, sr, speed=1.0
            ),
            [],
        )

        # 2) Vocal harmonic squeak + glottal cut merged into high-prob 'In' ("a year, [EE!] in senior")
        t_sq = np.arange(int(sr * 3.0), dtype=np.float32) / sr
        w_sq = np.zeros_like(t_sq)
        _put_voiced(w_sq, t_sq, 0.20, 0.42, 0.22, f0_hz=135.0)  # "a"
        _put_voiced(w_sq, t_sq, 0.44, 0.82, 0.24, f0_hz=130.0)  # "year,"
        # [0.90 .. 1.00]: loud harmonic shriek (f0=620Hz + 3100Hz harmonic -> high RMS, zcr < 0.28, cent > 2800Hz, hi_ratio > 0.65)
        i_sq0, i_sq1 = int(round(0.90 * sr)), int(round(1.00 * sr))
        seg_sq = t_sq[i_sq0:i_sq1]
        w_sq[i_sq0:i_sq1] = (
            0.14 * np.sin(2 * np.pi * 620.0 * seg_sq) + 0.34 * np.sin(2 * np.pi * 3150.0 * seg_sq)
        ).astype(np.float32)
        # [1.00 .. 1.09]: 90ms dead glottal cut
        _put_voiced(w_sq, t_sq, 1.09, 1.24, 0.30, f0_hz=125.0)  # real "in"
        _put_sib(w_sq, t_sq, 1.25, 1.40, 0.055)                 # /s/ of "senior"
        _put_voiced(w_sq, t_sq, 1.40, 1.80, 0.26, f0_hz=165.0)  # "-enior"
        _put_voiced(w_sq, t_sq, 1.82, 2.25, 0.25, f0_hz=150.0)  # "auto"

        asr_sq = [
            {"word": " a", "startSec": 0.20, "endSec": 0.42, "probability": 0.999},
            {"word": " year.", "startSec": 0.44, "endSec": 0.84, "probability": 1.000},
            {"word": " In", "startSec": 0.88, "endSec": 1.25, "probability": 0.994},
            {"word": " senior", "startSec": 1.25, "endSec": 1.80, "probability": 0.999},
            {"word": " auto", "startSec": 1.82, "endSec": 2.25, "probability": 1.000},
        ]

        class _SqueakMockWhisper:
            def transcribe(self, _path, **_kwargs):
                return [
                    SimpleNamespace(
                        words=[SimpleNamespace(word=" Okay.", start=0.18, end=0.34, probability=0.14)]
                    )
                ], SimpleNamespace(language="en")

        iss_sq = audio_quality.verify_whisper_smoothed_stutters(
            "a year, in senior auto",
            asr_sq,
            w_sq,
            sr,
            _SqueakMockWhisper(),
            language="en",
            slice_budget=[4],
        )
        self.assertEqual(
            [(i["code"], i["words"]) for i in iss_sq],
            [("SUSPECTED_STUTTER", ["in"])],
            f"Expected harmonic squeak on 'in' flagged as SUSPECTED_STUTTER, got {iss_sq}",
        )

        # Negative guard 2b: clean waveform without squeak must return [] without wasting slice budget
        w_sq_clean = np.copy(w_sq)
        w_sq_clean[i_sq0:i_sq1] = 0.0
        budget_clean = [4]
        iss_sq_clean = audio_quality.verify_whisper_smoothed_stutters(
            "a year, in senior auto",
            asr_sq,
            w_sq_clean,
            sr,
            _SqueakMockWhisper(),
            language="en",
            slice_budget=budget_clean,
        )
        self.assertEqual(iss_sq_clean, [])
        self.assertEqual(budget_clean[0], 4)

    def test_v455_deep_hesitation_onset_vowel_restart_and_straddled_dtw_end(self):
        from types import SimpleNamespace

        sr = 16000
        dur = 2.20
        n_samples = int(sr * dur)
        t = np.linspace(0, dur, n_samples, endpoint=False, dtype=np.float32)

        def add_voiced(buf: np.ndarray, st: float, en: float, f1: float, amp: float = 0.14):
            i0, i1 = int(round(st * sr)), int(round(en * sr))
            seg_t = t[i0:i1] - st
            sig = np.sin(2 * np.pi * f1 * seg_t) + 0.45 * np.sin(2 * np.pi * (f1 * 3.0) * seg_t)
            fade = min(int(0.008 * sr), max(1, (i1 - i0) // 4))
            if fade >= 2:
                env = np.ones(i1 - i0, dtype=np.float32)
                env[:fade] = np.linspace(0.0, 1.0, fade, dtype=np.float32)
                env[-fade:] = np.linspace(1.0, 0.0, fade, dtype=np.float32)
                sig = sig * env
            buf[i0:i1] += (amp * sig).astype(np.float32)

        def add_sib(buf: np.ndarray, st: float, en: float, amp: float = 0.025):
            i0, i1 = int(round(st * sr)), int(round(en * sr))
            seg_t = t[i0:i1] - st
            buf[i0:i1] += (amp * np.sin(2 * np.pi * 5200.0 * seg_t)).astype(np.float32)

        class MockSliceWhisper:
            def __init__(self, tokens):
                self._tokens = tokens

            def transcribe(self, *_args, **_kwargs):
                words = [
                    SimpleNamespace(word=wd, start=0.18 + 0.14 * idx, end=0.30 + 0.14 * idx, probability=prob)
                    for idx, (wd, prob) in enumerate(self._tokens)
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        def make_stuttered_wave(or_amp: float = 0.16) -> np.ndarray:
            buf = np.zeros(n_samples, dtype=np.float32)
            add_voiced(buf, 0.16, 0.41, 190.0, amp=or_amp)   # "or"
            add_voiced(buf, 0.53, 0.68, 210.0, amp=0.11)     # "in"
            add_voiced(buf, 0.79, 0.89, 250.0, amp=0.15)     # b1: stuttered "ex-"
            # [0.89 .. 1.12]: ~230-240ms deep hesitation silence
            add_voiced(buf, 1.12, 1.22, 250.0, amp=0.15)     # b2: restarted "ex-"
            add_sib(buf, 1.23, 1.33, amp=0.026)              # medial /s/
            add_voiced(buf, 1.34, 1.465, 340.0, amp=0.14)    # "-cess" (straddled by w_en=1.380)
            add_voiced(buf, 1.53, 1.62, 200.0, amp=0.11)     # "of"
            add_voiced(buf, 1.67, 1.88, 210.0, amp=0.10)     # "that."
            return buf

        asr_straddled = [
            {"word": " or", "startSec": 0.165, "endSec": 0.41, "probability": 0.6748},
            {"word": " in", "startSec": 0.54, "endSec": 0.675, "probability": 0.9873},
            {"word": " excess", "startSec": 0.805, "endSec": 1.38, "probability": 0.9956},
            {"word": " of", "startSec": 1.38, "endSec": 1.64, "probability": 0.9990},
            {"word": " that.", "startSec": 1.64, "endSec": 1.905, "probability": 0.9985},
        ]

        # 1a. Normal peak + straddled w_en + mock isolated garble ('Access.', 0.24)
        stut_normal = audio_quality.detect_acoustic_stutter(
            make_stuttered_wave(or_amp=0.16),
            sr,
            text="or in excess of that.",
            asr_words=asr_straddled,
            language="en",
            whisper_model=MockSliceWhisper([("Access.", 0.24)]),
            slice_budget=[4],
        )
        self.assertEqual(
            [(i["code"], i["words"]) for i in stut_normal],
            [("SUSPECTED_STUTTER", ["excess"])],
            f"Expected SUSPECTED_STUTTER on 'excess' at normal peak, got {stut_normal}",
        )

        # 1b. Loud 0.32-peak prefix word (raises speech_thresh=0.064, narrowing dur1/dur2 and widening valley_sec)
        stut_loud = audio_quality.detect_acoustic_stutter(
            make_stuttered_wave(or_amp=0.35),
            sr,
            text="or in excess of that.",
            asr_words=asr_straddled,
            language="en",
            whisper_model=MockSliceWhisper([("Access.", 0.24)]),
            slice_budget=[4],
        )
        self.assertEqual(
            [(i["code"], i["words"]) for i in stut_loud],
            [("SUSPECTED_STUTTER", ["excess"])],
            f"Expected SUSPECTED_STUTTER on 'excess' under loud-peak threshold, got {stut_loud}",
        )

        # 2. Cross-boundary where reanchor snapped the 240ms gap onto 'in | excess' (b1 absorbed onto tail of 'in')
        asr_cross_tail = [
            {"word": " or", "startSec": 0.165, "endSec": 0.41, "probability": 0.95},
            {"word": " in", "startSec": 0.53, "endSec": 0.89, "probability": 0.92},
            {"word": " excess", "startSec": 1.12, "endSec": 1.48, "probability": 0.99},
            {"word": " of", "startSec": 1.52, "endSec": 1.64, "probability": 0.99},
            {"word": " that.", "startSec": 1.67, "endSec": 1.90, "probability": 0.99},
        ]
        stut_cross = audio_quality.detect_acoustic_stutter(
            make_stuttered_wave(or_amp=0.16),
            sr,
            text="or in excess of that.",
            asr_words=asr_cross_tail,
            language="en",
            whisper_model=MockSliceWhisper([("Access.", 0.24)]),
            slice_budget=[4],
        )
        self.assertEqual(
            [(i["code"], i["words"]) for i in stut_cross],
            [("SUSPECTED_STUTTER", ["excess"])],
            f"Expected cross-boundary SUSPECTED_STUTTER on 'excess', got {stut_cross}",
        )

        # 3. Negative Guard A: Clean "or in excess of that." (no stuttered 'ex-' burst) -> []
        wave_clean = np.zeros(n_samples, dtype=np.float32)
        add_voiced(wave_clean, 0.16, 0.41, 190.0, amp=0.16)
        add_voiced(wave_clean, 0.53, 0.68, 210.0, amp=0.11)
        add_voiced(wave_clean, 0.80, 0.92, 250.0, amp=0.15)
        add_sib(wave_clean, 0.93, 1.03, amp=0.026)
        add_voiced(wave_clean, 1.04, 1.18, 340.0, amp=0.14)
        add_voiced(wave_clean, 1.24, 1.34, 200.0, amp=0.11)
        add_voiced(wave_clean, 1.38, 1.60, 210.0, amp=0.10)
        asr_clean = [
            {"word": " or", "startSec": 0.16, "endSec": 0.41, "probability": 0.95},
            {"word": " in", "startSec": 0.53, "endSec": 0.68, "probability": 0.98},
            {"word": " excess", "startSec": 0.80, "endSec": 1.18, "probability": 0.99},
            {"word": " of", "startSec": 1.24, "endSec": 1.34, "probability": 0.99},
            {"word": " that.", "startSec": 1.38, "endSec": 1.60, "probability": 0.99},
        ]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_clean, sr, text="or in excess of that.", asr_words=asr_clean, language="en"
            ),
            [],
        )

        # 4. Negative Guard B: Isolated Whisper cleanly confirms 'excess' (prob 0.91 >= 0.72) -> []
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                make_stuttered_wave(or_amp=0.16),
                sr,
                text="or in excess of that.",
                asr_words=asr_straddled,
                language="en",
                whisper_model=MockSliceWhisper([("excess", 0.91)]),
                slice_budget=[4],
            ),
            [],
        )

        # 5. Negative Guard C: Voiceless obstruent inside the 240ms valley -> []
        wave_obs = make_stuttered_wave(or_amp=0.16)
        add_sib(wave_obs, 0.95, 1.05, amp=0.022)
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                wave_obs,
                sr,
                text="or in excess of that.",
                asr_words=asr_straddled,
                language="en",
                whisper_model=MockSliceWhisper([("Access.", 0.24)]),
                slice_budget=[4],
            ),
            [],
        )

    def test_v456_smoothed_phrase_repeat_unpunctuated_ceiling_airport_guard_and_breath_pause(self):
        from types import SimpleNamespace

        class SeqMockWhisper:
            def __init__(self, responses):
                self._responses = list(responses)
                self._idx = 0

            def transcribe(self, *_args, **_kwargs):
                resp = self._responses[min(self._idx, len(self._responses) - 1)]
                self._idx += 1
                words = [
                    SimpleNamespace(
                        word=wd,
                        start=0.18 + 0.14 * i,
                        end=0.30 + 0.14 * i,
                        probability=prob,
                    )
                    for i, (wd, prob) in enumerate(resp)
                ]
                return [SimpleNamespace(words=words)], SimpleNamespace(language="en")

        # 1. mode=C catches smoothed phrase repeat ('is no longer | no longer a') as REPEATED_WORD, not intra_word
        text_rep = "Elon Musk proved cheap underground transit is no longer a punchline."
        wave_rep, sr, asr_rep = self._phrase_audio([
            ("Elon", 0.20, 0.0), ("Musk", 0.22, 0.0), ("proved", 0.24, 0.0), ("cheap", 0.22, 0.0),
            ("underground", 0.32, 0.0), ("transit", 0.28, 0.0), ("is", 0.14, 0.0), ("no", 0.18, 0.0),
            ("longer", 0.24, 0.49), ("a", 0.72, 0.0), ("punchline.", 0.35, 0.0),
        ])
        brk_rep = audio_quality.detect_broken_word_pauses(
            text_rep,
            asr_rep,
            wave_rep,
            sr,
            speed=1.0,
            whisper_model=SeqMockWhisper([
                [("is", 0.99), ("no", 0.99), ("longer", 0.99)],
                [("no", 0.95), ("longer", 0.99), ("a", 0.85)],
            ]),
            language="en",
            slice_budget=[4],
        )
        self.assertEqual(len(brk_rep), 1, brk_rep)
        self.assertEqual(brk_rep[0]["code"], "REPEATED_WORD")
        self.assertEqual(brk_rep[0]["words"], ["no", "longer"])

        # 2. verify_whisper_smoothed_stutters catches bloated 1-char 'a' (0.72s after 0.49s gap) as REPEATED_WORD
        sm_rep = audio_quality.verify_whisper_smoothed_stutters(
            text=text_rep,
            asr_words=asr_rep,
            audio_data=wave_rep,
            sample_rate=sr,
            whisper_model=SeqMockWhisper([
                [("no", 0.92), ("longer", 0.98), ("a", 0.88)],
            ]),
            language="en",
            slice_budget=[4],
        )
        self.assertTrue(
            any(i["code"] == "REPEATED_WORD" and i["words"] == ["no", "longer"] for i in sm_rep),
            sm_rep,
        )

        # 3. mode=C with 140ms gap before 'airport' includes 'the' in pre slice and avoids false intra_word
        text_air = "for a single rideshare to the airport or a medical clinic."
        wave_air, sr, asr_air = self._phrase_audio([
            ("for", 0.14, 0.0), ("a", 0.10, 0.0), ("single", 0.22, 0.0), ("rideshare", 0.32, 0.0),
            ("to", 0.14, 0.0), ("the", 0.16, 0.14), ("airport", 0.14, 0.48),
            ("or", 0.14, 0.0), ("a", 0.10, 0.0), ("medical", 0.24, 0.0), ("clinic.", 0.30, 0.0),
        ])
        brk_air = audio_quality.detect_broken_word_pauses(
            text_air,
            asr_air,
            wave_air,
            sr,
            speed=1.0,
            whisper_model=SeqMockWhisper([
                [("the", 0.99), ("airport", 0.99)],
                [("or", 0.90), ("a", 0.99), ("medical", 0.99)],
            ]),
            language="en",
            slice_budget=[4],
        )
        self.assertEqual(brk_air, [], f"False intra_word on airport: {brk_air}")

        # 4. detect_phrase_internal_pauses catches 'so | drop', 'tear | up', 'taxes | creep', 'cheap | underground', '70 | for', 'projects | that'
        text_p1 = "Local property taxes creep higher to fund city rail projects that cost 70 for a rideshare."
        wave_p1, sr, asr_p1 = self._phrase_audio([
            ("Local", 0.20, 0.0), ("property", 0.26, 0.0), ("taxes", 0.24, 0.44), ("creep", 0.22, 0.0),
            ("higher", 0.22, 0.0), ("to", 0.12, 0.0), ("fund", 0.18, 0.0), ("city", 0.20, 0.0),
            ("rail", 0.18, 0.0), ("projects", 0.26, 0.46), ("that", 0.16, 0.0), ("cost", 0.20, 0.0),
            ("70", 0.28, 0.44), ("for", 0.14, 0.0), ("a", 0.10, 0.0), ("rideshare.", 0.30, 0.0),
        ])
        p1_issues = audio_quality.detect_phrase_internal_pauses(text_p1, asr_p1, wave_p1, sr, speed=1.0)
        p1_pairs = [i["words"] for i in p1_issues]
        self.assertIn(["taxes", "creep"], p1_pairs)
        self.assertIn(["projects", "that"], p1_pairs)
        self.assertIn(["70", "for"], p1_pairs)

        text_p2 = "Tear up streets, cheap underground transit, so drop your vote."
        wave_p2, sr, asr_p2 = self._phrase_audio([
            ("Tear", 0.20, 0.58), ("up", 0.14, 0.0), ("streets,", 0.28, 0.20),
            ("cheap", 0.20, 0.57), ("underground", 0.34, 0.0), ("transit,", 0.28, 0.20),
            ("so", 0.16, 0.45), ("drop", 0.22, 0.0), ("your", 0.14, 0.0), ("vote.", 0.24, 0.0),
        ])
        p2_issues = audio_quality.detect_phrase_internal_pauses(text_p2, asr_p2, wave_p2, sr, speed=1.0)
        p2_pairs = [i["words"] for i in p2_issues]
        self.assertIn(["tear", "up"], p2_pairs)
        self.assertIn(["cheap", "underground"], p2_pairs)
        self.assertIn(["so", "drop"], p2_pairs)

        # 5. detect_excessive_sentence_breath_pauses catches 1.04s gap with 150ms breath burst, leaves clean 1.0s alone
        text_br = "Transit is no longer a punchline. Now I want to hear."
        wave_clean_1s, sr, asr_clean_1s = self._phrase_audio([
            ("Transit", 0.24, 0.0), ("is", 0.12, 0.0), ("no", 0.14, 0.0), ("longer", 0.22, 0.0),
            ("a", 0.10, 0.0), ("punchline.", 0.30, 1.00),
            ("Now", 0.18, 0.0), ("I", 0.10, 0.0), ("want", 0.18, 0.0), ("to", 0.12, 0.0), ("hear.", 0.24, 0.0),
        ])
        self.assertEqual(
            audio_quality.detect_excessive_sentence_breath_pauses(text_br, asr_clean_1s, wave_clean_1s, sr, speed=1.0),
            [],
        )
        wave_breath = wave_clean_1s.copy()
        gap_s0 = int((asr_clean_1s[5]["endSec"] + 0.40) * sr)
        gap_s1 = int((asr_clean_1s[5]["endSec"] + 0.56) * sr)
        rng = np.random.default_rng(7)
        wave_breath[gap_s0:gap_s1] = (rng.normal(0.0, 0.0055, size=gap_s1 - gap_s0)).astype(np.float32)
        br_issues = audio_quality.detect_excessive_sentence_breath_pauses(text_br, asr_clean_1s, wave_breath, sr, speed=1.0)
        self.assertEqual(len(br_issues), 1, br_issues)
        self.assertEqual(br_issues[0]["pauseContext"], "sentence_breath_pause")


if __name__ == "__main__":
    unittest.main()



