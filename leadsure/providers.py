"""Pick speech, brain and voice providers from whichever API keys are set.

Free setup (no card needed):
  LLM  -> Google Gemini free tier  (GOOGLE_API_KEY from aistudio.google.com)
  STT  -> Deepgram free credit      (DEEPGRAM_API_KEY)
  TTS  -> Sarvam free credit        (SARVAM_API_KEY), Deepgram Aura as backup
Paid keys (OPENAI_API_KEY, CARTESIA_API_KEY) are used automatically if present.
Each stage gets a backup when a second provider is available.
"""

from __future__ import annotations

import os

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"


def llm_backends() -> list[dict]:
    """OpenAI-compatible endpoints in priority order: {model, base_url?, api_key?}."""
    out = []
    if os.getenv("GOOGLE_API_KEY"):
        key = os.environ["GOOGLE_API_KEY"]
        out.append({"model": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"), "base_url": GEMINI_BASE_URL, "api_key": key})
        backup = os.getenv("GEMINI_BACKUP_MODEL", "gemini-3.5-flash")
        if backup:
            out.append({"model": backup, "base_url": GEMINI_BASE_URL, "api_key": key})
    if os.getenv("OPENAI_API_KEY"):
        out.append({"model": os.getenv("LLM_PRIMARY", "gpt-4.1-mini")})
    if not out:
        raise RuntimeError("Set GOOGLE_API_KEY (free) or OPENAI_API_KEY in .env")
    return out


def analysis_backend() -> dict:
    """The first LLM backend, with the model used for post-call analysis."""
    b = dict(llm_backends()[0])
    if os.getenv("ANALYSIS_MODEL"):
        b["model"] = os.environ["ANALYSIS_MODEL"]
    return b


def build_llm():
    from livekit.agents import llm
    from livekit.plugins import openai

    models = [openai.LLM(temperature=0.4, **b) for b in llm_backends()]
    return models[0] if len(models) == 1 else llm.FallbackAdapter(models, attempt_timeout=4.0)


def build_stt(business_name: str):
    from livekit.agents import stt
    from livekit.plugins import deepgram, sarvam

    models = []
    if os.getenv("DEEPGRAM_API_KEY"):
        models.append(deepgram.STT(model="nova-3", language="multi", keyterm=[business_name]))
    if os.getenv("SARVAM_API_KEY"):
        models.append(sarvam.STT(language=os.getenv("SARVAM_STT_LANG", "en-IN")))
    if not models:
        raise RuntimeError("Set DEEPGRAM_API_KEY or SARVAM_API_KEY in .env")
    return models[0] if len(models) == 1 else stt.FallbackAdapter(models)


def build_tts():
    from livekit.agents import tts
    from livekit.plugins import cartesia, deepgram, sarvam

    models = []
    if os.getenv("CARTESIA_API_KEY"):
        models.append(cartesia.TTS(model="sonic-3", language=os.getenv("TTS_LANG", "hi"),
                                   voice=os.getenv("CARTESIA_VOICE_ID"), word_timestamps=False))
    if os.getenv("SARVAM_API_KEY"):
        kwargs = {"target_language_code": os.getenv("SARVAM_TTS_LANG", "en-IN")}
        if os.getenv("SARVAM_SPEAKER"):
            kwargs["speaker"] = os.environ["SARVAM_SPEAKER"]
        models.append(sarvam.TTS(**kwargs))
    if os.getenv("DEEPGRAM_API_KEY"):
        models.append(deepgram.TTS(model=os.getenv("DEEPGRAM_VOICE", "aura-2-andromeda-en")))
    if not models:
        raise RuntimeError("Set SARVAM_API_KEY, DEEPGRAM_API_KEY or CARTESIA_API_KEY in .env")
    return models[0] if len(models) == 1 else tts.FallbackAdapter(models)
