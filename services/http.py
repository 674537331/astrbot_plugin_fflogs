from collections.abc import Mapping
from typing import Any

import httpx

USER_AGENT = (
    "astrbot_plugin_fflogs/2.2.0 "
    "(FF14 Assistant; +https://github.com/674537331/astrbot_plugin_fflogs)"
)


def config_text(config: Mapping[str, Any], key: str) -> str:
    value = config.get(key, "")
    return value.strip() if isinstance(value, str) else ""


def create_http_client(
    _config: Mapping[str, Any],
    timeout: float,
) -> httpx.AsyncClient:
    kwargs: dict[str, Any] = {
        "follow_redirects": True,
        "headers": {"User-Agent": USER_AGENT},
        "timeout": httpx.Timeout(timeout),
        "trust_env": False,
    }
    return httpx.AsyncClient(**kwargs)
