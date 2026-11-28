from __future__ import annotations

from enum import Enum
from typing import Dict, Set


class ProviderEnum(str, Enum):
    # STT Providers
    LOCAL = "local"
    OPENAI = "openai"
    DEEPGRAM = "deepgram"
    NVIDIA = "nvidia"
    ELEVENLABS = "elevenlabs"
    NONE = "none"
    ATLASCLOUD = "atlascloud"
    SARVAM = "sarvam"


ALLOWED_MODELS: Dict[ProviderEnum, Set[str]] = {
    ProviderEnum.LOCAL: {"tiny", "base", "small", "medium", "large-v2", "large-v3"},
    ProviderEnum.OPENAI: {"whisper-1", "gpt-live-transcribe"},
    ProviderEnum.DEEPGRAM: {"nova-3", "nova-2"},
    ProviderEnum.NVIDIA: {"parakeet-rnnt", "parakeet-ctc"},
    ProviderEnum.ELEVENLABS: {"scribe_v2_realtime"},
    ProviderEnum.NONE: {"none"},
    ProviderEnum.ATLASCLOUD: {"bytedance/seed-asr-2.0"},
    ProviderEnum.SARVAM: {"saaras:v3"},
}

# OpenAI shut these realtime models down on May 7, 2026. They are no longer offered, and a booth or
# room that still has one saved streams with OpenAI's recommended realtime transcription model.
RETIRED_OPENAI_REALTIME_MODELS: Dict[str, str] = {
    "gpt-4o-realtime-preview": "gpt-live-transcribe",
    "gpt-4o-mini-realtime-preview": "gpt-live-transcribe",
}
