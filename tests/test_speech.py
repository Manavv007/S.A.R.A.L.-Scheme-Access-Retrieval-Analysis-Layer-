"""Unit tests for Phase 1 STT prompting, filtering, and confidence scoring."""

from types import SimpleNamespace

from backend.app.services import providers, speech
from backend.app.services.conversation import ConversationEngine


def test_build_stt_prompt_includes_slot_terms():
    state_prompt = speech._build_stt_prompt("state")
    assert "Gujarat" in state_prompt
    assert "Maharashtra" in state_prompt

    caste_prompt = speech._build_stt_prompt("caste")
    assert "OBC" in caste_prompt
    assert "EWS" in caste_prompt

    default_prompt = speech._build_stt_prompt(None)
    assert "PM-KISAN" in default_prompt


def test_transcribe_detailed_rejects_tiny_audio(monkeypatch):
    called = False

    def fail_client():
        nonlocal called
        called = True
        raise AssertionError("Groq should not be called for tiny clips")

    monkeypatch.setattr(providers, "get_groq_client", fail_client)
    res = speech.transcribe_detailed(b"short", filename="a.webm", language="English")
    assert res["text"] == ""
    assert res["low_confidence"] is True
    assert called is False


def test_extract_result_drops_silence_hallucinations():
    fake = SimpleNamespace(
        text="Thank you.",
        language="en",
        duration=1.2,
        segments=[
            {
                "text": " Thank you.",
                "no_speech_prob": 0.65,
                "avg_logprob": -0.95,
                "compression_ratio": 1.0,
            }
        ],
    )
    res = speech._extract_result(fake)
    assert res["text"] == ""
    assert res["low_confidence"] is True


def test_extract_result_keeps_confident_speech_and_flags_noisy_speech():
    good = SimpleNamespace(
        text="I am from Gujarat",
        language="en",
        duration=1.8,
        segments=[
            {
                "text": " I am from Gujarat",
                "no_speech_prob": 0.05,
                "avg_logprob": -0.2,
                "compression_ratio": 1.1,
            }
        ],
    )
    res_good = speech._extract_result(good)
    assert res_good["text"] == "I am from Gujarat"
    assert res_good["low_confidence"] is False
    assert res_good["confidence"] > 0.7

    noisy = SimpleNamespace(
        text="25",
        language="en",
        duration=1.0,
        segments=[
            {
                "text": "25",
                "no_speech_prob": 0.2,
                "avg_logprob": -1.1,
                "compression_ratio": 1.0,
            }
        ],
    )
    res_noisy = speech._extract_result(noisy)
    assert res_noisy["text"] == "25"
    assert res_noisy["low_confidence"] is True


def test_transcribe_detailed_passes_prompt_and_temperature(monkeypatch):
    captured = {}

    class _FakeTranscriptions:
        def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                text="Gujarat",
                language="en",
                duration=1.1,
                segments=[
                    {
                        "text": "Gujarat",
                        "no_speech_prob": 0.02,
                        "avg_logprob": -0.15,
                        "compression_ratio": 1.0,
                    }
                ],
            )

    fake_client = SimpleNamespace(audio=SimpleNamespace(transcriptions=_FakeTranscriptions()))
    monkeypatch.setattr(providers, "get_groq_client", lambda: fake_client)

    payload = b"x" * 2000
    text = speech.transcribe(payload, filename="ans.webm", language="English", expected_field="state")
    assert text == "Gujarat"
    assert captured["temperature"] == 0.0
    assert captured["response_format"] == "verbose_json"
    assert captured["language"] == "en"
    assert "Gujarat" in captured["prompt"]


def test_conversation_returns_next_field():
    class _FakeLLM:
        def generate_raw(self, _prompt: str) -> str:
            return '{"profile_updates": {"age": 24}, "reply": "What is your occupation?"}'

    eng = object.__new__(ConversationEngine)
    eng.llm = _FakeLLM()
    out = eng.converse(
        user_message="I am 24",
        profile={},
        history=[],
        phase="collect",
        language="English",
    )
    assert out["next_field"] == "occupation"


def test_clean_for_tts_strips_markdown_symbols_and_emojis():
    sample = (
        "Hello! 🌼 Here are **two schemes**:\n"
        "| Scheme | Limit |\n"
        "|---|---|\n"
        "| **PM-KISAN** | Income < ₹1 lakh & age ≤ 30 |\n"
        "• Apply online [here](https://example.com) 🌟"
    )
    cleaned = speech.clean_for_tts(sample)
    for forbidden in ("🌼", "🌟", "**", "|", "---", "<", "₹", "≤", "&", "https://", "•"):
        assert forbidden not in cleaned
    assert "less than rupees 1 lakh and age up to 30" in cleaned
    assert "PM-KISAN" in cleaned


def test_clean_for_tts_preserves_indic_scripts():
    hindi = "नमस्ते! **पीएम किसान** योजना के लिए ₹6,000 मिलते हैं। 🌟"
    cleaned = speech.clean_for_tts(hindi)
    assert "नमस्ते!" in cleaned
    assert "पीएम किसान" in cleaned
    assert "🌟" not in cleaned
    assert "**" not in cleaned
