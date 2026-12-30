import asyncio
import math
import time
from collections.abc import Mapping
from difflib import get_close_matches
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx
from astrbot.api import logger

from . import directory, raids, rankings
from .http import config_text, create_http_client
from .raids import FIGHTS
from .raids import SAVAGE_DIFFICULTY_ID as SAVAGE_DIFFICULTY_ID
from .rankings import RankingResult
from .storage import JsonStore

FFLOGS_TOKEN_URL = "https://cn.fflogs.com/oauth/token"
FFLOGS_API_URL = "https://cn.fflogs.com/api/v2/client"
MAX_COOLDOWN_SECONDS = 3600.0
RETRY_BUDGET_SECONDS = 3.0


OLD_DATA_CENTERS = {"陆行鸟", "莫古力", "猫小胖", "豆豆柴"}
# Suggestions only. Unknown worlds must still be sent to FFLogs.
CN_WORLDS = frozenset(
    (
        "拉诺西亚 幻影群岛 神意之地 萌芽池 红玉海 宇宙和音 沃仙曦染 晨曦王座 "
        "潮风亭 神拳痕 白银乡 白金幻象 旅人栈桥 拂晓之间 龙巢神殿 梦羽宝镜 "
        "紫水栈桥 延夏 静语庄园 摩杜纳 海猫茶屋 柔风海湾 琥珀原 "
        "水晶塔 银泪湖 太阳海岸 伊修加德 红茶川"
    ).split()
)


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
    "Viper": "蝰蛇",
    "Bard": "诗人",
    "Machinist": "机工",
    "Dancer": "舞者",
    "BlackMage": "黑魔",
    "Summoner": "召唤",
    "RedMage": "赤魔",
    "Pictomancer": "画家",
}


def zone_rankings(fights):
    return tuple(dict.fromkeys((f.key, f.zone, f.difficulty, f.is_ultimate) for f in fights))


FFLOGS_ZONE_RANKINGS = zone_rankings(FIGHTS)


class FFLogsConfigurationError(ValueError):
    """FFLogs credentials are missing from plugin configuration."""


class FFLogsAPIError(RuntimeError):
    """FFLogs returned an invalid or unsuccessful response."""


class RateLimited(FFLogsAPIError):
    def __init__(self, seconds):
        super().__init__(f"FFLogs 请求过于频繁，请 {max(1, math.ceil(seconds))} 秒后重试。")


def retry_delay(header):
    """Retry-After may be either a delay in seconds or an HTTP date."""
    if not header:
        return 1.5
    try:
        delay = float(header)
    except ValueError:
        try:
            delay = max(0.0, parsedate_to_datetime(header).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError, OSError):
            return 1.5
    if not math.isfinite(delay) or delay < 0:
        return 1.5
    return min(delay, MAX_COOLDOWN_SECONDS)


class FFLogsService:
    def __init__(self, config: Mapping[str, Any], data_dir: Path | None = None):
        self.config = config
        self.token: str | None = None
        self.token_expiry = 0.0
        self._client: httpx.AsyncClient | None = None
        self._auth_lock = asyncio.Lock()
        self._cooldown_until = 0.0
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
        for alias, zone_id, difficulty_id, ultimate in zones:
            args = f"zoneID: {zone_id}"
            if difficulty_id is not None:
                args += f", difficulty: {difficulty_id}"
            if ultimate:
                args += ", partition: -1"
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

    def _http(self):
        if self._client is None or self._client.is_closed:
            self._client = create_http_client(self.config, timeout=20.0)
        return self._client

    async def aclose(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get_token(self) -> None:
        client_id = config_text(self.config, "client_id")
        client_secret = config_text(self.config, "client_secret")
        if not client_id or not client_secret:
            raise FFLogsConfigurationError(
                "请先在插件设置中填写 FFLogs Client ID 和 Client Secret。",
            )

        response = await self._http().post(
            FFLOGS_TOKEN_URL, data={"grant_type": "client_credentials"},
            auth=(client_id, client_secret), timeout=10.0,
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

    def _check_cooldown(self):
        remaining = self._cooldown_until - time.monotonic()
        if remaining > 0:
            raise RateLimited(remaining)

    async def _wait_for_retry(self, now):
        # Concurrent 429s may move the shared deadline, never this request's budget.
        deadline = now + RETRY_BUDGET_SECONDS
        while True:
            remaining = self._cooldown_until - now
            if self._cooldown_until > deadline:
                raise RateLimited(remaining)
            await asyncio.sleep(remaining)
            now = time.monotonic()
            if now >= self._cooldown_until:
                return

    async def _post(self, query, variables):
        refreshed = False
        retried = False
        while True:
            self._check_cooldown()
            token = None
            try:
                async with self._auth_lock:
                    self._check_cooldown()
                    if not self.token or time.time() >= self.token_expiry:
                        await self._get_token()
                    token = self.token
                response = await self._http().post(
                    FFLOGS_API_URL, headers={"Authorization": f"Bearer {token}"},
                    json={"query": query, "variables": variables},
                )
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                response = exc.response
                if response.status_code == 401 and token and not refreshed:
                    refreshed = True
                    async with self._auth_lock:
                        if self.token == token:
                            self.token = None
                    continue
                if response.status_code != 429:
                    raise
                delay = retry_delay(response.headers.get("Retry-After"))
                now = time.monotonic()
                self._cooldown_until = max(self._cooldown_until, now + delay)
                if retried:
                    raise RateLimited(self._cooldown_until - now) from exc
                retried = True
                await self._wait_for_retry(now)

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
            except RateLimited:
                self._directory_ok = False
                self._directory_at = self._cooldown_until
                return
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
        if self._cooldown_until > time.monotonic():
            source = "本地缓存" if self._saved_at else "内置副本"
            return f"\n⚠️ FFLogs 限流，暂时使用{source}。"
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
    def _records(cls, character_data, fights):
        records = {}
        lookup = {(f.key, f.encounter): f for f in fights}
        for alias, zone in character_data.items():
            if not isinstance(zone, dict) or not isinstance(zone.get("rankings"), list):
                continue
            for row in zone["rankings"]:
                if not isinstance(row, dict) or not isinstance(row.get("encounter"), dict):
                    continue
                fight = lookup.get((alias, row["encounter"].get("id")))
                if not fight or (
                    fight.difficulty and cls.get_difficulty_id(row, zone) != fight.difficulty
                ):
                    continue
                kills = row.get("totalKills")
                if type(kills) is not int or kills < 0:
                    kills = None
                if kills == 0:
                    continue
                value = row.get("rankPercent")
                percent = rankings.percentile(value)
                if percent is None and (value is not None or not kills):
                    continue
                spec = str(row.get("spec") or "")
                result = RankingResult(
                    percent, JOB_MAP.get(spec, spec), kills, rankings.percentile(row.get("medianPercent")),
                    rankings.nonnegative(row.get("bestAmount")), rankings.nonnegative(row.get("fastestKill")),
                )
                current = records.get(fight)
                if current is None or result.sort_key > current.sort_key:
                    records[fight] = result
        return records

    @classmethod
    def extract_results(cls, character_data, fights=None) -> dict[str, RankingResult]:
        return rankings.best_by_name(cls._records(character_data, FIGHTS if fights is None else fights))

    @staticmethod
    def format_results(character_name, server_name, results, fights=None):
        return rankings.summary(character_name, server_name, results, FIGHTS if fights is None else fights)

    @staticmethod
    def missing_character(character_name, server_name):
        message = f"❌ 未找到角色：{character_name} @ {server_name}"
        if server_name not in CN_WORLDS:
            matches = get_close_matches(server_name, CN_WORLDS, n=1, cutoff=0.65)
            if matches:
                message += f"\n服务器名可能有误，是否想查「{matches[0]}」？"
        return message

    async def resolve_duty(self, duty: str) -> tuple[list[raids.Fight], bool] | str:
        """Share the exact command scope, including old ultimates, with the LLM tools."""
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
            remaining = self._cooldown_until - time.monotonic()
            if not self._directory_ok and remaining > 0:
                return f"⚠️ {RateLimited(remaining)}"
            return "❌ 未识别副本，请用 /ff14 副本 查看目录。" + self._directory_notice()
        return fights, use_directory

    async def query(self, character_name: str, server_name: str, duty: str = "") -> str:
        character_name = character_name.strip()
        server_name = server_name.strip()
        if not character_name or not server_name:
            return "❌ 角色名和服务器名不能为空。"
        if server_name in OLD_DATA_CENTERS:
            return "❌ 请填写具体服务器名（例如白银乡），不要填旧大区名。"
        selection = await self.resolve_duty(duty)
        if isinstance(selection, str):
            return selection
        fights, use_directory = selection
        try:
            character, partial = await self._fetch_character(character_name, server_name, fights)
        except RateLimited as exc:
            return f"⚠️ {exc}"
        if not isinstance(character, dict):
            return self.missing_character(character_name, server_name)
        records = self._records(character, fights)
        results = rankings.best_by_name(records)
        for alias in {f.key for f in fights}:
            zone = character.get(alias)
            if alias in character and (
                not isinstance(zone, dict) or not isinstance(zone.get("rankings"), list)
            ):
                partial = True
                break
        names = {f.name for f in fights}
        single = len(names) == 1
        if single and fights[0].is_ultimate:
            text = rankings.ultimate_report(character_name, server_name, fights, records, partial)
        elif single or names == {"M12S", "M12S-门"}:
            text = rankings.detailed_report(character_name, server_name, fights, results, partial)
        else:
            text = rankings.summary(character_name, server_name, results, fights, partial=partial)
        if partial:
            text += "\n⚠️ 部分副本接口失败，结果可能不完整。"
        if use_directory:
            text += self._directory_notice()
        return text
