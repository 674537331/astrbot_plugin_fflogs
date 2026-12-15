import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from astrbot.api import logger

from . import raids
from .http import config_text, create_http_client
from .raids import FIGHTS
from .raids import SAVAGE_DIFFICULTY_ID as SAVAGE_DIFFICULTY_ID

FFLOGS_TOKEN_URL = "https://cn.fflogs.com/oauth/token"
FFLOGS_API_URL = "https://cn.fflogs.com/api/v2/client"


JOB_MAP = {
    "Paladin": "骑士",
    "Warrior": "战士",
    "DarkKnight": "暗骑",
    "Gunbreaker": "绝枪",
    "WhiteMage": "白魔",
    "Scholar": "学者",
    "Astrologian": "占星",
    "Sage": "贤者",
    "Monk": "武僧",
    "Dragoon": "龙骑",
    "Ninja": "忍者",
    "Samurai": "武士",
    "Reaper": "钐镰",
    "Viper": "蛇镰",
    "Bard": "诗人",
    "Machinist": "机工",
    "Dancer": "舞者",
    "BlackMage": "黑魔",
    "Summoner": "召唤",
    "RedMage": "赤魔",
    "Pictomancer": "画家",
}


def zone_rankings(fights):
    return tuple(dict.fromkeys((f.key, f.zone, f.difficulty) for f in fights))


FFLOGS_ZONE_RANKINGS = zone_rankings(FIGHTS)


class FFLogsConfigurationError(ValueError):
    """FFLogs credentials are missing from plugin configuration."""


class FFLogsAPIError(RuntimeError):
    """FFLogs returned an invalid or unsuccessful response."""


@dataclass(frozen=True)
class RankingResult:
    percent: float | None
    job: str


class FFLogsService:
    def __init__(self, config: Mapping[str, Any]):
        self.config = config
        self.token: str | None = None
        self.token_expiry = 0.0
        self._auth_lock = asyncio.Lock()
        self._directory_lock = asyncio.Lock()
        self._directory_at = 0.0
        self._extras = []
        self._directory_ok = False

    @staticmethod
    def build_zone_rankings_query(zones=FFLOGS_ZONE_RANKINGS) -> str:
        lines = []
        for alias, zone_id, difficulty_id in zones:
            args = f"zoneID: {zone_id}"
            if difficulty_id is not None:
                args += f", difficulty: {difficulty_id}"
            lines.append(f"                  {alias}: zoneRankings({args})")
        return "\n".join(lines)

    @staticmethod
    def get_difficulty_id(*payloads: object) -> int | None:
        for payload in payloads:
            if not isinstance(payload, dict):
                continue
            difficulty = payload.get("difficulty")
            if isinstance(difficulty, dict):
                difficulty = difficulty.get("id") or difficulty.get("value")
            for value in (
                difficulty,
                payload.get("difficultyID"),
                payload.get("difficultyId"),
            ):
                if value is None:
                    continue
                try:
                    return int(value)
                except (TypeError, ValueError):
                    continue
        return None

    async def _get_token(self) -> None:
        client_id = config_text(self.config, "client_id")
        client_secret = config_text(self.config, "client_secret")
        if not client_id or not client_secret:
            raise FFLogsConfigurationError(
                "请先在插件设置中填写 FFLogs Client ID 和 Client Secret。",
            )

        async with create_http_client(self.config, timeout=10.0) as client:
            response = await client.post(
                FFLOGS_TOKEN_URL,
                data={"grant_type": "client_credentials"},
                auth=(client_id, client_secret),
            )
            response.raise_for_status()
            data = response.json()

        token = data.get("access_token")
        if not isinstance(token, str) or not token:
            raise FFLogsAPIError("FFLogs token response did not contain a token")

        try:
            expires_in = float(data.get("expires_in", 86400))
        except (TypeError, ValueError):
            expires_in = 86400.0
        self.token = token
        self.token_expiry = time.time() + max(expires_in - 60, 0)

    def _build_query(self, zones=FFLOGS_ZONE_RANKINGS) -> str:
        rankings = self.build_zone_rankings_query(zones)
        return f"""
        query ($name: String, $server: String, $region: String) {{
          characterData {{
            character(name: $name, serverSlug: $server, serverRegion: $region) {{
{rankings}
            }}
          }}
        }}
        """

    async def _post(self, query, variables):
        for attempt in range(2):
            async with self._auth_lock:
                if not self.token or time.time() >= self.token_expiry:
                    await self._get_token()
                token = self.token
            async with create_http_client(self.config, timeout=20.0) as client:
                response = await client.post(
                    FFLOGS_API_URL,
                    headers={"Authorization": f"Bearer {token}"},
                    json={"query": query, "variables": variables},
                )
            if response.status_code == 401 and not attempt:
                async with self._auth_lock:
                    if self.token == token:
                        self.token = None
                continue
            response.raise_for_status()
            return response.json()
        raise FFLogsAPIError("FFLogs authentication failed")

    async def _load_directory(self):
        async with self._directory_lock:
            if time.monotonic() < self._directory_at:
                return
            try:
                payload = await asyncio.wait_for(
                    self._post(
                        "{worldData{expansions{id zones{id name encounters{id name}}}}}", {}
                    ),
                    timeout=12,
                )
                expansions = payload["data"]["worldData"]["expansions"]
                if payload.get("errors") or not any(
                    z.get("id") == 62 for e in expansions for z in e.get("zones") or []
                ):
                    raise FFLogsAPIError("FFLogs directory unavailable")
                self._extras = raids.optional_fights(expansions)
                self._directory_ok = True
                self._directory_at = time.monotonic() + 21600
            except FFLogsConfigurationError:
                raise
            except Exception as exc:
                self._directory_ok = False
                self._directory_at = time.monotonic() + 120
                logger.warning("FFLogs 扩展目录不可用：%s", type(exc).__name__)

    async def _fetch_character(self, character_name, server_name, fights):
        variables = {"name": character_name, "server": server_name, "region": "CN"}
        payload = await self._post(self._build_query(zone_rankings(fights)), variables)
        data = (payload.get("data") or {}).get("characterData") or {}
        if "character" not in data or (payload.get("errors") and not data["character"]):
            raise FFLogsAPIError("FFLogs 未返回可用战绩")
        return data["character"], bool(payload.get("errors"))

    @classmethod
    def extract_results(
        cls,
        character_data: Mapping[str, Any],
        fights=None,
    ) -> dict[str, RankingResult]:
        results: dict[str, RankingResult] = {}
        lookup = {(f.key, f.encounter): f for f in (FIGHTS if fights is None else fights)}
        for alias, zone in character_data.items():
            if not isinstance(zone, dict):
                continue
            rankings = zone.get("rankings")
            if not isinstance(rankings, list):
                continue

            for ranking in rankings:
                if not isinstance(ranking, dict):
                    continue
                encounter = ranking.get("encounter")
                if not isinstance(encounter, dict):
                    continue
                fight = lookup.get((alias, encounter.get("id")))
                if not fight or (
                    fight.difficulty and cls.get_difficulty_id(ranking, zone) != fight.difficulty
                ):
                    continue
                name = fight.name
                kills = ranking.get("totalKills")
                if kills == 0:
                    continue
                if ranking.get("rankPercent") is None:
                    if type(kills) is not int or kills < 1:
                        continue
                    percent = None
                else:
                    try:
                        percent = float(ranking["rankPercent"])
                    except (TypeError, ValueError):
                        continue
                    if not 0 <= percent <= 100:
                        continue
                spec_name = str(ranking.get("spec") or "")
                result = RankingResult(percent, JOB_MAP.get(spec_name, spec_name))
                current = results.get(name)
                if current is None or (
                    percent is not None and (current.percent is None or percent > current.percent)
                ):
                    results[name] = result
        return results

    @staticmethod
    def _ranking_lines(
        results: Mapping[str, RankingResult],
        display_order: list[str],
    ) -> list[str]:
        lines = []
        for name in display_order:
            result = results.get(name)
            if result is not None:
                score = "已通关，暂无分位" if result.percent is None else f"{result.percent:>4.1f}"
                lines.append(
                    f"  {name.ljust(8)}: {score}" + (f" ({result.job})" if result.job else ""),
                )
        if not lines and len(display_order) == 1:
            return [f"  {display_order[0]} · 暂无记录"]
        return lines or ["  暂无记录"]

    @classmethod
    def format_results(cls, character_name, server_name, results, fights=None):
        selected = FIGHTS if fights is None else fights
        message = [f"📊 FFLogs 战绩 · {character_name} @ {server_name}"]
        for group in raids.GROUPS:
            names = list(dict.fromkeys(f.name for f in selected if f.group == group))
            if names:
                message.append(f"\n【{group}】")
                message.extend(cls._ranking_lines(results, names))
        return "\n".join(message)

    async def query(self, character_name: str, server_name: str, duty: str = "") -> str:
        character_name = character_name.strip()
        server_name = server_name.strip()
        if not character_name or not server_name:
            return "❌ 角色名和服务器名不能为空。"
        key = raids.normalize(duty)
        fights = raids.select_fights(FIGHTS, duty)
        directory = not fights or not key or key in raids.ALL_7
        if directory:
            await self._load_directory()
            fights = raids.select_fights(FIGHTS + self._extras, duty)
        if not fights:
            if raids.group_for(key) in raids.SIDE:
                return (
                    "⚠️ FFLogs 暂未提供可确认的该副本排行。"
                    if self._directory_ok
                    else "⚠️ FFLogs 副本目录暂不可用，请重试。"
                )
            return (
                "❌ 未识别副本。可填写 M1S、M12S、绝伊甸、极恩欧、幻神龙、灭云、血塔、魔塔或 7.x。"
            )
        character, partial = await self._fetch_character(character_name, server_name, fights)
        if not isinstance(character, dict):
            return f"❌ 未找到角色：{character_name} @ {server_name}"
        text = self.format_results(
            character_name, server_name, self.extract_results(character, fights), fights
        )
        if partial:
            text += "\n⚠️ 部分副本接口失败，结果可能不完整。"
        if directory and not self._directory_ok:
            text += "\n⚠️ 扩展目录不可用，异闻、深读和深想排行可能不完整。"
        return text
