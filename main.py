"""蔚蓝档案（BA）插件入口 —— 只做 AstrBot 胶水。

这一层只负责：
  1. 插件生命周期：数据目录、按节奏探测上游、翻页会话状态、绰号表模板、terminate 清理
  2. 工具接线：把工具函数的来源模块对齐到本模块（见下面的循环）
  3. 规范化指令组注册：@filter.command_group("ba") + 单层子指令（含管理员权限分级）
  4. 低优先级兜底与免斜杠泛指令监听：承接 /ba <角色> [技能] 简写与自然中文查询
  5. 独立设置面板 API 接线：通过 panel_api.register_panel_apis(self) 挂载全部接口

实现都在别处：
  工具定义 -> tools.py          /ba 分发 -> commands.py
  泛指令路由 -> fuzzy.py        名字解析 -> directory.py
  技能数值 -> skills.py         文本输出 -> render.py
  面板后端 -> panel_api.py      面板前端 -> pages/settings/
  数据源 -> sources/            外部接口 -> clients/
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

from . import commands, directory, fuzzy, panel_api, render, tools as tools_layer
from .clients import arona, bilibili
from .sources import font as font_src
from .sources import kivo as kivo_src
from .sources import reviewcard as review_src
from .sources import schaledb

try:                                    # 旧方法兼容；panel_api 负责正式 Web API 注册
    from astrbot.api.web import json_response
except Exception:                       # noqa: BLE001
    json_response = None

PLUGIN_NAME = "astrbot_plugin_ba_wiki"
ASSIST_STATE_TTL = 600     # 翻页会话状态保留 10 分钟
PENDING_ASSIST_TTL = 180   # 助战追问待确认状态保留 3 分钟
PENDING_PLAYER_TTL = 180   # 玩家好友码区服反问待确认状态保留 3 分钟

ALIAS_TEMPLATE = {
    "_说明": "别名表：键是群里的叫法，值是官方名（任意语言）/ 角色 ID / 显示名，例如 \"藻哥\": \"若藻\"。也可在独立设置面板「别名表管理」中实时编辑生效。",
}

_BA_FALLBACK_RE = re.compile(r"^[Bb][Aa]\s+(.+)$")

# 规范化子指令清单（与下方 @ba_group.command 严格一一对应；也用于防兜底绕过守卫）
PUBLIC_SUBCOMMANDS: tuple[tuple[str, frozenset[str]], ...] = (
    ("技能", frozenset({"skill", "skills"})),
    ("面板", frozenset({"局外面板", "局内面板", "属性", "数值", "stats", "stat"})),
    ("卡片", frozenset({"图鉴", "card"})),
    ("测评", frozenset({"评测", "评价", "角评", "强度", "review"})),
    ("档案", frozenset({"资料", "profile"})),
    ("礼物", frozenset({"好感礼物", "送礼", "gift", "gifts"})),
    ("材料", frozenset({"养成", "素材", "material", "materials"})),
    ("碎片", frozenset({"神名文字", "困难本", "farm"})),
    ("召唤物", frozenset({"summon", "summons"})),
    ("生日", frozenset({"birthday", "birthdays"})),
    ("总力战", frozenset({"总力", "total", "ta"})),
    ("大决战", frozenset({"榜单", "raid"})),
    ("借", frozenset({"助战", "assist"})),
    ("下页", frozenset({"下一页", "next"})),
    ("上页", frozenset({"上一页", "prev"})),
    ("查玩家", frozenset({"玩家", "player"})),
    ("刷新好友码", frozenset({"刷新玩家", "refresh"})),
    ("boss", frozenset({"首领"})),
    ("日程", frozenset({"活动", "卡池", "schedule"})),
    ("筛选", frozenset({"筛", "找学生", "filter"})),
    ("对比", frozenset({"compare"})),
    ("攻略", frozenset({"作业", "guide"})),
    ("帮助", frozenset({"help", "?"})),
)

ADMIN_SUBCOMMANDS: tuple[tuple[str, frozenset[str]], ...] = (
    ("字体", frozenset({"font", "字体修复"})),
    ("卡片状态", frozenset({"card_status", "图鉴状态"})),
    ("卡片预生成", frozenset({"card_prebuild", "预生成卡片"})),
    ("卡片重绘", frozenset({"重绘卡片", "card_rebuild"})),
    ("刷新数据", frozenset({"reload_data", "同步数据"})),
    ("清缓存", frozenset({"清理缓存", "clear_cache"})),
)

# 所有已注册子指令名与别名的统一小写集合（低优先级兜底必须放行它们，严禁绕过鉴权或复活禁用指令）
REGISTERED_SUBCOMMAND_TOKENS: frozenset[str] = frozenset(
    tok.lower()
    for name, aliases in (*PUBLIC_SUBCOMMANDS, *ADMIN_SUBCOMMANDS)
    for tok in (name, *aliases)
)


def _extract_subcommand_args(
    raw_text: str,
    canonical: str,
    *,
    aliases: set[str] | frozenset[str] | None = None,
    preserve_aliases: set[str] | frozenset[str] | None = None,
) -> str:
    """从 AstrBot 保留的原始 message_str 剥离组名与子指令触发词，拼出规范子命令文本。

    兼容：
      - 真实 AstrBot：WakingCheckStage 剥离 `/` 后形如 `ba 面板 若藻 Lv90` 或 `ba 局外面板 若藻`
      - WebUI 管理员改名：如把组/子指令改成 `blue prop 若藻` 仍正确回落到 `面板 若藻`
      - 离线单测直调：省略 `ba` 前缀直接传 `面板 若藻` 或 `局外面板 若藻`
    """
    text = (raw_text or "").strip()
    if text and text[0] in ("/", "!", "！"):
        text = text[1:].strip()
    tokens = text.split()
    if not tokens:
        return canonical

    known_self = {canonical.lower()} | {a.lower() for a in (aliases or ())}
    if tokens[0].lower() in known_self:
        trigger = tokens[0]
        rest = " ".join(tokens[1:]).strip()
    elif len(tokens) >= 2:
        trigger = tokens[1]
        rest = " ".join(tokens[2:]).strip()
    else:
        trigger = canonical
        rest = ""

    head = trigger if (preserve_aliases and trigger in preserve_aliases) else canonical
    return f"{head} {rest}".strip()

# AstrBot 只把 __module__ 等于插件主模块的 handler 绑定到插件实例
# （astrbot/core/star/star_manager.py: ft.handler.__module__ == metadata.module_path，
#  插件主模块即 data.plugins.<目录名>.main）。工具定义在 tools.py，这里把全部工具
# 的来源模块对齐到本模块，它们才会被识别、绑定 self 并出现在工具列表里。
# 升级 AstrBot 或改加载方式后，务必重跑 tests/selfcheck.py 的绑定检查。
for _tool_name in tools_layer.TOOL_NAMES:
    getattr(tools_layer.BAToolsMixin, _tool_name).__module__ = __name__


def _is_group_chat(event: AstrMessageEvent) -> bool:
    """判断消息是否来自群聊（兼容真实 AstrBot 4.x 与测试桩）。"""
    fn = getattr(event, "is_private_chat", None)
    if callable(fn):
        try:
            return not bool(fn())
        except Exception:  # noqa: BLE001
            pass
    fn_gid = getattr(event, "get_group_id", None)
    if callable(fn_gid):
        try:
            if fn_gid():
                return True
        except Exception:  # noqa: BLE001
            pass
    if getattr(event, "group_id", None):
        return True
    fn_mt = getattr(event, "get_message_type", None)
    if callable(fn_mt):
        try:
            if "group" in str(fn_mt()).lower():
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


@register(
    PLUGIN_NAME,
    "kermond369-nsis",
    "蔚蓝档案全能查询插件（高清综合卡片、技能与局外/局内面板、总力战/大决战、助战、养成羁绊、日程与攻略）",
    "0.9.1",
)
class BAWikiPlugin(tools_layer.BAToolsMixin, Star):
    # ------------------------------------------------------------ 初始化
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.context = context
        # 保留 AstrBot 传入的 AstrBotConfig 原对象（它是 dict 子类，带 save_config / save_config_async），
        # 严禁用 dict(config) 覆盖导致独立设置面板无法持久化配置！
        self._plugin_config = config if isinstance(config, dict) else None
        self.config = config if isinstance(config, dict) else {}
        try:
            data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        except Exception:  # noqa: BLE001
            data_dir = None
        if data_dir is None:
            data_dir = os.path.join(os.getcwd(), "data", PLUGIN_NAME)
        self.data_dir = str(data_dir)
        # ⚠️ 字体必须放在 **AstrBot 的 data 目录**（T2I 只认 <astrbot_data>/font.ttf），
        # 不是插件的 plugin_data 目录。get_astrbot_data_path() 拿不到时退到 plugin_data 的父目录。
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            self.font_dir = str(get_astrbot_data_path())
        except Exception:  # noqa: BLE001
            self.font_dir = os.path.dirname(self.data_dir)
        schaledb.configure(self.data_dir)
        kivo_src.configure(self.data_dir)
        font_src.configure(self.font_dir, mirror_prefix=self._font_mirror_prefix())
        review_src.configure(self.data_dir)
        self._started_at = time.time()
        self._lock = asyncio.Lock()
        self._kivo_task: asyncio.Task | None = None
        self._warm_task: asyncio.Task | None = None
        self._font_task: asyncio.Task | None = None
        self._review_task: asyncio.Task | None = None
        self._card_task: asyncio.Task | None = None
        self._card_stop: threading.Event | None = None
        self._card_pending_rerun = False
        self._card_run_state: dict = {"running": False, "mode": "", "started_ts": 0.0}
        self._card_last_run: dict | None = None
        self._review_checked_at = 0.0
        self._kivo_checked_at = 0.0
        self._assist_state: dict[str, dict] = {}   # 会话 UMO -> 翻页状态
        self._pending_assist: dict[str, dict] = {}  # 会话 UMO -> 助战区服/玩法待确认状态
        self._pending_player: dict[str, dict] = {}  # 会话 UMO -> 好友码区服待确认状态
        self._ensure_alias_template()
        self._register_panel_apis()

    # ------------------------------------------------------------ 配置读取
    def _font_cfg(self) -> dict:
        cfg = self.config.get("font")
        return cfg if isinstance(cfg, dict) else {}

    def _font_mirror_prefix(self) -> str:
        return str(self._font_cfg().get("mirror_prefix") or "").strip()

    def _fuzzy_cfg(self) -> dict:
        cfg = self.config.get("fuzzy")
        return cfg if isinstance(cfg, dict) else {}

    def _card_cfg(self) -> dict:
        cfg = self.config.get("card")
        return cfg if isinstance(cfg, dict) else {}

    def _assist_cfg(self) -> dict:
        cfg = self.config.get("assist")
        return cfg if isinstance(cfg, dict) else {}

    def _default_max_friends(self) -> int:
        default_val = getattr(arona, "DEFAULT_MAX_FRIEND_COUNT", 45)
        raw = self._assist_cfg().get("default_max_friends", default_val)
        try:
            val = int(raw)
        except (TypeError, ValueError):
            val = int(default_val)
        return max(0, val)

    def _assist_ask_type(self) -> bool:
        return bool(self._assist_cfg().get("ask_type_if_missing", True))

    def _register_panel_apis(self) -> int:
        """统一注册独立设置面板全部 HTTP API（含旧 /font/status 与 /font/download 向下兼容）。"""
        try:
            return int(panel_api.register_panel_apis(self) or 0)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ba_wiki] 注册独立设置面板接口失败: {exc}")
            return 0

    async def page_font_status(self):
        res = font_src.status(self.font_dir)
        return json_response(res) if json_response is not None else res

    async def page_font_download(self):
        res = await asyncio.to_thread(
            font_src.ensure,
            self.font_dir,
            True,
            logger.info,
            mirror_prefix=self._font_mirror_prefix(),
        )
        return json_response(res) if json_response is not None else res

    # ------------------------------------------------------------ 翻页状态
    def _state_set(self, key: str, st: dict) -> None:
        self._assist_state[key] = {**st, "ts": time.time()}
        # 顺手清理过期项，避免字典无限增长
        now = time.time()
        for k in [k for k, v in self._assist_state.items() if now - v.get("ts", 0) > ASSIST_STATE_TTL]:
            self._assist_state.pop(k, None)

    def _state_get(self, key: str) -> dict | None:
        st = self._assist_state.get(key)
        if not st:
            return None
        if time.time() - st.get("ts", 0) > ASSIST_STATE_TTL:
            self._assist_state.pop(key, None)
            return None
        return st

    # ------------------------------------------------------------ 助战与好友码反问追问状态
    def _pending_assist_set(self, key: str, st: dict) -> None:
        now = time.time()
        self._pending_assist[key] = {**st, "ts": now}
        for k in [k for k, v in self._pending_assist.items() if now - v.get("ts", 0) > PENDING_ASSIST_TTL]:
            self._pending_assist.pop(k, None)

    def _pending_assist_get(self, key: str) -> dict | None:
        st = self._pending_assist.get(key)
        if not st:
            return None
        if time.time() - st.get("ts", 0) > PENDING_ASSIST_TTL:
            self._pending_assist.pop(key, None)
            return None
        return st

    def _pending_assist_pop(self, key: str) -> dict | None:
        st = self._pending_assist.pop(key, None)
        if not st or time.time() - st.get("ts", 0) > PENDING_ASSIST_TTL:
            return None
        return st

    def _pending_player_set(self, key: str, st: dict) -> None:
        now = time.time()
        self._pending_player[key] = {**st, "ts": now}
        for k in [k for k, v in self._pending_player.items() if now - v.get("ts", 0) > PENDING_PLAYER_TTL]:
            self._pending_player.pop(k, None)

    def _pending_player_get(self, key: str) -> dict | None:
        st = self._pending_player.get(key)
        if not st:
            return None
        if time.time() - st.get("ts", 0) > PENDING_PLAYER_TTL:
            self._pending_player.pop(key, None)
            return None
        return st

    def _pending_player_pop(self, key: str) -> dict | None:
        st = self._pending_player.pop(key, None)
        if not st or time.time() - st.get("ts", 0) > PENDING_PLAYER_TTL:
            return None
        return st

    def session_cache_stats(self) -> dict:
        """返回当前活跃的翻页与反问追问会话统计（统计前自动剔除过期项）。"""
        now = time.time()
        for k in [k for k, v in list(self._assist_state.items()) if now - v.get("ts", 0) > ASSIST_STATE_TTL]:
            self._assist_state.pop(k, None)
        for k in [k for k, v in list(self._pending_assist.items()) if now - v.get("ts", 0) > PENDING_ASSIST_TTL]:
            self._pending_assist.pop(k, None)
        for k in [k for k, v in list(self._pending_player.items()) if now - v.get("ts", 0) > PENDING_PLAYER_TTL]:
            self._pending_player.pop(k, None)
        assist_n = len(self._assist_state)
        pending_n = len(self._pending_assist)
        pending_player_n = len(self._pending_player)
        return {
            "assist_sessions": assist_n,
            "assist_ttl_s": int(ASSIST_STATE_TTL),
            "pending_assists": pending_n,
            "pending_players": pending_player_n,
            "pending_ttl_s": int(PENDING_ASSIST_TTL),
            "total": assist_n + pending_n + pending_player_n,
        }

    def clear_session_caches(self) -> dict:
        """清空所有内存中的翻页与反问追问会话状态。"""
        assist_n = len(self._assist_state)
        pending_n = len(self._pending_assist)
        pending_player_n = len(self._pending_player)
        self._assist_state.clear()
        self._pending_assist.clear()
        self._pending_player.clear()
        return {
            "assist_cleared": assist_n,
            "pending_cleared": pending_n,
            "pending_player_cleared": pending_player_n,
            "total_cleared": assist_n + pending_n + pending_player_n,
        }

    # ------------------------------------------------------------ 别名表
    def _ensure_alias_template(self) -> None:
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            p = os.path.join(self.data_dir, directory.ALIAS_FILE)
            if not os.path.exists(p):
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(ALIAS_TEMPLATE, f, ensure_ascii=False, indent=2)
                logger.info(f"[ba_wiki] 已生成别名表模板: {p}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ba_wiki] 创建别名表失败: {exc}")

    # ------------------------------------------------------------ 启动预热
    async def initialize(self) -> None:
        """插件加载完（AstrBot 在 load 后 await 本方法）就排一个后台预热任务。

        不能在这里等网络：SchaleDB 下载慢或 kivo 抓取要两分钟，会把 AstrBot
        启动一起拖住。所以只排任务，立刻返回。
        """
        try:
            self._warm_task = asyncio.ensure_future(self._warm_up())
            logger.info("[ba_wiki] 已排入启动预热任务：SchaleDB 检查 + kivo 名字缓存同步")
        except RuntimeError:      # 没有事件循环（单元测试场景）
            logger.warning("[ba_wiki] 当前没有事件循环，跳过启动预热；需要时跑 sync_data.py")

        # 字体：单独一个任务，不和 SchaleDB/kivo 抢，也不阻塞启动
        if self._font_cfg().get("auto_download", True):
            try:
                self._font_task = asyncio.ensure_future(self._font_warm_up())
                logger.info("[ba_wiki] 已排入字体检查任务（缺失才下载）")
            except RuntimeError:
                pass

    async def _font_warm_up(self) -> None:
        try:
            res = await asyncio.to_thread(
                font_src.ensure,
                self.font_dir,
                False,
                logger.info,
                mirror_prefix=self._font_mirror_prefix(),
            )
            if not res.get("ok"):
                logger.warning(
                    "[ba_wiki] 字体未就绪，文字转图片会出现方块；"
                    "可在独立设置面板「字体管理」里点按钮修复，或管理员发 /ba 字体 修复。详情："
                    + "; ".join(res.get("errors") or [])
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ba_wiki] 字体检查异常: {exc}")

    async def terminate(self) -> None:
        """插件卸载或重载时优雅取消所有后台预热与卡片预构建任务。"""
        if self._card_stop is not None:
            self._card_stop.set()
        tasks = [
            t for t in (self._warm_task, self._kivo_task, self._font_task,
                        self._review_task, self._card_task)
            if t is not None and not t.done()
        ]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._warm_task = None
        self._kivo_task = None
        self._font_task = None
        self._review_task = None
        self._card_task = None
        self._card_stop = None

    async def _warm_up(self) -> None:
        """启动预热：先确认 SchaleDB（304 就是零下载），再把 kivo / 测评卡 / 卡片预构建丢后台。"""
        try:
            changed = await asyncio.to_thread(schaledb.refresh, self.data_dir)
            if changed:
                directory.invalidate(self.data_dir)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ba_wiki] 启动时同步 SchaleDB 失败（继续用本地缓存）: {exc}")
        self._kick_kivo_refresh()
        self._kick_review_sync()
        if self._card_cfg().get("prebuild", True):
            self._kick_card_prebuild(force=False, delay=2.0)

    def _kick_kivo_refresh(self, *, force: bool = False):
        """kivo 全量要一两分钟：后台刷新，刷完再把名字索引失效。

        默认最多每小时踢一次；kivo 自己按 24h 缓存判断要不要真的发请求；
        force=True 时跳过冷却并强制重新抓取。
        返回排入的任务（没排成就返回 None），测试里可以 await 它。
        """
        now = time.time()
        if not force and now - self._kivo_checked_at < 3600:
            return self._kivo_task
        if self._kivo_task is not None and not self._kivo_task.done():
            return self._kivo_task

        async def _run() -> None:
            try:
                if force:
                    recs = await asyncio.to_thread(kivo_src.records, self.data_dir, True, True)
                else:
                    recs = await asyncio.to_thread(kivo_src.records, self.data_dir, True)
                directory.invalidate(self.data_dir)
                logger.info(f"[ba_wiki] kivo 名字缓存就绪：{len(recs)} 条 -> "
                            f"{kivo_src.cache_path(self.data_dir)}")
                if self._card_cfg().get("prebuild", True):
                    self._kick_card_prebuild(force=False, delay=1.0)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[ba_wiki] kivo 同步失败（继续用旧缓存）: {exc}")

        try:
            self._kivo_task = asyncio.ensure_future(_run())
            self._kivo_checked_at = now
            logger.info("[ba_wiki] 已排入后台任务：同步 kivo 名字缓存（首次约 2 分钟，不阻塞查询）")
        except RuntimeError:      # 没有事件循环（单元测试场景）
            self._kivo_task = None
            logger.warning("[ba_wiki] 当前没有事件循环，跳过 kivo 后台同步；需要时跑 sync_data.py")
        return self._kivo_task

    # ------------------------------------------------------------ 数据
    async def _ensure_ready(self) -> None:
        """首次使用时把 SchaleDB 拉下来；kivo 补充名按 24h 缓存后台刷新。"""
        students_file = os.path.join(self.data_dir, schaledb.STUDENTS_FILE)
        if not os.path.exists(students_file):
            async with self._lock:
                if not os.path.exists(students_file):   # 等锁期间可能已经同步好
                    logger.info(f"[ba_wiki] 首次同步 SchaleDB 数据（含多语言名称）-> {self.data_dir}")
                    try:
                        await asyncio.to_thread(schaledb.students, self.data_dir)
                        directory.invalidate(self.data_dir)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"[ba_wiki] 数据同步失败（继续用本地缓存）: {exc}")
        self._kick_kivo_refresh()
        self._kick_review_sync()

    # ------------------------------------------------------------ 测评卡
    def _review_cfg(self) -> dict:
        cfg = self.config.get("review")
        return cfg if isinstance(cfg, dict) else {}

    def _kick_review_sync(self, *, force: bool = False):
        """测评卡索引按周刷新：后台抓 gamekee 各学园角评页（十几条请求，几秒）。"""
        if not self._review_cfg().get("enable", True):
            return None
        now = time.time()
        if not force and now - self._review_checked_at < 3600:
            return self._review_task
        if self._review_task is not None and not self._review_task.done():
            return self._review_task

        async def _run() -> None:
            try:
                if force:
                    index = await asyncio.to_thread(
                        review_src.cards, self.data_dir, True, force=True, log=logger.info)
                else:
                    index = await asyncio.to_thread(
                        review_src.cards, self.data_dir, False, log=logger.info)
                logger.info(f"[ba_wiki] 测评卡索引就绪：{len(index.get('entries') or {})} 张")
                if self._card_cfg().get("prebuild", True):
                    self._kick_card_prebuild(force=False, delay=1.0)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[ba_wiki] 测评卡同步失败（继续用旧索引）: {exc}")

        try:
            self._review_task = asyncio.ensure_future(_run())
            self._review_checked_at = now
        except RuntimeError:      # 没有事件循环（单元测试场景）
            self._review_task = None
        return self._review_task

    async def _review_card(self, keyword: str) -> dict:
        """查测评卡：解析学生 -> 查索引 -> 图下载到本地（消息平台发文件比发外链稳）。

        ok=True 时带 image_path（下载失败则为空、退回 remote URL）与 attribution；
        ok=False 时带 reason / suggest。
        """
        if not self._review_cfg().get("enable", True):
            return {"ok": False, "reason": "测评卡功能已在配置里关闭"}
        await self._ensure_ready()
        res = await asyncio.to_thread(review_src.find, self.data_dir, keyword)
        if not res.get("ok"):
            return res
        url = res.get("image") or ""
        local = ""
        try:
            local = await asyncio.to_thread(review_src.local_image, self.data_dir, url) or ""
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ba_wiki] 测评卡下载失败，回退外链: {exc}")
        out = dict(res)
        out["image_path"] = local
        out["remote"] = not bool(local)
        out["attribution"] = res.get("attribution") or review_src.ATTRIBUTION
        return out

    async def _query(self, keyword: str, skill: str = "", level: int | None = None) -> dict:
        await self._ensure_ready()
        try:
            return await asyncio.to_thread(
                tools_layer.build_skill_payload, self.data_dir, keyword, skill, level)
        except FileNotFoundError:
            return {"ok": False, "reason": "本地数据缺失且下载失败，请检查服务器能否访问 schaledb.com"}
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[ba_wiki] 查询失败: {exc}")
            return {"ok": False, "reason": f"查询出错：{exc}"}

    def _include_review_for_card(self) -> bool:
        return (
            bool(self._card_cfg().get("include_review_card", True))
            and bool(self._review_cfg().get("enable", True))
        )

    def _kick_card_prebuild(self, *, force: bool = False, delay: float = 0.0):
        """后台增量预生成全部角色综合卡片（写入 cards_index.db），支持 terminate 取消。"""
        if self._card_task is not None and not self._card_task.done():
            if not force:
                self._card_pending_rerun = True
                return self._card_task
            if self._card_stop is not None:
                self._card_stop.set()

        stop_ev = threading.Event()
        self._card_stop = stop_ev
        self._card_pending_rerun = False
        inc_rev = self._include_review_for_card()
        run_mode = "force" if force else "incremental"
        started_ts = time.time()

        async def _run() -> None:
            self._card_run_state = {
                "running": True,
                "mode": run_mode,
                "started_ts": started_ts,
            }
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                if stop_ev.is_set():
                    self._card_last_run = {
                        "ok": True,
                        "mode": run_mode,
                        "total": 0,
                        "built": 0,
                        "skipped": 0,
                        "failed": 0,
                        "stopped": True,
                        "elapsed_s": round(time.time() - started_ts, 2),
                        "finished_ts": time.time(),
                    }
                    return
                from .sources import card as card_src

                stats = await asyncio.to_thread(
                    card_src.prebuild_all,
                    self.data_dir,
                    font_dir=self.font_dir,
                    include_review=inc_rev,
                    force=bool(force),
                    concurrency=2,
                    stop_event=stop_ev,
                    log=logger.info,
                )
                self._card_last_run = {
                    "ok": bool(stats.get("ok", True)),
                    "mode": run_mode,
                    "total": int(stats.get("total") or 0),
                    "built": int(stats.get("built") or 0),
                    "skipped": int(stats.get("skipped") or 0),
                    "failed": int(stats.get("failed") or 0),
                    "stopped": bool(stats.get("stopped", False)),
                    "elapsed_s": float(stats.get("elapsed_s") or 0.0),
                    "finished_ts": time.time(),
                }
                logger.info(
                    f"[ba_wiki] 综合卡片预构建完成：总计 {stats.get('total', 0)}，"
                    f"新生成 {stats.get('built', 0)}，跳过 {stats.get('skipped', 0)}，"
                    f"失败 {stats.get('failed', 0)}，耗时 {stats.get('elapsed_s', 0)}s"
                )
            except asyncio.CancelledError:
                stop_ev.set()
                self._card_last_run = {
                    "ok": True,
                    "mode": run_mode,
                    "total": 0,
                    "built": 0,
                    "skipped": 0,
                    "failed": 0,
                    "stopped": True,
                    "elapsed_s": round(time.time() - started_ts, 2),
                    "finished_ts": time.time(),
                }
                raise
            except Exception as exc:  # noqa: BLE001
                self._card_last_run = {
                    "ok": False,
                    "mode": run_mode,
                    "error": str(exc),
                    "elapsed_s": round(time.time() - started_ts, 2),
                    "finished_ts": time.time(),
                }
                logger.warning(f"[ba_wiki] 综合卡片后台预构建失败: {exc}")
            finally:
                if self._card_task is asyncio.current_task():
                    self._card_task = None
                    self._card_run_state = {"running": False, "mode": "", "started_ts": 0.0}
                if self._card_pending_rerun and not stop_ev.is_set():
                    self._card_pending_rerun = False
                    self._kick_card_prebuild(force=False, delay=0.5)

        try:
            self._card_task = asyncio.ensure_future(_run())
            self._card_run_state = {
                "running": True,
                "mode": run_mode,
                "started_ts": started_ts,
            }
        except RuntimeError:
            self._card_task = None
            self._card_run_state = {"running": False, "mode": "", "started_ts": 0.0}
        return self._card_task

    def _stop_card_prebuild(self) -> bool:
        """优雅中止进行中的后台综合卡片预构建任务，返回是否实际触发了停止。"""
        running = self._card_task is not None and not self._card_task.done()
        self._card_pending_rerun = False
        if self._card_stop is not None:
            self._card_stop.set()
        if running and self._card_task is not None:
            self._card_task.cancel()
        if not running:
            self._card_run_state = {"running": False, "mode": "", "started_ts": 0.0}
        return running

    async def _clear_caches(self, target: str = "memory") -> dict:
        """[管理员] 按目标安全清理内存或磁盘缓存（绝不触碰凭据、别名表、成品图与 SQLite 索引）。"""
        from .sources import card as card_src

        t = str(target or "memory").strip().lower()
        target_labels = {
            "memory": "全部进程内存缓存",
            "query": "Arona / B站查询缓存",
            "sessions": "活跃翻页与追问会话",
            "card_assets": "卡片图标素材缓存 (card_assets/)",
            "review_images": "测评卡本地图片缓存 (review_cards/)",
            "all": "全部内存 + 素材与测评图缓存",
        }
        if t not in target_labels:
            return {"ok": False, "reason": f"不支持的缓存清理目标：{target}"}

        cleared_names: list[str] = []
        cleared_entries = 0
        deleted_files = 0
        freed_bytes = 0
        details: dict = {}

        if t in ("memory", "all"):
            sc_n = int(schaledb.clear_cache() or 0)
            kv_n = int(kivo_src.clear_cache() or 0)
            dir_n = int(directory.clear_cache() or 0)
            ar_res = arona.clear_cache()
            ar_n = int(ar_res.get("total_cleared") or 0) if isinstance(ar_res, dict) else 0
            bi_n = int(bilibili.clear_cache() or 0)
            cd_res = card_src.clear_cache()
            cd_n = int(cd_res.get("cleared") or 0) if isinstance(cd_res, dict) else 0
            ss_res = self.clear_session_caches()
            ss_n = int(ss_res.get("total_cleared") or 0)
            cleared_entries += sc_n + kv_n + dir_n + ar_n + bi_n + cd_n + ss_n
            cleared_names.extend(["SchaleDB", "kivo", "名称索引", "arona", "B站搜索", "卡片引擎内存", "活跃会话"])
            details["memory"] = {
                "schaledb": sc_n,
                "kivo": kv_n,
                "directory": dir_n,
                "arona": ar_n,
                "bilibili": bi_n,
                "card_mem": cd_n,
                "sessions": ss_n,
            }
        elif t == "query":
            ar_res = arona.clear_cache()
            ar_n = int(ar_res.get("total_cleared") or 0) if isinstance(ar_res, dict) else 0
            bi_n = int(bilibili.clear_cache() or 0)
            cleared_entries += ar_n + bi_n
            cleared_names.extend(["arona", "B站搜索"])
            details["query"] = {"arona": ar_n, "bilibili": bi_n}
        elif t == "sessions":
            ss_res = self.clear_session_caches()
            ss_n = int(ss_res.get("total_cleared") or 0)
            cleared_entries += ss_n
            cleared_names.append("活跃会话")
            details["sessions"] = ss_res

        if t in ("card_assets", "all"):
            ca_res = await asyncio.to_thread(card_src.clear_assets_cache, self.data_dir)
            deleted_files += int(ca_res.get("deleted_files") or 0)
            freed_bytes += int(ca_res.get("freed_bytes") or 0)
            cleared_names.append("卡片图标素材")
            details["card_assets"] = ca_res

        if t in ("review_images", "all"):
            rv_res = await asyncio.to_thread(review_src.clear_image_cache, self.data_dir)
            deleted_files += int(rv_res.get("deleted_files") or 0)
            freed_bytes += int(rv_res.get("freed_bytes") or 0)
            cleared_names.append("测评卡本地图片")
            details["review_images"] = rv_res

        return {
            "ok": True,
            "cache_only": True,
            "target": t,
            "label": target_labels[t],
            "cleared_caches": cleared_names,
            "cleared_entries": cleared_entries,
            "deleted_files": deleted_files,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
            "details": details,
        }

    async def _refresh_all_data(self, *, cache_only: bool = False, force: bool = False) -> dict:
        """[管理员] 清理进程内热缓存，并按需刷新 SchaleDB / kivo / gamekee 测评卡。"""
        from .sources import card as card_src

        cleared: list[str] = []
        schaledb.clear_cache()
        cleared.append("SchaleDB")
        kivo_src.clear_cache()
        cleared.append("kivo")
        directory.invalidate(self.data_dir)
        cleared.append("名称索引")
        arona.clear_cache()
        cleared.append("arona")
        if hasattr(bilibili, "clear_cache"):
            bilibili.clear_cache()
            cleared.append("B站搜索")
        else:
            bili_cache = getattr(bilibili, "_CACHE", None)
            if isinstance(bili_cache, dict):
                bili_cache.clear()
                cleared.append("B站搜索")
        card_src.clear_cache()
        cleared.append("卡片引擎内存")

        report: dict = {
            "ok": True,
            "cache_only": bool(cache_only),
            "cleared_caches": cleared,
        }
        if cache_only:
            return report

        schale_info: dict = {"ok": False, "changed": False}
        try:
            if force:
                meta_path = os.path.join(self.data_dir, schaledb.META_FILE)
                if os.path.exists(meta_path):
                    try:
                        with open(meta_path, encoding="utf-8") as f:
                            meta = json.load(f)
                        if isinstance(meta, dict):
                            meta["checked_at"] = 0
                            with open(meta_path, "w", encoding="utf-8") as f:
                                json.dump(meta, f, ensure_ascii=False)
                    except Exception:  # noqa: BLE001
                        pass
            changed = await asyncio.to_thread(schaledb.refresh, self.data_dir)
            if changed:
                directory.invalidate(self.data_dir)
            schale_info = {"ok": True, "changed": bool(changed)}
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ba_wiki] 管理员刷新 SchaleDB 失败: {exc}")
            schale_info = {"ok": False, "changed": False, "error": str(exc)}
        report["schaledb"] = schale_info

        try:
            kivo_task = self._kick_kivo_refresh(force=force)
        except TypeError:
            kivo_task = self._kick_kivo_refresh()
        report["kivo"] = {
            "started": kivo_task is not None,
            "note": "" if kivo_task is not None else "当前无可用事件循环，未启动后台同步",
        }

        if not self._review_cfg().get("enable", True):
            report["review"] = {"started": False, "note": "测评卡功能已在配置中关闭"}
        else:
            try:
                rev_task = self._kick_review_sync(force=force)
            except TypeError:
                rev_task = self._kick_review_sync()
            report["review"] = {
                "started": rev_task is not None,
                "note": "" if rev_task is not None else "当前无可用事件循环或已跳过",
            }

        card_started = False
        if schale_info.get("changed") and self._card_cfg().get("prebuild", True):
            card_started = self._kick_card_prebuild(force=False, delay=0.5) is not None
        report["card_prebuild_started"] = card_started
        return report

    async def _card_store_status(self) -> dict:
        await self._ensure_ready()
        inc_rev = self._include_review_for_card()
        try:
            from .sources import card as card_src

            res = await asyncio.to_thread(
                card_src.card_store_status,
                self.data_dir,
                include_review=inc_rev,
            )
            res = dict(res)
            res["running"] = bool(self._card_task is not None and not self._card_task.done())
            return res
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"读取卡片库状态失败：{exc}"}

    async def _student_card(
        self,
        keyword: str,
        *,
        include_review: bool | None = None,
        force: bool = False,
    ) -> dict:
        """生成角色高清综合卡片 PNG（放进线程避免阻塞事件循环）。"""
        await self._ensure_ready()
        if include_review is None:
            include_review = self._include_review_for_card()
        try:
            from .sources import card as card_src

            return await asyncio.to_thread(
                card_src.render_student_card,
                self.data_dir,
                keyword,
                font_dir=self.font_dir,
                include_review=bool(include_review),
                force=bool(force),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[ba_wiki] 综合卡片生成失败: {exc}")
            return {"ok": False, "reason": f"卡片生成失败：{exc}"}

    async def _stats(self, keyword: str, *, level: int = 90, star: int = 5,
                     equip_tier: int = 0, equip_tiers: str = "", favorite_item: bool = True,
                     weapon_level: int | None = None, ue_tier: int = 0, potential: str = "",
                     bond_level: int = 50, skill_level: int = 10, mode: str = "both") -> dict:
        """面板查询：等级/星级/装备/专武/能力解放/局外局内切换都走这里。"""
        await self._ensure_ready()
        try:
            return await asyncio.to_thread(
                tools_layer.build_stats_payload, self.data_dir, keyword,
                level=level, star=star, equip_tier=equip_tier, equip_tiers=equip_tiers,
                favorite_item=favorite_item, weapon_level=weapon_level, ue_tier=ue_tier,
                potential=potential, bond_level=bond_level, skill_level=skill_level,
                mode=mode,
            )
        except FileNotFoundError:
            return {"ok": False, "reason": "本地数据缺失且下载失败，请检查服务器能否访问 schaledb.com"}
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[ba_wiki] 面板查询失败: {exc}")
            return {"ok": False, "reason": f"查询出错：{exc}"}

    # ------------------------------------------------------------ B/C/D 组百科查询
    async def _wiki_student_info(
        self,
        keyword: str,
        section: str = "profile",
        *,
        level: int = 90,
        star: int = 5,
    ) -> dict:
        await self._ensure_ready()
        try:
            from .sources import wiki_queries as wq

            sec = str(section or "profile").strip().lower()
            if sec == "profile":
                return await asyncio.to_thread(wq.student_profile, self.data_dir, keyword)
            if sec == "gifts":
                return await asyncio.to_thread(wq.student_gifts, self.data_dir, keyword)
            if sec == "materials":
                return await asyncio.to_thread(wq.student_materials, self.data_dir, keyword)
            if sec == "farm":
                return await asyncio.to_thread(wq.student_farm_stages, self.data_dir, keyword)
            if sec == "summons":
                return await asyncio.to_thread(
                    wq.student_summons, self.data_dir, keyword, level=level, star=star
                )
            return {
                "ok": False,
                "reason": f"不支持的分区：{section}（可选 profile / gifts / materials / farm / summons）",
            }
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[ba_wiki] 角色扩展查询({section})失败: {exc}")
            return {"ok": False, "reason": f"查询出错：{exc}"}

    async def _wiki_birthdays(self, days: int = 14) -> dict:
        await self._ensure_ready()
        try:
            from .sources import wiki_queries as wq

            return await asyncio.to_thread(wq.upcoming_birthdays, self.data_dir, days=days)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"生日查询出错：{exc}"}

    async def _wiki_boss(self, keyword: str) -> dict:
        await self._ensure_ready()
        try:
            from .sources import wiki_queries as wq

            return await asyncio.to_thread(wq.query_boss, self.data_dir, keyword)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"Boss 查询出错：{exc}"}

    async def _wiki_schedule(self, server: str = "国服") -> dict:
        await self._ensure_ready()
        try:
            from .sources import wiki_queries as wq

            return await asyncio.to_thread(
                wq.current_schedule, self.data_dir, server=server, arona_mod=arona
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"日程查询出错：{exc}"}

    async def _wiki_filter(self, **kwargs) -> dict:
        await self._ensure_ready()
        try:
            from .sources import wiki_queries as wq

            return await asyncio.to_thread(wq.filter_students, self.data_dir, **kwargs)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"图鉴筛选出错：{exc}"}

    async def _wiki_compare(self, student_a: str, student_b: str, **stats_opts) -> dict:
        await self._ensure_ready()
        try:
            from .sources import wiki_queries as wq

            return await asyncio.to_thread(
                wq.compare_students, self.data_dir, student_a, student_b, **stats_opts
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"面板对比出错：{exc}"}

    async def _resolve_student(self, keyword: str) -> tuple[dict | None, str | None]:
        """解析学生名。命中返回 (学生, None)，未命中返回 (None, 给用户的话)。"""
        res = await asyncio.to_thread(directory.resolve, self.data_dir, keyword)
        if res.get("ok"):
            return res["matches"][0], None
        return None, render.resolve_failed(res.get("kind"), res.get("suggest"))

    def _name_of(self, cid) -> str:
        return directory.display_name(self.data_dir, cid)

    # ------------------------------------------------------------ 大决战 / 总力战 / 玩家
    async def _raid_team(self, server: int, season: int | None, top: int, tier: int) -> dict:
        await self._ensure_ready()
        try:
            return await asyncio.to_thread(
                arona.rank_players, server, season, tier, top, self.data_dir
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": str(exc)}

    async def _total_assault(self, server: int, season: int | None, top: int, tier: int) -> dict:
        await self._ensure_ready()
        try:
            return await asyncio.to_thread(
                arona.raid_summary, server, season, tier, top, self.data_dir
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": str(exc)}

    async def _player_info(self, friend_code: str, server: int, *, include_history: bool = False) -> dict:
        """查玩家档案与助战（唯一主调 /api/friends/find；绝不盲发第二枪 findRank 浪费额度）。"""
        await self._ensure_ready()
        try:
            detail_res = await asyncio.to_thread(arona.player_detail, friend_code, server, self.data_dir)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if arona.is_quota_error(msg):
                return {
                    "ok": False,
                    "quota_exhausted": True,
                    "stop_retry": True,
                    "reason": f"什亭之匣令牌额度暂时用尽（4003），请稍后再试：{msg}",
                }
            if arona.is_fatal_auth_error(msg):
                return {"ok": False, "stop_retry": True, "reason": msg}
            if any(k in msg for k in ("好友码", "3025", "未收录", "未找到")):
                msg = (
                    "未查到该好友码：请核对好友码（字母数字串，如 7 位 abcd123）与区服"
                    "（国服与 B服已自动合并识别，无需重复查）。"
                )
            return {"ok": False, "stop_retry": True, "reason": msg}

        if not isinstance(detail_res, dict) or not detail_res.get("ok"):
            reason = (detail_res or {}).get("reason") if isinstance(detail_res, dict) else "玩家查询失败"
            return {"ok": False, "stop_retry": True, "reason": str(reason or "玩家查询失败")}

        out = dict(detail_res)
        if include_history and arona.quota_cooldown_remaining() == 0:
            try:
                hist = await asyncio.to_thread(
                    arona.player_raid_history,
                    out.get("friend_code") or friend_code,
                    int(out.get("server_id") or server),
                    3,
                    self.data_dir,
                )
                if isinstance(hist, dict) and hist.get("ok") and hist.get("records"):
                    out["raid_history"] = hist["records"]
            except Exception:  # noqa: BLE001
                pass
        return out

    async def _refresh_friend(self, friend_code: str, server: int) -> dict:
        await self._ensure_ready()
        try:
            return await asyncio.to_thread(arona.refresh_friend, friend_code, server, self.data_dir)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if arona.is_quota_error(msg):
                return {
                    "ok": False,
                    "quota_exhausted": True,
                    "stop_retry": True,
                    "reason": f"什亭之匣令牌额度暂时用尽（4003），请稍后再试：{msg}",
                }
            if arona.is_fatal_auth_error(msg):
                return {"ok": False, "stop_retry": True, "reason": msg}
            if any(k in msg for k in ("好友码", "3025", "未收录", "未找到")):
                msg = (
                    "好友码或区服不对，请核对好友码（字母数字串，如 7 位 abcd123）与区服"
                    "（国服与 B服已自动合并识别）。"
                )
            return {"ok": False, "stop_retry": True, "reason": msg}

    # ------------------------------------------------------------ 助战分页
    async def _assist_page(self, st: dict, page: int) -> tuple[dict, dict]:
        """按已有状态取指定页，返回 (结果, 新状态)。"""
        f = st.get("filters") or {}
        kwargs: dict = {}
        mf = f.get("max_friend_count")
        if mf:
            kwargs["max_friend_count"] = int(mf)
        if st.get("echelon_type") is not None:
            kwargs["echelon_type"] = int(st["echelon_type"])
        try:
            res = await asyncio.to_thread(
                arona.assist_players,
                st.get("server", 1), st.get("sid"), page, arona.ASSIST_PAGE_SIZE,
                f.get("min_star"), f.get("min_level"),
                f.get("min_weapon_star"), f.get("min_ex_level"),
                self.data_dir,
                **kwargs,
            )
        except TypeError:
            if not kwargs:
                raise
            res = await asyncio.to_thread(
                arona.assist_players,
                st.get("server", 1), st.get("sid"), page, arona.ASSIST_PAGE_SIZE,
                f.get("min_star"), f.get("min_level"),
                f.get("min_weapon_star"), f.get("min_ex_level"),
                self.data_dir,
            )
        res["student_name"] = st.get("name")
        new_st = {**st, "page": page,
                  "total_pages": int(res.get("total_pages") or 1)}
        return res, new_st

    # ------------------------------------------------------------ 规范化指令组（/ba）
    async def _dispatch_subcommand(
        self,
        event: AstrMessageEvent,
        canonical: str,
        *,
        aliases: set[str] | frozenset[str] | None = None,
        preserve_aliases: set[str] | frozenset[str] | None = None,
        admin_only: bool = False,
    ):
        """统一子指令分发胶水：剥离组名与触发词，转交 commands.handle_ba 并截断 LLM。"""
        event._ba_wiki_handled = True
        if admin_only and not commands.is_event_admin(event):
            yield event.plain_result(render.admin_only(canonical))
            stop_fn = getattr(event, "stop_event", None)
            if callable(stop_fn):
                stop_fn()
            return
        cmd_text = _extract_subcommand_args(
            getattr(event, "message_str", ""),
            canonical,
            aliases=aliases,
            preserve_aliases=preserve_aliases,
        )
        async for result in commands.handle_ba(
            self, event, text_override=cmd_text, admin_verified=admin_only
        ):
            yield result
        stop_fn = getattr(event, "stop_event", None)
        if callable(stop_fn):
            stop_fn()

    async def ba_cmd(self, event: AstrMessageEvent):
        """查询 BA 角色技能数值，用法：/ba 若藻 ns"""
        # 兼容内部与离线测试的直调入口（不挂 @filter.command("ba")，避免与 command_group("ba") 冲突）
        event._ba_wiki_handled = True
        async for result in commands.handle_ba(self, event):
            yield result
        stop_fn = getattr(event, "stop_event", None)
        if callable(stop_fn):
            stop_fn()

    @filter.command_group("ba")
    def ba_group(self):
        """蔚蓝档案（Blue Archive）全能数值、图鉴卡片、榜单助战与维护指令组"""

    # ---- 所有人可用查询指令（23 条单层子指令） ----

    @ba_group.command("技能", alias={"skill", "skills"})
    async def ba_skill(self, event: AstrMessageEvent):
        """查询角色全部技能概览或指定槽位（EX/NS/PS/SUB/WP）逐级数值"""
        async for result in self._dispatch_subcommand(
            event, "技能", aliases={"skill", "skills"}
        ):
            yield result

    @ba_group.command("面板", alias={"局外面板", "局内面板", "属性", "数值", "stats", "stat"})
    async def ba_stats(self, event: AstrMessageEvent):
        """查询角色局外（大厅）与局内（战斗）双面板数值，支持局外面板/局内面板别名与自定义练度"""
        async for result in self._dispatch_subcommand(
            event,
            "面板",
            aliases={"局外面板", "局内面板", "属性", "数值", "stats", "stat"},
            preserve_aliases={"局外面板", "局内面板"},
        ):
            yield result

    @ba_group.command("卡片", alias={"图鉴", "card"})
    async def ba_card(self, event: AstrMessageEvent):
        """生成并发送角色高清综合卡片长图（含测评卡、养成材料、设计图与完整技能）"""
        async for result in self._dispatch_subcommand(
            event, "卡片", aliases={"图鉴", "card"}
        ):
            yield result

    @ba_group.command("测评", alias={"评测", "评价", "角评", "强度", "review"})
    async def ba_review(self, event: AstrMessageEvent):
        """查询角色测评卡（强度评级、就业场合与抽取建议）"""
        async for result in self._dispatch_subcommand(
            event, "测评", aliases={"评测", "评价", "角评", "强度", "review"}
        ):
            yield result

    @ba_group.command("档案", alias={"资料", "profile"})
    async def ba_profile(self, event: AstrMessageEvent):
        """查询角色档案、CV、原画、实装日期、专武与互动家具"""
        async for result in self._dispatch_subcommand(
            event, "档案", aliases={"资料", "profile"}
        ):
            yield result

    @ba_group.command("礼物", alias={"好感礼物", "送礼", "gift", "gifts"})
    async def ba_gifts(self, event: AstrMessageEvent):
        """查询角色喜好的羁绊礼物与加分档位"""
        async for result in self._dispatch_subcommand(
            event, "礼物", aliases={"好感礼物", "送礼", "gift", "gifts"}
        ):
            yield result

    @ba_group.command("材料", alias={"养成", "素材", "material", "materials"})
    async def ba_materials(self, event: AstrMessageEvent):
        """查询角色技能、能力解放与三槽装备设计图拉满养成材料汇总"""
        async for result in self._dispatch_subcommand(
            event, "材料", aliases={"养成", "素材", "material", "materials"}
        ):
            yield result

    @ba_group.command("碎片", alias={"神名文字", "困难本", "farm"})
    async def ba_farm(self, event: AstrMessageEvent):
        """查询角色神名文字（碎片）困难本掉落关卡与获取途径"""
        async for result in self._dispatch_subcommand(
            event, "碎片", aliases={"神名文字", "困难本", "farm"}
        ):
            yield result

    @ba_group.command("召唤物", alias={"summon", "summons"})
    async def ba_summons(self, event: AstrMessageEvent):
        """查询角色召唤物与战术支援载具属性及技能"""
        async for result in self._dispatch_subcommand(
            event, "召唤物", aliases={"summon", "summons"}
        ):
            yield result

    @ba_group.command("生日", alias={"birthday", "birthdays"})
    async def ba_birthdays(self, event: AstrMessageEvent):
        """查询今天及未来指定天数内过生日的学生列表"""
        async for result in self._dispatch_subcommand(
            event, "生日", aliases={"birthday", "birthdays"}
        ):
            yield result

    @ba_group.command("总力战", alias={"总力", "total", "ta"})
    async def ba_total_assault(self, event: AstrMessageEvent):
        """查询总力战当期或指定期数 Boss、档线、各难度通关人数与榜首配队"""
        async for result in self._dispatch_subcommand(
            event, "总力战", aliases={"总力", "total", "ta"}
        ):
            yield result

    @ba_group.command("大决战", alias={"榜单", "raid"})
    async def ba_raid(self, event: AstrMessageEvent):
        """查询大决战档线与各护甲榜首真实配队"""
        async for result in self._dispatch_subcommand(
            event, "大决战", aliases={"榜单", "raid"}
        ):
            yield result

    @ba_group.command("借", alias={"助战", "assist"})
    async def ba_assist(self, event: AstrMessageEvent):
        """按区服、玩法类型、练度与好友数上限查询助战好友码"""
        async for result in self._dispatch_subcommand(
            event, "借", aliases={"助战", "assist"}
        ):
            yield result

    @ba_group.command("下页", alias={"下一页", "next"})
    async def ba_next_page(self, event: AstrMessageEvent):
        """助战查询结果翻到下一页"""
        async for result in self._dispatch_subcommand(
            event, "下页", aliases={"下一页", "next"}
        ):
            yield result

    @ba_group.command("上页", alias={"上一页", "prev"})
    async def ba_prev_page(self, event: AstrMessageEvent):
        """助战查询结果翻到上一页"""
        async for result in self._dispatch_subcommand(
            event, "上页", aliases={"上一页", "prev"}
        ):
            yield result

    @ba_group.command("查玩家", alias={"玩家", "player"})
    async def ba_player(self, event: AstrMessageEvent):
        """按好友码与区服查询玩家档案、助战位与最新排名"""
        async for result in self._dispatch_subcommand(
            event, "查玩家", aliases={"玩家", "player"}
        ):
            yield result

    @ba_group.command("刷新好友码", alias={"刷新玩家", "refresh"})
    async def ba_refresh_friend(self, event: AstrMessageEvent):
        """向什亭之匣强制刷新指定好友码的最新档案与助战位"""
        async for result in self._dispatch_subcommand(
            event, "刷新好友码", aliases={"刷新玩家", "refresh"}
        ):
            yield result

    @ba_group.command("boss", alias={"首领"})
    async def ba_boss(self, event: AstrMessageEvent):
        """查询总力战、制约解除与综合战术测试 Boss 机制、攻防属性与技能"""
        async for result in self._dispatch_subcommand(
            event, "boss", aliases={"首领"}
        ):
            yield result

    @ba_group.command("日程", alias={"活动", "卡池", "schedule"})
    async def ba_schedule(self, event: AstrMessageEvent):
        """查询日服/国际服活动卡池与国服/B服赛期日程"""
        async for result in self._dispatch_subcommand(
            event, "日程", aliases={"活动", "卡池", "schedule"}
        ):
            yield result

    @ba_group.command("筛选", alias={"筛", "找学生", "filter"})
    async def ba_filter(self, event: AstrMessageEvent):
        """按攻击、护甲、职业、学院、地形适性与限定条件多维筛选学生"""
        async for result in self._dispatch_subcommand(
            event, "筛选", aliases={"筛", "找学生", "filter"}
        ):
            yield result

    @ba_group.command("对比", alias={"compare"})
    async def ba_compare(self, event: AstrMessageEvent):
        """同练度口径并排对比两名学生的局外与局内面板差异"""
        async for result in self._dispatch_subcommand(
            event, "对比", aliases={"compare"}
        ):
            yield result

    @ba_group.command("攻略", alias={"作业", "guide"})
    async def ba_guide(self, event: AstrMessageEvent):
        """搜索 B 站蔚蓝档案攻略与作业视频链接"""
        async for result in self._dispatch_subcommand(
            event, "攻略", aliases={"作业", "guide"}
        ):
            yield result

    @ba_group.command("帮助", alias={"help", "?"})
    async def ba_help(self, event: AstrMessageEvent):
        """查看蔚蓝档案插件完整指令用法、权限分级与免斜杠示例"""
        async for result in self._dispatch_subcommand(
            event, "帮助", aliases={"help", "?"}
        ):
            yield result

    # ---- 仅管理员可用维护指令（6 条；permission_type 必须在 command 上方外层！） ----

    @filter.permission_type(filter.PermissionType.ADMIN)
    @ba_group.command("字体", alias={"font", "字体修复"})
    async def ba_font(self, event: AstrMessageEvent):
        """[管理员] 检查或一键下载修复文本转图片与制卡所需 CJK 字体"""
        async for result in self._dispatch_subcommand(
            event,
            "字体",
            aliases={"font", "字体修复"},
            preserve_aliases={"字体修复"},
            admin_only=True,
        ):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @ba_group.command("卡片状态", alias={"card_status", "图鉴状态"})
    async def ba_card_status(self, event: AstrMessageEvent):
        """[管理员] 查看 SQLite 综合卡片库预生成就绪进度、排版版本、耗时与磁盘占用"""
        async for result in self._dispatch_subcommand(
            event,
            "卡片状态",
            aliases={"card_status", "图鉴状态"},
            admin_only=True,
        ):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @ba_group.command("卡片预生成", alias={"card_prebuild", "预生成卡片"})
    async def ba_card_prebuild(self, event: AstrMessageEvent):
        """[管理员] 手动触发或停止后台综合卡片增量/全量预构建任务"""
        async for result in self._dispatch_subcommand(
            event,
            "卡片预生成",
            aliases={"card_prebuild", "预生成卡片"},
            admin_only=True,
        ):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @ba_group.command("卡片重绘", alias={"重绘卡片", "card_rebuild"})
    async def ba_card_rebuild(self, event: AstrMessageEvent):
        """[管理员] 按角色名强制重绘单张高清综合卡片并更新 SQLite 索引"""
        async for result in self._dispatch_subcommand(
            event,
            "卡片重绘",
            aliases={"重绘卡片", "card_rebuild"},
            admin_only=True,
        ):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @ba_group.command("刷新数据", alias={"reload_data", "同步数据"})
    async def ba_refresh_data(self, event: AstrMessageEvent):
        """[管理员] 刷新 SchaleDB/kivo/测评卡上游数据源并清理进程内热缓存"""
        async for result in self._dispatch_subcommand(
            event,
            "刷新数据",
            aliases={"reload_data", "同步数据"},
            admin_only=True,
        ):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @ba_group.command("清缓存", alias={"清理缓存", "clear_cache"})
    async def ba_clear_cache(self, event: AstrMessageEvent):
        """[管理员] 清理进程内存、查询、活跃会话、卡片图标素材或测评卡本地图片缓存"""
        async for result in self._dispatch_subcommand(
            event,
            "清缓存",
            aliases={"清理缓存", "clear_cache"},
            admin_only=True,
        ):
            yield result

    # ------------------------------------------------------------ 低优先级兜底与免斜杠泛指令监听
    @filter.event_message_type(getattr(filter.EventMessageType, "ALL", None), priority=-10)
    async def fuzzy_listener(self, event: AstrMessageEvent):
        """/ba <角色> 简写兜底、免斜杠泛指令与助战玩法追问接续监听：命中截断 LLM（0 Token），未命中静默放行。"""
        if getattr(event, "_ba_wiki_handled", False):
            return
        is_stopped = getattr(event, "is_stopped", None)
        if callable(is_stopped) and is_stopped():
            return

        raw_obj_str = str(getattr(getattr(event, "message_obj", None), "message_str", "") or "").strip()
        text = (event.message_str or "").strip()
        if not text:
            return

        # 0) /ba <角色> [槽位] [等级] 默认技能查询兜底（priority=-10，保证全部 priority=0 子指令先执行）：
        #    AstrBot 的 @filter.command_group("ba") 函数体不会执行，这里只接管非子指令名的技能简写，
        #    并严格屏蔽所有已注册子指令头与别名，杜绝绕过管理员权限或复活 WebUI 已禁用子指令。
        woke = getattr(event, "is_at_or_wake_command", False)
        if callable(woke):
            woke = woke()
        has_cmd_prefix = bool(
            (raw_obj_str and raw_obj_str[0] in ("/", "!", "！"))
            or (text and text[0] in ("/", "!", "！"))
        )
        ba_candidate = text[1:].strip() if text[0] in ("/", "!", "！") else text
        m_ba = _BA_FALLBACK_RE.match(ba_candidate) if ba_candidate else None
        if m_ba and (woke or has_cmd_prefix):
            rest = m_ba.group(1).strip()
            first_tok = rest.split()[0].lower() if rest else ""
            if first_tok in REGISTERED_SUBCOMMAND_TOKENS:
                return
            if has_cmd_prefix or not self._fuzzy_cfg().get("enable", True):
                if rest:
                    umo_cmd = event.unified_msg_origin
                    pending_hit = commands.match_pending_reply(self, umo_cmd, rest)
                    if pending_hit is not None:
                        event._ba_wiki_handled = True
                        async for result in commands.execute_pending_reply(self, event, pending_hit):
                            yield result
                        stop_fn = getattr(event, "stop_event", None)
                        if callable(stop_fn):
                            stop_fn()
                        return
                    event._ba_wiki_handled = True
                    async for result in commands.handle_ba_skill_default(self, event, rest):
                        yield result
                    stop_fn = getattr(event, "stop_event", None)
                    if callable(stop_fn):
                        stop_fn()
                return

        if raw_obj_str and raw_obj_str[0] in ("/", "!", "！"):
            return
        if text[0] in ("/", "!", "！"):
            return

        # 1) 优先承接同会话未过期的追问回复（好友码区服 1~7 / 国际子服 1~5 / 助战区服与玩法 1~5 / 区服名）
        umo = event.unified_msg_origin
        pending_hit = commands.match_pending_reply(self, umo, text)
        if pending_hit is None and m_ba:
            pending_hit = commands.match_pending_reply(self, umo, m_ba.group(1).strip())
        if pending_hit is not None:
            event._ba_wiki_handled = True
            async for result in commands.execute_pending_reply(self, event, pending_hit):
                yield result
            stop_fn = getattr(event, "stop_event", None)
            if callable(stop_fn):
                stop_fn()
            return

        fcfg = self._fuzzy_cfg()
        if not fcfg.get("enable", True):
            return

        # 2) 群聊默认需 @机器人 或唤醒词；私聊始终直出
        if _is_group_chat(event) and fcfg.get("group_require_wake", True):
            if not woke:
                return

        has_page_state = self._state_get(umo) is not None
        allow_bare = bool(fcfg.get("bare_student", True))

        cmd_text = await asyncio.to_thread(
            fuzzy.parse_fuzzy,
            text,
            self.data_dir,
            has_page_state=has_page_state,
            allow_bare=allow_bare,
        )
        if not cmd_text:
            return

        event._ba_wiki_handled = True
        async for result in commands.handle_ba(self, event, text_override=cmd_text):
            yield result
        stop_fn = getattr(event, "stop_event", None)
        if callable(stop_fn):
            stop_fn()
