"""蔚蓝档案（BA）插件入口 —— 只做 AstrBot 胶水。

这一层只负责：
  1. 插件生命周期：数据目录、按节奏探测上游、翻页会话状态、绰号表模板、terminate 清理
  2. 工具接线：把工具函数的来源模块对齐到本模块（见下面的循环）
  3. 指令与泛指令接线：把 /ba 与免斜杠自然查询转给 commands.handle_ba

实现都在别处：
  工具定义 -> tools.py          /ba 分发 -> commands.py
  泛指令路由 -> fuzzy.py        名字解析 -> directory.py
  技能数值 -> skills.py         文本输出 -> render.py
  数据源 -> sources/            外部接口 -> clients/
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

from . import commands, directory, fuzzy, render, tools as tools_layer
from .clients import arona
from .sources import font as font_src
from .sources import kivo as kivo_src
from .sources import reviewcard as review_src
from .sources import schaledb

try:                                    # 插件页 / 字体接口用；老版本没有这个模块就降级
    from astrbot.api.web import json_response
except Exception:                       # noqa: BLE001
    json_response = None

PLUGIN_NAME = "astrbot_plugin_ba_wiki"
ASSIST_STATE_TTL = 600     # 翻页会话状态保留 10 分钟
PENDING_ASSIST_TTL = 180   # 助战玩法追问待确认状态保留 3 分钟

ALIAS_TEMPLATE = {
    "_说明": "别名表：键是群里的叫法，值是官方名（任意语言）/ 角色 ID / 显示名，例如 \"藻哥\": \"若藻\"。改完重载插件生效。",
}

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
    "0.9.0",
)
class BAWikiPlugin(tools_layer.BAToolsMixin, Star):
    # ------------------------------------------------------------ 初始化
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.context = context
        self.config = dict(config or {})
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
        self._lock = asyncio.Lock()
        self._kivo_task: asyncio.Task | None = None
        self._warm_task: asyncio.Task | None = None
        self._font_task: asyncio.Task | None = None
        self._review_task: asyncio.Task | None = None
        self._card_task: asyncio.Task | None = None
        self._card_stop: threading.Event | None = None
        self._card_pending_rerun = False
        self._review_checked_at = 0.0
        self._kivo_checked_at = 0.0
        self._assist_state: dict[str, dict] = {}   # 会话 UMO -> 翻页状态
        self._pending_assist: dict[str, dict] = {}  # 会话 UMO -> 助战玩法待确认状态
        self._ensure_alias_template()
        self._register_font_api()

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

    def _register_font_api(self) -> None:
        """给插件页「字体」标签注册两个接口；老版本 AstrBot 没有 register_web_api 就跳过。"""
        if json_response is None:
            return
        reg = getattr(self.context, "register_web_api", None)
        if not callable(reg):
            logger.info("[ba_wiki] 当前 AstrBot 不支持 register_web_api，跳过字体页接口")
            return
        try:
            reg(f"/{PLUGIN_NAME}/font/status", self.page_font_status, ["GET"], "字体状态")
            reg(f"/{PLUGIN_NAME}/font/download", self.page_font_download, ["POST"], "下载/修复字体")
            logger.info("[ba_wiki] 已注册字体页接口：font/status, font/download")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ba_wiki] 注册字体页接口失败: {exc}")

    async def page_font_status(self):
        return json_response(font_src.status(self.font_dir))

    async def page_font_download(self):
        res = await asyncio.to_thread(
            font_src.ensure,
            self.font_dir,
            True,
            logger.info,
            mirror_prefix=self._font_mirror_prefix(),
        )
        return json_response(res)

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

    # ------------------------------------------------------------ 助战玩法追问状态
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
                    "可在插件页「字体」里点按钮修复，或发 /ba 字体。详情：" + "; ".join(res.get("errors") or [])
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

    def _kick_kivo_refresh(self):
        """kivo 全量要一两分钟：后台刷新，刷完再把名字索引失效。

        最多每小时踢一次；kivo 自己按 24h 缓存判断要不要真的发请求。
        返回排入的任务（没排成就返回 None），测试里可以 await 它。
        """
        now = time.time()
        if now - self._kivo_checked_at < 3600:
            return self._kivo_task
        if self._kivo_task is not None and not self._kivo_task.done():
            return self._kivo_task

        async def _run() -> None:
            try:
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

    def _kick_review_sync(self):
        """测评卡索引按周刷新：后台抓 gamekee 各学园角评页（十几条请求，几秒）。"""
        if not self._review_cfg().get("enable", True):
            return None
        now = time.time()
        if now - self._review_checked_at < 3600:
            return self._review_task
        if self._review_task is not None and not self._review_task.done():
            return self._review_task

        async def _run() -> None:
            try:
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

        async def _run() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                if stop_ev.is_set():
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
                logger.info(
                    f"[ba_wiki] 综合卡片预构建完成：总计 {stats.get('total', 0)}，"
                    f"新生成 {stats.get('built', 0)}，跳过 {stats.get('skipped', 0)}，"
                    f"失败 {stats.get('failed', 0)}，耗时 {stats.get('elapsed_s', 0)}s"
                )
            except asyncio.CancelledError:
                stop_ev.set()
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[ba_wiki] 综合卡片后台预构建失败: {exc}")
            finally:
                if self._card_task is asyncio.current_task():
                    self._card_task = None
                if self._card_pending_rerun and not stop_ev.is_set():
                    self._card_pending_rerun = False
                    self._kick_card_prebuild(force=False, delay=0.5)

        try:
            self._card_task = asyncio.ensure_future(_run())
        except RuntimeError:
            self._card_task = None
        return self._card_task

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

    async def _player_info(self, friend_code: str, server: int) -> dict:
        await self._ensure_ready()
        detail_res: dict | None = None
        detail_err: str | None = None
        try:
            detail_res = await asyncio.to_thread(arona.player_detail, friend_code, server, self.data_dir)
        except Exception as exc:  # noqa: BLE001
            detail_err = str(exc)

        rank_res: dict | None = None
        rank_err: str | None = None
        try:
            rank_res = await asyncio.to_thread(arona.player_rank, friend_code, server, self.data_dir)
        except Exception as exc:  # noqa: BLE001
            rank_err = str(exc)

        if isinstance(detail_res, dict) and detail_res.get("ok"):
            out = dict(detail_res)
            if isinstance(rank_res, dict) and rank_res.get("ok"):
                out["rank_info"] = rank_res
            return out
        if isinstance(rank_res, dict) and rank_res.get("ok"):
            out = dict(rank_res)
            out["rank_info"] = rank_res
            return out
        msg = detail_err or rank_err or "玩家查询失败"
        if "好友码" in msg or "3025" in msg:
            msg = "好友码或区服不对，请核对好友码（字母数字串，如 7 位 abcd123）与区服。"
        return {"ok": False, "reason": msg}

    async def _refresh_friend(self, friend_code: str, server: int) -> dict:
        await self._ensure_ready()
        try:
            return await asyncio.to_thread(arona.refresh_friend, friend_code, server, self.data_dir)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "好友码" in msg or "3025" in msg:
                msg = "好友码或区服不对，请核对好友码（字母数字串，如 7 位 abcd123）与区服。"
            return {"ok": False, "reason": msg}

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

    # ------------------------------------------------------------ 手动指令
    @filter.command("ba")
    async def ba_cmd(self, event: AstrMessageEvent):
        """查询 BA 角色技能数值，用法：/ba 若藻 ns"""
        event._ba_wiki_handled = True
        async for result in commands.handle_ba(self, event):
            yield result
        stop_fn = getattr(event, "stop_event", None)
        if callable(stop_fn):
            stop_fn()

    # ------------------------------------------------------------ 免斜杠泛指令监听
    @filter.event_message_type(getattr(filter.EventMessageType, "ALL", None))
    async def fuzzy_listener(self, event: AstrMessageEvent):
        """免斜杠泛指令与助战玩法追问接续监听：命中即截断 LLM（0 Token），未命中静默放行。"""
        if getattr(event, "_ba_wiki_handled", False):
            return
        is_stopped = getattr(event, "is_stopped", None)
        if callable(is_stopped) and is_stopped():
            return

        raw_obj_str = str(getattr(getattr(event, "message_obj", None), "message_str", "") or "").strip()
        if raw_obj_str and raw_obj_str[0] in ("/", "!", "！"):
            return
        text = (event.message_str or "").strip()
        if not text or text[0] in ("/", "!", "！"):
            return

        # 1) 优先承接同会话未过期的「助战玩法类型」追问回复（1~5 或玩法名）
        umo = event.unified_msg_origin
        if self._pending_assist_get(umo) is not None:
            chosen_type = commands.parse_assist_type_reply(text)
            if chosen_type is not None:
                pending = self._pending_assist_pop(umo)
                if pending:
                    event._ba_wiki_handled = True
                    st = {**pending, "echelon_type": int(chosen_type), "page": 1, "total_pages": 1}
                    try:
                        res, new_st = await self._assist_page(st, 1)
                        self._state_set(umo, new_st)
                        yield event.plain_result(render.assist_page(res, arona.ASSIST_PAGE_SIZE))
                    except Exception as exc:  # noqa: BLE001
                        yield event.plain_result(f"查询失败：{exc}")
                    stop_fn = getattr(event, "stop_event", None)
                    if callable(stop_fn):
                        stop_fn()
                    return

        fcfg = self._fuzzy_cfg()
        if not fcfg.get("enable", True):
            return

        # 2) 群聊默认需 @机器人 或唤醒词；私聊始终直出
        if _is_group_chat(event) and fcfg.get("group_require_wake", True):
            woke = getattr(event, "is_at_or_wake_command", False)
            if callable(woke):
                woke = woke()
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
