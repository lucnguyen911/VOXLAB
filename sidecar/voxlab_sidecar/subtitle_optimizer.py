"""YouTube Cinematic Subtitle Optimizer for VoxLab (ASR Word-Timestamp + Global DP + Protected Spans).

Pipeline:
Master Audio -> ASR (word_timestamps=True) -> Script-Assisted Orthographic Recovery ->
Protected Spans -> Semantic & Grammar Scoring -> Global DP -> 1-2 Line Balanced Wrapping ->
Acoustic Onset Alignment (-30 dBFS) -> Hard Invariant Validation -> SRT Export.
"""
from __future__ import annotations

import difflib
import hashlib
import logging
import math
import os
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .number_normalizer import collapse_number_tokens

logger = logging.getLogger(__name__)


class SubtitleOptimizationError(Exception):
    """Raised when subtitle segmentation violates a hard invariant."""


@dataclass(frozen=True)
class LayoutProfile:
    format_id: str
    max_lines: int
    target_width: int
    max_width: int
    max_cue_chars: int
    target_words: int
    max_words: int
    min_duration: float
    target_duration: float
    max_duration: float
    target_cps: float
    max_cps: float
    soft_pause: float
    preferred_pause: float
    hard_pause: float


# YouTube Cinematic Subtitle Profiles (Audio-Factory Reference Synced)
SEMANTIC_OVERFLOW_MAX_WIDTH = 50
CONTINUATION_OVERFLOW_MAX_WIDTH = 46
SEMANTIC_OVERFLOW_PENALTY = 12.0

PROFILES: Dict[Tuple[str, int], LayoutProfile] = {
    ("16:9", 1): LayoutProfile(
        format_id="16:9",
        max_lines=1,
        target_width=36,
        max_width=42,
        max_cue_chars=50,
        target_words=7,
        max_words=14,
        min_duration=5.0 / 6.0,
        target_duration=2.5,
        max_duration=7.0,
        target_cps=16.0,
        max_cps=20.0,
        soft_pause=0.25,
        preferred_pause=0.45,
        hard_pause=0.85,
    ),
    ("16:9", 2): LayoutProfile(
        format_id="16:9",
        max_lines=2,
        target_width=29,
        max_width=32,
        max_cue_chars=60,
        target_words=8,
        max_words=14,
        min_duration=0.85,
        target_duration=2.8,
        max_duration=6.0,
        target_cps=15.0,
        max_cps=20.0,
        soft_pause=0.25,
        preferred_pause=0.45,
        hard_pause=0.80,
    ),
    ("1:1", 1): LayoutProfile(
        format_id="1:1",
        max_lines=1,
        target_width=28,
        max_width=35,
        max_cue_chars=35,
        target_words=6,
        max_words=12,
        min_duration=0.90,
        target_duration=2.2,
        max_duration=7.0,
        target_cps=15.0,
        max_cps=19.0,
        soft_pause=0.22,
        preferred_pause=0.40,
        hard_pause=0.75,
    ),
    ("1:1", 2): LayoutProfile(
        format_id="1:1",
        max_lines=2,
        target_width=25,
        max_width=29,
        max_cue_chars=54,
        target_words=7,
        max_words=12,
        min_duration=0.80,
        target_duration=2.5,
        max_duration=5.5,
        target_cps=14.5,
        max_cps=19.0,
        soft_pause=0.22,
        preferred_pause=0.40,
        hard_pause=0.75,
    ),
    ("9:16", 1): LayoutProfile(
        format_id="9:16",
        max_lines=1,
        target_width=26,
        max_width=32,
        max_cue_chars=32,
        target_words=5,
        max_words=11,
        min_duration=0.80,
        target_duration=1.9,
        max_duration=7.0,
        target_cps=14.0,
        max_cps=18.0,
        soft_pause=0.20,
        preferred_pause=0.35,
        hard_pause=0.65,
    ),
    ("9:16", 2): LayoutProfile(
        format_id="9:16",
        max_lines=2,
        target_width=21,
        max_width=26,
        max_cue_chars=48,
        target_words=6,
        max_words=10,
        min_duration=0.75,
        target_duration=2.2,
        max_duration=4.8,
        target_cps=14.0,
        max_cps=18.5,
        soft_pause=0.20,
        preferred_pause=0.35,
        hard_pause=0.65,
    ),
}

TERMINAL_PUNCTUATION = (".", "?", "!", "…")
CLAUSE_PUNCTUATION = (",", ";", ":", "—", "–")

DETERMINERS = {
    "a", "an", "the", "this", "that", "these", "those", "each", "every",
    "some", "any", "no", "my", "your", "his", "her", "its", "our", "their",
}
PREPOSITIONS = {
    "of", "to", "for", "with", "from", "by", "at", "in", "on", "as", "into",
    "onto", "upon", "under", "over", "between", "among", "about", "around", "through",
    "inside", "outside", "within", "without", "against", "during", "before",
    "after", "per", "via", "toward", "towards", "across", "behind", "beyond",
}
AUXILIARIES = {
    "am", "is", "are", "was", "were", "be", "been", "being", "has", "have", "had",
    "do", "does", "did", "will", "would", "can", "could", "may", "might", "must",
    "should", "shall", "isn't", "aren't", "wasn't", "weren't", "haven't", "hasn't",
    "hadn't", "don't", "doesn't", "didn't", "won't", "wouldn't", "can't", "cannot",
    "couldn't", "shouldn't",
}
CONJUNCTIONS = {
    "and", "but", "or", "so", "because", "although", "though", "while", "when",
    "if", "unless", "whether", "yet", "than", "nor",
}
RELATIVES = {"that", "which", "who", "whom", "whose", "where", "whether"}

# Subject pronouns that can never legitimately end an unpunctuated cue or line
SUBJECT_PRONOUNS = {"i", "he", "she", "we", "they"}

REFLEXIVE_PRONOUNS = {
    "itself", "himself", "herself", "themselves", "ourselves", "yourself", "yourselves", "myself",
}

# Vietnamese function words that should not dangle at the end of a cue/line
VI_FORBIDDEN_ENDINGS = {
    "và", "nhưng", "hoặc", "hay", "vì", "nên", "mà", "là", "của", "cho",
    "với", "tại", "trong", "trên", "dưới", "đến", "từ", "để", "khi", "nếu",
    "những", "các", "một", "đang", "sẽ", "đã", "vẫn", "còn", "rất", "quá",
}

FORBIDDEN_ENDINGS = (
    DETERMINERS
    | PREPOSITIONS
    | AUXILIARIES
    | CONJUNCTIONS
    | RELATIVES
    | SUBJECT_PRONOUNS
    | VI_FORBIDDEN_ENDINGS
)

CLAUSE_STARTERS = {
    "and", "but", "or", "so", "because", "although", "though", "while", "when", "if",
    "unless", "however", "therefore", "meanwhile", "instead", "before", "after", "once",
    "now", "then", "yet", "which", "where", "who",
    "và", "nhưng", "hoặc", "vì", "nên", "tuy", "khi", "nếu", "trong",
}

COMPLEMENT_TAKING = {
    "including", "excluding", "containing", "involving", "requiring", "allowing",
    "making", "using", "takes", "took", "needs", "needed", "wants", "wanted",
    "expects", "expected", "means", "meant", "called", "calls", "call", "named", "known",
    "becomes", "unsettle", "unsettles", "unsettled", "prove", "proves", "proved", "more",
    "less", "fewer", "rather", "other", "prior", "due", "according",
    "instead", "capable", "full", "part", "kind", "sort", "verge",
}

QUANTIFIER_OF_HEADS = {
    "millions", "thousands", "billions", "hundreds", "trillions", "tens", "dozens",
    "tons", "lots", "plenty", "most", "all", "some", "many", "few", "none",
    "majority", "number", "amount", "couple", "handful", "one", "each",
    "both", "either", "neither", "any", "much", "several", "enough",
    "verge", "sake", "scrap", "introduction", "degrees", "degree", "glass", "cup",
    "bottle", "box", "pair", "piece", "slice", "drop", "fraction", "percent",
    "percentage", "range", "variety", "series", "set", "group", "type", "types",
    "stage", "stages", "phase", "phases", "part", "parts", "level", "levels",
    "form", "forms", "kind", "kinds", "sort", "sorts",
}

ENTITY_DESIGNATOR_HEADS = {
    "powerwall", "model", "nem", "iso", "ieee", "astm", "nfpa", "ul", "sae", "ansi", "iec",
    "iphone", "ipad", "macbook", "airpods", "galaxy", "pixel", "playstation", "xbox",
    "windows", "wifi", "wi-fi", "usb", "pcie", "ddr", "hdmi", "bluetooth", "gpt",
    "claude", "gemini", "llama", "qwen", "deepseek", "starship", "falcon", "supercharger",
    "megacharger", "megapack", "cybertruck", "optimus", "version", "ver", "tier", "phase",
    "stage", "level", "class", "category", "type", "series", "generation", "gen", "mark",
    "mk", "block", "part", "chapter", "section", "article", "title", "rule", "policy",
    "act", "bill", "prop", "proposition", "amendment", "apollo", "saturn", "option",
    "plan", "grade",
}

LETTER_DESIGNATOR_HEADS = {
    "model", "option", "plan", "type", "class", "tier", "grade", "part", "section",
    "category", "series", "phase", "stage", "block", "version", "gen", "generation", "mark",
}

SMALL_NUMBER_WORD_TO_DIGIT = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
    "eleven": "11", "twelve": "12", "thirteen": "13", "fourteen": "14", "fifteen": "15",
    "sixteen": "16", "seventeen": "17", "eighteen": "18", "nineteen": "19", "twenty": "20",
}

PRENOMINAL_MODIFIERS = {
    "aging", "different", "separate", "original", "ordinary", "functional", "profitable",
    "legendary", "unprofitable", "real", "actual", "entire", "everyday", "heavy",
    "repeated", "strong", "quiet", "quietly", "genuine", "genuinely", "exact", "exactly",
    "likely", "unlikely", "major", "minor", "first", "last", "next", "previous", "new",
    "old", "human", "robotic", "elderly", "friendly", "early", "single", "whole",
    "electric", "electronic", "three-dimensional", "mechanical", "electrical", "structural",
    "thermal", "optical", "digital", "synthetic", "flexible", "delicate", "precise",
    "advanced", "automated", "integrated", "proprietary", "affordable", "reliable",
    "durable", "wireless", "autonomous", "intelligent", "hydraulic", "magnetic",
    "bionic", "tactile", "capacitive", "resistive", "piezoresistive",
    "commercial", "industrial", "massive", "tiny", "huge", "global",
    "eligible", "ultimate", "predictive", "continuous", "instantaneous", "virtual",
    "solar", "stored", "wholesale", "honest", "final", "overloaded", "glowing", "surplus",
    "long", "short", "high", "low", "peak", "extra", "backup", "freezing", "soaring",
    "failing", "desperate", "equivalent", "hot", "cold", "warm", "wet", "dry", "raw",
    "fragile", "complex", "simple", "normal", "common", "special", "vital", "critical",
    "practical", "financial", "emotional", "medical", "physical", "personal",
    "residential", "local", "national", "internal", "external", "humanoid", "adult",
    "senior", "older", "young", "flagship", "grocery", "laundry", "nursing", "computing",
    "operating", "charging", "living", "visiting", "moving", "working", "learning",
    "teaching", "driving", "sensing", "chinese", "american", "european", "japanese",
    "korean", "federal", "wider", "broader", "higher", "lower", "faster", "slower",
    "bigger", "smaller", "closer", "far", "electromechanical", "monthly", "daily",
    "weekly", "annual", "yearly", "hourly", "full", "total", "average", "maximum",
    "minimum", "standard", "conventional", "revised", "updated", "dedicated", "powerful",
    "tireless", "crushing", "distant", "sudden", "painful", "meaningful", "independent",
    "middle", "stage", "industry", "engineering", "difficult", "expensive", "precision",
    "in-home", "out-of-pocket", "in-house", "full-time", "part-time", "long-term",
    "short-term", "real-world", "high-speed", "low-cost", "water-resistant",
    "middle-class", "hands-free",
}

VI_VERBS = {
    "mua", "bán", "đi", "về", "đến", "làm", "ăn", "uống", "nói", "nghe", "đọc", "viết",
    "chạy", "nhìn", "thấy", "biết", "hiểu", "muốn", "cần", "phải", "có", "là", "được",
    "bị", "lấy", "dùng", "tạo", "xây", "mở", "đóng", "bắt", "kết", "thử", "kiểm",
    "chuyển", "nhận", "phát", "giữ", "đặt", "mang", "đưa", "gửi", "nhớ", "quên",
    "yêu", "ghét", "sống", "chết", "ngủ", "thức", "học", "dạy", "hỏi", "trả", "giúp",
}

COMMON_VERBS = AUXILIARIES | VI_VERBS | {
    "accept", "accepted", "allow", "allows", "allowed", "appear", "appears", "arrive",
    "arrived", "ask", "asked", "become", "became", "believe", "believes", "bend",
    "bends", "bent", "bending", "build",
    "built", "building", "buy", "buys", "bought", "buying", "call", "called", "calls",
    "carry", "carries", "carried", "carrying", "chop", "chops", "chopped", "clean",
    "cleans", "cleaned", "clear", "clears", "cleared", "clearing",
    "change", "changed", "changes", "charge", "charged", "collect", "collects", "collected",
    "come", "comes", "came",
    "coming", "connect", "connecting", "cook", "cooks", "cooked", "cost", "costs",
    "create", "created", "cut",
    "cuts", "depend", "depends", "design", "designed", "detect", "detects", "detected",
    "discharge", "dismiss", "dismisses", "dismissed", "drain", "drains", "drained",
    "draining", "draw", "drive",
    "drives", "drove", "driving", "end", "ends", "ended", "endure", "erase", "erased",
    "exist", "exists", "expose", "exposes", "exposed", "eye", "eyeing", "factor",
    "fight", "find", "finding", "finish",
    "finished", "function", "generate", "get", "gets", "got", "getting", "give",
    "gives", "gave", "go", "goes", "went", "gone", "handle", "handles", "happen",
    "happens", "happened", "happening", "hear", "help", "helps", "hold", "holds",
    "hope", "hoping", "install", "jack", "keep", "keeps", "kept", "know", "knows",
    "knew", "leave", "leaves", "left", "leaving", "let", "lets", "lift", "lifts",
    "lifted", "lifting", "listen", "listens", "listened", "live", "lives",
    "log", "logged", "look", "looks", "looked", "love", "loved", "make", "makes",
    "made", "mean", "means", "meant", "move", "moves", "moved", "navigate", "navigates",
    "navigated", "need", "needs",
    "needed", "operate", "operates", "override", "overrides", "owe", "owes", "pack",
    "packed", "pay", "pays",
    "paid", "paying", "pick", "picks", "picked", "picking", "pinch", "pinches",
    "place", "placing", "plan", "planning", "play", "plug", "plugged",
    "plummet", "point", "points", "pointed", "pointing", "pour", "pouring", "process",
    "processed", "promise", "promised",
    "prove", "proves", "proved", "pull", "pulls", "pulled", "read", "receive",
    "receives", "recharge", "recharges", "recharged", "recognize", "recognizes", "recognized",
    "rely", "relies", "relied", "remember", "replace", "replaced", "repurpose", "repurposing",
    "roll", "rolls", "rolled", "rolling", "run",
    "runs", "ran", "save",
    "saving", "say", "says", "said", "see", "sees", "saw", "seeing", "sell", "selling",
    "send", "sending", "serve", "serves", "served", "serving", "shave", "show", "shows",
    "showed", "shut", "sit", "sits", "sat",
    "skyrocket", "slash", "slashed", "slip", "slips", "slipped", "snag", "snags",
    "sound", "sounds", "sounded", "squeeze",
    "stabilize", "start", "starts", "started", "stay", "stays", "stayed", "step",
    "stop", "stops", "stopped", "strain", "straining", "strip", "strips", "stripped",
    "stripping", "struggle", "surge", "surges", "surged", "switch", "switches",
    "take", "takes",
    "took", "taking", "talk", "talks", "tape", "taped", "tear", "tears", "tore", "torn",
    "tearing", "tell", "telling", "think", "thinks", "thought", "trap", "traps", "turn",
    "turns", "turned", "turning", "twist", "twists", "twisted", "understand",
    "understands", "use", "uses", "used", "using", "wait", "waiting",
    "walk", "walked", "want", "wants", "wanted", "watch", "watched", "weigh", "weighs",
    "weighed", "work", "works",
    "working", "wrap", "wraps", "wrapped", "wrapping", "affect", "affects", "frighten",
    "hide", "count", "counts",
}

NOUN_THAT_COMPLEMENTS = {
    "proof", "fact", "idea", "reason", "claim", "belief", "evidence", "argument",
    "possibility", "chance", "sign", "promise", "part", "moment", "way", "time", "answer",
}

SHORT_STANDALONE = {
    "yes", "no", "why", "hello", "hi", "okay", "ok", "stop", "wait", "really",
    "correct", "exactly", "absolutely", "thanks", "goodbye", "picture this", "next week",
    "đúng", "không", "khoan", "chờ đã", "tất nhiên", "chính xác",
}

# Phrases that should stay in the same cue (cue_protected) when possible, but ARE allowed
# to wrap cleanly across lines inside a 2-line cue (before "to", "on", "about", "from", "into", "as").
LINE_WRAP_ALLOWED_PHRASES = {
    "have to", "has to", "had to", "going to", "able to", "need to", "needs to",
    "want to", "wants to", "rely on", "relies on", "depend on", "depends on",
    "talk about", "came from", "come from", "comes from", "turn into", "turned into",
    "turning into", "close to", "next to", "serve as", "serves as", "served as", "serving as",
    "lead to", "leads to", "led to",
}

KNOWN_PHRASES = LINE_WRAP_ALLOWED_PHRASES | {
    "elon musk", "tesla semi", "tesla's semi", "model s", "model x", "model y", "model 3",
    "powerwall 3", "tesla powerwall", "tesla powerwall 3", "nem 3.0", "virtual power plant",
    "lithium iron phosphate", "storm watch", "spaceX starship", "spacex starship",
    "giga texas", "giga nevada", "north america", "new york", "san francisco", "united states",
    "wall street", "general motors", "the boring company", "boring company",
    "tesla insider news", "optimus gen 3", "optimus gen three", "optimus gen 2",
    "mass production", "production line", "production lines", "assembly line", "assembly lines",
    "self driving", "self-driving", "out of", "check in", "care of",
    "many of", "more than", "less than", "fewer than", "rather than",
    "other than", "instead of", "because of", "according to",
    "due to", "thanks to", "shut it down", "shut down", "backed up", "back up", "on its own",
    "at the end", "in real time", "real time", "side by side", "for the first time",
    "very first time", "second quarter", "working hours", "force limiting", "hive mind",
    "product update", "know how", "dollars per month", "miles per hour", "kilowatt hour",
    "kilowatt hours", "per mile", "per hour", "per year", "per day", "per month",
    "a year", "a day", "a month", "safety net", "strong enough", "fully functional",
    "truck stop", "diesel engine", "diesel engines", "diesel truck", "diesel trucks",
    "diesel industry", "freight costs", "grocery shelves", "one single", "single piston",
    "what if", "find out", "found out", "step back", "step in", "stepped in", "steps in",
    "fight back", "fights back", "fought back", "stay on", "stays on", "stayed on",
    "turn on", "turns on", "turned on", "turn off", "turns off", "turned off",
    "cut off", "cuts off", "plug in", "plugged in", "pay off", "pays off", "paid off",
    "paying off", "go down", "goes down", "went down", "give up", "gave up", "set up",
    "lock in", "locked in", "jack up", "opt out", "sell back", "wipe out", "wiped out",
    "tear down", "tears down", "tearing down", "tore down", "torn down",
    "strip out", "strips out", "stripped out", "stripping out",
    "point out", "points out", "pointed out", "pointing out",
    "pick up", "picks up", "picked up", "picking up",
    "tape out", "taped out", "taping out",
    "bend down", "bends down", "bent down", "bending down",
    "take away", "takes away", "took away", "taking away",
    "roll off", "rolls off", "rolled off", "rolling off",
    "call in", "calls in", "called in", "calling in",
    "clear out", "clears out", "cleared out", "clearing out",
    "go wrong", "goes wrong", "went wrong", "going wrong",
    "wrap around", "wraps around", "wrapped around", "wrapping around",
    "navigate back", "navigates back", "navigated back", "come back", "came back",
    "come out", "comes out", "came out", "coming out",
    "go back", "went back", "bring back", "brought back", "push back", "pushed back",
    "scale up", "scaled up", "speed up", "sped up", "slow down", "slowed down",
    "break down", "broke down", "wear out", "wore out", "worn out", "clean up", "cleaned up",
    "stand up", "stood up", "sit down", "sat down", "carry out", "carried out",
    "figure out", "figured out", "work out", "worked out", "roll out", "rolled out",
    "phase out", "phased out", "build out", "built out", "pull out", "pulled out",
    "take over", "takes over", "took over", "end up", "ends up", "ended up",
    "show up", "shows up", "showed up", "keep up", "kept up", "catch up", "caught up",
    "open up", "opened up", "free up", "freed up",
    "storage tank", "surge capacity", "data trap",
    "energy squeeze", "breaking point", "evening news", "money equation", "hidden catch",
    "trojan horse", "soaring rates", "failing grids", "peak hours", "battery storage",
    "grid outage", "grid outages", "backup system", "backup generator",
    "solar panels", "solar power", "utility bills", "electric bills", "electric bill",
    "power company", "utility company", "utility companies", "game changer", "long term",
    "degrees of freedom", "degree of freedom", "glass of water", "language model",
    "language models", "computing power", "memory bandwidth", "memory shortages",
    "memory configuration", "energy density", "operating time", "electricity rate",
    "electricity bill", "monthly financing", "monthly burden", "payment plan",
    "charging station", "charging stations", "charging cycles", "charging time",
    "balance sheet", "human dignity", "assisted living", "nursing home", "nursing homes",
    "laundry basket", "laundry baskets", "grocery bags", "grocery bag",
    "prescription bottle", "cardboard box", "power cord", "power system", "bed sheets",
    "science fiction", "industry insiders", "flagship cars", "flagship vehicles",
    "engineering challenge", "humanoid robot", "humanoid robots", "humanoid machine",
    "export restrictions", "life changing", "life-changing", "mid motion", "self play",
    "multi layer", "water resistant", "three dimensional", "in home", "in-home",
    "out of pocket", "out-of-pocket", "real world", "real-world", "middle class",
    "full time", "full-time", "part time", "part-time", "high speed", "low cost",
    "large scale", "next generation", "in house", "around the clock",
    "twenty four seven", "hand dexterity", "contact pressure", "surface texture",
    "grip strength", "medical crisis", "medical emergency", "emergency services",
    "family members", "older adults", "elderly parents", "household chores",
    "household robot", "daily tasks", "daily routines", "kitchen counter",
    "kitchen tile", "basement stairs", "hot stove", "hot soup", "raw egg",
    "fragile objects", "commercial vehicles", "demonstration robot", "adult children",
    "wider range", "design leaks", "neural network", "neural networks", "battery pack",
    "battery packs", "battery cell", "battery cells", "precision actuator",
    "precision actuators", "difficult component", "in-home care", "in home care",
    "in-home caregiver", "in home caregiver", "target price",
    # Vietnamese compounds
    "mô hình", "giọng nói", "hệ thống", "thử nghiệm", "nhận diện", "bóc băng",
    "sản xuất", "nội dung", "âm thanh", "thời gian", "chính xác", "tiếng việt",
    "lồng tiếng", "lập tức", "quay trở lại", "tốc độ", "xử lý", "thời gian thực",
    "hôm nay", "chúng ta", "chúng tôi", "người dùng", "trên máy", "kịch bản", "phụ đề",
    "trí tuệ", "nhân tạo", "trí tuệ nhân tạo", "sau đó", "bởi vì", "cho nên", "mặc dù",
    "tuy nhiên", "do đó", "trong khi", "đi chợ", "đi về",
}

MAX_KNOWN_PHRASE_WORDS = 4

NEGATION_CONTRACTIONS = {
    "isn't", "aren't", "wasn't", "weren't", "haven't", "hasn't", "hadn't",
    "don't", "doesn't", "didn't", "won't", "wouldn't", "can't", "cannot",
    "couldn't", "shouldn't",
}
NEGATION_WORDS = {"not", "never", "không", "chẳng", "chưa"} | NEGATION_CONTRACTIONS

HEADER_NEXT_SENTENCE_STARTERS = {
    "now", "before", "after", "to", "on", "in", "at", "from", "for", "with", "by",
    "under", "over", "during", "since", "until", "when", "while", "if", "as",
    "because", "although", "though", "once", "here", "there", "today", "yesterday",
    "tomorrow", "let", "picture", "imagine", "take", "look", "think", "consider",
    "remember", "most", "many", "every", "all", "some", "each", "we", "you", "they",
    "he", "she", "it", "this", "that", "these", "those", "but", "and", "so", "yet",
    "however", "meanwhile", "instead", "first", "second", "third", "finally",
    "ultimately", "suddenly",
}

FINITE_CLAUSE_VERBS = AUXILIARIES | {
    "is", "are", "was", "were", "has", "have", "had", "do", "does", "did",
    "can", "could", "will", "would", "should", "may", "might", "must",
    "let", "lets", "make", "makes", "made", "take", "takes", "took",
    "give", "gives", "gave", "come", "comes", "came", "go", "goes", "went",
    "say", "says", "said", "mean", "means", "meant", "know", "knows", "knew",
    "want", "wants", "wanted", "need", "needs", "needed",
}

UNIT_WORDS = {
    "percent", "%", "dollar", "dollars", "usd", "cent", "cents", "mile", "miles", "hour", "hours",
    "minute", "minutes", "second", "seconds", "millisecond", "milliseconds", "day", "days",
    "week", "weeks", "month", "months", "year", "years", "volt", "volts", "watt", "watts",
    "kilowatt", "kilowatts", "megawatt", "megawatts", "gigawatt", "gigawatts",
    "kwh", "mwh", "gwh", "kw", "mw", "gw", "ghz", "mhz", "khz", "hz",
    "pound", "pounds", "lb", "lbs", "ton", "tons", "kg", "kilogram", "kilograms",
    "g", "gram", "grams", "mg", "km", "m", "meter", "meters", "cm", "mm", "inch", "inches",
    "foot", "feet", "mph", "km/h", "liter", "liters", "gallon", "gallons",
    "byte", "bytes", "kilobyte", "kilobytes", "megabyte", "megabytes", "gigabyte",
    "gigabytes", "terabyte", "terabytes", "kb", "mb", "gb", "tb",
    "degree", "degrees", "million", "billion", "trillion", "thousand", "hundred",
    "units", "vehicles", "trucks", "cars", "robots", "packs", "cells", "stations",
    "actuators", "sensors", "motors", "cores", "layers", "stages", "times", "fold",
}

NOISY_ABBREVIATIONS = {"mr", "mrs", "ms", "dr", "prof", "st", "vs", "etc", "e.g", "i.e", "u.s", "u.k"}
NUMBER_WORDS = {
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
    "hundred", "thousand", "million", "billion", "trillion",
}

COMMON_SENTENCE_STARTERS = (
    DETERMINERS
    | PREPOSITIONS
    | AUXILIARIES
    | CONJUNCTIONS
    | RELATIVES
    | CLAUSE_STARTERS
    | PRENOMINAL_MODIFIERS
    | {
        "i", "you", "he", "she", "it", "we", "they", "there", "here", "what", "why",
        "how", "when", "where", "who", "all", "most", "many", "few", "several",
        "both", "either", "neither", "only", "even", "just", "still", "also",
        "today", "yesterday", "tomorrow", "pilot", "stay", "look", "think", "wait",
        "imagine", "instead", "homeowners", "can", "so", "for", "from", "through",
    }
)


@lru_cache(maxsize=32768)
def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in text)


def _clean_token(text: str) -> str:
    return text.lower().strip(".,;:!?…\"'“”‘’()[]{}—–- ")


def _visible_chars(text: str) -> int:
    return len(text.replace("\n", ""))


@lru_cache(maxsize=32768)
def _join_tokens_cached(tokens: Tuple[str, ...]) -> str:
    text = " ".join(token.strip() for token in tokens if token.strip())
    text = re.sub(r"\s+([,.;:!?…%])", r"\1", text)
    text = re.sub(r"([$€£])\s+(\d)", r"\1\2", text)
    text = re.sub(r"\s+-\s*", "-", text)
    text = re.sub(r"\s+(['’](?:s|t|re|ve|ll|d|m))\b", r"\1", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


def _join_tokens(tokens: Sequence[str]) -> str:
    return _join_tokens_cached(tuple(tokens))


def _display_token(word: Dict[str, Any]) -> str:
    return str(word.get("display_text", word["text"]))


def _replace_terminal_for_display(text: str, replacement: str) -> str:
    return re.sub(r"[.?!…]+(?=\s*$)", replacement, text).rstrip()


def _normalise_format(video_format: str) -> str:
    value = str(video_format or "16:9").lower().strip()
    return {"horizontal": "16:9", "vertical": "9:16", "square": "1:1"}.get(value, value)


def get_profile(video_format: str = "16:9", max_lines: int = 2) -> LayoutProfile:
    fmt = _normalise_format(video_format)
    lines = 1 if int(max_lines) == 1 else 2
    key = (fmt, lines)
    return PROFILES.get(key, PROFILES[("16:9", 2)])


def _word_text(word_obj: Any) -> str:
    if isinstance(word_obj, dict):
        value = word_obj.get("word") or word_obj.get("text") or ""
    else:
        value = getattr(word_obj, "word", "") or getattr(word_obj, "text", "")
    return re.sub(r"\s+", " ", str(value)).strip()


def _capitalize_subtitle_opening(text: str) -> str:
    for index, character in enumerate(text):
        if character.isalpha():
            return f"{text[:index]}{character.upper()}{text[index + 1:]}"
    return text


def _value(obj: Any, key: str, default: Any) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _is_bpe_continuation(prev_text: str, curr_text: str) -> bool:
    """Detect BPE sub-tokens produced by Whisper that belong to the previous token
    (e.g., '82' + ',000', '$290' + ',000', '13' + '.5', '70' + '%', 'Tesla' + \"'s\", '60' + '-70')."""
    prev = prev_text.strip()
    curr = curr_text.strip()
    if not prev or not curr:
        return False
    if re.fullmatch(r"[,.:]\d+[,.;:!?…%]*", curr) and re.search(r"\d$", prev):
        return True
    if curr in {"%", "‰"} and re.search(r"\d$", prev):
        return True
    if re.fullmatch(r"['’](?:s|t|re|ve|ll|d|m)[,.;:!?…]*", curr, flags=re.IGNORECASE):
        return True
    if curr.startswith("-") and len(curr) > 1 and not curr.startswith("--"):
        return True
    if prev.endswith("-") and not prev.endswith("--"):
        return True
    return False


def build_word_sequence(segments: Sequence[Any]) -> List[Dict[str, Any]]:
    """Convert raw ASR segments into one lossless, globally indexed word stream."""
    raw_list: List[Dict[str, Any]] = []
    for segment_index, segment in enumerate(segments):
        source_boundary_before = bool(_value(segment, "source_boundary_before", False))
        speaker = _value(segment, "speaker", None)
        first_result_index = len(raw_list)
        text = re.sub(r"\s+", " ", str(_value(segment, "text", ""))).strip()
        start = max(0.0, float(_value(segment, "start", _value(segment, "startSec", 0.0)) or 0.0))
        end = max(start, float(_value(segment, "end", _value(segment, "endSec", start)) or start))
        raw_words = _value(segment, "words", None)

        if raw_words:
            for raw_word in raw_words:
                token = _word_text(raw_word)
                if not token:
                    continue
                w_start = max(
                    0.0,
                    float(_value(raw_word, "start", _value(raw_word, "startSec", start)) or start),
                )
                raw_end_val = _value(raw_word, "end", _value(raw_word, "endSec", None))
                raw_end = float(raw_end_val) if raw_end_val is not None else (w_start + 0.05)
                raw_duration = max(0.0, raw_end - w_start)
                w_end = raw_end if raw_end > w_start else (w_start + 0.05)
                prob = _value(raw_word, "probability", _value(raw_word, "confidence", None))
                raw_list.append({
                    "id": len(raw_list),
                    "text": token,
                    "start": w_start,
                    "end": w_end,
                    "raw_duration": round(raw_duration, 4),
                    "probability": float(prob) if prob is not None else None,
                    "source_segment": segment_index,
                    "speaker": speaker,
                    "source_boundary_before": source_boundary_before and len(raw_list) == first_result_index,
                })
            continue

        tokens = text.split()
        if not tokens:
            continue
        weights = [max(1, len(t)) for t in tokens]
        total = float(sum(weights))
        cursor = 0.0
        duration = max(0.05 * len(tokens), end - start)
        for token, weight in zip(tokens, weights):
            w_start = start + duration * (cursor / total)
            cursor += weight
            w_end = start + duration * (cursor / total)
            raw_list.append({
                "id": len(raw_list),
                "text": token,
                "start": w_start,
                "end": max(w_start + 0.05, w_end),
                "raw_duration": round(max(0.05, w_end - w_start), 4),
                "probability": None,
                "source_segment": segment_index,
                "speaker": speaker,
                "source_boundary_before": source_boundary_before and len(raw_list) == first_result_index,
            })

    # Merge BPE continuations (e.g. "$290" + ",000" -> "$290,000", "82" + ",000" -> "82,000")
    result: List[Dict[str, Any]] = []
    for item in raw_list:
        if (
            result
            and not item.get("source_boundary_before")
            and _is_bpe_continuation(result[-1]["text"], item["text"])
            and (item["start"] - result[-1]["end"]) < 0.25
        ):
            result[-1]["text"] = result[-1]["text"].rstrip() + item["text"].lstrip()
            result[-1]["end"] = max(result[-1]["end"], item["end"])
            result[-1]["raw_duration"] = round(
                float(result[-1].get("raw_duration", 0.05)) + float(item.get("raw_duration", 0.05)),
                4,
            )
            if result[-1]["probability"] is not None and item["probability"] is not None:
                result[-1]["probability"] = min(result[-1]["probability"], item["probability"])
        else:
            result.append(item)

    # Canonicalize split entity designators across ASR segment boundaries
    # e.g., "Tesla Powerwall." + "Three are seeing" -> "Tesla Powerwall" + "3 are seeing"
    for idx in range(len(result) - 1):
        prev_w = result[idx]
        cur_w = result[idx + 1]
        if cur_w.get("source_boundary_before"):
            continue
        prev_clean = _clean_token(prev_w["text"])
        cur_clean = _clean_token(cur_w["text"])
        gap = max(0.0, cur_w["start"] - prev_w["end"])
        if prev_clean in ENTITY_DESIGNATOR_HEADS and gap < 0.85:
            if cur_clean in SMALL_NUMBER_WORD_TO_DIGIT:
                # Check if cur_w is followed by a verb/auxiliary or punctuation, or if prev clause lacks a finite verb
                next_is_pred = (
                    idx + 2 < len(result)
                    and (
                        _clean_token(result[idx + 2]["text"]) in AUXILIARIES | COMMON_VERBS | PREPOSITIONS
                        or cur_w["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
                    )
                )
                if next_is_pred:
                    trailing_punct = ""
                    stripped_cur = cur_w["text"].rstrip()
                    while stripped_cur and stripped_cur[-1] in TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION:
                        trailing_punct = stripped_cur[-1] + trailing_punct
                        stripped_cur = stripped_cur[:-1]
                    prev_w["text"] = _replace_terminal_for_display(prev_w["text"], "")
                    cur_w["text"] = SMALL_NUMBER_WORD_TO_DIGIT[cur_clean] + trailing_punct
            elif re.fullmatch(r"\d+(?:\.\d+)?", cur_clean) and prev_w["text"].rstrip().endswith(TERMINAL_PUNCTUATION):
                prev_w["text"] = _replace_terminal_for_display(prev_w["text"], "")

    result = _collapse_spaced_acronyms_and_compounds(result)

    if result:
        result[0]["text"] = _capitalize_subtitle_opening(result[0]["text"])

    _reindex_word_sequence(result)
    return result


_HYPHENATED_INITIALISM_RE = re.compile(
    r"^(?P<lead>[\"'(\[\{«„“]*)"
    r"(?P<letters>(?:[A-Z]-){1,}[A-Z])"
    r"(?P<ver>-\d+)?"
    r"(?P<compound>-[a-z][a-z\-]*)?"
    r"(?P<suffix>(?:['’]s|s)?)"
    r"(?P<trail>[\"'.,;:!?…)\]\}>»”]*)$"
)


def _normalize_hyphenated_initialism_token(raw_t: str) -> str:
    """Collapse TTS-spelled uppercase initialisms for subtitle display
    (e.g. 'F-S-D' -> 'FSD', 'N-H-T-S-A,' -> 'NHTSA,', 'A-I-5' -> 'AI5', 'E-Vs' -> 'EVs')
    while preserving real English hyphenated words ('sharp-eyed', 'real-world', 'T-shirt', 'F-150').
    """
    m = _HYPHENATED_INITIALISM_RE.match(str(raw_t or ""))
    if not m:
        return raw_t
    letters = m.group("letters")
    ver = m.group("ver") or ""
    compound = m.group("compound") or ""
    suffix = m.group("suffix") or ""
    if ver and compound:
        return raw_t
    if letters == "A-B" and not ver and not compound:
        return raw_t
    collapsed = letters.replace("-", "")
    ver_clean = ver[1:] if ver else ""
    return f"{m.group('lead')}{collapsed}{ver_clean}{compound}{suffix}{m.group('trail')}"


def _collapse_spaced_acronyms_and_compounds(words: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Canonicalize spaced TTS acronyms ('A' + 'I' -> 'AI', 'A' + 'I' + 'five' -> 'AI5'),
    hyphenated initialisms ('F-S-D' -> 'FSD', 'N-H-T-S-A' -> 'NHTSA'),
    and hyphenated numeric idioms ('24-7' -> '24/7') while preserving word timings."""
    if not words:
        return words

    # First normalize standalone token forms like "24-7." -> "24/7." and "F-S-D" -> "FSD"
    for w in words:
        raw_t = w["text"]
        if re.match(r"^24-7(?=[,.;:!?…]*$)", raw_t):
            w["text"] = re.sub(r"^24-7", "24/7", raw_t, count=1)
            w["display_text"] = w["text"]
            raw_t = w["text"]
        norm_init = _normalize_hyphenated_initialism_token(raw_t)
        if norm_init != raw_t:
            w["text"] = norm_init
            w["display_text"] = norm_init

    pronoun_i_verbs = (
        AUXILIARIES
        | FINITE_CLAUSE_VERBS
        | {
            "think", "thought", "believe", "believed", "know", "knew", "want", "wanted",
            "need", "needed", "hope", "hoped", "mean", "meant", "say", "said", "see", "saw",
            "hear", "heard", "feel", "felt", "go", "went", "come", "came", "take", "took",
            "make", "made", "get", "got", "find", "found", "ask", "asked", "tell", "told",
            "work", "worked", "live", "lived", "love", "loved", "like", "liked", "use", "used",
        }
    )

    merged: List[Dict[str, Any]] = []
    i = 0
    n = len(words)
    while i < n:
        cur = words[i]
        if i + 1 < n:
            nxt = words[i + 1]
            cur_raw = cur["text"].strip()
            nxt_raw = nxt["text"].strip()
            cur_clean = _clean_token(cur_raw)
            nxt_clean = _clean_token(nxt_raw)
            gap = max(0.0, float(nxt["start"]) - float(cur["end"]))
            prev_clean = _clean_token(merged[-1]["text"]) if merged else ""
            after_clean = _clean_token(words[i + 2]["text"]) if (i + 2 < n) else ""

            is_spaced_ai = (
                cur_clean == "a"
                and nxt_clean == "i"
                and nxt_raw.startswith("I")
                and not cur_raw.endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
                and not nxt.get("source_boundary_before")
                and gap < 0.35
                and prev_clean not in LETTER_DESIGNATOR_HEADS
                and after_clean not in pronoun_i_verbs
            )
            if is_spaced_ai:
                trailing_punct = ""
                stripped_nxt = nxt_raw
                while stripped_nxt and stripped_nxt[-1] in TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION:
                    trailing_punct = stripped_nxt[-1] + trailing_punct
                    stripped_nxt = stripped_nxt[:-1]

                combined = dict(cur)
                # Check if immediately followed by a chip version number ("A I five" -> "AI5")
                if (
                    not trailing_punct
                    and i + 2 < n
                    and not words[i + 2].get("source_boundary_before")
                    and max(0.0, float(words[i + 2]["start"]) - float(nxt["end"])) < 0.35
                    and after_clean in {"five", "four", "three", "six", "5", "4", "3", "6"}
                    and (
                        i + 3 < n
                        and _clean_token(words[i + 3]["text"])
                        in {"chip", "chips", "processor", "processors", "hardware", "memory", "computer", "completed", "with"}
                    )
                ):
                    third = words[i + 2]
                    third_raw = third["text"].strip()
                    third_punct = ""
                    while third_raw and third_raw[-1] in TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION:
                        third_punct = third_raw[-1] + third_punct
                        third_raw = third_raw[:-1]
                    digit_str = SMALL_NUMBER_WORD_TO_DIGIT.get(after_clean, after_clean)
                    combined["text"] = f"AI{digit_str}{third_punct}"
                    combined["display_text"] = combined["text"]
                    combined["end"] = max(cur["end"], third["end"])
                    combined["raw_duration"] = round(
                        float(cur.get("raw_duration", 0.05))
                        + float(nxt.get("raw_duration", 0.05))
                        + float(third.get("raw_duration", 0.05)),
                        4,
                    )
                    merged.append(combined)
                    i += 3
                    continue

                combined["text"] = f"AI{trailing_punct}"
                combined["display_text"] = combined["text"]
                combined["end"] = max(cur["end"], nxt["end"])
                combined["raw_duration"] = round(
                    float(cur.get("raw_duration", 0.05)) + float(nxt.get("raw_duration", 0.05)),
                    4,
                )
                merged.append(combined)
                i += 2
                continue

        merged.append(cur)
        i += 1
    return merged


def _reindex_word_sequence(words: List[Dict[str, Any]]) -> None:
    for idx, word in enumerate(words):
        word["id"] = idx
        word["display_text"] = word["text"]
        word["terminal"] = word["text"].rstrip().endswith(TERMINAL_PUNCTUATION) or bool(word.get("section_header_end"))
        word["clause_end"] = word["text"].rstrip().endswith(CLAUSE_PUNCTUATION)
        word["pause_after"] = (
            max(0.0, words[idx + 1]["start"] - word["end"])
            if idx + 1 < len(words)
            else 0.0
        )


def _measure_window_rms_db(wav_path: Optional[Path], start_sec: float, end_sec: float) -> Optional[float]:
    if wav_path is None or not Path(wav_path).is_file():
        return None
    try:
        import numpy as np
        import soundfile as sf

        info = sf.info(str(wav_path))
        sr = int(info.samplerate or 0)
        if sr <= 0:
            return None
        s_frame = max(0, int(start_sec * sr))
        e_frame = min(int(info.frames), max(s_frame + 1, int(end_sec * sr)))
        if e_frame <= s_frame:
            return None
        data, _ = sf.read(str(wav_path), start=s_frame, stop=e_frame, always_2d=True)
        if data.size == 0:
            return None
        mono = np.mean(data, axis=1)
        rms = float(np.sqrt(np.mean(np.square(mono))))
        return 20.0 * math.log10(max(1e-9, rms))
    except Exception:
        try:
            import struct
            import wave

            with wave.open(str(wav_path), "rb") as wf:
                sr = wf.getframerate()
                nch = max(1, wf.getnchannels())
                sw = wf.getsampwidth()
                total_frames = wf.getnframes()
                if sr <= 0 or sw != 2:
                    return None
                s_frame = max(0, min(total_frames, int(start_sec * sr)))
                e_frame = max(s_frame + 1, min(total_frames, int(end_sec * sr)))
                if e_frame <= s_frame:
                    return None
                wf.setpos(s_frame)
                raw_bytes = wf.readframes(e_frame - s_frame)
                count = len(raw_bytes) // 2
                if count <= 0:
                    return None
                samples = struct.unpack(f"<{count}h", raw_bytes[: count * 2])
                mean_sq = sum((s / 32768.0) ** 2 for s in samples) / float(count)
                rms = math.sqrt(max(0.0, mean_sq))
                return 20.0 * math.log10(max(1e-9, rms))
        except Exception:
            return None


def filter_asr_hallucinations(
    words: List[Dict[str, Any]],
    wav_path: Optional[Path] = None,
    suspected_out: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Detect and handle Whisper 30s-window boundary micro-hallucinations (e.g. 'It's happening.'
    with 0.000s raw duration and p=0.0034 during -58 dBFS silence).

    - Never drops words solely because they repeat earlier words.
    - Requires BOTH anomalous ASR token evidence (collapsed duration <= 0.015s or span <= 0.12s
      AND low confidence min_prob < 0.05 / avg_prob < 0.35 at a segment boundary) AND acoustic
      verification (< -35 dBFS silence in Master WAV) before removing.
    - If Master WAV is unavailable, preserves the tokens and records them in `suspected_out`
      as unverified.
    """
    if len(words) <= 2:
        return words

    to_remove = set()
    n = len(words)
    idx = 0
    while idx < n:
        w = words[idx]
        at_seg_start = idx == 0 or w.get("source_segment") != words[idx - 1].get("source_segment")
        if at_seg_start:
            # Find micro-utterance span up to first terminal punctuation within 1..3 tokens
            span_end_idx = None
            for k in range(idx, min(n, idx + 3)):
                if k > idx and words[k].get("source_segment") != w.get("source_segment"):
                    break
                if words[k]["text"].rstrip().endswith(TERMINAL_PUNCTUATION):
                    span_end_idx = k + 1
                    break
            if span_end_idx is not None:
                span = words[idx:span_end_idx]
                probs = [float(x["probability"]) for x in span if x.get("probability") is not None]
                raw_durs = [float(x.get("raw_duration", x["end"] - x["start"])) for x in span]
                span_start = float(span[0]["start"])
                span_raw_end = float(span[-1]["start"]) + raw_durs[-1]
                span_total_raw_dur = max(0.0, span_raw_end - span_start)
                min_prob = min(probs) if probs else 1.0
                avg_prob = (sum(probs) / len(probs)) if probs else 1.0
                min_raw_dur = min(raw_durs) if raw_durs else 1.0

                is_anomalous_asr = (
                    len(probs) > 0
                    and (min_raw_dur <= 0.015 or span_total_raw_dur <= 0.12)
                    and (min_prob < 0.05 or avg_prob < 0.35)
                )
                if is_anomalous_asr:
                    next_start = float(words[span_end_idx]["start"]) if span_end_idx < n else (span_start + 0.35)
                    check_end = min(next_start, max(float(span[-1]["end"]), span_start + 0.25))
                    rms_db = _measure_window_rms_db(wav_path, span_start, check_end)
                    phrase_text = _join_tokens([x["text"] for x in span])
                    record = {
                        "text": phrase_text,
                        "start": round(span_start, 3),
                        "end": round(float(span[-1]["end"]), 3),
                        "min_probability": round(min_prob, 4),
                        "avg_probability": round(avg_prob, 4),
                        "min_raw_duration": round(min_raw_dur, 4),
                        "rms_db": round(rms_db, 2) if rms_db is not None else None,
                    }
                    if rms_db is not None and rms_db < -35.0:
                        record["verified_silent_hallucination"] = True
                        record["action"] = "removed"
                        if suspected_out is not None:
                            suspected_out.append(record)
                        for r_idx in range(idx, span_end_idx):
                            to_remove.add(r_idx)
                        idx = span_end_idx
                        continue
                    else:
                        record["verified_silent_hallucination"] = False
                        record["action"] = "kept_unverified" if rms_db is None else "kept_audible"
                        if suspected_out is not None:
                            suspected_out.append(record)
        idx += 1

    if not to_remove:
        return words

    filtered = [dict(w) for i, w in enumerate(words) if i not in to_remove]
    if filtered:
        filtered[0]["text"] = _capitalize_subtitle_opening(filtered[0]["text"])
        _reindex_word_sequence(filtered)
    return filtered


def _tokens_phonetically_or_orthographically_match(asr_tok: str, scr_tok: str) -> bool:
    """Return True if single ASR token and script token are close orthographic/phonetic variants
    (e.g. 'optimists' vs 'Optimus', 'Musk\\'s' vs 'Musk', 'Pepsico' vs 'PepsiCo')."""
    a_c = _clean_token(asr_tok)
    s_c = _clean_token(scr_tok)
    if not a_c or not s_c:
        return False
    if a_c == s_c:
        return True
    # Possessive / plural s stripping ("musk's" vs "musk", "optimus'" vs "optimus")
    a_stem = re.sub(r"(?:['’]s|s['’]|s)$", "", a_c)
    s_stem = re.sub(r"(?:['’]s|s['’]|s)$", "", s_c)
    if a_stem and len(a_stem) >= 3 and a_stem == s_stem:
        return True
    ratio = difflib.SequenceMatcher(None, a_c, s_c).ratio()
    if ratio >= 0.82:
        return True
    if (
        ratio >= 0.72
        and len(s_c) >= 5
        and len(a_c) >= 5
        and (a_c[:4] == s_c[:4] or scr_tok.strip()[0].isupper())
    ):
        return True
    return False


def recover_orthography_from_script(
    words: List[Dict[str, Any]],
    script_text: Optional[str],
    language: str = "en",
) -> List[Dict[str, Any]]:
    """Script-Assisted Orthographic Recovery (Section 3.2).

    Aligns the ASR word stream (which holds authoritative audio timestamps) with the
    original script text to recover exact capitalization, brand/proper nouns
    (PepsiCo, Sysco, Tesla Semi, Optimus, Megacharger), compact number/unit
    formatting ($290,000, 1.55 kWh, 4680, 50,000), and standalone section header
    line boundaries while preserving 100% of ASR timing.
    """
    if not words or not script_text or not script_text.strip():
        return words

    # Clean pause tags from script while preserving line structure for section headers
    cleaned_script = re.sub(r"\[pause[^\]]*\]", " ", script_text, flags=re.IGNORECASE)
    script_tokens: List[str] = []
    script_header_end_indices: set[int] = set()
    for raw_line in cleaned_script.splitlines():
        line_toks = [t.strip() for t in raw_line.split() if t.strip()]
        if not line_toks:
            continue
        script_tokens.extend(line_toks)
        last_tok = line_toks[-1].rstrip()
        if (
            1 <= len(line_toks) <= 8
            and not last_tok.endswith(CLAUSE_PUNCTUATION)
            and not any(_clean_token(t) in FINITE_CLAUSE_VERBS for t in line_toks)
        ):
            script_header_end_indices.add(len(script_tokens) - 1)

    if not script_tokens:
        return words

    asr_clean = [_clean_token(w["text"]) for w in words]
    scr_clean = [_clean_token(t) for t in script_tokens]

    matcher = difflib.SequenceMatcher(None, asr_clean, scr_clean, autojunk=False)
    opcodes = matcher.get_opcodes()

    recovered: List[Dict[str, Any]] = []

    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            for k in range(i2 - i1):
                w = dict(words[i1 + k])
                scr_idx = j1 + k
                scr_tok = script_tokens[scr_idx]
                # Preserve script casing and punctuation when underlying lexical token matches
                if _clean_token(w["text"]) == _clean_token(scr_tok):
                    w["text"] = scr_tok
                    w["display_text"] = scr_tok
                    w["script_confirmed_punct"] = True
                    if scr_tok.rstrip().endswith(TERMINAL_PUNCTUATION) or scr_idx in script_header_end_indices:
                        w["script_confirmed_terminal"] = True
                    if scr_idx in script_header_end_indices:
                        w["section_header_end"] = True
                recovered.append(w)
            continue

        if tag == "delete":
            # Spoken words in ASR not in script: keep them so we never drop spoken audio
            for k in range(i1, i2):
                recovered.append(dict(words[k]))
            continue

        if tag == "insert":
            # Script words not spoken in ASR: do not invent untimed words
            continue

        # tag == "replace"
        asr_slice = words[i1:i2]
        scr_slice = script_tokens[j1:j2]
        if not asr_slice:
            continue

        asr_phrase = " ".join(w["text"] for w in asr_slice)
        scr_phrase = " ".join(scr_slice)

        # Do not replace compact ASR digits (e.g. "55,", "37", "15-liter") with spelled-out TTS words ("fifty five")
        asr_has_digits = any(any(ch.isdigit() for ch in w["text"]) for w in asr_slice)
        scr_has_digits = any(any(ch.isdigit() for ch in t) for t in scr_slice)
        if asr_has_digits and not scr_has_digits:
            if scr_slice and (scr_slice[-1].rstrip().endswith(TERMINAL_PUNCTUATION) or (j2 - 1) in script_header_end_indices):
                asr_copy = [dict(w) for w in asr_slice]
                asr_copy[-1]["script_confirmed_terminal"] = True
                if (j2 - 1) in script_header_end_indices:
                    asr_copy[-1]["section_header_end"] = True
                recovered.extend(asr_copy)
            else:
                for w_orig in asr_slice:
                    recovered.append(dict(w_orig))
            continue

        # Do not split a compact ASR acronym (e.g. "AI") into spaced single letters ("A I") from a phonetic script
        if (
            len(scr_slice) > len(asr_slice)
            and all(len(_clean_token(t)) == 1 and t.strip()[0].isupper() for t in scr_slice if _clean_token(t))
        ):
            for w_orig in asr_slice:
                recovered.append(dict(w_orig))
            continue

        # Check if normalized forms match (e.g., "$290,000" vs "two hundred and ninety thousand dollars",
        # "1.55 kWh" vs "1.55 kilowatt hours", "4680" vs "four six eight zero", "PepsiCo" vs "Pepsico")
        asr_norm = [s.canonical for s in collapse_number_tokens(asr_phrase.split(), language=language)]
        scr_norm = [s.canonical for s in collapse_number_tokens(scr_phrase.split(), language=language)]

        norm_matches = (asr_norm == scr_norm and len(scr_norm) > 0)
        if not norm_matches and len(asr_norm) > 0 and len(scr_norm) > 0:
            joined_asr = "".join(asr_norm)
            joined_scr = "".join(scr_norm)
            if joined_asr == joined_scr:
                norm_matches = True
            elif len(asr_slice) == len(scr_slice) and all(
                _tokens_phonetically_or_orthographically_match(w_o["text"], s_t)
                for w_o, s_t in zip(asr_slice, scr_slice)
            ):
                norm_matches = True
            else:
                ratio = difflib.SequenceMatcher(None, joined_asr, joined_scr).ratio()
                if ratio >= 0.82 and abs(len(asr_slice) - len(scr_slice)) <= 2:
                    norm_matches = True

        if norm_matches and 1 <= len(scr_slice) <= len(asr_slice) + 1:
            if len(scr_slice) == len(asr_slice):
                for idx_s, (w_orig, s_tok) in enumerate(zip(asr_slice, scr_slice)):
                    w = dict(w_orig)
                    scr_idx = j1 + idx_s
                    w["text"] = s_tok
                    w["display_text"] = s_tok
                    if s_tok.rstrip().endswith(TERMINAL_PUNCTUATION) or scr_idx in script_header_end_indices:
                        w["script_confirmed_terminal"] = True
                    if scr_idx in script_header_end_indices:
                        w["section_header_end"] = True
                    recovered.append(w)
            else:
                # Distribute the ASR span [start, end] proportionally across scr_slice tokens
                span_start = asr_slice[0]["start"]
                span_end = max(span_start + 0.05, asr_slice[-1]["end"])
                span_dur = span_end - span_start
                weights = [max(1, len(t)) for t in scr_slice]
                total_w = float(sum(weights))
                cursor = 0.0
                min_prob = min(
                    (w["probability"] for w in asr_slice if w.get("probability") is not None),
                    default=None,
                )
                for idx_s, (s_tok, weight) in enumerate(zip(scr_slice, weights)):
                    scr_idx = j1 + idx_s
                    w_s = span_start + span_dur * (cursor / total_w)
                    cursor += weight
                    w_e = span_start + span_dur * (cursor / total_w)
                    base_w = dict(asr_slice[min(idx_s, len(asr_slice) - 1)])
                    base_w["text"] = s_tok
                    base_w["display_text"] = s_tok
                    base_w["start"] = round(w_s, 3)
                    base_w["end"] = round(max(w_s + 0.04, w_e), 3)
                    base_w["probability"] = min_prob
                    if s_tok.rstrip().endswith(TERMINAL_PUNCTUATION) or scr_idx in script_header_end_indices:
                        base_w["script_confirmed_terminal"] = True
                    if scr_idx in script_header_end_indices:
                        base_w["section_header_end"] = True
                    base_w["source_boundary_before"] = (
                        asr_slice[0].get("source_boundary_before", False) and idx_s == 0
                    )
                    recovered.append(base_w)
        else:
            # Even if the full slice didn't match, check 1-to-1 token recovery when lengths match
            if len(asr_slice) == len(scr_slice):
                for idx_s, (w_orig, s_tok) in enumerate(zip(asr_slice, scr_slice)):
                    w = dict(w_orig)
                    scr_idx = j1 + idx_s
                    if _tokens_phonetically_or_orthographically_match(w_orig["text"], s_tok) and not (
                        any(ch.isdigit() for ch in w_orig["text"]) and not any(ch.isdigit() for ch in s_tok)
                    ):
                        w["text"] = s_tok
                        w["display_text"] = s_tok
                        if s_tok.rstrip().endswith(TERMINAL_PUNCTUATION) or scr_idx in script_header_end_indices:
                            w["script_confirmed_terminal"] = True
                        if scr_idx in script_header_end_indices:
                            w["section_header_end"] = True
                    recovered.append(w)
            else:
                for w_orig in asr_slice:
                    recovered.append(dict(w_orig))

    recovered = _collapse_spaced_acronyms_and_compounds(recovered)
    _reindex_word_sequence(recovered)
    return recovered


def detect_section_header_boundaries(words: List[Dict[str, Any]]) -> None:
    """Detect standalone Title-Case section/chapter headers in the word stream
    (e.g. 'The Trojan Horse', 'The $10,000 Money Equation', 'The Hidden Catch',
    'The Ultimate Data Trap') so they are never merged into the opening of the
    following sentence.
    """
    n = len(words)
    if n < 3:
        return

    minor_title_connectors = {"the", "a", "an", "of", "in", "on", "to", "for", "and", "or", "vs"}
    idx = 0
    while idx < n - 1:
        is_start_of_unit = (
            idx == 0
            or bool(words[idx - 1].get("terminal"))
            or bool(words[idx - 1].get("section_header_end"))
            or bool(words[idx].get("source_boundary_before"))
            or max(0.0, float(words[idx]["start"]) - float(words[idx - 1]["end"])) >= 0.45
        )
        if not is_start_of_unit:
            idx += 1
            continue

        first_raw = words[idx]["text"].strip()
        if not first_raw or not first_raw[0].isupper():
            idx += 1
            continue

        matched_end: Optional[int] = None
        for span_len in range(2, 7):
            h_end = idx + span_len
            if h_end >= n:
                break
            span = words[idx:h_end]
            # Internal words of a header cannot have terminal or clause punctuation
            if any(w["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION) for w in span[:-1]):
                break
            last_w = span[-1]
            last_raw = last_w["text"].strip()
            last_clean = _clean_token(last_raw)
            if not last_raw or last_raw.endswith(CLAUSE_PUNCTUATION):
                continue
            if not last_raw[0].isupper() or last_clean in FORBIDDEN_ENDINGS or last_clean in CLAUSE_STARTERS:
                continue

            # Must not contain any finite clause verb
            if any(_clean_token(w["text"]) in FINITE_CLAUSE_VERBS for w in span):
                break

            # Every non-connector token in span must be Title-Case or a number/currency expression
            all_title_case = True
            cap_count = 0
            for pos_w, w_item in enumerate(span):
                w_r = w_item["text"].strip()
                w_c = _clean_token(w_r)
                if not w_r:
                    all_title_case = False
                    break
                if w_r[0].isupper():
                    cap_count += 1
                elif re.search(r"\d", w_r):
                    pass
                elif pos_w > 0 and w_c in minor_title_connectors:
                    pass
                else:
                    all_title_case = False
                    break
            if not all_title_case or cap_count < 2:
                continue

            # If the header already ends with terminal punctuation, mark it as a section header
            if last_raw.endswith(TERMINAL_PUNCTUATION) or last_w.get("section_header_end"):
                matched_end = h_end
                break

            # Otherwise, check if the next word starts a new capitalized sentence
            next_w = words[h_end]
            next_raw = next_w["text"].strip()
            next_clean = _clean_token(next_raw)
            if not next_raw or not next_raw[0].isupper():
                continue
            if f"{last_clean} {next_clean}" in KNOWN_PHRASES or _is_entity_designator_pair(words, h_end - 1):
                continue

            if next_clean in HEADER_NEXT_SENTENCE_STARTERS:
                matched_end = h_end
                break

        if matched_end is not None:
            header_last = words[matched_end - 1]
            header_last["section_header_end"] = True
            header_last["script_confirmed_terminal"] = True
            header_last["terminal"] = True
            if matched_end < n:
                words[matched_end]["source_boundary_before"] = True
            for k in range(idx, matched_end):
                words[k]["in_section_header"] = True
            idx = matched_end
        else:
            idx += 1


def _looks_like_verb(token: str) -> bool:
    clean = _clean_token(token)
    if clean in COMMON_VERBS or clean in VI_VERBS:
        return True
    if len(clean) >= 5 and (clean.endswith("ed") or clean.endswith("ing")) and clean not in PRENOMINAL_MODIFIERS:
        return True
    return False


def _looks_like_standalone_title(words: Sequence[Dict[str, Any]], index: int) -> bool:
    if words[index].get("section_header_end"):
        return True
    following = [_clean_token(word["text"]) for word in words[index + 1 : index + 7]]
    if len(following) < 4 or following[0] not in {"the", "a", "an"}:
        return False
    return "that" in following[:4] and any(_looks_like_verb(token) for token in following[2:])


COMPLEMENT_TAKING_VERBS = {
    "proves", "prove", "proved", "shows", "show", "showed", "means", "mean", "meant",
    "says", "say", "said", "knows", "know", "knew", "thinks", "think", "thought",
    "believes", "believe", "believed", "ensures", "ensure", "ensured", "confirms",
    "confirm", "confirmed", "reveals", "reveal", "revealed", "indicates", "indicate",
    "indicated", "demonstrates", "demonstrate", "demonstrated", "illustrates",
    "illustrate", "illustrated", "determines", "determine", "determined", "requires",
    "require", "required", "expects", "expect", "expected",
}

SUBORDINATE_STARTERS = {
    "until", "if", "when", "while", "because", "although", "though", "unless",
    "since", "once", "after", "before", "that", "whether",
}


def sanitize_blind_asr_punctuation(words: List[Dict[str, Any]]) -> None:
    """Heals false commas hallucinated by blind ASR inside tight prepositional or noun phrases
    (e.g. 'stay independent inside, the homes' or 'such as the Optimus, fall at an event').
    Never touches words whose punctuation was confirmed by an original script.
    """
    n = len(words)
    if n < 2:
        return
    for idx in range(n - 1):
        w = words[idx]
        if w.get("script_confirmed_punct") or w.get("script_confirmed_terminal"):
            continue
        raw = str(w.get("text", "")).strip()
        if not raw.endswith(","):
            continue
        next_w = words[idx + 1]
        gap = max(0.0, float(next_w["start"]) - float(w["end"]))
        if gap >= 0.65:
            continue
        w_clean = _clean_token(raw)
        next_clean = _clean_token(next_w["text"])

        # 1. Preposition/determiner/auxiliary followed immediately by its object (e.g. "inside, the homes")
        if (
            gap < 0.30
            and w_clean in (PREPOSITIONS | DETERMINERS | AUXILIARIES | {"inside", "outside", "within", "without"})
            and next_clean in (DETERMINERS | SUBJECT_PRONOUNS | {"you", "it", "them", "us", "me", "him", "her"})
        ):
            stripped = raw[:-1].rstrip()
            w["text"] = stripped
            w["display_text"] = stripped
            w["punct"] = ""
            w["clause_break"] = False
            continue

        # 2. "such as the <Noun>, <Noun/Verb> <Preposition>" (e.g. "such as the Optimus, fall at an event")
        if (
            idx >= 2
            and _clean_token(words[idx - 1]["text"]) in DETERMINERS
            and _clean_token(words[idx - 2]["text"]) in (PREPOSITIONS | {"as"})
            and idx + 2 < n
            and _clean_token(words[idx + 2]["text"]) in PREPOSITIONS
            and next_clean not in CONJUNCTIONS
        ):
            stripped = raw[:-1].rstrip()
            w["text"] = stripped
            w["display_text"] = stripped
            w["punct"] = ""
            w["clause_break"] = False


ACTIVE_REPORTING_PAST_VERBS = {
    "emphasized", "acknowledged", "explained", "confirmed", "announced", "noted",
    "stated", "revealed", "demonstrated", "prioritized", "published", "argued",
    "warned", "predicted", "promised", "pointed", "said", "told", "asked",
    "showed", "proved", "highlighted", "stressed", "shared", "added", "claimed",
}

REPORTING_FINITE_FOLLOWERS = (
    {"that", "how", "why", "whether", "what", "if", "when", "where", "who", "to"}
    | DETERMINERS
    | SUBJECT_PRONOUNS
    | {"it", "you", "there", "one"}
)

PLURAL_RELATIVE_ANTECEDENTS = {
    "cells", "batteries", "actuators", "sensors", "motors", "robots", "vehicles",
    "cars", "trucks", "packs", "panels", "rates", "grids", "bills", "homes",
    "families", "parents", "insiders", "leaks", "bottlenecks", "shortages",
    "restrictions", "incidents", "chores", "tasks", "routines", "objects",
    "movements", "targets", "details", "hands", "fingers", "arms", "legs",
}

PLURAL_WHICH_VERB_FIXES = {
    "offers": "offer",
    "makes": "make",
    "allows": "allow",
    "gives": "give",
    "provides": "provide",
    "requires": "require",
    "uses": "use",
    "comes": "come",
    "keeps": "keep",
}

SEALING_CONTEXT_MODIFIERS = {
    "water-resistant", "water", "resistant", "waterproof", "weatherproof",
    "airtight", "hermetic", "dust", "dust-resistant", "dustproof",
    "environmental", "protective", "rubber", "silicone", "industrial",
}


def normalize_blind_asr_context(words: List[Dict[str, Any]]) -> None:
    """General-purpose contextual & document-level entity normalization for Blind ASR
    (when no reference script is provided):
    1. Document-level entity consistency: if 'Optimus' (or a dominant proper noun) appears in the
       transcript/context, normalize near-homophone ASR misrecognitions like 'optimists'/'optimist' -> 'Optimus'.
    2. Contextual technical homophones: 'water-resistant ceiling' -> 'water-resistant sealing'.
    3. Spurious "'s" after proper nouns before active past-tense reporting verbs:
       "Elon Musk's emphasized that..." -> "Elon Musk emphasized that...", while strictly preserving
       genuine possessives before participial modifiers ("At Tesla's stated $20,000 target").
    4. Plural antecedent agreement across ', which': 'battery cells, which offers' -> 'which offer'.
    """
    n = len(words)
    if n == 0:
        return

    clean_tokens = [_clean_token(w["text"]) for w in words]
    has_robotics_or_optimus_context = any(
        tok in {"optimus", "tesla", "humanoid", "robot", "robots", "actuator", "actuators"}
        for tok in clean_tokens
    )

    for idx, w in enumerate(words):
        if w.get("script_confirmed_punct") or w.get("script_confirmed_terminal"):
            continue
        raw = str(w.get("text", "")).strip()
        if not raw:
            continue
        clean = clean_tokens[idx]

        # Extract leading/trailing punctuation around core token
        m = re.match(r"^([^A-Za-z0-9$€£]*)([A-Za-z0-9$€£'’.-]+?)([^A-Za-z0-9$€£]*)$", raw)
        if not m:
            continue
        lead_punct, core, trail_punct = m.groups()

        # 1. Entity consistency: "optimists" / "optimist" -> "Optimus" in robotics/Optimus context
        if has_robotics_or_optimus_context and clean in {"optimists", "optimist"}:
            new_tok = f"{lead_punct}Optimus{trail_punct}"
            w["text"] = new_tok
            w["display_text"] = new_tok
            clean_tokens[idx] = "optimus"
            continue

        # 2. Contextual homophone: "ceiling" -> "sealing" after water-resistant / waterproof / etc.
        if clean == "ceiling" and idx > 0:
            prev_window = set(clean_tokens[max(0, idx - 3) : idx])
            if prev_window & SEALING_CONTEXT_MODIFIERS:
                replacement_core = "Sealing" if core[0].isupper() else "sealing"
                new_tok = f"{lead_punct}{replacement_core}{trail_punct}"
                w["text"] = new_tok
                w["display_text"] = new_tok
                clean_tokens[idx] = "sealing"
                continue

        # 3. Spurious "'s" on a capitalized proper noun before an active past-tense reporting verb
        # e.g. "Elon Musk's emphasized that..." -> "Elon Musk emphasized that..."
        # Preserve genuine possessives when preceded by a preposition/determiner ("At Tesla's stated $20,000")
        # or when the past participle modifies a following number/noun.
        if (
            idx + 1 < n
            and core[0].isupper()
            and (core.endswith("'s") or core.endswith("’s"))
            and not trail_punct
            and clean_tokens[idx + 1] in ACTIVE_REPORTING_PAST_VERBS
        ):
            # Walk back across multi-word proper noun (e.g. "Elon Musk's") to check token before subject
            subj_start = idx
            while (
                subj_start > 0
                and words[subj_start - 1]["text"].strip()[:1].isupper()
                and not words[subj_start - 1]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
            ):
                subj_start -= 1
            preceded_by_prep_or_det = (
                subj_start > 0
                and clean_tokens[subj_start - 1] in (PREPOSITIONS | DETERMINERS)
                and not words[subj_start - 1]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
            )
            after_verb = clean_tokens[idx + 2] if idx + 2 < n else ""
            after_is_number = bool(re.fullmatch(r"[$€£]?\d[\d,.:/-]*%?", after_verb)) or after_verb in NUMBER_WORDS
            if (
                not preceded_by_prep_or_det
                and not after_is_number
                and after_verb in REPORTING_FINITE_FOLLOWERS
            ):
                stripped_core = core[:-2]
                if stripped_core:
                    new_tok = f"{lead_punct}{stripped_core}{trail_punct}"
                    w["text"] = new_tok
                    w["display_text"] = new_tok
                    clean_tokens[idx] = _clean_token(new_tok)
                    continue

        # 4. Plural non-restrictive relative clause agreement: "<plural noun>, which offers" -> "which offer"
        if (
            idx >= 2
            and clean in PLURAL_WHICH_VERB_FIXES
            and clean_tokens[idx - 1] == "which"
            and words[idx - 2]["text"].rstrip().endswith(",")
            and clean_tokens[idx - 2] in PLURAL_RELATIVE_ANTECEDENTS
        ):
            base_verb = PLURAL_WHICH_VERB_FIXES[clean]
            replacement_core = base_verb.capitalize() if core[0].isupper() else base_verb
            new_tok = f"{lead_punct}{replacement_core}{trail_punct}"
            w["text"] = new_tok
            w["display_text"] = new_tok
            clean_tokens[idx] = base_verb


def _is_suspicious_terminal(words: Sequence[Dict[str, Any]], index: int) -> bool:
    if index >= len(words) - 1:
        return False
    current = words[index]
    if not current.get("terminal"):
        return False
    if current.get("script_confirmed_terminal") or current.get("section_header_end"):
        return False
    next_word = words[index + 1]
    gap = max(0.0, next_word["start"] - current["end"])
    current_clean = _clean_token(current["text"])
    next_raw = next_word["text"].strip()
    next_clean = _clean_token(next_raw)

    if _looks_like_standalone_title(words, index):
        return False
    if f"{current_clean} {next_clean}" in KNOWN_PHRASES:
        return True
    if current_clean in ENTITY_DESIGNATOR_HEADS and re.fullmatch(r"\d+(?:\.\d+)?", next_clean) and gap < 0.85:
        return True
    if (
        current_clean == "moment"
        and next_clean in {"a", "an"}
        and index > 0
        and _clean_token(words[index - 1]["text"]) == "the"
        and gap < 0.45
    ):
        return True
    if next_raw and next_raw[0].islower() and gap < 0.45:
        return True
    if current_clean in NOISY_ABBREVIATIONS:
        return True

    # False terminal after a complement-taking verb inside a subordinate clause
    # e.g., "until Tesla proves. Optimus is 100% reliable"
    if current_clean in COMPLEMENT_TAKING_VERBS and gap < 0.40:
        prev_window = [_clean_token(w["text"]) for w in words[max(0, index - 4) : index]]
        next_window = [_clean_token(w["text"]) for w in words[index + 1 : min(len(words), index + 4)]]
        if any(tok in SUBORDINATE_STARTERS for tok in prev_window) and any(
            tok in FINITE_CLAUSE_VERBS or _looks_like_verb(tok) for tok in next_window
        ):
            return True

    sentence_start = index
    while sentence_start > 0 and not words[sentence_start - 1].get("terminal"):
        sentence_start -= 1
    fragment_words = words[sentence_start : index + 1]
    fragment_length = len(fragment_words)
    fragment_phrase = " ".join(_clean_token(word["text"]) for word in fragment_words)
    if fragment_phrase in SHORT_STANDALONE and gap < 0.45:
        return False

    # False Whisper period after a short verbless introductory prepositional/adverbial phrase
    # (e.g. "Right now across America. The average bill...", "In May 2026. The final Model S...")
    first_frag_clean = _clean_token(fragment_words[0]["text"]) if fragment_words else ""
    intro_starters = PREPOSITIONS | {
        "right", "early", "late", "earlier", "later",
        "today", "yesterday", "tomorrow", "now", "here", "there", "according",
        "compared", "thanks", "due", "prior", "next", "first", "second", "third",
        "finally", "meanwhile", "instead", "clearly", "fortunately", "unfortunately",
    }
    if (
        2 <= fragment_length <= 7
        and gap < 0.55
        and first_frag_clean in intro_starters
        and not _has_predicate(fragment_words)
        and not any(w.get("in_section_header") for w in fragment_words)
        and not next_word.get("in_section_header")
    ):
        return True

    if fragment_length <= 2 and gap < 0.12 and current_clean not in SHORT_STANDALONE:
        if next_raw and next_raw[0].islower() and next_clean not in CLAUSE_STARTERS:
            return True
    if re.fullmatch(r"\d+", current_clean) and next_clean in NUMBER_WORDS and gap < 0.35:
        return True
    return False


def _false_terminal_display_replacement(words: Sequence[Dict[str, Any]], index: int) -> Optional[str]:
    if not _is_suspicious_terminal(words, index) or index >= len(words) - 1:
        return None
    current_clean = _clean_token(words[index]["text"])
    next_raw = words[index + 1]["text"].strip()
    next_clean = _clean_token(next_raw)
    if current_clean in ENTITY_DESIGNATOR_HEADS and re.fullmatch(r"\d+(?:\.\d+)?", next_clean):
        return ""
    if current_clean in COMPLEMENT_TAKING_VERBS:
        return ""
    if _looks_like_standalone_title(words, index):
        return None
    if f"{current_clean} {next_clean}" in KNOWN_PHRASES:
        return ""
    if next_clean in {"at", "to", "of", "for", "in", "on", "into", "onto", "from"}:
        return ""

    sentence_start = index
    while sentence_start > 0 and not words[sentence_start - 1].get("terminal"):
        sentence_start -= 1
    fragment_words = words[sentence_start : index + 1]
    first_frag_clean = _clean_token(fragment_words[0]["text"]) if fragment_words else ""
    if (
        2 <= len(fragment_words) <= 7
        and not _has_predicate(fragment_words)
        and first_frag_clean in (
            PREPOSITIONS
            | {
                "right", "early", "late", "earlier", "later",
                "today", "yesterday", "tomorrow", "now", "here", "there", "according",
                "compared", "thanks", "due", "prior", "next", "first", "second", "third",
                "finally", "meanwhile", "instead", "clearly", "fortunately", "unfortunately",
            }
        )
    ):
        return ","

    if not next_raw or not next_raw[0].islower() or re.fullmatch(r"\d+(?:[.,]\d+)?", current_clean):
        return None
    return ","


def mark_hard_boundaries(
    words: List[Dict[str, Any]],
    profile: LayoutProfile,
    cue_protected: Optional[Dict[int, str]] = None,
) -> List[int]:
    """Return exclusive global word indexes that partition independent DP blocks."""
    boundaries: List[int] = []
    protected_map = cue_protected or {}
    lowercase_after_comma_vocab = (
        DETERMINERS
        | PREPOSITIONS
        | CONJUNCTIONS
        | AUXILIARIES
        | PRENOMINAL_MODIFIERS
        | COMMON_VERBS
        | SUBJECT_PRONOUNS
        | {
            "there", "here", "what", "which", "who", "where", "when", "why", "how",
            "more", "less", "most", "many", "much", "few", "several", "other", "another",
            "such", "almost", "nearly", "roughly", "about", "around", "over", "under",
        }
    ) - {"i"}
    for word in words:
        word["display_text"] = word["text"]
    for idx, word in enumerate(words):
        is_hard_sentence = (
            bool(word.get("section_header_end"))
            or (bool(word.get("terminal")) and not _is_suspicious_terminal(words, idx))
        )
        word["hard_sentence_end"] = is_hard_sentence
        replacement = _false_terminal_display_replacement(words, idx)
        if replacement is not None:
            new_tok = _replace_terminal_for_display(word["text"], replacement)
            word["display_text"] = new_tok
            word["text"] = new_tok
            word["terminal"] = False
            word["clause_end"] = new_tok.endswith(CLAUSE_PUNCTUATION)
            if idx + 1 < len(words):
                nxt_raw = words[idx + 1]["text"].strip()
                nxt_clean = _clean_token(nxt_raw)
                if (
                    nxt_raw
                    and nxt_raw[0].isupper()
                    and not nxt_raw.isupper()
                    and nxt_clean in lowercase_after_comma_vocab
                ):
                    lowered = nxt_raw[0].lower() + nxt_raw[1:]
                    words[idx + 1]["text"] = lowered
                    words[idx + 1]["display_text"] = lowered
        if is_hard_sentence and idx + 1 < len(words):
            words[idx + 1]["display_text"] = _capitalize_subtitle_opening(words[idx + 1]["display_text"])
        if idx == len(words) - 1:
            boundaries.append(idx + 1)
            continue
        gap = max(0.0, words[idx + 1]["start"] - word["end"])
        source_boundary = bool(words[idx + 1].get("source_boundary_before"))
        boundary_id = idx + 1
        if boundary_id in protected_map and not is_hard_sentence and not source_boundary and gap < 1.15:
            continue
        if is_hard_sentence or gap >= profile.hard_pause or source_boundary:
            boundaries.append(boundary_id)
    if not boundaries or boundaries[-1] != len(words):
        boundaries.append(len(words))
    return boundaries


def _is_proper_noun_pair(words: Sequence[Dict[str, Any]], idx: int) -> bool:
    """Detect 2-word capitalized Proper Nouns (e.g. 'Tesla Semi', 'Elon Musk', 'Giga Texas')."""
    if idx < 0 or idx >= len(words) - 1:
        return False
    if words[idx].get("section_header_end") or words[idx + 1].get("source_boundary_before"):
        return False
    w1_raw = words[idx]["text"].strip()
    w2_raw = words[idx + 1]["text"].strip()
    if w1_raw.endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION):
        return False
    w1_clean = _clean_token(w1_raw)
    w2_clean = _clean_token(w2_raw)
    if not w1_clean or not w2_clean:
        return False
    if not (w1_raw[0].isupper() and w2_raw[0].isupper()):
        return False
    # Do not chain across the end of an already-matched 2-word known proper noun (e.g. "United States" | "Patent Application")
    if (
        idx > 0
        and not words[idx - 1]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
        and f"{_clean_token(words[idx - 1]['text'])} {w1_clean}" in KNOWN_PHRASES
        and f"{w1_clean} {w2_clean}" not in KNOWN_PHRASES
    ):
        return False
    if (
        w1_clean in COMMON_SENTENCE_STARTERS
        or w2_clean in COMMON_SENTENCE_STARTERS
        or w2_clean in FORBIDDEN_ENDINGS
        or w2_clean in HEADER_NEXT_SENTENCE_STARTERS
    ):
        return False
    return True


def _is_entity_designator_pair(words: Sequence[Dict[str, Any]], idx: int) -> bool:
    """Detect Product/Model/Policy/Standard + Version/Number/Letter (e.g. 'Powerwall 3', 'Model 3',
    'Model S', 'Model X', 'Option A', 'Option B', 'NEM 3.0', 'ISO 9001', 'iPhone 17')."""
    if idx < 0 or idx >= len(words) - 1:
        return False
    w1_raw = words[idx]["text"].strip()
    w2_raw = words[idx + 1]["text"].strip()
    if w1_raw.endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION):
        return False
    gap = max(0.0, float(words[idx + 1]["start"]) - float(words[idx]["end"]))
    if gap >= 1.15:
        return False
    w1_clean = _clean_token(w1_raw)
    w2_clean = _clean_token(w2_raw)
    if not w1_clean or not w2_clean:
        return False
    w2_stripped = w2_raw.rstrip(".,;:!?…")
    is_single_upper_letter = (
        len(w2_stripped) == 1
        and w2_stripped.isalpha()
        and w2_stripped.isupper()
        and w1_clean in LETTER_DESIGNATOR_HEADS
        and (w1_raw[0].isupper() or w2_clean != "a" or w1_clean in {"option", "model", "plan", "tier", "grade", "class"})
    )
    if is_single_upper_letter:
        return True
    is_version_num = bool(re.fullmatch(r"\d+(?:\.\d+)?[a-z]?", w2_clean)) or w2_clean in SMALL_NUMBER_WORD_TO_DIGIT
    if not is_version_num:
        return False
    if w1_clean in ENTITY_DESIGNATOR_HEADS:
        return True
    # Also match any capitalized brand/acronym (>= 2 letters) followed by a version number,
    # provided w1 is not a common sentence starter, verb, preposition, or determiner
    if (
        len(w1_clean) >= 2
        and (w1_raw[0].isupper() or w1_raw.isupper())
        and w1_clean not in COMMON_SENTENCE_STARTERS
        and w1_clean not in FORBIDDEN_ENDINGS
        and w1_clean not in CLAUSE_STARTERS
        and not _looks_like_verb(w1_raw)
    ):
        return True
    return False


def build_protected_boundary_map(
    words: Sequence[Dict[str, Any]],
) -> Tuple[Dict[int, str], Dict[int, str]]:
    """Build O(1) maps keyed by global exclusive word boundary IDs:
    - cue_protected: boundaries that must not be split across separate cues.
    - line_protected: boundaries that must not be split across lines inside a cue either.
    """
    cue_protected: Dict[int, str] = {}
    line_protected: Dict[int, str] = {}
    clean = [_clean_token(word["text"]) for word in words]
    n = len(words)

    # 1. Known phrases (multi-word entities, phrasal verbs, idioms, compounds)
    for start in range(n):
        for size in range(MAX_KNOWN_PHRASE_WORDS, 1, -1):
            end = start + size
            if end > n:
                continue
            if any(words[pos].get("source_boundary_before") for pos in range(start + 1, end)):
                continue
            if any(
                words[pos]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
                for pos in range(start, end - 1)
            ):
                continue
            if any(
                max(0.0, float(words[pos]["start"]) - float(words[pos - 1]["end"])) >= 1.15
                for pos in range(start + 1, end)
            ):
                continue
            phrase = " ".join(clean[start:end])
            if phrase in KNOWN_PHRASES:
                allow_line_wrap = phrase in LINE_WRAP_ALLOWED_PHRASES
                for boundary in range(start + 1, end):
                    cue_protected[boundary] = f"protected phrase: {phrase}"
                    if not allow_line_wrap:
                        line_protected[boundary] = f"protected phrase: {phrase}"
                break

    # 1b. Brand/Product/Policy/Standard + Version/Number (e.g. "Powerwall 3", "Tesla Powerwall 3",
    # "Tesla Model 3", "NEM 3.0", "ISO 9001", "iPhone 17") and introducing heads ("called NEM 3.0")
    for idx in range(n - 1):
        if _is_entity_designator_pair(words, idx):
            span_start = idx
            if (
                idx > 0
                and not words[idx - 1]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
                and (_is_proper_noun_pair(words, idx - 1) or clean[idx - 1] in ENTITY_DESIGNATOR_HEADS)
                and max(0.0, float(words[idx]["start"]) - float(words[idx - 1]["end"])) < 1.15
            ):
                span_start = idx - 1
            entity_text = _join_tokens([words[k]["text"] for k in range(span_start, idx + 2)])
            for b in range(span_start + 1, idx + 2):
                cue_protected[b] = f"protected entity designator: {entity_text}"
                line_protected[b] = f"protected entity designator: {entity_text}"
            # Keep "called NEM 3.0" / "named Powerwall 3" / "Type Option A" together in the same cue
            if span_start > 0 and clean[span_start - 1] in {"called", "named", "type"}:
                cue_protected[span_start] = f"named entity introduction: {words[span_start - 1]['text']} {entity_text}"
            elif (
                span_start >= 2
                and clean[span_start - 2] == "like"
                and clean[span_start - 1] in {"the", "a", "an"}
            ):
                cue_protected[span_start - 1] = f"exemplar entity: like {words[span_start - 1]['text']} {entity_text}"
                cue_protected[span_start] = f"exemplar entity: like {words[span_start - 1]['text']} {entity_text}"

    # 1c. Quantifier + "of" (e.g. "millions of", "thousands of", "billions of", "hundreds of")
    for idx in range(n - 1):
        if (
            not words[idx]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
            and clean[idx] in QUANTIFIER_OF_HEADS
            and clean[idx + 1] == "of"
        ):
            q_phrase = f"{words[idx]['text']} {words[idx + 1]['text']}"
            cue_protected[idx + 1] = f"quantifier of-phrase: {q_phrase}"
            if not (idx > 0 and clean[idx - 1] in {"so", "too", "how", "as"} and clean[idx] in {"much", "many", "little", "few"}):
                line_protected[idx + 1] = f"quantifier of-phrase: {q_phrase}"

    # 1d. Section headers: keep all tokens of a standalone section header in one cue
    for idx in range(n - 1):
        if (
            words[idx].get("in_section_header")
            and words[idx + 1].get("in_section_header")
            and not words[idx].get("section_header_end")
        ):
            cue_protected[idx + 1] = "section header phrase"

    # 2. Short 3-item coordinate noun lists: "X, Y, and Z" or "X, Y and Z"
    # Example: "cars, trucks, and robots." or "steel, aluminum, and glass."
    for idx in range(n - 3):
        w1_raw = words[idx]["text"].rstrip()
        w3_clean = clean[idx + 2]
        w4_clean = clean[idx + 3]
        if (
            w1_raw.endswith(",")
            and not w1_raw.endswith(TERMINAL_PUNCTUATION)
            and w3_clean in {"and", "or", "và", "hoặc"}
            and w4_clean
            and not _looks_like_verb(words[idx]["text"])
            and not _looks_like_verb(words[idx + 1]["text"])
            and not _looks_like_verb(words[idx + 3]["text"])
        ):
            list_text = _join_tokens([words[k]["text"] for k in range(idx, idx + 4)])
            if display_width(list_text) <= 42:
                cue_protected[idx + 1] = f"3-item coordinate list: {list_text}"
                cue_protected[idx + 2] = f"3-item coordinate list: {list_text}"
                cue_protected[idx + 3] = f"3-item coordinate list: {list_text}"
                line_protected[idx + 1] = f"3-item list head: {list_text}"
                line_protected[idx + 3] = f"3-item list conjunction: {list_text}"

    # 3. Coordinate noun pairs without commas:
    # Distinguish bare pairs ("PepsiCo and Sysco", "Americans and Europeans", "vegetables and eggs")
    # from modified coordinate phrases ("[Mod1 + Noun1] and [Mod2 + Noun2]" like "soaring rates and failing grids")
    for idx in range(n - 2):
        w1_raw = words[idx]["text"].rstrip()
        w2_clean = clean[idx + 1]
        w3_raw = words[idx + 2]["text"].rstrip()
        if (
            not w1_raw.endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
            and w2_clean in {"and", "or", "và", "hay", "hoặc"}
            and clean[idx]
            and clean[idx + 2]
            and clean[idx] not in FORBIDDEN_ENDINGS
            and clean[idx + 2] not in FORBIDDEN_ENDINGS
            and clean[idx + 2] not in {"then", "sau", "so", "therefore", "yet", "still"}
            and not _looks_like_verb(w1_raw)
            and not _looks_like_verb(w3_raw)
        ):
            next_is_clause_verb = (
                idx + 3 < n
                and _looks_like_verb(words[idx + 3]["text"])
                and clean[idx + 3] not in {"have", "has", "had", "are", "were"}
                and clean[idx + 2] in SUBJECT_PRONOUNS
            )
            if next_is_clause_verb:
                continue

            left_has_modifier = (
                idx > 0
                and not words[idx - 1]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
                and (
                    clean[idx - 1] in PRENOMINAL_MODIFIERS
                    or (
                        idx >= 2
                        and clean[idx - 2] in DETERMINERS
                        and not words[idx - 2]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
                    )
                )
            )
            right_is_modifier_np = (
                (clean[idx + 2] in PRENOMINAL_MODIFIERS or clean[idx + 2] in QUANTIFIER_OF_HEADS)
                and idx + 3 < n
                and not w3_raw.endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
                and (
                    clean[idx + 3] == "of"
                    or clean[idx + 3] not in FORBIDDEN_ENDINGS | COMMON_VERBS | CLAUSE_STARTERS
                )
            )

            if left_has_modifier or right_is_modifier_np:
                # Modified coordinate phrase (e.g. "soaring rates and failing grids", "an onboard supercomputer and dozens of motors"):
                # Protect each [Mod + Noun] unit and keep "and" attached to the second NP,
                # while allowing a clean break BEFORE "and".
                cue_protected[idx + 2] = f"coordinate conjunction before modified NP: {words[idx + 1]['text']} {words[idx + 2]['text']}"
                line_protected[idx + 2] = f"coordinate conjunction before modified NP: {words[idx + 1]['text']} {words[idx + 2]['text']}"
                if left_has_modifier:
                    mod_np1 = f"{words[idx - 1]['text']} {words[idx]['text']}"
                    cue_protected[idx] = f"modified coordinate NP1: {mod_np1}"
                    line_protected[idx] = f"modified coordinate NP1: {mod_np1}"
                if right_is_modifier_np:
                    mod_np2 = f"{words[idx + 2]['text']} {words[idx + 3]['text']}"
                    cue_protected[idx + 3] = f"modified coordinate NP2: {mod_np2}"
                    line_protected[idx + 3] = f"modified coordinate NP2: {mod_np2}"
            else:
                pair_text = _join_tokens([words[idx]["text"], words[idx + 1]["text"], words[idx + 2]["text"]])
                if display_width(pair_text) <= 28:
                    cue_protected[idx + 1] = f"coordinate noun pair: {pair_text}"
                    cue_protected[idx + 2] = f"coordinate noun pair: {pair_text}"
                    line_protected[idx + 2] = f"coordinate noun pair conjunction: {pair_text}"
                    prev_clean = clean[idx - 1] if idx > 0 else ""
                    if display_width(pair_text) <= 20 and prev_clean not in PREPOSITIONS:
                        line_protected[idx + 1] = f"coordinate noun pair: {pair_text}"

    # 4. Tight subordinate starter + pronoun subject + verb ("that it depends", "that they are")
    for idx in range(n - 2):
        w1_raw = words[idx]["text"].rstrip()
        w2_raw = words[idx + 1]["text"].rstrip()
        if (
            not w1_raw.endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
            and not w2_raw.endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
            and clean[idx] in {"that", "whether", "if", "when", "where", "who", "because", "while"}
            and clean[idx + 1] in (SUBJECT_PRONOUNS | {"it", "you", "there", "one"})
            and (_looks_like_verb(words[idx + 2]["text"]) or clean[idx + 2] in AUXILIARIES)
        ):
            sub_phrase = _join_tokens([words[idx]["text"], words[idx + 1]["text"], words[idx + 2]["text"]])
            cue_protected[idx + 1] = f"subordinate subject-verb: {sub_phrase}"
            cue_protected[idx + 2] = f"subordinate subject-verb: {sub_phrase}"
            line_protected[idx + 1] = f"subordinate subject: {words[idx]['text']} {words[idx + 1]['text']}"

    non_head_noun_followers = (
        CLAUSE_STARTERS
        | PREPOSITIONS
        | AUXILIARIES
        | COMMON_VERBS
        | DETERMINERS
        | {
            "and", "or", "just", "only", "even", "already", "still", "nearly",
            "almost", "roughly", "about", "around", "more", "less", "later",
            "ago", "earlier", "before", "after", "now", "then", "here", "there",
            "like", "as", "than", "alone", "empty", "upfront", "away", "back",
            "together", "apart", "instead", "forever",
        }
    )

    # 5. Pairwise lexical, numeric, unit, and grammatical protections
    for idx in range(n - 1):
        left = clean[idx]
        right = clean[idx + 1]
        left_raw = words[idx]["text"].strip()
        right_raw = words[idx + 1]["text"].strip()
        boundary = idx + 1
        if not left or not right:
            continue
        if words[idx + 1].get("source_boundary_before"):
            continue
        gap = max(0.0, float(words[idx + 1]["start"]) - float(words[idx]["end"]))
        if gap >= 1.15:
            continue

        left_is_terminal = bool(words[idx].get("terminal")) and not _is_suspicious_terminal(words, idx)
        left_has_punct = left_raw.endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
        split_token_boundary = right_raw.startswith(("-", ",")) or left_raw.endswith("-")
        left_number = bool(re.fullmatch(r"[$€£]?\d[\d,.:/-]*%?", left)) or left in NUMBER_WORDS
        right_number = bool(re.fullmatch(r"[$€£]?\d[\d,.:/-]*%?", right)) or right in NUMBER_WORDS
        is_copula_before_that_clause = (
            left in {"is", "was", "are", "were"}
            and right in {"that", "whether", "what", "why", "how", "where", "when", "who"}
            and idx + 2 < n
            and (clean[idx + 2] in (SUBJECT_PRONOUNS | {"it", "you", "there", "this", "these", "those"}) or clean[idx + 2] in DETERMINERS)
        )

        reason: Optional[str] = None
        line_protect_also = True

        if split_token_boundary:
            reason = "split punctuation or hyphenated token"
        elif not left_has_punct and right in REFLEXIVE_PRONOUNS:
            reason = f"verb/preposition with reflexive pronoun: {left_raw} {right_raw}"
        elif (
            not left_has_punct
            and left == "out"
            and idx > 0
            and clean[idx - 1] in {"come", "comes", "came", "coming", "turn", "turns", "turned", "point", "points", "pointed"}
            and right == "to"
        ):
            reason = f"phrasal verb with to-complement: {words[idx - 1]['text']} {left_raw} {right_raw}"
            line_protect_also = False
        elif not left_has_punct and left == "like" and right in DETERMINERS:
            reason = f"comparative preposition with determiner: {left_raw} {right_raw}"
            line_protect_also = False
        elif (
            not left_has_punct
            and (left_number or left in UNIT_WORDS or left in {"once", "twice", "thrice"})
            and right in {"per", "a", "an"}
            and idx + 2 < n
            and clean[idx + 2] in UNIT_WORDS
        ):
            rate_text = f"{left_raw} {right_raw} {words[idx + 2]['text']}"
            cue_protected[boundary] = f"unit rate: {rate_text}"
            cue_protected[boundary + 1] = f"unit rate: {rate_text}"
            line_protected[boundary + 1] = f"unit rate: {rate_text}"
            if display_width(rate_text) <= 18:
                line_protected[boundary] = f"unit rate: {rate_text}"
            continue
        elif not left_has_punct and left in {"very", "quite", "too", "fairly", "rather"} and right not in CLAUSE_STARTERS:
            reason = f"degree intensifier with modified word: {left_raw} {right_raw}"
        elif not left_has_punct and (left in FORBIDDEN_ENDINGS or left.endswith("'s") or left.endswith("’s")):
            if right not in {"before", "after", "when", "while", "because", "if", "although"}:
                reason = f"forbidden ending: {left}"
                if is_copula_before_that_clause or left in NEGATION_CONTRACTIONS:
                    line_protect_also = False
                elif left == "if" and idx > 0 and clean[idx - 1] == "what":
                    line_protect_also = False
                elif left in DETERMINERS and display_width(right_raw) >= 15:
                    line_protect_also = False
        elif not left_has_punct and left_number and right in UNIT_WORDS:
            reason = f"number and unit: {left_raw} {right_raw}"
            if idx >= 2 and clean[idx - 1] == "to":
                line_protect_also = False
        elif (
            not left_has_punct
            and left_number
            and right not in non_head_noun_followers
        ):
            reason = f"number and modified word: {left_raw} {right_raw}"
            line_protect_also = False
        elif not left_has_punct and left in UNIT_WORDS and right in UNIT_WORDS and left in {"million", "billion", "trillion", "thousand", "hundred", "kilowatt", "megawatt", "gigawatt"}:
            reason = f"scale and unit: {left_raw} {right_raw}"
        elif (
            not left_has_punct
            and left in UNIT_WORDS
            and not left.endswith("s")
            and idx > 0
            and (
                bool(re.fullmatch(r"[$€£]?\d[\d,.:/-]*%?", clean[idx - 1]))
                or clean[idx - 1] in NUMBER_WORDS
                or clean[idx - 1] in {"kilowatt", "megawatt", "gigawatt"}
            )
            and right not in non_head_noun_followers
            and not right_number
        ):
            reason = f"unit modifier with head noun: {left_raw} {right_raw}"
            line_protect_also = False
        elif not left_has_punct and left_number and right == "to" and idx + 2 < n and (
            bool(re.fullmatch(r"[$€£]?\d[\d,.:/-]*%?", clean[idx + 2])) or clean[idx + 2] in NUMBER_WORDS
        ):
            cue_protected[boundary] = "numeric range"
            cue_protected[boundary + 1] = "numeric range"
            line_protected[boundary] = "numeric range"
            line_protected[boundary + 1] = "numeric range"
            continue
        elif not left_has_punct and left in {"kilo", "mega", "giga", "tera"} and right in UNIT_WORDS:
            reason = "multi-word unit"
        elif _is_entity_designator_pair(words, idx):
            reason = f"entity designator: {left_raw} {right_raw}"
        elif _is_proper_noun_pair(words, idx):
            reason = f"proper noun: {left_raw} {right_raw}"
        elif not left_has_punct and left in {"self", "real", "split"} and right in {"driving", "time", "second"}:
            reason = "compound modifier"
        elif (
            left_raw.endswith(",")
            and left in PRENOMINAL_MODIFIERS
            and right in PRENOMINAL_MODIFIERS
        ):
            reason = "coordinate modifiers"
            line_protect_also = False
        elif not left_has_punct and left in PRENOMINAL_MODIFIERS and right not in CLAUSE_STARTERS:
            reason = f"modifier with following word: {left}"
            line_protect_also = False
        elif (
            not left_has_punct
            and idx > 0
            and clean[idx - 1] in DETERMINERS
            and not words[idx - 1]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
            and left not in (CLAUSE_STARTERS | PREPOSITIONS | AUXILIARIES | COMMON_VERBS | DETERMINERS)
            and right not in non_head_noun_followers
            and not _looks_like_verb(left_raw)
            and not _looks_like_verb(right_raw)
        ):
            reason = f"determiner-modifier-noun phrase: {words[idx - 1]['text']} {left_raw} {right_raw}"
            line_protect_also = False
        elif (
            not left_has_punct
            and left.endswith("ly")
            and left not in {"elderly", "friendly", "family", "only", "likely", "unlikely", "early"}
            and right not in CLAUSE_STARTERS
            and right not in PREPOSITIONS
            and not (
                idx > 0
                and clean[idx - 1] in {"very", "quite", "too", "so", "more", "most"}
                and right in {"is", "are", "was", "were"}
            )
        ):
            reason = "adverb with following predicate or modifier"
            line_protect_also = False
        elif not left_has_punct and left in {"already", "still", "never", "always", "just"} and _looks_like_verb(right_raw):
            reason = f"adverb with verb: {left} {right}"
            line_protect_also = False
        elif not left_has_punct and _looks_like_verb(left_raw) and right_number and gap < 0.35:
            reason = f"verb with numeric object: {left_raw} {right_raw}"
            line_protect_also = False
        elif not left_has_punct and left in COMPLEMENT_TAKING and right in PREPOSITIONS | DETERMINERS | {"than", "to", "it", "down", "up", "in", "out"}:
            reason = f"complement after: {left}"
            line_protect_also = False
        elif not left_has_punct and left in AUXILIARIES and right not in CLAUSE_STARTERS:
            reason = f"auxiliary with following predicate: {left}"
            if is_copula_before_that_clause or left in NEGATION_CONTRACTIONS:
                line_protect_also = False

        if reason and not left_is_terminal:
            cue_protected[boundary] = reason
            preceded_by_conj_or_prep = idx > 0 and clean[idx - 1] in {"and", "or", "to", "at", "for", "of", "with", "by", "from", "in"}
            if line_protect_also and not (
                right_number
                and not preceded_by_conj_or_prep
                and (left == "than" or left in {"precisely", "roughly", "nearly", "almost", "approximately", "about", "around"})
            ):
                line_protected[boundary] = reason

    return cue_protected, line_protected


def _is_clause_conjunction_boundary(words: Sequence[Dict[str, Any]], boundary: int) -> bool:
    """Return True when boundary is immediately BEFORE a conjunction/relative that connects
    two clauses (both left and right sides contain a verb/predicate)."""
    if boundary <= 0 or boundary >= len(words):
        return False
    left_word = words[boundary - 1]
    left_raw = left_word["text"].rstrip()
    left_clean = _clean_token(left_raw)
    right_word = words[boundary]
    right_clean = _clean_token(right_word["text"])
    if right_clean not in {"and", "but", "so", "because", "although", "though", "while", "when", "if", "which", "where", "và", "nhưng", "vì", "khi", "nếu", "mà"}:
        return False
    # Do not split between a cognitive/reporting verb and its wh-complement clause when unpunctuated (e.g. "remember when")
    if (
        not left_raw.endswith(CLAUSE_PUNCTUATION + TERMINAL_PUNCTUATION)
        and right_clean in {"when", "where", "if", "whether"}
        and left_clean in {"remember", "know", "knew", "see", "saw", "think", "thought", "say", "says", "said", "show", "shows", "ask", "asked"}
    ):
        return False
    left_start = max(0, boundary - 8)
    for k in range(boundary - 1, left_start - 1, -1):
        if k < boundary - 1 and words[k].get("hard_sentence_end"):
            left_start = k + 1
            break
    left_has_verb = any(_looks_like_verb(w["text"]) for w in words[left_start:boundary])
    right_end = min(len(words), boundary + 8)
    for k in range(boundary, right_end):
        if words[k].get("hard_sentence_end"):
            right_end = k + 1
            break
    right_has_verb = any(_looks_like_verb(w["text"]) for w in words[boundary + 1 : right_end])
    return left_has_verb and right_has_verb


def _boundary_features(
    words: Sequence[Dict[str, Any]],
    boundary: int,
    profile: LayoutProfile,
    protected: Dict[int, str],
    *,
    line_wrap: bool = False,
) -> Tuple[float, List[str]]:
    """Cost and reasons for a boundary between boundary-1 and boundary."""
    if boundary <= 0 or boundary >= len(words):
        return 0.0, ["block edge"]
    if words[boundary].get("source_boundary_before"):
        return -10000.0, ["source file boundary"]
    left = words[boundary - 1]
    right = words[boundary]
    left_raw = left["text"].rstrip()
    left_clean = _clean_token(left_raw)
    right_clean = _clean_token(right["text"])
    left_is_terminal = bool(left.get("hard_sentence_end"))
    left_has_clause_punct = left_raw.endswith(CLAUSE_PUNCTUATION)
    gap = max(0.0, right["start"] - left["end"])
    cost = 160.0
    reasons = ["mid-sentence boundary"]

    if boundary in protected:
        cost += 6000.0
        reasons.append(protected[boundary])

    if left_is_terminal:
        cost -= 1800.0
        reasons.append("sentence end")
    elif left_has_clause_punct:
        clause_start = boundary - 1
        while clause_start > 0:
            prev_w = words[clause_start - 1]
            if (
                prev_w.get("hard_sentence_end")
                or words[clause_start].get("source_boundary_before")
                or prev_w["text"].rstrip().endswith(CLAUSE_PUNCTUATION + TERMINAL_PUNCTUATION)
            ):
                break
            clause_start -= 1
        clause_span = words[clause_start:boundary]
        if (
            not line_wrap
            and profile.max_lines >= 2
            and len(clause_span) <= 4
            and not _has_predicate(clause_span)
        ):
            # Short verbless introductory phrase (e.g. "Right now across America,", "In May 2026,"):
            # prefer wrapping onto Line 2 of a 2-line cue rather than splitting into a 1-line cue
            cost -= 140.0
            reasons.append("short introductory phrase comma")
        else:
            cost -= 780.0
            reasons.append("clause punctuation")

    if gap >= profile.preferred_pause:
        cost -= 900.0
        reasons.append("preferred pause")
    elif gap >= profile.soft_pause:
        cost -= 480.0
        reasons.append("soft pause")
    elif gap >= 0.12:
        cost -= 120.0
        reasons.append("micro pause")
    elif gap <= 0.04:
        cost += 120.0
        reasons.append("continuous speech")

    if _is_clause_conjunction_boundary(words, boundary):
        cost -= 580.0
        reasons.append("independent clause conjunction")
    elif right_clean in CLAUSE_STARTERS and boundary not in protected:
        if right_clean in {"and", "or", "và", "hay", "hoặc"} and not left_has_clause_punct and not line_wrap:
            if boundary + 1 < len(words) and _clean_token(words[boundary + 1]["text"]) in PRENOMINAL_MODIFIERS:
                cost -= 300.0
                reasons.append("coordinate modified noun phrase split before conjunction")
        else:
            cost -= 280.0
            reasons.append("clause starter")

    # Never end a cue or line on a forbidden function word unless punctuated
    if not left_is_terminal and not left_has_clause_punct:
        right_is_number = bool(re.fullmatch(r"[$€£]?\d[\d,.:/-]*%?", right_clean)) or right_clean in NUMBER_WORDS
        left_is_number = bool(re.fullmatch(r"[$€£]?\d[\d,.:/-]*%?", left_clean)) or left_clean in NUMBER_WORDS
        is_copula_that = (
            line_wrap
            and left_clean in {"is", "was", "are", "were"}
            and right_clean in {"that", "whether", "what", "why", "how", "where", "when", "who"}
        )
        # Prevent stranding the final word before a comma into the start of the next cue
        if (
            not line_wrap
            and right["text"].rstrip().endswith(CLAUSE_PUNCTUATION)
            and right_clean not in {"however", "meanwhile", "instead", "therefore", "otherwise", "first", "second", "third", "finally"}
        ):
            cost += 2200.0
            reasons.append("pre-comma word spillover")

        if left_is_number and right_clean in UNIT_WORDS:
            if line_wrap and boundary >= 2 and _clean_token(words[boundary - 2]["text"]) == "to":
                cost += 120.0
                reasons.append(f"line wrap after numeric range before unit: {left_raw} {right['text']}")
            else:
                cost += 5800.0
                reasons.append(f"number-unit split: {left_raw} {right['text']}")
        if _is_entity_designator_pair(words, boundary - 1):
            cost += 6000.0
            reasons.append(f"entity-designator split: {left_raw} {right['text']}")
        if left_clean in FORBIDDEN_ENDINGS or left_clean.endswith("'s") or left_clean.endswith("’s"):
            if line_wrap and left_clean == "than" and right_is_number:
                cost -= 80.0
                reasons.append("line wrap after comparative 'than' before number")
            elif is_copula_that:
                cost -= 80.0
                reasons.append("line wrap after copula before complement clause")
            elif line_wrap and left_clean in NEGATION_CONTRACTIONS:
                # Handled below via semantic negation penalty so ultra-long lines can still wrap if forced
                pass
            elif line_wrap and left_clean == "if" and boundary >= 2 and _clean_token(words[boundary - 2]["text"]) == "what":
                cost += 180.0
                reasons.append("soft line wrap after 'what if'")
            elif line_wrap and left_clean in DETERMINERS and display_width(right["text"].strip()) >= 15:
                cost += 180.0
                reasons.append(f"line wrap after determiner before long word: {left_clean} {right_clean}")
            else:
                cost += 5400.0
                reasons.append(f"forbidden ending: {left_clean}")
        if left_clean in NEGATION_WORDS and right_clean not in CLAUSE_STARTERS:
            neg_pen = 1750.0 if line_wrap else 2200.0
            cost += neg_pen
            reasons.append(f"negation split from following predicate: {left_clean}")
        elif (
            boundary >= 2
            and _clean_token(words[boundary - 2]["text"]) in NEGATION_WORDS
            and left_clean in {"just", "only", "even", "really", "simply", "ever"}
            and right_clean not in CLAUSE_STARTERS
        ):
            cost += 1350.0
            reasons.append(f"negation modifier split from complement: {left_clean}")
        if left_clean in COMPLEMENT_TAKING:
            if line_wrap and right_clean in DETERMINERS:
                cost += 120.0
                reasons.append(f"soft line wrap after transitive/participle: {left_clean}")
            else:
                cost += 1400.0
                reasons.append(f"complement expected after: {left_clean}")
        if left_clean in PRENOMINAL_MODIFIERS:
            next_is_compound_head = (
                line_wrap
                and boundary + 1 < len(words)
                and not right["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
                and (
                    f"{right_clean} {_clean_token(words[boundary + 1]['text'])}" in KNOWN_PHRASES
                    or _clean_token(words[boundary + 1]["text"]) not in FORBIDDEN_ENDINGS | COMMON_VERBS | CLAUSE_STARTERS
                )
            )
            if next_is_compound_head:
                cost += 160.0
                reasons.append(f"line wrap after modifier before compound noun: {left_clean}")
            else:
                cost += 1700.0
                reasons.append(f"modifier should stay with following word: {left_clean}")
        if (
            left_clean.endswith("ly")
            and left_clean not in {"elderly", "friendly", "family", "only", "likely", "unlikely", "early"}
            and right_clean not in CLAUSE_STARTERS
            and right_clean not in PREPOSITIONS
        ):
            if line_wrap and right_is_number and left_clean in {"precisely", "roughly", "nearly", "almost", "approximately"}:
                cost -= 60.0
                reasons.append("line wrap after approximator before number")
            else:
                cost += 1200.0
                reasons.append("adverb should stay with following predicate/modifier")

        next_after_right = _clean_token(words[boundary + 1]["text"]) if (boundary + 1 < len(words)) else ""
        right_starts_negation_or_phrasal = (
            right_clean in NEGATION_WORDS
            or (right_clean in AUXILIARIES and next_after_right in NEGATION_WORDS)
            or (right_clean in AUXILIARIES and boundary + 2 < len(words) and f"{next_after_right} {_clean_token(words[boundary + 2]['text'])}" in KNOWN_PHRASES)
        )

        if line_wrap:
            # Semantic Line Balancing inside a 2-line cue:
            # 1. Reward wrapping before a Prepositional Phrase or Infinitive Clause (e.g. "store cheap solar energy / from the afternoon")
            if (
                right_clean in PREPOSITIONS
                and right_clean not in {"of"}
                and left_clean not in COMPLEMENT_TAKING
                and left_clean not in FORBIDDEN_ENDINGS
            ):
                cost -= 220.0
                reasons.append("line wrap before prepositional phrase")
            # 2. Reward wrapping before a negated auxiliary or modal + phrasal verb (e.g. "But what if you / could fight back?")
            if right_starts_negation_or_phrasal and left_clean not in FORBIDDEN_ENDINGS:
                cost -= 120.0
                reasons.append("line wrap before negated or phrasal predicate")
            # 3. Avoid splitting a pronoun subject (e.g. "you buy", "they are") from its verb across lines,
            # while allowing a multi-word Subject NP (e.g. "your Powerwall 3 / can") to wrap cleanly before its verb
            elif (_looks_like_verb(right["text"]) or right_clean in AUXILIARIES) and left_clean not in CLAUSE_STARTERS:
                if left_clean in (SUBJECT_PRONOUNS | {"it", "you", "who", "that", "which"}):
                    cost += 680.0
                    reasons.append("pronoun subject-predicate line split")
        else:
            # Avoid splitting a short subject (1-3 words) or any pronoun subject from its verb across separate cues
            if (
                (_looks_like_verb(right["text"]) or right_clean in AUXILIARIES)
                and not right_starts_negation_or_phrasal
                and left_clean not in CLAUSE_STARTERS
                and gap < profile.preferred_pause
            ):
                phrase_len = 1
                k = boundary - 2
                while k >= max(0, boundary - 5):
                    if words[k]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION):
                        break
                    phrase_len += 1
                    k -= 1
                if phrase_len <= 3 or left_clean in (SUBJECT_PRONOUNS | {"it", "you", "who", "that", "which"}):
                    cost += 680.0
                    reasons.append("short subject-predicate split")
            # Avoid splitting a modal/auxiliary + transitive verb from its direct object NP across cues
            if (
                boundary >= 2
                and _clean_token(words[boundary - 2]["text"]) in AUXILIARIES
                and _looks_like_verb(left_raw)
                and left_clean not in {"be", "is", "are", "was", "were", "been", "being"}
                and (right_clean in DETERMINERS or right_clean in PRENOMINAL_MODIFIERS or right_is_number)
                and gap < profile.preferred_pause
            ):
                cost += 460.0
                reasons.append(f"verb-object split: {left_clean} {right_clean}")

    return cost, reasons


def _wrap_words(
    cue_words: Sequence[Dict[str, Any]],
    profile: LayoutProfile,
    line_protected: Dict[int, str],
) -> Optional[List[str]]:
    """Wrap cue_words into 1 or 2 balanced lines strictly <= profile.max_width."""
    texts = tuple(_display_token(word) for word in cue_words)
    if not texts:
        return None
    one_line = _join_tokens(texts)
    total_chars = display_width(one_line)

    if total_chars > profile.max_cue_chars and len(cue_words) > 1:
        return None

    if profile.max_lines == 1:
        if total_chars <= profile.max_width:
            return [one_line]
        if (
            profile.format_id == "16:9"
            and profile.max_width < total_chars <= SEMANTIC_OVERFLOW_MAX_WIDTH
            and _clean_token(cue_words[0]["text"]) in DETERMINERS
            and (_clean_token(cue_words[0]["text"]) != "that" or cue_words[0]["text"].strip()[:1].isupper())
            and cue_words[-1]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
            and any(_looks_like_verb(word["text"]) for word in cue_words)
        ):
            return [one_line]
        if (
            profile.format_id == "16:9"
            and profile.max_width < total_chars <= CONTINUATION_OVERFLOW_MAX_WIDTH
            and bool(cue_words and cue_words[0].get("semantic_continuation_overflow"))
        ):
            return [one_line]
        return None

    if total_chars <= profile.target_width:
        return [one_line]

    n = len(cue_words)
    best: Optional[Tuple[float, List[str]]] = None

    for split_idx in range(1, n):
        global_boundary = cue_words[split_idx]["id"]
        if global_boundary in line_protected:
            continue

        line1 = _join_tokens(texts[:split_idx])
        line2 = _join_tokens(texts[split_idx:])
        w1 = display_width(line1)
        w2 = display_width(line2)
        if w1 > profile.max_width or w2 > profile.max_width:
            continue

        score = abs(w1 - w2) * 3.2
        if w1 < 7 or w2 < 7:
            score += 400.0
        elif w1 < 11 or w2 < 11:
            score += 140.0

        # Penalty against leaving a single orphan word on Line 1 or Line 2
        if split_idx == 1 and n >= 3:
            score += 1550.0
        if split_idx == n - 1 and n >= 3:
            if not (w2 >= 12 and re.search(r"\d.*-.*\d", texts[-1])):
                score += 1550.0

        boundary_cost, _ = _boundary_features(
            cue_words,
            split_idx,
            profile,
            {},
            line_wrap=True,
        )
        if boundary_cost >= 4000.0:
            continue
        score += max(-300.0, boundary_cost)

        if best is None or score < best[0]:
            best = (score, [line1, line2])

    if total_chars <= profile.max_width:
        one_score = (total_chars - profile.target_width) * 4.0
        if best is None or one_score <= best[0]:
            return [one_line]

    return best[1] if best else None


def _has_predicate(cue_words: Sequence[Dict[str, Any]]) -> bool:
    return any(_looks_like_verb(word["text"]) for word in cue_words)


def _standalone_is_valid(
    cue_words: Sequence[Dict[str, Any]],
    *,
    is_block_start: bool = False,
) -> bool:
    phrase = " ".join(_clean_token(word["text"]) for word in cue_words).strip()
    if phrase in SHORT_STANDALONE or phrase in KNOWN_PHRASES:
        return True
    if cue_words and cue_words[-1].get("hard_sentence_end"):
        if (
            is_block_start
            or bool(cue_words[0].get("source_boundary_before"))
            or bool(cue_words[-1].get("section_header_end"))
        ):
            return True
    if len(cue_words) == 1:
        token = cue_words[0]["text"].rstrip()
        if display_width(token) >= 12 and re.search(r"\d.*-.*\d", token):
            if (cue_words[0]["end"] - cue_words[0]["start"]) >= 1.5:
                return True
    return False


def _local_line_boundaries(cue_words: Sequence[Dict[str, Any]], lines: Sequence[str]) -> List[int]:
    if len(lines) <= 1:
        return []
    boundaries: List[int] = []
    cursor = 0
    for line in lines[:-1]:
        for end in range(cursor + 1, len(cue_words) + 1):
            if _join_tokens([_display_token(word) for word in cue_words[cursor:end]]) == line:
                boundaries.append(end)
                cursor = end
                break
    return boundaries


def _cue_cost(
    words: Sequence[Dict[str, Any]],
    start: int,
    end: int,
    profile: LayoutProfile,
    cue_protected: Dict[int, str],
    line_protected: Dict[int, str],
    is_block_end: bool,
) -> Tuple[float, Optional[List[str]], Dict[str, Any]]:
    cue_words = words[start:end]
    if not cue_words:
        return math.inf, None, {}
    if len(cue_words) > profile.max_words:
        return math.inf, None, {}
    if start in cue_protected or (not is_block_end and end in cue_protected):
        return math.inf, None, {}

    raw_duration = max(0.05, cue_words[-1]["end"] - cue_words[0]["start"])
    if raw_duration > profile.max_duration + 1e-6:
        return math.inf, None, {}

    lines = _wrap_words(cue_words, profile, line_protected)
    if lines is None:
        if len(cue_words) == 1:
            lines = [_display_token(cue_words[0])]
        else:
            return math.inf, None, {}

    text = "\n".join(lines)
    visible_chars = _visible_chars(text)
    widest_line = max(display_width(line) for line in lines)

    # Estimate achievable display duration (including available post-cue silence up to next word)
    gap_after = (
        max(0.0, words[end]["start"] - cue_words[-1]["end"])
        if end < len(words)
        else 0.60
    )
    usable_tail = max(0.10, min(0.80, gap_after - 0.06)) if gap_after >= 0.10 else 0.04
    achievable_duration = min(profile.max_duration, raw_duration + usable_tail)
    cps = visible_chars / max(0.10, achievable_duration)
    word_count = len(cue_words)

    cost = 55.0 if profile.max_lines >= 2 else 0.0
    cost += abs(word_count - profile.target_words) * 7.5
    cost += abs(raw_duration - profile.target_duration) * 16.0
    cost += abs(widest_line - profile.target_width) * 1.8
    if widest_line > profile.max_width:
        cost += (widest_line - profile.max_width) ** 2 * SEMANTIC_OVERFLOW_PENALTY

    if cps > profile.target_cps:
        cost += (cps - profile.target_cps) ** 2 * 18.0
    if cps > 17.5:
        cost += (cps - 17.5) ** 2 * 55.0
    if cps > profile.max_cps - 0.3:
        cost += 3500.0 + (cps - (profile.max_cps - 0.3)) ** 2 * 140.0
    if achievable_duration < profile.min_duration:
        cost += 2200.0 + (profile.min_duration - achievable_duration) * 3500.0
    elif raw_duration < profile.min_duration:
        cost += 700.0 + (profile.min_duration - raw_duration) * 1800.0

    is_block_start = (
        start == 0
        or bool(words[start - 1].get("hard_sentence_end"))
        or bool(cue_words[0].get("source_boundary_before"))
    )
    if word_count == 1 and not _standalone_is_valid(cue_words, is_block_start=is_block_start):
        if not is_block_end:
            return math.inf, None, {}
        cost += 6500.0
    elif word_count == 1 and not (is_block_start and is_block_end):
        cost += 950.0
    elif word_count == 2 and not _standalone_is_valid(cue_words, is_block_start=is_block_start):
        if profile.max_lines == 1 and not is_block_end:
            return math.inf, None, {}
        cost += 1350.0 if not is_block_end else 3200.0 if profile.max_lines == 1 else 850.0
    elif (
        word_count == 3
        and profile.max_lines >= 2
        and not (is_block_start and is_block_end)
        and not cue_words[-1].get("section_header_end")
    ):
        cost += 320.0 if not _has_predicate(cue_words) else 140.0

    first_clean = _clean_token(cue_words[0]["text"])
    last_clean = _clean_token(cue_words[-1]["text"])
    if not is_block_end and not _has_predicate(cue_words):
        if first_clean not in PREPOSITIONS and first_clean not in CLAUSE_STARTERS:
            cost += 380.0
    if last_clean in COMPLEMENT_TAKING and not is_block_end:
        cost += 900.0

    if len(lines) == 2:
        if len(lines[0].split()) == 1:
            cost += 1600.0
        if len(lines[1].split()) == 1 and not (
            display_width(lines[1]) >= 12 and re.search(r"\d.*-.*\d", lines[1])
        ):
            cost += 1600.0

    local_boundaries = _local_line_boundaries(cue_words, lines)
    if (
        len(lines) == 2
        and local_boundaries
        and lines[0].rstrip().endswith(CLAUSE_PUNCTUATION)
        and not is_block_end
        and not cue_words[-1]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
    ):
        line1_words = local_boundaries[0]
        prev_last_clean = _clean_token(cue_words[-2]["text"]) if len(cue_words) >= 2 else ""
        if (
            line1_words >= 5
            or (prev_last_clean in ({"to"} | AUXILIARIES) and _looks_like_verb(cue_words[-1]["text"]))
        ):
            # Penalize straddling a clause comma on Line 1 only to cut off mid-predicate on Line 2
            cost += 680.0

    for local_boundary in local_boundaries:
        line_cost, _ = _boundary_features(
            cue_words,
            local_boundary,
            profile,
            {},
            line_wrap=True,
        )
        global_boundary = cue_words[local_boundary]["id"]
        if global_boundary in line_protected:
            line_cost += 6000.0
        cost += max(-280.0, line_cost * 0.45) if line_cost < 0.0 else line_cost

    boundary_cost = 0.0
    boundary_reasons: List[str] = []
    if not is_block_end:
        boundary_cost, boundary_reasons = _boundary_features(words, end, profile, cue_protected)
        cost += boundary_cost

    return cost, lines, {
        "cps": cps,
        "duration": raw_duration,
        "boundary_cost": boundary_cost,
        "boundary_reasons": boundary_reasons,
    }


def _segment_block(
    words: Sequence[Dict[str, Any]],
    block_start: int,
    block_end: int,
    profile: LayoutProfile,
    cue_protected: Dict[int, str],
    line_protected: Dict[int, str],
) -> List[List[Dict[str, Any]]]:
    count = block_end - block_start
    dp = [math.inf] * (count + 1)
    parent = [-1] * (count + 1)
    dp[0] = 0.0

    for local_end in range(1, count + 1):
        global_end = block_start + local_end
        first_local = max(0, local_end - profile.max_words)
        for local_start in range(first_local, local_end):
            if not math.isfinite(dp[local_start]):
                continue
            global_start = block_start + local_start
            cue_cost, _lines, _details = _cue_cost(
                words,
                global_start,
                global_end,
                profile,
                cue_protected,
                line_protected,
                is_block_end=(global_end == block_end),
            )
            if not math.isfinite(cue_cost):
                continue
            total = dp[local_start] + cue_cost
            if total < dp[local_end]:
                dp[local_end] = total
                parent[local_end] = local_start

    if not math.isfinite(dp[count]):
        raise SubtitleOptimizationError(
            f"No strict DP layout for block {block_start}:{block_end}"
        )

    ranges: List[Tuple[int, int]] = []
    cursor = count
    while cursor > 0:
        previous = parent[cursor]
        if previous < 0:
            raise SubtitleOptimizationError(f"Broken DP chain at {block_start + cursor}")
        ranges.append((block_start + previous, block_start + cursor))
        cursor = previous
    ranges.reverse()
    return [list(words[s:e]) for s, e in ranges]


def _segment_block_fallback(
    words: Sequence[Dict[str, Any]],
    block_start: int,
    block_end: int,
    profile: LayoutProfile,
    cue_protected: Dict[int, str],
    line_protected: Dict[int, str],
) -> Tuple[List[List[Dict[str, Any]]], List[int]]:
    """Lossless emergency segmentation when strict DP constraints cannot all be satisfied simultaneously."""
    count = block_end - block_start

    def solve(*, allow_protected_breaks: bool) -> Optional[Tuple[List[Tuple[int, int]], List[int]]]:
        dp = [math.inf] * (count + 1)
        parent = [-1] * (count + 1)
        relaxed_break = [False] * (count + 1)
        dp[0] = 0.0

        for local_end in range(1, count + 1):
            global_end = block_start + local_end
            first_local = max(0, local_end - profile.max_words)
            for local_start in range(first_local, local_end):
                if not math.isfinite(dp[local_start]):
                    continue
                global_start = block_start + local_start
                cue_words = words[global_start:global_end]
                lines = _wrap_words(
                    cue_words,
                    profile,
                    {} if allow_protected_breaks else line_protected,
                )
                if lines is None:
                    if len(cue_words) == 1:
                        lines = [_display_token(cue_words[0])]
                    else:
                        continue

                breaks_protected = global_end in cue_protected and global_end != block_end
                if breaks_protected and not allow_protected_breaks:
                    continue

                duration = max(0.05, cue_words[-1]["end"] - cue_words[0]["start"])
                widest_line = max(display_width(line) for line in lines)
                cost = abs(len(cue_words) - profile.target_words) * 5.0
                cost += abs(duration - profile.target_duration) * 8.0
                if duration > profile.max_duration:
                    cost += (duration - profile.max_duration) * 12000.0
                cost += abs(widest_line - profile.target_width)
                if len(cue_words) == 1 and not _standalone_is_valid(cue_words):
                    cost += 6500.0
                elif len(cue_words) == 2 and not _standalone_is_valid(cue_words):
                    cost += 3200.0
                if global_end != block_end:
                    b_cost, _ = _boundary_features(words, global_end, profile, cue_protected)
                    cost += max(-300.0, b_cost)
                if breaks_protected:
                    cost += 50000.0

                total = dp[local_start] + cost
                if total < dp[local_end]:
                    dp[local_end] = total
                    parent[local_end] = local_start
                    relaxed_break[local_end] = breaks_protected

        if not math.isfinite(dp[count]):
            return None

        ranges: List[Tuple[int, int]] = []
        relaxed: List[int] = []
        cursor = count
        while cursor > 0:
            prev = parent[cursor]
            if prev < 0:
                return None
            g_end = block_start + cursor
            if relaxed_break[cursor]:
                relaxed.append(g_end)
            ranges.append((block_start + prev, g_end))
            cursor = prev
        ranges.reverse()
        relaxed.reverse()
        return ranges, relaxed

    res = solve(allow_protected_breaks=False)
    if res is None:
        res = solve(allow_protected_breaks=True)
    if res is None:
        raise SubtitleOptimizationError(f"Unable to recover subtitle block {block_start}:{block_end}")
    ranges, relaxed = res
    return [list(words[s:e]) for s, e in ranges], relaxed


def _merge_safe_fragment_cues(
    cue_groups: Sequence[Sequence[Dict[str, Any]]],
    profile: LayoutProfile,
    line_protected: Dict[int, str],
) -> List[List[Dict[str, Any]]]:
    """Rejoin dangling short continuations, sub-0.80s micro-cues, or adjacent short 1-line
    fragments within the same sentence when the merged cue fits all display and line-wrap limits."""
    merged: List[List[Dict[str, Any]]] = []
    for incoming in cue_groups:
        current = list(incoming)
        if not merged:
            merged.append(current)
            continue

        previous = merged[-1]
        joined = previous + current
        previous_last = previous[-1]
        next_first = current[0]
        first_clean = _clean_token(next_first["text"])
        last_clean = _clean_token(previous_last["text"])
        duration = max(0.05, joined[-1]["end"] - joined[0]["start"])
        flat_text = _join_tokens([_display_token(word) for word in joined])
        flat_cps = _visible_chars(flat_text) / duration
        continuation_overflow = (
            profile.format_id == "16:9"
            and profile.max_lines == 1
            and display_width(flat_text) <= CONTINUATION_OVERFLOW_MAX_WIDTH
            and flat_cps <= profile.max_cps
            and first_clean in PREPOSITIONS | RELATIVES
            and _has_predicate(previous)
        )
        if continuation_overflow and display_width(flat_text) > profile.max_width:
            joined[0]["semantic_continuation_overflow"] = True
        wrapped_joined = _wrap_words(joined, profile, line_protected)
        if wrapped_joined is None:
            merged.append(current)
            continue

        text = "\n".join(wrapped_joined)
        cps = _visible_chars(text) / duration
        previous_duration = max(0.05, previous[-1]["end"] - previous[0]["start"])
        current_duration = max(0.05, current[-1]["end"] - current[0]["start"])
        inter_gap = max(0.0, float(next_first["start"]) - float(previous_last["end"]))
        dangling_start = first_clean in PREPOSITIONS | RELATIVES | {"and", "or", "but", "và", "hoặc", "nhưng"}
        dangling_end = last_clean in FORBIDDEN_ENDINGS or last_clean in COMPLEMENT_TAKING
        short_fragment = (
            previous_duration < profile.min_duration
            or current_duration < profile.min_duration
            or (len(previous) == 1 and not _standalone_is_valid(previous))
            or (len(current) == 1 and not _standalone_is_valid(current))
        )
        prev_wrapped = _wrap_words(previous, profile, line_protected) or [""]
        curr_wrapped = _wrap_words(current, profile, line_protected) or [""]
        prev_is_if_clause = _clean_token(previous[0]["text"]) in {"if", "unless", "whether"} and _has_predicate(previous)
        adjacent_short_one_liners = (
            profile.max_lines >= 2
            and len(prev_wrapped) == 1
            and len(curr_wrapped) == 1
            and inter_gap < 0.60
            and len(joined) <= min(profile.max_words, 12)
            and duration <= min(profile.max_duration, 4.8)
            and not prev_is_if_clause
            and (
                (len(previous) <= 4 and not _has_predicate(previous))
                or (len(current) <= 5 and not _has_predicate(current))
                or (len(previous) <= 4 and len(current) <= 4)
            )
        )
        max_merge_cps = profile.max_cps if profile.max_lines == 1 else (profile.target_cps + 2.2)
        can_merge = (
            not next_first.get("source_boundary_before")
            and not previous_last.get("hard_sentence_end")
            and not previous_last.get("section_header_end")
            and not next_first.get("in_section_header")
            and len(joined) <= profile.max_words
            and duration <= profile.max_duration
            and cps <= max_merge_cps
        )
        if can_merge and (dangling_start or dangling_end or short_fragment or adjacent_short_one_liners):
            merged[-1] = joined
        else:
            if continuation_overflow and "semantic_continuation_overflow" in joined[0]:
                joined[0].pop("semantic_continuation_overflow", None)
            merged.append(current)
    return merged


def _audio_duration_from_wav(wav_path: Optional[Path]) -> float:
    if wav_path is None or not wav_path.is_file():
        return 0.0
    try:
        import soundfile as sf

        info = sf.info(str(wav_path))
        return float(info.duration or 0.0)
    except Exception:
        try:
            import wave

            with wave.open(str(wav_path), "rb") as wf:
                return wf.getnframes() / float(wf.getframerate())
        except Exception:
            try:
                import av

                with av.open(str(wav_path)) as container:
                    if container.duration is not None and container.duration > 0:
                        return float(container.duration) / 1_000_000.0
            except Exception:
                pass
            return 0.0


def _load_mono_audio(path_obj: Path) -> Tuple[Optional[Any], int]:
    """Decode any audio or video container (.wav, .mp3, .flac, .m4a, .mp4, .mov, .mkv)
    into mono float32 samples + sample rate using soundfile with PyAV fallback."""
    import numpy as np

    try:
        import soundfile as sf

        data, sr = sf.read(str(path_obj), dtype="float32")
        if data.size > 0 and sr > 0:
            mono = np.mean(data, axis=1) if data.ndim > 1 else data
            return np.asarray(mono, dtype=np.float32), int(sr)
    except Exception:
        pass

    try:
        import av

        with av.open(str(path_obj)) as container:
            if not container.streams.audio:
                return None, 0
            resampler = av.AudioResampler(format="fltp", layout="mono", rate=16000)
            chunks = []
            for frame in container.decode(audio=0):
                for out_frame in resampler.resample(frame):
                    chunks.append(out_frame.to_ndarray()[0])
            for out_frame in resampler.resample(None):
                chunks.append(out_frame.to_ndarray()[0])
            if chunks:
                mono = np.concatenate(chunks).astype(np.float32)
                return mono, 16000
    except Exception:
        pass

    return None, 0


def _compute_speech_envelope(
    mono: Any,
    sr: int,
    min_db_threshold: float = -28.0,
) -> Optional[Dict[str, Any]]:
    """Compute 10ms-hop breath-immune speech envelope (peak, RMS, ZCR).

    Strictly enforces a hard >= -30 dBFS floor on normal speech recordings so
    inhalation / breath intakes (-48..-32 dBFS) can never trigger subtitle starts.
    """
    import numpy as np

    total_samples = int(mono.size)
    if total_samples == 0 or sr <= 0:
        return None
    abs_audio = np.abs(mono)
    global_max = float(np.max(abs_audio))
    if global_max < 1e-4:
        return None

    win_size = max(1, int(sr * 0.020))
    hop_size = max(1, int(sr * 0.010))
    if total_samples < win_size:
        return None

    n_frames = 1 + (total_samples - win_size) // hop_size
    if n_frames <= 0:
        return None

    # Vectorized strided framing (zero-copy view)
    stride = mono.strides[0]
    frames = np.lib.stride_tricks.as_strided(
        mono,
        shape=(n_frames, win_size),
        strides=(hop_size * stride, stride),
    )
    frame_peak = np.max(np.abs(frames), axis=1).astype(np.float32)
    frame_rms = np.sqrt(np.mean(frames * frames, axis=1)).astype(np.float32)
    sign_changes = (frames[:, :-1] * frames[:, 1:]) < 0.0
    frame_zcr = np.mean(sign_changes, axis=1).astype(np.float32)

    # Strict breath-immune floor: never lower below -30.0 dBFS on normal loudness audio
    requested_peak = 10.0 ** (float(min_db_threshold) / 20.0)
    hard_breath_floor = 10.0 ** (-30.0 / 20.0)  # 0.03162 (-30.0 dBFS)
    if global_max >= 0.10:
        # Normal TTS / studio / video audio (peak >= -20 dBFS)
        p95_peak = float(np.percentile(frame_peak, 95))
        noise_floor_rms = float(np.percentile(frame_rms, 10))
        peak_thresh = max(
            hard_breath_floor,
            requested_peak,
            min(0.055, p95_peak * 0.14),
            noise_floor_rms * 4.5,
        )
        rms_thresh = max(0.013, noise_floor_rms * 3.5, peak_thresh * 0.34)
    else:
        # Unusually quiet recording (< -20 dBFS full-scale peak)
        peak_thresh = max(0.008, min(requested_peak, global_max * 0.25))
        rms_thresh = max(0.004, peak_thresh * 0.34)

    return {
        "frame_peak": frame_peak,
        "frame_rms": frame_rms,
        "frame_zcr": frame_zcr,
        "hop_sec": hop_size / float(sr),
        "win_sec": win_size / float(sr),
        "n_frames": n_frames,
        "duration_sec": total_samples / float(sr),
        "peak_thresh": float(peak_thresh),
        "rms_thresh": float(rms_thresh),
    }


def _find_breath_immune_onset(
    start_sec: float,
    max_search_sec: float,
    env: Dict[str, Any],
) -> Optional[float]:
    """Find the first true speech onset in [start_sec, max_search_sec], ignoring < -30 dBFS breaths
    while preserving contiguous high-ZCR initial unvoiced consonants (/s/, /f/, /ʃ/, /kʰ/)."""
    import numpy as np

    hop = env["hop_sec"]
    n_frames = env["n_frames"]
    f_peak = env["frame_peak"]
    f_rms = env["frame_rms"]
    f_zcr = env["frame_zcr"]
    peak_th = env["peak_thresh"]
    rms_th = env["rms_thresh"]

    i_start = max(0, min(n_frames - 1, int(start_sec / hop)))
    i_end = max(i_start + 1, min(n_frames, int(max_search_sec / hop) + 1))

    nucleus_idx: Optional[int] = None
    confirm_frames = max(3, int(round(0.080 / hop)))

    for i in range(i_start, i_end):
        if f_peak[i] >= peak_th and f_rms[i] >= rms_th:
            look_end = min(n_frames, i + confirm_frames)
            if look_end > i + 1:
                sub_peaks = f_peak[i:look_end]
                active_ratio = float(np.mean(sub_peaks >= peak_th * 0.80))
                if active_ratio < 0.40 and f_peak[i] < peak_th * 1.60:
                    continue
            nucleus_idx = i
            break

    if nucleus_idx is None:
        return None

    # Backtrack up to 50ms ONLY across unbroken contiguous unvoiced consonant frication (ZCR >= 0.32).
    # Breaths have low ZCR (0.08..0.22) and/or a valley before the vowel, so backtracking stops cleanly.
    onset_idx = nucleus_idx
    max_back = max(0, nucleus_idx - 5)
    fric_peak_min = max(0.014, peak_th * 0.38)
    for j in range(nucleus_idx - 1, max_back - 1, -1):
        if f_peak[j] >= fric_peak_min and f_zcr[j] >= 0.32:
            onset_idx = j
        else:
            break

    return onset_idx * hop


def _find_breath_immune_offset(
    min_search_sec: float,
    end_sec: float,
    env: Dict[str, Any],
) -> Optional[float]:
    """Find the last true speech/coda frame in [min_search_sec, end_sec], trimming trailing
    silence and detached post-word breath exhalations."""
    hop = env["hop_sec"]
    win = env["win_sec"]
    n_frames = env["n_frames"]
    f_peak = env["frame_peak"]
    f_rms = env["frame_rms"]
    f_zcr = env["frame_zcr"]
    peak_th = env["peak_thresh"]
    rms_th = env["rms_thresh"]

    i_min = max(0, min(n_frames - 1, int(min_search_sec / hop)))
    i_max = max(i_min, min(n_frames - 1, int(end_sec / hop)))

    voiced_idx: Optional[int] = None
    for i in range(i_max, i_min - 1, -1):
        if f_peak[i] >= peak_th * 0.78 and f_rms[i] >= rms_th * 0.78:
            voiced_idx = i
            break

    if voiced_idx is None:
        return None

    # Extend forward at most 60ms ONLY across contiguous final unvoiced fricative coda (/s/, /t/, /k/)
    offset_idx = voiced_idx
    max_fwd = min(i_max, voiced_idx + 6)
    coda_peak_min = max(0.018, peak_th * 0.45)
    for j in range(voiced_idx + 1, max_fwd + 1):
        if f_peak[j] >= coda_peak_min and f_zcr[j] >= 0.32:
            offset_idx = j
        else:
            break

    return min(env["duration_sec"], offset_idx * hop + win)


def _reanchor_words_with_waveform(
    words: List[Dict[str, Any]],
    wav_path: Optional[Path],
    script_text: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Re-anchor ASR word start/end timestamps to true breath-immune speech energy (>= -28/-30 dBFS).

    Strictly decoupled from Post-QC `audio_quality.reanchor_asr_word_timestamps` so low-level
    breath intakes (< -30 dBFS) never anchor subtitle timestamps early while Post-QC sensitivity
    remains 100% untouched."""
    if not words or wav_path is None:
        return words
    path_obj = Path(wav_path)
    if not path_obj.is_file():
        return words
    try:
        mono, sr = _load_mono_audio(path_obj)
        if mono is None or sr <= 0:
            return words
        env = _compute_speech_envelope(mono, sr, min_db_threshold=-28.0)
        if env is None:
            return words

        hop = env["hop_sec"]
        n_frames = env["n_frames"]
        f_peak = env["frame_peak"]
        peak_th = env["peak_thresh"]

        n_words = len(words)
        for idx, w in enumerate(words):
            orig_s = float(w.get("start", 0.0))
            orig_e = float(w.get("end", orig_s + 0.05))
            if orig_e <= orig_s + 0.02:
                continue

            prev_e = float(words[idx - 1]["end"]) if idx > 0 else 0.0
            next_s = float(words[idx + 1]["start"]) if idx + 1 < n_words else env["duration_sec"]
            gap_before = orig_s - prev_e
            gap_after = next_s - orig_e

            new_s = orig_s
            new_e = orig_e

            # Advance word start out of silence or < -30 dBFS breath intake
            s_frame = max(0, min(n_frames - 1, int(orig_s / hop)))
            if idx == 0 or gap_before >= 0.08 or f_peak[s_frame] < peak_th:
                max_search_s = min(orig_e - 0.03, orig_s + 0.70)
                if max_search_s > orig_s + 0.015:
                    onset = _find_breath_immune_onset(orig_s, max_search_s, env)
                    if onset is not None and onset > orig_s:
                        new_s = round(max(prev_e, onset), 3)

            # Trim word end back out of trailing silence or detached breath exhalation
            e_frame = max(0, min(n_frames - 1, int(max(0.0, orig_e - hop) / hop)))
            if idx == n_words - 1 or gap_after >= 0.08 or f_peak[e_frame] < peak_th * 0.78:
                min_search_e = max(new_s + 0.04, orig_e - 0.70)
                if orig_e > min_search_e + 0.015:
                    offset = _find_breath_immune_offset(min_search_e, orig_e, env)
                    if offset is not None and offset < orig_e:
                        new_e = round(max(new_s + 0.03, offset), 3)

            new_s = round(max(prev_e, new_s), 3)
            new_e = round(max(new_s + 0.02, new_e), 3)
            w["start"] = new_s
            w["end"] = new_e

        return words
    except Exception as err:
        logger.warning(f"Waveform word re-anchoring skipped: {err}")
        return words


def _assign_display_times(
    cue_words: Sequence[Sequence[Dict[str, Any]]],
    profile: LayoutProfile,
    audio_duration: float,
    offset_seconds: float = 0.0,
    wav_path: Optional[Path] = None,
) -> List[Tuple[float, float]]:
    """Assign natural display timestamps synchronized to spoken audio (Audio-Factory v2):
    - leadIn = 35-40ms before first word (re-anchored to actual speech onset when wav_path is provided)
    - tail = 80ms after last word, extended to min_reading_duration using max_cps up to next word - minGap
    - Never push next cue's start past the next cue's first spoken word onset
    """
    if not cue_words:
        return []
    starts: List[float] = []
    for idx, cue in enumerate(cue_words):
        spoken_duration = max(0.0, cue[-1]["end"] - cue[0]["start"])
        available_lead = max(0.0, profile.max_duration - spoken_duration)
        start = max(0.0, cue[0]["start"] - min(0.04, available_lead))
        if idx > 0:
            start = max(start, cue_words[idx - 1][-1]["end"])
        starts.append(start)

    # Align starts to actual breath-immune speech onset on the waveform when ASR pre-roll falls in silence/breath
    if wav_path is not None and Path(wav_path).is_file():
        temp_cues = [
            {
                "start": s,
                "end": max(s + 0.25, cue[-1]["end"]),
                "word_start": cue[0]["start"],
                "first_word_end": cue[0]["end"],
            }
            for s, cue in zip(starts, cue_words)
        ]
        align_cues_to_audio_onset(temp_cues, wav_path, min_db_threshold=-28.0, align_ends=False)
        starts = [float(tc["start"]) for tc in temp_cues]

    ends: List[float] = []
    for idx, cue in enumerate(cue_words):
        voice_end = cue[-1]["end"]
        visible_chars = len(_join_tokens([_display_token(word) for word in cue]))
        desired_duration = min(
            profile.max_duration,
            max(profile.min_duration, visible_chars / profile.max_cps),
        )
        desired_end = min(
            starts[idx] + profile.max_duration,
            max(voice_end + 0.06, starts[idx] + desired_duration),
        )
        if idx < len(cue_words) - 1:
            next_voice_start = max(cue_words[idx + 1][0]["start"], starts[idx + 1])
            voice_gap = next_voice_start - voice_end
            if voice_gap >= 0.18:
                # Real pause before next cue: do not hang subtitle far over dead air or next breath
                desired_end = min(desired_end, voice_end + 0.16)
            display_gap = 0.04 if voice_gap >= 0.10 else 0.005
            latest_end = next_voice_start - display_gap
            end = max(voice_end, min(desired_end, latest_end))
        else:
            end = min(desired_end, voice_end + 0.20)
            if audio_duration > 0.0:
                end = min(audio_duration, end)
        ends.append(end)

    times: List[Tuple[float, float]] = []
    previous_end = 0.0
    for idx, (start, end) in enumerate(zip(starts, ends)):
        start = max(previous_end, start)
        end = max(end, cue_words[idx][-1]["end"], start + 0.05)
        if idx < len(starts) - 1:
            end = min(end, starts[idx + 1])
            end = max(end, start + 0.05)
        unshifted_end = end
        start = max(0.0, start + offset_seconds)
        end = max(start + 0.05, end + offset_seconds)
        if audio_duration > 0.0:
            start = min(start, audio_duration)
            end = min(max(start + 0.01, end), audio_duration)
        start = round(start, 3)
        end = round(max(start + 0.001, end), 3)
        times.append((start, end))
        previous_end = unshifted_end

    # Smooth micro-boundaries when a fast cue (> max_cps) or sub-min_duration cue can borrow from silence
    # or from a neighbor's silent tail without delaying the next cue past its spoken word onset.
    for idx in range(len(times)):
        s, e = times[idx]
        vis_chars = len(_join_tokens([_display_token(w) for w in cue_words[idx]]))
        needed_dur = max(profile.min_duration, vis_chars / (profile.max_cps - 0.1))
        deficit = needed_dur - (e - s)
        if deficit <= 0:
            continue
        # 1. Never pull cue start earlier than 40ms before its actual spoken word onset
        # (prevents dragging subtitle starts backward into pre-speech silence or breath intakes).
        spoken_start = round(max(0.0, cue_words[idx][0]["start"] + offset_seconds), 3)
        earliest_voice_s = max(0.0, round(spoken_start - 0.04, 3))
        min_allowed_s = max((times[idx - 1][1] + 0.005) if idx > 0 else 0.0, earliest_voice_s)
        avail_before = max(0.0, min(0.04, s - min_allowed_s))
        if avail_before > 0:
            take = min(deficit, avail_before)
            s = round(s - take, 3)
            times[idx] = (s, e)
            deficit = needed_dur - (e - s)
        if deficit > 0 and idx > 0 and s > earliest_voice_s:
            ps, pe = times[idx - 1]
            prev_voice_end = cue_words[idx - 1][-1]["end"] + offset_seconds
            prev_chars = len(_join_tokens([_display_token(w) for w in cue_words[idx - 1]]))
            prev_min_dur = max(profile.min_duration, prev_chars / (profile.max_cps - 0.5))
            prev_tail_slack = max(0.0, pe - max(prev_voice_end, ps + prev_min_dur))
            avail_prev = min(0.04, prev_tail_slack, max(0.0, s - earliest_voice_s))
            if avail_prev > 0 and abs(s - pe) <= 0.06:
                take_prev = min(deficit, avail_prev)
                pe = round(pe - take_prev, 3)
                s = round(max(pe + 0.005, earliest_voice_s, s - take_prev), 3)
                times[idx - 1] = (ps, pe)
                times[idx] = (s, e)
                deficit = needed_dur - (e - s)
        # 2. Borrow from the silent gap before the next cue, or reclaim only pre-roll slack before next spoken word
        if deficit > 0 and idx + 1 < len(times):
            ns, ne = times[idx + 1]
            next_spoken_start = round(max(0.0, cue_words[idx + 1][0]["start"] + offset_seconds), 3)
            next_chars = len(_join_tokens([_display_token(w) for w in cue_words[idx + 1]]))
            next_min_dur = max(profile.min_duration, next_chars / (profile.max_cps - 0.5))
            preroll_slack = max(0.0, next_spoken_start - ns)
            avail_after = max(0.0, min(0.06, preroll_slack, (ne - ns) - next_min_dur))
            gap_to_next = max(0.0, ns - e)
            if gap_to_next + avail_after > 0:
                take_gap = min(deficit, max(0.0, gap_to_next - 0.005))
                e = round(e + take_gap, 3)
                deficit -= take_gap
                if deficit > 0 and avail_after > 0 and abs(ns - e) <= 0.01:
                    take_next = min(deficit, avail_after)
                    e = round(e + take_next, 3)
                    ns = round(max(e, ns + take_next), 3)
                    times[idx + 1] = (ns, ne)
                times[idx] = (s, e)

    # Seamless micro-gap bridging: bridge only < 80ms gaps in genuinely continuous speech.
    # Never glue cues across real pauses or into the next cue's pre-speech breath intake.
    for idx in range(len(times) - 1):
        s, e = times[idx]
        ns, _ne = times[idx + 1]
        gap = round(ns - e, 3)
        voice_gap = round(cue_words[idx + 1][0]["start"] - cue_words[idx][-1]["end"], 3)
        if voice_gap < 0.12 and 0.0 < gap < 0.08 and (ns - s) <= profile.max_duration:
            times[idx] = (s, ns)

    return times


def align_cues_to_audio_onset(
    cues: List[Dict[str, Any]],
    wav_path: Optional[Path],
    min_db_threshold: float = -28.0,
    align_ends: bool = False,
) -> None:
    """Align cue start (and optionally end) timestamps with actual breath-immune speech
    energy (>= -28/-30 dBFS) on any audio/video container, eliminating Whisper silence
    pre-roll and < -30 dBFS breath-intake false triggers."""
    if not wav_path or not cues:
        return
    path_obj = Path(wav_path)
    if not path_obj.is_file():
        return

    try:
        mono, sr = _load_mono_audio(path_obj)
        if mono is None or sr <= 0:
            return
        env = _compute_speech_envelope(mono, sr, min_db_threshold=min_db_threshold)
        if env is None:
            return

        hop = env["hop_sec"]
        n_frames = env["n_frames"]
        f_peak = env["frame_peak"]
        peak_th = env["peak_thresh"]

        for idx, cue in enumerate(cues):
            start_sec = float(cue.get("start", cue.get("startSec", 0.0)))
            end_sec = float(cue.get("end", cue.get("endSec", start_sec + 0.25)))
            if start_sec < 0.0 or start_sec >= env["duration_sec"]:
                continue

            s_frame = max(0, min(n_frames - 1, int(start_sec / hop)))
            if f_peak[s_frame] < peak_th:
                first_word_end = float(cue.get("first_word_end", end_sec))
                max_search_sec = min(
                    end_sec - 0.12,
                    start_sec + 0.85,
                    max(start_sec + 0.06, first_word_end - 0.03),
                )
                if max_search_sec > start_sec + 0.015:
                    onset_sec = _find_breath_immune_onset(start_sec, max_search_sec, env)
                    if onset_sec is not None:
                        prev_end = float(cues[idx - 1].get("end", cues[idx - 1].get("endSec", 0.0))) if idx > 0 else 0.0
                        refined_start = round(max(prev_end, start_sec, onset_sec - 0.025), 3)
                        if refined_start < end_sec - 0.12:
                            cue["start"] = refined_start
                            cue["startSec"] = refined_start
                            start_sec = refined_start

            if align_ends:
                e_frame = max(0, min(n_frames - 1, int(max(0.0, end_sec - hop) / hop)))
                if f_peak[e_frame] < peak_th * 0.78:
                    min_search_sec = max(start_sec + 0.12, end_sec - 0.85)
                    if end_sec > min_search_sec + 0.015:
                        offset_sec = _find_breath_immune_offset(min_search_sec, end_sec, env)
                        if offset_sec is not None:
                            next_start = (
                                float(cues[idx + 1].get("start", cues[idx + 1].get("startSec", env["duration_sec"])))
                                if idx + 1 < len(cues)
                                else env["duration_sec"]
                            )
                            refined_end = round(min(end_sec, next_start, offset_sec + 0.06), 3)
                            if refined_end > start_sec + 0.12:
                                cue["end"] = refined_end
                                cue["endSec"] = refined_end
    except Exception as e:
        logger.warning(f"Failed to align cues to audio onset: {e}")


def validate_final_cues(
    cues: Sequence[Dict[str, Any]],
    source_words: Sequence[Dict[str, Any]],
    profile: LayoutProfile,
    protected: Dict[int, str],
    audio_duration: float,
    chunk_count: int = 0,
    suspected_hallucinations: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Validate final subtitle cues against hard invariants (Section 3.9)."""
    fatal: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    checks: Dict[str, Any] = {}

    flattened_words = [word for cue in cues for word in cue.get("words", [])]
    source_ids = [word["id"] for word in source_words]
    output_ids = [word["id"] for word in flattened_words]
    content_ok = source_ids == output_ids
    if not content_ok:
        fatal.append({"code": "CONTENT_INVARIANT", "reason": "Word content/order changed during subtitle optimization"})
    checks["content_invariant"] = {
        "pass": content_ok,
        "source_words": len(source_words),
        "output_words": len(flattened_words),
    }

    # Check 2: Anti-chunk-copying invariant
    chunk_copy_ok = True
    if chunk_count >= 10 or (audio_duration >= 120.0 and len(source_words) >= 250):
        min_expected = max(int(chunk_count * 2.5), 25) if chunk_count >= 10 else 25
        if len(cues) < min_expected:
            chunk_copy_ok = False
            fatal.append({
                "code": "CHUNK_COPY_DETECTED",
                "reason": f"Subtitle cue count ({len(cues)}) is too close to chunk count ({chunk_count})",
            })
    checks["anti_chunk_copy"] = {"pass": chunk_copy_ok, "cue_count": len(cues), "chunk_count": chunk_count}

    overlap_violations = []
    layout_violations = []
    forbidden_violations = []
    cps_violations = []
    short_duration_violations = []
    protected_split_violations = []

    for idx, cue in enumerate(cues):
        text = str(cue.get("text", ""))
        lines = text.splitlines() or [text]
        start = float(cue.get("start", cue.get("startSec", 0.0)))
        end = float(cue.get("end", cue.get("endSec", 0.0)))
        duration = max(0.001, end - start)
        cps = _visible_chars(text) / duration
        words = cue.get("words", [])
        cue_number = idx + 1

        semantic_one_line_ok = (
            len(lines) == 1
            and profile.format_id == "16:9"
            and profile.max_lines == 1
            and display_width(lines[0]) <= SEMANTIC_OVERFLOW_MAX_WIDTH
            and (
                bool(words and words[0].get("semantic_continuation_overflow"))
                or (
                    bool(words)
                    and _clean_token(words[0]["text"]) in DETERMINERS
                    and words[-1]["text"].rstrip().endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
                    and any(_looks_like_verb(w["text"]) for w in words)
                )
            )
        )
        if (len(lines) > profile.max_lines or any(display_width(line) > profile.max_width for line in lines)) and not semantic_one_line_ok:
            if len(words) > 1:
                item = {"cue_index": cue_number, "code": "LAYOUT", "text": text}
                layout_violations.append(item)
                warnings.append(item)

        if cps > profile.max_cps + 0.05:
            item = {"cue_index": cue_number, "cps": round(cps, 2), "code": "HIGH_CPS", "text": text}
            cps_violations.append(item)
            warnings.append(item)

        if duration < profile.min_duration - 0.02:
            item = {"cue_index": cue_number, "duration": round(duration, 3), "code": "SHORT_DURATION", "text": text}
            short_duration_violations.append(item)
            warnings.append(item)

        if words and idx < len(cues) - 1:
            last_raw = words[-1]["text"].rstrip()
            last_clean = _clean_token(last_raw)
            has_punct = last_raw.endswith(TERMINAL_PUNCTUATION + CLAUSE_PUNCTUATION)
            if last_clean in FORBIDDEN_ENDINGS and not has_punct:
                item = {"cue_index": cue_number, "code": "FORBIDDEN_ENDING", "word": last_clean, "text": text}
                forbidden_violations.append(item)
                warnings.append(item)
            boundary_id = int(words[-1]["id"]) + 1
            if boundary_id in protected:
                item = {
                    "cue_index": cue_number,
                    "code": "PROTECTED_SPAN_SPLIT",
                    "reason": protected[boundary_id],
                    "text": text,
                }
                protected_split_violations.append(item)
                warnings.append(item)

        if idx > 0:
            prev_end = float(cues[idx - 1].get("end", cues[idx - 1].get("endSec", 0.0)))
            if start < prev_end - 1e-6:
                item = {"cue_index": cue_number, "code": "OVERLAP"}
                overlap_violations.append(item)
                fatal.append(item)
        if end <= start:
            item = {"cue_index": cue_number, "code": "NON_POSITIVE_DURATION"}
            overlap_violations.append(item)
            fatal.append(item)
        if audio_duration > 0.0 and end > audio_duration + 0.05:
            item = {"cue_index": cue_number, "code": "PAST_AUDIO_END"}
            overlap_violations.append(item)
            fatal.append(item)

    checks["layout"] = {"pass": not layout_violations, "violations": layout_violations}
    checks["timing"] = {"pass": not overlap_violations, "violations": overlap_violations}
    checks["forbidden_endings"] = {"pass": not forbidden_violations, "violations": forbidden_violations}
    checks["max_cps"] = {"pass": not cps_violations, "violations": cps_violations}
    checks["min_duration"] = {"pass": not short_duration_violations, "violations": short_duration_violations}
    checks["protected_spans"] = {"pass": not protected_split_violations, "violations": protected_split_violations}
    checks["asr_hallucinations"] = {
        "records": list(suspected_hallucinations or []),
    }

    return {
        "engine": "voxlab_youtube_cinematic_dp",
        "total_cues": len(cues),
        "profile": {
            "format_id": profile.format_id,
            "max_lines": profile.max_lines,
            "max_width": profile.max_width,
            "max_cps": profile.max_cps,
        },
        "checks": checks,
        "fatal_errors": fatal,
        "quality_warnings": warnings,
        "export_allowed": len(fatal) == 0,
    }


def format_srt_timestamp(seconds: float) -> str:
    safe_sec = max(0.0, float(seconds or 0.0))
    total_ms = int(round(safe_sec * 1000))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def export_cues_to_srt(cues: Sequence[Dict[str, Any]]) -> str:
    blocks: List[str] = []
    for idx, cue in enumerate(cues, start=1):
        start = format_srt_timestamp(float(cue.get("start", cue.get("startSec", 0.0))))
        end = format_srt_timestamp(float(cue.get("end", cue.get("endSec", 0.0))))
        text = str(cue.get("text", "")).strip()
        if not text:
            continue
        blocks.append(f"{idx}\n{start} --> {end}\n{text}")
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def optimize_subtitles_v2(
    segments: Sequence[Any],
    video_format: str = "16:9",
    max_lines: int = 2,
    wav_path: Optional[Path] = None,
    script_text: Optional[str] = None,
    language: str = "en",
    chunk_count: int = 0,
    subtitle_sync_offset_ms: float = 0.0,
    debug_validation_report: Optional[Dict[str, Any]] = None,
    audio_duration_sec: Optional[float] = None,
    models_dir: Optional[str] = None,
    skip_reanchor: bool = False,
) -> List[Dict[str, Any]]:
    profile = get_profile(video_format, max_lines)
    words = build_word_sequence(segments)
    if not words:
        return []

    suspected_hallucinations: List[Dict[str, Any]] = []
    words = filter_asr_hallucinations(
        words,
        wav_path=Path(wav_path) if wav_path is not None else None,
        suspected_out=suspected_hallucinations,
    )
    if not words:
        return []

    sanitize_blind_asr_punctuation(words)
    normalize_blind_asr_context(words)

    if script_text and script_text.strip():
        words = recover_orthography_from_script(words, script_text, language=language)

    if wav_path is not None:
        if skip_reanchor:
            pass
        else:
            ctc_anchored = False
            try:
                from . import ctc_aligner

                if ctc_aligner.CtcAlignerManager.is_available(models_dir):
                    words, ctc_anchored = ctc_aligner.reanchor_subtitle_words(
                        words,
                        Path(wav_path),
                        language=language,
                        models_dir=models_dir,
                    )
            except Exception as err:
                logger.warning(f"CTC subtitle word re-anchoring skipped: {err}")
            if not ctc_anchored:
                words = _reanchor_words_with_waveform(words, Path(wav_path), script_text=script_text)

    detect_section_header_boundaries(words)
    cue_protected, line_protected = build_protected_boundary_map(words)
    hard_boundaries = mark_hard_boundaries(words, profile, cue_protected=cue_protected)
    all_cue_words: List[List[Dict[str, Any]]] = []
    block_start = 0
    relaxed_protected_boundaries = set()

    for block_end in hard_boundaries:
        try:
            block_cues = _segment_block(
                words,
                block_start,
                block_end,
                profile,
                cue_protected,
                line_protected,
            )
        except SubtitleOptimizationError:
            block_cues, relaxed = _segment_block_fallback(
                words,
                block_start,
                block_end,
                profile,
                cue_protected,
                line_protected,
            )
            relaxed_protected_boundaries.update(relaxed)
        all_cue_words.extend(block_cues)
        block_start = block_end

    all_cue_words = _merge_safe_fragment_cues(all_cue_words, profile, line_protected)

    effective_cue_protected = {
        b: r
        for b, r in cue_protected.items()
        if b not in relaxed_protected_boundaries and b not in hard_boundaries
    }

    audio_duration = (
        float(audio_duration_sec)
        if audio_duration_sec is not None and float(audio_duration_sec) > 0.0
        else _audio_duration_from_wav(Path(wav_path) if wav_path is not None else None)
    )
    display_times = _assign_display_times(
        all_cue_words,
        profile,
        audio_duration,
        float(subtitle_sync_offset_ms) / 1000.0,
        wav_path=Path(wav_path) if wav_path is not None else None,
    )

    cues: List[Dict[str, Any]] = []
    for index, (cue_words, (start, end)) in enumerate(zip(all_cue_words, display_times), start=1):
        lines = _wrap_words(cue_words, profile, line_protected)
        if lines is None:
            lines = _wrap_words(cue_words, profile, {})
        if lines is None:
            rendered = _join_tokens([_display_token(word) for word in cue_words])
            lines = [rendered]
        cues.append({
            "index": index,
            "start": start,
            "end": end,
            "startSec": start,
            "endSec": end,
            "text": "\n".join(lines),
            "words": [dict(word) for word in cue_words],
        })

    report = validate_final_cues(
        cues,
        words,
        profile,
        effective_cue_protected,
        audio_duration,
        chunk_count=chunk_count,
        suspected_hallucinations=suspected_hallucinations,
    )
    if debug_validation_report is not None:
        debug_validation_report.clear()
        debug_validation_report.update(report)

    if report["fatal_errors"]:
        raise SubtitleOptimizationError(
            f"Subtitle validation failed: {report['fatal_errors'][:3]}"
        )
    return cues


# Cache for Master WAV ASR segments so switching aspectRatio / maxLines re-runs only DP
_MASTER_ASR_CACHE: Dict[str, Dict[str, Any]] = {}


def _compute_audio_hash(audio_path: str) -> str:
    try:
        st = os.stat(audio_path)
        h = hashlib.sha256()
        h.update(f"{st.st_size}_{int(st.st_mtime)}".encode("utf-8"))
        with open(audio_path, "rb") as f:
            h.update(f.read(65536))
        return h.hexdigest()[:24]
    except Exception:
        return os.path.abspath(audio_path)


def _prepare_slowed_audio_if_needed(audio_path: str, speech_speed: float) -> Tuple[str, Optional[str]]:
    """When speech_speed < 1.0 (e.g. 0.9x or 0.8x), creates a temporary pitch-preserving slowed WAV
    so faster-whisper can recognize fast speech more accurately. Returns (transcribe_path, temp_path_to_cleanup)."""
    if speech_speed >= 0.999 or speech_speed <= 0.4:
        return audio_path, None
    try:
        import tempfile
        import numpy as np
        import soundfile as sf
        from .audio_ops import apply_clarity_time_stretch

        mono = None
        sr = 16000
        try:
            data, sr = sf.read(audio_path, dtype="float32", always_2d=True)
            mono = data.mean(axis=1)
        except Exception:
            import av

            with av.open(audio_path) as container:
                resampler = av.audio.resampler.AudioResampler(format="fltp", layout="mono", rate=16000)
                chunks = []
                for frame in container.decode(audio=0):
                    for out_frame in resampler.resample(frame):
                        chunks.append(out_frame.to_ndarray()[0])
                for out_frame in resampler.resample(None):
                    chunks.append(out_frame.to_ndarray()[0])
                if chunks:
                    mono = np.concatenate(chunks).astype(np.float32)
                    sr = 16000

        if mono is None or mono.size == 0:
            return audio_path, None

        stretched = apply_clarity_time_stretch(mono, sr, rate=speech_speed)
        fd, tmp_wav = tempfile.mkstemp(prefix="voxlab_asr_slow_", suffix=".wav")
        os.close(fd)
        sf.write(tmp_wav, stretched, sr, subtype="PCM_16", format="WAV")
        return tmp_wav, tmp_wav
    except Exception as e:
        logger.warning(f"Could not time-stretch audio for speech_speed={speech_speed}: {e}")
        return audio_path, None


def align_cues_rpc(params: Dict[str, Any]) -> Dict[str, Any]:
    """Lightweight RPC entry point (`subtitle.align_cues`) for waveform-aligning TTS/SRT cues."""
    raw_cues = params.get("cues") or []
    audio_path = params.get("audioPath")
    min_db = float(params.get("minDbThreshold") if params.get("minDbThreshold") is not None else -28.0)
    align_ends = bool(params.get("alignEnds", True))
    aligned = [
        {
            "index": int(c.get("index", idx + 1)),
            "start": float(c.get("startSec", c.get("start", 0.0))),
            "end": float(c.get("endSec", c.get("end", 0.0))),
            "startSec": float(c.get("startSec", c.get("start", 0.0))),
            "endSec": float(c.get("endSec", c.get("end", 0.0))),
            "text": str(c.get("text", "")),
        }
        for idx, c in enumerate(raw_cues)
    ]
    if audio_path and aligned:
        align_cues_to_audio_onset(
            aligned,
            Path(audio_path),
            min_db_threshold=min_db,
            align_ends=align_ends,
        )
    srt_content = export_cues_to_srt(aligned)
    return {
        "srt": srt_content,
        "cues": [
            {
                "index": c["index"],
                "startSec": c["startSec"],
                "endSec": c["endSec"],
                "text": c["text"],
            }
            for c in aligned
        ],
        "totalCues": len(aligned),
    }


def generate_srt_from_master_audio(
    audio_path: str,
    script_text: Optional[str] = None,
    language: str = "auto",
    aspect_ratio: str = "16:9",
    max_lines: int = 2,
    models_dir: Optional[str] = None,
    model_id: Optional[str] = None,
    chunk_count: int = 0,
    speech_speed: float = 1.0,
    ctx: Any = None,
) -> Dict[str, Any]:
    """Full end-to-end ASR + YouTube Cinematic Subtitle pipeline for Master Audio."""
    from .asr_engine import (
        AsrLifecycleManager,
        canonicalize_whisper_model_id,
        transcribe_with_optional_batching,
    )
    from .audio_quality import resolve_script_language

    if not audio_path or not os.path.isfile(audio_path):
        raise SubtitleOptimizationError(f"Master audio file not found: {audio_path}")

    safe_speed = float(speech_speed) if speech_speed and 0.4 <= float(speech_speed) <= 2.0 else 1.0
    resolved_lang = resolve_script_language(script_text or "", language)
    whisper_lang = None if not resolved_lang or resolved_lang == "auto" else resolved_lang
    canonical_model = canonicalize_whisper_model_id(model_id)
    wav_hash = _compute_audio_hash(audio_path)

    # Pure-CTC Script-to-Master Alignment (0% Whisper) when script_text + MMS-FA are available
    used_ctc_script_path = False
    if script_text and script_text.strip():
        try:
            from . import ctc_aligner

            if ctc_aligner.CtcAlignerManager.is_available(models_dir):
                if ctx:
                    ctx.progress(15.0, "aligning_master_script_ctc")
                ctc_out = ctc_aligner.align_script_to_audio_segments(
                    audio_path,
                    script_text,
                    language=whisper_lang or "en",
                    models_dir=models_dir,
                )
                if ctc_out is not None:
                    segments, duration_sec = ctc_out
                    detected_lang = whisper_lang or "en"
                    used_model_id = ctc_aligner.MMS_FA_MODEL_ID
                    used_ctc_script_path = True
        except Exception as ctc_sub_err:
            logger.warning(f"CTC script alignment fallback to Whisper: {ctc_sub_err}")

    if not used_ctc_script_path:
        cache_key = f"{wav_hash}_{canonical_model}_{whisper_lang or 'auto'}_{safe_speed:.2f}"
        cached = _MASTER_ASR_CACHE.get(cache_key)
        if cached is not None:
            segments = cached["segments"]
            detected_lang = cached["language"]
            duration_sec = cached["durationSec"]
            used_model_id = cached["modelId"]
        else:
            mgr = AsrLifecycleManager.get_instance()
            model = mgr.get_or_load(model_dir_or_id=model_id, models_dir=models_dir, ctx=ctx)
            used_model_id = mgr.current_model_id or canonical_model
            if ctx:
                ctx.progress(15.0, f"transcribing_master_{used_model_id}")

            transcribe_path, temp_slow_wav = _prepare_slowed_audio_if_needed(audio_path, safe_speed)
            scale_factor = safe_speed if temp_slow_wav is not None else 1.0

            try:
                segments_iter, info = transcribe_with_optional_batching(
                    model,
                    transcribe_path,
                    device=mgr.current_device,
                    language=whisper_lang,
                    word_timestamps=True,
                    beam_size=5,
                    vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 350, "speech_pad_ms": 150},
                    condition_on_previous_text=False,
                )
                raw_info_dur = float(info.duration or 0.0) * scale_factor
                probed_dur = _audio_duration_from_wav(Path(audio_path))
                duration_sec = probed_dur if probed_dur > 0.0 else raw_info_dur
                detected_lang = info.language or (whisper_lang or "en")
                segments = []
                for seg in segments_iter:
                    if ctx:
                        ctx.check_cancelled()
                    words_list = [
                        {
                            "startSec": round(float(w.start) * scale_factor, 3),
                            "endSec": round(float(w.end) * scale_factor, 3),
                            "word": w.word,
                            "probability": round(float(w.probability), 4),
                        }
                        for w in (seg.words or [])
                    ]
                    seg_start = round(float(seg.start) * scale_factor, 3)
                    seg_end = round(float(seg.end) * scale_factor, 3)
                    segments.append({
                        "id": len(segments) + 1,
                        "startSec": seg_start,
                        "endSec": seg_end,
                        "text": seg.text.strip(),
                        "words": words_list,
                    })
                    if ctx and duration_sec > 0:
                        ctx.progress(min(80.0, 15.0 + (seg_end / duration_sec) * 65.0), "transcribing_master")
            finally:
                if temp_slow_wav and os.path.isfile(temp_slow_wav):
                    try:
                        os.remove(temp_slow_wav)
                    except Exception:
                        pass

            _MASTER_ASR_CACHE[cache_key] = {
                "segments": segments,
                "language": detected_lang,
                "durationSec": duration_sec,
                "modelId": used_model_id,
            }

    if ctx:
        ctx.progress(85.0, "optimizing_youtube_subtitles")

    validation_report: Dict[str, Any] = {}
    cues = optimize_subtitles_v2(
        segments=segments,
        video_format=aspect_ratio,
        max_lines=max_lines,
        wav_path=Path(audio_path),
        script_text=script_text,
        language=detected_lang,
        chunk_count=chunk_count,
        debug_validation_report=validation_report,
        audio_duration_sec=duration_sec,
        models_dir=models_dir,
        skip_reanchor=used_ctc_script_path,
    )
    srt_content = export_cues_to_srt(cues)

    if ctx:
        ctx.progress(100.0, "subtitle_ready")

    return {
        "srt": srt_content,
        "cues": [
            {
                "index": c["index"],
                "startSec": c["startSec"],
                "endSec": c["endSec"],
                "text": c["text"],
            }
            for c in cues
        ],
        "totalCues": len(cues),
        "durationSec": round(duration_sec, 3),
        "language": detected_lang,
        "asrModelId": used_model_id,
        "validationReport": validation_report,
    }
