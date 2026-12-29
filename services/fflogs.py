import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from astrbot.api import logger

from . import directory, raids
from .http import config_text, create_http_client
from .raids import FIGHTS
from .raids import SAVAGE_DIFFICULTY_ID as SAVAGE_DIFFICULTY_ID
from .storage import JsonStore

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
    def __init__(self, config: Mapping[str, Any], data_dir: Path | None = None):
        self.config = config
        self.token: str | None = None
        self.token_expiry = 0.0
        self._auth_lock = asyncio.Lock()
        self._directory_lock = asyncio.Lock()
        self._directory_at = 0.0
        self._snapshot = JsonStore(data_dir / "fflogs-directory.json") if data_dir else None
        self._restored = False
        self._saved_at = 0.0
        self._entries = [directory.fallback(f) for f in FIGHTS]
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

    async def _restore_directory(self):
        if not self._snapshot:
            return
        try:
            cached = await asyncio.to_thread(self._snapshot.read, {})
            stamp = cached["saved_at"]
            now = time.time()
            if cached.get("schema") != 1 or type(stamp) not in (int, float):
                return
            if not 0 < stamp <= now + 300:
                return
            age = max(0.0, now - stamp)
            self._entries = directory.build(cached["expansions"])
            self._saved_at = stamp
            if age < 21600:
                self._directory_ok = True
                self._directory_at = time.monotonic() + 21600 - age
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            return

    async def _load_directory(self):
        async with self._directory_lock:
            if not self._restored:
                await self._restore_directory()
                self._restored = True
            if time.monotonic() < self._directory_at:
                return
            try:
                payload = await asyncio.wait_for(self._post(directory.QUERY, {}), timeout=12)
                if payload.get("errors"):
                    raise FFLogsAPIError("FFLogs directory unavailable")
                expansions = payload["data"]["worldData"]["expansions"]
                entries = directory.build(expansions)
            except FFLogsConfigurationError:
                # Config changes should be effective immediately, with no retry cooldown.
                self._directory_ok = False
                raise
            except Exception as exc:
                self._directory_ok = False
                self._directory_at = time.monotonic() + 120
                logger.warning("FFLogs 目录不可用：%s", type(exc).__name__)
                return
            self._entries = entries
            self._directory_ok = True
            self._saved_at = time.time()
            self._directory_at = time.monotonic() + 21600
            if self._snapshot:
                try:
                    await asyncio.to_thread(
                        self._snapshot.write,
                        {"schema": 1, "saved_at": self._saved_at, "expansions": expansions},
                    )
                except OSError:
                    logger.warning("无法写入 FFLogs 目录缓存，本次使用内存数据。")

    def _directory_notice(self):
        if self._directory_ok:
            return ""
        if self._saved_at:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(self._saved_at))
            return f"\n⚠️ FFLogs 目录暂不可用，使用 {stamp} 的缓存。"
        return "\n⚠️ FFLogs 目录暂不可用，仅显示内置副本。请检查 API 凭据或稍后重试。"

    async def list_duties(self, argument: str = "") -> str:
        try:
            await self._load_directory()
        except FFLogsConfigurationError:
            pass  # The browser can still show the cached or built-in catalogue.
        return directory.render(self._entries, argument) + self._directory_notice()

    async def _fetch_character(self, character_name, server_name, fights):
        variables = {"name": character_name, "server": server_name, "region": "CN"}
        zones = zone_rankings(fights)
        combined = {}
        has_batch = False
        partial = False
        for offset in range(0, len(zones), 24):
            query = self._build_query(zones[offset : offset + 24])
            try:
                payload = await self._post(query, variables)
            except (httpx.HTTPError, asyncio.TimeoutError, OSError, FFLogsAPIError):
                if not has_batch:
                    raise
                # Keep earlier batches and stop on transport errors or rate limits.
                return combined, True
            data = (payload.get("data") or {}).get("characterData") or {}
            if "character" not in data or (payload.get("errors") and not data["character"]):
                if not has_batch:
                    raise FFLogsAPIError("FFLogs 未返回可用战绩")
                partial = True
                continue
            if not isinstance(data["character"], dict):
                return (combined, True) if has_batch else (None, False)
            has_batch = True
            combined.update(data["character"])
            partial = partial or bool(payload.get("errors"))
        return combined, partial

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
        for group in dict.fromkeys([*raids.GROUPS, *(f.group for f in selected)]):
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
        if duty.strip() and not key:
            return "❌ 未识别副本，请用 /ff14 副本 查看目录。"
        if directory.browse_only(key):
            return (
                f"该筛选仅用于浏览。请用 /ff14 副本 {key} 选择战斗，"
                "再按副本名或分区ID/BossID 查询战绩。"
            )
        fights = raids.select_fights(FIGHTS, duty)
        use_directory = not fights or not key or key in raids.ALL_7 or raids.group_for(key) in (
            raids.ULTIMATE, *raids.SIDE
        )
        if use_directory:
            await self._load_directory()
            if not key or key in raids.ALL_7 or raids.group_for(key) in raids.SIDE:
                # Keep the legacy high-end scope independent of the full browsing catalogue.
                side = [e.fight for e in self._entries if e.fight.group in raids.SIDE]
                fights = raids.select_fights(FIGHTS + side, duty)
            else:
                fights = [e.fight for e in directory.select(self._entries, duty)]
        if not fights:
            if raids.group_for(key) in raids.SIDE and self._directory_ok:
                return "⚠️ FFLogs 暂未提供可确认的该副本排行。"
            return "❌ 未识别副本，请用 /ff14 副本 查看目录。" + self._directory_notice()
        character, partial = await self._fetch_character(character_name, server_name, fights)
        if not isinstance(character, dict):
            return f"❌ 未找到角色：{character_name} @ {server_name}"
        text = self.format_results(
            character_name, server_name, self.extract_results(character, fights), fights
        )
        if partial:
            text += "\n⚠️ 部分副本接口失败，结果可能不完整。"
        if use_directory:
            text += self._directory_notice()
        return text
