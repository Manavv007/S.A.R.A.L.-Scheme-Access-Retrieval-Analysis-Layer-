"""
Voice services for the live conversation feature.

* Speech-to-text via Groq's hosted Whisper (default ``whisper-large-v3``,
  configurable via ``SARAL_STT_MODEL``) with domain/slot prompting,
  ``temperature=0``, and ``verbose_json`` segment filtering to drop
  silence hallucinations.
* Text-to-speech via Microsoft Edge's neural voices through the free
  ``edge-tts`` library (no API key; needs outbound network).

Both accept the backend language *name* ("Hindi", "Gujarati", …) to stay
consistent with ``UserProfile.language``.
"""

import math
import os
import re

from backend.app.core.logging_config import get_logger

logger = get_logger("speech")

# Backend language name → ISO 639-1 code (used for Whisper hint + voice pick).
LANG_NAME_TO_CODE = {
    "English": "en",
    "Hindi": "hi",
    "Gujarati": "gu",
    "Telugu": "te",
    "Marathi": "mr",
    "Tamil": "ta",
}

# ISO code → Edge TTS neural voice (all India locales).
EDGE_VOICES = {
    "en": "en-IN-NeerjaNeural",
    "hi": "hi-IN-SwaraNeural",
    "gu": "gu-IN-DhwaniNeural",
    "te": "te-IN-ShrutiNeural",
    "mr": "mr-IN-AarohiNeural",
    "ta": "ta-IN-PallaviNeural",
}

STT_MODEL = os.getenv("SARAL_STT_MODEL", "whisper-large-v3")
MIN_AUDIO_BYTES = 1000

_BASE_STT_PROMPT = (
    "Indian government welfare schemes: PM-KISAN, Ayushman Bharat, PM Awas Yojana, "
    "Mudra Yojana, Sukanya Samriddhi, Post Matric Scholarship."
)

_SLOT_STT_PROMPTS = {
    "age": "Citizen age in years, numbers like 18, 21, 25, 34, 45, 60.",
    "occupation": (
        "Occupations: Farmer, Student, Business, Salaried, Self-Employed, "
        "Unemployed, Retired, Agriculture, Shopkeeper."
    ),
    "state": (
        "Indian states: Andhra Pradesh, Assam, Bihar, Chhattisgarh, Delhi, Goa, "
        "Gujarat, Haryana, Himachal Pradesh, Jharkhand, Karnataka, Kerala, "
        "Madhya Pradesh, Maharashtra, Odisha, Punjab, Rajasthan, Tamil Nadu, "
        "Telangana, Uttar Pradesh, Uttarakhand, West Bengal."
    ),
    "income": (
        "Annual household income in Indian rupees: thousand, lakh, lakhs, crore, "
        "50000, 1 lakh, 2.5 lakh, 5 lakh, 8 lakh."
    ),
    "caste": "Social category: General, Open, OBC, SC, ST, EWS.",
    "qa": "Scheme eligibility, required documents, Aadhaar, income certificate, apply online.",
}

# Classic Whisper hallucination phrases emitted on silence or room noise.
_HALLUCINATION_PHRASES = {
    "thank you",
    "thank you very much",
    "thanks for watching",
    "thank you for watching",
    "bye",
    "bye bye",
    "you",
    "subtitles by",
    "amara.org",
    "subscribe",
    "please subscribe",
}


def _code(language: str | None) -> str | None:
    """Map a backend language name to its ISO code, or None if unknown."""
    if not language:
        return None
    return LANG_NAME_TO_CODE.get(language.strip())


def _build_stt_prompt(expected_field: str | None) -> str:
    """Build a concise domain + slot vocabulary prompt without filler phrases."""
    slot_hint = _SLOT_STT_PROMPTS.get((expected_field or "").strip().lower(), "")
    if slot_hint:
        return f"{_BASE_STT_PROMPT} {slot_hint}"
    return (
        f"{_BASE_STT_PROMPT} "
        f"{_SLOT_STT_PROMPTS['occupation']} {_SLOT_STT_PROMPTS['caste']}"
    )


def _seg_val(seg: object, key: str, default):
    if isinstance(seg, dict):
        return seg.get(key, default)
    return getattr(seg, key, default)


def _is_hallucination(text: str, no_speech_prob: float, avg_logprob: float) -> bool:
    norm = re.sub(r"[^\w\s]", "", text.lower()).strip()
    if not norm:
        return True
    if norm in _HALLUCINATION_PHRASES and (no_speech_prob > 0.35 or avg_logprob < -0.65):
        return True
    return False


def _extract_result(result: object) -> dict:
    """Filter Whisper verbose_json segments and compute confidence."""
    if isinstance(result, str):
        text = result.strip()
        return {
            "text": text,
            "confidence": 1.0 if text else 0.0,
            "low_confidence": not bool(text),
            "language": None,
            "duration": None,
        }

    raw_text = str(getattr(result, "text", "") or "").strip()
    segments = getattr(result, "segments", None)
    if segments is None and isinstance(result, dict):
        raw_text = str(result.get("text", "") or "").strip()
        segments = result.get("segments")

    detected_lang = getattr(result, "language", None)
    duration = getattr(result, "duration", None)

    if not segments:
        norm = re.sub(r"[^\w\s]", "", raw_text.lower()).strip()
        if norm in _HALLUCINATION_PHRASES:
            raw_text = ""
        return {
            "text": raw_text,
            "confidence": 0.8 if raw_text else 0.0,
            "low_confidence": not bool(raw_text),
            "language": detected_lang,
            "duration": duration,
        }

    kept_texts: list[str] = []
    logprobs: list[float] = []
    no_speech_probs: list[float] = []

    for seg in segments:
        seg_text = str(_seg_val(seg, "text", "") or "").strip()
        no_speech = float(_seg_val(seg, "no_speech_prob", 0.0) or 0.0)
        avg_lp = float(_seg_val(seg, "avg_logprob", -0.3) or -0.3)
        comp_ratio = float(_seg_val(seg, "compression_ratio", 1.0) or 1.0)

        if no_speech > 0.75 or comp_ratio > 2.4:
            continue
        if _is_hallucination(seg_text, no_speech, avg_lp):
            continue

        kept_texts.append(seg_text)
        logprobs.append(avg_lp)
        no_speech_probs.append(no_speech)

    clean_text = " ".join(kept_texts).strip()
    if not clean_text:
        return {
            "text": "",
            "confidence": 0.0,
            "low_confidence": True,
            "language": detected_lang,
            "duration": duration,
        }

    mean_lp = sum(logprobs) / len(logprobs)
    max_no_speech = max(no_speech_probs)
    # Map logprob (~[-1.5, 0]) and no_speech_prob to a [0, 1] confidence score.
    prob_score = max(0.0, min(1.0, math.exp(mean_lp)))
    confidence = round(prob_score * (1.0 - max_no_speech * 0.5), 3)
    low_confidence = mean_lp < -0.85 or max_no_speech > 0.6

    return {
        "text": clean_text,
        "confidence": confidence,
        "low_confidence": low_confidence,
        "language": detected_lang,
        "duration": duration,
    }


def transcribe_detailed(
    audio_bytes: bytes,
    filename: str = "audio.webm",
    language: str | None = None,
    expected_field: str | None = None,
) -> dict:
    """Transcribe recorded audio via Groq Whisper with hallucination filtering.

    Returns ``{"text", "confidence", "low_confidence", "language", "duration"}``.
    """
    if not audio_bytes or len(audio_bytes) < MIN_AUDIO_BYTES:
        return {
            "text": "",
            "confidence": 0.0,
            "low_confidence": True,
            "language": None,
            "duration": 0.0,
        }

    from backend.app.services.providers import get_groq_client

    client = get_groq_client()
    kwargs: dict = {
        "file": (filename, audio_bytes),
        "model": STT_MODEL,
        "response_format": "verbose_json",
        "temperature": 0.0,
        "prompt": _build_stt_prompt(expected_field),
    }
    code = _code(language)
    if code:
        kwargs["language"] = code

    result = client.audio.transcriptions.create(**kwargs)
    parsed = _extract_result(result)
    logger.info(
        f"stt model={STT_MODEL} lang={code or 'auto'} field={expected_field or '-'} "
        f"chars={len(parsed['text'])} conf={parsed['confidence']} low={parsed['low_confidence']}"
    )
    return parsed


def transcribe(
    audio_bytes: bytes,
    filename: str = "audio.webm",
    language: str | None = None,
    expected_field: str | None = None,
) -> str:
    """Transcribe recorded audio to plain text via Groq Whisper."""
    return transcribe_detailed(
        audio_bytes,
        filename=filename,
        language=language,
        expected_field=expected_field,
    )["text"]


_EMOJI_RE = re.compile(
    r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+"
)
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:\-\|]+\|[\s:\-\|]*$", re.MULTILINE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://\S+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def clean_for_tts(text: str) -> str:
    """Strip markdown, HTML, URLs, emojis, and raw symbols before TTS playback."""
    if not text:
        return ""

    s = _HTML_TAG_RE.sub(" ", text)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _URL_RE.sub("", s)
    s = _TABLE_SEP_RE.sub(" ", s)
    s = _EMOJI_RE.sub(" ", s)

    # Convert common mathematical/currency symbols into natural spoken words.
    for sym, word in (
        ("₹", "rupees "),
        ("≤", "up to "),
        ("≥", "at least "),
        ("<", "less than "),
        (">", "more than "),
        ("&", " and "),
        ("%", " percent"),
    ):
        s = s.replace(sym, word)

    # Strip markdown formatting characters and table pipes.
    s = s.replace("|", ", ")
    s = re.sub(r"[*_`~#•▪●]+", " ", s)
    s = re.sub(r"(?m)^\s*[-+]\s+", "", s)
    # Collapse excess newlines into natural sentence pauses, then normalize spaces.
    s = re.sub(r"\s*\n+\s*", ". ", s)
    s = re.sub(r"\s*,\s*,\s*", ", ", s)
    s = re.sub(r"\.\s*\.+", ".", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip(" ,")


async def synthesize(text: str, language: str | None = None) -> bytes:
    """Synthesize ``text`` to MP3 audio bytes via Edge TTS neural voices."""
    import edge_tts

    spoken_text = clean_for_tts(text) or text.strip()
    code = _code(language) or "en"
    voice = EDGE_VOICES.get(code, EDGE_VOICES["en"])

    communicate = edge_tts.Communicate(spoken_text, voice)
    buffer = bytearray()
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio" and chunk.get("data"):
            buffer.extend(chunk["data"])
    return bytes(buffer)
