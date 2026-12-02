import pytest

from leadsure import providers

KEYS = ["GOOGLE_API_KEY", "OPENAI_API_KEY", "DEEPGRAM_API_KEY", "SARVAM_API_KEY", "CARTESIA_API_KEY",
        "GEMINI_MODEL", "GEMINI_BACKUP_MODEL", "ANALYSIS_MODEL"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)


def test_free_stack_uses_gemini_first(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    b = providers.llm_backends()
    assert b[0]["base_url"] == providers.GEMINI_BASE_URL and b[0]["api_key"] == "g"
    assert len(b) == 2  # flash-lite with flash as backup


def test_openai_added_as_backup_when_present(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    monkeypatch.setenv("OPENAI_API_KEY", "o")
    assert providers.llm_backends()[-1]["model"].startswith("gpt")


def test_missing_keys_give_clear_errors():
    with pytest.raises(RuntimeError, match="GOOGLE_API_KEY"):
        providers.llm_backends()


def test_analysis_model_override(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    monkeypatch.setenv("ANALYSIS_MODEL", "gemini-3.5-flash")
    assert providers.analysis_backend()["model"] == "gemini-3.5-flash"


def test_builders_with_free_keys(monkeypatch):
    for k in ("GOOGLE_API_KEY", "DEEPGRAM_API_KEY", "SARVAM_API_KEY"):
        monkeypatch.setenv(k, "x")
    assert type(providers.build_llm()).__name__ == "FallbackAdapter"
    assert type(providers.build_stt("Clinic")).__name__ == "FallbackAdapter"
    assert type(providers.build_tts()).__name__ == "FallbackAdapter"
