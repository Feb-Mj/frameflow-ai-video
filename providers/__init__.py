"""Provider registry. Credentials are resolved lazily from keychain/env refs."""
from .base import Provider, ProviderError
from .cloud_media import CloudMediaProvider
from .macos_say import MacSayProvider
from .openai_compat import OpenAICompatProvider

PROVIDERS = {
    "openai_compat": OpenAICompatProvider,
    "cloud_media": CloudMediaProvider,
    "macos_say": MacSayProvider,
}


def build(name, config):
    if name not in PROVIDERS:
        raise ProviderError(f"未知供应商适配器：{name}")
    return PROVIDERS[name](config)
