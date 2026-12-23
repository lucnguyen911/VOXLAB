"""Unit and integration tests for Pure-CTC MMS-300M alignment, num2words expansion, and 0%-Whisper TTS flow."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from voxlab_sidecar import asr_engine, audio_ops, audio_quality, ctc_aligner, subtitle_optimizer

LOCAL_MODELS_DIR = r"F:\Model AI Local"
REAL_DETACHED_S_WAV = (
    r"C:\Users\lucng\.gemini\antigravity\brain\96398f95-e4a3-44bb-919e-939c7acdfaa5"
    r"\.user_uploaded\uploaded_media_1797581740783.wav"
)
REAL_DETACHED_S_TEXT = (
    "It is turning a commercial operation into a training environment that could help "
    "prepare an entire generation of household robots. Suppose one Optimus learns a "
    "better way to remove a bottle from underneath a seat."
)
UP_DIR = (
    r"C:\Users\lucng\.gemini\antigravity\brain\96398f95-e4a3-44bb-919e-939c7acdfaa5"
    r"\.user_uploaded"
)


class _Ctx:
    cancelled = False

    def progress(self, *_a):
        pass

    def check_cancelled(self):
        pass


class TestCtcAlignerUnit(unittest.TestCase):
    def test_num2words_and_romanize_multilingual(self):
        vocab = {
            "<blank>": 0, "<pad>": 1, "</s>": 2, "<unk>": 3, "'": 28,
            **{chr(c): i + 4 for i, c in enumerate(range(ord("a"), ord("z") + 1))},
        }
        # Basic EN / VI / CJK
        self.assertEqual(ctc_aligner.romanize_word_for_ctc("robots.", language="en", vocab=vocab), (list("robots"), True))
        self.assertEqual(ctc_aligner.romanize_word_for_ctc("Việt,", language="vi", vocab=vocab), (list("viet"), True))
        chs_zh, ok_zh = ctc_aligner.romanize_word_for_ctc("天气", language="zh", vocab=vocab)
        self.assertTrue(ok_zh and len(chs_zh) >= 4)
        chs_ja, ok_ja = ctc_aligner.romanize_word_for_ctc("東京", language="ja", vocab=vocab)
        self.assertTrue(ok_ja and len(chs_ja) >= 4)
        self.assertEqual(ctc_aligner.romanize_word_for_ctc("안녕", language="ko", vocab=vocab), (list("annyeong"), True))

        # English numbers, decimals, currencies, percents, ordinals, hyphenated compounds
        exp_num, _ = ctc_aligner.expand_token_for_ctc("548", "en")
        self.assertEqual(ctc_aligner.romanize_word_for_ctc("548", "en", vocab)[0], list(exp_num.replace(" ", "").replace("-", "")))
        self.assertIn("point", ctc_aligner.expand_token_for_ctc("1.7", "en")[0])
        self.assertEqual(ctc_aligner.expand_token_for_ctc("1st", "en")[0], "first")
        self.assertIn("dollars", ctc_aligner.expand_token_for_ctc("$290,000", "en")[0])
        self.assertIn("percent", ctc_aligner.expand_token_for_ctc("15%", "en")[0])
        self.assertEqual(ctc_aligner.expand_token_for_ctc("2026", "en", prev_word="in")[0], "twenty twenty-six")

        exp_cmp, _ = ctc_aligner.expand_token_for_ctc("1.7-million-square-foot", "en")
        self.assertIn("million", exp_cmp)
        self.assertIn("square", exp_cmp)

        # Hyphenated non-range vs range
        exp_code, meta_code = ctc_aligner.expand_token_for_ctc("46-80", "en", prev_word="with", next_word="cells")
        self.assertIsNotNone(meta_code.get("hyphen_non_range"))
        self.assertNotIn(" to ", f" {exp_code} ")
        exp_rng, meta_rng = ctc_aligner.expand_token_for_ctc("10-15", "en", prev_word="takes", next_word="minutes")
        self.assertIsNone(meta_rng.get("hyphen_non_range"))
        self.assertIn(" to ", exp_rng)

        # Vietnamese numbers
        exp_vi_pct, ok_vi_pct = ctc_aligner.romanize_word_for_ctc("50%", "vi", vocab)
        self.assertTrue(ok_vi_pct)
        self.assertGreater(len(exp_vi_pct), 6)
        exp_vi_yr, ok_vi_yr = ctc_aligner.romanize_word_for_ctc("2026", "vi", vocab)
        self.assertTrue(ok_vi_yr)
        self.assertGreater(len(exp_vi_yr), 6)

        # Punctuation alone stays unalignable
        self.assertEqual(ctc_aligner.romanize_word_for_ctc("...", "en", vocab), ([], False))

    def test_spelled_number_and_connector_numeric_metadata(self):
        self.assertTrue(ctc_aligner.expand_token_for_ctc("eighty-two", "en")[1]["is_numeric"])
        self.assertTrue(ctc_aligner.expand_token_for_ctc("thousand", "en")[1]["is_numeric"])
        self.assertTrue(ctc_aligner.expand_token_for_ctc("point", "en", prev_word="one", next_word="seven")[1]["is_numeric"])
        self.assertTrue(ctc_aligner.expand_token_for_ctc("and", "en", prev_word="hundred", next_word="fifty")[1]["is_numeric"])
        self.assertFalse(ctc_aligner.expand_token_for_ctc("point", "en", prev_word="the", next_word="is")[1]["is_numeric"])
        self.assertFalse(ctc_aligner.expand_token_for_ctc("and", "en", prev_word="watching,", next_word="we'll")[1]["is_numeric"])

    def test_phonetic_skeleton_and_acronym_cohesion(self):
        self.assertEqual(ctc_aligner._phonetic_skeleton("pharmacy"), ctc_aligner._phonetic_skeleton("farmasee"))
        self.assertEqual(ctc_aligner._phonetic_skeleton("diesel"), ctc_aligner._phonetic_skeleton("deasil"))
        self.assertEqual(ctc_aligner._phonetic_skeleton("weight"), ctc_aligner._phonetic_skeleton("wait"))
        self.assertEqual(ctc_aligner._consonant_skeleton("oversight"), "vrst")
        self.assertEqual(ctc_aligner._consonant_skeleton("overo"), "vr")

        sw = ["or", "cleared", "strict", "N-H-T-S-A", "safety", "rules."]
        sc = [audio_quality.clean_word(w) for w in sw]
        dl = ["", " ", " ", " ", " ", " ", ""]
        is_tight, kind, thresh = audio_quality.classify_phrase_cohesion_pair(
            sw, sc, dl, 2, 3, sw[2], sw[3], 1.0, 0.25
        )
        self.assertTrue(is_tight)
        self.assertEqual(kind, "tight_acronym_modifier")
        self.assertAlmostEqual(thresh, 0.30, places=2)

    def test_subtitle_hyphenated_initialism_normalization(self):
        positives = {
            "F-S-D": "FSD",
            "A-I": "AI",
            "H-M-D": "HMD",
            "N-H-T-S-A,": "NHTSA,",
            "F-S-D's": "FSD's",
            "E-Vs": "EVs",
            "A-I-5": "AI5",
            "A-I-powered": "AI-powered",
            '("N-H-T-S-A")': '("NHTSA")',
        }
        for raw_tok, expected in positives.items():
            self.assertEqual(subtitle_optimizer._normalize_hyphenated_initialism_token(raw_tok), expected)

        negatives = [
            "sharp-eyed",
            "real-world",
            "hub-to-hub",
            "one-off",
            "T-shirt",
            "X-ray",
            "U-turn",
            "F-150",
            "I-80",
            "COVID-19",
            "HW-4",
            "A-B",
        ]
        for raw_tok in negatives:
            self.assertEqual(subtitle_optimizer._normalize_hyphenated_initialism_token(raw_tok), raw_tok)

        sample_words = [
            {"id": 0, "text": "strict", "start": 0.1, "end": 0.4, "raw_duration": 0.3},
            {"id": 1, "text": "N-H-T-S-A", "start": 0.5, "end": 1.1, "raw_duration": 0.6},
            {"id": 2, "text": "sharp-eyed", "start": 1.2, "end": 1.6, "raw_duration": 0.4},
        ]
        collapsed = subtitle_optimizer._collapse_spaced_acronyms_and_compounds(sample_words)
        self.assertEqual([w["text"] for w in collapsed], ["strict", "NHTSA", "sharp-eyed"])
        self.assertEqual([subtitle_optimizer._display_token(w) for w in collapsed], ["strict", "NHTSA", "sharp-eyed"])

    def test_missing_models_dir_degrades_gracefully(self):
        with tempfile.TemporaryDirectory() as empty_dir:
            self.assertIsNone(ctc_aligner.CtcAlignerManager.resolve_model_dir(empty_dir))
            self.assertFalse(ctc_aligner.CtcAlignerManager.is_available(empty_dir))
            wav = np.zeros(16000, dtype=np.float32)
            self.assertIsNone(
                ctc_aligner.validate_chunk_ctc_only(wav, 16000, "hello world", language="en", models_dir=empty_dir)
            )
            in_words = [{"text": "hello", "start": 0.1, "end": 0.5}]
            fake_wav = os.path.join(empty_dir, "dummy.wav")
            sf.write(fake_wav, wav, 16000, subtype="PCM_16")
            out_words, used = ctc_aligner.reanchor_subtitle_words(in_words, fake_wav, language="en", models_dir=empty_dir)
            self.assertFalse(used)
            self.assertEqual(out_words, in_words)

    def test_assemble_tracks_inter_chunk_trim_lead_in_leading_trim_sec(self):
        sr = 24000
        t0 = np.linspace(0.0, 0.50, int(0.50 * sr), endpoint=False, dtype=np.float32)
        c0 = np.concatenate([0.25 * np.sin(2.0 * np.pi * 220.0 * t0), np.zeros(int(0.45 * sr), dtype=np.float32)])
        c1 = np.concatenate([np.zeros(int(0.45 * sr), dtype=np.float32), 0.25 * np.sin(2.0 * np.pi * 260.0 * t0)])

        with tempfile.TemporaryDirectory() as td:
            p0 = os.path.join(td, "c0.wav")
            p1 = os.path.join(td, "c1.wav")
            out = os.path.join(td, "master.wav")
            sf.write(p0, c0, sr, subtype="PCM_16")
            sf.write(p1, c1, sr, subtype="PCM_16")

            res = audio_ops.assemble(
                "audio.assemble",
                {"inputs": [{"path": p0, "targetPauseMs": 200}, {"path": p1}], "outputPath": out, "format": "wav", "mode": "sequential", "sampleRate": sr},
                _Ctx(),
            )
            seg1 = res["segments"][1]
            self.assertGreater(seg1.get("leadingTrimSec", 0.0), 0.20)
            mapped_speech_start = seg1["startSec"] + max(0.0, 0.45 - float(seg1["leadingTrimSec"]))
            master, m_sr = sf.read(out, dtype="float32")
            f0 = int(round((mapped_speech_start - 0.05) * m_sr))
            f1 = int(round((mapped_speech_start + 0.15) * m_sr))
            self.assertGreater(float(np.max(np.abs(master[max(0, f0) : min(master.size, f1)]))), 0.10)


class TestCtcAlignerIntegration(unittest.TestCase):
    @unittest.skipUnless(
        ctc_aligner.CtcAlignerManager.is_available(LOCAL_MODELS_DIR)
        and os.path.isfile(REAL_DETACHED_S_WAV),
        "Requires local MMS-300M and sample WAV",
    )
    def test_pure_ctc_tts_pipeline_uses_zero_whisper(self):
        # Whisper MUST NOT be loaded during Pause Shaping, Post-QC, or Script Subtitle Generation
        with patch.object(
            asr_engine.AsrLifecycleManager,
            "get_or_load",
            side_effect=AssertionError("Whisper MUST NOT be called in TTS CTC-only mode!"),
        ):
            with tempfile.TemporaryDirectory() as td:
                tmp_wav = os.path.join(td, "sample.wav")
                shutil.copyfile(REAL_DETACHED_S_WAV, tmp_wav)
                # Warm load first, then measure
                _ = audio_quality.validate_audio_quality(
                    tmp_wav, text=REAL_DETACHED_S_TEXT, language="en", models_dir=LOCAL_MODELS_DIR
                )
                sv_res = audio_ops.shape_and_validate_audio(
                    "audio.shape_and_validate",
                    {
                        "audioPath": tmp_wav,
                        "text": REAL_DETACHED_S_TEXT,
                        "language": "en",
                        "modelsDir": LOCAL_MODELS_DIR,
                        "punctuationPauses": {"comma": 0.25, "period": 0.50, "questionExclamation": 0.50, "colonSemicolon": 0.35},
                    },
                    _Ctx(),
                )
                qc = sv_res["quality"]
                self.assertTrue(qc["metrics"].get("ctcAlignerUsed"))
                self.assertTrue(qc["metrics"].get("ctcOnlyMode"))
                self.assertEqual(qc["metrics"].get("secondaryWhisperCalls"), 0)
                self.assertEqual(qc.get("asrModelId"), ctc_aligner.MMS_FA_MODEL_ID)

                lead_trim = float(sv_res.get("leadingTrimmedSec") or 0.0)
                self.assertGreaterEqual(lead_trim, 0.35)
                self.assertFalse(
                    any("ctc_leading_pause" in str(iss.get("evidence") or "") for iss in qc["issues"]),
                    msg=f"Unexpected leading pause after trim: {qc['issues']}",
                )

                stutters = [
                    iss for iss in qc["issues"]
                    if iss.get("code") == "SUSPECTED_STUTTER"
                    and iss.get("timeRange")
                    and (8.00 - lead_trim) <= float(iss["timeRange"][0]) <= (8.60 - lead_trim)
                ]
                self.assertGreaterEqual(len(stutters), 1)
                self.assertEqual(stutters[0].get("tokenSource"), "ctc_aligner")

                sub_res = subtitle_optimizer.generate_srt_from_master_audio(
                    audio_path=REAL_DETACHED_S_WAV,
                    script_text=REAL_DETACHED_S_TEXT,
                    language="en",
                    aspect_ratio="16:9",
                    max_lines=2,
                    models_dir=LOCAL_MODELS_DIR,
                )
                self.assertEqual(sub_res.get("asrModelId"), ctc_aligner.MMS_FA_MODEL_ID)
                cues = sub_res["cues"]
                self.assertGreaterEqual(cues[0]["startSec"], 0.58)
                self.assertLessEqual(cues[0]["startSec"], 0.68)
                suppose_cues = [c for c in cues if "Suppose" in c["text"]]
                self.assertEqual(len(suppose_cues), 1)
                self.assertGreaterEqual(suppose_cues[0]["startSec"], 9.03)
                self.assertLessEqual(suppose_cues[0]["startSec"], 9.15)
                joined_sub = " ".join(c["text"].replace("\n", " ") for c in cues)
                self.assertIn("Optimus", joined_sub)

        # Unloading Whisper must keep MMS-300M warm in memory
        asr_engine.AsrLifecycleManager.get_instance().unload()
        self.assertTrue(ctc_aligner.CtcAlignerManager.get_instance().status(LOCAL_MODELS_DIR)["loaded"])

    @unittest.skipUnless(
        ctc_aligner.CtcAlignerManager.is_available(LOCAL_MODELS_DIR)
        and os.path.isdir(UP_DIR),
        "Requires local MMS-300M and historical uploaded WAVs",
    )
    def test_pure_ctc_historical_wavs_zero_whisper(self):
        cases = [
            ("uploaded_media_1796447590356.wav", "or in excess of that.", "pass"),
            ("uploaded_media_1797275981048.wav", "right below the government taxes.", "warning"),
            ("uploaded_media_1797276585403.wav", "because SpaceX has not published United States mobile pricing yet.", "warning"),
            ("uploaded_media_1797581740783.wav", REAL_DETACHED_S_TEXT, "warning"),
        ]
        with patch.object(
            asr_engine.AsrLifecycleManager,
            "get_or_load",
            side_effect=AssertionError("Whisper MUST NOT be called in Pure-CTC check!"),
        ):
            for fn, txt, exp_status in cases:
                fp = os.path.join(UP_DIR, fn)
                if not os.path.isfile(fp):
                    continue
                res = audio_quality.validate_audio_quality(fp, text=txt, language="en", models_dir=LOCAL_MODELS_DIR)
                self.assertEqual(res["status"], exp_status, msg=f"{fn}: {res}")
                if exp_status == "warning":
                    self.assertTrue(any(i.get("code") == "SUSPECTED_STUTTER" for i in res["issues"]), msg=f"{fn}: {res['issues']}")

    _DEV_CHUNKS_JSON = (
        r"C:\Users\lucng\.gemini\antigravity\brain\96398f95-e4a3-44bb-919e-939c7acdfaa5"
        r"\scratch\dev_session_chunks.json"
    )

    @unittest.skipUnless(
        ctc_aligner.CtcAlignerManager.is_available(LOCAL_MODELS_DIR)
        and os.path.isfile(_DEV_CHUNKS_JSON),
        "Requires local MMS-300M and live dev session chunks",
    )
    def test_dev_session_fixes_numbers_missing_and_intrusive_plural(self):
        with open(self._DEV_CHUNKS_JSON, "r", encoding="utf-8") as f:
            chunks = json.load(f)
        needed = {1, 3, 29, 32, 36, 40, 51, 58, 59, 61}
        if any(not os.path.isfile(chunks[i - 1].get("audioFilePath") or "") for i in needed):
            self.skipTest("Dev session WAV files not present on disk")

        with patch.object(
            asr_engine.AsrLifecycleManager,
            "get_or_load",
            side_effect=AssertionError("Whisper MUST NOT be called in Pure-CTC check!"),
        ):
            for idx in (1, 3, 29, 32, 59):
                ch = chunks[idx - 1]
                txt = ch.get("text") or ch.get("originalText") or ""
                res = audio_quality.validate_audio_quality(
                    ch["audioFilePath"], text=txt, language="en", models_dir=LOCAL_MODELS_DIR
                )
                self.assertEqual(res["status"], "pass", msg=f"Chunk #{idx} unexpected issues: {res['issues']}")

            ch58 = chunks[57]
            res58 = audio_quality.validate_audio_quality(
                ch58["audioFilePath"], text=ch58.get("text") or ch58.get("originalText") or "", language="en", models_dir=LOCAL_MODELS_DIR
            )
            self.assertEqual(res58["status"], "warning")
            self.assertTrue(
                any(
                    iss.get("code") == "ABNORMAL_PAUSE" and iss.get("words") == ["vehicle", "does"]
                    for iss in res58["issues"]
                ),
                msg=f"Chunk #58 issues: {res58['issues']}",
            )

            ch40 = chunks[39]
            txt40 = ch40.get("text") or ch40.get("originalText") or ""
            res40_raw = audio_quality.validate_audio_quality(
                ch40["audioFilePath"], text=txt40, language="en", models_dir=LOCAL_MODELS_DIR
            )
            self.assertTrue(
                any(
                    iss.get("code") == "ABNORMAL_PAUSE" and "ctc_leading_pause" in str(iss.get("evidence") or "")
                    for iss in res40_raw["issues"]
                ),
                msg=f"Raw Chunk #40 should catch leading pause/thump: {res40_raw['issues']}",
            )
            with tempfile.TemporaryDirectory() as td:
                tmp40 = os.path.join(td, "c40.wav")
                shutil.copyfile(ch40["audioFilePath"], tmp40)
                sv40 = audio_ops.shape_and_validate_audio(
                    "audio.shape_and_validate",
                    {
                        "audioPath": tmp40,
                        "text": txt40,
                        "language": "en",
                        "modelsDir": LOCAL_MODELS_DIR,
                        "punctuationPauses": {"comma": 0.25, "period": 0.50, "questionExclamation": 0.50, "colonSemicolon": 0.35},
                    },
                    _Ctx(),
                )
                self.assertGreaterEqual(float(sv40.get("leadingTrimmedSec") or 0.0), 0.65)
                self.assertLessEqual(int(sv40.get("leadingSilenceMs") or 999), 200)
                qc40 = sv40["quality"]
                self.assertFalse(
                    any("ctc_leading_pause" in str(iss.get("evidence") or "") for iss in qc40["issues"]),
                    msg=f"Trimmed Chunk #40 should clear leading pause: {qc40['issues']}",
                )
                self.assertTrue(
                    any(
                        iss.get("code") == "ABNORMAL_PAUSE" and iss.get("words") == ["advantage", "with"]
                        for iss in qc40["issues"]
                    ),
                    msg=f"Trimmed Chunk #40 must keep real advantage|with pause: {qc40['issues']}",
                )

            ch36 = chunks[35]
            res36 = audio_quality.validate_audio_quality(
                ch36["audioFilePath"], text=ch36.get("text") or ch36.get("originalText") or "", language="en", models_dir=LOCAL_MODELS_DIR
            )
            self.assertEqual(res36["status"], "warning")
            flagged36 = [w for iss in res36["issues"] for w in (iss.get("words") or [])]
            self.assertNotIn("eightyfour", flagged36)
            self.assertNotIn("eighty-four", flagged36)
            self.assertIn("expenses", flagged36)

            ch61 = chunks[60]
            res61 = audio_quality.validate_audio_quality(
                ch61["audioFilePath"], text=ch61.get("text") or ch61.get("originalText") or "", language="en", models_dir=LOCAL_MODELS_DIR
            )
            self.assertEqual(res61["status"], "warning")
            self.assertTrue(
                any(
                    iss.get("code") == "MISSING_WORD" and "and" in (iss.get("words") or [])
                    for iss in res61["issues"]
                ),
                msg=f"Chunk #61 issues: {res61['issues']}",
            )

            ch51 = chunks[50]
            res51 = audio_quality.validate_audio_quality(
                ch51["audioFilePath"], text=ch51.get("text") or ch51.get("originalText") or "", language="en", models_dir=LOCAL_MODELS_DIR
            )
            self.assertEqual(res51["status"], "warning")
            self.assertTrue(
                any(
                    iss.get("code") == "SUSPECTED_STUTTER"
                    and "ctc_intrusive_plural" in str(iss.get("evidence") or "")
                    and "responsibility" in (iss.get("words") or [])
                    for iss in res51["issues"]
                ),
                msg=f"Chunk #51 issues: {res51['issues']}",
            )

    _DEV_CHUNKS_S2_JSON = (
        r"C:\Users\lucng\.gemini\antigravity\brain\96398f95-e4a3-44bb-919e-939c7acdfaa5"
        r"\scratch\dev_session_chunks_new.json"
    )

    @unittest.skipUnless(
        ctc_aligner.CtcAlignerManager.is_available(LOCAL_MODELS_DIR)
        and os.path.isfile(_DEV_CHUNKS_S2_JSON),
        "Requires local MMS-300M and Session 2 dev chunks",
    )
    def test_session2_partial_garble_soft_plural_and_acronym_pause(self):
        with open(self._DEV_CHUNKS_S2_JSON, "r", encoding="utf-8") as f:
            chunks = json.load(f)
        needed = {8, 12, 19, 20, 29, 35, 47, 50, 51, 54, 58}
        if any(not os.path.isfile(chunks[i - 1].get("audioFilePath") or "") for i in needed):
            self.skipTest("Session 2 WAV files not present on disk")

        with patch.object(
            asr_engine.AsrLifecycleManager,
            "get_or_load",
            side_effect=AssertionError("Whisper MUST NOT be called in Pure-CTC check!"),
        ):
            for idx, word_exp in ((8, "mystery"), (29, "oversight")):
                ch = chunks[idx - 1]
                res = audio_quality.validate_audio_quality(
                    ch["audioFilePath"], text=ch["text"], language="en", models_dir=LOCAL_MODELS_DIR
                )
                self.assertEqual(res["status"], "warning", msg=f"S2 #{idx} should warn: {res}")
                self.assertTrue(
                    any(
                        iss.get("code") == "SUSPECTED_STUTTER"
                        and "ctc_partial_garble" in str(iss.get("evidence") or "")
                        and word_exp in (iss.get("words") or [])
                        for iss in res["issues"]
                    ),
                    msg=f"S2 #{idx} issues: {res['issues']}",
                )

            ch51 = chunks[50]
            res51 = audio_quality.validate_audio_quality(
                ch51["audioFilePath"], text=ch51["text"], language="en", models_dir=LOCAL_MODELS_DIR
            )
            self.assertEqual(res51["status"], "warning")
            self.assertTrue(
                any(
                    iss.get("code") == "SUSPECTED_STUTTER"
                    and "ctc_intrusive_plural" in str(iss.get("evidence") or "")
                    and "highway" in (iss.get("words") or [])
                    for iss in res51["issues"]
                ),
                msg=f"S2 #51 issues: {res51['issues']}",
            )

            ch54 = chunks[53]
            res54 = audio_quality.validate_audio_quality(
                ch54["audioFilePath"], text=ch54["text"], language="en", models_dir=LOCAL_MODELS_DIR
            )
            self.assertEqual(res54["status"], "warning")
            self.assertTrue(
                any("ready" in (iss.get("words") or []) for iss in res54["issues"]),
                msg=f"S2 #54 missing ready: {res54['issues']}",
            )
            self.assertTrue(
                any(
                    iss.get("code") == "ABNORMAL_PAUSE" and iss.get("words") == ["strict", "nhtsa"]
                    for iss in res54["issues"]
                ),
                msg=f"S2 #54 missing strict|N-H-T-S-A pause: {res54['issues']}",
            )

            ch58 = chunks[57]
            res58 = audio_quality.validate_audio_quality(
                ch58["audioFilePath"], text=ch58["text"], language="en", models_dir=LOCAL_MODELS_DIR
            )
            flagged58 = [w for iss in res58["issues"] for w in (iss.get("words") or [])]
            self.assertIn("yards", flagged58)
            self.assertIn("choices", flagged58)

            for clean_idx in (12, 20, 35, 47, 50):
                ch = chunks[clean_idx - 1]
                res = audio_quality.validate_audio_quality(
                    ch["audioFilePath"], text=ch["text"], language="en", models_dir=LOCAL_MODELS_DIR
                )
                self.assertEqual(res["status"], "pass", msg=f"Clean S2 #{clean_idx} false positive: {res['issues']}")

            regen51 = r"C:\Users\lucng\AppData\Roaming\com.voxlab.app\scratch\tts\chunk_51_1797594310140.wav"
            if os.path.isfile(regen51):
                res51_new = audio_quality.validate_audio_quality(
                    regen51, text=chunks[50]["text"], language="en", models_dir=LOCAL_MODELS_DIR
                )
                self.assertEqual(res51_new["status"], "warning")
                self.assertTrue(
                    any(
                        iss.get("code") == "SUSPECTED_STUTTER"
                        and "ctc_partial_garble" in str(iss.get("evidence") or "")
                        and "exit" in (iss.get("words") or [])
                        for iss in res51_new["issues"]
                    ),
                    msg=f"Regen S2 #51 exit issues: {res51_new['issues']}",
                )

            regen54 = r"C:\Users\lucng\AppData\Roaming\com.voxlab.app\scratch\tts\chunk_54_1797594311341.wav"
            if os.path.isfile(regen54):
                sub54 = subtitle_optimizer.generate_srt_from_master_audio(
                    audio_path=regen54,
                    script_text=chunks[53]["text"],
                    language="en",
                    aspect_ratio="16:9",
                    max_lines=2,
                    models_dir=LOCAL_MODELS_DIR,
                )
                self.assertEqual(sub54.get("asrModelId"), ctc_aligner.MMS_FA_MODEL_ID)
                self.assertIn("NHTSA", sub54["srt"])
                self.assertNotIn("N-H-T-S-A", sub54["srt"])


        # Unit-only test for trailing-e & phonetic normalization improvements
    def test_round1_ordinals_units_phonetics_and_pause_clamp(self):
        # 1. Ordinals, decades, and hyphenated alphanumeric codes
        for tok in ("ninth", "eighteenth", "thirtieth", "nineties", "four-oh-one-K"):
            self.assertTrue(ctc_aligner.expand_token_for_ctc(tok, "en")[1]["is_numeric"], tok)
        self.assertFalse(ctc_aligner.expand_token_for_ctc("oh", "en")[1]["is_numeric"])

        # 2. Numeric-adjacent unit helper
        words = ["past", "ninety", "five", "degrees", "versus", "degrees"]
        metas = [ctc_aligner.expand_token_for_ctc(w, "en")[1] for w in words]
        self.assertTrue(ctc_aligner._is_numeric_adjacent_unit(3, words, metas, "degrees"))
        self.assertFalse(ctc_aligner._is_numeric_adjacent_unit(5, words, metas, "degrees"))

        # 3. Phonetics & pronounced-char-probs
        self.assertEqual(ctc_aligner._phonetic_skeleton("awkward"), ctc_aligner._phonetic_skeleton("ocquard"))
        self.assertEqual(ctc_aligner._phonetic_normalize_raw("torque"), "tork")
        self.assertTrue(ctc_aligner._phonetic_normalize_raw("wholesale").startswith("h"))
        # Apostrophe in Musk's and silent trailing -e skipped in pronounced probs
        p_musk = ctc_aligner._pronounced_char_probs(list("musk's"), (0.9, 0.9, 0.9, 0.0, 0.0, 0.04))
        self.assertEqual(len(p_musk), 5)
        p_torq = ctc_aligner._pronounced_char_probs(list("torque"), (0.99, 0.93, 0.98, 0.01, 0.01, 0.07))
        self.assertEqual(len(p_torq), 5)

        # 4. _boundary_silence_interval max_win_end clamp avoids trailing period silence bleed
        sr = 16000
        # Audio: word1 [0.0..0.30], soft trailing w2 [0.35..0.60], period pause [0.60..1.35], next [1.35..1.70]
        mono = np.zeros(int(1.8 * sr), dtype=np.float32)
        t_axis = np.arange(mono.size, dtype=np.float32) / sr
        tone = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_axis)
        for s, e in ((0.0, 0.30), (1.35, 1.70)):
            mono[int(s * sr):int(e * sr)] = tone[int(s * sr):int(e * sr)]
        mono[int(0.35 * sr):int(0.60 * sr)] = 0.002 * np.sin(2.0 * np.pi * 220.0 * t_axis[int(0.35 * sr):int(0.60 * sr)])
        unclamped, _, _ = audio_quality._boundary_silence_interval(mono, sr, 0.0, 0.30, 0.35, 0.60)
        clamped, _, _ = audio_quality._boundary_silence_interval(mono, sr, 0.0, 0.30, 0.35, 0.60, max_win_end=0.62)
        self.assertGreater(unclamped, 0.80)
        self.assertLess(clamped, 0.35)

    def test_ctc_comma_cut_clamp_extra_word_core_and_cupboards(self):
        # 1. _phonetic_normalize_raw removes silent 'p' in 'pb' ('cupboards')
        self.assertNotIn("p", ctc_aligner._phonetic_normalize_raw("cupboards"))

        # 2. _reduce_to_core_defects preserves Rule 2b ctcDetected EXTRA_WORD
        asr_dummy = [{"word": "lower", "startSec": 0.1, "endSec": 0.3, "probability": 0.99}]
        extra_iss = {
            "severity": "warning",
            "code": "EXTRA_WORD",
            "words": ["slote"],
            "timeRange": [0.4, 0.6],
            "ctcDetected": True,
            "evidence": "ctc_intrusive_word greedy='slote' p=0.82 gap=0.42s",
        }
        kept = audio_quality._reduce_to_core_defects([extra_iss], asr_dummy)
        self.assertEqual([x.get("code") for x in kept], ["EXTRA_WORD"])

        # 3. CTC comma shaping never cuts inside SpaceX's /s/ + /p/ stop closure
        sr = 16000
        mono = np.zeros(int(1.6 * sr), dtype=np.float32)
        t_ax = np.arange(mono.size, dtype=np.float32) / sr
        tone = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_ax)
        # "Above" [0.0..0.30], "all," [0.32..0.60], small gap [0.60..0.63],
        # "SpaceX": /s/ [0.63..0.71], /p/ silent stop closure [0.71..0.77], /acex/ [0.77..1.20]
        for s, e in ((0.0, 0.30), (0.32, 0.60), (0.77, 1.20)):
            mono[int(s * sr):int(e * sr)] = tone[int(s * sr):int(e * sr)]
        rng = np.random.default_rng(7)
        s_lo, s_hi = int(0.63 * sr), int(0.71 * sr)
        mono[s_lo:s_hi] = 0.04 * rng.standard_normal(s_hi - s_lo).astype(np.float32)
        ctc_words = [
            {"word": "Above", "startSec": 0.0, "endSec": 0.30, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "all,", "startSec": 0.32, "endSec": 0.60, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "SpaceX", "startSec": 0.63, "endSec": 1.20, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "works.", "startSec": 1.25, "endSec": 1.50, "probability": 0.99, "tokenSource": "ctc_aligner"},
        ]
        _shaped, _upd, edits = audio_ops.shape_internal_punctuation_pauses(
            mono,
            sr,
            "Above all, SpaceX works.",
            {"comma": 0.25, "period": 0.6, "questionExclamation": 0.5, "colonSemicolon": 0.4},
            ctc_words,
        )
        self.assertTrue(edits)
        for ed in edits:
            if ed.get("kind") == "comma":
                self.assertLessEqual(ed["cutIdx"] / float(sr), 0.63 + 0.02)

    def test_round2_numbers_phonetics_stutter_and_pp_guard(self):
        # 1. Fractions & numeric 'to' connector only between numeric tokens
        self.assertTrue(ctc_aligner.expand_token_for_ctc("half", "en")[1]["is_numeric"])
        self.assertTrue(ctc_aligner.expand_token_for_ctc("quarter", "en")[1]["is_numeric"])
        _, meta_num_to = ctc_aligner.expand_token_for_ctc("to", "en", prev_word="$132", next_word="$165")
        self.assertTrue(meta_num_to["is_numeric"])
        _, meta_nonnum_to = ctc_aligner.expand_token_for_ctc("to", "en", prev_word="next", next_word="him")
        self.assertFalse(meta_nonnum_to["is_numeric"])

        # 2. Phonetic rules ('headache', 'climbing', 'aisle', 'sitting') & _pronounced_char_probs
        self.assertEqual(ctc_aligner._phonetic_normalize_raw("headache"), ctc_aligner._phonetic_normalize_raw("headake"))
        self.assertEqual(ctc_aligner._phonetic_normalize_raw("aisle"), ctc_aligner._phonetic_normalize_raw("ile"))
        self.assertNotIn("b", ctc_aligner._phonetic_normalize_raw("climbing"))
        self.assertEqual(ctc_aligner._consonant_skeleton("sitting"), "stn")
        self.assertEqual(len(ctc_aligner._pronounced_char_probs(list("sheet"), (0.2, 0.4, 0.5, 0.6, 0.9))), 3)
        self.assertEqual(len(ctc_aligner._pronounced_char_probs(list("aisle"), (0.8, 0.8, 0.0, 0.9, 0.1))), 3)
        self.assertEqual(len(ctc_aligner._pronounced_char_probs(list("climbing"), (0.9, 0.9, 0.9, 0.9, 0.0, 0.9, 0.8, 0.7))), 6)

        # 3. _find_zero_that_embedded_subject_span ignores PP noun homograph ('across state lines still requires')
        toks, delims = audio_quality.tokenize_text_with_delimiters("convoys across state lines still requires validation")
        clean_toks = [audio_quality.clean_word(w) for w in toks]
        lines_idx = clean_toks.index("lines")
        self.assertIsNone(audio_quality._find_zero_that_embedded_subject_span(toks, clean_toks, delims, lines_idx))

        # 4. Pure-CTC Pass 1 Acoustic burst clears clean high-prob multi-syllable words without Whisper
        sr = 16000
        mono = np.zeros(int(1.2 * sr), dtype=np.float32)
        t_ax = np.arange(mono.size, dtype=np.float32) / sr
        burst_wave = 0.20 * np.sin(2.0 * np.pi * 240.0 * t_ax)
        for s, e in ((0.20, 0.34), (0.56, 0.70)):
            mono[int(s * sr):int(e * sr)] = burst_wave[int(s * sr):int(e * sr)]
        asr_ctc = [{"word": "Cybercab", "startSec": 0.18, "endSec": 0.78, "probability": 0.85, "tokenSource": "ctc_aligner"}]
        stutter_issues = audio_quality.detect_acoustic_stutter(
            mono, sr, text="Cybercab", asr_words=asr_ctc, whisper_model=None, language="en"
        )
        self.assertEqual(stutter_issues, [])

        # 5. _first_word_onset_is_usable accepts spelled leading numeric with speech onset at t0
        mono_num = np.zeros(int(1.4 * sr), dtype=np.float32)
        mono_num[int(0.71 * sr):int(1.20 * sr)] = 0.18 * np.sin(2.0 * np.pi * 220.0 * np.arange(int(0.49 * sr), dtype=np.float32) / sr)
        env_num = ctc_aligner._compute_wave_envelope_10ms(mono_num, sr)
        sp0 = ctc_aligner.CtcCharSpan(
            word_idx=0, raw_word="Nineteen", chars=list("nineteen"), start_sec=0.71, end_sec=1.14, mean_prob=0.009,
            last_char_prob=0.0, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
            gap_left_chars="", gap_right_chars="", right_tail_start_sec=0.71, right_tail_end_sec=1.14,
            left_body_end_sec=1.14, hyphen_gap_bounds=None, char_probs=(0.01,) * 8,
        )
        self.assertTrue(ctc_aligner._first_word_onset_is_usable(sp0, 0.71, [{"is_numeric": True}], 0, env_num))

    def test_round3_phonetics_pauses_and_ctc_thresholds(self):
        # 1. Silent 'p' in '-ceipt' & voicing neutralization z -> s
        self.assertEqual(ctc_aligner._phonetic_normalize_raw("receipt"), ctc_aligner._phonetic_normalize_raw("reseit"))
        self.assertEqual(ctc_aligner._consonant_skeleton("horizon"), "hrsn")
        pp_receipt = ctc_aligner._pronounced_char_probs(
            list("receipt"), (0.99, 0.99, 0.98, 0.99, 0.88, 0.0, 0.001)
        )
        self.assertEqual(len(pp_receipt), 6)

        # 2. Temporal adjunct ('orders | earlier') & appositive ('motor | roughly') PPBs
        for txt, w1, w2 in (
            ("Because Tesla ended Model X orders earlier this year", "orders", "earlier"),
            ("A single compact rear motor roughly the size of a football stays engaged", "motor", "roughly"),
        ):
            sw, dl = audio_quality.tokenize_text_with_delimiters(txt)
            sc = [audio_quality.clean_word(w) for w in sw]
            idx = sc.index(w1)
            self.assertEqual(sc[idx + 1], w2)
            self.assertTrue(
                audio_quality.is_prosodic_phrase_boundary(sw, sc, idx, idx + 1, sw[idx], sw[idx + 1], delimiters=dl)
            )

        # 3. Pure-CTC Pass 1 Acoustic burst clears >= 0.72 multi-syllable words without Whisper
        sr = 16000
        mono = np.zeros(int(1.2 * sr), dtype=np.float32)
        t_ax = np.arange(mono.size, dtype=np.float32) / sr
        burst_wave = 0.20 * np.sin(2.0 * np.pi * 240.0 * t_ax)
        for s, e in ((0.20, 0.34), (0.56, 0.70)):
            mono[int(s * sr):int(e * sr)] = burst_wave[int(s * sr):int(e * sr)]
        asr_ctc = [{"word": "Cybercab", "startSec": 0.18, "endSec": 0.78, "probability": 0.779, "tokenSource": "ctc_aligner"}]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                mono, sr, text="Cybercab", asr_words=asr_ctc, whisper_model=None, language="en"
            ),
            [],
        )

        # 4. Pure-CTC pause ceiling tolerates 0.62s prosodic 'reasoning | while' pause
        sr = 16000
        p_txt = "Real time visual reasoning while drawing less power"
        p_toks, _ = audio_quality.tokenize_text_with_delimiters(p_txt)
        p_audio = np.zeros(int(3.0 * sr), dtype=np.float32)
        t_p = np.arange(p_audio.size, dtype=np.float32) / sr
        tone_p = 0.15 * np.sin(2.0 * np.pi * 200.0 * t_p)
        spans_p = [(0.10, 0.32), (0.34, 0.56), (0.58, 0.85), (0.87, 1.25), (1.87, 2.15), (2.17, 2.45), (2.47, 2.70), (2.72, 2.95)]
        asr_p = []
        for tok, (s, e) in zip(p_toks, spans_p):
            p_audio[int(s * sr):int(e * sr)] = tone_p[int(s * sr):int(e * sr)]
            asr_p.append({"word": tok, "startSec": s, "endSec": e, "probability": 0.99, "tokenSource": "ctc_aligner"})
        p_issues = audio_quality.detect_phrase_internal_pauses(p_txt, asr_p, p_audio, sr)
        self.assertEqual([i for i in p_issues if i.get("code") == "ABNORMAL_PAUSE"], [])

    def test_round4_fixes_and_fn_recovery(self):
        # 1. Compound serial-list subject NP, heavy NP + pre-verbal adverb, multi-word prep, manner adv + prep PPBs
        ppb_cases = [
            (
                "Soft labor costs, municipal permitting delays, and custom rooftop wiring ate every dime of hardware savings.",
                "wiring",
                "ate",
            ),
            (
                "Newly revealed footage from Tesla's Fremont plant in California already shows Optimus robot heads.",
                "California",
                "already",
            ),
            (
                "Tesla has also begun sending personalized purchase invitations to select early customers ahead of initial private deliveries.",
                "customers",
                "ahead",
            ),
            (
                "Supply chain teardowns of the one hundred sixty three kilowatt Cybercab drive unit point directly to ceramic ferrite magnets.",
                "point",
                "directly",
            ),
        ]
        for txt, w1, w2 in ppb_cases:
            sw, dl = audio_quality.tokenize_text_with_delimiters(txt)
            sc = [audio_quality.clean_word(w) for w in sw]
            idx = sc.index(audio_quality.clean_word(w1))
            self.assertEqual(sc[idx + 1], audio_quality.clean_word(w2))
            self.assertTrue(
                audio_quality.is_prosodic_phrase_boundary(sw, sc, idx, idx + 1, sw[idx], sw[idx + 1], delimiters=dl),
                msg=f"Expected PPB for {w1!r} | {w2!r} in: {txt}",
            )

        # 2. Repeated numeric word within 3-token window ('four point four') must not trigger acoustic stutter
        sr = 16000
        mono = np.zeros(int(2.2 * sr), dtype=np.float32)
        t_ax = np.arange(mono.size, dtype=np.float32) / sr
        tone = 0.20 * np.sin(2.0 * np.pi * 220.0 * t_ax)
        for s, e in ((0.20, 0.34), (0.60, 0.74)):
            mono[int(s * sr):int(e * sr)] = tone[int(s * sr):int(e * sr)]
        asr_num = [
            {"word": "four", "startSec": 0.10, "endSec": 0.18, "probability": 0.003, "tokenSource": "ctc_aligner"},
            {"word": "point", "startSec": 0.18, "endSec": 0.56, "probability": 0.000, "tokenSource": "ctc_aligner"},
            {"word": "four", "startSec": 0.56, "endSec": 0.80, "probability": 0.000, "tokenSource": "ctc_aligner"},
            {"word": "billion", "startSec": 0.80, "endSec": 1.20, "probability": 0.950, "tokenSource": "ctc_aligner"},
        ]
        self.assertEqual(
            audio_quality.detect_acoustic_stutter(
                mono, sr, text="four point four billion", asr_words=asr_num, whisper_model=None, language="en"
            ),
            [],
        )

    def test_round5_fixes_and_fn_recovery(self):
        # 1. _SIB_VOWEL_SIB_INTERWORD_ENDINGS covers '-xas' (e.g. 'Texas') without affecting utterance-final Pass 3C
        self.assertIn("xas", audio_quality._SIB_VOWEL_SIB_INTERWORD_ENDINGS)
        self.assertNotIn("xas", audio_quality._SIB_VOWEL_SIB_ENDINGS)

        # 2. Round 5 natural prosodic phrase boundaries (PPBs) must return True, while tight subjects stay False
        ppb_true_cases = [
            (
                "The first comes from a neighborhood cable company demanding one hundred ten dollars just to keep home Wi Fi running.",
                "dollars",
                "just",
            ),
            (
                "turning cold machinery into a polite, predictable presence that answers back clearly without making an independent senior feel talked down to.",
                "clearly",
                "without",
            ),
            (
                "Tesla has also begun sending personalized purchase invitations to select early customers ahead of initial private deliveries scheduled for December.",
                "deliveries",
                "scheduled",
            ),
            (
                "Between year twelve and year fifteen, swapping out an exhausted battery pack and filtration pump can easily run six thousand dollars.",
                "pump",
                "can",
            ),
            (
                "By contrast, tens of thousands of independent owner operators running one or two sleeper rigs on fluctuating spot market rates cannot easily finance a day cab.",
                "rates",
                "cannot",
            ),
            (
                "Back on October twenty first, Tesla's third quarter shareholder report officially confirmed that Optimus had moved off workbenches.",
                "report",
                "officially",
            ),
            (
                "showing the average American motorist spends between nine thousand five hundred and ten thousand dollars annually once full coverage insurance is added.",
                "annually",
                "once",
            ),
            (
                "Right now across America, keeping one average vehicle on the road silently bleeds one thousand seventy two dollars every thirty days.",
                "road",
                "silently",
            ),
        ]
        for txt, w1, w2 in ppb_true_cases:
            sw, dl = audio_quality.tokenize_text_with_delimiters(txt)
            sc = [audio_quality.clean_word(w) for w in sw]
            idx = sc.index(audio_quality.clean_word(w1))
            self.assertEqual(sc[idx + 1], audio_quality.clean_word(w2))
            self.assertTrue(
                audio_quality.is_prosodic_phrase_boundary(sw, sc, idx, idx + 1, sw[idx], sw[idx + 1], delimiters=dl),
                msg=f"Expected PPB for {w1!r} | {w2!r} in: {txt}",
            )

        ppb_false_cases = [
            ("proving photovoltaic silicon was never the expensive part of residential solar.", "silicon", "was"),
            ("Comparing this strategy against Alphabet's Waymo reveals why competitors cannot match.", "Alphabet's", "Waymo"),
            ("why they hesitate when they hear about a $30,000 target price.", "hear", "about"),
        ]
        for txt, w1, w2 in ppb_false_cases:
            sw, dl = audio_quality.tokenize_text_with_delimiters(txt)
            sc = [audio_quality.clean_word(w) for w in sw]
            idx = sc.index(audio_quality.clean_word(w1))
            self.assertFalse(
                audio_quality.is_prosodic_phrase_boundary(sw, sc, idx, idx + 1, sw[idx], sw[idx + 1], delimiters=dl),
                msg=f"Expected NON-PPB for {w1!r} | {w2!r} in: {txt}",
            )

        # 3. trim_leading_nonspeech_with_ctc trims brief isolated non-speech click before long silence
        sr = 16000
        mono_clk = np.zeros(int(1.6 * sr), dtype=np.float32)
        t_c = np.arange(int(0.04 * sr), dtype=np.float32) / sr
        mono_clk[int(0.14 * sr) : int(0.18 * sr)] = (
            0.08 * np.sin(2.0 * np.pi * 1200.0 * t_c) * np.hanning(t_c.size).astype(np.float32)
        )
        t_sp = np.arange(int(0.60 * sr), dtype=np.float32) / sr
        mono_clk[int(0.75 * sr) : int(1.35 * sr)] = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_sp)
        env_clk = ctc_aligner._compute_wave_envelope_10ms(mono_clk, sr)
        sp0_clk = ctc_aligner.CtcCharSpan(
            word_idx=0, raw_word="Seniors", chars=list("seniors"), start_sec=0.75, end_sec=1.20,
            mean_prob=0.90, last_char_prob=0.95, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
            gap_left_chars="", gap_right_chars="", right_tail_start_sec=0.75, right_tail_end_sec=1.20,
            left_body_end_sec=1.20, hyphen_gap_bounds=None, char_probs=(0.90,) * 7,
        )
        import torch
        fake_lp = torch.full((80, 5), -10.0)
        fake_lp[:, 0] = 0.0
        aligned_clk = {
            "span_by_idx": {0: sp0_clk},
            "words": [{"word": "Seniors", "startSec": 0.75, "endSec": 1.20, "probability": 0.90}],
            "prepared_metas": [{"is_numeric": False}],
            "env": env_clk,
            "log_probs": fake_lp,
            "frame_sec": 0.02,
            "id_to_char": {0: "<blank>", 1: "a", 2: "b", 3: "c", 4: "d"},
            "blank_id": 0,
        }
        trimmed, cut_s = ctc_aligner.trim_leading_nonspeech_with_ctc(mono_clk, sr, aligned_clk)
        self.assertGreater(cut_s, 0.40)
        self.assertLess(trimmed.size, mono_clk.size)

    def test_round6_fixes_and_fn_recovery(self):
        # 1. Elidable 'p' in '-mpt-' ('empty' == 'mt')
        self.assertEqual(ctc_aligner._phonetic_normalize_raw("empty"), "emty")
        self.assertEqual(ctc_aligner._consonant_skeleton("empty"), "mt")

        # 2. Round 6 PPB cases: 'horizon|rather', 'outside|can', 'dollars|remain', 'range|remain', 'boardroom|has'
        ppb_cases = [
            ("widespread residential leasing is a late 2027 and beyond horizon rather than a Christmas miracle.", "horizon", "rather"),
            ("Households parking a late 2026 Model 3 or Model Y outside can plug in bidirectional Powershare backup.", "outside", "can"),
            ("Meanwhile, early private Cybercab purchase invitations priced near twenty nine thousand nine hundred ninety dollars remain strictly locked.", "dollars", "remain"),
            ("Both the $30,000 purchase target and the estimated $200 to $500 monthly rental range remain analytical projections.", "range", "remain"),
            ("what began as a frustrated Los Angeles traffic message and a flat refusal inside a German boardroom has grown into a powerhouse.", "boardroom", "has"),
        ]
        for txt, w1, w2 in ppb_cases:
            sw, dl = audio_quality.tokenize_text_with_delimiters(txt)
            sc = [audio_quality.clean_word(w) for w in sw]
            idx = sc.index(audio_quality.clean_word(w1))
            self.assertEqual(sc[idx + 1], audio_quality.clean_word(w2))
            self.assertTrue(
                audio_quality.is_prosodic_phrase_boundary(sw, sc, idx, idx + 1, sw[idx], sw[idx + 1], delimiters=dl),
                msg=f"Expected PPB for {w1!r} | {w2!r} in: {txt}",
            )

        # 3. _is_uppercase_acronym_token handles hyphenated acronyms like 'C-B-S'
        self.assertTrue(audio_quality._is_uppercase_acronym_token("C-B-S"))

        # 4. trim_leading_nonspeech_with_ctc trims brief breath/click (rms50_max ~ 0.036, loud_frac <= 0.30)
        sr = 16000
        mono_br = np.zeros(int(1.6 * sr), dtype=np.float32)
        t_b = np.arange(int(0.05 * sr), dtype=np.float32) / sr
        mono_br[int(0.14 * sr) : int(0.19 * sr)] = (
            0.095 * np.sin(2.0 * np.pi * 900.0 * t_b) * np.hanning(t_b.size).astype(np.float32)
        )
        t_sp = np.arange(int(0.55 * sr), dtype=np.float32) / sr
        mono_br[int(0.81 * sr) : int(1.36 * sr)] = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_sp)
        env_br = ctc_aligner._compute_wave_envelope_10ms(mono_br, sr)
        sp0_br = ctc_aligner.CtcCharSpan(
            word_idx=0, raw_word="Nobody", chars=list("nobody"), start_sec=0.81, end_sec=1.20,
            mean_prob=0.92, last_char_prob=0.95, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
            gap_left_chars="", gap_right_chars="", right_tail_start_sec=0.81, right_tail_end_sec=1.20,
            left_body_end_sec=1.20, hyphen_gap_bounds=None, char_probs=(0.92,) * 6,
        )
        import torch
        fake_lp = torch.full((80, 5), -10.0)
        fake_lp[:, 0] = 0.0
        aligned_br = {
            "span_by_idx": {0: sp0_br},
            "words": [{"word": "Nobody", "startSec": 0.81, "endSec": 1.20, "probability": 0.92}],
            "prepared_metas": [{"is_numeric": False}],
            "env": env_br,
            "log_probs": fake_lp,
            "frame_sec": 0.02,
            "id_to_char": {0: "<blank>", 1: "a", 2: "b", 3: "c", 4: "d"},
            "blank_id": 0,
        }
        trimmed, cut_s = ctc_aligner.trim_leading_nonspeech_with_ctc(mono_br, sr, aligned_br)
        self.assertGreater(cut_s, 0.45)
        self.assertLess(trimmed.size, mono_br.size)

    def test_round7_fixes_and_fn_recovery(self):
        from voxlab_sidecar import audio_quality

        # 1. PPB fixes for heavy relative-clause subject NPs & irregular passive participle
        ppb_cases = [
            (
                "For millions of retirees living on Social Security, watching that much money vanish into a vehicle that sits parked ninety five percent of the time feels like a financial trap.",
                "time",
                "feels",
            ),
            (
                "Anyone over sixty who has hauled heavy suitcases half a mile through freezing wind to reach a distant rideshare lot understands what twenty three feet means in real life.",
                "lot",
                "understands",
            ),
            (
                "Starlink's twenty twenty seven rooftop box and early twenty twenty eight mobile rollout solve your biggest daily headache first.",
                "rollout",
                "solve",
            ),
            (
                "Tesla is actively weighing a dedicated autonomous version of the Model Y built with no steering wheel and no pedals.",
                "Y",
                "built",
            ),
        ]
        for txt, w1, w2 in ppb_cases:
            sw, dl = audio_quality.tokenize_text_with_delimiters(txt)
            sc = [audio_quality.clean_word(w) for w in sw]
            idx = sc.index(audio_quality.clean_word(w1))
            self.assertEqual(sc[idx + 1], audio_quality.clean_word(w2))
            self.assertTrue(
                audio_quality.is_prosodic_phrase_boundary(sw, sc, idx, idx + 1, sw[idx], sw[idx + 1], delimiters=dl),
                msg=f"Expected PPB for {w1!r} | {w2!r} in: {txt}",
            )

        # 2. _is_tight_np_pp_modifier_pair rejects 'the time | feels' (contextual 3sg finite verb)
        txt2 = "a vehicle that sits parked ninety five percent of the time feels like a financial trap."
        sw2, dl2 = audio_quality.tokenize_text_with_delimiters(txt2)
        sc2 = [audio_quality.clean_word(w) for w in sw2]
        i2 = sc2.index("time")
        self.assertFalse(audio_quality._is_tight_np_pp_modifier_pair(sw2, sc2, dl2, i2))

        # 3. _boundary_silence_interval respects min_win_start
        sr = 16000
        y = np.zeros(int(1.2 * sr), dtype=np.float32)
        t_a = np.arange(int(0.18 * sr), dtype=np.float32) / sr
        y[int(0.10 * sr) : int(0.28 * sr)] = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_a)
        # internal stop closure inside word1 [0.28, 0.44]
        t_b = np.arange(int(0.20 * sr), dtype=np.float32) / sr
        y[int(0.74 * sr) : int(0.94 * sr)] = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_b)
        d_full, _, _ = audio_quality._boundary_silence_interval(y, sr, 0.10, 0.44, 0.74, 0.94)
        d_clamped, _, _ = audio_quality._boundary_silence_interval(y, sr, 0.10, 0.44, 0.74, 0.94, min_win_start=0.38)
        self.assertGreater(d_full, 0.40)
        self.assertLess(d_clamped, 0.39)

        # 4. Vowel-onset letter name 'H' walk-left prevents false ctc_leading_pause (mirrors real 05/010)
        import torch
        mono_h = np.zeros(int(1.5 * sr), dtype=np.float32)
        t_br = np.arange(int(0.05 * sr), dtype=np.float32) / sr
        mono_h[int(0.18 * sr) : int(0.23 * sr)] = (
            0.17 * np.sin(2.0 * np.pi * 600.0 * t_br) * np.hanning(t_br.size).astype(np.float32)
        )
        t_v = np.arange(int(0.16 * sr), dtype=np.float32) / sr
        mono_h[int(0.58 * sr) : int(0.74 * sr)] = 0.22 * np.sin(2.0 * np.pi * 300.0 * t_v)
        mono_h[int(0.78 * sr) : int(1.30 * sr)] = 0.25 * np.sin(2.0 * np.pi * 220.0 * np.arange(int(0.52 * sr), dtype=np.float32) / sr)
        env_h = ctc_aligner._compute_wave_envelope_10ms(mono_h, sr)
        sp_h = ctc_aligner.CtcCharSpan(
            word_idx=0, raw_word="H", chars=["h"], start_sec=0.78, end_sec=0.82,
            mean_prob=0.95, last_char_prob=0.95, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
            gap_left_chars="", gap_right_chars="", right_tail_start_sec=0.78, right_tail_end_sec=0.82,
            left_body_end_sec=0.82, hyphen_gap_bounds=None, char_probs=(0.95,),
        )
        lp_h = torch.full((75, 5), -10.0)
        lp_h[:, 0] = 0.0
        res_h = ctc_aligner.validate_chunk_ctc_only(
            mono_h, sr, "H", language="en",
            precomputed={
                "words": [{"word": "H", "startSec": 0.78, "endSec": 0.82, "probability": 0.95, "tokenSource": "ctc_aligner"}],
                "span_by_idx": {0: sp_h},
                "prepared_metas": [{"is_numeric": False}],
                "src_words": ["H"],
                "delims": ["", ""],
                "split_body_end_by_src": {},
                "log_probs": lp_h,
                "frame_sec": 0.02,
                "vocab": {"h": 1},
                "id_to_char": {0: "<blank>", 1: "h"},
                "blank_id": 0,
                "env": env_h,
            },
        )
        lead_iss = [i for i in (res_h or {}).get("issues", []) if "ctc_leading_pause" in i.get("evidence", "")]
        self.assertEqual(lead_iss, [])

    def test_round8_fixes_and_fn_recovery(self):
        # 1. Version/model/product heads prevent false quant+three matching ('Powerwall three | carry', 'Generation Three | raise')
        for txt, w1, w2 in (
            ("Lithium iron phosphate cells inside Powerwall three carry a ten year warranty.", "three", "carry"),
            ("Engineering specifications discussed around Optimus Generation Three raise each hand.", "three", "raise"),
        ):
            sw, dl = audio_quality.tokenize_text_with_delimiters(txt)
            sc = [audio_quality.clean_word(w) for w in sw]
            idx = sc.index(w1)
            self.assertFalse(
                audio_quality._is_small_quantifier_noun_pair(sw, sc, dl, idx, idx),
                msg=f"Did not expect quant+three on {w1!r} | {w2!r} in: {txt}",
            )
            self.assertTrue(
                audio_quality.is_prosodic_phrase_boundary(sw, sc, idx, idx + 1, sw[idx], sw[idx + 1], delimiters=dl),
                msg=f"Expected heavy-subject PPB on {w1!r} | {w2!r} in: {txt}",
            )

        # 2. Normal quantifier noun pair still matches ('one | metro area')
        txt_q = "Scale that math across one metro area today."
        sw_q, dl_q = audio_quality.tokenize_text_with_delimiters(txt_q)
        sc_q = [audio_quality.clean_word(w) for w in sw_q]
        iq = sc_q.index("one")
        self.assertTrue(audio_quality._is_small_quantifier_noun_pair(sw_q, sc_q, dl_q, iq, iq))

        # 3. Sentence-initial 'Or type' allows slightly longer dramatic conjunction breath (0.31s < 0.42s)
        sr = 16000
        y_or = np.zeros(int(1.6 * sr), dtype=np.float32)
        t_ax = np.arange(y_or.size, dtype=np.float32) / sr
        tone = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_ax)
        y_or[int(0.22 * sr) : int(0.38 * sr)] = tone[int(0.22 * sr) : int(0.38 * sr)]
        y_or[int(0.69 * sr) : int(0.95 * sr)] = tone[int(0.69 * sr) : int(0.95 * sr)]
        asr_or = [
            {"word": "Or", "startSec": 0.22, "endSec": 0.38, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "type", "startSec": 0.69, "endSec": 0.95, "probability": 0.95, "tokenSource": "ctc_aligner"},
        ]
        self.assertEqual(
            [i for i in audio_quality.detect_phrase_internal_pauses("Or type Option C.", asr_or, y_or, sr) if i.get("code") == "ABNORMAL_PAUSE"],
            [],
        )

        # 4. 'that | typically' (0.43s) stays below 0.48s threshold for relative-pronoun + -ly adverb
        y_tt = np.zeros(int(2.0 * sr), dtype=np.float32)
        t_tt = np.arange(y_tt.size, dtype=np.float32) / sr
        tone_tt = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_tt)
        y_tt[int(0.20 * sr) : int(0.40 * sr)] = tone_tt[int(0.20 * sr) : int(0.40 * sr)]
        y_tt[int(0.83 * sr) : int(1.25 * sr)] = tone_tt[int(0.83 * sr) : int(1.25 * sr)]
        asr_tt = [
            {"word": "market", "startSec": 0.02, "endSec": 0.19, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "that", "startSec": 0.20, "endSec": 0.40, "probability": 0.95, "tokenSource": "ctc_aligner"},
            {"word": "typically", "startSec": 0.83, "endSec": 1.25, "probability": 0.99, "tokenSource": "ctc_aligner"},
        ]
        self.assertEqual(
            [i for i in audio_quality.detect_phrase_internal_pauses("market that typically absorbs.", asr_tt, y_tt, sr) if i.get("code") == "ABNORMAL_PAUSE"],
            [],
        )

    def test_round9_fixes_and_fn_recovery(self):
        sr = 16000
        # 1. 'Optimus | Generation' (0.33s) allowed under compound_proper_noun version/generation threshold (0.38s)
        y_og = np.zeros(int(2.0 * sr), dtype=np.float32)
        t_og = np.arange(y_og.size, dtype=np.float32) / sr
        tone_og = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_og)
        y_og[int(0.20 * sr) : int(0.60 * sr)] = tone_og[int(0.20 * sr) : int(0.60 * sr)]
        y_og[int(0.93 * sr) : int(1.35 * sr)] = tone_og[int(0.93 * sr) : int(1.35 * sr)]
        asr_og = [
            {"word": "Optimus", "startSec": 0.20, "endSec": 0.60, "probability": 0.85, "tokenSource": "ctc_aligner"},
            {"word": "Generation", "startSec": 0.93, "endSec": 1.35, "probability": 0.98, "tokenSource": "ctc_aligner"},
            {"word": "Three", "startSec": 1.38, "endSec": 1.65, "probability": 0.95, "tokenSource": "ctc_aligner"},
        ]
        self.assertEqual(
            [i for i in audio_quality.detect_phrase_internal_pauses("Optimus Generation Three.", asr_og, y_og, sr) if i.get("code") == "ABNORMAL_PAUSE"],
            [],
        )

        # 2. 'between | Elon' (0.31s) allowed under preposition-head threshold (0.34s)
        y_be = np.zeros(int(2.0 * sr), dtype=np.float32)
        t_be = np.arange(y_be.size, dtype=np.float32) / sr
        tone_be = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_be)
        y_be[int(0.20 * sr) : int(0.50 * sr)] = tone_be[int(0.20 * sr) : int(0.50 * sr)]
        y_be[int(0.81 * sr) : int(1.10 * sr)] = tone_be[int(0.81 * sr) : int(1.10 * sr)]
        asr_be = [
            {"word": "stand", "startSec": 0.02, "endSec": 0.18, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "between", "startSec": 0.20, "endSec": 0.50, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "Elon", "startSec": 0.81, "endSec": 1.10, "probability": 0.80, "tokenSource": "ctc_aligner"},
        ]
        self.assertEqual(
            [i for i in audio_quality.detect_phrase_internal_pauses("stand between Elon.", asr_be, y_be, sr) if i.get("code") == "ABNORMAL_PAUSE"],
            [],
        )

        # 3. Rule 3b skips intrusive plural before single letter 'C' ('Option C')
        import torch
        mono_oc = np.zeros(int(1.2 * sr), dtype=np.float32)
        t_oc = np.arange(int(0.12 * sr), dtype=np.float32) / sr
        # high-freq noise simulating /s/ onset of letter 'C'
        rng = np.random.default_rng(0)
        mono_oc[int(0.45 * sr) : int(0.57 * sr)] = 0.08 * rng.standard_normal(t_oc.size).astype(np.float32)
        env_oc = ctc_aligner._compute_wave_envelope_10ms(mono_oc, sr)
        sp_opt = ctc_aligner.CtcCharSpan(
            word_idx=0, raw_word="Option", chars=list("option"), start_sec=0.10, end_sec=0.42,
            mean_prob=0.97, last_char_prob=0.90, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
            gap_left_chars="", gap_right_chars="", right_tail_start_sec=0.10, right_tail_end_sec=0.42,
            left_body_end_sec=0.42, hyphen_gap_bounds=None, char_probs=(0.97,) * 6,
        )
        sp_c = ctc_aligner.CtcCharSpan(
            word_idx=1, raw_word="C", chars=["c"], start_sec=0.56, end_sec=0.72,
            mean_prob=0.95, last_char_prob=0.95, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
            gap_left_chars="", gap_right_chars="", right_tail_start_sec=0.56, right_tail_end_sec=0.72,
            left_body_end_sec=0.72, hyphen_gap_bounds=None, char_probs=(0.95,),
        )
        vocab_oc = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys("optioncs"))}
        id_to_char_oc = {0: "<blank>", **{v: k for k, v in vocab_oc.items()}}
        lp_oc = torch.full((60, len(vocab_oc) + 1), -10.0)
        lp_oc[:, 0] = 0.0
        for fr_i, ch in [(5, "o"), (8, "p"), (11, "t"), (14, "i"), (17, "o"), (20, "n"), (24, "s")]:
            lp_oc[fr_i, 0] = -10.0
            lp_oc[fr_i, vocab_oc[ch]] = 0.0
        res_oc = ctc_aligner.validate_chunk_ctc_only(
            mono_oc, sr, "Option C", language="en",
            precomputed={
                "words": [
                    {"word": "Option", "startSec": 0.10, "endSec": 0.42, "probability": 0.97, "tokenSource": "ctc_aligner"},
                    {"word": "C", "startSec": 0.56, "endSec": 0.72, "probability": 0.95, "tokenSource": "ctc_aligner"},
                ],
                "span_by_idx": {0: sp_opt, 1: sp_c},
                "prepared_metas": [{"is_numeric": False}, {"is_numeric": False}],
                "src_words": ["Option", "C"],
                "delims": ["", " ", ""],
                "split_body_end_by_src": {},
                "log_probs": lp_oc,
                "frame_sec": 0.02,
                "vocab": vocab_oc,
                "id_to_char": id_to_char_oc,
                "blank_id": 0,
                "env": env_oc,
            },
        )
        self.assertEqual([i for i in (res_oc or {}).get("issues", []) if "ctc_intrusive_plural" in i.get("evidence", "")], [])

    def test_round10_fixes_and_fn_recovery(self):
        import torch

        sr = 16000
        # 1. 'to drop | separate' (0.30s) allowed under to+verb post-verb pause ceiling (0.34s)
        y_ds = np.zeros(int(2.0 * sr), dtype=np.float32)
        t_ds = np.arange(y_ds.size, dtype=np.float32) / sr
        tone_ds = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_ds)
        y_ds[int(0.05 * sr) : int(0.18 * sr)] = tone_ds[int(0.05 * sr) : int(0.18 * sr)]
        y_ds[int(0.20 * sr) : int(0.45 * sr)] = tone_ds[int(0.20 * sr) : int(0.45 * sr)]
        y_ds[int(0.75 * sr) : int(1.15 * sr)] = tone_ds[int(0.75 * sr) : int(1.15 * sr)]
        asr_ds = [
            {"word": "to", "startSec": 0.05, "endSec": 0.18, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "drop", "startSec": 0.20, "endSec": 0.45, "probability": 1.00, "tokenSource": "ctc_aligner"},
            {"word": "separate", "startSec": 0.75, "endSec": 1.15, "probability": 0.95, "tokenSource": "ctc_aligner"},
            {"word": "bills", "startSec": 1.18, "endSec": 1.50, "probability": 0.98, "tokenSource": "ctc_aligner"},
        ]
        self.assertEqual(
            [i for i in audio_quality.detect_phrase_internal_pauses("to drop separate bills.", asr_ds, y_ds, sr) if i.get("code") == "ABNORMAL_PAUSE"],
            [],
        )

        # Helper to build synthetic CTC precomputed payloads
        def _mk_pre(words_spec, seq_frames, dur_sec=1.2, hf_window=None):
            mono = np.zeros(int(dur_sec * sr), dtype=np.float32)
            if hf_window is not None:
                rng = np.random.default_rng(7)
                a0, a1 = int(hf_window[0] * sr), int(hf_window[1] * sr)
                mono[a0:a1] = 0.08 * rng.standard_normal(a1 - a0).astype(np.float32)
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            chars_all = "".join(w for w, *_ in words_spec) + "".join(ch for _, ch in seq_frames)
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(chars_all))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            n_fr = max(60, int(dur_sec / 0.02) + 2)
            lp = torch.full((n_fr, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            for fr_i, ch in seq_frames:
                lp[fr_i, 0] = -10.0
                lp[fr_i, vocab[ch]] = 0.0
            span_by_idx = {}
            words_out = []
            src_words = []
            for wi, (raw, st, en, mp, lp_last, cprobs) in enumerate(words_spec):
                ch_list = list(raw.lower())
                span_by_idx[wi] = ctc_aligner.CtcCharSpan(
                    word_idx=wi, raw_word=raw, chars=ch_list, start_sec=st, end_sec=en,
                    mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                    gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                    left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
                )
                words_out.append({"word": raw, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"})
                src_words.append(raw)
            return mono, {
                "words": words_out,
                "span_by_idx": span_by_idx,
                "prepared_metas": [{"is_numeric": False} for _ in words_spec],
                "src_words": src_words,
                "delims": [""] + [" "] * (len(words_spec) - 1) + [""],
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 2. Rule 3b skips intrusive plural when tail 's' belongs to next word ('separate assembly' -> 'separetassembly')
        mono_sa, pre_sa = _mk_pre(
            [
                ("separate", 0.10, 0.44, 0.79, 0.90, [0.99] * 8),
                ("assembly", 0.44, 0.82, 0.99, 0.90, [0.99] * 8),
            ],
            [(6, "s"), (8, "e"), (10, "p"), (12, "a"), (14, "r"), (16, "a"), (18, "t"), (21, "e"),
             (23, "a"), (25, "s"), (27, "e"), (29, "m"), (31, "b"), (33, "l"), (35, "y")],
            hf_window=(0.40, 0.56),
        )
        res_sa = ctc_aligner.validate_chunk_ctc_only(mono_sa, sr, "separate assembly", language="en", precomputed=pre_sa)
        self.assertEqual([i for i in (res_sa or {}).get("issues", []) if "ctc_intrusive_plural" in i.get("evidence", "")], [])

        # 3. Rule 4b _hp_intrusive_s_prefix catches 'spectrum' -> 'suspectrum'
        mono_sp, pre_sp = _mk_pre(
            [("spectrum", 0.10, 0.62, 0.99, 0.99, [0.99] * 8)],
            [(6, "s"), (8, "u"), (10, "s"), (12, "p"), (14, "e"), (16, "c"), (18, "t"), (20, "r"), (22, "u"), (24, "m")],
        )
        res_sp = ctc_aligner.validate_chunk_ctc_only(mono_sp, sr, "spectrum", language="en", precomputed=pre_sp)
        self.assertTrue(any("ctc_partial_garble" in i.get("evidence", "") for i in (res_sp or {}).get("issues", [])))

        # 4. Rule 4b _hp_intrusive_medial_s catches 'subassemblies' -> 'subsassemblies'
        #    and skips doubled 's' ('operates' -> 'operatess')
        mono_sb, pre_sb = _mk_pre(
            [("subassemblies", 0.10, 0.80, 0.99, 0.99, [0.99] * 13)],
            [(6 + k * 2, ch) for k, ch in enumerate("subsassemblies")],
        )
        res_sb = ctc_aligner.validate_chunk_ctc_only(mono_sb, sr, "subassemblies", language="en", precomputed=pre_sb)
        self.assertTrue(any("ctc_partial_garble" in i.get("evidence", "") for i in (res_sb or {}).get("issues", [])))

        mono_op, pre_op = _mk_pre(
            [("operates", 0.10, 0.56, 0.96, 0.93, [0.96] * 8)],
            [(6 + k * 2, ch) for k, ch in enumerate("operatess")],
        )
        res_op = ctc_aligner.validate_chunk_ctc_only(mono_op, sr, "operates", language="en", precomputed=pre_op)
        self.assertEqual([i for i in (res_op or {}).get("issues", []) if "ctc_partial_garble" in i.get("evidence", "")], [])

        # 5. Rule 4b multi_dead_char_garble catches 'pedals' -> 'pills', skips 'cupboards' -> 'coverds'
        mono_pd, pre_pd = _mk_pre(
            [("pedals", 0.10, 0.42, 0.50, 0.99, [1.0, 0.01, 0.00, 0.00, 1.0, 1.0])],
            [(6, "p"), (9, "i"), (12, "l"), (15, "l"), (18, "s")],
        )
        res_pd = ctc_aligner.validate_chunk_ctc_only(mono_pd, sr, "pedals", language="en", precomputed=pre_pd)
        self.assertTrue(any("ctc_partial_garble" in i.get("evidence", "") for i in (res_pd or {}).get("issues", [])))

        mono_cb, pre_cb = _mk_pre(
            [("cupboards", 0.10, 0.58, 0.48, 0.99, [1.0, 0.0, 0.0, 0.08, 0.24, 0.0, 1.0, 1.0, 1.0])],
            [(6 + k * 3, ch) for k, ch in enumerate("coverds")],
        )
        res_cb = ctc_aligner.validate_chunk_ctc_only(mono_cb, sr, "cupboards", language="en", precomputed=pre_cb)
        self.assertEqual([i for i in (res_cb or {}).get("issues", []) if "ctc_partial_garble" in i.get("evidence", "")], [])

    def test_round11_fixes_and_fn_recovery(self):
        import torch

        sr = 16000
        # 1. Borderline unpunctuated pauses before 'to' ('trip | to', 0.42s) and after plural '-s' before 'ever' ('shipments | ever', 0.42s)
        def _mk_pause_wave(a_st, a_en, b_st, b_en, dur=2.0):
            y = np.zeros(int(dur * sr), dtype=np.float32)
            t = np.arange(y.size, dtype=np.float32) / sr
            tone = 0.25 * np.sin(2.0 * np.pi * 220.0 * t)
            y[int(a_st * sr) : int(a_en * sr)] = tone[int(a_st * sr) : int(a_en * sr)]
            y[int(b_st * sr) : int(b_en * sr)] = tone[int(b_st * sr) : int(b_en * sr)]
            return y

        y_tt = _mk_pause_wave(0.20, 0.50, 0.92, 1.50)
        asr_tt = [
            {"word": "round", "startSec": 0.02, "endSec": 0.18, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "trip", "startSec": 0.20, "endSec": 0.50, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "to", "startSec": 0.92, "endSec": 1.12, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "clinic", "startSec": 1.14, "endSec": 1.50, "probability": 0.99, "tokenSource": "ctc_aligner"},
        ]
        # The 400 ms preposition threshold catches this 420 ms gap.
        self.assertTrue(any(
            issue["code"] == "ABNORMAL_PAUSE"
            for issue in audio_quality.detect_phrase_internal_pauses("round trip to clinic.", asr_tt, y_tt, sr)
        ))

        y_se = _mk_pause_wave(0.20, 0.60, 1.02, 1.32)
        asr_se = [
            {"word": "consumer", "startSec": 0.02, "endSec": 0.18, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "shipments", "startSec": 0.20, "endSec": 0.60, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "ever", "startSec": 1.02, "endSec": 1.32, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "begin", "startSec": 1.35, "endSec": 1.70, "probability": 0.99, "tokenSource": "ctc_aligner"},
        ]
        self.assertEqual(
            [i for i in audio_quality.detect_phrase_internal_pauses("consumer shipments ever begin.", asr_se, y_se, sr) if i.get("code") == "ABNORMAL_PAUSE"],
            [],
        )

        # 2. 'the entire | research' (0.35s) allowed under 0.38s threshold
        y_er = _mk_pause_wave(0.20, 0.55, 0.90, 1.30)
        asr_er = [
            {"word": "the", "startSec": 0.02, "endSec": 0.18, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "entire", "startSec": 0.20, "endSec": 0.55, "probability": 0.95, "tokenSource": "ctc_aligner"},
            {"word": "research", "startSec": 0.90, "endSec": 1.30, "probability": 0.98, "tokenSource": "ctc_aligner"},
            {"word": "budget", "startSec": 1.33, "endSec": 1.70, "probability": 0.98, "tokenSource": "ctc_aligner"},
        ]
        self.assertEqual(
            [i for i in audio_quality.detect_phrase_internal_pauses("the entire research budget.", asr_er, y_er, sr) if i.get("code") == "ABNORMAL_PAUSE"],
            [],
        )

        # Helper for CTC synthetic checks
        def _mk_pre11(word, st, en, mp, lp_last, cprobs, greedy):
            mono = np.zeros(int(1.2 * sr), dtype=np.float32)
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(word + greedy))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            lp = torch.full((65, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            for k, ch in enumerate(greedy):
                fr_i = min(63, 6 + k * 2)
                lp[fr_i, 0] = -10.0
                lp[fr_i, vocab[ch]] = 0.0
            sp = ctc_aligner.CtcCharSpan(
                word_idx=0, raw_word=word, chars=list(word), start_sec=st, end_sec=en,
                mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
            )
            return mono, {
                "words": [{"word": word, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"}],
                "span_by_idx": {0: sp},
                "prepared_metas": [{"is_numeric": False}],
                "src_words": [word],
                "delims": ["", ""],
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 3. American flap-t past-tense 'heated' -> 'hedid' is skipped by multi_dead_char_garble
        m_ht, p_ht = _mk_pre11("heated", 0.10, 0.40, 0.52, 0.99, [0.81, 1.0, 0.0, 0.0, 0.0, 1.0], "hedid")
        r_ht = ctc_aligner.validate_chunk_ctc_only(m_ht, sr, "heated", language="en", precomputed=p_ht)
        self.assertEqual([i for i in (r_ht or {}).get("issues", []) if "ctc_partial_garble" in i.get("evidence", "")], [])

        # 4. _hp_intrusive_medial_s catches 'subway' -> 'subsway'
        m_sw, p_sw = _mk_pre11("subway", 0.10, 0.50, 0.99, 0.99, [0.99] * 6, "subsway")
        r_sw = ctc_aligner.validate_chunk_ctc_only(m_sw, sr, "subway", language="en", precomputed=p_sw)
        self.assertTrue(any("ctc_partial_garble" in i.get("evidence", "") for i in (r_sw or {}).get("issues", [])))

        # 5. _hp_dead_pair_drop catches 'demagnetization' -> 'demagnization'
        dm_probs = [1.0, 0.99, 1.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.98, 0.59, 1.0, 1.0, 1.0, 1.0, 1.0]
        m_dm, p_dm = _mk_pre11("demagnetization", 0.10, 0.90, 0.84, 1.0, dm_probs, "demagnization")
        r_dm = ctc_aligner.validate_chunk_ctc_only(m_dm, sr, "demagnetization", language="en", precomputed=p_dm)
        self.assertTrue(any("ctc_partial_garble" in i.get("evidence", "") for i in (r_dm or {}).get("issues", [])))

    def test_round12_fixes_and_fn_recovery(self):
        import torch

        sr = 16000

        def _mk_pre12(words_spec, greedy_by_word=None, amp=0.0):
            # words_spec: list of (word, st, en, mp, lp_last, cprobs)
            greedy_by_word = greedy_by_word or {}
            max_en = max(en for _, _, en, _, _, _ in words_spec) + 0.4
            mono = np.zeros(int(max_en * sr), dtype=np.float32)
            if amp > 0.0:
                t_ax = np.arange(mono.size, dtype=np.float32) / sr
                for _, st, en, _, _, _ in words_spec:
                    mono[int(st * sr) : int(en * sr)] = amp * np.sin(2.0 * np.pi * 220.0 * t_ax[int(st * sr) : int(en * sr)])
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            all_chars = "".join(w.lower() for w, *_ in words_spec) + "".join(greedy_by_word.values())
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(all_chars))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            n_frames = int(np.ceil(max_en / 0.02)) + 2
            lp = torch.full((n_frames, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            spans = {}
            wlist = []
            src_words = []
            for idx, (w, st, en, mp, lp_last, cprobs) in enumerate(words_spec):
                wl = w.lower()
                g = greedy_by_word.get(idx, "")
                if g:
                    f_start = max(0, int(round(st / 0.02)))
                    f_end = max(f_start + len(g), int(round(en / 0.02)))
                    step = max(1, (f_end - f_start) // max(1, len(g)))
                    for k, ch in enumerate(g):
                        fr_i = min(n_frames - 1, f_start + k * step)
                        lp[fr_i, 0] = -10.0
                        lp[fr_i, vocab[ch]] = 0.0
                spans[idx] = ctc_aligner.CtcCharSpan(
                    word_idx=idx, raw_word=w, chars=list(wl), start_sec=st, end_sec=en,
                    mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                    gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                    left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
                )
                wlist.append({"word": w, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"})
                src_words.append(w)
            delims = [""] + [" "] * (len(words_spec) - 1) + [""]
            return mono, " ".join(src_words), {
                "words": wlist,
                "span_by_idx": spans,
                "prepared_metas": [{"is_numeric": False} for _ in words_spec],
                "src_words": src_words,
                "delims": delims,
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 1. FP fix: 'Does spinning' (/s/+/s/ boundary clipped 'do', ext='dos')
        m_ds, t_ds, p_ds = _mk_pre12(
            [
                ("Does", 0.16, 0.30, 0.517, 0.031, [0.978, 0.99, 0.068, 0.031]),
                ("spinning", 0.32, 0.72, 0.90, 0.95, [0.90] * 8),
            ],
            greedy_by_word={0: "do", 1: "spinning"},
        )
        # Put an 's' at 0.32 (within +0.06s extended window of 'Does')
        p_ds["log_probs"][15, 0] = -10.0
        p_ds["log_probs"][15, p_ds["vocab"]["s"]] = 0.0
        r_ds = ctc_aligner.validate_chunk_ctc_only(m_ds, sr, t_ds, language="en", precomputed=p_ds)
        self.assertEqual([i for i in (r_ds or {}).get("issues", []) if "does" in i.get("words", [])], [])

        # 2. FP fix: 'churn' -> 'turn' with eff_last_p=0.786 (>= 0.70)
        m_ch, t_ch, p_ch = _mk_pre12(
            [("churn", 0.10, 0.34, 0.595, 0.786, [0.0, 0.0, 0.999, 1.0, 0.786])],
            greedy_by_word={0: "turn"},
        )
        r_ch = ctc_aligner.validate_chunk_ctc_only(m_ch, sr, t_ch, language="en", precomputed=p_ch)
        self.assertEqual([i for i in (r_ch or {}).get("issues", []) if "ctc_partial_garble" in i.get("evidence", "")], [])

        # 3. FP fix: empty-greedy strongly-voiced 'twin' before numeric '10-mile'
        m_tw, t_tw, p_tw = _mk_pre12(
            [
                ("twin", 0.20, 0.40, 0.068, 0.081, [0.101, 0.051, 0.04, 0.081]),
                ("10-mile", 0.50, 0.90, 0.60, 0.80, [0.60] * 7),
            ],
            greedy_by_word={0: "", 1: "tenmile"},
            amp=0.25,
        )
        r_tw = ctc_aligner.validate_chunk_ctc_only(m_tw, sr, t_tw, language="en", precomputed=p_tw)
        self.assertEqual([i for i in (r_tw or {}).get("issues", []) if "twin" in i.get("words", [])], [])

        # 4. FN recovery: 'query' -> 'cry' (dead_onset_or_medial_5_6)
        m_qr, t_qr, p_qr = _mk_pre12(
            [("query", 0.10, 0.32, 0.339, 0.734, [0.03, 0.03, 0.01, 0.90, 0.734])],
            greedy_by_word={0: "cry"},
        )
        r_qr = ctc_aligner.validate_chunk_ctc_only(m_qr, sr, t_qr, language="en", precomputed=p_qr)
        self.assertTrue(any("query" in i.get("words", []) for i in (r_qr or {}).get("issues", [])))

        # 5. FN recovery: 'outlet' -> 'elet' (dead_onset_or_medial_5_6)
        m_ol, t_ol, p_ol = _mk_pre12(
            [("outlet", 0.10, 0.40, 0.526, 0.977, [0.263, 0.007, 0.001, 0.996, 0.91, 0.977])],
            greedy_by_word={0: "elet"},
        )
        r_ol = ctc_aligner.validate_chunk_ctc_only(m_ol, sr, t_ol, language="en", precomputed=p_ol)
        self.assertTrue(any("outlet" in i.get("words", []) for i in (r_ol or {}).get("issues", [])))

        # 6. FN recovery: 'dysprosium' -> 'disprotrum' (long_word_dead_medial_sub)
        m_dp, t_dp, p_dp = _mk_pre12(
            [("dysprosium", 0.10, 0.70, 0.669, 0.963, [0.996, 0.004, 0.99, 0.992, 0.986, 0.946, 0.001, 0.013, 0.799, 0.963])],
            greedy_by_word={0: "disprotrum"},
        )
        r_dp = ctc_aligner.validate_chunk_ctc_only(m_dp, sr, t_dp, language="en", precomputed=p_dp)
        self.assertTrue(any("dysprosium" in i.get("words", []) for i in (r_dp or {}).get("issues", [])))

        # 7. FN recovery: 'slowly' (mp=0.016, Rule 4 severe_deleted dead zone closed)
        m_sl, t_sl, p_sl = _mk_pre12(
            [("slowly", 0.10, 0.36, 0.016, 0.0, [0.03, 0.02, 0.04, 0.0, 0.0, 0.0])],
            greedy_by_word={0: ""},
        )
        r_sl = ctc_aligner.validate_chunk_ctc_only(m_sl, sr, t_sl, language="en", precomputed=p_sl)
        self.assertTrue(any(i.get("code") == "MISSING_WORD" and "slowly" in i.get("words", []) for i in (r_sl or {}).get("issues", [])))

        # 8. FN recovery: possessive onset substitution "Tesla's" -> "fesala's"
        m_ts, t_ts, p_ts = _mk_pre12(
            [("Tesla's", 0.10, 0.56, 0.717, 0.977, [0.003, 0.966, 0.96, 0.99, 0.717, 0.563, 0.977])],
            greedy_by_word={0: "fesala's"},
        )
        r_ts = ctc_aligner.validate_chunk_ctc_only(m_ts, sr, t_ts, language="en", precomputed=p_ts)
        self.assertTrue(any("ctc_partial_garble" in i.get("evidence", "") for i in (r_ts or {}).get("issues", [])))

    def test_round13_fixes_and_fn_recovery(self):
        import torch

        sr = 16000

        # 1. 'the exact | dysprosium' (0.31s) allowed under 0.38s modifier ceiling
        y_ed = np.zeros(int(2.0 * sr), dtype=np.float32)
        t_ed = np.arange(y_ed.size, dtype=np.float32) / sr
        tone_ed = 0.25 * np.sin(2.0 * np.pi * 220.0 * t_ed)
        for st, en in [(0.02, 0.18), (0.20, 0.55), (0.86, 1.35)]:
            y_ed[int(st * sr) : int(en * sr)] = tone_ed[int(st * sr) : int(en * sr)]
        asr_ed = [
            {"word": "the", "startSec": 0.02, "endSec": 0.18, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": "exact", "startSec": 0.20, "endSec": 0.55, "probability": 0.98, "tokenSource": "ctc_aligner"},
            {"word": "dysprosium", "startSec": 0.86, "endSec": 1.35, "probability": 0.95, "tokenSource": "ctc_aligner"},
        ]
        self.assertEqual(
            [i for i in audio_quality.detect_phrase_internal_pauses("the exact dysprosium.", asr_ed, y_ed, sr) if i.get("code") == "ABNORMAL_PAUSE"],
            [],
        )

        def _mk_pre13(words_spec, greedy_by_word=None, metas=None, delims=None):
            greedy_by_word = greedy_by_word or {}
            max_en = max(en for _, _, en, _, _, _ in words_spec) + 0.4
            mono = np.zeros(int(max_en * sr), dtype=np.float32)
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            all_chars = "".join(w.lower() for w, *_ in words_spec) + "".join(greedy_by_word.values())
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(all_chars))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            n_frames = int(np.ceil(max_en / 0.02)) + 2
            lp = torch.full((n_frames, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            spans = {}
            wlist = []
            src_words = []
            for idx, (w, st, en, mp, lp_last, cprobs) in enumerate(words_spec):
                wl = w.lower()
                g = greedy_by_word.get(idx, "")
                if g:
                    f_start = max(0, int(round(st / 0.02)))
                    f_end = max(f_start + len(g), int(round(en / 0.02)))
                    step = max(1, (f_end - f_start) // max(1, len(g)))
                    for k, ch in enumerate(g):
                        fr_i = min(n_frames - 1, f_start + k * step)
                        lp[fr_i, 0] = -10.0
                        lp[fr_i, vocab[ch]] = 0.0
                spans[idx] = ctc_aligner.CtcCharSpan(
                    word_idx=idx, raw_word=w, chars=list(wl), start_sec=st, end_sec=en,
                    mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                    gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                    left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
                )
                wlist.append({"word": w, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"})
                src_words.append(w)
            delims_use = delims or ([""] + [" "] * (len(words_spec) - 1) + [""])
            return mono, " ".join(src_words), {
                "words": wlist,
                "span_by_idx": spans,
                "prepared_metas": metas or [{"is_numeric": False} for _ in words_spec],
                "src_words": src_words,
                "delims": delims_use,
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 2. FP fix: 'Thursday' -> 'day'
        m_th, t_th, p_th = _mk_pre13(
            [("Thursday", 0.10, 0.46, 0.413, 0.953, [0.205, 0.309, 0.001, 0.155, 0.023, 0.933, 0.723, 0.953])],
            greedy_by_word={0: "day"},
        )
        r_th = ctc_aligner.validate_chunk_ctc_only(m_th, sr, t_th, language="en", precomputed=p_th)
        self.assertEqual([i for i in (r_th or {}).get("issues", []) if "thursday" in i.get("words", [])], [])

        # 3. FP fix: 'June 2027' -> 'ju'
        m_jn, t_jn, p_jn = _mk_pre13(
            [
                ("June", 0.10, 0.24, 0.263, 0.054, [1.0, 0.0, 0.0, 0.054]),
                ("twenty", 0.26, 0.56, 0.50, 0.80, [0.50] * 6),
            ],
            greedy_by_word={0: "ju", 1: "twenty"},
            metas=[{"is_numeric": False}, {"is_numeric": True}],
        )
        r_jn = ctc_aligner.validate_chunk_ctc_only(m_jn, sr, t_jn, language="en", precomputed=p_jn)
        self.assertEqual([i for i in (r_jn or {}).get("issues", []) if "june" in i.get("words", [])], [])

        # 4. FP fix: 'Austin' -> 'often'
        m_au, t_au, p_au = _mk_pre13(
            [("Austin", 0.10, 0.36, 0.373, 0.994, [0.002, 0.0, 0.244, 0.996, 0.001, 0.994])],
            greedy_by_word={0: "often"},
        )
        r_au = ctc_aligner.validate_chunk_ctc_only(m_au, sr, t_au, language="en", precomputed=p_au)
        self.assertEqual([i for i in (r_au or {}).get("issues", []) if "austin" in i.get("words", [])], [])

        # 5. FP fix: 'hasn't officially' fast vowel-adjacent contraction
        m_hn, t_hn, p_hn = _mk_pre13(
            [
                ("hasn't", 0.10, 0.38, 0.50, 0.0, [1.0, 1.0, 0.999, 0.0, 0.0, 0.0]),
                ("officially", 0.38, 0.88, 0.95, 0.95, [0.95] * 10),
            ],
            greedy_by_word={0: "hasan", 1: "officially"},
        )
        r_hn = ctc_aligner.validate_chunk_ctc_only(m_hn, sr, t_hn, language="en", precomputed=p_hn)
        self.assertEqual([i for i in (r_hn or {}).get("issues", []) if "hasnt" in i.get("words", [])], [])

        # 6. FP fix: 'maintenance' -> 'maintenancse' (cse/csi/csy orthographic /s/)
        m_mt, t_mt, p_mt = _mk_pre13(
            [("maintenance", 0.10, 0.66, 0.886, 0.796, [0.89] * 11)],
            greedy_by_word={0: "maintenancse"},
        )
        r_mt = ctc_aligner.validate_chunk_ctc_only(m_mt, sr, t_mt, language="en", precomputed=p_mt)
        self.assertEqual([i for i in (r_mt or {}).get("issues", []) if "maintenance" in i.get("words", [])], [])

        # 7. FN recovery: 'vise' -> 'vicese'
        m_vs, t_vs, p_vs = _mk_pre13(
            [("vise", 0.10, 0.44, 0.995, 0.993, [1.0, 1.0, 0.99, 0.99])],
            greedy_by_word={0: "vicese"},
        )
        r_vs = ctc_aligner.validate_chunk_ctc_only(m_vs, sr, t_vs, language="en", precomputed=p_vs)
        self.assertTrue(any("vise" in i.get("words", []) for i in (r_vs or {}).get("issues", [])))

        # 8. FN recovery: 'below' -> 'ilo'
        m_bl, t_bl, p_bl = _mk_pre13(
            [("below", 0.10, 0.34, 0.368, 0.162, [0.0, 0.04, 0.97, 0.66, 0.162])],
            greedy_by_word={0: "ilo"},
        )
        r_bl = ctc_aligner.validate_chunk_ctc_only(m_bl, sr, t_bl, language="en", precomputed=p_bl)
        self.assertTrue(any("below" in i.get("words", []) for i in (r_bl or {}).get("issues", [])))

    def test_round14_fixes_and_fn_recovery(self):
        import torch

        sr = 16000

        def _mk_pre14(words_spec, greedy_by_word=None, ext_frames=None):
            greedy_by_word = greedy_by_word or {}
            ext_frames = ext_frames or []
            max_en = max(en for _, _, en, _, _, _ in words_spec) + 0.4
            mono = np.zeros(int(max_en * sr), dtype=np.float32)
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            all_chars = (
                "".join(w.lower() for w, *_ in words_spec)
                + "".join(greedy_by_word.values())
                + "".join(ch for _, ch in ext_frames)
            )
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(all_chars))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            n_frames = int(np.ceil(max_en / 0.02)) + 2
            lp = torch.full((n_frames, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            spans = {}
            wlist = []
            src_words = []
            for idx, (w, st, en, mp, lp_last, cprobs) in enumerate(words_spec):
                wl = w.lower()
                g = greedy_by_word.get(idx, "")
                if g:
                    f_start = max(0, int(round(st / 0.02)))
                    f_end = max(f_start + len(g), int(round(en / 0.02)))
                    step = max(1, (f_end - f_start) // max(1, len(g)))
                    for k, ch in enumerate(g):
                        fr_i = min(n_frames - 1, f_start + k * step)
                        lp[fr_i, 0] = -10.0
                        lp[fr_i, vocab[ch]] = 0.0
                spans[idx] = ctc_aligner.CtcCharSpan(
                    word_idx=idx, raw_word=w, chars=list(wl), start_sec=st, end_sec=en,
                    mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                    gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                    left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
                )
                wlist.append({"word": w, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"})
                src_words.append(w)
            for t_sec, ch in ext_frames:
                fr_i = min(n_frames - 1, max(0, int(round(t_sec / 0.02))))
                lp[fr_i, 0] = -10.0
                lp[fr_i, vocab[ch]] = 0.0
            delims = [""] + [" "] * (len(words_spec) - 1) + [""]
            return mono, " ".join(src_words), {
                "words": wlist,
                "span_by_idx": spans,
                "prepared_metas": [{"is_numeric": False} for _ in words_spec],
                "src_words": src_words,
                "delims": delims,
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 1. FP fix: 'wholesale' -> 'hosell' (silent 'w' in "whole" + consonant compound)
        m_wh, t_wh, p_wh = _mk_pre14(
            [("wholesale", 0.10, 0.50, 0.415, 0.002, [0.09, 0.93, 1.0, 0.01, 0.0, 0.70, 0.01, 1.0, 0.0])],
            greedy_by_word={0: "hosell"},
        )
        r_wh = ctc_aligner.validate_chunk_ctc_only(m_wh, sr, t_wh, language="en", precomputed=p_wh)
        self.assertEqual([i for i in (r_wh or {}).get("issues", []) if "wholesale" in i.get("words", [])], [])

        # 2. FP fix: 'comments section' (gap=0.061s, mirror s/z+s/z with '-ts' reduction)
        m_cm, t_cm, p_cm = _mk_pre14(
            [
                ("comments", 0.10, 0.46, 0.618, 0.005, [1.0, 1.0, 0.99, 1.0, 0.01, 0.78, 0.0, 0.01]),
                ("section", 0.521, 0.86, 0.994, 0.999, [1.0] * 7),
            ],
            greedy_by_word={0: "common", 1: "section"},
            ext_frames=[(0.52, "s")],
        )
        r_cm = ctc_aligner.validate_chunk_ctc_only(m_cm, sr, t_cm, language="en", precomputed=p_cm)
        self.assertEqual([i for i in (r_cm or {}).get("issues", []) if "comments" in i.get("words", [])], [])

        # 3. FP fix: 'Elon Musk' (/n/+/m/ -> /m/ bilabial nasal assimilation)
        m_el, t_el, p_el = _mk_pre14(
            [
                ("Elon", 0.10, 0.30, 0.416, 0.001, [0.64, 0.99, 0.03, 0.0]),
                ("Musk", 0.32, 0.52, 0.871, 0.799, [1.0, 0.69, 0.99, 0.80]),
            ],
            greedy_by_word={0: "elam", 1: "musk"},
        )
        r_el = ctc_aligner.validate_chunk_ctc_only(m_el, sr, t_el, language="en", precomputed=p_el)
        self.assertEqual([i for i in (r_el or {}).get("issues", []) if "elon" in i.get("words", [])], [])

        # 4. FN recovery: 'Schulman' -> 'sholmanshan' (extra-syllable expansion)
        m_sc, t_sc, p_sc = _mk_pre14(
            [("Schulman", 0.10, 0.68, 0.580, 0.961, [0.22, 0.06, 0.76, 0.15, 0.80, 0.99, 0.51, 0.96])],
            greedy_by_word={0: "sholmanshan"},
        )
        r_sc = ctc_aligner.validate_chunk_ctc_only(m_sc, sr, t_sc, language="en", precomputed=p_sc)
        self.assertTrue(any("schulman" in i.get("words", []) for i in (r_sc or {}).get("issues", [])))

        # 5. FN recovery: 'cupboards' -> 'cobedcards' (dead pair + extra consonants)
        m_cb, t_cb, p_cb = _mk_pre14(
            [("cupboards", 0.10, 0.74, 0.641, 0.998, [1.0, 0.11, 0.0, 0.66, 0.0, 1.0, 1.0, 1.0, 1.0])],
            greedy_by_word={0: "cobedcards"},
        )
        r_cb = ctc_aligner.validate_chunk_ctc_only(m_cb, sr, t_cb, language="en", precomputed=p_cb)
        self.assertTrue(any("cupboards" in i.get("words", []) for i in (r_cb or {}).get("issues", [])))

        # 6. FN recovery: 'paramedics' -> 'perapetics' (long-word medial consonant substitution)
        m_pm, t_pm, p_pm = _mk_pre14(
            [("paramedics", 0.10, 0.70, 0.679, 0.786, [1.0, 0.29, 1.0, 0.88, 0.21, 0.73, 0.02, 0.95, 0.94, 0.79])],
            greedy_by_word={0: "perapetics"},
        )
        r_pm = ctc_aligner.validate_chunk_ctc_only(m_pm, sr, t_pm, language="en", precomputed=p_pm)
        self.assertTrue(any("paramedics" in i.get("words", []) for i in (r_pm or {}).get("issues", [])))

        # 7. FN recovery: 'pilot' -> 'picolate' (extra-syllable expansion)
        m_pl, t_pl, p_pl = _mk_pre14(
            [("pilot", 0.10, 0.56, 0.720, 0.983, [1.0, 0.54, 1.0, 0.08, 0.98])],
            greedy_by_word={0: "picolate"},
        )
        r_pl = ctc_aligner.validate_chunk_ctc_only(m_pl, sr, t_pl, language="en", precomputed=p_pl)
        self.assertTrue(any("pilot" in i.get("words", []) for i in (r_pl or {}).get("issues", [])))

        # 8. FN recovery: 'sourced ferrite' (Rule 3c '-ced' hard drop)
        m_sr, t_sr, p_sr = _mk_pre14(
            [
                ("sourced", 0.10, 0.40, 0.746, 0.002, [1.0, 0.99, 0.35, 1.0, 0.97, 0.92, 0.002]),
                ("ferrite", 0.42, 0.72, 0.532, 0.050, [0.72, 0.68, 0.10, 0.99, 0.69, 0.50, 0.05]),
            ],
            greedy_by_word={0: "sorce", 1: "ferrite"},
        )
        r_sr = ctc_aligner.validate_chunk_ctc_only(m_sr, sr, t_sr, language="en", precomputed=p_sr)
        self.assertTrue(any("sourced" in i.get("words", []) for i in (r_sr or {}).get("issues", [])))

    def test_round15_fixes_and_fn_recovery(self):
        import torch

        sr = 16000

        def _mk_pre15(words_spec, greedy_by_word=None, metas=None, delims=None):
            greedy_by_word = greedy_by_word or {}
            max_en = max(en for _, _, en, _, _, _ in words_spec) + 0.4
            mono = np.zeros(int(max_en * sr), dtype=np.float32)
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            all_chars = "".join(w.lower() for w, *_ in words_spec) + "".join(greedy_by_word.values())
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(all_chars))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            n_frames = int(np.ceil(max_en / 0.02)) + 2
            lp = torch.full((n_frames, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            spans = {}
            wlist = []
            src_words = []
            for idx, (w, st, en, mp, lp_last, cprobs) in enumerate(words_spec):
                wl = w.lower()
                g = greedy_by_word.get(idx, "")
                if g:
                    f_start = max(0, int(round(st / 0.02)))
                    f_end = max(f_start + len(g), int(round(en / 0.02)))
                    step = max(1, (f_end - f_start) // max(1, len(g)))
                    for k, ch in enumerate(g):
                        fr_i = min(n_frames - 1, f_start + k * step)
                        lp[fr_i, 0] = -10.0
                        lp[fr_i, vocab[ch]] = 0.0
                spans[idx] = ctc_aligner.CtcCharSpan(
                    word_idx=idx, raw_word=w, chars=list(wl), start_sec=st, end_sec=en,
                    mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                    gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                    left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
                )
                wlist.append({"word": w, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"})
                src_words.append(w)
            delims_use = delims or ([""] + [" "] * (len(words_spec) - 1) + [""])
            return mono, " ".join(src_words), {
                "words": wlist,
                "span_by_idx": spans,
                "prepared_metas": metas or [{"is_numeric": False} for _ in words_spec],
                "src_words": src_words,
                "delims": delims_use,
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 1. FP fix: 'sedan' intrusive plural with hf=0.00
        m_sd, t_sd, p_sd = _mk_pre15(
            [("sedan", 0.10, 0.54, 0.836, 0.998, [0.97, 0.22, 1.0, 1.0, 1.0])],
            greedy_by_word={0: "sidans"},
        )
        r_sd = ctc_aligner.validate_chunk_ctc_only(m_sd, sr, t_sd, language="en", precomputed=p_sd)
        self.assertEqual([i for i in (r_sd or {}).get("issues", []) if "sedan" in i.get("words", [])], [])

        # 2. FP fix: 'cleanly' -> 'cleansly' (/n/+/l/ epenthesis)
        m_cl, t_cl, p_cl = _mk_pre15(
            [("cleanly", 0.10, 0.56, 0.961, 0.983, [1.0, 1.0, 0.99, 0.81, 0.99, 0.96, 0.98])],
            greedy_by_word={0: "cleansly"},
        )
        r_cl = ctc_aligner.validate_chunk_ctc_only(m_cl, sr, t_cl, language="en", precomputed=p_cl)
        self.assertEqual([i for i in (r_cl or {}).get("issues", []) if "cleanly" in i.get("words", [])], [])

        # 3. FP fix: 'freight' -> 'frak' (silent -ght + unreleased final t)
        m_fr, t_fr, p_fr = _mk_pre15(
            [("freight", 0.10, 0.44, 0.326, 0.002, [1.0, 0.99, 0.06, 0.14, 0.09, 0.0, 0.0])],
            greedy_by_word={0: "frak"},
        )
        r_fr = ctc_aligner.validate_chunk_ctc_only(m_fr, sr, t_fr, language="en", precomputed=p_fr)
        self.assertEqual([i for i in (r_fr or {}).get("issues", []) if "freight" in i.get("words", [])], [])

        # 4. FP fix: 'Nextel 800' -> 'next' (pre-numeric boundary gap=0.04s, next_mp=0.30)
        m_nx, t_nx, p_nx = _mk_pre15(
            [
                ("Nextel", 0.10, 0.38, 0.546, 0.004, [0.97, 0.99, 0.99, 0.33, 0.0, 0.0]),
                ("eight", 0.42, 0.70, 0.30, 0.40, [0.30] * 5),
            ],
            greedy_by_word={0: "next", 1: "eight"},
            metas=[{"is_numeric": False}, {"is_numeric": True}],
        )
        r_nx = ctc_aligner.validate_chunk_ctc_only(m_nx, sr, t_nx, language="en", precomputed=p_nx)
        self.assertEqual([i for i in (r_nx or {}).get("issues", []) if "nextel" in i.get("words", [])], [])

        # 5. FP fix: 'Watt E' -> 'wa' (4-char '-tt' before single-letter acronym token)
        m_wt, t_wt, p_wt = _mk_pre15(
            [
                ("Watt", 0.10, 0.33, 0.374, 0.042, [0.80, 0.61, 0.04, 0.04]),
                ("E", 0.43, 0.58, 0.95, 0.95, [0.95]),
            ],
            greedy_by_word={0: "wa", 1: "e"},
        )
        r_wt = ctc_aligner.validate_chunk_ctc_only(m_wt, sr, t_wt, language="en", precomputed=p_wt)
        self.assertEqual([i for i in (r_wt or {}).get("issues", []) if "watt" in i.get("words", [])], [])

        # 6. FP fix: 'Instead signed' -> 'tine' (silent-g '-gned' after t/d-final word)
        m_sg, t_sg, p_sg = _mk_pre15(
            [
                ("Instead", 0.10, 0.42, 0.95, 0.95, [0.95] * 7),
                ("signed", 0.66, 0.96, 0.452, 0.043, [0.02, 0.90, 0.04, 0.90, 0.80, 0.04]),
            ],
            greedy_by_word={0: "instead", 1: "tine"},
        )
        r_sg = ctc_aligner.validate_chunk_ctc_only(m_sg, sr, t_sg, language="en", precomputed=p_sg)
        self.assertEqual([i for i in (r_sg or {}).get("issues", []) if "signed" in i.get("words", [])], [])

        # 7. FN recovery: 'summer miles' -> 'mot' (severe garble on non-directly-adjacent unit)
        m_ml, t_ml, p_ml = _mk_pre15(
            [
                ("thousand", 0.10, 0.40, 0.80, 0.80, [0.80] * 8),
                ("summer", 0.44, 0.72, 0.90, 0.90, [0.90] * 6),
                ("miles", 0.76, 1.04, 0.201, 0.001, [1.0, 0.0, 0.0, 0.0, 0.0]),
            ],
            greedy_by_word={0: "thousand", 1: "summer", 2: "mot"},
            metas=[{"is_numeric": True}, {"is_numeric": False}, {"is_numeric": False}],
        )
        r_ml = ctc_aligner.validate_chunk_ctc_only(m_ml, sr, t_ml, language="en", precomputed=p_ml)
        self.assertTrue(any("miles" in i.get("words", []) for i in (r_ml or {}).get("issues", [])))

        # 8. FN recovery: 'eighteen' -> 'eight' ('-teen' tail collapse)
        m_et, t_et, p_et = _mk_pre15(
            [("eighteen", 0.10, 0.46, 0.395, 0.0, [0.45, 0.74, 0.61, 0.77, 0.57, 0.0, 0.02, 0.0])],
            greedy_by_word={0: "eight"},
            metas=[{"is_numeric": True}],
        )
        r_et = ctc_aligner.validate_chunk_ctc_only(m_et, sr, t_et, language="en", precomputed=p_et)
        self.assertTrue(any("eighteen" in i.get("words", []) for i in (r_et or {}).get("issues", [])))

        # 9. FN recovery: 'subcontractors' -> 'subcrocters' (mid4 collapse)
        m_sb, t_sb, p_sb = _mk_pre15(
            [("subcontractors", 0.10, 0.86, 0.586, 0.983, [1.0, 1.0, 1.0, 0.88, 0.07, 0.01, 0.0, 0.0, 0.24, 0.92, 0.97, 0.15, 0.99, 0.98])],
            greedy_by_word={0: "subcrocters"},
        )
        r_sb = ctc_aligner.validate_chunk_ctc_only(m_sb, sr, t_sb, language="en", precomputed=p_sb)
        self.assertTrue(any("subcontractors" in i.get("words", []) for i in (r_sb or {}).get("issues", [])))

        # 10. FN recovery: 'geofenced' -> 'jeopence' (ced medial+tail drop)
        m_gf, t_gf, p_gf = _mk_pre15(
            [("geofenced", 0.10, 0.62, 0.682, 0.002, [0.50, 0.80, 1.0, 0.34, 1.0, 1.0, 0.50, 0.84, 0.0])],
            greedy_by_word={0: "jeopence"},
        )
        r_gf = ctc_aligner.validate_chunk_ctc_only(m_gf, sr, t_gf, language="en", precomputed=p_gf)
        self.assertTrue(any("geofenced" in i.get("words", []) for i in (r_gf or {}).get("issues", [])))

    def test_round16_fixes_and_fn_recovery(self):
        import torch

        sr = 16000

        def _mk_pre16(words_spec, greedy_by_word=None, delims=None, wav_amp=0.0):
            greedy_by_word = greedy_by_word or {}
            max_en = max(en for _, _, en, _, _, _ in words_spec) + 0.4
            mono = np.full(int(max_en * sr), wav_amp, dtype=np.float32) if wav_amp else np.zeros(int(max_en * sr), dtype=np.float32)
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            all_chars = "".join(w.lower() for w, *_ in words_spec) + "".join(greedy_by_word.values())
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(all_chars))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            n_frames = int(np.ceil(max_en / 0.02)) + 2
            lp = torch.full((n_frames, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            spans = {}
            wlist = []
            src_words = []
            for idx, (w, st, en, mp, lp_last, cprobs) in enumerate(words_spec):
                wl = w.lower()
                g = greedy_by_word.get(idx, "")
                if g:
                    f_start = max(0, int(round(st / 0.02)))
                    f_end = max(f_start + len(g), int(round(en / 0.02)))
                    step = max(1, (f_end - f_start) // max(1, len(g)))
                    for k, ch in enumerate(g):
                        fr_i = min(n_frames - 1, f_start + k * step)
                        lp[fr_i, 0] = -10.0
                        lp[fr_i, vocab[ch]] = 0.0
                spans[idx] = ctc_aligner.CtcCharSpan(
                    word_idx=idx, raw_word=w, chars=list(wl), start_sec=st, end_sec=en,
                    mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                    gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                    left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
                )
                wlist.append({"word": w, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"})
                src_words.append(w)
            delims_use = delims or ([""] + [" "] * (len(words_spec) - 1) + [""])
            return mono, " ".join(src_words), {
                "words": wlist,
                "span_by_idx": spans,
                "prepared_metas": [{"is_numeric": False} for _ in words_spec],
                "src_words": src_words,
                "delims": delims_use,
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 1. FP fix: 'Starlink name.' utterance-final 4-char nasal fade
        m_nm, t_nm, p_nm = _mk_pre16(
            [("name", 0.10, 0.24, 0.259, 0.002, [0.997, 0.035, 0.0, 0.002])],
            greedy_by_word={0: "ne"},
            wav_amp=0.05,
        )
        r_nm = ctc_aligner.validate_chunk_ctc_only(m_nm, sr, t_nm, language="en", precomputed=p_nm)
        self.assertEqual([i for i in (r_nm or {}).get("issues", []) if "name" in i.get("words", [])], [])

        # 2. FP fix: 'Qualcomm' -> 'callcom' ('q' in cognate onset group + 'qu' digraph)
        m_qc, t_qc, p_qc = _mk_pre16(
            [("Qualcomm", 0.10, 0.60, 0.524, 0.983, [0.001, 0.0, 0.962, 0.989, 0.508, 0.744, 0.004, 0.983])],
            greedy_by_word={0: "callcom"},
        )
        r_qc = ctc_aligner.validate_chunk_ctc_only(m_qc, sr, t_qc, language="en", precomputed=p_qc)
        self.assertEqual([i for i in (r_qc or {}).get("issues", []) if "qualcomm" in i.get("words", [])], [])

        # 3. FP fix: 'streaming' -> 'sestreaming' ('s'-initial aspirated onset)
        m_st, t_st, p_st = _mk_pre16(
            [("streaming", 0.10, 0.54, 0.978, 0.954, [0.89, 0.99, 0.99, 1.0, 1.0, 1.0, 1.0, 1.0, 0.954])],
            greedy_by_word={0: "sestreaming"},
        )
        r_st = ctc_aligner.validate_chunk_ctc_only(m_st, sr, t_st, language="en", precomputed=p_st)
        self.assertEqual([i for i in (r_st or {}).get("issues", []) if "streaming" in i.get("words", [])], [])

        # 4. FP fix: 'Does spinning' -> 'tos' (d->t devoicing + s/z geminate)
        m_ds, t_ds, p_ds = _mk_pre16(
            [
                ("Does", 0.10, 0.22, 0.250, 0.0, [0.0, 1.0, 0.0, 0.0]),
                ("spinning", 0.28, 0.68, 0.95, 0.95, [0.95] * 8),
            ],
            greedy_by_word={0: "tos", 1: "spinning"},
        )
        r_ds = ctc_aligner.validate_chunk_ctc_only(m_ds, sr, t_ds, language="en", precomputed=p_ds)
        self.assertEqual([i for i in (r_ds or {}).get("issues", []) if "does" in i.get("words", [])], [])

        # 5. FP fix: "hasn't officially" with cp[0]=0.89
        m_hn, t_hn, p_hn = _mk_pre16(
            [
                ("hasn't", 0.10, 0.40, 0.540, 0.0, [0.89, 1.0, 1.0, 0.0, 0.0, 0.0]),
                ("officially", 0.40, 0.90, 0.95, 0.95, [0.95] * 10),
            ],
            greedy_by_word={0: "hasan", 1: "officially"},
        )
        r_hn = ctc_aligner.validate_chunk_ctc_only(m_hn, sr, t_hn, language="en", precomputed=p_hn)
        self.assertEqual([i for i in (r_hn or {}).get("issues", []) if "hasnt" in i.get("words", [])], [])

        # 6. FN recovery: 'airwaves' -> 'airsaves' (single dead medial consonant sub)
        m_aw, t_aw, p_aw = _mk_pre16(
            [("airwaves", 0.10, 0.54, 0.796, 0.985, [0.84, 0.70, 0.98, 0.01, 0.97, 0.97, 0.91, 0.99])],
            greedy_by_word={0: "airsaves"},
        )
        r_aw = ctc_aligner.validate_chunk_ctc_only(m_aw, sr, t_aw, language="en", precomputed=p_aw)
        self.assertTrue(any("airwaves" in i.get("words", []) for i in (r_aw or {}).get("issues", [])))

        # 7. FN recovery: 'porch' -> 'port' ('ch' -> 't' coda drop)
        m_pr, t_pr, p_pr = _mk_pre16(
            [("porch", 0.10, 0.42, 0.600, 0.001, [1.0, 1.0, 1.0, 0.0, 0.0])],
            greedy_by_word={0: "port"},
        )
        r_pr = ctc_aligner.validate_chunk_ctc_only(m_pr, sr, t_pr, language="en", precomputed=p_pr)
        self.assertTrue(any("porch" in i.get("words", []) for i in (r_pr or {}).get("issues", [])))

        # 8. FN recovery: 'generation' -> 'generization' (high-prob medial insert2)
        m_gn, t_gn, p_gn = _mk_pre16(
            [("generation", 0.10, 0.68, 0.987, 0.998, [0.99] * 10)],
            greedy_by_word={0: "generization"},
        )
        r_gn = ctc_aligner.validate_chunk_ctc_only(m_gn, sr, t_gn, language="en", precomputed=p_gn)
        self.assertTrue(any("generation" in i.get("words", []) for i in (r_gn or {}).get("issues", [])))

        # 9. FN recovery: 'before' -> 'forw' (head2 sub collapse on 6-char word)
        m_bf, t_bf, p_bf = _mk_pre16(
            [("before", 0.10, 0.42, 0.495, 0.004, [0.0, 0.0, 1.0, 0.99, 0.98, 0.0])],
            greedy_by_word={0: "forw"},
        )
        r_bf = ctc_aligner.validate_chunk_ctc_only(m_bf, sr, t_bf, language="en", precomputed=p_bf)
        self.assertTrue(any("before" in i.get("words", []) for i in (r_bf or {}).get("issues", [])))

    def test_round17_fixes_and_fn_recovery(self):
        import torch

        sr = 16000

        def _mk_pre17(words_spec, greedy_by_word=None, metas=None, ext_frames=None, delims=None):
            greedy_by_word = greedy_by_word or {}
            ext_frames = ext_frames or []
            max_en = max(en for _, _, en, _, _, _ in words_spec) + 0.5
            mono = np.zeros(int(max_en * sr), dtype=np.float32)
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            all_chars = (
                "".join(w.lower() for w, *_ in words_spec)
                + "".join(greedy_by_word.values())
                + "".join(ch for _, ch in ext_frames)
            )
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(all_chars))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            n_frames = int(np.ceil(max_en / 0.02)) + 2
            lp = torch.full((n_frames, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            spans = {}
            wlist = []
            src_words = []
            for idx, (w, st, en, mp, lp_last, cprobs) in enumerate(words_spec):
                wl = w.lower()
                g = greedy_by_word.get(idx, "")
                if g:
                    f_start = max(0, int(round(st / 0.02)))
                    f_end = max(f_start + len(g), int(round(en / 0.02)))
                    step = max(1, (f_end - f_start) // max(1, len(g)))
                    for k, ch in enumerate(g):
                        fr_i = min(n_frames - 1, f_start + k * step)
                        lp[fr_i, 0] = -10.0
                        lp[fr_i, vocab[ch]] = 0.0
                spans[idx] = ctc_aligner.CtcCharSpan(
                    word_idx=idx, raw_word=w, chars=list(wl), start_sec=st, end_sec=en,
                    mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                    gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                    left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
                )
                wlist.append({"word": w, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"})
                src_words.append(w)
            for t_sec, ch in ext_frames:
                fr_i = min(n_frames - 1, max(0, int(round(t_sec / 0.02))))
                lp[fr_i, 0] = -10.0
                lp[fr_i, vocab[ch]] = 0.0
            delims_use = delims or ([""] + [" "] * (len(words_spec) - 1) + [""])
            return mono, " ".join(src_words), {
                "words": wlist,
                "span_by_idx": spans,
                "prepared_metas": metas or [{"is_numeric": False} for _ in words_spec],
                "src_words": src_words,
                "delims": delims_use,
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 1. FP fix: 'nationwide' -> 'nationalwide' ('al' insertion ignored)
        m_nw, t_nw, p_nw = _mk_pre17(
            [("nationwide", 0.10, 0.66, 0.961, 0.967, [0.96] * 10)],
            greedy_by_word={0: "nationalwide"},
        )
        r_nw = ctc_aligner.validate_chunk_ctc_only(m_nw, sr, t_nw, language="en", precomputed=p_nw)
        self.assertEqual([i for i in (r_nw or {}).get("issues", []) if "nationwide" in i.get("words", [])], [])

        # 2. FP fix: 'comments section' with direct 'commons'
        m_cm, t_cm, p_cm = _mk_pre17(
            [
                ("comments", 0.10, 0.50, 0.615, 0.001, [1.0, 1.0, 0.77, 1.0, 0.0, 1.0, 0.0, 0.0]),
                ("section", 0.54, 0.90, 0.99, 0.99, [0.99] * 7),
            ],
            greedy_by_word={0: "commons", 1: "section"},
        )
        r_cm = ctc_aligner.validate_chunk_ctc_only(m_cm, sr, t_cm, language="en", precomputed=p_cm)
        self.assertEqual([i for i in (r_cm or {}).get("issues", []) if "comments" in i.get("words", [])], [])

        # 3. FP fix: 'app based Cybercab' -> 'a'
        m_bs, t_bs, p_bs = _mk_pre17(
            [
                ("app", 0.10, 0.28, 0.672, 0.80, [0.60, 0.70, 0.80]),
                ("based", 0.28, 0.46, 0.173, 0.0, [0.01, 0.84, 0.01, 0.0, 0.0]),
                ("Cybercab", 0.50, 0.94, 0.95, 0.95, [0.95] * 8),
            ],
            greedy_by_word={0: "app", 1: "a", 2: "cybercab"},
        )
        r_bs = ctc_aligner.validate_chunk_ctc_only(m_bs, sr, t_bs, language="en", precomputed=p_bs)
        self.assertEqual([i for i in (r_bs or {}).get("issues", []) if "based" in i.get("words", [])], [])

        # 4. FP fix: German '-cht' proper name 'Herrenknecht'
        m_hk, t_hk, p_hk = _mk_pre17(
            [("Herrenknecht", 0.10, 0.74, 0.601, 0.0, [1.0, 0.95, 0.31, 1.0, 0.0, 0.99, 0.1, 0.77, 1.0, 0.93, 0.0, 0.0])],
            greedy_by_word={0: "hearingtneck"},
        )
        r_hk = ctc_aligner.validate_chunk_ctc_only(m_hk, sr, t_hk, language="en", precomputed=p_hk)
        self.assertEqual([i for i in (r_hk or {}).get("issues", []) if "herrenknecht" in i.get("words", [])], [])

        # 5. FP fix: 'roughly' -> 'rugghfully' ('gh' digraph exempt from extra_syl_expand_garble)
        m_rg, t_rg, p_rg = _mk_pre17(
            [("roughly", 0.10, 0.54, 0.580, 0.982, [0.99, 0.14, 0.60, 0.81, 0.25, 0.95, 0.98])],
            greedy_by_word={0: "rugghfully"},
        )
        r_rg = ctc_aligner.validate_chunk_ctc_only(m_rg, sr, t_rg, language="en", precomputed=p_rg)
        self.assertEqual([i for i in (r_rg or {}).get("issues", []) if "roughly" in i.get("words", [])], [])

        # 6. FN recovery: utterance-final 'climbing' -> 'clime'
        m_cl, t_cl, p_cl = _mk_pre17(
            [("climbing", 0.10, 0.50, 0.506, 0.014, [0.99, 1.0, 0.99, 0.99, 0.01, 0.02, 0.02, 0.01])],
            greedy_by_word={0: "clime"},
            delims=["", "."],
        )
        r_cl = ctc_aligner.validate_chunk_ctc_only(m_cl, sr, t_cl, language="en", precomputed=p_cl)
        self.assertTrue(any("climbing" in i.get("words", []) for i in (r_cl or {}).get("issues", [])))

        # 7. FN recovery: 'bottle' -> 'batto' (dropped '-le' coda)
        m_bt, t_bt, p_bt = _mk_pre17(
            [("bottle", 0.10, 0.42, 0.559, 0.004, [1.0, 0.42, 0.94, 0.99, 0.0, 0.0])],
            greedy_by_word={0: "batto"},
        )
        r_bt = ctc_aligner.validate_chunk_ctc_only(m_bt, sr, t_bt, language="en", precomputed=p_bt)
        self.assertTrue(any("bottle" in i.get("words", []) for i in (r_bt or {}).get("issues", [])))

    def test_round18_fixes_and_fn_recovery(self):
        import torch

        sr = 16000

        def _mk_pre18(words_spec, greedy_by_word=None, metas=None, ext_frames=None, delims=None):
            greedy_by_word = greedy_by_word or {}
            ext_frames = ext_frames or []
            max_en = max(en for _, _, en, _, _, _ in words_spec) + 0.5
            mono = np.zeros(int(max_en * sr), dtype=np.float32)
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            all_chars = (
                "".join(w.lower() for w, *_ in words_spec)
                + "".join(greedy_by_word.values())
                + "".join(ch for _, ch, _ in ext_frames)
            )
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(all_chars))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            n_frames = int(np.ceil(max_en / 0.02)) + 2
            lp = torch.full((n_frames, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            spans = {}
            wlist = []
            src_words = []
            for idx, (w, st, en, mp, lp_last, cprobs) in enumerate(words_spec):
                wl = w.lower()
                g = greedy_by_word.get(idx, "")
                if g:
                    f_start = max(0, int(round(st / 0.02)))
                    f_end = max(f_start + len(g), int(round(en / 0.02)))
                    step = max(1, (f_end - f_start) // max(1, len(g)))
                    for k, ch in enumerate(g):
                        fr_i = min(n_frames - 1, f_start + k * step)
                        lp[fr_i, 0] = -10.0
                        lp[fr_i, vocab[ch]] = 0.0
                spans[idx] = ctc_aligner.CtcCharSpan(
                    word_idx=idx, raw_word=w, chars=list(wl), start_sec=st, end_sec=en,
                    mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                    gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                    left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
                )
                wlist.append({"word": w, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"})
                src_words.append(w)
            for t_sec, ch, prob in ext_frames:
                fr_i = min(n_frames - 1, max(0, int(round(t_sec / 0.02))))
                lp[fr_i, vocab[ch]] = float(np.log(max(1e-6, prob)))
                lp[fr_i, 0] = float(np.log(max(1e-6, 1.0 - prob)))
            delims_use = delims or ([""] + [" "] * (len(words_spec) - 1) + [""])
            return mono, " ".join(src_words), {
                "words": wlist,
                "span_by_idx": spans,
                "prepared_metas": metas or [{"is_numeric": False} for _ in words_spec],
                "src_words": src_words,
                "delims": delims_use,
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 1. FP fix: 'coupe pulls' geminate final stop before same onset
        m_cp, t_cp, p_cp = _mk_pre18(
            [
                ("coupe", 0.20, 0.44, 0.455, 0.253, [0.999, 0.999, 0.0, 0.022, 0.253]),
                ("pulls", 0.46, 0.74, 0.986, 0.99, [0.99] * 5),
            ],
            greedy_by_word={0: "cook", 1: "pulls"},
        )
        r_cp = ctc_aligner.validate_chunk_ctc_only(m_cp, sr, t_cp, language="en", precomputed=p_cp)
        self.assertEqual([i for i in (r_cp or {}).get("issues", []) if "coupe" in i.get("words", [])], [])

        # 2. FP fix: 'bake by' stop-to-stop coarticulation burst in Rule 3d (max_dt=0.96 < 0.98)
        m_bk, t_bk, p_bk = _mk_pre18(
            [
                ("bake", 0.10, 0.32, 0.986, 0.976, [1.0, 0.98, 1.0, 0.98]),
                ("by", 0.38, 0.50, 0.999, 0.999, [0.999, 0.999]),
            ],
            greedy_by_word={0: "baked", 1: "by"},
            ext_frames=[(0.30, "d", 0.96)],
        )
        # Inject alternating high-frequency burst so ed_zcr >= 0.08
        s0, s1 = int(0.30 * sr), int(0.36 * sr)
        m_bk[s0:s1] = 0.08 * np.where(np.arange(s1 - s0) % 2 == 0, 1.0, -1.0)
        p_bk["env"] = ctc_aligner._compute_wave_envelope_10ms(m_bk, sr)
        r_bk = ctc_aligner.validate_chunk_ctc_only(m_bk, sr, t_bk, language="en", precomputed=p_bk)
        self.assertEqual([i for i in (r_bk or {}).get("issues", []) if "bake" in i.get("words", [])], [])

        # 3. FN recovery: 'Fi' -> 'fese' (short 2-char extra syllable before pause)
        m_fi, t_fi, p_fi = _mk_pre18(
            [
                ("Fi", 0.10, 0.32, 0.502, 0.009, [0.994, 0.009]),
                ("and", 0.48, 0.62, 0.993, 0.99, [0.99] * 3),
            ],
            greedy_by_word={0: "fese", 1: "and"},
        )
        r_fi = ctc_aligner.validate_chunk_ctc_only(m_fi, sr, t_fi, language="en", precomputed=p_fi)
        self.assertTrue(any("fi" in i.get("words", []) for i in (r_fi or {}).get("issues", [])))

        # 4. FN recovery: 'rejecting' -> 'projecting' (intrusive onset consonant after silence)
        m_rj, t_rj, p_rj = _mk_pre18(
            [("rejecting", 0.50, 0.96, 0.891, 0.957, [0.998, 0.0, 1.0, 1.0, 1.0, 1.0, 0.999, 0.999, 0.957])],
            greedy_by_word={0: "rojecting"},
            ext_frames=[(0.42, "p", 0.99)],
        )
        r_rj = ctc_aligner.validate_chunk_ctc_only(m_rj, sr, t_rj, language="en", precomputed=p_rj)
        self.assertTrue(any("rejecting" in i.get("words", []) for i in (r_rj or {}).get("issues", [])))

        # 5. FN recovery: 'averaged' -> 'avrage' (Rule 3c schwa syncope)
        m_av, t_av, p_av = _mk_pre18(
            [
                ("averaged", 0.10, 0.44, 0.779, 0.025, [0.97, 0.99, 0.46, 0.99, 0.81, 1.0, 0.99, 0.025]),
                ("one", 0.56, 0.72, 0.99, 0.99, [0.99] * 3),
            ],
            greedy_by_word={0: "avrage", 1: "one"},
        )
        r_av = ctc_aligner.validate_chunk_ctc_only(m_av, sr, t_av, language="en", precomputed=p_av)
        self.assertTrue(any("averaged" in i.get("words", []) for i in (r_av or {}).get("issues", [])))

    def test_round19_fixes(self):
        import torch

        sr = 16000

        def _mk_pre19(words_spec, greedy_by_word=None, amp_range=None):
            greedy_by_word = greedy_by_word or {}
            max_en = max(en for _, _, en, _, _, _ in words_spec) + 0.5
            mono = np.zeros(int(max_en * sr), dtype=np.float32)
            if amp_range is not None:
                a0, a1, amp = amp_range
                mono[int(a0 * sr) : int(a1 * sr)] = amp
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            all_chars = "".join(w.lower() for w, *_ in words_spec) + "".join(greedy_by_word.values())
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(all_chars))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            n_frames = int(np.ceil(max_en / 0.02)) + 2
            lp = torch.full((n_frames, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            spans = {}
            wlist = []
            src_words = []
            for idx, (w, st, en, mp, lp_last, cprobs) in enumerate(words_spec):
                wl = w.lower()
                g = greedy_by_word.get(idx, "")
                if g:
                    f_start = max(0, int(round(st / 0.02)))
                    f_end = max(f_start + len(g), int(round(en / 0.02)))
                    step = max(1, (f_end - f_start) // max(1, len(g)))
                    for k, ch in enumerate(g):
                        fr_i = min(n_frames - 1, f_start + k * step)
                        lp[fr_i, 0] = -10.0
                        lp[fr_i, vocab[ch]] = 0.0
                spans[idx] = ctc_aligner.CtcCharSpan(
                    word_idx=idx, raw_word=w, chars=list(wl), start_sec=st, end_sec=en,
                    mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                    gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                    left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
                )
                wlist.append({"word": w, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"})
                src_words.append(w)
            return mono, " ".join(src_words), {
                "words": wlist,
                "span_by_idx": spans,
                "prepared_metas": [{"is_numeric": False} for _ in words_spec],
                "src_words": src_words,
                "delims": [""] + [" "] * (len(words_spec) - 1) + [""],
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 1. FP fix: 'highlighted' -> 'highlited' (silent 'gh' digraph in _hp_dead_pair_drop)
        m_hl, t_hl, p_hl = _mk_pre19(
            [("highlighted", 0.10, 0.54, 0.802, 0.998, [0.99, 0.99, 0.99, 0.84, 0.99, 0.99, 0.01, 0.002, 0.99, 0.99, 0.99])],
            greedy_by_word={0: "highlited"},
        )
        r_hl = ctc_aligner.validate_chunk_ctc_only(m_hl, sr, t_hl, language="en", precomputed=p_hl)
        self.assertEqual([i for i in (r_hl or {}).get("issues", []) if "highlighted" in i.get("words", [])], [])

        # 2. FP fix: 'egg' -> 'ic' (utterance-final short word phonetic match under severe_deleted)
        m_eg, t_eg, p_eg = _mk_pre19(
            [("nest", 0.10, 0.30, 0.99, 0.99, [0.99] * 4), ("egg", 0.34, 0.48, 0.001, 0.0, [0.001, 0.0, 0.0])],
            greedy_by_word={0: "nest", 1: "ic"},
            amp_range=(0.34, 0.48, 0.25),
        )
        r_eg = ctc_aligner.validate_chunk_ctc_only(m_eg, sr, t_eg, language="en", precomputed=p_eg)
        self.assertEqual([i for i in (r_eg or {}).get("issues", []) if "egg" in i.get("words", [])], [])

        # 3. FP fix: 'kilowatt hour' -> 'a' (silent-'h' unit word after power prefix)
        m_hr, t_hr, p_hr = _mk_pre19(
            [("kilowatt", 0.10, 0.46, 0.98, 0.98, [0.98] * 8), ("hour", 0.46, 0.56, 0.022, 0.0, [0.002, 0.083, 0.001, 0.0])],
            greedy_by_word={0: "kilowatt", 1: "a"},
            amp_range=(0.46, 0.56, 0.35),
        )
        r_hr = ctc_aligner.validate_chunk_ctc_only(m_hr, sr, t_hr, language="en", precomputed=p_hr)
        self.assertEqual([i for i in (r_hr or {}).get("issues", []) if "hour" in i.get("words", [])], [])

        # 4. FP fix: utterance-final 'inflation' -> 'inflatia' ('-tion' soft nasal fade)
        m_in, t_in, p_in = _mk_pre19(
            [("inflation", 0.10, 0.62, 0.728, 0.001, [0.98, 0.99, 0.99, 0.99, 0.99, 0.72, 0.85, 0.015, 0.001])],
            greedy_by_word={0: "inflatia"},
        )
        r_in = ctc_aligner.validate_chunk_ctc_only(m_in, sr, t_in, language="en", precomputed=p_in)
        self.assertEqual([i for i in (r_in or {}).get("issues", []) if "inflation" in i.get("words", [])], [])

        # 5. FP fix: 'not built' -> 'dult' (voiced stop onset confusion after alveolar t/d)
        m_bl, t_bl, p_bl = _mk_pre19(
            [("not", 0.10, 0.24, 0.99, 0.99, [0.99] * 3), ("built", 0.36, 0.58, 0.669, 0.995, [0.005, 0.93, 0.42, 0.999, 0.995])],
            greedy_by_word={0: "not", 1: "dult"},
        )
        r_bl = ctc_aligner.validate_chunk_ctc_only(m_bl, sr, t_bl, language="en", precomputed=p_bl)
        self.assertEqual([i for i in (r_bl or {}).get("issues", []) if "built" in i.get("words", [])], [])

        # 6. FP fix: 'Reuters showed' -> 'royder' (foreign 'eu' digraph + flap + trailing sibilant)
        m_rt, t_rt, p_rt = _mk_pre19(
            [
                ("Reuters", 0.10, 0.46, 0.487, 0.392, [0.999, 0.004, 0.012, 0.078, 0.931, 0.996, 0.392]),
                ("showed", 0.50, 0.80, 0.99, 0.99, [0.99] * 6),
            ],
            greedy_by_word={0: "royder", 1: "showed"},
        )
        r_rt = ctc_aligner.validate_chunk_ctc_only(m_rt, sr, t_rt, language="en", precomputed=p_rt)
        self.assertEqual([i for i in (r_rt or {}).get("issues", []) if "reuters" in i.get("words", [])], [])

    def test_round20_fixes(self):
        import torch

        sr = 16000

        def _mk_pre20(words_spec, greedy_by_word=None, ext_frames=None, burst_range=None):
            greedy_by_word = greedy_by_word or {}
            ext_frames = ext_frames or []
            max_en = max(en for _, _, en, _, _, _ in words_spec) + 0.6
            mono = np.zeros(int(max_en * sr), dtype=np.float32)
            if burst_range is not None:
                b0, b1, amp = burst_range
                s0, s1 = int(b0 * sr), int(b1 * sr)
                mono[s0:s1] = amp * np.where(np.arange(s1 - s0) % 2 == 0, 1.0, -1.0)
            env = ctc_aligner._compute_wave_envelope_10ms(mono, sr)
            all_chars = (
                "".join(w.lower() for w, *_ in words_spec)
                + "".join(greedy_by_word.values())
                + "".join(ch for _, ch, _ in ext_frames)
            )
            vocab = {ch: idx + 1 for idx, ch in enumerate(dict.fromkeys(all_chars))}
            id_to_char = {0: "<blank>", **{v: k for k, v in vocab.items()}}
            n_frames = int(np.ceil(max_en / 0.02)) + 2
            lp = torch.full((n_frames, len(vocab) + 1), -10.0)
            lp[:, 0] = 0.0
            spans = {}
            wlist = []
            src_words = []
            for idx, (w, st, en, mp, lp_last, cprobs) in enumerate(words_spec):
                wl = w.lower()
                g = greedy_by_word.get(idx, "")
                if g:
                    f_start = max(0, int(round(st / 0.02)))
                    f_end = max(f_start + len(g), int(round(en / 0.02)))
                    step = max(1, (f_end - f_start) // max(1, len(g)))
                    for k, ch in enumerate(g):
                        fr_i = min(n_frames - 1, f_start + k * step)
                        lp[fr_i, 0] = -10.0
                        lp[fr_i, vocab[ch]] = 0.0
                spans[idx] = ctc_aligner.CtcCharSpan(
                    word_idx=idx, raw_word=w, chars=list(wl), start_sec=st, end_sec=en,
                    mean_prob=mp, last_char_prob=lp_last, max_gap_sec=0.0, gap_start_sec=0.0, gap_end_sec=0.0,
                    gap_left_chars="", gap_right_chars="", right_tail_start_sec=st, right_tail_end_sec=en,
                    left_body_end_sec=en, hyphen_gap_bounds=None, char_probs=tuple(cprobs),
                )
                wlist.append({"word": w, "startSec": st, "endSec": en, "probability": mp, "tokenSource": "ctc_aligner"})
                src_words.append(w)
            for t_sec, ch, prob in ext_frames:
                fr_i = min(n_frames - 1, max(0, int(round(t_sec / 0.02))))
                lp[fr_i, vocab[ch]] = float(np.log(max(1e-6, prob)))
                lp[fr_i, 0] = float(np.log(max(1e-6, 1.0 - prob)))
            return mono, " ".join(src_words), {
                "words": wlist,
                "span_by_idx": spans,
                "prepared_metas": [{"is_numeric": False} for _ in words_spec],
                "src_words": src_words,
                "delims": [""] + [" "] * (len(words_spec) - 1) + [""],
                "split_body_end_by_src": {},
                "log_probs": lp,
                "frame_sec": 0.02,
                "vocab": vocab,
                "id_to_char": id_to_char,
                "blank_id": 0,
                "env": env,
            }

        # 1. FP fix: 'oxide' -> 'oxside' ('xs' equivalent to 'x' in _hp_intrusive_medial_s)
        m_ox, t_ox, p_ox = _mk_pre20(
            [("oxide", 0.10, 0.56, 0.994, 0.999, [0.99] * 5)],
            greedy_by_word={0: "oxside"},
        )
        r_ox = ctc_aligner.validate_chunk_ctc_only(m_ox, sr, t_ox, language="en", precomputed=p_ox)
        self.assertEqual([i for i in (r_ox or {}).get("issues", []) if "oxide" in i.get("words", [])], [])

        # 2. FP fix: 'connector' before 'snaps' (< 0.34s gap, max_sz=0.79 < 0.85)
        m_cn, t_cn, p_cn = _mk_pre20(
            [
                ("connector", 0.10, 0.50, 0.997, 0.998, [0.99] * 9),
                ("snaps", 0.80, 1.12, 0.99, 0.99, [0.99] * 5),
            ],
            greedy_by_word={0: "connector", 1: "snaps"},
            ext_frames=[(0.56, "s", 0.79)],
            burst_range=(0.50, 0.60, 0.08),
        )
        r_cn = ctc_aligner.validate_chunk_ctc_only(m_cn, sr, t_cn, language="en", precomputed=p_cn)
        self.assertEqual([i for i in (r_cn or {}).get("issues", []) if "connector" in i.get("words", [])], [])

        # 3. FP fix: 'bake by' voiceless stop-final stem with max_dt=0.986 before stop onset
        m_bk, t_bk, p_bk = _mk_pre20(
            [
                ("bake", 0.10, 0.32, 0.987, 0.999, [1.0, 0.98, 1.0, 0.999]),
                ("by", 0.38, 0.50, 0.999, 0.999, [0.999, 0.999]),
            ],
            greedy_by_word={0: "baked", 1: "by"},
            ext_frames=[(0.30, "d", 0.986)],
            burst_range=(0.30, 0.36, 0.08),
        )
        r_bk = ctc_aligner.validate_chunk_ctc_only(m_bk, sr, t_bk, language="en", precomputed=p_bk)
        self.assertEqual([i for i in (r_bk or {}).get("issues", []) if "bake" in i.get("words", [])], [])

        # 4. FP fix: 'wrists' -> 'ris' (silent-'wr' + '-sts')
        m_wr, t_wr, p_wr = _mk_pre20(
            [
                ("wrists", 0.10, 0.42, 0.507, 0.027, [0.001, 0.99, 0.99, 0.98, 0.05, 0.027]),
                ("hips", 0.56, 0.80, 0.99, 0.99, [0.99] * 4),
            ],
            greedy_by_word={0: "ris", 1: "hips"},
            ext_frames=[(0.46, "s", 0.90)],
        )
        r_wr = ctc_aligner.validate_chunk_ctc_only(m_wr, sr, t_wr, language="en", precomputed=p_wr)
        self.assertEqual([i for i in (r_wr or {}).get("issues", []) if "wrists" in i.get("words", [])], [])

    def test_sibilant_onset_stutter_across_comma(self):
        sr = 24000
        rng = np.random.default_rng(7)
        mono = np.zeros(int(1.6 * sr), dtype=np.float32)

        def _fill_voiced(t0, t1, amp=0.14):
            i0, i1 = int(t0 * sr), int(t1 * sr)
            tt = np.arange(i1 - i0, dtype=np.float32) / sr
            mono[i0:i1] = amp * np.sin(2.0 * np.pi * 180.0 * tt)

        def _fill_sibilant(t0, t1, amp=0.045):
            i0, i1 = int(t0 * sr), int(t1 * sr)
            noise = rng.standard_normal(i1 - i0).astype(np.float32)
            # Simple high-pass emphasis so ZCR & HF ratio match 'sh-'
            hp = np.diff(noise, prepend=noise[0])
            mono[i0:i1] = amp * (hp / (np.std(hp) + 1e-6))

        _fill_voiced(0.10, 0.42)       # "stamp"
        _fill_sibilant(0.50, 0.60)     # detached 100ms "sh-" stutter burst
        _fill_sibilant(0.73, 0.82)     # real "sh-" onset of "ship"
        _fill_voiced(0.82, 1.02)       # "-ip"

        frame_sec = 0.02
        n_f = int(1.6 / frame_sec) + 2
        vocab = {ch: i + 1 for i, ch in enumerate("abcdefghijklmnopqrstuvwxyz'")}
        blank_id = 0
        id_to_char = {v: k for k, v in vocab.items()}
        import torch
        log_probs = torch.full((n_f, len(vocab) + 1), -8.0, dtype=torch.float32)
        log_probs[:, blank_id] = -0.01

        span_by_idx = {
            0: ctc_aligner.CtcCharSpan(
                word_idx=0,
                raw_word="stamp,",
                chars=["s", "t", "a", "m", "p"],
                start_sec=0.10,
                end_sec=0.42,
                mean_prob=0.99,
                last_char_prob=0.99,
                char_probs=[0.99] * 5,
                max_gap_sec=0.0,
                gap_start_sec=0.0,
                gap_end_sec=0.0,
                gap_left_chars="",
                gap_right_chars="",
                right_tail_start_sec=0.0,
                right_tail_end_sec=0.0,
                left_body_end_sec=0.42,
            ),
            1: ctc_aligner.CtcCharSpan(
                word_idx=1,
                raw_word="ship",
                chars=["s", "h", "i", "p"],
                start_sec=0.76,
                end_sec=1.02,
                mean_prob=0.96,
                last_char_prob=0.99,
                char_probs=[0.99, 0.90, 0.99, 0.99],
                max_gap_sec=0.0,
                gap_start_sec=0.0,
                gap_end_sec=0.0,
                gap_left_chars="",
                gap_right_chars="",
                right_tail_start_sec=0.0,
                right_tail_end_sec=0.0,
                left_body_end_sec=1.02,
            ),
        }
        words = [
            {"word": "stamp,", "startSec": 0.10, "endSec": 0.42, "probability": 0.99, "tokenSource": "ctc_aligner"},
            {"word": " ship", "startSec": 0.76, "endSec": 1.02, "probability": 0.96, "tokenSource": "ctc_aligner"},
        ]
        pre = {
            "span_by_idx": span_by_idx,
            "prepared_metas": [{"is_numeric": False, "hyphen_non_range": None}] * 2,
            "src_words": ["stamp,", "ship"],
            "delims": ["", ", ", ""],
            "split_body_end_by_src": {},
            "words": words,
            "log_probs": log_probs,
            "frame_sec": frame_sec,
            "vocab": vocab,
            "id_to_char": id_to_char,
            "blank_id": blank_id,
            "env": ctc_aligner._compute_wave_envelope_10ms(mono, sr),
        }
        res = ctc_aligner.validate_chunk_ctc_only(mono, sr, "stamp, ship", language="en", precomputed=pre)
        hits = [i for i in (res or {}).get("issues", []) if "ctc_sibilant_onset_stutter" in i.get("evidence", "")]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["code"], "SUSPECTED_STUTTER")
        self.assertEqual(hits[0]["words"], ["ship"])


if __name__ == "__main__":
    unittest.main()
