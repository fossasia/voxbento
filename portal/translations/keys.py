from __future__ import annotations

from portal.config import settings
from portal.crypto import decrypt_val
from portal.models import Event
from portal.translations.constants import TranslationProviderEnum


def get_translation_api_key(event: Event, provider: str) -> str | None:
    """Return the decrypted translation API key for ``provider`` on ``event``.

    Returns ``None`` when no key is stored for the provider. This is the single
    source of truth shared by the translation and TTS workers. The self-hosted server's
    key is set by the operator for the whole server, so it never comes from the event.
    """
    if provider == TranslationProviderEnum.SELF_HOSTED.value:
        return settings.self_hosted_llm_api_key or None
    if provider == TranslationProviderEnum.LIBRETRANSLATE.value:
        # LibreTranslate's key is optional (self-hosted instances often leave it off).
        return settings.libretranslate_api_key or None
    key_map = {
        TranslationProviderEnum.OPENAI.value: event.encrypted_translation_openai_api_key,
        TranslationProviderEnum.OPENROUTER.value: event.encrypted_openrouter_api_key,
        TranslationProviderEnum.GEMINI.value: event.encrypted_gemini_api_key,
        TranslationProviderEnum.ANTHROPIC.value: event.encrypted_anthropic_api_key,
        TranslationProviderEnum.GROQ.value: event.encrypted_groq_api_key,
        TranslationProviderEnum.AZURE.value: event.encrypted_azure_translator_api_key,
    }
    encrypted = key_map.get(provider)
    return decrypt_val(encrypted) if encrypted else None


def get_azure_translator_region(event: Event) -> str | None:
    """Return the decrypted Azure Translator region for ``event``.

    Returns ``None`` when no region is stored.
    """
    encrypted = event.encrypted_azure_translator_region
    return decrypt_val(encrypted) if encrypted else None
