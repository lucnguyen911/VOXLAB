"""Multilingual CTC Forced Aligner powered by MMS-300M (1,130+ languages).

Provides pure acoustic forced alignment (zero language-model text hallucination)
using `MahmoudAshraf/mms-300m-1130-forced-aligner`, `num2words`, `uroman`, and
`torchaudio.functional.forced_align` for:
1. Pause shaping word alignment (0% Whisper in TTS).
2. Pure-CTC Post-QC defect detection (detached suffixes/islands, truncated cuts,
   missing `-s`, omitted/garbled words, repeated words, `46-80` -> `to` misreads).
3. Script-to-Master-Audio 20ms lip-synced subtitle alignment (100% original script text).

Strictly offline: loads only from disk (`local_files_only=True`) and degrades cleanly
when weights are unavailable.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import threading
import time
import unicodedata
import warnings
from dataclasses import dataclass
from typing import Any

import numpy as np

from .protocol import log

MMS_FA_MODEL_ID = "mms-300m-1130-forced-aligner"
CTC_SAMPLE_RATE = 16000
CTC_MIN_CUDA_VRAM_BYTES = int(7.5 * (1024 ** 3))

_ISO_LANG_TO_UROMAN: dict[str, str] = {
    "en": "eng",
    "vi": "vie",
    "zh": "cmn",
    "ja": "jpn",
    "ko": "kor",
    "fr": "fra",
    "de": "deu",
    "es": "spa",
    "pt": "por",
    "it": "ita",
    "ru": "rus",
    "th": "tha",
    "ar": "ara",
    "hi": "hin",
    "id": "ind",
}

# Supported locales verified against installed `num2words` converters.
_NUM2WORDS_LANG_MAP: dict[str, str] = {
    "en": "en",
    "vi": "vi",
    "fr": "fr",
    "de": "de",
    "es": "es",
    "it": "it",
    "pt": "pt",
    "ru": "ru",
    "ja": "ja",
    "ko": "ko",
    "th": "th",
    "id": "id",
    "ar": "ar",
    "pl": "pl",
    "nl": "nl",
    "tr": "tr",
    "uk": "uk",
    "cs": "cs",
    "sv": "sv",
    "da": "da",
    "fi": "fi",
    "ro": "ro",
    "hu": "hu",
    "zh": "ja",  # Japanese kanji numerals romanize cleanly in Mandarin via uroman(lcode='cmn')
}

_CURRENCY_NAMES: dict[str, dict[str, str]] = {
    "$": {"en": "dollars", "vi": "đô la", "default": "dollars"},
    "€": {"en": "euros", "vi": "euro", "default": "euros"},
    "£": {"en": "pounds", "vi": "bảng", "default": "pounds"},
    "¥": {"en": "yen", "vi": "yên", "default": "yen"},
}

_UNIT_ABBREV_MAP: dict[str, str] = {
    "kwh": "kilowatt hours",
    "kw": "kilowatts",
    "mwh": "megawatt hours",
    "mw": "megawatts",
    "gwh": "gigawatt hours",
    "gw": "gigawatts",
    "mph": "miles per hour",
    "kmh": "kilometers per hour",
    "km": "kilometers",
    "kg": "kilograms",
    "lb": "pounds",
    "lbs": "pounds",
    "ft": "feet",
    "sec": "seconds",
    "min": "minutes",
    "mins": "minutes",
    "hr": "hours",
    "hrs": "hours",
}

_YEAR_PREDECESSORS = frozenset({
    "in", "since", "by", "until", "from", "before", "after", "around", "year", "năm",
})

_STANDALONE_SHORT_WORDS = frozenset({
    "a", "i", "in", "on", "at", "to", "of", "by", "is", "it", "an", "as",
    "or", "if", "no", "so", "up", "we", "he", "me", "my", "do", "go", "be",
    "us", "am", "oh", "ah", "la", "le", "de", "un", "et", "en", "el", "o",
})

# Spelled-out cardinal number words (EN/VI) that MMS-300M frequently blanks out
# because its training data represented numbers with digits rather than words.
_SPELLED_NUMBER_WORDS = frozenset({
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
    "seventeen", "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty",
    "sixty", "seventy", "eighty", "ninety", "hundred", "thousand", "million",
    "billion", "trillion", "half", "halves", "quarter", "quarters",
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth",
    "tenth", "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth",
    "seventeenth", "eighteenth", "nineteenth", "twentieth", "thirtieth", "fortieth",
    "fiftieth", "sixtieth", "seventieth", "eightieth", "ninetieth",
    "hundredth", "thousandth", "millionth", "billionth",
    "twenties", "thirties", "forties", "fifties", "sixties", "seventies", "eighties", "nineties",
    "tenths", "hundredths", "thousandths",
    "không", "một", "mốt", "hai", "ba", "bốn", "tư", "năm", "lăm", "sáu",
    "bảy", "tám", "chín", "mười", "mươi", "trăm", "nghìn", "ngàn", "triệu",
    "tỷ", "tỉ",
})

_HYPHEN_SPELLED_NUMBER_WORDS = _SPELLED_NUMBER_WORDS | frozenset({"oh"})

_NUMERIC_CONNECTOR_WORDS = frozenset({"point", "and", "to", "phẩy", "lẻ", "linh"})

_PUNCT_STRIP_RE = re.compile(
    r"^[\s.,;:!?\"'()\[\]{}<>«»„“…—–\-/\\]+|[\s.,;:!?\"'()\[\]{}<>«»„“…—–\-/\\]+$"
)
_NON_ASCII_RE = re.compile(r"[^\x00-\x7f]")


def _is_spelled_number_token(raw_token: str) -> bool:
    tok = _PUNCT_STRIP_RE.sub("", str(raw_token or "").strip()).lower()
    if not tok:
        return False
    parts = [p for p in re.split(r"[-–—]+", tok) if p]
    if not parts:
        return False
    if len(parts) == 1:
        return parts[0] in _SPELLED_NUMBER_WORDS
    head_ok = all(p in _HYPHEN_SPELLED_NUMBER_WORDS for p in parts[:-1])
    last_p = parts[-1]
    tail_ok = (last_p in _HYPHEN_SPELLED_NUMBER_WORDS) or (len(last_p) == 1 and last_p.isalpha())
    return head_ok and tail_ok and any(p in _SPELLED_NUMBER_WORDS for p in parts)


def _is_numeric_like_token(raw_token: str) -> bool:
    tok = _PUNCT_STRIP_RE.sub("", str(raw_token or "").strip())
    if not tok:
        return False
    return any("0" <= c <= "9" for c in tok) or _is_spelled_number_token(tok)


_CTC_CURRENCY_EXEMPT = frozenset({
    "dollar", "dollars", "cent", "cents", "percent", "percentage", "euro", "euros",
    "kilometer", "kilometers", "kilogram", "kilograms",
    "millimeter", "millimeters", "millisecond", "milliseconds", "centimeter", "centimeters",
    "megahertz", "kilohertz", "gigahertz", "kilowatt", "kilowatts", "megawatt", "megawatts",
    "gigawatt", "gigawatts",
})

_CTC_NUMERIC_ADJACENT_UNITS = frozenset({
    "degree", "degrees", "inch", "inches", "foot", "feet", "mile", "miles",
    "pound", "pounds", "meter", "meters", "liter", "liters", "ton", "tons",
    "hour", "hours", "minute", "minutes", "second", "seconds",
    "watt", "watts", "volt", "volts", "amp", "amps", "gram", "grams",
})


def _is_numeric_adjacent_unit(
    s_i: int,
    src_words: list[str],
    metas: list[dict[str, Any]],
    chars_word: str = "",
) -> bool:
    w = (chars_word or _PUNCT_STRIP_RE.sub("", str(src_words[s_i] if s_i < len(src_words) else ""))).lower()
    if w not in _CTC_NUMERIC_ADJACENT_UNITS:
        return False
    for k in range(max(0, s_i - 2), s_i):
        if k < len(metas) and metas[k].get("is_numeric"):
            return True
        if k < len(src_words) and _is_numeric_like_token(src_words[k]):
            return True
    return False


def _phonetic_normalize_raw(text: str) -> str:
    s = re.sub(r"[^a-z]", "", str(text or "").lower())
    s = re.sub(r"ceipt$", "ceit", s)
    s = re.sub(r"que$", "k", s)
    s = re.sub(r"ache$", "ake", s)
    s = re.sub(r"^(?:aisl|isl)", "il", s)
    s = re.sub(r"mb($|ing|ed|er|s)", r"m\1", s)
    s = re.sub(r"mpt", "mt", s)
    s = s.replace("qu", "kw").replace("ph", "f").replace("pb", "b").replace("gh", "").replace("kn", "n").replace("wr", "r")
    s = re.sub(r"wh(?=o)", "h", s)
    s = re.sub(r"c(?=[eiy])", "s", s)
    s = re.sub(r"g(?=[eiy])", "j", s)
    s = s.replace("ck", "k").replace("c", "k").replace("q", "k").replace("x", "ks")
    s = re.sub(r"tion$", "shn", s)
    s = s.replace("z", "s")
    s = s.replace("wh", "w")
    s = s.replace("aw", "a").replace("ow", "o").replace("ew", "u")
    if len(s) >= 4:
        s = re.sub(r"(?<=[^aeiou])e$", "", s)
    return s


def _phonetic_skeleton(text: str) -> str:
    s = _phonetic_normalize_raw(text)
    s = re.sub(r"[aeiouy]+", "a", s)
    s = re.sub(r"(.)\1+", r"\1", s)
    if s.endswith("d"):
        s = s[:-1] + "t"
    return s


def _consonant_skeleton(text: str) -> str:
    s = _phonetic_normalize_raw(text)
    s = re.sub(r"[aeiouy]+", "", s)
    s = re.sub(r"ng", "n", s)
    s = re.sub(r"(.)\1+", r"\1", s)
    if s.endswith("d"):
        s = s[:-1] + "t"
    return s


def _pronounced_char_probs(chars: list[str], char_probs: tuple[float, ...]) -> list[float]:
    if not chars or len(char_probs) != len(chars):
        return list(char_probs) if char_probs else []
    word_str = "".join(c for c in chars if "a" <= c <= "z")
    out: list[float] = []
    i = 0
    n = len(chars)
    while i < n:
        c = chars[i]
        if not ("a" <= c <= "z"):
            i += 1
            continue
        if i == n - 1 and c == "e" and len(out) >= 3 and (chars[i - 1] not in "aeiou" or (i >= 2 and chars[i - 2] in "qg" and chars[i - 1] == "u")):
            break
        nxt = chars[i + 1] if i + 1 < n else ""
        # Silent 's' in 'aisle' / 'island'
        if c == "s" and (word_str.startswith("aisl") or word_str.startswith("isl")) and i <= 2:
            i += 1
            continue
        # Silent 'p' before 't' in '-ceipt' (e.g. 'receipt')
        if c == "p" and nxt == "t" and word_str.endswith("ceipt") and i == n - 2:
            i += 1
            continue
        # Silent 'b' after 'm' at word end or before common suffixes ('climb', 'climbing')
        if c == "b" and i > 0 and chars[i - 1] == "m":
            tail_str = "".join(ch for ch in chars[i + 1 :] if "a" <= ch <= "z")
            if tail_str in {"", "s", "ed", "er", "ing"}:
                i += 1
                continue
        if c == "g" and nxt == "h":
            i += 2
            continue
        if c == "k" and nxt == "n":
            i += 1
            continue
        if c == "w" and nxt == "r":
            i += 1
            continue
        if (c == "p" and nxt == "h") or (c in {"s", "c", "t", "w"} and nxt == "h") or (c == "n" and nxt == "g") or (c == "c" and nxt == "k"):
            out.append(max(char_probs[i], char_probs[i + 1]))
            i += 2
            continue
        if nxt == c:
            out.append(max(char_probs[i], char_probs[i + 1]))
            i += 2
            continue
        out.append(char_probs[i])
        i += 1
    return out


def _has_valid_model_files(model_dir: str) -> bool:
    if not model_dir or not os.path.isdir(model_dir):
        return False
    has_cfg = os.path.isfile(os.path.join(model_dir, "config.json"))
    has_voc = os.path.isfile(os.path.join(model_dir, "vocab.json"))
    has_wt = (
        os.path.isfile(os.path.join(model_dir, "model.safetensors"))
        or os.path.isfile(os.path.join(model_dir, "pytorch_model.bin"))
    )
    return has_cfg and has_voc and has_wt


class CtcAlignerManager:
    """Thread-safe singleton managing offline MMS-300M CTC model lifecycle."""

    _instance: CtcAlignerManager | None = None
    _singleton_lock = threading.Lock()

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model: Any = None
        self._vocab: dict[str, int] = {}
        self._id_to_char: dict[int, str] = {}
        self._blank_id: int = 0
        self._model_dir: str | None = None
        self._device: str | None = None
        self._dtype: Any = None
        self._uroman: Any = None
        self._uroman_attempted: bool = False

    @classmethod
    def get_instance(cls) -> CtcAlignerManager:
        if cls._instance is None:
            with cls._singleton_lock:
                if cls._instance is None:
                    cls._instance = CtcAlignerManager()
        return cls._instance

    @classmethod
    def resolve_model_dir(cls, models_dir: str | None = None) -> str | None:
        """Resolve local MMS-FA model directory strictly from `models_dir` or `VOXLAB_MODELS_DIR`."""
        candidates: list[str] = []
        if models_dir is not None:
            cleaned = str(models_dir).strip()
            if cleaned:
                if os.path.basename(os.path.normpath(cleaned)) == MMS_FA_MODEL_ID:
                    candidates.append(cleaned)
                candidates.append(os.path.join(cleaned, MMS_FA_MODEL_ID))
        else:
            env_dir = os.environ.get("VOXLAB_MODELS_DIR")
            if env_dir:
                candidates.append(os.path.join(env_dir, MMS_FA_MODEL_ID))

        for cand in candidates:
            if _has_valid_model_files(cand):
                return cand
        return None

    @classmethod
    def is_available(cls, models_dir: str | None = None) -> bool:
        return cls.resolve_model_dir(models_dir) is not None

    def get_uroman(self) -> Any:
        if not self._uroman_attempted:
            self._uroman_attempted = True
            try:
                import uroman

                self._uroman = uroman.Uroman()
            except Exception as err:
                log(f"[ctc_aligner] uroman unavailable, using NFKD fallback: {err}")
                self._uroman = None
        return self._uroman

    def _resolve_device_and_dtype(self, requested: str = "auto") -> tuple[str, Any]:
        import torch

        if requested == "cpu":
            return "cpu", torch.float32
        cuda_ok = False
        if torch.cuda.is_available():
            try:
                total_vram = int(torch.cuda.get_device_properties(0).total_memory)
                if requested == "cuda" or total_vram >= CTC_MIN_CUDA_VRAM_BYTES:
                    cuda_ok = True
            except Exception:
                cuda_ok = requested == "cuda"
        if cuda_ok:
            return "cuda", torch.float16
        return "cpu", torch.float32

    def get_or_load(
        self,
        models_dir: str | None = None,
        device: str = "auto",
    ) -> tuple[Any, dict[str, int], dict[int, str], int, str, Any] | None:
        """Load or return cached offline MMS-300M CTC model. Returns None if unavailable."""
        with self._lock:
            target_dir = self.resolve_model_dir(models_dir)
            if not target_dir:
                return None

            req_device, req_dtype = self._resolve_device_and_dtype(device)
            if (
                self._model is not None
                and self._model_dir == target_dir
                and self._device == req_device
            ):
                return (
                    self._model,
                    self._vocab,
                    self._id_to_char,
                    self._blank_id,
                    self._device,
                    self._dtype,
                )

            try:
                from transformers import AutoModelForCTC

                self._unload_locked()
                with open(os.path.join(target_dir, "vocab.json"), "r", encoding="utf-8") as f:
                    vocab = json.load(f)

                t0 = time.perf_counter()
                try:
                    model = AutoModelForCTC.from_pretrained(
                        target_dir,
                        dtype=req_dtype,
                        local_files_only=True,
                    )
                except TypeError:
                    model = AutoModelForCTC.from_pretrained(
                        target_dir,
                        torch_dtype=req_dtype,
                        local_files_only=True,
                    )

                try:
                    model = model.to(req_device).eval()
                except Exception as gpu_err:
                    if req_device == "cuda":
                        log(f"[ctc_aligner] CUDA load failed ({gpu_err}), falling back to CPU float32")
                        import torch

                        req_device = "cpu"
                        req_dtype = torch.float32
                        model = model.to(dtype=req_dtype, device="cpu").eval()
                    else:
                        raise

                self._model = model
                self._vocab = {str(k): int(v) for k, v in vocab.items()}
                self._id_to_char = {int(v): str(k) for k, v in self._vocab.items()}
                self._blank_id = int(self._vocab.get("<blank>", 0))
                self._model_dir = target_dir
                self._device = req_device
                self._dtype = req_dtype
                log(
                    f"[ctc_aligner] Loaded MMS-FA offline model from '{target_dir}' "
                    f"device={req_device} dtype={req_dtype} in {time.perf_counter() - t0:.2f}s"
                )
                return (
                    self._model,
                    self._vocab,
                    self._id_to_char,
                    self._blank_id,
                    self._device,
                    self._dtype,
                )
            except Exception as err:
                log(f"[ctc_aligner] Failed to load offline CTC model: {err}")
                self._unload_locked()
                return None

    def _unload_locked(self) -> None:
        had_model = self._model is not None
        self._model = None
        self._vocab = {}
        self._id_to_char = {}
        self._blank_id = 0
        self._model_dir = None
        was_cuda = self._device == "cuda"
        self._device = None
        self._dtype = None
        if had_model and was_cuda:
            try:
                import gc
                import torch

                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass

    def unload(self) -> None:
        with self._lock:
            self._unload_locked()

    def status(self, models_dir: str | None = None) -> dict[str, Any]:
        return {
            "loaded": self._model is not None,
            "available": self.is_available(models_dir),
            "modelId": MMS_FA_MODEL_ID,
            "modelDir": self._model_dir or self.resolve_model_dir(models_dir),
            "device": self._device,
        }


def _strip_diacritics_fallback(text: str) -> str:
    replaced = text.replace("đ", "d").replace("Đ", "D")
    norm = unicodedata.normalize("NFKD", replaced)
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def _number_str_to_words(num_str: str, lang_short: str, *, mode: str = "cardinal") -> str:
    """Convert a numeric string (integer or decimal) into spoken words via num2words."""
    cleaned = num_str.replace(",", "").strip()
    if not cleaned:
        return ""
    try:
        val: int | float = float(cleaned) if "." in cleaned else int(cleaned)
    except ValueError:
        return ""

    try:
        import num2words as _n2w

        n2w_lang = _NUM2WORDS_LANG_MAP.get(lang_short or "en", "en")
        try:
            return str(_n2w.num2words(val, to=mode, lang=n2w_lang))
        except NotImplementedError:
            if mode != "cardinal":
                try:
                    return str(_n2w.num2words(val, to="cardinal", lang=n2w_lang))
                except Exception:
                    pass
            return str(_n2w.num2words(val, to=mode if n2w_lang == "en" else "cardinal", lang="en"))
    except Exception:
        return ""


def expand_token_for_ctc(
    raw_token: str,
    language: str | None = None,
    *,
    prev_word: str = "",
    next_word: str = "",
    raw_after: str = "",
    pronunciation_mapping: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Expand numbers, currencies, ordinals, percentages, compounds, and known units
    into spoken form for CTC character alignment, keeping `meta` for defect rules.
    """
    lang_short = str(language or "").split("-", 1)[0].split("_", 1)[0].lower().strip() or "en"
    tok = _PUNCT_STRIP_RE.sub("", str(raw_token or "").strip())
    meta: dict[str, Any] = {"is_numeric": False, "hyphen_non_range": None}
    if not tok:
        return "", meta

    if pronunciation_mapping:
        tok_low = tok.lower()
        for mp in pronunciation_mapping:
            sp_txt = str(mp.get("spokenText") or "").strip()
            src_txt = _PUNCT_STRIP_RE.sub("", str(mp.get("sourceSpan") or "").strip()).lower()
            if sp_txt and src_txt and src_txt == tok_low and " " not in src_txt:
                if any(ch.isalpha() for ch in sp_txt):
                    meta["is_numeric"] = any("0" <= c <= "9" for c in tok)
                    return sp_txt, meta

    if not any("0" <= ch <= "9" for ch in tok):
        if _is_spelled_number_token(tok):
            meta["is_numeric"] = True
        elif (
            tok.lower() in _NUMERIC_CONNECTOR_WORDS
            and _is_numeric_like_token(prev_word)
            and _is_numeric_like_token(next_word)
        ):
            meta["is_numeric"] = True
        unit_exp = _UNIT_ABBREV_MAP.get(tok.lower())
        if unit_exp:
            return unit_exp, meta
        return tok, meta

    meta["is_numeric"] = True

    # 1. Currency prefix (e.g. $290,000, $1.7)
    if tok[0] in _CURRENCY_NAMES and len(tok) > 1:
        sym = tok[0]
        rest = tok[1:]
        words_num = _number_str_to_words(rest, lang_short)
        cur_name = _CURRENCY_NAMES[sym].get(lang_short, _CURRENCY_NAMES[sym]["default"])
        if words_num:
            return f"{words_num} {cur_name}", meta

    # 2. Percentage suffix (e.g. 15%, 1.5%)
    if tok.endswith("%") and len(tok) > 1:
        rest = tok[:-1]
        words_num = _number_str_to_words(rest, lang_short)
        pct_word = "phần trăm" if lang_short == "vi" else "percent"
        if words_num:
            return f"{words_num} {pct_word}", meta

    # 3. English ordinal (1st, 2nd, 3rd, 20th)
    m_ord = re.fullmatch(r"(\d+)(st|nd|rd|th)", tok, flags=re.IGNORECASE)
    if m_ord:
        ord_words = _number_str_to_words(m_ord.group(1), lang_short, mode="ordinal")
        if ord_words:
            return ord_words, meta

    # 4. Hyphenated number pair (e.g. 46-80 cells vs 10-15 minutes)
    m_pair = re.fullmatch(r"(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)", tok)
    if m_pair:
        lw = _number_str_to_words(m_pair.group(1), lang_short)
        rw = _number_str_to_words(m_pair.group(2), lang_short)
        if lw and rw:
            is_range = False
            try:
                from . import pronunciation

                if lang_short == "en":
                    is_range = pronunciation.is_hyphen_number_range_context(prev_word, next_word, raw_after)
            except Exception:
                is_range = False
            if is_range:
                conj = "đến" if lang_short == "vi" else "to"
                return f"{lw} {conj} {rw}", meta
            meta["hyphen_non_range"] = (lw, rw)
            return f"{lw} {rw}", meta

    # 5. Hyphenated digit-word compound (e.g. 1.7-million-square-foot, 75-kilowatt-hour)
    if "-" in tok:
        parts = [p for p in tok.split("-") if p]
        exp_parts: list[str] = []
        for p in parts:
            if re.fullmatch(r"\d+(?:,\d{3})*(?:\.\d+)?", p):
                nw = _number_str_to_words(p, lang_short)
                if nw:
                    exp_parts.append(nw)
            else:
                exp_parts.append(_UNIT_ABBREV_MAP.get(p.lower(), p))
        if exp_parts:
            return " ".join(exp_parts), meta

    # 6. Plain 4-digit year vs general integer/decimal (e.g. 2026, 548, 1.7, 50,000)
    if re.fullmatch(r"\d{4}", tok):
        y_val = int(tok)
        if lang_short == "en" and 1900 <= y_val <= 2099:
            prev_clean = _PUNCT_STRIP_RE.sub("", prev_word).lower()
            if prev_clean in _YEAR_PREDECESSORS or 1950 <= y_val <= 2039:
                yw = _number_str_to_words(tok, "en", mode="year")
                if yw:
                    return yw, meta
    if re.fullmatch(r"\d+(?:,\d{3})*(?:\.\d+)?", tok):
        nw = _number_str_to_words(tok, lang_short)
        if nw:
            return nw, meta

    # 7. Mixed alphanumeric token (e.g. "2026年", "5g", "b2b") -> expand digit runs inline
    def _repl_digits(m: re.Match[str]) -> str:
        w = _number_str_to_words(m.group(0), lang_short)
        return f" {w} " if w else " "

    mixed = re.sub(r"\d+(?:[.,]\d+)?", _repl_digits, tok)
    return re.sub(r"\s+", " ", mixed).strip(), meta


def _to_vocab_chars(
    text_piece: str,
    lcode: str | None,
    vocab: dict[str, int],
    ur: Any,
) -> list[str]:
    if not text_piece:
        return []
    if ur is not None:
        try:
            romanized = ur.romanize_string(text_piece, lcode=lcode) if lcode else ur.romanize_string(text_piece)
        except Exception:
            romanized = _strip_diacritics_fallback(text_piece)
    else:
        romanized = _strip_diacritics_fallback(text_piece)

    romanized = romanized.lower().replace("’", "'").replace("`", "'")
    special_skip = {"<blank>", "<pad>", "</s>", "<unk>"}
    chars = [ch for ch in romanized if ch in vocab and ch not in special_skip]
    while chars and chars[0] == "'":
        chars.pop(0)
    while chars and chars[-1] == "'":
        chars.pop()
    if not chars or all(ch == "'" for ch in chars):
        return []
    return chars


def romanize_word_for_ctc(
    word: str,
    language: str | None = None,
    vocab: dict[str, int] | None = None,
    uroman_inst: Any = None,
    *,
    prev_word: str = "",
    next_word: str = "",
    raw_after: str = "",
    pronunciation_mapping: list[dict[str, Any]] | None = None,
) -> tuple[list[str], bool]:
    """Convert any token (including numbers, currencies, compounds, CJK) into MMS-FA CTC chars."""
    meta_out: dict[str, Any] = {}
    expanded, meta_out = expand_token_for_ctc(
        word,
        language,
        prev_word=prev_word,
        next_word=next_word,
        raw_after=raw_after,
        pronunciation_mapping=pronunciation_mapping,
    )
    if not expanded:
        return [], False

    lang_short = str(language or "").split("-", 1)[0].split("_", 1)[0].lower().strip()
    lcode = _ISO_LANG_TO_UROMAN.get(lang_short)

    ur = uroman_inst
    if ur is None and _NON_ASCII_RE.search(expanded):
        ur = CtcAlignerManager.get_instance().get_uroman()

    allowed = vocab if vocab is not None else {chr(c): c for c in range(ord("a"), ord("z") + 1)}
    chars = _to_vocab_chars(expanded, lcode, allowed, ur)
    if not chars:
        return [], False
    return chars, True


def _romanize_with_meta(
    word: str,
    language: str | None,
    vocab: dict[str, int],
    ur: Any,
    *,
    prev_word: str = "",
    next_word: str = "",
    raw_after: str = "",
    pronunciation_mapping: list[dict[str, Any]] | None = None,
) -> tuple[list[str], bool, dict[str, Any]]:
    expanded, meta = expand_token_for_ctc(
        word,
        language,
        prev_word=prev_word,
        next_word=next_word,
        raw_after=raw_after,
        pronunciation_mapping=pronunciation_mapping,
    )
    if not expanded:
        return [], False, meta

    lang_short = str(language or "").split("-", 1)[0].split("_", 1)[0].lower().strip()
    lcode = _ISO_LANG_TO_UROMAN.get(lang_short)
    if ur is None and _NON_ASCII_RE.search(expanded):
        ur = CtcAlignerManager.get_instance().get_uroman()

    chars = _to_vocab_chars(expanded, lcode, vocab, ur)
    if meta.get("hyphen_non_range"):
        lw, rw = meta["hyphen_non_range"]
        l_chs = _to_vocab_chars(lw, lcode, vocab, ur)
        r_chs = _to_vocab_chars(rw, lcode, vocab, ur)
        if l_chs and r_chs and len(l_chs) + len(r_chs) == len(chars):
            meta["hyphen_split_offset"] = len(l_chs)
    if not chars:
        return [], False, meta
    return chars, True, meta


def _resample_to_16k(mono: np.ndarray, sr: int) -> Any:
    import torch
    import torchaudio

    arr = np.ascontiguousarray(mono, dtype=np.float32)
    if arr.ndim > 1:
        arr = arr.mean(axis=1)
    t = torch.from_numpy(arr)
    if sr == CTC_SAMPLE_RATE or sr <= 0:
        return t
    return torchaudio.functional.resample(t.unsqueeze(0), sr, CTC_SAMPLE_RATE).squeeze(0)


def compute_emissions(
    mono: np.ndarray,
    sr: int,
    *,
    models_dir: str | None = None,
    device: str = "auto",
) -> tuple[Any, float, dict[str, int], dict[int, str], int] | None:
    """Compute CPU float32 CTC log-probabilities `(T, C)` and exact `frame_sec` (~0.02s).

    Automatically chunks audio > 25s with 2.0s context overlap so long Master WAVs
    run in constant low VRAM without boundary artifacts.
    """
    import torch

    loaded = CtcAlignerManager.get_instance().get_or_load(models_dir=models_dir, device=device)
    if loaded is None or mono is None or mono.size == 0 or sr <= 0:
        return None

    model, vocab, id_to_char, blank_id, dev, dtype = loaded
    wav_16k = _resample_to_16k(mono, sr)
    n_samples = int(wav_16k.numel())
    if n_samples < 640:
        return None

    dur_sec = n_samples / float(CTC_SAMPLE_RATE)
    single_limit = int(25.0 * CTC_SAMPLE_RATE)

    if n_samples <= single_limit:
        mean = wav_16k.mean()
        std = torch.sqrt(wav_16k.var(unbiased=False) + 1e-7)
        wav_norm = (wav_16k - mean) / std
        with torch.inference_mode():
            logits = model(wav_norm.unsqueeze(0).to(device=dev, dtype=dtype)).logits[0]
            log_probs = torch.log_softmax(logits.float(), dim=-1).cpu()
        frame_sec = dur_sec / float(max(1, log_probs.shape[0]))
        return log_probs, frame_sec, vocab, id_to_char, blank_id

    chunk_samples = int(20.0 * CTC_SAMPLE_RATE)
    ctx_samples = int(2.0 * CTC_SAMPLE_RATE)
    parts: list[Any] = []
    pos = 0
    while pos < n_samples:
        core_end = min(n_samples, pos + chunk_samples)
        win_s = max(0, pos - ctx_samples)
        win_e = min(n_samples, core_end + ctx_samples)
        seg = wav_16k[win_s:win_e]
        mean = seg.mean()
        std = torch.sqrt(seg.var(unbiased=False) + 1e-7)
        seg_norm = (seg - mean) / std
        with torch.inference_mode():
            logits = model(seg_norm.unsqueeze(0).to(device=dev, dtype=dtype)).logits[0]
            lp_seg = torch.log_softmax(logits.float(), dim=-1).cpu()

        n_seg_frames = int(lp_seg.shape[0])
        seg_dur = float(win_e - win_s)
        f_lo = int(round(((pos - win_s) / max(1.0, seg_dur)) * n_seg_frames))
        f_hi = int(round(((core_end - win_s) / max(1.0, seg_dur)) * n_seg_frames))
        f_lo = max(0, min(n_seg_frames - 1, f_lo))
        f_hi = max(f_lo + 1, min(n_seg_frames, f_hi))
        parts.append(lp_seg[f_lo:f_hi])
        pos = core_end

    log_probs = torch.cat(parts, dim=0)
    frame_sec = dur_sec / float(max(1, log_probs.shape[0]))
    return log_probs, frame_sec, vocab, id_to_char, blank_id


@dataclass
class CtcCharSpan:
    word_idx: int
    raw_word: str
    chars: list[str]
    start_sec: float
    end_sec: float
    mean_prob: float
    last_char_prob: float
    max_gap_sec: float
    gap_start_sec: float
    gap_end_sec: float
    gap_left_chars: str
    gap_right_chars: str
    right_tail_start_sec: float
    right_tail_end_sec: float
    left_body_end_sec: float
    hyphen_gap_bounds: tuple[float, float] | None = None
    char_probs: tuple[float, ...] = ()


def _align_block(
    log_probs_slice: Any,
    slice_t0: float,
    frame_sec: float,
    word_entries: list[tuple[int, str, list[str], dict[str, Any]]],
    vocab: dict[str, int],
    blank_id: int,
) -> list[CtcCharSpan]:
    """Forced-align a contiguous block of words inside `log_probs_slice`."""
    import torch
    import torchaudio

    T = int(log_probs_slice.shape[0])
    if T <= 0 or not word_entries:
        return []

    flat_targets: list[int] = []
    word_ranges: list[tuple[int, str, list[str], dict[str, Any], int, int]] = []
    for w_idx, raw_w, chs, meta in word_entries:
        s_pos = len(flat_targets)
        flat_targets.extend(vocab[c] for c in chs)
        word_ranges.append((w_idx, raw_w, chs, meta, s_pos, len(flat_targets)))

    if not flat_targets or T < len(flat_targets) + 2:
        return []

    tgt_tensor = torch.tensor([flat_targets], dtype=torch.int32)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        aligned, log_scores = torchaudio.functional.forced_align(
            log_probs_slice.unsqueeze(0),
            tgt_tensor,
            blank=blank_id,
        )

    aligned_ids = aligned[0].tolist()
    probs = log_scores[0].exp().tolist()

    tgt_frames: list[list[tuple[int, float]]] = [[] for _ in range(len(flat_targets))]
    t_pos = 0
    in_token = False
    for f_i, cid in enumerate(aligned_ids):
        if cid == blank_id:
            in_token = False
            continue
        if not in_token:
            if tgt_frames[t_pos]:
                t_pos += 1
            in_token = True
        elif cid != flat_targets[t_pos]:
            t_pos += 1
        if t_pos >= len(flat_targets):
            break
        tgt_frames[t_pos].append((f_i, float(probs[f_i])))

    spans: list[CtcCharSpan] = []
    for w_idx, raw_w, chs, meta, s_pos, e_pos in word_ranges:
        all_frames = [f for k in range(s_pos, e_pos) for f, _ in tgt_frames[k]]
        all_probs = [sc for k in range(s_pos, e_pos) for _, sc in tgt_frames[k]]
        if not all_frames:
            continue
        ws = slice_t0 + all_frames[0] * frame_sec
        we = slice_t0 + (all_frames[-1] + 1) * frame_sec
        mean_p = float(sum(all_probs) / max(1, len(all_probs)))
        c_probs = tuple(
            float(sum(sc for _, sc in tgt_frames[k]) / len(tgt_frames[k])) if tgt_frames[k] else 0.0
            for k in range(s_pos, e_pos)
        )
        last_probs = [sc for _, sc in tgt_frames[e_pos - 1]] if tgt_frames[e_pos - 1] else [0.0]
        last_p = float(sum(last_probs) / max(1, len(last_probs)))

        max_gap = 0.0
        g_s = 0.0
        g_e = 0.0
        g_left = ""
        g_right = ""
        left_body_end = we
        rt_start = ws
        rt_end = we

        for k in range(s_pos, e_pos - 1):
            if not tgt_frames[k] or not tgt_frames[k + 1]:
                continue
            f_left_end = tgt_frames[k][-1][0] + 1
            f_right_start = tgt_frames[k + 1][0][0]
            g_sec = (f_right_start - f_left_end) * frame_sec
            if g_sec > max_gap:
                max_gap = g_sec
                g_s = slice_t0 + f_left_end * frame_sec
                g_e = slice_t0 + f_right_start * frame_sec
                split_off = (k + 1) - s_pos
                g_left = "".join(chs[:split_off])
                g_right = "".join(chs[split_off:])
                left_body_end = g_s
                rt_start = g_e
                rt_end = we

        h_gap_bounds: tuple[float, float] | None = None
        h_off = meta.get("hyphen_split_offset")
        if isinstance(h_off, int) and 0 < h_off < (e_pos - s_pos):
            lk = s_pos + h_off - 1
            rk = s_pos + h_off
            if tgt_frames[lk] and tgt_frames[rk]:
                h_gap_bounds = (
                    round(slice_t0 + (tgt_frames[lk][-1][0] + 1) * frame_sec, 3),
                    round(slice_t0 + tgt_frames[rk][0][0] * frame_sec, 3),
                )

        spans.append(CtcCharSpan(
            word_idx=w_idx,
            raw_word=raw_w,
            chars=chs,
            start_sec=round(ws, 3),
            end_sec=round(we, 3),
            mean_prob=mean_p,
            last_char_prob=last_p,
            max_gap_sec=round(max_gap, 3),
            gap_start_sec=round(g_s, 3),
            gap_end_sec=round(g_e, 3),
            gap_left_chars=g_left,
            gap_right_chars=g_right,
            right_tail_start_sec=round(rt_start, 3),
            right_tail_end_sec=round(rt_end, 3),
            left_body_end_sec=round(left_body_end, 3),
            hyphen_gap_bounds=h_gap_bounds,
            char_probs=c_probs,
        ))
    return spans


def _compute_wave_envelope_10ms(mono: np.ndarray, sr: int) -> dict[str, Any] | None:
    if mono is None or mono.size == 0 or sr <= 0:
        return None
    arr = np.ascontiguousarray(mono, dtype=np.float32)
    if arr.ndim > 1:
        arr = arr.mean(axis=1)
    win = max(1, int(round(0.020 * sr)))
    hop = max(1, int(round(0.010 * sr)))
    if arr.size < win * 2:
        return None
    frames = np.lib.stride_tricks.sliding_window_view(arr, win)[::hop]
    f_rms = np.sqrt(np.mean(np.square(frames, dtype=np.float32), axis=1))
    f_peak = np.max(np.abs(frames), axis=1)
    f_zcr = np.mean(frames[:, :-1] * frames[:, 1:] < 0.0, axis=1)
    if sr != 24000 and sr > 0:
        f_zcr = f_zcr * (float(sr) / 24000.0)
    peak_rms = float(np.max(f_rms)) if f_rms.size > 0 else 0.0
    sil_thresh = min(0.010, max(0.0032, peak_rms * 0.08))
    return {
        "mono": arr,
        "sr": sr,
        "hop_sec": hop / float(sr),
        "win_sec": win / float(sr),
        "n_frames": len(f_rms),
        "f_rms": f_rms,
        "f_peak": f_peak,
        "f_zcr": f_zcr,
        "sil_thresh": sil_thresh,
        "duration_sec": arr.size / float(sr),
    }


def _longest_silence_in_window(env: dict[str, Any], t0: float, t1: float) -> float:
    if t1 <= t0:
        return 0.0
    hop_sec = env["hop_sec"]
    win_sec = env["win_sec"]
    f_rms = env["f_rms"]
    f_zcr = env["f_zcr"]
    sil_th = env["sil_thresh"]
    f0 = max(0, int(round(t0 / hop_sec)))
    f1 = min(env["n_frames"], int(round(t1 / hop_sec)))
    if f1 <= f0:
        return 0.0
    is_sil = (f_rms[f0:f1] < sil_th) & ~((f_rms[f0:f1] >= 0.006) & (f_zcr[f0:f1] >= 0.25))
    best = 0
    cur = 0
    for val in is_sil:
        if val:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return ((best - 1) * hop_sec + win_sec) if best > 0 else 0.0


def _wave_peak_and_sibilant(env: dict[str, Any], t0: float, t1: float) -> tuple[float, float, float]:
    arr = env["mono"]
    sr = env["sr"]
    i0 = max(0, int(round(t0 * sr)))
    i1 = min(arr.size, int(round(t1 * sr)))
    if i1 - i0 < 64:
        return 0.0, 0.0, 0.0
    seg = arr[i0:i1]
    pk = float(np.max(np.abs(seg)))
    hop_sec = env["hop_sec"]
    f0 = max(0, int(round(t0 / hop_sec)))
    f1 = min(env["n_frames"], max(f0 + 1, int(round(t1 / hop_sec))))
    max_zcr = float(np.max(env["f_zcr"][f0:f1])) if f1 > f0 else 0.0
    spec = np.abs(np.fft.rfft(seg * np.hanning(seg.size))) ** 2
    freqs = np.fft.rfftfreq(seg.size, d=1.0 / float(sr))
    hf_ratio = float(spec[freqs >= 3200.0].sum() / (spec.sum() + 1e-12))
    return pk, max_zcr, hf_ratio


def _refine_word_acoustic_bounds(
    ctc_s: float,
    ctc_e: float,
    min_bound: float,
    max_bound: float,
    env: dict[str, Any],
) -> tuple[float, float]:
    """Refine 20ms CTC character spike bounds outward onto contiguous waveform speech."""
    hop_sec = env["hop_sec"]
    win_sec = env["win_sec"]
    f_rms = env["f_rms"]
    f_peak = env["f_peak"]
    f_zcr = env["f_zcr"]
    n_frames = env["n_frames"]
    dur = env["duration_sec"]

    active_mask = ((f_peak >= 0.032) & (f_rms >= 0.012)) | ((f_peak >= 0.014) & (f_zcr >= 0.30))

    i_ctc_s = max(0, min(n_frames - 1, int(round(ctc_s / hop_sec))))
    anchor_s = i_ctc_s
    if not active_mask[anchor_s]:
        for delta in range(1, 5):
            if anchor_s - delta >= 0 and active_mask[anchor_s - delta]:
                anchor_s -= delta
                break
            if anchor_s + delta < n_frames and active_mask[anchor_s + delta]:
                anchor_s += delta
                break

    left_lim = max(0, int(round(max(min_bound, ctc_s - 0.12) / hop_sec)))
    cur = anchor_s
    sil_run = 0
    best_left = anchor_s
    while cur > left_lim:
        cur -= 1
        if active_mask[cur]:
            best_left = cur
            sil_run = 0
        else:
            sil_run += 1
            if sil_run >= 3:
                break
    out_s = max(min_bound, best_left * hop_sec)

    i_ctc_e = max(0, min(n_frames - 1, int(round(max(ctc_s, ctc_e - hop_sec) / hop_sec))))
    anchor_e = i_ctc_e
    right_lim = min(n_frames - 1, int(round(min(max_bound, ctc_e + 0.15) / hop_sec)))
    cur = anchor_e
    sil_run = 0
    best_right = anchor_e
    while cur < right_lim:
        cur += 1
        if active_mask[cur]:
            best_right = cur
            sil_run = 0
        else:
            sil_run += 1
            if sil_run >= 3:
                break
    out_e = min(max_bound, dur, best_right * hop_sec + win_sec)
    if out_e <= out_s + 0.02:
        out_e = min(dur, max_bound, out_s + max(0.04, ctc_e - ctc_s))
    return round(out_s, 3), round(max(out_s + 0.02, out_e), 3)


def _trim_word_end_before_silence(env: dict[str, Any], start_sec: float, max_end_sec: float) -> float:
    hop_sec = env["hop_sec"]
    win_sec = env["win_sec"]
    f_rms = env["f_rms"]
    f_zcr = env["f_zcr"]
    f0 = max(0, int(round(start_sec / hop_sec)))
    f1 = min(env["n_frames"] - 1, int(round(max_end_sec / hop_sec)))
    for fi in range(f1, f0 - 1, -1):
        if f_rms[fi] >= 0.008 or (f_rms[fi] >= 0.005 and f_zcr[fi] >= 0.28):
            return round(max(start_sec + 0.04, min(max_end_sec, fi * hop_sec + win_sec)), 3)
    return round(max_end_sec, 3)


def _format_ts(sec: float) -> str:
    sec = max(0.0, float(sec))
    mins = int(sec // 60)
    rem = sec - mins * 60
    return f"{mins:02d}:{rem:04.1f}"


def _build_word_level_spans(
    log_probs: Any,
    frame_sec: float,
    vocab: dict[str, int],
    id_to_char: dict[int, str],
    raw_words: list[str],
    approx_bounds: list[tuple[float, float]] | None,
    language: str | None,
    blank_id: int,
    *,
    delimiters: list[str] | None = None,
    pronunciation_mapping: list[dict[str, Any]] | None = None,
) -> tuple[dict[int, CtcCharSpan], list[dict[str, Any]]]:
    """Align words to CTC emissions. Handles both short chunks (single-shot) and
    long Master WAVs (coarse greedy anchor partitioning -> low-memory block alignment).
    """
    T = int(log_probs.shape[0])
    total_dur = T * frame_sec
    ur = CtcAlignerManager.get_instance().get_uroman()

    prepared: list[tuple[int, str, list[str], bool, dict[str, Any]]] = []
    for i, rw in enumerate(raw_words):
        prev_w = raw_words[i - 1] if i > 0 else ""
        next_w = raw_words[i + 1] if i + 1 < len(raw_words) else ""
        raw_after = delimiters[i + 1] if (delimiters and i + 1 < len(delimiters)) else ""
        chs, ok, meta = _romanize_with_meta(
            rw,
            language,
            vocab,
            ur,
            prev_word=prev_w,
            next_word=next_w,
            raw_after=raw_after,
            pronunciation_mapping=pronunciation_mapping,
        )
        prepared.append((i, rw, chs, ok, meta))

    prepared_metas = [x[4] for x in prepared]
    alignable_entries = [(i, rw, chs, meta) for i, rw, chs, ok, meta in prepared if ok]
    total_chars = sum(len(x[2]) for x in alignable_entries)
    span_by_idx: dict[int, CtcCharSpan] = {}
    if not alignable_entries:
        return span_by_idx, prepared_metas

    # 1. Single-shot path when DP table fits comfortably (<= 12M cells or <= 30s)
    if approx_bounds is None and (total_dur <= 45.0 or (T * total_chars) <= 12_000_000):
        for sp in _align_block(log_probs, 0.0, frame_sec, alignable_entries, vocab, blank_id):
            span_by_idx[sp.word_idx] = sp
        return span_by_idx, prepared_metas

    # 2. If approx_bounds is missing for very long Master Audio (>45s, >12M DP cells),
    # compute coarse per-word frame anchors via greedy CTC string matching!
    if approx_bounds is None:
        greedy_ids = log_probs.argmax(dim=-1).tolist()
        g_chars: list[str] = []
        g_frames: list[int] = []
        prev_g = -1
        for fi, cid in enumerate(greedy_ids):
            if cid != blank_id and cid != prev_g:
                ch = id_to_char.get(cid, "")
                if ch and ch not in {"<pad>", "</s>", "<unk>"}:
                    g_chars.append(ch)
                    g_frames.append(fi)
            prev_g = cid

        s_chars: list[str] = []
        word_char_mid: list[int] = []
        for idx, _rw, chs, _ok, _meta in prepared:
            s_start = len(s_chars)
            s_chars.extend(chs)
            word_char_mid.append((s_start + len(s_chars)) // 2)

        sm = difflib.SequenceMatcher(None, s_chars, g_chars, autojunk=False)
        char_to_frame: dict[int, int] = {}
        for blk in sm.get_matching_blocks():
            if blk.size < 4:
                continue
            for off in range(blk.size):
                char_to_frame[blk.a + off] = g_frames[blk.b + off]

        anchored_keys = sorted(char_to_frame.keys())
        est_bounds: list[tuple[float, float]] = []
        for wi in range(len(prepared)):
            cpos = word_char_mid[wi]
            f_est = char_to_frame.get(cpos)
            if f_est is None and anchored_keys:
                import bisect

                bi = bisect.bisect_left(anchored_keys, cpos)
                if bi == 0:
                    f_est = char_to_frame[anchored_keys[0]]
                elif bi >= len(anchored_keys):
                    f_est = char_to_frame[anchored_keys[-1]]
                else:
                    k0, k1 = anchored_keys[bi - 1], anchored_keys[bi]
                    f0, f1 = char_to_frame[k0], char_to_frame[k1]
                    frac = (cpos - k0) / float(max(1, k1 - k0))
                    f_est = int(round(f0 + frac * (f1 - f0)))
            t_est = (f_est * frame_sec) if f_est is not None else (total_dur * (wi / float(max(1, len(prepared)))))
            est_bounds.append((max(0.0, t_est - 0.12), min(total_dur, t_est + 0.25)))
        approx_bounds = est_bounds

    # 3. Partition into blocks only around unalignable tokens or long-audio pause boundaries
    blocks: list[list[tuple[int, str, list[str], dict[str, Any]]]] = []
    cur_blk: list[tuple[int, str, list[str], dict[str, Any]]] = []
    single_shot_ok = total_dur <= 30.0
    for idx, rw, chs, ok, meta in prepared:
        if not ok:
            if cur_blk:
                blocks.append(cur_blk)
                cur_blk = []
            continue
        cur_blk.append((idx, rw, chs, meta))
        if not single_shot_ok and len(cur_blk) >= 28 and idx + 1 < len(approx_bounds):
            gap_nxt = approx_bounds[idx + 1][0] - approx_bounds[idx][1]
            has_punct = bool(re.search(r"[,.;:!?—–]$", str(rw).strip()))
            if gap_nxt >= 0.12 or has_punct or len(cur_blk) >= 48:
                blocks.append(cur_blk)
                cur_blk = []
    if cur_blk:
        blocks.append(cur_blk)

    if len(blocks) == 1 and len(blocks[0]) == len(raw_words) and total_dur <= 45.0:
        for sp in _align_block(log_probs, 0.0, frame_sec, blocks[0], vocab, blank_id):
            span_by_idx[sp.word_idx] = sp
        return span_by_idx, prepared_metas

    prev_blk_end_f = 0
    for blk in blocks:
        first_wi = blk[0][0]
        last_wi = blk[-1][0]
        approx_s = approx_bounds[first_wi][0]
        approx_e = approx_bounds[last_wi][1]
        left_pad = 0.25 if (first_wi > 0 and not prepared[first_wi - 1][3]) else 0.90
        right_pad = 0.25 if (last_wi + 1 < len(prepared)) else 1.20
        if first_wi == 0:
            left_pad = max(left_pad, approx_s + 0.05)
        t0 = max(prev_blk_end_f * frame_sec, approx_s - left_pad)
        if last_wi + 1 < len(approx_bounds) and approx_bounds[last_wi + 1][0] > approx_e:
            nxt_s = approx_bounds[last_wi + 1][0]
            t1 = min(total_dur, max(approx_e + 0.25, min(approx_e + right_pad, nxt_s + 0.25)))
        else:
            t1 = min(total_dur, approx_e + right_pad)

        f0 = max(prev_blk_end_f, min(T - 1, int(round(t0 / frame_sec))))
        f1 = min(T, max(f0 + 1, int(round(t1 / frame_sec))))
        blk_chars = sum(len(x[2]) for x in blk)
        if f1 - f0 < blk_chars + 2:
            f0 = max(prev_blk_end_f, max(0, int(round((approx_s - 0.5) / frame_sec))))
            f1 = min(T, max(f0 + blk_chars + 6, f1))

        aligned_spans = _align_block(log_probs[f0:f1], f0 * frame_sec, frame_sec, blk, vocab, blank_id)
        for sp in aligned_spans:
            span_by_idx[sp.word_idx] = sp
        if aligned_spans:
            prev_blk_end_f = max(prev_blk_end_f, min(T, int(round(aligned_spans[-1].end_sec / frame_sec))))
    return span_by_idx, prepared_metas


def _extract_greedy_islands(
    log_probs: Any,
    frame_sec: float,
    id_to_char: dict[int, str],
    blank_id: int,
    *,
    max_blank_bridge_frames: int = 5,
) -> list[dict[str, Any]]:
    T = int(log_probs.shape[0])
    greedy = log_probs.argmax(dim=-1).tolist()
    probs = log_probs.exp()
    groups: list[list[tuple[int, str, float]]] = []
    cur: list[tuple[int, str, float]] = []
    for f_i, cid in enumerate(greedy):
        if cid != blank_id:
            if cur and (f_i - cur[-1][0]) > max_blank_bridge_frames:
                groups.append(cur)
                cur = []
            cur.append((f_i, id_to_char.get(cid, ""), float(probs[f_i, cid])))
    if cur:
        groups.append(cur)

    islands: list[dict[str, Any]] = []
    for idx, grp in enumerate(groups):
        f_s = grp[0][0]
        f_e = grp[-1][0] + 1
        pre_bl = (f_s - (groups[idx - 1][-1][0] + 1)) * frame_sec if idx > 0 else f_s * frame_sec
        post_bl = (groups[idx + 1][0][0] - f_e) * frame_sec if idx + 1 < len(groups) else (T - f_e) * frame_sec
        islands.append({
            "startSec": round(f_s * frame_sec, 3),
            "endSec": round(f_e * frame_sec, 3),
            "durSec": round((f_e - f_s) * frame_sec, 3),
            "preBlankSec": round(pre_bl, 3),
            "postBlankSec": round(post_bl, 3),
            "text": "".join(x[1] for x in grp),
            "meanProb": float(sum(x[2] for x in grp) / max(1, len(grp))),
            "nFrames": len(grp),
        })
    return islands


def _greedy_text_in_window(
    log_probs: Any,
    frame_sec: float,
    id_to_char: dict[int, str],
    blank_id: int,
    t0: float,
    t1: float,
) -> tuple[str, float]:
    T = int(log_probs.shape[0])
    f0 = max(0, int(round(t0 / frame_sec)))
    f1 = min(T, int(round(t1 / frame_sec)) + 1)
    if f1 <= f0:
        return "", 0.0
    sub = log_probs[f0:f1]
    greedy = sub.argmax(dim=-1).tolist()
    probs = sub.exp()
    chars: list[str] = []
    p_vals: list[float] = []
    prev_cid = -1
    for i, cid in enumerate(greedy):
        if cid != blank_id:
            if cid != prev_cid:
                ch = id_to_char.get(cid, "")
                if ch and ch not in {"<pad>", "</s>", "<unk>"}:
                    chars.append(ch)
                    p_vals.append(float(probs[i, cid]))
        prev_cid = cid
    return "".join(chars), (sum(p_vals) / len(p_vals)) if p_vals else 0.0


def _reconstruct_word_tokens(raw_words: list[str], delims: list[str]) -> list[str]:
    """Attach trailing/leading delimiters identically to Whisper `word` strings for QC."""
    tokens: list[str] = []
    for i, w in enumerate(raw_words):
        trail = delims[i + 1] if (i + 1 < len(delims)) else ""
        # Keep immediate punctuation attached to word, drop trailing whitespace
        punct_only = trail.rstrip()
        prefix = " " if i > 0 else ""
        tokens.append(f"{prefix}{w}{punct_only}")
    return tokens


def align_script_words_for_audio(
    mono: np.ndarray,
    sample_rate: int,
    text: str,
    *,
    language: str | None = None,
    models_dir: str | None = None,
    pronunciation_mapping: list[dict[str, Any]] | None = None,
    approx_bounds: list[tuple[float, float]] | None = None,
) -> dict[str, Any] | None:
    """Align `text` purely using MMS-300M CTC + num2words + uroman (0% Whisper).

    Returns `{words, span_by_idx, prepared_metas, src_words, delims, log_probs,
    frame_sec, vocab, id_to_char, blank_id, env, timingMs}` or None.
    """
    t0 = time.perf_counter()
    if mono is None or mono.size == 0 or sample_rate <= 0 or not text or not text.strip():
        return None

    em_res = compute_emissions(mono, sample_rate, models_dir=models_dir)
    if em_res is None:
        return None
    log_probs, frame_sec, vocab, id_to_char, blank_id = em_res
    env = _compute_wave_envelope_10ms(mono, sample_rate)
    if env is None:
        return None

    from .audio_quality import clean_word, tokenize_text_with_delimiters

    src_words, delims = tokenize_text_with_delimiters(text)
    if not src_words:
        return None

    span_by_idx, metas = _build_word_level_spans(
        log_probs,
        frame_sec,
        vocab,
        id_to_char,
        src_words,
        approx_bounds,
        language,
        blank_id,
        delimiters=delims,
        pronunciation_mapping=pronunciation_mapping,
    )
    if not span_by_idx:
        return None

    dur = env["duration_sec"]
    display_toks = _reconstruct_word_tokens(src_words, delims)
    split_body_end_by_src: dict[int, float] = {}

    # Detect split body ends before refining word bounds so detached suffixes stay outside word end
    for pos_k, s_i in enumerate(sorted(span_by_idx.keys())):
        sp = span_by_idx[s_i]
        if sp.mean_prob < 0.15:
            continue
        if sp.max_gap_sec >= 0.22:
            sil_sec = _longest_silence_in_window(env, sp.gap_start_sec, sp.gap_end_sec)
            if sil_sec >= 0.14 and len(sp.gap_right_chars) <= len(sp.gap_left_chars):
                split_body_end_by_src[s_i] = _trim_word_end_before_silence(
                    env, sp.start_sec, sp.left_body_end_sec
                )

    words_out: list[dict[str, Any]] = []
    prev_e = 0.0
    for i, rw in enumerate(src_words):
        sp = span_by_idx.get(i)
        if sp is not None:
            target_end = split_body_end_by_src.get(i, sp.end_sec)
            nxt_sp = span_by_idx.get(i + 1)
            next_s = nxt_sp.start_sec if nxt_sp is not None else min(dur, target_end + 0.16)
            min_b = max(prev_e, sp.start_sec - 0.12)
            max_b = min(dur, target_end if i in split_body_end_by_src else next_s)
            if i in split_body_end_by_src:
                ref_s, _ = _refine_word_acoustic_bounds(sp.start_sec, target_end, min_b, target_end, env)
                ref_e = target_end
            else:
                ref_s, ref_e = _refine_word_acoustic_bounds(sp.start_sec, target_end, min_b, max_b, env)
            prob = round(float(sp.mean_prob), 4)
        else:
            # Unalignable symbol token interpolated monotonically between neighbors
            nxt_sp = next((span_by_idx[k] for k in range(i + 1, len(src_words)) if k in span_by_idx), None)
            ref_s = round(prev_e, 3)
            ref_e = round(nxt_sp.start_sec if nxt_sp is not None else min(dur, ref_s + 0.15), 3)
            if ref_e <= ref_s:
                ref_e = round(min(dur, ref_s + 0.05), 3)
            prob = 0.99

        if ref_s < prev_e:
            ref_s = round(prev_e, 3)
        if ref_e <= ref_s + 0.02:
            ref_e = round(min(dur, ref_s + 0.02), 3)

        words_out.append({
            "word": display_toks[i],
            "startSec": round(ref_s, 3),
            "endSec": round(ref_e, 3),
            "probability": prob,
            "tokenSource": "ctc_aligner",
            "_clean": clean_word(rw),
        })
        prev_e = ref_e

    return {
        "words": words_out,
        "span_by_idx": span_by_idx,
        "prepared_metas": metas,
        "src_words": src_words,
        "delims": delims,
        "split_body_end_by_src": split_body_end_by_src,
        "log_probs": log_probs,
        "frame_sec": frame_sec,
        "vocab": vocab,
        "id_to_char": id_to_char,
        "blank_id": blank_id,
        "env": env,
        "timingMs": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def _first_word_onset_is_usable(
    sp0: CtcCharSpan,
    t0: float,
    metas: list[dict[str, Any]],
    first_idx: int,
    env: dict[str, Any],
) -> bool:
    """True when `t0` is a reliable speech onset (including spelled leading numbers)."""
    if sp0.mean_prob >= 0.35:
        return True
    first_is_num = first_idx < len(metas) and bool(metas[first_idx].get("is_numeric"))
    if not first_is_num or t0 < 0.30:
        return False
    hop_sec = float(env["hop_sec"])
    f0 = max(0, int(round(t0 / hop_sec)))
    f1 = min(int(env["n_frames"]), int(round(min(env["duration_sec"], t0 + 0.35) / hop_sec)) + 1)
    if f1 <= f0:
        return False
    win_pk = float(np.max(env["f_rms"][f0:f1]))
    if win_pk < 0.03:
        return False
    pre_f0 = max(0, int(round(max(0.0, t0 - 0.06) / hop_sec)))
    pre_f1 = min(f0, int(round(max(0.0, t0 - float(env["win_sec"])) / hop_sec)))
    if pre_f1 > pre_f0:
        pre_rms = float(np.max(env["f_rms"][pre_f0:pre_f1]))
        if pre_rms >= 0.03 and pre_rms >= 0.65 * win_pk:
            return False
    return True


def trim_leading_nonspeech_with_ctc(
    mono: np.ndarray,
    sample_rate: int,
    aligned: dict[str, Any],
    *,
    target_pad_sec: float = 0.14,
    min_trim_sec: float = 0.18,
) -> tuple[np.ndarray, float]:
    """Trim leading silence / sub-bass thump rumble safely using CTC word-0 onset."""
    if mono is None or mono.size == 0 or sample_rate <= 0 or not aligned:
        return mono, 0.0

    span_by_idx: dict[int, CtcCharSpan] = aligned.get("span_by_idx") or {}
    words_out: list[dict[str, Any]] = aligned.get("words") or []
    metas: list[dict[str, Any]] = aligned.get("prepared_metas") or []
    env: dict[str, Any] | None = aligned.get("env")
    log_probs = aligned.get("log_probs")
    frame_sec = float(aligned.get("frame_sec") or 0.02)
    id_to_char = aligned.get("id_to_char") or {}
    blank_id = int(aligned.get("blank_id") or 0)

    if not span_by_idx or not env or log_probs is None:
        return mono, 0.0

    first_idx = min(span_by_idx.keys())
    sp0 = span_by_idx[first_idx]
    w0 = words_out[first_idx] if first_idx < len(words_out) else None
    t0 = float(w0["startSec"]) if w0 is not None else float(sp0.start_sec)
    if t0 < (target_pad_sec + min_trim_sec) or not _first_word_onset_is_usable(sp0, t0, metas, first_idx, env):
        return mono, 0.0

    pre_end = max(0.02, t0 - 0.08)
    pre_g, pre_gp = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, 0.0, pre_end)
    if len(pre_g) >= 2 or (len(pre_g) == 1 and pre_gp >= 0.45):
        return mono, 0.0

    pre_seg = mono[: max(1, int(round(pre_end * sample_rate)))]
    pre_pk = float(np.max(np.abs(pre_seg)))
    if pre_pk >= 0.06 and pre_seg.size >= 64:
        win50 = max(1, int(round(0.050 * sample_rate)))
        hop50 = max(1, int(round(0.025 * sample_rate)))
        if pre_seg.size >= win50:
            w_frames = np.lib.stride_tricks.sliding_window_view(pre_seg, win50)[::hop50]
            rms_50 = np.sqrt(np.mean(np.square(w_frames, dtype=np.float32), axis=1))
            pre_rms_50_max = float(np.max(rms_50))
            loud_frac = float(np.mean(rms_50 >= 0.012)) if rms_50.size > 0 else 0.0
        else:
            pre_rms_50_max = float(np.sqrt(np.mean(np.square(pre_seg, dtype=np.float32))))
            loud_frac = 1.0 if pre_rms_50_max >= 0.012 else 0.0
        spec = np.abs(np.fft.rfft(pre_seg * np.hanning(pre_seg.size))) ** 2
        freqs = np.fft.rfftfreq(pre_seg.size, d=1.0 / float(sample_rate))
        e_above_500 = float(spec[freqs >= 500.0].sum() / (spec.sum() + 1e-12))
        is_brief_nonspeech_click = (
            pre_g == ""
            and loud_frac <= 0.30
            and _longest_silence_in_window(env, 0.0, t0) >= 0.30
        )
        if e_above_500 >= 0.05 and (
            pre_pk >= 0.12
            or pre_rms_50_max >= 0.042
            or (pre_rms_50_max >= 0.012 and not is_brief_nonspeech_click)
        ):
            return mono, 0.0

    hop_sec = float(env["hop_sec"])
    f_lo = max(0, int(round(max(0.0, t0 - 0.18) / hop_sec)))
    f_hi = min(int(env["n_frames"]) - 1, int(round(max(0.0, t0 - 0.10) / hop_sec)))
    if f_hi >= f_lo:
        best_f = f_lo + int(np.argmin(env["f_rms"][f_lo : f_hi + 1]))
    else:
        best_f = max(0, int(round((t0 - target_pad_sec) / hop_sec)))
    best_cut_sec = best_f * hop_sec
    if best_cut_sec < min_trim_sec:
        return mono, 0.0

    cut_idx = int(round(best_cut_sec * sample_rate))
    if cut_idx <= 0 or cut_idx >= mono.size - int(0.10 * sample_rate):
        return mono, 0.0

    trimmed = np.ascontiguousarray(mono[cut_idx:], dtype=np.float32).copy()
    fade_len = min(trimmed.size // 4, max(1, int(round(0.015 * sample_rate))))
    if fade_len > 1:
        fade = 0.5 * (1.0 - np.cos(np.pi * np.arange(fade_len, dtype=np.float32) / float(fade_len)))
        trimmed[:fade_len] *= fade
    return trimmed, round(cut_idx / float(sample_rate), 3)


def validate_chunk_ctc_only(
    mono: np.ndarray,
    sample_rate: int,
    text: str,
    *,
    language: str | None = None,
    models_dir: str | None = None,
    pronunciation_mapping: list[dict[str, Any]] | None = None,
    precomputed: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Run Pure-CTC Post-QC on a synthesized TTS chunk (0% Whisper)."""
    t0 = time.perf_counter()
    aligned = precomputed or align_script_words_for_audio(
        mono,
        sample_rate,
        text,
        language=language,
        models_dir=models_dir,
        pronunciation_mapping=pronunciation_mapping,
    )
    if aligned is None:
        return None

    from .audio_quality import clean_word

    span_by_idx: dict[int, CtcCharSpan] = aligned["span_by_idx"]
    metas: list[dict[str, Any]] = aligned["prepared_metas"]
    src_words: list[str] = aligned["src_words"]
    delims: list[str] = aligned["delims"]
    split_body_end_by_src: dict[int, float] = aligned["split_body_end_by_src"]
    words_out: list[dict[str, Any]] = aligned["words"]
    log_probs = aligned["log_probs"]
    frame_sec: float = aligned["frame_sec"]
    vocab: dict[str, int] = aligned["vocab"]
    id_to_char: dict[int, str] = aligned["id_to_char"]
    blank_id: int = aligned["blank_id"]
    env: dict[str, Any] = aligned["env"]
    src_clean = [clean_word(w) for w in src_words]

    greedy_islands = _extract_greedy_islands(log_probs, frame_sec, id_to_char, blank_id)
    issues: list[dict[str, Any]] = []
    flagged_times: list[float] = []

    def _already_flagged(ts: float) -> bool:
        return any(abs(ts - ft) < 0.30 for ft in flagged_times)

    lang_short = str(language or "").split("-", 1)[0].lower().strip()
    is_cjk_or_thai = lang_short in {"zh", "ja", "ko", "th"}
    sorted_indices = sorted(span_by_idx.keys())

    # --- Rule 0: Leading-edge stray speech or untrimmed leading pause / sub-bass thump ---
    if sorted_indices:
        first_idx = sorted_indices[0]
        sp0 = span_by_idx[first_idx]
        w0 = words_out[first_idx] if first_idx < len(words_out) else None
        t0 = float(w0["startSec"]) if w0 is not None else float(sp0.start_sec)
        if t0 >= 0.30 and _first_word_onset_is_usable(sp0, t0, metas, first_idx, env):
            raw_first = src_words[first_idx].strip(" ,.;:!?\"'()") or src_clean[first_idx]
            # Vowel-onset English letter names (e.g. 'H', 'F', 'L', 'M', 'N', 'R', 'S', 'X')
            # align their single CTC character to the trailing consonant; walk left across their own voiced speech.
            if len(sp0.chars) == 1 and raw_first.upper() in {"H", "F", "L", "M", "N", "R", "S", "X"}:
                hop_l = float(env["hop_sec"])
                f_cur = max(0, min(int(env["n_frames"]) - 1, int(round(t0 / hop_l))))
                f_min_l = max(0, f_cur - int(round(0.28 / hop_l)))
                f_rms_l = env["f_rms"]
                f_zcr_l = env["f_zcr"]
                best_l = f_cur
                gap_run = 0
                max_gap_f = max(1, int(round(0.05 / hop_l)))
                while f_cur > f_min_l:
                    f_cur -= 1
                    if float(f_rms_l[f_cur]) >= 0.015 or (float(f_rms_l[f_cur]) >= 0.008 and float(f_zcr_l[f_cur]) >= 0.25):
                        best_l = f_cur
                        gap_run = 0
                    else:
                        gap_run += 1
                        if gap_run > max_gap_f:
                            break
                if best_l * hop_l < t0:
                    t0 = round(best_l * hop_l, 3)
            pre_end = max(0.02, t0 - 0.06)
            pre_g, pre_gp = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, 0.0, pre_end)
            pre_pk, _pre_zcr, _pre_hf = _wave_peak_and_sibilant(env, 0.0, pre_end)
            sil_before = _longest_silence_in_window(env, 0.0, t0)
            if len(pre_g) >= 2 and pre_gp >= 0.60 and pre_pk >= 0.032:
                flagged_times.append(0.0)
                issues.append({
                    "severity": "warning",
                    "code": "SUSPECTED_STUTTER",
                    "message": (
                        f'Nghi vấn âm thừa / tạp âm "{pre_g}" trước từ đầu tiên "{raw_first}" '
                        f'— khoảng 00:00.0. Vui lòng nghe lại.'
                    ),
                    "words": [src_clean[first_idx] or raw_first.lower()],
                    "timeRange": [0.0, round(pre_end, 3)],
                    "sourceExcerpt": raw_first,
                    "asrRawExcerpt": pre_g,
                    "asrNormalizedExcerpt": pre_g,
                    "tokenSource": "ctc_aligner",
                    "ctcDetected": True,
                    "evidence": f"ctc_leading_artifact greedy='{pre_g}' p={pre_gp:.2f} pk={pre_pk:.3f}",
                })
            elif (
                (t0 >= 0.50 and (sil_before >= 0.40 or pre_pk >= 0.20))
                or (t0 >= 0.42 and pre_pk >= 0.50 and sil_before >= 0.14)
            ):
                flagged_times.append(0.0)
                issues.append({
                    "severity": "warning",
                    "code": "ABNORMAL_PAUSE",
                    "message": (
                        f'Khoảng nghỉ đầu câu bất thường trước từ "{raw_first}" ({t0:.2f}s) '
                        f'— khoảng 00:00.0. Vui lòng nghe lại.'
                    ),
                    "words": [src_clean[first_idx] or raw_first.lower()],
                    "timeRange": [0.0, round(t0, 3)],
                    "sourceExcerpt": raw_first,
                    "asrRawExcerpt": "",
                    "asrNormalizedExcerpt": "",
                    "tokenSource": "ctc_aligner",
                    "ctcDetected": True,
                    "evidence": f"ctc_leading_pause first_word='{raw_first}' start={t0:.3f}s sil={sil_before:.3f}s pre_pk={pre_pk:.3f}",
                })

    # --- Rule 1: Intra-word CTC split across real silence (detached coda or cut onset) ---
    for pos_k, s_i in enumerate(sorted_indices):
        sp = span_by_idx[s_i]
        # Skip expanded numbers / hyphenated non-range number compounds whose internal pauses are natural or handled by Rule 6
        if s_i < len(metas) and (metas[s_i].get("hyphen_non_range") is not None or metas[s_i].get("is_numeric")):
            continue
        # Let genuinely omitted low-probability words stretched across silence fall through to Rule 4
        if sp.mean_prob < 0.15:
            continue
        if sp.max_gap_sec < 0.22:
            continue
        sil_sec = _longest_silence_in_window(env, sp.gap_start_sec, sp.gap_end_sec)
        if sil_sec < 0.14:
            continue

        left_len = len(sp.gap_left_chars)
        right_len = len(sp.gap_right_chars)
        # Single voiceless onset consonants (e.g. 's|pacex', 's|tep', 's|naps') naturally contain ~0.18-0.25s
        # pre-stop/nasal closure gaps; only flag when the split pause clearly exceeds natural articulation.
        if left_len == 1 and sp.gap_left_chars in {"s", "z", "f", "h", "t", "p", "k"}:
            if sp.max_gap_sec < 0.30 or sil_sec < 0.25:
                continue

        if len(sp.char_probs) >= left_len + right_len and left_len > 0 and right_len > 0:
            left_max_p = max(sp.char_probs[:left_len])
            right_max_p = max(sp.char_probs[-right_len:])
            if min(left_max_p, right_max_p) < 0.25:
                continue
        if right_len <= 2 and sp.gap_right_chars and sp.gap_right_chars[0] in "aeiou" and sp.gap_left_chars and sp.gap_left_chars[-1] in "aeiou" and sil_sec < 0.25:
            continue

        prev_span = span_by_idx.get(sorted_indices[pos_k - 1]) if pos_k > 0 else None
        has_punct_before = bool(s_i < len(delims) and re.search(r"[,.;:!?—–-]", delims[s_i]))
        is_stolen_from_prev = bool(
            len(sp.gap_left_chars) == 1
            and prev_span is not None
            and (sp.start_sec - prev_span.end_sec) < 0.08
            and _longest_silence_in_window(env, prev_span.end_sec, sp.start_sec) < 0.10
            and (has_punct_before or sp.gap_left_chars in "aeiou")
        )
        next_span = span_by_idx.get(sorted_indices[pos_k + 1]) if pos_k + 1 < len(sorted_indices) else None
        is_stolen_from_next = bool(
            len(sp.gap_right_chars) == 1
            and next_span is not None
            and (next_span.start_sec - sp.right_tail_end_sec) < 0.08
            and _longest_silence_in_window(env, sp.right_tail_end_sec, next_span.start_sec) < 0.10
        )
        if is_stolen_from_prev or is_stolen_from_next:
            continue
        if right_len <= left_len:
            det_t0 = max(0.0, sp.right_tail_start_sec - 0.10)
            det_t1 = min(env["duration_sec"], sp.right_tail_end_sec + 0.14)
            det_label = sp.gap_right_chars
            anchor_ts = sp.right_tail_start_sec
        else:
            det_t0 = max(0.0, sp.start_sec - 0.08)
            det_t1 = min(env["duration_sec"], sp.left_body_end_sec + 0.08)
            det_label = sp.gap_left_chars
            anchor_ts = sp.start_sec

        pk, _mz, hf_ratio = _wave_peak_and_sibilant(env, det_t0, det_t1)
        if pk < 0.025:
            continue

        raw_disp = src_words[s_i].strip(" ,.;:!?\"'()") or src_clean[s_i]
        ts_str = _format_ts(anchor_ts)
        if not _already_flagged(anchor_ts):
            flagged_times.append(anchor_ts)
            if len(det_label) <= 2 and det_label in {"s", "z", "sh", "ch", "t", "d", "k", "p"}:
                msg = (
                    f'Nghi vấn tách âm cuối / vấp âm "{det_label}" sau từ "{raw_disp}" '
                    f'(nghỉ rời {sp.max_gap_sec:.2f}s) — khoảng {ts_str}. Vui lòng nghe lại.'
                )
            else:
                msg = (
                    f'Nghi vấn vấp âm / tách từ "{raw_disp}" ({sp.gap_left_chars} | {sp.gap_right_chars}, '
                    f'nghỉ {sp.max_gap_sec:.2f}s) — khoảng {ts_str}. Vui lòng nghe lại.'
                )
            issues.append({
                "severity": "warning",
                "code": "SUSPECTED_STUTTER",
                "message": msg,
                "words": [src_clean[s_i] or raw_disp.lower()],
                "timeRange": [round(min(sp.gap_start_sec, det_t0), 3), round(max(anchor_ts + 0.12, det_t1), 3)],
                "sourceExcerpt": raw_disp,
                "asrRawExcerpt": f"{sp.gap_left_chars} ... {sp.gap_right_chars}",
                "asrNormalizedExcerpt": f"{sp.gap_left_chars} {sp.gap_right_chars}",
                "tokenSource": "ctc_aligner",
                "ctcDetected": True,
                "evidence": (
                    f"ctc_intra_word_split chars='{sp.gap_left_chars}|{sp.gap_right_chars}' "
                    f"ctc_gap={sp.max_gap_sec:.3f}s wave_sil={sil_sec:.3f}s det_pk={pk:.3f} hf={hf_ratio:.2f}"
                ),
            })

    # --- Rule 6: Hyphenated non-range number read with intrusive "to" ('46-80' -> '46 to 80') ---
    if lang_short in {"", "en"}:
        for s_i in sorted_indices:
            if s_i >= len(metas) or not metas[s_i].get("hyphen_non_range") or s_i not in span_by_idx:
                continue
            sp = span_by_idx[s_i]
            if not sp.hyphen_gap_bounds:
                continue
            g0, g1 = sp.hyphen_gap_bounds
            if g1 - g0 < 0.06:
                continue
            mid_txt, mid_p = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, g0 - 0.03, g1 + 0.03)
            if mid_txt in {"to", "tu", "too", "t"} and mid_p >= 0.55 and not _already_flagged(g0):
                raw_disp = src_words[s_i].strip(" ,.;:!?\"'()") or src_clean[s_i]
                flagged_times.append(g0)
                issues.append({
                    "severity": "warning",
                    "code": "EXTRA_WORD",
                    "hyphenNumberToMisread": True,
                    "message": (
                        f'Nghi vấn đọc nhầm dấu "-" thành "to" tại "{raw_disp}" '
                        f'(CTC nghe thành "{mid_txt}") — khoảng {_format_ts(g0)}. Vui lòng nghe lại.'
                    ),
                    "words": ["to"],
                    "timeRange": [round(g0, 3), round(g1, 3)],
                    "sourceExcerpt": raw_disp,
                    "asrRawExcerpt": mid_txt,
                    "asrNormalizedExcerpt": mid_txt,
                    "tokenSource": "ctc_aligner",
                    "ctcDetected": True,
                    "evidence": f"ctc_hyphen_number_to_misread token='{raw_disp}' greedy='{mid_txt}' p={mid_p:.2f}",
                })

    # --- Rule 6b: Repeated currency word inside numeric currency span (e.g. '$8,000 dollars and dollars') ---
    if lang_short in {"", "en"}:
        _cur_rep_re = re.compile(
            r"(?:d(?:o?l+a?r|ls)s?.{0,10}d(?:o?l+a?r|ls)s?"
            r"|eur+os?.{0,10}eur+os?"
            r"|pounds?.{0,10}pounds?)"
        )
        for s_i in sorted_indices:
            if s_i >= len(metas) or not metas[s_i].get("is_numeric") or s_i not in span_by_idx:
                continue
            raw_cur = src_words[s_i].strip(" ,.;:!?\"'()") or ""
            if not raw_cur or raw_cur[0] not in _CURRENCY_NAMES:
                continue
            sp = span_by_idx[s_i]
            if sp.mean_prob >= 0.35 or _already_flagged(sp.start_sec):
                continue
            win_lo = max(0.0, sp.start_sec - 0.02)
            win_hi = min(env["duration_sec"], sp.end_sec + 0.35)
            if win_hi <= win_lo + 0.20:
                continue
            g_cur, gp_cur = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, win_lo, win_hi)
            m_cur = _cur_rep_re.search(g_cur) if g_cur else None
            if m_cur and gp_cur >= 0.40:
                flagged_times.append(sp.start_sec)
                issues.append({
                    "severity": "warning",
                    "code": "REPEATED_WORD",
                    "message": (
                        f'Nghi vấn lặp đơn vị tiền tệ tại "{raw_cur}" '
                        f'(CTC nghe thành "{m_cur.group(0)}") — khoảng {_format_ts(sp.start_sec)}. Vui lòng nghe lại.'
                    ),
                    "words": [src_clean[s_i] or raw_cur.lower()],
                    "timeRange": [round(sp.start_sec, 3), round(win_hi, 3)],
                    "sourceExcerpt": raw_cur,
                    "asrRawExcerpt": m_cur.group(0),
                    "asrNormalizedExcerpt": m_cur.group(0),
                    "tokenSource": "ctc_aligner",
                    "ctcDetected": True,
                    "evidence": f"ctc_currency_repeat token='{raw_cur}' match='{m_cur.group(0)}' greedy='{g_cur}' p={gp_cur:.2f} mp={sp.mean_prob:.3f}",
                })

    # --- Rule 2 & Rule 5: Inter-word orphan CTC islands & repeated word echoes ---
    all_span_intervals = [
        (sp.start_sec, split_body_end_by_src.get(sp.word_idx, sp.end_sec), sp.word_idx)
        for sp in span_by_idx.values()
    ]
    for isl_idx, isl in enumerate(greedy_islands):
        if isl_idx == 0 or isl_idx == len(greedy_islands) - 1:
            continue
        if isl["preBlankSec"] < 0.16 or isl["postBlankSec"] < 0.18:
            continue
        t0_i, t1_i = isl["startSec"], isl["endSec"]
        if _already_flagged(t0_i):
            continue

        def _is_ordered_subseq(sub: str, full: str) -> bool:
            it = iter(full)
            return all(ch in it for ch in sub)

        overlaps_word = any(
            min(t1_i, we) - max(t0_i, ws) > 0.0
            and (
                len(isl["text"]) > 2
                or (
                    w_idx not in split_body_end_by_src
                    and w_idx in span_by_idx
                    and _is_ordered_subseq(isl["text"].lower(), "".join(span_by_idx[w_idx].chars).lower())
                )
            )
            for ws, we, w_idx in all_span_intervals
        )
        if overlaps_word:
            continue

        req_prob = 0.70 if isl["nFrames"] == 1 else 0.48
        if isl["meanProb"] < req_prob:
            continue

        if (isl["text"] in _STANDALONE_SHORT_WORDS or len(isl["text"]) <= 2) and any(
            src_clean[idx] == isl["text"]
            and idx in span_by_idx
            and abs(span_by_idx[idx].start_sec - t0_i) <= 0.12
            for idx in range(len(src_words))
        ):
            continue

        w_pre_sil = _longest_silence_in_window(env, t0_i - isl["preBlankSec"], t0_i - 0.02)
        w_post_sil = _longest_silence_in_window(env, t1_i + 0.02, t1_i + isl["postBlankSec"])
        if w_pre_sil < 0.13 or w_post_sil < 0.14:
            continue

        pk_i, _zi, hf_i = _wave_peak_and_sibilant(env, t0_i - 0.08, t1_i + 0.14)
        if pk_i < 0.032:
            continue

        nearest_si = min(
            sorted_indices,
            key=lambda idx: min(abs(span_by_idx[idx].end_sec - t0_i), abs(span_by_idx[idx].start_sec - t1_i)),
            default=0,
        )
        raw_near = src_words[nearest_si].strip(" ,.;:!?\"'()") if nearest_si < len(src_words) else isl["text"]
        if len(isl["text"]) == 1:
            near_hyphen_hit = False
            for idx_h in sorted_indices:
                sph = span_by_idx[idx_h]
                if min(abs(sph.end_sec - t0_i), abs(sph.start_sec - t1_i)) <= 0.12 or (sph.start_sec <= t1_i and sph.end_sec >= t0_i):
                    raw_h = src_words[idx_h].strip(" ,.;:!?\"'()")
                    hyphen_parts = [p for p in re.split(r"[-–—]+", raw_h.lower()) if p]
                    if len(hyphen_parts) >= 2 and isl["text"] in hyphen_parts:
                        near_hyphen_hit = True
                        break
            if near_hyphen_hit:
                continue
        if (
            isl["text"] in {"s", "z"}
            and nearest_si < len(src_clean)
            and src_clean[nearest_si].endswith(("s", "z", "x"))
            and (nearest_si + 1 < len(delims) and re.search(r"[.,;:!?]", delims[nearest_si + 1]))
            and pk_i < 0.22
            and w_pre_sil < 0.18
        ):
            continue
        near_chars = "".join(span_by_idx[nearest_si].chars) if nearest_si in span_by_idx else ""
        dedup_isl = re.sub(r"(.)\1+", r"\1", isl["text"])
        dedup_near = re.sub(r"(.)\1+", r"\1", near_chars)
        is_repeat = bool(
            len(isl["text"]) >= 4
            and isl["meanProb"] >= 0.65
            and near_chars
            and difflib.SequenceMatcher(None, dedup_isl, dedup_near).ratio() >= 0.72
        )
        flagged_times.append(t0_i)
        ts_str = _format_ts(t0_i)
        if is_repeat:
            issues.append({
                "severity": "warning",
                "code": "REPEATED_WORD",
                "message": f'Nghi vấn lặp từ "{raw_near}" — khoảng {ts_str}. Vui lòng nghe lại.',
                "words": [src_clean[nearest_si] if nearest_si < len(src_clean) else isl["text"]],
                "timeRange": [round(max(0.0, t0_i - 0.04), 3), round(min(env["duration_sec"], t1_i + 0.08), 3)],
                "sourceExcerpt": raw_near,
                "asrRawExcerpt": isl["text"],
                "asrNormalizedExcerpt": isl["text"],
                "tokenSource": "ctc_aligner",
                "ctcDetected": True,
                "evidence": f"ctc_repeated_word island='{isl['text']}' near='{raw_near}' mp={isl['meanProb']:.2f}",
            })
        else:
            issues.append({
                "severity": "warning",
                "code": "SUSPECTED_STUTTER",
                "message": (
                    f'Nghi vấn âm thừa / vấp âm rời "{isl["text"]}" gần từ "{raw_near}" '
                    f'— khoảng {ts_str}. Vui lòng nghe lại.'
                ),
                "words": [src_clean[nearest_si] if nearest_si < len(src_clean) else isl["text"]],
                "timeRange": [round(max(0.0, t0_i - 0.06), 3), round(min(env["duration_sec"], t1_i + 0.12), 3)],
                "sourceExcerpt": raw_near,
                "asrRawExcerpt": isl["text"],
                "asrNormalizedExcerpt": isl["text"],
                "tokenSource": "ctc_aligner",
                "ctcDetected": True,
                "evidence": (
                    f"ctc_orphan_island='{isl['text']}' mp={isl['meanProb']:.2f} "
                    f"pre_sil={w_pre_sil:.3f}s post_sil={w_post_sil:.3f}s pk={pk_i:.3f} hf={hf_i:.2f}"
                ),
            })

    # --- Rule 2b: Inter-word intrusive speech / extra hallucinated word / voiced stutter gap ---
    if not is_cjk_or_thai and lang_short in {"", "en"}:
        for pos_k in range(len(sorted_indices) - 1):
            idx_a = sorted_indices[pos_k]
            idx_b = sorted_indices[pos_k + 1]
            if (idx_a < len(metas) and metas[idx_a].get("is_numeric")) or (
                idx_b < len(metas) and metas[idx_b].get("is_numeric")
            ):
                continue
            sp_a = span_by_idx[idx_a]
            sp_b = span_by_idx[idx_b]
            if sp_a.mean_prob < 0.50 or sp_b.mean_prob < 0.50:
                continue
            raw_gap = float(sp_b.start_sec) - float(sp_a.end_sec)
            g0 = float(sp_a.end_sec) + 0.04
            g1 = float(sp_b.start_sec) - 0.04
            raw_a = src_words[idx_a].strip(" ,.;:!?\"'()") or src_clean[idx_a]
            raw_b = src_words[idx_b].strip(" ,.;:!?\"'()") or src_clean[idx_b]
            has_punct_mid = bool(idx_a + 1 < len(delims) and re.search(r"[,.;:!?—–-]", delims[idx_a + 1]))
            if g1 - g0 >= 0.20 and not _already_flagged(g0):
                g_mid, gp_mid = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, g0, g1)
                pk_mid, zcr_mid, hf_mid = _wave_peak_and_sibilant(env, g0, g1)
                sp_a_t2 = "".join(sp_a.chars[-2:]) if sp_a.chars else ""
                sp_b_h2 = "".join(sp_b.chars[:2]) if sp_b.chars else ""
                is_intrusive_long = (
                    (g1 - g0 >= 0.22 and len(g_mid) >= 4 and gp_mid >= 0.65 and pk_mid >= 0.04)
                    or (g1 - g0 >= 0.24 and len(g_mid) >= 4 and gp_mid >= 0.60 and pk_mid >= 0.12)
                )
                is_intrusive_syll3 = (
                    len(g_mid) == 3
                    and gp_mid >= 0.85
                    and pk_mid >= 0.08
                    and g_mid[:2] != sp_a_t2
                    and g_mid[-2:] != sp_b_h2
                    and not (len(sp_a.chars) == 1 and raw_gap <= 0.40 and sp_b.chars and g_mid[-1] == sp_b.chars[0])
                    and not (has_punct_mid and zcr_mid >= 0.25 and hf_mid >= 0.20)
                )
                if is_intrusive_long or is_intrusive_syll3:
                    sim_a = difflib.SequenceMatcher(None, g_mid, "".join(sp_a.chars)).ratio() if sp_a.chars else 0.0
                    sim_b = difflib.SequenceMatcher(None, g_mid, "".join(sp_b.chars)).ratio() if sp_b.chars else 0.0
                    if raw_gap >= 0.28 and len(g_mid) >= 4 and gp_mid >= 0.85 and pk_mid >= 0.06 and (sim_a >= 0.70 or sim_b >= 0.70):
                        dup_target = raw_a if sim_a >= sim_b else raw_b
                        dup_clean = src_clean[idx_a] if sim_a >= sim_b else src_clean[idx_b]
                        flagged_times.append(g0)
                        issues.append({
                            "severity": "warning",
                            "code": "REPEATED_WORD",
                            "message": f'Nghi vấn lặp từ "{dup_target}" (CTC nghe "{g_mid}") — khoảng {_format_ts(g0)}. Vui lòng nghe lại.',
                            "words": [dup_clean or g_mid],
                            "timeRange": [round(g0, 3), round(g1, 3)],
                            "sourceExcerpt": f"{raw_a} {raw_b}",
                            "asrRawExcerpt": g_mid,
                            "asrNormalizedExcerpt": dup_clean or g_mid,
                            "tokenSource": "ctc_aligner",
                            "ctcDetected": True,
                            "evidence": f"ctc_repeated_word greedy='{g_mid}' p={gp_mid:.2f} gap={raw_gap:.2f}s sim_a={sim_a:.2f} sim_b={sim_b:.2f}",
                        })
                        continue
                    strict_sim_ok = (sim_a < 0.55 and sim_b < 0.55) if (gp_mid < 0.65) else (sim_a < 0.70 and sim_b < 0.70)
                    if strict_sim_ok:
                        flagged_times.append(g0)
                        issues.append({
                            "severity": "warning",
                            "code": "EXTRA_WORD",
                            "message": (
                                f'Nghi vấn chèn thêm / đọc dư từ "{g_mid}" giữa "{raw_a} {raw_b}" '
                                f'— khoảng {_format_ts(g0)}. Vui lòng nghe lại.'
                            ),
                            "words": [g_mid],
                            "timeRange": [round(g0, 3), round(g1, 3)],
                            "sourceExcerpt": f"{raw_a} {raw_b}",
                            "asrRawExcerpt": g_mid,
                            "asrNormalizedExcerpt": g_mid,
                            "tokenSource": "ctc_aligner",
                            "ctcDetected": True,
                            "evidence": f"ctc_intrusive_word greedy='{g_mid}' p={gp_mid:.2f} gap={g1 - g0:.2f}s",
                        })
                        continue
            if (
                sp_a.mean_prob >= 0.60
                and sp_b.mean_prob >= 0.60
                and raw_gap >= 0.20
                and not _already_flagged(float(sp_a.end_sec) + 0.02)
            ):
                g0_t = float(sp_a.end_sec) + 0.02
                g1_t = float(sp_b.start_sec) - 0.02
                if g1_t > g0_t:
                    g_mid_t, gp_mid_t = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, g0_t, g1_t)
                    pk_mid_t, _z_t, _ = _wave_peak_and_sibilant(env, g0_t, g1_t)
                    sil_gap_t = _longest_silence_in_window(env, g0_t, g1_t)
                    not_dup_bound = (not sp_a.chars or not g_mid_t or g_mid_t[0] != sp_a.chars[-1]) and (
                        not sp_b.chars or not g_mid_t or g_mid_t[-1] != sp_b.chars[0]
                    )
                    sp_a_tail2 = "".join(sp_a.chars[-2:]) if sp_a.chars else ""
                    sp_b_head2 = "".join(sp_b.chars[:2]) if sp_b.chars else ""
                    not_dup_bound_3 = (not g_mid_t or (g_mid_t[:2] != sp_a_tail2 and g_mid_t[-2:] != sp_b_head2))
                    _short_extra_words = _STANDALONE_SHORT_WORDS | {
                        "the", "and", "for", "are", "was", "not", "but", "can", "had", "has",
                        "out", "all", "one", "its", "her", "his", "our", "who", "how", "now",
                        "way", "too", "off",
                    }
                    unpunct_match = (
                        not has_punct_mid
                        and g_mid_t in _short_extra_words
                        and gp_mid_t >= 0.85
                        and pk_mid_t >= 0.10
                        and sil_gap_t < 0.10
                        and (
                            (len(g_mid_t) == 2 and not_dup_bound)
                            or (len(g_mid_t) == 3 and not_dup_bound_3)
                        )
                    )
                    punct_match = (
                        has_punct_mid
                        and (
                            (len(g_mid_t) == 3 and g_mid_t in _short_extra_words and gp_mid_t >= 0.90 and pk_mid_t >= 0.12 and not_dup_bound)
                            or (len(g_mid_t) == 2 and g_mid_t in _STANDALONE_SHORT_WORDS and gp_mid_t >= 0.95 and pk_mid_t >= 0.15 and not_dup_bound)
                        )
                    )
                    if unpunct_match or punct_match:
                        flagged_times.append(g0_t)
                        issues.append({
                            "severity": "warning",
                            "code": "EXTRA_WORD",
                            "message": (
                                f'Nghi vấn chèn thêm / đọc dư từ "{g_mid_t}" giữa "{raw_a} {raw_b}" '
                                f'— khoảng {_format_ts(g0_t)}. Vui lòng nghe lại.'
                            ),
                            "words": [g_mid_t],
                            "timeRange": [round(g0_t, 3), round(g1_t, 3)],
                            "sourceExcerpt": f"{raw_a} {raw_b}",
                            "asrRawExcerpt": g_mid_t,
                            "asrNormalizedExcerpt": g_mid_t,
                            "tokenSource": "ctc_aligner",
                            "ctcDetected": True,
                            "evidence": f"ctc_intrusive_word greedy='{g_mid_t}' p={gp_mid_t:.2f} gap={raw_gap:.2f}s",
                        })
            # --- Rule 2c: Detached unvoiced sibilant/affricate onset stutter (e.g. 'stamp, [sh- 100ms] [130ms sil] ship') ---
            clean_a_2c = src_clean[idx_a] if idx_a < len(src_clean) else ""
            clean_b_2c = src_clean[idx_b] if idx_b < len(src_clean) else ""
            if (
                raw_gap >= 0.22
                and sp_a.mean_prob >= 0.60
                and sp_b.mean_prob >= 0.60
                and clean_b_2c.startswith(("sh", "ch", "s", "z"))
                and not clean_a_2c.endswith(("s", "z", "x", "sh", "ch"))
                and not _already_flagged(float(sp_a.end_sec) + 0.04)
            ):
                hop_2c = float(env["hop_sec"])
                f_rms_2c = env["f_rms"]
                f_zcr_2c = env["f_zcr"]
                n_f_2c = int(env["n_frames"])
                win_f0 = max(0, int(round((float(sp_a.end_sec) - 0.04) / hop_2c)))
                win_f1 = min(n_f_2c, int(round((float(sp_b.start_sec) - 0.02) / hop_2c)))
                b2_f0 = max(0, int(round((float(sp_b.start_sec) - 0.05) / hop_2c)))
                b2_f1 = min(n_f_2c, int(round((float(sp_b.start_sec) + 0.08) / hop_2c)))
                b2_mask = (f_rms_2c[b2_f0:b2_f1] >= 0.015) & (f_zcr_2c[b2_f0:b2_f1] >= 0.18) if b2_f1 > b2_f0 else np.zeros(0, dtype=bool)
                if win_f1 > win_f0 + 6 and int(np.sum(b2_mask)) >= 2:
                    mean_zcr_b2 = float(np.mean(f_zcr_2c[b2_f0:b2_f1][b2_mask]))
                    k_2c = win_f0
                    while k_2c < win_f1:
                        if float(f_rms_2c[k_2c]) >= 0.015 and float(f_zcr_2c[k_2c]) >= 0.18:
                            bs_2c = k_2c
                            while k_2c < win_f1 and float(f_rms_2c[k_2c]) >= 0.015 and float(f_zcr_2c[k_2c]) >= 0.16:
                                k_2c += 1
                            be_2c = k_2c
                            sil_start_2c = be_2c
                            while sil_start_2c < win_f1 and float(f_rms_2c[sil_start_2c]) >= 0.012:
                                sil_start_2c += 1
                            burst_dur = (be_2c - bs_2c) * hop_2c
                            if 0.06 <= burst_dur <= 0.22:
                                pre_sil_f = 0
                                p_k = bs_2c - 1
                                ramp_pre = 0
                                while p_k >= max(0, win_f0 - 6) and ramp_pre < 3 and float(f_rms_2c[p_k]) >= 0.012:
                                    p_k -= 1
                                    ramp_pre += 1
                                while p_k >= max(0, win_f0 - 6) and float(f_rms_2c[p_k]) < 0.012:
                                    pre_sil_f += 1
                                    p_k -= 1
                                post_sil_f = 0
                                q_k = sil_start_2c
                                post_lim = min(n_f_2c, int(round((float(sp_b.start_sec) + 0.05) / hop_2c)))
                                while q_k < post_lim and float(f_rms_2c[q_k]) < 0.012:
                                    post_sil_f += 1
                                    q_k += 1
                                pre_sil_s = pre_sil_f * hop_2c
                                post_sil_s = post_sil_f * hop_2c
                                if pre_sil_s >= 0.04 and post_sil_s >= 0.08:
                                    t_bs = bs_2c * hop_2c
                                    t_be = be_2c * hop_2c
                                    mean_rms_b1 = float(np.mean(f_rms_2c[bs_2c:be_2c]))
                                    mean_zcr_b1 = float(np.mean(f_zcr_2c[bs_2c:be_2c]))
                                    pk_b1, _z_b1, hf_b1 = _wave_peak_and_sibilant(env, t_bs, t_be)
                                    if (
                                        mean_rms_b1 >= 0.020
                                        and pk_b1 >= 0.08
                                        and hf_b1 >= 0.25
                                        and abs(mean_zcr_b1 - mean_zcr_b2) <= 0.12
                                    ):
                                        flagged_times.append(t_bs)
                                        issues.append({
                                            "severity": "warning",
                                            "code": "SUSPECTED_STUTTER",
                                            "message": (
                                                f'Nghi vấn vấp âm gió đầu từ "{raw_b}" sau "{raw_a}" '
                                                f'({burst_dur:.2f}s gió + {post_sil_s:.2f}s lặng) '
                                                f'— khoảng {_format_ts(t_bs)}. Vui lòng nghe lại.'
                                            ),
                                            "words": [clean_b_2c or raw_b.lower()],
                                            "timeRange": [round(t_bs, 3), round(min(env["duration_sec"], float(sp_b.start_sec) + 0.06), 3)],
                                            "sourceExcerpt": f"{raw_a}, {raw_b}" if has_punct_mid else f"{raw_a} {raw_b}",
                                            "asrRawExcerpt": f"{clean_b_2c[:2]}-" if len(clean_b_2c) >= 2 else "",
                                            "asrNormalizedExcerpt": clean_b_2c,
                                            "tokenSource": "ctc_aligner",
                                            "ctcDetected": True,
                                            "evidence": (
                                                f"ctc_sibilant_onset_stutter prev='{raw_a}' next='{raw_b}' "
                                                f"dur={burst_dur:.3f}s pre_sil={pre_sil_s:.3f}s post_sil={post_sil_s:.3f}s "
                                                f"rms={mean_rms_b1:.3f} pk={pk_b1:.3f} zcr1={mean_zcr_b1:.2f} "
                                                f"zcr2={mean_zcr_b2:.2f} hf={hf_b1:.2f}"
                                            ),
                                        })
                                        break
                        else:
                            k_2c += 1

    # --- Rule 3: Missing final `-s` (whisper-immune pure CTC + waveform check) ---
    if not is_cjk_or_thai and lang_short in {"", "en"}:
        s_tok_id = vocab.get("s")
        z_tok_id = vocab.get("z")
        for pos_k, s_i in enumerate(sorted_indices):
            sp = span_by_idx[s_i]
            sw = src_clean[s_i]
            if len(sw) < 4 or not sw.endswith("s") or sw.endswith(("ss", "us", "is", "ous", "ics")):
                continue
            if sp.mean_prob < 0.35:
                continue
            if not sp.chars or sp.chars[-1] != "s":
                continue
            has_punct_after = bool(s_i + 1 < len(delims) and re.search(r"[,.;:!?—–-]", delims[s_i + 1]))
            next_sp = span_by_idx.get(sorted_indices[pos_k + 1]) if pos_k + 1 < len(sorted_indices) else None
            if (
                not has_punct_after
                and next_sp is not None
                and next_sp.chars
                and next_sp.chars[0] in {"s", "z"}
                and (next_sp.start_sec - sp.end_sec) < 0.08
            ):
                continue
            if sp.last_char_prob >= 0.35:
                continue

            check_end = split_body_end_by_src.get(s_i, sp.end_sec)
            if _already_flagged(check_end):
                continue

            _, end_zcr, end_hf = _wave_peak_and_sibilant(
                env, max(sp.start_sec, check_end - 0.08), min(env["duration_sec"], check_end + 0.09)
            )
            max_sz_prob = 0.0
            f_lo_pad = 0.05 if "s" in sw[:-1] else 0.08
            f_lo = max(0, int(round((check_end - f_lo_pad) / frame_sec)))
            f_hi = min(int(log_probs.shape[0]), int(round((check_end + 0.09) / frame_sec)) + 1)
            if f_hi > f_lo:
                sub_p = log_probs[f_lo:f_hi].exp()
                for tid in (s_tok_id, z_tok_id):
                    if tid is not None:
                        max_sz_prob = max(max_sz_prob, float(sub_p[:, tid].max()))

            hop_s = float(env["hop_sec"])
            sf0 = max(0, int(round(max(sp.start_sec, check_end - 0.06) / hop_s)))
            sf1 = min(int(env["n_frames"]), int(round(min(env["duration_sec"], check_end + 0.09) / hop_s)) + 1)
            if sf1 > sf0:
                sib_mask = (env["f_zcr"][sf0:sf1] >= 0.20) & (env["f_rms"][sf0:sf1] >= 0.005)
                sib_rms = float(np.max(env["f_rms"][sf0:sf1][sib_mask])) if np.any(sib_mask) else 0.0
            else:
                sib_rms = 0.0
            g_r3, _ = _greedy_text_in_window(
                log_probs, frame_sec, id_to_char, blank_id, sp.start_sec, min(env["duration_sec"], check_end + 0.06)
            )

            low_lp_hit = sp.last_char_prob < 0.08 and (
                (max_sz_prob < 0.12 and end_hf < 0.20 and end_zcr < 0.25)
                or (max_sz_prob < 0.02 and end_zcr < 0.08)
                or (max_sz_prob < 0.08 and sib_rms < 0.004 and not g_r3.endswith(("s", "z")))
                or (
                    sp.last_char_prob < 0.005
                    and max_sz_prob < 0.005
                    and end_hf < 0.20
                    and g_r3
                    and not g_r3.endswith(("s", "z"))
                    and (next_sp is None or not next_sp.chars or next_sp.chars[0] not in {"s", "z", "c"})
                )
            )
            if not low_lp_hit and sw.endswith("sts") and sp.last_char_prob < 0.005 and max_sz_prob < 0.005:
                _g_r3_sts = g_r3
                if next_sp is not None and next_sp.chars and len(_g_r3_sts) >= 3 and _g_r3_sts[-1] == next_sp.chars[0] and not sw.endswith(_g_r3_sts[-1]):
                    _g_r3_sts = _g_r3_sts[:-1]
                if (
                    _g_r3_sts
                    and _g_r3_sts.endswith("st")
                    and (next_sp is None or not next_sp.chars or next_sp.chars[0] not in {"s", "z", "c"})
                ):
                    low_lp_hit = True
            paused_mismatch_hit = False
            if (
                not low_lp_hit
                and sw not in _CTC_CURRENCY_EXEMPT
                and 0.08 <= sp.last_char_prob < 0.35
                and (next_sp is None or has_punct_after or (next_sp.start_sec - check_end) >= 0.25)
                and sib_rms < 0.004
                and max_sz_prob < 0.30
                and g_r3
                and not g_r3.endswith(("s", "z"))
            ):
                d_id_r3 = vocab.get("d")
                t_id_r3 = vocab.get("t")
                f0_dt = max(0, int(round((check_end - 0.06) / frame_sec)))
                f1_dt = min(int(log_probs.shape[0]), int(round((check_end + 0.09) / frame_sec)) + 1)
                max_dt_r3 = 0.0
                if f1_dt > f0_dt:
                    sub_dt = log_probs[f0_dt:f1_dt].exp()
                    for tid in (d_id_r3, t_id_r3):
                        if tid is not None:
                            max_dt_r3 = max(max_dt_r3, float(sub_dt[:, tid].max()))
                if end_zcr < 0.22 or (g_r3.endswith(("d", "t")) and max_dt_r3 >= 0.45):
                    paused_mismatch_hit = True

            if low_lp_hit or paused_mismatch_hit:
                raw_disp = src_words[s_i].strip(" ,.;:!?\"'()") or sw
                flagged_times.append(check_end)
                issues.append({
                    "severity": "warning",
                    "code": "SUSPECTED_STUTTER",
                    "message": (
                        f'Nghi vấn rớt âm cuối "-s" tại từ "{raw_disp}" '
                        f'(CTC không nghe thấy âm gió cuối) — khoảng {_format_ts(check_end)}. Vui lòng nghe lại.'
                    ),
                    "words": [sw],
                    "timeRange": [round(sp.start_sec, 3), round(check_end, 3)],
                    "sourceExcerpt": raw_disp,
                    "asrRawExcerpt": raw_disp[:-1] if len(raw_disp) > 1 else raw_disp,
                    "asrNormalizedExcerpt": sw[:-1],
                    "tokenSource": "ctc_aligner",
                    "ctcDetected": True,
                    "evidence": (
                        f"ctc_missing_final_s last_p={sp.last_char_prob:.3f} "
                        f"max_sz={max_sz_prob:.3f} hf={end_hf:.2f} zcr={end_zcr:.2f} sib_rms={sib_rms:.4f}"
                    ),
                })

        # --- Rule 3c: Dropped past-tense `-d` / `-ed` before clear vowel/glide/pause ---
        d_tok_id = vocab.get("d")
        t_tok_id = vocab.get("t")
        for pos_k, s_i in enumerate(sorted_indices):
            sp = span_by_idx[s_i]
            sw = src_clean[s_i]
            if len(sw) < 6 or not sw.endswith("ed") or sp.mean_prob < 0.45:
                continue
            if not sp.chars or sp.chars[-1] != "d" or sp.last_char_prob >= 0.05:
                continue
            check_end = split_body_end_by_src.get(s_i, sp.end_sec)
            if _already_flagged(check_end):
                continue
            has_punct_after = bool(s_i + 1 < len(delims) and re.search(r"[,.;:!?—–-]", delims[s_i + 1]))
            next_idx = sorted_indices[pos_k + 1] if pos_k + 1 < len(sorted_indices) else None
            next_sp = span_by_idx.get(next_idx) if next_idx is not None else None
            next_is_num = bool(next_idx is not None and next_idx < len(metas) and metas[next_idx].get("is_numeric"))
            gap_after = (next_sp.start_sec - check_end) if next_sp is not None else 0.50
            next_first = next_sp.chars[0] if (next_sp is not None and next_sp.chars) else ""
            lo_pad_ed = 0.04 if (len(sp.chars) >= 3 and sp.chars[-3] in {"t", "d"}) else 0.08
            f_lo = max(0, int(round((check_end - lo_pad_ed) / frame_sec)))
            f_hi = min(int(log_probs.shape[0]), int(round((check_end + 0.08) / frame_sec)) + 1)
            if next_sp is not None:
                f_hi = min(f_hi, max(f_lo + 1, int(next_sp.start_sec / frame_sec)))
            max_dt_prob = 0.0
            if f_hi > f_lo:
                sub_p = log_probs[f_lo:f_hi].exp()
                for tid in (d_tok_id, t_tok_id):
                    if tid is not None:
                        max_dt_prob = max(max_dt_prob, float(sub_p[:, tid].max()))
            if max_dt_prob >= 0.08:
                continue
            is_voiceless_ed = sw.endswith(("ked", "ped", "shed", "ched", "fed", "ssed", "ced"))
            hard_voiceless_ed_drop = bool(
                (
                    is_voiceless_ed
                    and max_dt_prob < 0.015
                    and sp.last_char_prob < 0.015
                    and len(sp.char_probs) >= 2
                    and sp.char_probs[-2] < 0.05
                    and next_first not in {"t", "d"}
                )
                or (
                    sw.endswith("ced")
                    and max_dt_prob < 0.005
                    and sp.last_char_prob < 0.005
                    and not next_is_num
                    and next_first not in {"t", "d", "s", "z"}
                )
            )
            hard_missing_dt = bool(
                not is_voiceless_ed
                and max_dt_prob < 0.005
                and sp.last_char_prob < 0.005
                and not next_is_num
                and next_first not in {"t", "d", "p", "b", "k", "g"}
            )
            hard_ded_drop = False
            if (
                sw.endswith("ded")
                and sp.last_char_prob < 0.005
                and len(sp.char_probs) >= 2
                and sp.char_probs[-2] < 0.005
                and next_first not in {"t", "d"}
            ):
                f_lo_ded = max(0, int(round((check_end - 0.02) / frame_sec)))
                f_hi_ded = min(int(log_probs.shape[0]), int(round((check_end + 0.08) / frame_sec)) + 1)
                if next_sp is not None:
                    f_hi_ded = min(f_hi_ded, max(f_lo_ded + 1, int(next_sp.start_sec / frame_sec)))
                max_dt_tail_ded = 0.0
                if f_hi_ded > f_lo_ded:
                    sub_ded = log_probs[f_lo_ded:f_hi_ded].exp()
                    for tid in (d_tok_id, t_tok_id):
                        if tid is not None:
                            max_dt_tail_ded = max(max_dt_tail_ded, float(sub_ded[:, tid].max()))
                if max_dt_tail_ded < 0.01:
                    hard_ded_drop = True
            if is_voiceless_ed and not hard_voiceless_ed_drop:
                continue
            if not (
                has_punct_after
                or next_sp is None
                or gap_after >= 0.14
                or (gap_after >= 0.11 and max_dt_prob < 0.04)
                or hard_missing_dt
                or hard_voiceless_ed_drop
                or hard_ded_drop
            ):
                continue
            g_ed, _ = _greedy_text_in_window(
                log_probs, frame_sec, id_to_char, blank_id, sp.start_sec, min(env["duration_sec"], check_end + 0.05)
            )
            next_head2 = "".join(next_sp.chars[:2]) if (next_sp is not None and len(next_sp.chars) >= 2) else ""
            if g_ed and next_head2 and len(g_ed) >= 5 and g_ed.endswith(next_head2) and not sw.endswith(next_head2):
                g_ed = g_ed[:-2]
            elif g_ed and next_first and len(g_ed) >= 4 and g_ed[-1] == next_first and not sw.endswith(next_first):
                g_ed = g_ed[:-1]
            stem1 = sw[:-1]
            stem2 = sw[:-2]
            _ed_syncope_match = bool(
                g_ed
                and len(g_ed) >= len(stem1) - 1
                and g_ed[:2] == stem1[:2]
                and g_ed.endswith(stem1[-3:])
                and max_dt_prob < 0.03
            )
            if (
                not has_punct_after
                and next_sp is not None
                and gap_after < 0.14
                and not (hard_missing_dt or hard_voiceless_ed_drop or hard_ded_drop)
                and g_ed != stem1
                and not _ed_syncope_match
            ):
                continue
            if g_ed and not g_ed.endswith(("d", "t")) and (g_ed.endswith(stem1[-3:]) or g_ed.endswith(stem2[-3:])):
                raw_disp = src_words[s_i].strip(" ,.;:!?\"'()") or sw
                flagged_times.append(check_end)
                issues.append({
                    "severity": "warning",
                    "code": "SUSPECTED_STUTTER",
                    "message": (
                        f'Nghi vấn rớt âm cuối "-d/-ed" tại từ "{raw_disp}" '
                        f'(CTC nghe thành "{g_ed}") — khoảng {_format_ts(check_end)}. Vui lòng nghe lại.'
                    ),
                    "words": [sw],
                    "timeRange": [round(sp.start_sec, 3), round(check_end, 3)],
                    "sourceExcerpt": raw_disp,
                    "asrRawExcerpt": g_ed,
                    "asrNormalizedExcerpt": stem1,
                    "tokenSource": "ctc_aligner",
                    "ctcDetected": True,
                    "evidence": f"ctc_missing_final_ed last_p={sp.last_char_prob:.3f} max_dt={max_dt_prob:.3f} greedy='{g_ed}'",
                })

        # --- Rule 3d: Intrusive past-tense `-d` / `-ed` on bare stem words ---
        for pos_k, s_i in enumerate(sorted_indices):
            sp = span_by_idx[s_i]
            sw = src_clean[s_i]
            if (
                len(sw) < 4
                or sw.endswith(("d", "t", "de", "te", "s", "ge"))
                or (s_i < len(metas) and metas[s_i].get("is_numeric"))
                or sp.mean_prob < 0.60
            ):
                continue
            next_idx = sorted_indices[pos_k + 1] if pos_k + 1 < len(sorted_indices) else None
            next_sp = span_by_idx.get(next_idx) if next_idx is not None else None
            next_first = next_sp.chars[0] if (next_sp is not None and next_sp.chars) else ""
            if next_sp is not None and (next_sp.start_sec - sp.end_sec) < 0.14 and next_first in {"d", "t"}:
                continue
            check_end = split_body_end_by_src.get(s_i, sp.end_sec)
            if _already_flagged(check_end):
                continue
            check_hi = min(env["duration_sec"], check_end + 0.10)
            if next_sp is not None:
                check_hi = min(check_hi, next_sp.start_sec - 0.015)
            if check_hi <= check_end:
                continue
            g_full_ed, gp_ed = _greedy_text_in_window(
                log_probs, frame_sec, id_to_char, blank_id, max(0.0, sp.start_sec - 0.02), check_hi
            )
            if g_full_ed in {sw + "d", sw + "ed"} and gp_ed >= 0.85:
                f_lo = max(0, int(round((check_end - 0.04) / frame_sec)))
                f_hi = min(int(log_probs.shape[0]), int(check_hi / frame_sec) + 1)
                if next_sp is not None:
                    f_hi = min(f_hi, max(f_lo, int(next_sp.start_sec / frame_sec)))
                max_dt_p = 0.0
                if f_hi > f_lo:
                    sub_p = log_probs[f_lo:f_hi].exp()
                    for tid in (d_tok_id, t_tok_id):
                        if tid is not None:
                            max_dt_p = max(max_dt_p, float(sub_p[:, tid].max()))
                _, ed_zcr, ed_hf = _wave_peak_and_sibilant(env, max(sp.start_sec, check_end - 0.04), check_hi)
                if (
                    max_dt_p >= 0.93
                    and (ed_zcr >= 0.08 or ed_hf >= 0.05)
                    and not (next_sp is not None and next_sp.chars and next_sp.chars[0] in {"s", "z"} and ed_hf >= 0.85 and max_dt_p < 0.98)
                    and not (
                        next_sp is not None
                        and (next_sp.start_sec - check_end) < 0.10
                        and next_first in {"b", "p", "k", "g"}
                        and (max_dt_p < 0.98 or sw.endswith(("ke", "k", "pe", "p")))
                    )
                ):
                    raw_disp = src_words[s_i].strip(" ,.;:!?\"'()") or sw
                    flagged_times.append(check_end)
                    issues.append({
                        "severity": "warning",
                        "code": "SUSPECTED_STUTTER",
                        "message": (
                            f'Nghi vấn đọc thừa âm cuối "-d/-ed" tại từ "{raw_disp}" '
                            f'(CTC nghe thành "{g_full_ed}") — khoảng {_format_ts(check_end)}. Vui lòng nghe lại.'
                        ),
                        "words": [sw],
                        "timeRange": [round(sp.start_sec, 3), round(check_hi, 3)],
                        "sourceExcerpt": raw_disp,
                        "asrRawExcerpt": g_full_ed,
                        "asrNormalizedExcerpt": g_full_ed,
                        "tokenSource": "ctc_aligner",
                        "ctcDetected": True,
                        "evidence": (
                            f"ctc_intrusive_past_ed expected='{sw}' heard='{g_full_ed}' "
                            f"gp={gp_ed:.2f} max_dt={max_dt_p:.3f}"
                        ),
                    })

        # --- Rule 3b: Intrusive plural `-s / -es / -ies` on singular words ---
        _func_4_r3b = {
            "with", "that", "this", "from", "have", "were", "been", "will", "they", "them",
            "then", "than", "into", "onto", "over", "some", "more", "most", "when", "what",
            "just", "also", "only", "such", "your", "could", "would", "should", "plus",
        }
        for pos_k, s_i in enumerate(sorted_indices):
            sp = span_by_idx[s_i]
            sw = src_clean[s_i]
            if (
                len(sw) < 4
                or (len(sw) == 4 and sw in _func_4_r3b)
                or sw.endswith(("s", "z", "x", "ce", "se", "ze"))
                or (s_i < len(metas) and metas[s_i].get("is_numeric"))
                or sp.mean_prob < 0.45
            ):
                continue

            next_idx = sorted_indices[pos_k + 1] if pos_k + 1 < len(sorted_indices) else None
            next_sp = span_by_idx.get(next_idx) if next_idx is not None else None
            next_clean = src_clean[next_idx] if next_idx is not None else ""
            if (
                next_sp is not None
                and (next_sp.start_sec - sp.end_sec) < 0.295
                and (
                    (next_sp.chars and next_sp.chars[0] in {"s", "z"})
                    or next_clean == "c"
                    or next_clean.startswith(("s", "z", "ce", "ci", "cy", "ps", "x"))
                )
            ):
                continue

            check_end = split_body_end_by_src.get(s_i, sp.end_sec)
            if _already_flagged(check_end):
                continue

            check_hi = min(env["duration_sec"], check_end + 0.12)
            if next_sp is not None:
                check_hi = min(check_hi, max(check_end + 0.02, next_sp.start_sec - 0.015))

            plural_forms: list[str] = []
            if sw.endswith("y") and sw[-2] not in "aeiou":
                plural_forms.append(sw[:-1] + "ies")
            if sw.endswith(("o", "ch", "sh")):
                plural_forms.append(sw + "es")
            plural_forms.append(sw + "s")

            g_full, _ = _greedy_text_in_window(
                log_probs, frame_sec, id_to_char, blank_id, max(0.0, sp.start_sec - 0.04), check_hi
            )
            if (
                next_sp is not None
                and (next_sp.start_sec - check_end) <= 0.05
                and len(next_clean) >= 2
                and "s" in next_clean[:3]
            ):
                g_pair, _ = _greedy_text_in_window(
                    log_probs, frame_sec, id_to_char, blank_id, max(0.0, sp.start_sec - 0.02), next_sp.end_sec + 0.02
                )
                pair_sz = g_pair.count("s") + g_pair.count("z")
                exp_sz = sw.count("s") + sw.count("z") + next_clean.count("s") + next_clean.count("z")
                if pair_sz <= exp_sz:
                    continue
            g_tail, _ = _greedy_text_in_window(
                log_probs, frame_sec, id_to_char, blank_id, max(sp.start_sec, check_end - 0.06), check_hi
            )
            if not g_tail.endswith(("s", "z")):
                continue
            # Unreleased final stop after /s/ or /z/ (e.g. 'chest' -> 'chess' before 'tightness') is NOT plural 'chests'
            if len(sw) >= 3 and sw[-2] in "sz" and len(g_full) <= len(sw):
                continue
            matched_plural = next((pf for pf in plural_forms if pf in g_full), None)

            max_sz_prob = 0.0
            f_lo = max(0, int(round((check_end - 0.05) / frame_sec)))
            f_hi = min(int(log_probs.shape[0]), int(round(check_hi / frame_sec)) + 1)
            if f_hi > f_lo:
                sub_p = log_probs[f_lo:f_hi].exp()
                for tid in (s_tok_id, z_tok_id):
                    if tid is not None:
                        max_sz_prob = max(max_sz_prob, float(sub_p[:, tid].max()))

            _, end_zcr, end_hf = _wave_peak_and_sibilant(
                env, max(sp.start_sec, check_end - 0.06), check_hi
            )
            if next_clean.startswith(("ch", "sh")) and end_hf < 0.25:
                continue
            if next_clean.startswith("s") and end_hf < 0.03 and check_hi > (check_end + 0.08):
                _g_tail8, _ = _greedy_text_in_window(
                    log_probs, frame_sec, id_to_char, blank_id, max(sp.start_sec, check_end - 0.06), check_end + 0.08
                )
                if not _g_tail8.endswith(("s", "z")):
                    continue
            # Round 20 FP fix: weak anticipatory sibilant hiss before 's'/'z'-onset word (< 0.34s gap)
            if (
                next_sp is not None
                and (next_sp.start_sec - sp.end_sec) < 0.34
                and next_clean.startswith(("s", "z"))
                and max_sz_prob < 0.85
            ):
                continue
            sibilant_hf_ok = (end_hf >= 0.08) or (max_sz_prob >= 0.90 and end_hf >= 0.004)
            if len(sw) == 4:
                exact_ok = bool(
                    matched_plural == (sw + "s")
                    and g_full == (sw + "s")
                    and max_sz_prob >= 0.90
                    and end_zcr >= 0.40
                    and end_hf >= 0.50
                    and (
                        next_sp is None
                        or (not next_clean.startswith(("s", "z", "c")) and (not next_sp.chars or next_sp.chars[0] not in {"s", "z", "c"}))
                    )
                )
                soft_ok = False
            else:
                exact_ok = bool(
                    matched_plural is not None
                    and (
                        (max_sz_prob >= 0.70 and end_zcr >= 0.30 and sibilant_hf_ok)
                        or (g_full == matched_plural and max_sz_prob >= 0.55 and end_zcr >= 0.40 and end_hf >= 0.50)
                    )
                )
                soft_ok = False
                if not exact_ok:
                    base_g = g_full[:-1] if g_full.endswith(("s", "z")) else g_full
                    psim_base = (
                        difflib.SequenceMatcher(None, _phonetic_skeleton(sw), _phonetic_skeleton(base_g)).ratio()
                        if base_g
                        else 0.0
                    )
                    soft_ok = bool(psim_base >= 0.78 and max_sz_prob >= 0.85 and end_zcr >= 0.35 and sibilant_hf_ok)

            if exact_ok or soft_ok:
                heard_disp = matched_plural or plural_forms[0]
                raw_disp = src_words[s_i].strip(" ,.;:!?\"'()") or sw
                flagged_times.append(check_end)
                issues.append({
                    "severity": "warning",
                    "code": "SUSPECTED_STUTTER",
                    "message": (
                        f'Nghi vấn đọc thừa âm cuối "-s" / số nhiều tại từ "{raw_disp}" '
                        f'(CTC nghe thành "{heard_disp}") — khoảng {_format_ts(check_end)}. Vui lòng nghe lại.'
                    ),
                    "words": [sw],
                    "timeRange": [round(sp.start_sec, 3), round(check_hi, 3)],
                    "sourceExcerpt": raw_disp,
                    "asrRawExcerpt": g_full,
                    "asrNormalizedExcerpt": heard_disp,
                    "tokenSource": "ctc_aligner",
                    "ctcDetected": True,
                    "evidence": (
                        f"ctc_intrusive_plural expected='{sw}' heard='{heard_disp}' greedy='{g_full}' "
                        f"max_sz={max_sz_prob:.3f} zcr={end_zcr:.2f} hf={end_hf:.2f}"
                    ),
                })

    # --- Rule 4: Severely omitted or garbled words (`MISSING_WORD` / `SUSPECTED_STUTTER`) ---
    missing_candidates: list[tuple[int, CtcCharSpan, str, float]] = []
    rule4_flagged_indices: set[int] = set()
    hop_sec_env = float(env["hop_sec"])
    for s_i in sorted_indices:
        sp = span_by_idx[s_i]
        w_t = "".join(sp.chars)
        w_obj = words_out[s_i] if s_i < len(words_out) else None
        ws = float(w_obj["startSec"]) if w_obj else sp.start_sec
        we = float(w_obj["endSec"]) if w_obj else sp.end_sec
        dur_w = we - ws
        is_num_tok = s_i < len(metas) and bool(metas[s_i].get("is_numeric"))
        if is_num_tok:
            dup_adj_num = (
                (s_i > 0 and src_clean[s_i - 1] == src_clean[s_i])
                or (s_i + 1 < len(src_clean) and src_clean[s_i + 1] == src_clean[s_i])
            )
            adj_num_also_low = any(
                0 <= k < len(metas)
                and metas[k].get("is_numeric")
                and k in span_by_idx
                and span_by_idx[k].mean_prob < 0.20
                for k in (s_i - 1, s_i + 1)
            )
            if (
                not dup_adj_num
                and not adj_num_also_low
                and src_clean[s_i] not in _NUMERIC_CONNECTOR_WORDS
                and (len(sp.chars) >= 4 or (len(sp.chars) == 3 and dur_w <= 0.08))
                and not _already_flagged(ws)
                and dur_w <= 0.19
                and sp.mean_prob < 0.01
                and (not sp.char_probs or max(sp.char_probs) < 0.01)
            ):
                nf0 = max(0, int(round(ws / hop_sec_env)))
                nf1 = min(int(env["n_frames"]), int(round(we / hop_sec_env)) + 1)
                has_voiced_num = bool(
                    nf1 > nf0
                    and np.any((env["f_rms"][nf0:nf1] >= 0.012) & (env["f_zcr"][nf0:nf1] < 0.20))
                )
                pk_n, _, hf_num = _wave_peak_and_sibilant(env, ws, we)
                if (len(sp.chars) >= 4 and (not has_voiced_num or hf_num >= 0.90)) or (
                    len(sp.chars) == 3 and dur_w <= 0.08 and pk_n < 0.020 and not has_voiced_num
                ):
                    missing_candidates.append((s_i, sp, "", pk_n))
            continue
        silent_short2_drop = False
        if (
            len(sp.chars) == 2
            and not is_num_tok
            and sp.mean_prob < 0.50
            and dur_w <= 0.10
            and w_t in {"no", "so", "up", "go", "do", "us", "my", "we", "he", "be", "if", "or"}
            and not _already_flagged(ws)
        ):
            pk_inner_s2, _, _ = _wave_peak_and_sibilant(env, sp.start_sec, sp.end_sec)
            if pk_inner_s2 < 0.005:
                silent_short2_drop = True
        ultra_crushed = bool(
            silent_short2_drop
            or (
                len(sp.chars) >= 2
                and sp.mean_prob < 0.025
                and sp.char_probs
                and max(sp.char_probs) < 0.05
                and dur_w <= 0.065
            )
        )
        if ultra_crushed and len(sp.chars) == 2 and not silent_short2_drop:
            init_total_drop = (
                s_i == 0
                and sp.mean_prob < 0.005
                and (not sp.char_probs or max(sp.char_probs) < 0.01)
                and _wave_peak_and_sibilant(env, ws, we)[0] < 0.015
            )
            if not init_total_drop and (
                w_t in {"or", "of", "in", "on", "at", "an", "as", "is", "if", "it", "up", "by"}
                or (s_i > 0 and src_clean[s_i - 1].endswith((w_t[0], "d" if w_t[0] == "t" else w_t[0])))
            ):
                ultra_crushed = False
        _common_func_3_r4 = {
            "the", "and", "for", "are", "was", "not", "but", "can", "had", "has", "out",
            "all", "one", "two", "six", "ten", "its", "her", "his", "our", "who", "how",
            "now", "way", "too", "off", "per", "via", "yet", "nor", "may",
        }
        short3_severe_collapse = False
        if (
            len(sp.chars) == 3
            and not is_num_tok
            and w_t not in _common_func_3_r4
            and sp.mean_prob < 0.15
            and len(sp.char_probs) >= 3
            and max(sp.char_probs[1:]) < 0.01
            and dur_w <= 0.08
            and not _already_flagged(ws)
        ):
            g_s3, _ = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, ws, we)
            sk_s3_w = _phonetic_skeleton(w_t)
            sk_s3_g = _phonetic_skeleton(g_s3)
            psim_s3 = difflib.SequenceMatcher(None, sk_s3_w, sk_s3_g).ratio() if (sk_s3_w and sk_s3_g) else 0.0
            if psim_s3 < 0.45:
                short3_severe_collapse = True
                ultra_crushed = True
        severe_deleted = bool(
            (len(sp.chars) >= 4 and sp.mean_prob < 0.02 and (not sp.char_probs or max(sp.char_probs) < 0.06))
            or (len(sp.chars) == 3 and sp.mean_prob < 0.005 and (not sp.char_probs or max(sp.char_probs) < 0.01))
        )
        if len(sp.chars) < 3 and not ultra_crushed:
            continue
        if w_t in _CTC_CURRENCY_EXEMPT:
            continue
        if _is_numeric_adjacent_unit(s_i, src_words, metas, w_t):
            has_low_adj_num = any(
                k < len(metas)
                and metas[k].get("is_numeric")
                and k in span_by_idx
                and span_by_idx[k].mean_prob < 0.20
                for k in range(max(0, s_i - 2), min(len(src_words), s_i + 3))
                if k != s_i
            )
            unit_tail_dead = bool(
                not has_low_adj_num
                and len(sp.chars) >= 4
                and sp.mean_prob < 0.05
                and len(sp.char_probs) >= 4
                and max(sp.char_probs[1:]) < 0.015
            )
            if not (severe_deleted or unit_tail_dead) or has_low_adj_num:
                continue
        # Exempt unstressed numeric connector "and" (e.g. "sixteen and a half", "two and a half")
        if src_clean[s_i] == "and" and sp.mean_prob >= 0.04 and any(
            (k < len(metas) and metas[k].get("is_numeric")) or _is_numeric_like_token(src_words[k])
            for k in range(max(0, s_i - 2), min(len(src_words), s_i + 3))
            if k != s_i
        ):
            continue
        # Exempt "and" inside spelled-letter acronyms (e.g. "A T and T")
        if (
            src_clean[s_i] == "and"
            and sp.mean_prob >= 0.05
            and 0 < s_i < len(src_clean) - 1
            and len(src_clean[s_i - 1]) == 1
            and len(src_clean[s_i + 1]) == 1
        ):
            continue
        if sp.mean_prob >= 0.12 and not short3_severe_collapse and not silent_short2_drop:
            continue
        if _already_flagged(ws):
            continue

        stretched_over_sil = bool(
            sp.mean_prob < 0.05
            and sp.max_gap_sec >= 0.20
            and _longest_silence_in_window(env, sp.gap_start_sec, sp.gap_end_sec) >= 0.14
        )
        g_pad = 0.0 if (ultra_crushed or severe_deleted) else 0.08
        g_txt, _gp = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, ws - g_pad, we + g_pad)
        g_dedup = re.sub(r"(.)\1+", r"\1", g_txt)
        t_dedup = re.sub(r"(.)\1+", r"\1", "".join(sp.chars))
        sim = difflib.SequenceMatcher(None, t_dedup, g_dedup).ratio() if g_dedup else 0.0
        if not stretched_over_sil and ((not severe_deleted and sim >= 0.30) or (severe_deleted and sim >= 0.55 and len(g_dedup) >= 3)):
            continue
        pk_w, _zw, _hfw = _wave_peak_and_sibilant(env, max(0.0, ws - 0.04), min(env["duration_sec"], we + 0.04))
        _ultra_brief_func_3 = {"the", "and", "for", "but", "are", "was", "has", "had", "can", "his", "her", "our", "its", "not"}
        if w_t in _ultra_brief_func_3:
            if (
                dur_w <= 0.06
                and sp.mean_prob < 0.015
                and (not sp.char_probs or max(sp.char_probs) < 0.03)
                and pk_w < 0.025
            ) or stretched_over_sil:
                missing_candidates.append((s_i, sp, g_txt, pk_w))
            continue
        if not stretched_over_sil and not severe_deleted and dur_w > 0.08 and pk_w >= 0.03:
            g_tight_r4, _ = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, ws, we)
            sk_w = _phonetic_skeleton(w_t)
            sk_g = _phonetic_skeleton(g_tight_r4)
            if len(w_t) <= 3:
                sk_w = re.sub(r"[gp]$", lambda m: "k" if m.group(0) == "g" else "b", sk_w)
                sk_g = re.sub(r"[gp]$", lambda m: "k" if m.group(0) == "g" else "b", sk_g)
                if sk_w.endswith("b"):
                    sk_w = sk_w[:-1] + "p"
                if sk_g.endswith("b"):
                    sk_g = sk_g[:-1] + "p"
            psim_r4 = difflib.SequenceMatcher(None, sk_w, sk_g).ratio() if (sk_w and sk_g) else 0.0
            if psim_r4 >= 0.65:
                continue
        # Round 19 FP fix: short utterance-final/voiced word with high-confidence phonetic match (e.g. 'egg' -> 'ic')
        if not stretched_over_sil and severe_deleted and len(w_t) <= 3 and dur_w >= 0.12 and pk_w >= 0.10:
            g_tight_r4s, gp_r4s = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, ws, we)
            sk_ws = _phonetic_skeleton(w_t)
            sk_gs = _phonetic_skeleton(g_tight_r4s)
            sk_ws = re.sub(r"[gp]$", lambda m: "k" if m.group(0) == "g" else "b", sk_ws)
            sk_gs = re.sub(r"[gp]$", lambda m: "k" if m.group(0) == "g" else "b", sk_gs)
            if sk_ws.endswith("b"):
                sk_ws = sk_ws[:-1] + "p"
            if sk_gs.endswith("b"):
                sk_gs = sk_gs[:-1] + "p"
            if gp_r4s >= 0.90 and sk_ws and sk_gs and difflib.SequenceMatcher(None, sk_ws, sk_gs).ratio() >= 0.90:
                continue
        if (
            len(g_txt) <= 1
            and sp.mean_prob >= 0.05
            and s_i + 1 < len(src_words)
            and any("0" <= c <= "9" for c in src_words[s_i + 1])
        ):
            continue
        if (
            not g_txt
            and not stretched_over_sil
            and sp.mean_prob >= 0.04
            and pk_w >= 0.10
            and any(
                k < len(metas)
                and metas[k].get("is_numeric")
                and k in span_by_idx
                and span_by_idx[k].mean_prob < 0.05
                for k in range(max(0, s_i - 2), min(len(src_words), s_i + 3))
                if k != s_i
            )
        ):
            continue

        if dur_w <= max(0.06, (0.024 if severe_deleted else 0.018) * len(sp.chars)) or pk_w < 0.020 or stretched_over_sil or ultra_crushed or severe_deleted:
            missing_candidates.append((s_i, sp, g_txt, pk_w))
        else:
            # FP fix: utterance-final 'sh'-onset words ('sheet') frequently lose 'sh' in MMS-FA
            if (
                s_i == sorted_indices[-1]
                and w_t.startswith("sh")
                and len(w_t) >= 4
                and sp.mean_prob >= 0.05
                and dur_w >= 0.12
                and pk_w >= 0.10
                and not stretched_over_sil
                and not severe_deleted
                and not ultra_crushed
            ):
                continue
            # Round 19 FP fix: silent-'h' unit word coarticulated after power/rate prefix (e.g. 'kilowatt hour' -> 'da')
            if (
                w_t in {"hour", "hours"}
                and s_i > 0
                and (
                    src_clean[s_i - 1] in {"kilowatt", "megawatt", "gigawatt", "per"}
                    or ((s_i - 1) < len(metas) and metas[s_i - 1].get("is_numeric"))
                )
                and dur_w >= 0.08
                and pk_w >= 0.15
                and not stretched_over_sil
                and any(v in g_txt for v in "aeiou")
            ):
                continue
            raw_disp = src_words[s_i].strip(" ,.;:!?\"'()") or src_clean[s_i]
            flagged_times.append(ws)
            rule4_flagged_indices.add(s_i)
            issues.append({
                "severity": "warning",
                "code": "SUSPECTED_STUTTER",
                "message": (
                    f'Nghi vấn đọc không rõ / méo từ "{raw_disp}" '
                    f'(CTC nghe thành "{g_txt or "..."}") — khoảng {_format_ts(ws)}. Vui lòng nghe lại.'
                ),
                "words": [src_clean[s_i] or raw_disp.lower()],
                "timeRange": [round(ws, 3), round(we, 3)],
                "sourceExcerpt": raw_disp,
                "asrRawExcerpt": g_txt,
                "asrNormalizedExcerpt": g_txt,
                "tokenSource": "ctc_aligner",
                "ctcDetected": True,
                "evidence": f"ctc_garbled_word mean_p={sp.mean_prob:.3f} sim={sim:.2f} greedy='{g_txt}'",
            })

    # Merge adjacent missing words (2+ consecutive missing words -> severity='error')
    if missing_candidates:
        grp: list[tuple[int, CtcCharSpan, str, float]] = [missing_candidates[0]]
        groups_m: list[list[tuple[int, CtcCharSpan, str, float]]] = []
        for item in missing_candidates[1:]:
            if item[0] == grp[-1][0] + 1:
                grp.append(item)
            else:
                groups_m.append(grp)
                grp = [item]
        groups_m.append(grp)

        for mg in groups_m:
            s0_i = mg[0][0]
            s1_i = mg[-1][0]
            ws = float(words_out[s0_i]["startSec"])
            we = float(words_out[s1_i]["endSec"])
            if _already_flagged(ws):
                continue
            flagged_times.append(ws)
            raw_joined = " ".join(src_words[k].strip(" ,.;:!?\"'()") or src_clean[k] for k in range(s0_i, s1_i + 1))
            sev = "error" if len(mg) >= 2 else "warning"
            issues.append({
                "severity": sev,
                "code": "MISSING_WORD",
                "message": (
                    f'Nghi vấn thiếu từ "{raw_joined}" (CTC không nghe thấy âm tương ứng) '
                    f'— khoảng {_format_ts(ws)}. Vui lòng nghe lại.'
                ),
                "words": [src_clean[k] for k in range(s0_i, s1_i + 1) if src_clean[k]],
                "timeRange": [round(ws, 3), round(we, 3)],
                "sourceExcerpt": raw_joined,
                "asrRawExcerpt": "",
                "asrNormalizedExcerpt": "",
                "tokenSource": "ctc_aligner",
                "ctcDetected": True,
                "evidence": f"ctc_missing_word count={len(mg)} mean_p={mg[0][1].mean_prob:.3f}",
            })

    # --- Rule 4b: 3-Layer Partial-Word Distortion Detector (head/middle/tail truncation or dropped consonants) ---
    if not is_cjk_or_thai and lang_short in {"", "en"}:
        _func_4_rule4b = {
            "with", "that", "this", "from", "have", "were", "been", "will", "they", "them",
            "then", "than", "into", "onto", "over", "some", "more", "most", "when", "what",
            "just", "also", "only", "such", "your", "could", "would", "should", "plus",
        }
        rule4b_flagged_indices: set[int] = set(rule4_flagged_indices)
        for mg in locals().get("groups_m", []):
            for item_m in mg:
                rule4b_flagged_indices.add(item_m[0])
        for pos_k, s_i in enumerate(sorted_indices):
            sp = span_by_idx[s_i]
            w_t = "".join(sp.chars)
            is_num_4b = bool(s_i < len(metas) and metas[s_i].get("is_numeric"))
            raw_alpha_num = is_num_4b and len(w_t) >= 5 and (src_words[s_i].strip(" ,.;:!?\"'()") or "").isalpha()
            w_obj = words_out[s_i] if s_i < len(words_out) else None
            ws = float(w_obj["startSec"]) if w_obj else sp.start_sec
            we = float(w_obj["endSec"]) if w_obj else sp.end_sec
            prev_si = sorted_indices[pos_k - 1] if pos_k > 0 else None
            prev_sp = span_by_idx.get(prev_si) if prev_si is not None else None
            next_si = sorted_indices[pos_k + 1] if pos_k + 1 < len(sorted_indices) else None
            next_sp = span_by_idx.get(next_si) if next_si is not None else None

            # High-prob intrusive prefix / duplicated syllable / extreme expansion
            # (e.g. 'Tesla' -> 'tentusla', 'any' -> 'anthony', 'expansion' -> 'expansionsion')
            raw_disp_4b = src_words[s_i].strip(" ,.;:!?\"'()") or src_clean[s_i]
            if (
                s_i not in rule4b_flagged_indices
                and len(sp.chars) >= 3
                and not is_num_4b
                and not _is_numeric_adjacent_unit(s_i, src_words, metas, w_t)
                and sp.mean_prob >= 0.80
                and not _already_flagged(ws)
                and not _already_flagged(we)
            ):
                _gt0_hp = max(0.0, sp.start_sec - 0.01)
                _gt1_hp = (
                    min(sp.end_sec + 0.01, max(sp.end_sec, next_sp.start_sec - 0.01))
                    if next_sp is not None and next_sp.start_sec > sp.end_sec
                    else (sp.end_sec + 0.01)
                )
                _g_hp, _gp_hp = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, _gt0_hp, _gt1_hp)
                if prev_sp is not None and (sp.start_sec - prev_sp.end_sec) <= 0.05 and len(_g_hp) >= 3 and prev_sp.chars and _g_hp[0] == prev_sp.chars[-1] and not w_t.startswith(_g_hp[0]):
                    _g_hp = _g_hp[1:]
                if next_sp is not None and (next_sp.start_sec - sp.end_sec) <= 0.05 and len(_g_hp) >= 3 and next_sp.chars and _g_hp[-1] == next_sp.chars[0] and not w_t.endswith(_g_hp[-1]):
                    _g_hp = _g_hp[:-1]
                _ps_hp = difflib.SequenceMatcher(None, _phonetic_skeleton(w_t), _phonetic_skeleton(_g_hp)).ratio() if _g_hp else 0.0
                _cs_hp = difflib.SequenceMatcher(None, _consonant_skeleton(w_t), _consonant_skeleton(_g_hp)).ratio() if _g_hp else 0.0
                _hp_prefix = bool(
                    len(sp.chars) >= 4
                    and len(_g_hp) >= len(w_t) + 3
                    and _gp_hp >= 0.85
                    and (_g_hp.endswith(w_t[-3:]) or w_t[-3:] in _g_hp[-4:])
                    and _ps_hp < 0.78
                    and _cs_hp < 0.78
                )
                _hp_expand_short = bool(
                    len(sp.chars) >= 3
                    and len(_g_hp) >= len(w_t) + 4
                    and _gp_hp >= 0.92
                    and _g_hp.startswith(w_t[:2])
                    and _g_hp.endswith(w_t[-1])
                    and _ps_hp < 0.78
                )
                _dup_hp = re.search(r"([a-z]{3,4})\1", _g_hp) if _g_hp else None
                _hp_dup_syl = bool(
                    len(sp.chars) >= 5
                    and len(_g_hp) >= len(w_t) + 3
                    and _gp_hp >= 0.80
                    and _dup_hp is not None
                    and re.search(r"([a-z]{3,4})\1", w_t) is None
                )
                _hp_intrusive_s_prefix = bool(
                    len(w_t) >= 5
                    and not (w_t.startswith("s") and _g_hp[:2] == "se")
                    and _gp_hp >= 0.92
                    and len(_g_hp) == len(w_t) + 2
                    and _g_hp.endswith(w_t)
                    and "s" in _g_hp[:2]
                )
                _hp_intrusive_medial_s = bool(
                    len(w_t) >= 5
                    and _gp_hp >= 0.92
                    and len(_g_hp) == len(w_t) + 1
                    and _g_hp.count("s") == w_t.count("s") + 1
                    and any(
                        _g_hp[mi] == "s"
                        and _g_hp[mi - 1] != "s"
                        and _g_hp[mi - 1] != "x"
                        and _g_hp[mi + 1] != "s"
                        and not (_g_hp[mi - 1] == "c" and _g_hp[mi + 1] in ("e", "i", "y"))
                        and not (_g_hp[mi - 1] == "n" and _g_hp[mi + 1] == "l")
                        and (_g_hp[:mi] + _g_hp[mi + 1:]) == w_t
                        for mi in range(1, len(_g_hp) - 1)
                    )
                )
                _hp_dead_pair_drop = bool(
                    len(w_t) >= 10
                    and len(sp.char_probs) == len(w_t)
                    and _gp_hp >= 0.90
                    and _ps_hp < 0.95
                    and len(_g_hp) == len(w_t) - 2
                    and any(
                        max(sp.char_probs[k : k + 2]) < 0.02
                        and w_t[k : k + 2] not in {"gh", "wh", "kn", "wr", "mb", "gn", "ph", "ch"}
                        and (w_t[:k] + w_t[k + 2 :]) == _g_hp
                        for k in range(1, len(w_t) - 2)
                    )
                )
                _hp_medial_insert2 = bool(
                    len(w_t) >= 8
                    and _gp_hp >= 0.95
                    and len(_g_hp) == len(w_t) + 2
                    and _g_hp.startswith(w_t[:4])
                    and _g_hp.endswith(w_t[-4:])
                    and _ps_hp < 0.92
                    and _g_hp.replace("al", "", 1) != w_t
                )
                if _hp_prefix or _hp_expand_short or _hp_dup_syl or _hp_intrusive_s_prefix or _hp_intrusive_medial_s or _hp_dead_pair_drop or _hp_medial_insert2 or (
                    len(w_t) >= 4
                    and _gp_hp >= 0.95
                    and len(_g_hp) == len(w_t) + 2
                    and w_t.endswith("se")
                    and _g_hp.endswith("se")
                    and _g_hp.startswith(w_t[:2])
                    and (_g_hp.count("s") + _g_hp.count("c")) > (w_t.count("s") + w_t.count("c"))
                ):
                    flagged_times.append(ws)
                    rule4b_flagged_indices.add(s_i)
                    issues.append({
                        "severity": "warning",
                        "code": "SUSPECTED_STUTTER",
                        "message": (
                            f'Nghi vấn đọc méo / nuốt một phần từ "{raw_disp_4b}" '
                            f'(CTC nghe thành "{_g_hp}") — khoảng {_format_ts(ws)}. Vui lòng nghe lại.'
                        ),
                        "words": [src_clean[s_i] or raw_disp_4b.lower()],
                        "timeRange": [round(ws, 3), round(we, 3)],
                        "sourceExcerpt": raw_disp_4b,
                        "asrRawExcerpt": _g_hp,
                        "asrNormalizedExcerpt": _g_hp,
                        "tokenSource": "ctc_aligner",
                        "ctcDetected": True,
                        "evidence": (
                            f"ctc_partial_garble mean_p={sp.mean_prob:.3f} last_p={sp.last_char_prob:.3f} "
                            f"psim={_ps_hp:.2f} csim={_cs_hp:.2f} greedy='{_g_hp}'"
                        ),
                    })
                    continue

            _is_num_adj_u = _is_numeric_adjacent_unit(s_i, src_words, metas, w_t)
            _severe_unit_garble = bool(
                _is_num_adj_u
                and len(sp.char_probs) >= 4
                and sp.mean_prob < 0.25
                and max(sp.char_probs[1:]) < 0.01
                and not (s_i >= 1 and metas[s_i - 1].get("is_numeric"))
            )
            # Round 18 pre-filter structural garbles (short tokens or high mean_prob with dead onset/extra consonant)
            if s_i not in rule4b_flagged_indices and not _already_flagged(ws) and not _already_flagged(we) and not is_num_4b:
                _raw_disp_pre = src_words[s_i].strip(" ,.;:!?\"'()") or src_clean[s_i]
                _r18_pre_hit = ""
                _r18_pre_g = ""
                # 1) Intrusive extra onset consonant after silence (e.g. 'rejecting' -> 'projecting')
                _prev_gap_pre = (sp.start_sec - prev_sp.end_sec) if prev_sp is not None else 9.0
                if (
                    _prev_gap_pre >= 0.15
                    and len(w_t) >= 6
                    and len(sp.char_probs) == len(w_t)
                    and min(sp.char_probs[:3]) < 0.01
                ):
                    _g_pre10, _gp_pre10 = _greedy_text_in_window(
                        log_probs, frame_sec, id_to_char, blank_id, max(0.0, sp.start_sec - 0.10), sp.end_sec
                    )
                    if (
                        _gp_pre10 >= 0.90
                        and len(_g_pre10) >= len(w_t) + 1
                        and _g_pre10[0] in {"p", "b", "t", "d", "k", "g", "f", "s", "v", "z"}
                        and _g_pre10[0] != w_t[0]
                        and _g_pre10[1] == w_t[0]
                    ):
                        _r18_pre_hit = "intrusive_onset_after_sil"
                        _r18_pre_g = _g_pre10
                # 2) Short 2-char word expanded into extra syllable before pause (e.g. 'Fi' -> 'fese')
                _next_gap_pre = (next_sp.start_sec - sp.end_sec) if next_sp is not None else 9.0
                if (
                    not _r18_pre_hit
                    and len(w_t) == 2
                    and _next_gap_pre >= 0.12
                    and sp.last_char_prob < 0.02
                ):
                    _gt_2, _gp_2 = _greedy_text_in_window(
                        log_probs, frame_sec, id_to_char, blank_id, max(0.0, sp.start_sec - 0.01), sp.end_sec + 0.01
                    )
                    if len(_gt_2) >= 4 and _gp_2 >= 0.80:
                        _r18_pre_hit = "short_word_extra_syl"
                        _r18_pre_g = _gt_2
                if _r18_pre_hit:
                    flagged_times.append(ws)
                    rule4b_flagged_indices.add(s_i)
                    issues.append({
                        "severity": "warning",
                        "code": "SUSPECTED_STUTTER",
                        "message": (
                            f'Nghi vấn đọc méo / nuốt một phần từ "{_raw_disp_pre}" '
                            f'(CTC nghe thành "{_r18_pre_g or "..."}") — khoảng {_format_ts(ws)}. Vui lòng nghe lại.'
                        ),
                        "words": [src_clean[s_i] or _raw_disp_pre.lower()],
                        "timeRange": [round(ws, 3), round(we, 3)],
                        "sourceExcerpt": _raw_disp_pre,
                        "asrRawExcerpt": _r18_pre_g,
                        "asrNormalizedExcerpt": _r18_pre_g,
                        "tokenSource": "ctc_aligner",
                        "ctcDetected": True,
                        "evidence": (
                            f"ctc_partial_garble mean_p={sp.mean_prob:.3f} last_p={sp.last_char_prob:.3f} "
                            f"rule={_r18_pre_hit} greedy='{_r18_pre_g}'"
                        ),
                    })
                    continue

            if (
                s_i in rule4b_flagged_indices
                or len(sp.chars) < 4
                or (is_num_4b and not raw_alpha_num)
                or (_is_num_adj_u and not _severe_unit_garble)
                or sp.mean_prob < 0.02
                or sp.mean_prob >= 0.80
            ):
                continue

            if _already_flagged(ws) or _already_flagged(we):
                continue
            # Round 19 FP fix: silent-'h' unit word coarticulated after power/rate prefix (e.g. 'kilowatt hour' -> 'a')
            if (
                w_t in {"hour", "hours"}
                and s_i > 0
                and (
                    src_clean[s_i - 1] in {"kilowatt", "megawatt", "gigawatt", "per"}
                    or ((s_i - 1) < len(metas) and metas[s_i - 1].get("is_numeric"))
                )
                and (we - ws) >= 0.08
                and _wave_peak_and_sibilant(env, max(0.0, ws - 0.04), min(env["duration_sec"], we + 0.04))[0] >= 0.15
            ):
                continue
            # FP fix: utterance-final 'sh'-onset words ('sheet') frequently lose 'sh' in MMS-FA
            if (
                next_sp is None
                and w_t.startswith("sh")
                and len(w_t) >= 4
                and sp.mean_prob >= 0.05
                and (we - ws) >= 0.12
                and _wave_peak_and_sibilant(env, ws, we)[0] >= 0.10
            ):
                continue
            gt0 = max(0.0, sp.start_sec - 0.01)
            gt1 = (
                min(sp.end_sec + 0.01, max(sp.end_sec, next_sp.start_sec - 0.01))
                if next_sp is not None and next_sp.start_sec > sp.end_sec
                else (sp.end_sec + 0.01)
            )
            g_tight, gp_tight = _greedy_text_in_window(
                log_probs, frame_sec, id_to_char, blank_id, gt0, gt1
            )
            p_probs = _pronounced_char_probs(sp.chars, sp.char_probs)
            eff_last_p = p_probs[-1] if p_probs else sp.last_char_prob

            # High-precision onset consonant substitution (e.g. 'dollar' -> 'solar') checked before currency exemption
            onset_cons_sub_garble = False
            if (
                not is_num_4b
                and len(w_t) >= 5
                and p_probs
                and p_probs[0] < 0.005
                and sp.mean_prob >= 0.40
                and eff_last_p >= 0.70
                and g_tight
                and len(g_tight) >= len(w_t) - 1
                and gp_tight >= 0.75
                and w_t[0] not in "aeiou"
                and g_tight[0] not in "aeiou"
                and g_tight[0] != w_t[0]
            ):
                _cognate_onset_groups = ({"d", "t"}, {"p", "b"}, {"k", "g", "c", "q"}, {"f", "v"}, {"s", "z", "c"}, {"m", "n"})
                same_cognate = any(w_t[0] in grp and g_tight[0] in grp for grp in _cognate_onset_groups)
                gap_prev_4b = (sp.start_sec - prev_sp.end_sec) if prev_sp is not None else 9.0
                # Round 19 FP fix: voiced stop onset confusion after alveolar stop ('not built' -> 'dult')
                if (
                    w_t[0] in {"b", "d"}
                    and g_tight[0] in {"b", "d"}
                    and prev_sp is not None
                    and prev_sp.chars
                    and prev_sp.chars[-1] in {"t", "d"}
                    and gap_prev_4b <= 0.15
                ):
                    same_cognate = True
                stolen_prev_c = bool(
                    prev_sp is not None
                    and prev_sp.chars
                    and (
                        (gap_prev_4b <= 0.06 and g_tight[0] == prev_sp.chars[-1])
                        or (gap_prev_4b <= 0.04 and prev_sp.chars[-1] in {"t", "d"} and g_tight[0] == "s" and g_tight[1:] == w_t[1:])
                    )
                )
                if not same_cognate and not stolen_prev_c:
                    w0_tid = vocab.get(w_t[0])
                    max_w0_p = 0.0
                    if w0_tid is not None:
                        fo0 = max(0, int(round((sp.start_sec - 0.04) / frame_sec)))
                        fo1 = min(int(log_probs.shape[0]), int(round((sp.start_sec + 0.06) / frame_sec)) + 1)
                        if fo1 > fo0:
                            max_w0_p = float(log_probs[fo0:fo1, w0_tid].exp().max())
                    if max_w0_p < 0.02:
                        onset_cons_sub_garble = True

            if w_t in _CTC_CURRENCY_EXEMPT and not onset_cons_sub_garble:
                continue
            w_norm_gh = (w_t[:-2] + "f") if (w_t.endswith("gh") and g_tight.endswith("f")) else w_t
            tp = _phonetic_skeleton(w_norm_gh)
            gp = _phonetic_skeleton(g_tight)
            tc = _consonant_skeleton(w_norm_gh)
            gc = _consonant_skeleton(g_tight)
            psim = difflib.SequenceMatcher(None, tp, gp).ratio() if (tp and gp) else 0.0
            csim = difflib.SequenceMatcher(None, tc, gc).ratio() if (tc and gc) else 0.0

            # Strip 1 stolen leading boundary character from an immediately preceding word if it improves match
            if (
                prev_sp is not None
                and (sp.start_sec - prev_sp.end_sec) <= 0.05
                and len(g_tight) >= 3
                and prev_sp.chars
                and g_tight[0] == prev_sp.chars[-1]
                and not w_t.startswith(g_tight[0])
            ):
                g_ltrim = g_tight[1:]
                gp_lt = _phonetic_skeleton(g_ltrim)
                gc_lt = _consonant_skeleton(g_ltrim)
                psim_lt = difflib.SequenceMatcher(None, tp, gp_lt).ratio() if (tp and gp_lt) else 0.0
                csim_lt = difflib.SequenceMatcher(None, tc, gc_lt).ratio() if (tc and gc_lt) else 0.0
                if psim_lt > psim or csim_lt > csim:
                    g_tight, gp, gc, psim, csim = g_ltrim, gp_lt, gc_lt, psim_lt, csim_lt

            # Strip 1 stolen trailing boundary character from an immediately following word if it improves match
            if (
                next_sp is not None
                and (next_sp.start_sec - sp.end_sec) <= 0.05
                and len(g_tight) >= 3
                and next_sp.chars
                and g_tight[-1] == next_sp.chars[0]
                and not w_t.endswith(g_tight[-1])
            ):
                g_trim = g_tight[:-1]
                gp_t = _phonetic_skeleton(g_trim)
                gc_t = _consonant_skeleton(g_trim)
                psim_t = difflib.SequenceMatcher(None, tp, gp_t).ratio() if (tp and gp_t) else 0.0
                csim_t = difflib.SequenceMatcher(None, tc, gc_t).ratio() if (tc and gc_t) else 0.0
                if psim_t > psim or csim_t > csim:
                    g_tight, gp, gc, psim, csim = g_trim, gp_t, gc_t, psim_t, csim_t

            # For alphabetic spelled numbers (e.g. 'three' -> 'through'), check severe tail substitution
            # before phonetic-skeleton early exit since 'ee' and 'ough' collapse identically.
            if raw_alpha_num and len(p_probs) >= 5 and min(p_probs[:3]) >= 0.80 and max(p_probs[-2:]) < 0.005 and g_tight and len(g_tight) >= len(w_t) + 1:
                if difflib.SequenceMatcher(None, w_t, g_tight).ratio() < 0.65:
                    raw_disp = src_words[s_i].strip(" ,.;:!?\"'()") or src_clean[s_i]
                    flagged_times.append(ws)
                    rule4b_flagged_indices.add(s_i)
                    issues.append({
                        "severity": "warning",
                        "code": "SUSPECTED_STUTTER",
                        "message": (
                            f'Nghi vấn đọc méo / nuốt một phần từ "{raw_disp}" '
                            f'(CTC nghe thành "{g_tight or "..."}") — khoảng {_format_ts(ws)}. Vui lòng nghe lại.'
                        ),
                        "words": [src_clean[s_i] or raw_disp.lower()],
                        "timeRange": [round(ws, 3), round(we, 3)],
                        "sourceExcerpt": raw_disp,
                        "asrRawExcerpt": g_tight,
                        "asrNormalizedExcerpt": g_tight,
                        "tokenSource": "ctc_aligner",
                        "ctcDetected": True,
                        "evidence": (
                            f"ctc_partial_garble mean_p={sp.mean_prob:.3f} last_p={sp.last_char_prob:.3f} "
                            f"psim={psim:.2f} csim={csim:.2f} greedy='{g_tight}'"
                        ),
                    })
                    continue

            _hard_dropped_ing_stem = bool(
                w_t.endswith("ing")
                and len(w_t) >= 8
                and len(sp.char_probs) == len(w_t)
                and max(sp.char_probs[-3:]) < 0.015
                and min(sp.char_probs[:-4]) >= 0.70
                and sp.char_probs[-4] >= 0.50
            )
            if psim >= 0.90 and csim >= 0.90 and not _hard_dropped_ing_stem:
                continue
            if csim >= 0.99 and psim >= 0.65 and sp.mean_prob >= 0.35:
                continue
            # FP fix: MMS-FA initial 'ch' -> 't' with identical rhyme (e.g. 'churn' -> 'turn')
            if (
                w_t.startswith("ch")
                and g_tight.startswith("t")
                and len(w_t) >= 4
                and len(g_tight) >= 3
                and len(p_probs) >= 4
                and w_t[2:] == g_tight[1:]
                and eff_last_p >= 0.70
                and min(p_probs[2:]) >= 0.70
                and sp.mean_prob >= 0.55
            ):
                continue
            # FP fix: English silent-'w' "whole" + consonant compound (e.g. 'wholesale' -> 'hosell')
            if (
                w_t.startswith("whole")
                and len(w_t) >= 7
                and w_t[5] not in "aeiou"
                and g_tight.startswith("h")
                and len(sp.char_probs) >= 2
                and sp.char_probs[0] < 0.25
                and sp.char_probs[1] >= 0.70
                and sp.mean_prob >= 0.35
            ):
                _w_wh = "ho" + w_t[5:]
                _ps_wh = difflib.SequenceMatcher(None, _phonetic_skeleton(_w_wh), gp).ratio() if gp else 0.0
                _cs_wh = difflib.SequenceMatcher(None, _consonant_skeleton(_w_wh), gc).ratio() if gc else 0.0
                if _ps_wh >= 0.90 and _cs_wh >= 0.90:
                    continue
            # FP fix: empty greedy on moderately voiced token (e.g. 'height')
            if not g_tight and sp.mean_prob >= 0.12 and sp.char_probs and max(sp.char_probs) >= 0.25:
                continue
            # FP fix: empty greedy on strongly-voiced word right before hyphenated/numeric token (e.g. 'twin 10-mile')
            if (
                not g_tight
                and sp.char_probs
                and next_sp is not None
                and (next_sp.start_sec - sp.end_sec) <= 0.12
                and re.search(r"\d", next_sp.raw_word or "")
                and not any(p < 0.005 for p in sp.char_probs)
                and _wave_peak_and_sibilant(env, sp.start_sec, sp.end_sec)[0] >= 0.15
            ):
                continue
            # FP fix: unstressed '-ive' devoicing (e.g. 'massive' -> 'massof')
            if w_t.endswith("ive") and sp.mean_prob >= 0.45 and g_tight in {w_t[:-3] + suf for suf in ("of", "if", "ef", "iv", "ev")}:
                continue
            # FP fix: Greek/proper-name hard 'ch' -> 'c' (e.g. 'Michael' -> 'micele')
            if "ch" in w_t and "c" in g_tight and "ch" not in g_tight:
                _w_ch = w_t.replace("ch", "k")
                _g_ch = re.sub(r"c(?=[ei])", "k", g_tight)
                _psim_ch = difflib.SequenceMatcher(None, _phonetic_skeleton(_w_ch), _phonetic_skeleton(_g_ch)).ratio()
                _csim_ch = difflib.SequenceMatcher(None, _consonant_skeleton(_w_ch), _consonant_skeleton(_g_ch)).ratio()
                if _psim_ch >= 0.85 and _csim_ch >= 0.90:
                    continue
            # FP fix: tight-tail lookahead for '-al/-el/-er' -> '-le/-re' (e.g. 'frugal' -> 'frugle')
            if eff_last_p < 0.02 and w_t.endswith(("al", "el", "er")) and not onset_cons_sub_garble:
                _ext_hi = min(env["duration_sec"], sp.end_sec + 0.05)
                _g_ext, _ = _greedy_text_in_window(log_probs, frame_sec, id_to_char, blank_id, gt0, _ext_hi)
                if next_sp is not None and next_sp.chars and len(_g_ext) >= 3 and _g_ext[-1] == next_sp.chars[0] and not w_t.endswith(_g_ext[-1]):
                    _g_ext = _g_ext[:-1]
                _psim_ext = difflib.SequenceMatcher(None, tp, _phonetic_skeleton(_g_ext)).ratio() if _g_ext else 0.0
                _csim_ext = difflib.SequenceMatcher(None, tc, _consonant_skeleton(_g_ext)).ratio() if _g_ext else 0.0
                if _psim_ext >= 0.88 and _csim_ext >= 0.90:
                    continue
            # FP fix: '-sts' cluster reduction + boundary geminate (e.g. 'analysts' -> 'alas')
            if w_t.endswith("sts") and eff_last_p >= 0.85 and g_tight.endswith("s"):
                _gw_sts, _ = _greedy_text_in_window(
                    log_probs, frame_sec, id_to_char, blank_id, max(0.0, sp.start_sec - 0.06), min(env["duration_sec"], sp.end_sec + 0.02)
                )
                if prev_sp is not None and prev_sp.chars and len(_gw_sts) >= 3 and _gw_sts[0] == prev_sp.chars[-1] and not w_t.startswith(_gw_sts[0]):
                    _gw_sts = _gw_sts[1:]
                if next_sp is not None and next_sp.chars and len(_gw_sts) >= 3 and _gw_sts[-1] == next_sp.chars[0] and not w_t.endswith(_gw_sts[-1]):
                    _gw_sts = _gw_sts[:-1]
                _w_sts_red = w_t[:-3] + "s"
                _psim_sts = difflib.SequenceMatcher(None, _phonetic_skeleton(_w_sts_red), _phonetic_skeleton(_gw_sts)).ratio() if _gw_sts else 0.0
                _csim_sts = difflib.SequenceMatcher(None, _consonant_skeleton(_w_sts_red), _consonant_skeleton(_gw_sts)).ratio() if _gw_sts else 0.0
                if _psim_sts >= 0.78 and _csim_sts >= 0.78:
                    continue
            # FP fix: silent '-ght' + unreleased final 't' (e.g. 'weight' -> 'way', 'freight' -> 'frak')
            if (
                w_t.endswith("ght")
                and len(w_t) >= 5
                and p_probs
                and p_probs[0] >= 0.80
                and (
                    psim >= 0.78
                    or (psim >= 0.74 and len(p_probs) >= 3 and min(p_probs[:2]) >= 0.85 and g_tight.startswith(w_t[:2]))
                )
                and g_tight
                and len(g_tight) >= len(w_t) - 3
                and g_tight[0] == w_t[0]
            ):
                continue
            # FP fix: plural numeric magnitude word blank-suppressed by MMS-FA (e.g. 'hundreds' -> 's')
            if (
                w_t in {"tens", "dozens", "hundreds", "thousands", "millions", "billions", "trillions"}
                and eff_last_p >= 0.45
                and sp.mean_prob >= 0.15
                and g_tight in {"", "s", "z", "ds", "ts", "ns"}
            ):
                continue
            # FP fix: English '-age' /ɪdʒ/ -> 'ed' artifact (e.g. 'footage' -> 'footed')
            if (
                w_t.endswith("age")
                and len(w_t) >= 5
                and sp.mean_prob >= 0.45
                and len(p_probs) >= 4
                and min(p_probs[:-3]) >= 0.85
                and g_tight in {w_t[:-3] + suf for suf in ("ed", "id", "ad", "ej", "ij", "edge", "idge")}
            ):
                continue
            # FP fix: tight pre-numeric boundary before blank-emitting numeric token (e.g. 'Nextel 800', 'late 2026')
            if (
                next_sp is not None
                and next_si is not None
                and next_si < len(metas)
                and metas[next_si].get("is_numeric")
                and next_sp.mean_prob < 0.35
                and (next_sp.start_sec - sp.end_sec) <= 0.05
                and psim >= 0.75
                and g_tight
                and g_tight[0] == w_t[0]
                and not onset_cons_sub_garble
            ):
                continue
            # FP fix: short month/word immediately before numeric year/number token (e.g. 'June 2027' -> 'ju')
            if (
                len(w_t) == 4
                and next_sp is not None
                and next_si is not None
                and next_si < len(metas)
                and metas[next_si].get("is_numeric")
                and (next_sp.start_sec - sp.end_sec) <= 0.04
                and p_probs
                and p_probs[0] >= 0.90
                and g_tight
                and g_tight.startswith(w_t[:2])
                and psim >= 0.75
            ):
                continue
            # FP fix: '-day' word with intact 'day' suffix where MMS-FA loses voiceless fricative/reduced stem (e.g. 'Thursday' -> 'day')
            if (
                w_t.endswith("day")
                and len(w_t) >= 6
                and g_tight == "day"
                and len(p_probs) >= 6
                and min(p_probs[-3:]) >= 0.65
                and max(p_probs[:-3]) >= 0.20
            ):
                continue
            # FP fix: '-tin' vowel-initial word where MMS-FA maps unstressed vowel to 'of' while keeping 't' and 'n' crisp (e.g. 'Austin' -> 'often')
            if (
                w_t.endswith("tin")
                and len(w_t) >= 5
                and w_t[0] in "aeiou"
                and g_tight
                and g_tight[0] in "aeiou"
                and len(g_tight) <= len(w_t)
                and g_tight.endswith("ten")
                and len(p_probs) >= 5
                and p_probs[-3] >= 0.90
                and p_probs[-1] >= 0.90
            ):
                continue
            # FP fix: initial 's' absorbed right after plural '-s/-z' word (e.g. 'carriers spend')
            if (
                w_t.startswith("s")
                and len(w_t) >= 4
                and prev_sp is not None
                and (sp.start_sec - prev_sp.end_sec) <= 0.04
                and prev_sp.chars
                and prev_sp.chars[-1] in {"s", "z"}
                and g_tight
                and g_tight.startswith(w_t[1])
            ):
                _ps_sa = difflib.SequenceMatcher(None, _phonetic_skeleton(w_t[1:]), _phonetic_skeleton(g_tight)).ratio()
                _cs_sa = difflib.SequenceMatcher(None, _consonant_skeleton(w_t[1:]), _consonant_skeleton(g_tight)).ratio()
                if _ps_sa >= 0.80 and _cs_sa >= 0.75:
                    continue
            # FP fix: final 's/z' absorbed into adjacent 's/z'-initial word (e.g. 'Does spinning' -> 'do' / ext='dos', 'comments section' -> 'common' / ext='commons')
            if (
                w_t.endswith(("s", "z"))
                and len(w_t) >= 3
                and next_sp is not None
                and (next_sp.start_sec - sp.end_sec) <= 0.075
                and next_sp.chars
                and next_sp.chars[0] in {"s", "z"}
            ):
                _g_sib_ext, _ = _greedy_text_in_window(
                    log_probs, frame_sec, id_to_char, blank_id, gt0, min(env["duration_sec"], sp.end_sec + 0.075)
                )
                if _g_sib_ext:
                    _g_sib_p = _phonetic_skeleton(_g_sib_ext)
                    _g_sib_c = _consonant_skeleton(_g_sib_ext)
                    _ps_se = difflib.SequenceMatcher(None, tp, _g_sib_p).ratio()
                    _cs_se = difflib.SequenceMatcher(None, tc, _g_sib_c).ratio()
                    if _ps_se >= 0.85 and _cs_se >= 0.90:
                        continue
                    if w_t.endswith("ts") and (g_tight.endswith("s") or _g_sib_ext.endswith("s") or _g_sib_ext.endswith("se")):
                        _w_ts_red = w_t[:-2] + "s"
                        _cand_ts = (
                            g_tight
                            if g_tight.endswith("s")
                            else (
                                _g_sib_ext[:-1]
                                if (_g_sib_ext.endswith("se") and next_sp.chars and len(next_sp.chars) >= 2 and next_sp.chars[1] == "e")
                                else _g_sib_ext
                            )
                        )
                        _ps_ts = difflib.SequenceMatcher(None, _phonetic_skeleton(_w_ts_red), _phonetic_skeleton(_cand_ts)).ratio()
                        _cs_ts = difflib.SequenceMatcher(None, _consonant_skeleton(_w_ts_red), _consonant_skeleton(_cand_ts)).ratio()
                        if _ps_ts >= 0.85 and _cs_ts >= 0.90:
                            continue
                    if len(w_t) == 4 and w_t[0] == "d" and _g_sib_ext.startswith("t"):
                        _w_dt_ref = "t" + w_t[1:]
                        _ps_dt = difflib.SequenceMatcher(None, _phonetic_skeleton(_w_dt_ref), _g_sib_p).ratio()
                        _cs_dt = difflib.SequenceMatcher(None, _consonant_skeleton(_w_dt_ref), _g_sib_c).ratio()
                        if _ps_dt >= 0.85 and _cs_dt >= 0.90:
                            continue
            # FP fix: unreleased '-ed' before nasal/stop onset (e.g. 'earned nest' -> 'ern')
            if (
                w_t.endswith("ed")
                and len(w_t) >= 5
                and next_sp is not None
                and (next_sp.start_sec - sp.end_sec) <= 0.06
                and next_sp.chars
                and next_sp.chars[0] in {"n", "m", "t", "d"}
            ):
                _g_ed_ext, _ = _greedy_text_in_window(
                    log_probs, frame_sec, id_to_char, blank_id, gt0, min(env["duration_sec"], sp.end_sec + 0.04)
                )
                if _g_ed_ext:
                    _ps_ee = difflib.SequenceMatcher(None, _phonetic_skeleton(w_t[:-2]), _phonetic_skeleton(_g_ed_ext)).ratio()
                    _cs_ee = difflib.SequenceMatcher(None, _consonant_skeleton(w_t[:-2]), _consonant_skeleton(_g_ed_ext)).ratio()
                    if _ps_ee >= 0.85 and _cs_ee >= 0.90:
                        continue
            # FP fix: 4-char word final sonorant geminate or bilabial /n/+/m/ assimilation absorbed into next word
            # (e.g. 'mean nothing' -> 'me', 'Elon Musk' -> 'elam')
            if (
                len(w_t) == 4
                and w_t[-1] in {"n", "m", "l", "r"}
                and next_sp is not None
                and (next_sp.start_sec - sp.end_sec) <= 0.06
                and next_sp.chars
                and (
                    next_sp.chars[0] == w_t[-1]
                    or (w_t[-1] == "n" and next_sp.chars[0] == "m")
                )
            ):
                _g_gem_ext, _ = _greedy_text_in_window(
                    log_probs, frame_sec, id_to_char, blank_id, gt0, min(env["duration_sec"], sp.end_sec + 0.04)
                )
                if _g_gem_ext:
                    _w_gem_ref = (w_t[:-1] + "m") if (w_t[-1] == "n" and next_sp.chars[0] == "m") else w_t
                    _ps_ge = difflib.SequenceMatcher(None, _phonetic_skeleton(_w_gem_ref), _phonetic_skeleton(_g_gem_ext)).ratio()
                    _cs_ge = difflib.SequenceMatcher(None, _consonant_skeleton(_w_gem_ref), _consonant_skeleton(_g_gem_ext)).ratio()
                    if _ps_ge >= 0.85 and _cs_ge >= 0.90:
                        continue

            # FP fix: 4-char '-tt' word immediately before single-letter acronym token (e.g. 'Watt E V' -> 'wa')
            if (
                len(w_t) == 4
                and w_t.endswith("tt")
                and next_sp is not None
                and len(next_sp.chars) == 1
                and (next_sp.start_sec - sp.end_sec) <= 0.12
                and sp.mean_prob >= 0.30
                and len(sp.char_probs) == 4
                and min(sp.char_probs[:2]) >= 0.55
                and g_tight == w_t[:2]
            ):
                continue
            # FP fix: silent-'g' '-gned' word after a t/d-final word (e.g. 'Instead, signed' -> 'tine')
            if (
                w_t.endswith("gned")
                and sp.mean_prob >= 0.40
                and len(sp.char_probs) >= 6
                and min(sp.char_probs[-5], sp.char_probs[-3], sp.char_probs[-2]) >= 0.75
                and g_tight
                and g_tight.endswith("ne")
                and prev_sp is not None
                and prev_sp.chars
                and prev_sp.chars[-1] in {"t", "d"}
            ):
                continue

            # FP fix: utterance-final 4-char nasal-fade word (e.g. 'Starlink name.' -> 'ne')
            if (
                next_sp is None
                and len(w_t) == 4
                and w_t.endswith(("me", "ne"))
                and sp.char_probs
                and sp.char_probs[0] >= 0.90
                and g_tight
                and g_tight.startswith(w_t[0])
                and psim >= 0.75
                and _wave_peak_and_sibilant(env, sp.start_sec, sp.end_sec)[0] >= 0.03
            ):
                continue

            # FP fix: bilabial-stop + sibilant sandwich on 'based' (e.g. 'app-based Cybercab' -> 'a')
            if (
                w_t == "based"
                and prev_sp is not None
                and (sp.start_sec - prev_sp.end_sec) <= 0.02
                and prev_sp.chars
                and prev_sp.chars[-1] in {"p", "b"}
                and next_sp is not None
                and (next_sp.start_sec - sp.end_sec) <= 0.06
                and next_sp.chars
                and next_sp.chars[0] in {"s", "c", "z"}
                and len(sp.char_probs) == 5
                and sp.char_probs[1] >= 0.70
                and g_tight
                and "a" in g_tight
            ):
                continue
            # FP fix: German '-cht' proper-name cluster (e.g. 'Herrenknecht' -> 'hearingtneck')
            if (
                w_t.endswith("cht")
                and len(w_t) >= 8
                and sp.mean_prob >= 0.55
                and len(sp.char_probs) >= 8
                and min(sp.char_probs[:2]) >= 0.85
                and psim >= 0.70
            ):
                continue

            # Exempt 4-char function words unless severely replaced by a much longer unrelated word
            if w_t in _func_4_rule4b:
                severe_func_sub = bool(
                    sp.mean_prob < 0.45
                    and eff_last_p < 0.02
                    and len(g_tight) >= len(w_t) + 2
                    and psim < 0.45
                    and csim < 0.40
                )
                if not severe_func_sub:
                    continue

            # For alphabetic spelled numbers (e.g. 'twenty' -> 'twee', 'eighteen' -> 'eight'), only flag unambiguous half-word cuts or tail substitutions
            if raw_alpha_num:
                half_cut_num = bool(
                    (
                        len(p_probs) >= 5
                        and min(p_probs[:3]) >= 0.85
                        and max(p_probs[-3:]) < 0.02
                        and g_tight
                        and len(g_tight) <= len(w_t) - 2
                        and psim < 0.72
                    )
                    or (
                        w_t.endswith("teen")
                        and len(p_probs) >= 5
                        and min(p_probs[:3]) >= 0.40
                        and max(p_probs[-2:]) < 0.03
                        and p_probs[-1] < 0.005
                        and g_tight
                        and len(g_tight) <= len(w_t) - 3
                        and psim < 0.72
                    )
                )
                num_tail_sub = bool(
                    (
                        len(p_probs) >= 5
                        and min(p_probs[:3]) >= 0.80
                        and max(p_probs[-2:]) < 0.005
                        and g_tight
                        and len(g_tight) >= len(w_t) + 1
                        and psim < 0.65
                    )
                    or (
                        len(p_probs) >= 6
                        and w_t in {"million", "billion", "trillion", "thousand", "hundred"}
                        and min(p_probs[:2]) >= 0.75
                        and max(p_probs[-2:]) < 0.01
                        and sp.mean_prob < 0.60
                        and g_tight
                        and len(g_tight) >= len(w_t) - 1
                        and psim < 0.75
                    )
                )
                if not (half_cut_num or num_tail_sub):
                    continue

            # Skip possessive `'s` cluster assimilation when stem before `'s` is intact (e.g. "Musk's" -> "mus"/"must")
            if "'" in w_t and w_t.endswith("'s") and len(p_probs) >= 3 and not onset_cons_sub_garble:
                stem_mean_p = sum(p_probs[:-1]) / float(len(p_probs) - 1)
                if stem_mean_p >= 0.45 and csim >= 0.65:
                    continue
                if len(p_probs) >= 4 and stem_mean_p >= 0.55 and min(p_probs[:3]) >= 0.85 and psim >= 0.65 and csim >= 0.50:
                    continue

            # Preceding blank-emitted or tight-boundary numeric word shifted onset slightly left (e.g. "2026, Tesla's")
            if (
                prev_sp is not None
                and prev_si is not None
                and prev_si < len(metas)
                and metas[prev_si].get("is_numeric")
                and (prev_sp.mean_prob < 0.45 or (sp.start_sec - prev_sp.end_sec) <= 0.02)
                and eff_last_p >= 0.70
            ):
                _g_cs_nb = _consonant_skeleton(g_tight)
                _w_cs_nb = _consonant_skeleton(w_t)
                if (
                    eff_last_p >= 0.85
                    and (sp.end_sec - sp.start_sec) <= 0.22
                    and g_tight
                    and len(g_tight) >= 3
                    and (w_t.endswith(g_tight) or (len(_g_cs_nb) >= 2 and _w_cs_nb.endswith(_g_cs_nb)))
                ):
                    continue
                if (
                    len(p_probs) >= 4
                    and min(p_probs[-2:]) >= 0.75
                    and (we - ws) <= 0.18
                    and g_tight
                    and len(g_tight) >= 2
                    and w_t.endswith(g_tight)
                ):
                    continue
                _g_wide_lo = max(0.0, sp.start_sec - 0.25) if prev_sp.mean_prob < 0.10 else max(prev_sp.start_sec, sp.start_sec - 0.25)
                g_wide, _ = _greedy_text_in_window(
                    log_probs, frame_sec, id_to_char, blank_id, _g_wide_lo, gt1
                )
                gp_wide = _phonetic_skeleton(g_wide)
                if (gp_wide and difflib.SequenceMatcher(None, tp, gp_wide).ratio() >= 0.78) or (tp and tp in gp_wide):
                    continue

            # Adjacent /s/-cluster unaspirated stop voicing assimilation ("overcast skies" -> "gys")
            if (
                prev_sp is not None
                and prev_si is not None
                and (sp.start_sec - prev_sp.end_sec) <= 0.06
                and src_clean[prev_si].endswith(("s", "st", "sk", "sp", "ce", "se"))
                and eff_last_p >= 0.85
                and (
                    (w_t.startswith("sk") and g_tight.startswith("g"))
                    or (w_t.startswith("sp") and g_tight.startswith("b"))
                    or (w_t.startswith("st") and g_tight.startswith("d"))
                )
            ):
                continue

            # Anchor-intact medial reduction (e.g. "Nashville" -> "national"/"nasalto" with intact 'na-' + '-l')
            if (
                len(p_probs) >= 5
                and p_probs[0] >= 0.85
                and p_probs[1] >= 0.85
                and p_probs[-1] >= 0.85
                and len(g_tight) >= len(w_t) - 2
                and g_tight.startswith(w_t[:2])
                and (g_tight.endswith(w_t.rstrip("e")[-1]) or (w_t.endswith("lle") and "l" in g_tight[-3:]))
            ):
                continue

            # Collateral boundary shift immediately after an already-flagged adjacent missing/garbled word
            if (
                prev_si is not None
                and prev_si in rule4b_flagged_indices
                and prev_si < len(words_out)
                and (ws - float(words_out[prev_si]["endSec"])) <= 0.05
                and eff_last_p >= 0.85
                and g_tight
                and len(g_tight) >= 3
                and w_t.endswith(g_tight)
            ):
                continue

            # Skip regular past-tense `-ed` unreleased stop assimilation before an adjacent stop onset
            if (
                w_t.endswith(("ked", "ped", "ged", "ched", "shed", "fed"))
                and next_sp is not None
                and (next_sp.start_sec - sp.end_sec) < 0.08
                and next_sp.chars
                and next_sp.chars[0] in {"t", "d", "p", "b", "k", "g"}
                and psim >= 0.70
                and csim >= 0.75
            ):
                continue

            # Round 18 FP guard: geminate final stop (with optional silent -e) before same-onset word (e.g. 'coupe pulls')
            if len(w_t) <= 6 and next_sp is not None and next_sp.chars and (next_sp.start_sec - sp.end_sec) <= 0.04:
                _stem_c = w_t[:-1] if (w_t.endswith("e") and len(w_t) >= 3) else w_t
                _c_end = _stem_c[-1] if _stem_c else ""
                if (
                    _c_end in {"p", "b", "t", "d", "k", "g"}
                    and next_sp.chars[0] == _c_end
                    and len(sp.char_probs) >= 2
                    and min(sp.char_probs[:2]) >= 0.90
                    and g_tight
                    and g_tight[0] == w_t[0]
                    and len(g_tight) >= len(w_t) - 2
                ):
                    _g_tail6, _ = _greedy_text_in_window(
                        log_probs, frame_sec, id_to_char, blank_id, sp.end_sec, min(env["duration_sec"], sp.end_sec + 0.06)
                    )
                    if _c_end in _g_tail6:
                        continue

            # Round 19 FP guard: utterance-final '-tion'/'-sion' soft nasal fade (e.g. 'inflation' -> 'inflatia')
            if (
                next_sp is None
                and len(w_t) >= 7
                and w_t.endswith(("tion", "sion"))
                and len(sp.char_probs) == len(w_t)
                and min(sp.char_probs[:-2]) >= 0.70
                and g_tight.startswith(w_t[:-3])
            ):
                continue

            # Round 19 FP guard: proper name with foreign 'eu' digraph + flap + trailing sibilant assimilation (e.g. 'Reuters showed')
            if (
                raw_disp_4b
                and raw_disp_4b[0].isupper()
                and "eu" in w_t
                and len(w_t) >= 6
                and w_t.endswith("s")
                and next_sp is not None
                and next_sp.chars
                and next_sp.chars[0] in {"s", "z"}
                and (next_sp.start_sec - sp.end_sec) <= 0.06
                and sp.char_probs
                and sp.char_probs[0] >= 0.90
                and sp.mean_prob >= 0.40
                and g_tight
                and g_tight[0] == w_t[0]
                and len(g_tight) >= len(w_t) - 2
                and psim >= 0.70
            ):
                continue

            # Round 20 FP guard: silent-'wr' + '-sts' word (e.g. 'wrists' -> 'ris')
            if (
                w_t.startswith("wr")
                and w_t.endswith("sts")
                and sp.mean_prob >= 0.40
                and g_tight in {w_t[1:-2], w_t[1:-1]}
            ):
                continue

            dropped_cons = len(gc) < len(tc)
            dropped_final_syllable = bool(tp.endswith("a") and (not gp or not gp.endswith("a")) and not gp.startswith(tp))
            is_utt_final_ing = bool(
                w_t.endswith("ing")
                and (s_i + 1 < len(delims) and re.search(r"[.!?]", delims[s_i + 1]))
                and (w_t[:-3] in g_tight or w_t[:-4] in g_tight)
            )
            utt_final_ing_soft_fade = bool(
                is_utt_final_ing
                and next_sp is None
                and psim >= 0.70
                and csim >= 0.75
                and not (len(sp.char_probs) >= 5 and max(sp.char_probs[-3:]) < 0.03 and gp_tight >= 0.90)
            )
            if len(sp.chars) == 4:
                tail_collapsed = bool(
                    (
                        sp.mean_prob < 0.52
                        and len(sp.char_probs) == 4
                        and max(sp.char_probs[-2:]) < 0.12
                        and len(g_tight) < len(w_t)
                        and dropped_cons
                        and (psim < 0.85 or csim < 0.80)
                    )
                    or (
                        sp.mean_prob < 0.45
                        and eff_last_p < 0.02
                        and psim < 0.55
                        and csim < 0.50
                        and len(g_tight) >= 4
                    )
                    or (
                        sp.mean_prob < 0.35
                        and len(sp.char_probs) == 4
                        and max(sp.char_probs[-2:]) < 0.01
                        and psim < 0.72
                        and csim < 0.65
                    )
                    or (
                        sp.mean_prob < 0.55
                        and p_probs
                        and p_probs[0] < 0.005
                        and eff_last_p < 0.12
                        and csim < 0.40
                        and psim < 0.70
                    )
                )
                window_collapsed = False
            else:
                tail_collapsed = bool(
                    not utt_final_ing_soft_fade
                    and sp.mean_prob < 0.52
                    and len(p_probs) >= 4
                    and eff_last_p < 0.10
                    and (
                        dropped_cons
                        or dropped_final_syllable
                        or (eff_last_p < 0.005 and csim <= 0.67 and len(g_tight) <= len(w_t) - 2)
                    )
                    and (psim < 0.74 or csim < 0.68)
                )
                window_collapsed = bool(
                    not utt_final_ing_soft_fade
                    and sp.mean_prob < 0.52
                    and len(p_probs) >= 4
                    and any(max(p_probs[k : k + 3]) < 0.12 for k in range(len(p_probs) - 2))
                    and dropped_cons
                    and ((psim < 0.78 and csim < 0.78) or csim < 0.68)
                )

            # High-precision FN recovery triggers (extend mean_prob ceiling up to 0.80 for structural collapses)
            mid4_collapsed = bool(
                not utt_final_ing_soft_fade
                and len(p_probs) >= 6
                and any(
                    (len(gp) < len(tp) and max(p_probs[k : k + 4]) < 0.08 and psim < 0.86)
                    or (
                        len(gp) < len(tp)
                        and len(p_probs) >= 10
                        and (
                            max(p_probs[k : k + 4]) < 0.03
                            or (max(p_probs[k : k + 4]) < 0.08 and sum(1 for p in p_probs[k : k + 4] if p < 0.015) >= 3)
                        )
                        and len(gp) <= len(tp) - 2
                        and psim < 0.91
                    )
                    or (len(gp) <= len(tp) and max(p_probs[k : k + 4]) < 0.005 and eff_last_p < 0.01 and psim < 0.85)
                    for k in range(len(p_probs) - 3)
                )
            )
            crisp_suffix_cut = bool(
                len(p_probs) >= 5
                and max(p_probs[-2:]) < 0.015
                and (min(p_probs[:-2]) >= 0.30 or (w_t.endswith("ly") and max(p_probs[-2:]) < 0.005 and min(p_probs[:-2]) >= 0.20 and not g_tight.endswith("y")))
                and (dropped_cons or csim < 0.76)
                and sorted(tc) != sorted(gc)
                and not w_t.endswith("ed")
                and not is_utt_final_ing
                and "'" not in w_t
                and (
                    psim < 0.85
                    or (max(p_probs[-2:]) < 0.005 and len(g_tight) <= len(w_t) - 2 and psim < 0.88)
                )
            )
            tail3_collapsed = bool(
                (
                    not utt_final_ing_soft_fade
                    and len(p_probs) >= 6
                    and min(p_probs[:3]) >= 0.45
                    and max(p_probs[-3:]) < 0.18
                    and sum(1 for p in p_probs[-3:] if p < 0.08) >= 2
                    and not w_t.endswith("ed")
                    and ((dropped_cons and psim <= 0.82 and csim <= 0.80) or (not dropped_cons and psim < 0.75 and csim <= 0.76))
                )
                or (
                    not utt_final_ing_soft_fade
                    and len(p_probs) >= 6
                    and min(p_probs[:2]) >= 0.60
                    and max(p_probs[-3:]) < 0.01
                    and dropped_cons
                    and psim <= 0.86
                    and csim <= 0.86
                )
            )
            low_prob_garble = bool(
                (
                    (len(p_probs) >= 5 or (len(w_t) >= 6 and len(p_probs) >= 4))
                    and sp.mean_prob < 0.42
                    and sum(1 for p in p_probs if p < 0.08) >= 2
                    and ((psim < 0.65 and csim < 0.55) or (psim < 0.70 and csim < 0.50))
                )
                or (
                    len(w_t) >= 5
                    and len(p_probs) >= 3
                    and sp.mean_prob < 0.30
                    and sum(1 for p in sp.char_probs if p < 0.01) >= 2
                    and g_tight
                    and g_tight[0] != w_t[0]
                    and psim < 0.70
                    and csim <= 0.50
                )
            )
            head_collapsed = bool(
                len(p_probs) >= 6
                and sum(1 for p in p_probs[:3] if p < 0.15) >= 2
                and abs(len(gc) - len(tc)) >= 2
                and csim < 0.70
            )
            mid_syncope_collapse = (
                len(w_t) <= 10
                and (
                    (
                        (psim < 0.84 or csim < 0.80)
                        and (
                            (
                                len(p_probs) >= 6
                                and len(gp) < len(tp)
                                and len(g_tight) <= len(w_t) - 2
                                and any(
                                    max(p_probs[k : k + 2]) < 0.005
                                    and max(p_probs[:k]) >= 0.50
                                    and max(p_probs[k + 2 :]) >= 0.75
                                    for k in range(1, len(p_probs) - 3)
                                )
                            )
                            or (
                                len(p_probs) >= 6
                                and len(gp) < len(tp)
                                and len(g_tight) <= len(w_t) - 2
                                and any(
                                    (
                                        max(p_probs[k : k + 3]) < 0.02
                                        and max(p_probs[:k]) >= 0.50
                                        and max(p_probs[k + 3 :]) >= 0.75
                                    )
                                    or (
                                        max(p_probs[k : k + 3]) < 0.005
                                        and max(p_probs[:k]) >= 0.40
                                        and max(p_probs[k + 3 :]) >= 0.75
                                    )
                                    for k in range(1, len(p_probs) - 4)
                                )
                            )
                        )
                    )
                    or (
                        len(p_probs) >= 6
                        and len(gp) < len(tp)
                        and len(g_tight) <= len(w_t) - 2
                        and psim < 0.89
                        and any(
                            max(p_probs[k : k + 2]) < 0.005
                            and max(p_probs[:k]) >= 0.80
                            and max(p_probs[k + 2 :]) >= 0.80
                            for k in range(1, len(p_probs) - 3)
                        )
                    )
                )
            )
            _dup_syl_m = re.search(r"([a-z]{2,3})\1", gp) if gp else None
            duplicated_syllable_garble = bool(
                len(w_t) >= 6
                and len(g_tight) >= len(w_t) + 2
                and gp
                and tp
                and not (psim >= 0.88 and csim >= 0.85)
                and _dup_syl_m is not None
                and any(v in _dup_syl_m.group(1) for v in "aeiou")
                and re.search(r"([a-z]{2,3})\1", tp) is None
            )
            tail_sub_collapse = bool(
                len(p_probs) >= 6
                and eff_last_p < 0.005
                and csim <= 0.67
                and len(gc) == len(tc)
            )
            head2_sub_collapse = bool(
                len(w_t) >= 6
                and len(p_probs) >= 5
                and max(p_probs[:2]) < 0.01
                and min(p_probs[2:4]) >= 0.70
                and g_tight
                and g_tight[0] != w_t[0]
                and psim < 0.82
                and (csim < 0.78 or (csim < 0.82 and len(g_tight) <= len(w_t) - 2))
            )
            tail_drop_mid_p = bool(
                len(p_probs) >= 6
                and sp.mean_prob < 0.68
                and eff_last_p < 0.02
                and dropped_cons
                and csim <= 0.60
                and psim < 0.80
                and not w_t.endswith("ed")
                and not is_utt_final_ing
                and "'" not in w_t
            )
            severe_func_or_num_hit = (w_t in _func_4_rule4b) or raw_alpha_num
            low_p_severe_collapse = bool(
                sp.mean_prob < 0.12
                and len(sp.chars) >= 4
                and len(p_probs) >= 3
                and psim < 0.75
                and csim < 0.85
            )
            # Initial 'sh' -> 'ch' substitution with collapsed 's' onset (e.g. 'sheet' -> 'cheet')
            sh_to_ch_garble = False
            if (
                w_t.startswith("sh")
                and len(p_probs) >= 4
                and p_probs[0] < 0.03
                and g_tight.startswith("ch")
            ):
                s_id_4b = vocab.get("s")
                z_id_4b = vocab.get("z")
                fo0 = max(0, int(round((sp.start_sec - 0.02) / frame_sec)))
                fo1 = min(int(log_probs.shape[0]), int(round((sp.start_sec + 0.06) / frame_sec)) + 1)
                max_sz_on = 0.0
                if fo1 > fo0:
                    sub_on = log_probs[fo0:fo1].exp()
                    for tid in (s_id_4b, z_id_4b):
                        if tid is not None:
                            max_sz_on = max(max_sz_on, float(sub_on[:, tid].max()))
                if max_sz_on < 0.05:
                    sh_to_ch_garble = True
            # Medial 2-char collapse with inserted extra syllable ('tidying' -> 'tightting', 'radar' -> 'reatearh')
            medial_expand_garble = bool(
                (
                    len(p_probs) >= 6
                    and len(g_tight) >= len(w_t) + 2
                    and psim < 0.78
                    and any(
                        max(p_probs[k : k + 2]) < 0.10 and min(p_probs[k : k + 2]) < 0.005
                        for k in range(1, len(p_probs) - 2)
                    )
                )
                or (
                    len(p_probs) >= 5
                    and len(g_tight) >= len(w_t) + 3
                    and psim < 0.78
                    and any(p < 0.005 for p in p_probs[1:-1])
                )
            )
            # Dropped negation contraction (e.g. "hasn't" -> "has an")
            neg_contraction_drop = bool(
                w_t.endswith("n't")
                and len(sp.char_probs) >= 4
                and sp.last_char_prob < 0.01
                and sp.char_probs[-3] < 0.05
                and not g_tight.endswith(("t", "d", "nt"))
                and not (
                    next_sp is not None
                    and (next_sp.start_sec - sp.end_sec) <= 0.04
                    and next_sp.chars
                    and next_sp.chars[0] in "aeiou"
                    and len(sp.char_probs) >= 5
                    and min(sp.char_probs[:3]) >= 0.85
                )
            )

            # Multi-dead-character garble (e.g. 'liability' -> 'liswilly', 'megacharger' -> 'mesharter',
            # 'pedals' -> 'pills', 'sedans' -> 'cidents', 'herrenknecht's' -> 'herinknex')
            _dead02_cnt = sum(1 for p in p_probs if p < 0.02)
            _dead05_cnt = sum(1 for p in p_probs if p < 0.05)
            multi_dead_char_garble = bool(
                (
                    len(p_probs) >= 7
                    and sp.mean_prob < 0.45
                    and _dead05_cnt >= 4
                    and psim < 0.82
                    and csim < 0.78
                )
                or (
                    len(p_probs) >= 5
                    and sp.mean_prob < 0.62
                    and _dead02_cnt >= 3
                    and (_dead02_cnt / float(len(p_probs))) >= 0.25
                    and g_tight
                    and g_tight != w_t
                    and (psim < 0.95 or len(g_tight) != len(w_t))
                    and not (w_t.endswith("ted") and g_tight.endswith(("did", "ded")))
                    and not any(
                        dg in w_t
                        for dg in ("sch", "ttg", "oe", "eu", "pb", "gh", "kn", "wr", "mb", "gn", "ough", "eigh", "ph", "ui", "qu")
                    )
                )
                or (
                    len(p_probs) >= 6
                    and sp.mean_prob < 0.40
                    and _dead05_cnt >= 2
                    and psim < 0.72
                    and csim < 0.72
                    and g_tight
                    and len(g_tight) <= len(w_t) - 2
                )
            )
            # Initial s-cluster onset drop (e.g. 'still' -> 'tal')
            s_cluster_onset_drop = False
            if (
                len(w_t) >= 5
                and sp.mean_prob < 0.40
                and p_probs
                and p_probs[0] < 0.005
                and w_t.startswith(("st", "sp", "sk", "sl", "sm", "sn", "sw"))
                and g_tight
                and g_tight.startswith(w_t[1])
                and len(g_tight) <= len(w_t) - 2
            ):
                s_id_sc = vocab.get("s")
                z_id_sc = vocab.get("z")
                fo0_sc = max(0, int(round((sp.start_sec - 0.02) / frame_sec)))
                fo1_sc = min(int(log_probs.shape[0]), int(round((sp.start_sec + 0.06) / frame_sec)) + 1)
                max_s_onset = 0.0
                if fo1_sc > fo0_sc:
                    sub_sc = log_probs[fo0_sc:fo1_sc].exp()
                    for tid in (s_id_sc, z_id_sc):
                        if tid is not None:
                            max_s_onset = max(max_s_onset, float(sub_sc[:, tid].max()))
                if max_s_onset < 0.02:
                    s_cluster_onset_drop = True

            # Over-expanded low-prob garble (e.g. 'Cybercab' -> 'sybershicerp')
            over_expanded_garble = bool(
                len(p_probs) >= 6
                and sp.mean_prob < 0.48
                and eff_last_p < 0.02
                and len(g_tight) >= len(w_t) + 3
                and psim < 0.72
                and csim < 0.70
            )
            # Dead onset / medial collapse on 5-6 char words (e.g. 'query' -> 'cry', 'worse' -> 'were', 'outlet' -> 'elet')
            dead_onset_or_medial_5_6 = bool(
                (
                    len(p_probs) == 5
                    and sp.mean_prob < 0.42
                    and max(p_probs[:3]) < 0.05
                    and min(p_probs[3:]) >= 0.65
                    and g_tight
                    and g_tight[0] != w_t[0]
                    and len(g_tight) <= len(w_t) - 2
                )
                or (
                    len(p_probs) == 5
                    and sp.mean_prob < 0.45
                    and p_probs[0] < 0.005
                    and max(p_probs[:2]) < 0.05
                    and min(p_probs[2:4]) >= 0.60
                    and g_tight
                    and g_tight[0] != w_t[0]
                    and len(g_tight) <= len(w_t) - 2
                )
                or (
                    len(p_probs) == 5
                    and sp.mean_prob < 0.45
                    and sum(1 for p in p_probs[1:4] if p < 0.08) >= 3
                    and min(p_probs[1:4]) < 0.005
                    and g_tight
                    and g_tight != w_t
                    and len(gc) < len(tc)
                    and psim < 0.88
                    and csim <= 0.82
                )
                or (
                    len(p_probs) >= 6
                    and sp.mean_prob < 0.58
                    and any(max(p_probs[k : k + 2]) < 0.01 for k in range(1, 3))
                    and min(p_probs[-3:]) >= 0.85
                    and g_tight
                    and len(g_tight) <= len(w_t) - 2
                    and len(gc) < len(tc)
                    and psim < 0.90
                    and csim <= 0.82
                )
            )
            ce_coda_drop = bool(
                len(p_probs) == 4
                and w_t.endswith("ce")
                and p_probs[2] < 0.005
                and min(p_probs[0], p_probs[1], p_probs[3]) >= 0.85
                and g_tight == (w_t[:2] + w_t[3])
            )
            long_word_dead_medial_sub = bool(
                len(p_probs) >= 8
                and sp.mean_prob < 0.72
                and _dead02_cnt >= 3
                and any(max(p_probs[k : k + 2]) < 0.015 for k in range(2, len(p_probs) - 2))
                and g_tight
                and g_tight != w_t
                and csim < 0.78
            )
            # Round 14 FN recovery rules
            extra_syl_expand_garble = bool(
                len(w_t) >= 5
                and len(g_tight) >= len(w_t) + 3
                and gp_tight >= 0.72
                and psim < 0.85
                and len(gc) >= len(tc) + 1
                and p_probs
                and min(p_probs) < 0.18
                and not w_t.endswith("ed")
                and "'" not in w_t
                and "gh" not in w_t
            )
            dead_pair_extra_cons_garble = bool(
                len(w_t) >= 7
                and gp_tight >= 0.90
                and len(gc) >= len(tc) + 2
                and sum(1 for p in sp.char_probs if p < 0.005) >= 2
                and psim < 0.85
            )
            dead_onset_vowel_extra_cons = bool(
                len(w_t) >= 5
                and w_t[0] in "aeiou"
                and p_probs
                and p_probs[0] < 0.005
                and g_tight
                and g_tight[0] != w_t[0]
                and len(g_tight) >= len(w_t) + 1
                and len(gc) > len(tc)
                and gp_tight >= 0.80
                and psim < 0.70
            )
            long_word_medial_cons_sub = bool(
                len(w_t) >= 8
                and len(tc) >= 5
                and csim <= 0.67
                and psim <= 0.80
                and gp_tight >= 0.85
                and len(g_tight) >= len(w_t) - 1
                and len(p_probs) >= 3
                and min(p_probs[1:-1]) < 0.03
            )
            # Round 15 FN recovery rules
            ced_medial_and_tail_drop = bool(
                w_t.endswith("ced")
                and len(p_probs) >= 7
                and eff_last_p < 0.005
                and psim < 0.75
                and csim <= 0.67
                and gp_tight >= 0.75
            )
            first_syllable_syncope = bool(
                len(p_probs) >= 5
                and len(gp) < len(tp)
                and psim <= 0.80
                and p_probs[0] >= 0.90
                and p_probs[1] < 0.01
                and min(p_probs[2:5]) >= 0.90
                and gp_tight >= 0.85
            )
            # Round 16 FN recovery: single dead medial consonant substitution (e.g. 'airwaves' -> 'airsaves')
            single_dead_medial_cons_sub = bool(
                len(w_t) >= 7
                and len(sp.char_probs) == len(w_t)
                and len(g_tight) == len(w_t)
                and gp_tight >= 0.90
                and any(
                    sp.char_probs[k] < 0.015
                    and w_t[k] not in "aeiou"
                    and g_tight[k] not in "aeiou"
                    and w_t[k] != g_tight[k]
                    and g_tight[:k] == w_t[:k]
                    and g_tight[k + 1 :] == w_t[k + 1 :]
                    and not any(
                        w_t[k] in grp and g_tight[k] in grp
                        for grp in ({"d", "t"}, {"p", "b"}, {"k", "g", "c"}, {"f", "v"}, {"s", "z", "c"}, {"m", "n"})
                    )
                    for k in range(1, len(w_t) - 1)
                )
            )
            # Round 16 FN recovery: '-ch' -> '-t' coda drop (e.g. 'porch' -> 'port')
            ch_to_t_coda_drop = bool(
                w_t.endswith("ch")
                and len(w_t) >= 5
                and len(sp.char_probs) == len(w_t)
                and max(sp.char_probs[-2:]) < 0.01
                and min(sp.char_probs[:-2]) >= 0.85
                and g_tight == (w_t[:-2] + "t")
            )
            # Round 17/18 FN recovery rules
            dropped_ing_stem = bool(
                w_t.endswith("ing")
                and len(w_t) >= 8
                and len(sp.char_probs) == len(w_t)
                and (
                    (
                        g_tight == w_t[:-3]
                        and gp_tight >= 0.90
                        and sp.last_char_prob < 0.005
                        and min(sp.char_probs[-3:]) < 0.01
                        and min(sp.char_probs[:-3]) >= 0.70
                    )
                    or (
                        max(sp.char_probs[-3:]) < 0.015
                        and min(sp.char_probs[:-4]) >= 0.70
                        and sp.char_probs[-4] >= 0.50
                    )
                )
            )
            dead_triple_medial_long = bool(
                len(p_probs) >= 10
                and len(g_tight) <= len(w_t) - 2
                and gp_tight >= 0.90
                and any(
                    max(p_probs[k : k + 3]) < 0.005
                    and min(p_probs[:k]) >= 0.90
                    and min(p_probs[k + 3 : k + 6]) >= 0.90
                    for k in range(2, len(p_probs) - 5)
                )
            )
            dropped_second_syl_exact = bool(
                len(w_t) >= 8
                and len(sp.char_probs) == len(w_t)
                and sp.char_probs[0] >= 0.90
                and max(sp.char_probs[1:3]) < 0.005
                and min(sp.char_probs[3:]) >= 0.90
                and g_tight == (w_t[0] + w_t[3:])
                and gp_tight >= 0.95
            )
            dropped_le_coda = bool(
                w_t.endswith("le")
                and len(w_t) >= 6
                and len(sp.char_probs) == len(w_t)
                and max(sp.char_probs[-2:]) < 0.005
                and min(sp.char_probs[-4:-2]) >= 0.85
                and g_tight
                and not g_tight.endswith(("l", "le"))
                and gp_tight >= 0.85
            )

            if (
                severe_func_or_num_hit
                or onset_cons_sub_garble
                or neg_contraction_drop
                or low_p_severe_collapse
                or over_expanded_garble
                or dead_onset_or_medial_5_6
                or ce_coda_drop
                or long_word_dead_medial_sub
                or extra_syl_expand_garble
                or dead_pair_extra_cons_garble
                or dead_onset_vowel_extra_cons
                or long_word_medial_cons_sub
                or ced_medial_and_tail_drop
                or first_syllable_syncope
                or single_dead_medial_cons_sub
                or ch_to_t_coda_drop
                or dropped_ing_stem
                or dead_triple_medial_long
                or dropped_second_syl_exact
                or dropped_le_coda
                or multi_dead_char_garble
                or s_cluster_onset_drop
                or sh_to_ch_garble
                or medial_expand_garble
                or tail_collapsed
                or window_collapsed
                or mid4_collapsed
                or crisp_suffix_cut
                or tail3_collapsed
                or low_prob_garble
                or head_collapsed
                or mid_syncope_collapse
                or duplicated_syllable_garble
                or tail_sub_collapse
                or head2_sub_collapse
                or tail_drop_mid_p
            ):
                raw_disp = src_words[s_i].strip(" ,.;:!?\"'()") or src_clean[s_i]
                flagged_times.append(ws)
                rule4b_flagged_indices.add(s_i)
                issues.append({
                    "severity": "warning",
                    "code": "SUSPECTED_STUTTER",
                    "message": (
                        f'Nghi vấn đọc méo / nuốt một phần từ "{raw_disp}" '
                        f'(CTC nghe thành "{g_tight or "..."}") — khoảng {_format_ts(ws)}. Vui lòng nghe lại.'
                    ),
                    "words": [src_clean[s_i] or raw_disp.lower()],
                    "timeRange": [round(ws, 3), round(we, 3)],
                    "sourceExcerpt": raw_disp,
                    "asrRawExcerpt": g_tight,
                    "asrNormalizedExcerpt": g_tight,
                    "tokenSource": "ctc_aligner",
                    "ctcDetected": True,
                    "evidence": (
                        f"ctc_partial_garble mean_p={sp.mean_prob:.3f} last_p={sp.last_char_prob:.3f} "
                        f"psim={psim:.2f} csim={csim:.2f} greedy='{g_tight}'"
                    ),
                })

        # --- Rule 4c: High-precision suffix-echo stutter ---
        for pos_k, s_i in enumerate(sorted_indices):
            sp = span_by_idx[s_i]
            w_t = "".join(sp.chars)
            if len(w_t) < 4 or not sp.char_probs or (s_i < len(metas) and metas[s_i].get("is_numeric")):
                continue
            w_obj = words_out[s_i] if s_i < len(words_out) else None
            ws = float(w_obj["startSec"]) if w_obj else sp.start_sec
            we = float(w_obj["endSec"]) if w_obj else sp.end_sec
            if _already_flagged(ws) or _already_flagged(we):
                continue
            next_sp = span_by_idx.get(sorted_indices[pos_k + 1]) if pos_k + 1 < len(sorted_indices) else None
            gap_after = (next_sp.start_sec - sp.end_sec) if next_sp is not None else 0.50

            # Suffix-echo stutter into following pause (e.g. 'Donner Pass' -> 'passas')
            if (
                len(w_t) >= 4
                and gap_after >= 0.20
                and any(v in w_t[-2:] for v in "aeiou")
            ):
                check_hi = min(env["duration_sec"], sp.end_sec + 0.16)
                if next_sp is not None:
                    check_hi = min(check_hi, next_sp.start_sec - 0.02)
                if check_hi > sp.end_sec + 0.04:
                    g_echo, gp_echo = _greedy_text_in_window(
                        log_probs, frame_sec, id_to_char, blank_id, max(0.0, sp.start_sec - 0.01), check_hi
                    )
                    if g_echo == (w_t + w_t[-2:]) and gp_echo >= 0.92:
                        raw_disp = src_words[s_i].strip(" ,.;:!?\"'()") or src_clean[s_i]
                        flagged_times.append(ws)
                        issues.append({
                            "severity": "warning",
                            "code": "SUSPECTED_STUTTER",
                            "message": (
                                f'Nghi vấn lặp âm cuối tại từ "{raw_disp}" '
                                f'(CTC nghe thành "{g_echo}") — khoảng {_format_ts(ws)}. Vui lòng nghe lại.'
                            ),
                            "words": [src_clean[s_i] or raw_disp.lower()],
                            "timeRange": [round(ws, 3), round(check_hi, 3)],
                            "sourceExcerpt": raw_disp,
                            "asrRawExcerpt": g_echo,
                            "asrNormalizedExcerpt": g_echo,
                            "tokenSource": "ctc_aligner",
                            "ctcDetected": True,
                            "evidence": f"ctc_suffix_echo greedy='{g_echo}' gp={gp_echo:.2f} gap={gap_after:.2f}s",
                        })

    # Strip temporary `_clean` helper before returning words
    public_words = [{k: v for k, v in w.items() if k != "_clean"} for w in words_out]
    return {
        "issues": issues,
        "words": public_words,
        "timingMs": round((time.perf_counter() - t0) * 1000.0, 2),
        "ctcFrameSec": round(frame_sec, 5),
        "alignedWordsCount": len(span_by_idx),
    }


def align_script_to_audio_segments(
    audio_path: str,
    script_text: str,
    *,
    language: str = "en",
    models_dir: str | None = None,
) -> tuple[list[dict[str, Any]], float] | None:
    """Align full `script_text` directly onto Master Audio with MMS-300M (0% Whisper).

    Returns `(segments, duration_sec)` ready for `optimize_subtitles_v2`, preserving
    100% original script orthography & punctuation with 20ms CTC timestamps.
    """
    if not audio_path or not os.path.isfile(audio_path) or not script_text or not script_text.strip():
        return None
    if not CtcAlignerManager.is_available(models_dir):
        return None

    try:
        import soundfile as sf

        mono, sr = sf.read(audio_path, dtype="float32", always_2d=False)
        if getattr(mono, "ndim", 1) > 1:
            mono = mono.mean(axis=1)
    except Exception as err:
        log(f"[ctc_aligner] Master audio read failed: {err}")
        return None

    dur_sec = float(mono.size) / float(sr) if sr > 0 else 0.0
    if dur_sec <= 0.0:
        return None

    cleaned_script = re.sub(r"\[pause[^\]]*\]", " ", script_text, flags=re.IGNORECASE)
    aligned = align_script_words_for_audio(
        mono,
        sr,
        cleaned_script,
        language=language,
        models_dir=models_dir,
    )
    if aligned is None or not aligned.get("words"):
        return None

    words = aligned["words"]
    segments: list[dict[str, Any]] = []
    cur_words: list[dict[str, Any]] = []
    for idx, w in enumerate(words):
        cur_words.append({
            "word": str(w["word"]),
            "startSec": float(w["startSec"]),
            "endSec": float(w["endSec"]),
            "probability": float(w.get("probability", 0.99)),
        })
        raw_t = str(w["word"]).rstrip()
        nxt_gap = (float(words[idx + 1]["startSec"]) - float(w["endSec"])) if idx + 1 < len(words) else 1.0
        if raw_t.endswith((".", "!", "?", "。", "！", "？")) or nxt_gap >= 0.45 or len(cur_words) >= 35 or idx == len(words) - 1:
            segments.append({
                "id": len(segments) + 1,
                "startSec": cur_words[0]["startSec"],
                "endSec": cur_words[-1]["endSec"],
                "text": " ".join(cw["word"].strip() for cw in cur_words),
                "words": cur_words,
            })
            cur_words = []

    if cur_words:
        segments.append({
            "id": len(segments) + 1,
            "startSec": cur_words[0]["startSec"],
            "endSec": cur_words[-1]["endSec"],
            "text": " ".join(cw["word"].strip() for cw in cur_words),
            "words": cur_words,
        })

    return segments, dur_sec


# Backward-compatible helper name for earlier hybrid calls (if invoked externally)
def align_and_analyze_chunk(
    mono: np.ndarray,
    sample_rate: int,
    text: str,
    asr_words: list[dict[str, Any]],
    *,
    language: str | None = None,
    models_dir: str | None = None,
    pronunciation_mapping: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    res = validate_chunk_ctc_only(
        mono,
        sample_rate,
        text,
        language=language,
        models_dir=models_dir,
        pronunciation_mapping=pronunciation_mapping,
    )
    if res is None:
        return None
    return {
        "issues": res["issues"],
        "refinedWords": res["words"],
        "timingMs": res["timingMs"],
        "ctcFrameSec": res["ctcFrameSec"],
        "alignedWordsCount": res["alignedWordsCount"],
    }


def reanchor_subtitle_words(
    words: list[dict[str, Any]],
    wav_path: Any,
    *,
    language: str = "en",
    models_dir: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Re-anchor subtitle word `start` / `end` timestamps onto 20ms CTC + acoustic bounds."""
    if not words or wav_path is None:
        return words, False

    path_str = str(wav_path)
    if not os.path.isfile(path_str) or not CtcAlignerManager.is_available(models_dir):
        return words, False

    try:
        import soundfile as sf

        mono, sr = sf.read(path_str, dtype="float32", always_2d=False)
        if getattr(mono, "ndim", 1) > 1:
            mono = mono.mean(axis=1)
    except Exception as err:
        log(f"[ctc_aligner] Subtitle audio read failed: {err}")
        return words, False

    em_res = compute_emissions(mono, sr, models_dir=models_dir)
    if em_res is None:
        return words, False
    log_probs, frame_sec, vocab, id_to_char, blank_id = em_res
    env = _compute_wave_envelope_10ms(mono, sr)
    if env is None:
        return words, False

    raw_tokens = [str(w.get("text") or w.get("word") or "") for w in words]
    approx_bounds = [
        (float(w.get("start", w.get("startSec", 0.0))), float(w.get("end", w.get("endSec", 0.0))))
        for w in words
    ]

    span_by_idx, _metas = _build_word_level_spans(
        log_probs,
        frame_sec,
        vocab,
        id_to_char,
        raw_tokens,
        approx_bounds,
        language,
        blank_id,
    )
    if not span_by_idx:
        return words, False

    confident_ratio = sum(1 for sp in span_by_idx.values() if sp.mean_prob >= 0.40) / float(len(span_by_idx))
    if confident_ratio < 0.35:
        return words, False

    out_words = [dict(w) for w in words]
    dur = env["duration_sec"]
    n = len(out_words)

    for idx, w in enumerate(out_words):
        sp = span_by_idx.get(idx)
        orig_s, orig_e = approx_bounds[idx]
        if sp is None or sp.mean_prob < 0.25:
            continue

        target_end = sp.end_sec
        if sp.max_gap_sec >= 0.22 and len(sp.gap_right_chars) <= 2:
            if _longest_silence_in_window(env, sp.gap_start_sec, sp.gap_end_sec) >= 0.14:
                target_end = _trim_word_end_before_silence(env, sp.start_sec, sp.left_body_end_sec)

        prev_e = float(out_words[idx - 1].get("end", 0.0)) if idx > 0 else 0.0
        nxt_sp = span_by_idx.get(idx + 1)
        next_s = nxt_sp.start_sec if (nxt_sp is not None and nxt_sp.mean_prob >= 0.25) else (approx_bounds[idx + 1][0] if idx + 1 < n else dur)

        if abs(sp.start_sec - orig_s) > 1.50 or abs(target_end - orig_e) > 1.50:
            continue

        min_b = max(prev_e, min(orig_s, sp.start_sec) - 0.12)
        max_b = min(dur, next_s if next_s > target_end else max(target_end + 0.14, orig_e))
        ref_s, ref_e = _refine_word_acoustic_bounds(sp.start_sec, target_end, min_b, max_b, env)

        if idx > 0 and ref_s < prev_e:
            ref_s = prev_e
        if ref_e <= ref_s + 0.02:
            ref_e = min(dur, ref_s + max(0.03, orig_e - orig_s))

        w["start"] = round(ref_s, 3)
        w["end"] = round(ref_e, 3)

    for idx in range(1, n):
        pe = float(out_words[idx - 1].get("end", 0.0))
        cs = float(out_words[idx].get("start", pe))
        ce = float(out_words[idx].get("end", cs))
        if cs < pe:
            out_words[idx]["start"] = round(pe, 3)
            if ce < pe + 0.02:
                out_words[idx]["end"] = round(min(dur, pe + 0.02), 3)

    return out_words, True
