"""蔚蓝档案（BA Wiki）系统运行监视与管理员运维控制台后端 Web API。

职责边界：
  - 统一注册与处理独立控制台（`pages/settings/`）所需的 18 条 HTTP 接口
    （保留全部既有 16 条 `panel/*` 与 `font/*` 路由 100% 向下兼容，新增
    `GET panel/monitor` 与 `POST panel/cache/clear`），在 `main.py` 中通过
    `panel_api.register_panel_apis(self)` 一行挂载；
  - 遵循 AstrBot 4.x `PluginViewPage` Bridge 响应契约：
      * 成功响应一律返回扁平 dict，**绝不在顶层放 `"data"` 键**（避免被 Bridge 误解包）；
      * 错误响应返回 `{"ok": False, "status": "error", "message": "..."}`；
  - 配置保存采用按组深合并（适配 `AstrBotConfig.save_config_async` / `save_config` 的顶层浅更新），
    并即时热刷新运行时配置（如 `font.mirror_prefix`）；
  - 严格安全脱敏与白名单文件访问：
      * arona.icu 状态与自检接口绝不回传任何明文 token、proxy key 或私密主机地址；
      * 磁盘缓存统计与清理严格按公开白名单目录/文件执行，绝不读取、列举或删除
        `arona_token.txt`、`arona_proxy.json` 或 `aliases.json`。
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import contextmanager
import contextvars
import inspect
import json
import os
import re
import time
from typing import Any, Callable
import urllib.parse

from astrbot.api import logger

from . import directory
from .clients import arona, bilibili
from .sources import card as card_src
from .sources import font as font_src
from .sources import kivo as kivo_src
from .sources import reviewcard as review_src
from .sources import schaledb

PLUGIN_NAME = "astrbot_plugin_ba_wiki"

ALIAS_TEMPLATE_COMMENT = (
    '别名表：键是群里的叫法，值是官方名（任意语言）/ 角色 ID / 显示名，例如 "藻哥": "若藻"。'
    "通过独立监控运维面板修改后实时生效，免重载。"
)

# ------------------------------------------------------------------ 面板配置白名单
SETTINGS_GROUPS: tuple[dict[str, Any], ...] = (
    {
        "key": "fuzzy",
        "title": "免斜杠泛指令查询",
        "hint": "无需记 /ba 前缀，直接发「若藻面板」「借水星野」「这期总力战」即可秒回（命中直接截断 LLM，零 Token 消耗；闲聊静默放行）。",
        "fields": (
            {
                "key": "enable",
                "type": "bool",
                "default": True,
                "label": "启用免斜杠泛指令查询",
                "hint": "关闭后仅响应 /ba 指令和 LLM 工具调用。",
            },
            {
                "key": "group_require_wake",
                "type": "bool",
                "default": True,
                "label": "群聊需 @机器人 或唤醒词才触发",
                "hint": "默认开启（群里需 @机器人 或带唤醒词才触发，防刷屏）；私聊始终免 @ 直出。",
            },
            {
                "key": "bare_student",
                "type": "bool",
                "default": True,
                "label": "直接发送学生名时输出综合卡片",
                "hint": "默认开启：发送纯角色名（如 @机器人 若藻 或私聊发 满（礼服））直接出高清综合卡片长图。",
            },
        ),
    },
    {
        "key": "assist",
        "title": "助战 / 好友码查询",
        "hint": "查询助战好友码时的默认筛选条件与玩法类型追问设置。",
        "fields": (
            {
                "key": "default_max_friends",
                "type": "int",
                "default": 45,
                "min": 0,
                "max": 50,
                "label": "默认好友数上限（≤ N）",
                "hint": "助战/好友码查询默认只显示好友数 ≤ 该值的玩家，避免查到满好友；填 0 表示默认不限（范围 0~50）。",
            },
            {
                "key": "ask_type_if_missing",
                "type": "bool",
                "default": True,
                "label": "未指定玩法类型时主动追问",
                "hint": "借学生未指明玩法类型时，主动追问要总力战/战术考试/无限制决战/占领战/全部；关掉则默认按总力战直接查。",
            },
        ),
    },
    {
        "key": "card",
        "title": "角色综合卡片（高清出图）",
        "hint": "发送角色名或 /ba 卡片 <角色> 时生成高清综合数据卡片长图（含档案、材料、装备设计图、完整技能、专武、礼物、家具等）。",
        "fields": (
            {
                "key": "include_review_card",
                "type": "bool",
                "default": True,
                "label": "卡片顶部自动拼接测评卡",
                "hint": "开启后若该角色有 gamekee 角评卡，会自动等宽拼接在综合卡片最上方；无测评卡的角色自动跳过。",
            },
            {
                "key": "prebuild",
                "type": "bool",
                "default": True,
                "label": "后台自动预生成全部角色成品卡片",
                "hint": "启动及上游数据（SchaleDB / kivo / 测评卡）更新后在后台按角色哈希增量预拼接并写入 SQLite 索引库（cards_index.db），命中时零计算秒发图。",
            },
        ),
    },
    {
        "key": "review",
        "title": "角色测评卡",
        "hint": "问「XX 值不值得抽 / 强不强」时发一张校委会攻略组做的角评卡。卡片来自 gamekee 碧蓝档案 wiki「角色评分」专栏。",
        "fields": (
            {
                "key": "enable",
                "type": "bool",
                "default": True,
                "label": "启用测评卡",
                "hint": "关掉后 /ba 测评 与 query_ba_review_card 工具都不可用。索引一周刷新一次。",
            },
        ),
    },
    {
        "key": "font",
        "title": "字体（文本转图片）",
        "hint": "中文变方块（□□□）是因为宿主机缺 CJK 字体。插件会自动下载校验，也可在「字体与诊断」标签里一键修复。",
        "fields": (
            {
                "key": "auto_download",
                "type": "bool",
                "default": True,
                "label": "启动时自动检查并补装字体",
                "hint": "开启后插件加载时会在后台检查 data/font.ttf 是否存在且字形完整，缺失才下载（约 19MB，不阻塞启动）。",
            },
            {
                "key": "mirror_prefix",
                "type": "string",
                "default": "",
                "max_length": 256,
                "placeholder": "https://ghfast.top（留空使用内置镜像）",
                "label": "下载加速前缀（可留空）",
                "hint": "留空按内置顺序尝试 ghfast.top → jsdelivr → raw.githubusercontent.com → github.com；自定义请填不带末尾斜杠的前缀。",
            },
        ),
    },
)

_GROUP_SCHEMA_MAP: dict[str, dict[str, dict[str, Any]]] = {
    g["key"]: {f["key"]: f for f in g["fields"]}
    for g in SETTINGS_GROUPS
}

_AUX_TABLE_FILES: tuple[str, ...] = (
    schaledb.EQUIP_FILE,
    schaledb.ITEMS_FILE,
    schaledb.FURNITURE_FILE,
    schaledb.STAGES_FILE,
    schaledb.RAIDS_FILE,
    schaledb.SUMMONS_FILE,
    schaledb.LOCALIZATION_FILE,
    schaledb.CONFIG_FILE,
)

# 公开 JSON 数据文件白名单（严禁包含 arona_token.txt / arona_proxy.json）
_PUBLIC_DATA_JSON_FILES: tuple[str, ...] = (
    schaledb.STUDENTS_FILE,
    schaledb.NAMES_FILE,
    schaledb.META_FILE,
    *_AUX_TABLE_FILES,
    kivo_src.CACHE_FILE,
    review_src.INDEX_FILE,
    directory.ALIAS_FILE,
)

_CLEAR_CACHE_TARGETS = ("memory", "query", "sessions", "card_assets", "review_images", "all")

# ------------------------------------------------------------------ 请求适配（单测友好）
_REQ_BODY_VAR: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "ba_wiki_panel_req_body", default=None
)
_REQ_QUERY_VAR: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "ba_wiki_panel_req_query", default=None
)


@contextmanager
def request_context(
    body: dict[str, Any] | None = None,
    query: dict[str, str] | None = None,
):
    """在单元测试中向零参 Web API handler 注入请求体/查询参数。"""
    tok_b = _REQ_BODY_VAR.set(body)
    tok_q = _REQ_QUERY_VAR.set(query)
    try:
        yield
    finally:
        _REQ_BODY_VAR.reset(tok_b)
        _REQ_QUERY_VAR.reset(tok_q)


async def _read_json_body() -> dict[str, Any]:
    """兼容 astrbot.api.web.request / quart.request / 测试注入的 JSON 读取器。"""
    override = _REQ_BODY_VAR.get()
    if override is not None:
        return dict(override) if isinstance(override, dict) else {}

    # 1) AstrBot 4.x 官方 web request
    try:
        from astrbot.api.web import request as web_request  # type: ignore

        if web_request is not None:
            fn = getattr(web_request, "json", None)
            if callable(fn):
                try:
                    raw = fn(default={})
                except TypeError:
                    raw = fn()
                if inspect.isawaitable(raw):
                    raw = await raw
                if isinstance(raw, dict):
                    return raw
    except Exception:  # noqa: BLE001
        pass

    # 2) 兼容旧版 Quart 请求对象
    try:
        from quart import request as quart_request  # type: ignore

        if quart_request is not None:
            fn = getattr(quart_request, "get_json", None)
            if callable(fn):
                raw = fn(silent=True)
                if inspect.isawaitable(raw):
                    raw = await raw
                if isinstance(raw, dict):
                    return raw
    except Exception:  # noqa: BLE001
        pass

    return {}


def _read_query(key: str, default: str = "") -> str:
    override = _REQ_QUERY_VAR.get()
    if override is not None:
        val = override.get(key)
        return str(val) if val is not None else default

    try:
        from astrbot.api.web import request as web_request  # type: ignore

        q = getattr(web_request, "query", None)
        if q is not None and hasattr(q, "get"):
            val = q.get(key)
            if val is not None:
                return str(val)
    except Exception:  # noqa: BLE001
        pass

    try:
        from quart import request as quart_request  # type: ignore

        args = getattr(quart_request, "args", None)
        if args is not None and hasattr(args, "get"):
            val = args.get(key)
            if val is not None:
                return str(val)
    except Exception:  # noqa: BLE001
        pass

    return default


# ------------------------------------------------------------------ 通用工具
def _error(message: str) -> dict[str, Any]:
    """AstrBot Bridge 规范错误响应：触发 apiGet/apiPost 自动 reject 并带出中文提示。"""
    return {"ok": False, "status": "error", "message": str(message or "请求失败")}


def _fmt_ts(ts: float | int | None) -> str:
    if not ts:
        return ""
    try:
        val = float(ts)
        if val <= 0:
            return ""
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(val))
    except Exception:  # noqa: BLE001
        return ""


def _fmt_duration(seconds: float | int | None) -> str:
    """将秒数格式化为简洁中文倒计时/运行时长。"""
    try:
        sec = max(0, int(round(float(seconds or 0))))
    except (TypeError, ValueError):
        return "0 秒"
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
    if hours > 0:
        return f"{hours} 小时 {mins} 分" if mins else f"{hours} 小时"
    if mins > 0:
        return f"{mins} 分 {secs} 秒" if secs else f"{mins} 分"
    return f"{secs} 秒"


def _task_running(task: Any) -> bool:
    if task is None:
        return False
    done_fn = getattr(task, "done", None)
    if callable(done_fn):
        try:
            return not bool(done_fn())
        except Exception:  # noqa: BLE001
            return False
    return False


def _read_plugin_meta() -> dict[str, str]:
    """轻量读取 metadata.yaml（纯标准库，不依赖 PyYAML）。"""
    meta = {
        "name": PLUGIN_NAME,
        "display_name": "蔚蓝档案数值查询",
        "version": "0.9.1",
    }
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "metadata.yaml")
    if not os.path.isfile(path):
        return meta
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or ":" not in s:
                    continue
                k, v = s.split(":", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k in meta and v:
                    meta[k] = v
    except OSError:
        pass
    return meta


def _write_json_atomic(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


# ------------------------------------------------------------------ 脱敏与安全校验
_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.I)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_SECRET_HEADER_RE = re.compile(
    r"(?:ba-token\s+\S+|x-proxy-key\s*[:=]\s*\S+|authorization\s*[:=]\s*\S+)",
    re.I,
)
_QQ_TOKEN_RE = re.compile(r"\b\d{5,15}:[A-Za-z0-9_\-]{4,}\b")


def _arona_mode_info(data_dir: str) -> dict[str, Any]:
    """返回 arona.icu 链路模式与多源池摘要（绝对脱敏，严禁含任何密钥/URL/主机）。"""
    pool_st = arona.proxy_pool_status(data_dir)
    if pool_st.get("mode") == "proxy":
        src_count = int(pool_st.get("source_count") or 0)
        strategy = str(pool_st.get("strategy") or "round_robin")
        strat_zh = "主备" if strategy == "failover" else "轮询"
        sources = list(pool_st.get("sources") or [])
        mode_label = f"中转池 {src_count} 源 ({strat_zh})" if src_count > 1 else "HTTPS 中转转发"
        return {
            "mode": "proxy",
            "mode_label": mode_label,
            "configured": True,
            "proxy_key_configured": any(bool(s.get("key_configured")) for s in sources),
            "using_test_token": False,
            "strategy": strategy,
            "source_count": src_count,
            "healthy_friends": int(pool_st.get("healthy_friends") or 0),
            "healthy_raid": int(pool_st.get("healthy_raid") or 0),
            "sources": sources,
        }

    _tok, is_test = arona._token(data_dir)
    if not is_test:
        token_file = os.path.join(data_dir, "arona_token.txt")
        source = "file" if os.path.isfile(token_file) else "env"
        return {
            "mode": "direct",
            "mode_label": "直连官方接口（已配置 Token）",
            "configured": True,
            "token_source": source,
            "using_test_token": False,
            "strategy": "direct",
            "source_count": 0,
            "healthy_friends": 0,
            "healthy_raid": 0,
            "sources": [],
        }

    return {
        "mode": "test_token",
        "mode_label": "直连官方接口（默认测试 Token）",
        "configured": False,
        "token_source": "test",
        "using_test_token": True,
        "strategy": "direct",
        "source_count": 0,
        "healthy_friends": 0,
        "healthy_raid": 0,
        "sources": [],
    }


def _collect_proxy_secrets(data_dir: str) -> list[str]:
    secrets: list[str] = []

    def _add_entry(url_val: Any, key_val: Any) -> None:
        url = str(url_val or "").strip().rstrip("/")
        key = str(key_val or "").strip()
        if url:
            secrets.append(url)
            try:
                parsed = urllib.parse.urlparse(url)
                if parsed.netloc:
                    secrets.append(parsed.netloc)
                if parsed.hostname:
                    secrets.append(parsed.hostname)
            except Exception:  # noqa: BLE001
                pass
        if key:
            secrets.append(key)

    pool = arona._proxy_pool(data_dir)
    for ep in pool.get("endpoints") or []:
        _add_entry(ep.get("url"), ep.get("key"))

    # 额外扫描原始 arona_proxy.json（覆盖被禁用的源，确保绝不漏脱敏）
    proxy_file = os.path.join(data_dir, arona.PROXY_FILE)
    if os.path.isfile(proxy_file):
        try:
            with open(proxy_file, encoding="utf-8") as f:
                raw_cfg = json.load(f)
            if isinstance(raw_cfg, list):
                for item in raw_cfg:
                    if isinstance(item, dict):
                        _add_entry(item.get("url"), item.get("key"))
            elif isinstance(raw_cfg, dict):
                if isinstance(raw_cfg.get("proxies"), list):
                    for item in raw_cfg["proxies"]:
                        if isinstance(item, dict):
                            _add_entry(item.get("url"), item.get("key"))
                if raw_cfg.get("url") or raw_cfg.get("key"):
                    _add_entry(raw_cfg.get("url"), raw_cfg.get("key"))
        except Exception:  # noqa: BLE001
            pass

    return secrets


def _sanitize_arona_error(err_text: str, data_dir: str) -> str:
    """清理 arona 连通报错中的任何私密主机、URL、IP、Token 与 Proxy Key。"""
    text = str(err_text or "连接失败").strip()

    secrets: list[str] = _collect_proxy_secrets(data_dir)

    tok, is_test = arona._token(data_dir)
    if tok and not is_test:
        secrets.append(tok)
        for part in tok.split(":"):
            if len(part) >= 4:
                secrets.append(part)

    env_tok = (os.environ.get("ARONA_TOKEN") or "").strip()
    if env_tok and env_tok != arona.TEST_TOKEN:
        secrets.append(env_tok)
        for part in env_tok.split(":"):
            if len(part) >= 4:
                secrets.append(part)

    tok_file = os.path.join(data_dir, "arona_token.txt")
    if os.path.isfile(tok_file):
        try:
            with open(tok_file, encoding="utf-8") as f:
                file_tok = f.read().strip()
            if file_tok and file_tok != arona.TEST_TOKEN:
                secrets.append(file_tok)
                for part in file_tok.split(":"):
                    if len(part) >= 4:
                        secrets.append(part)
        except OSError:
            pass

    for sec in sorted(set(s for s in secrets if s), key=len, reverse=True):
        text = text.replace(sec, "[已脱敏]")

    text = _SECRET_HEADER_RE.sub("[已脱敏]", text)
    text = _URL_RE.sub("[已脱敏地址]", text)
    text = _IPV4_RE.sub("[已脱敏主机]", text)
    text = _QQ_TOKEN_RE.sub("[已脱敏]", text)
    if len(text) > 220:
        text = text[:220] + "…"
    return text or "连通检测失败"


# ------------------------------------------------------------------ 面板核心服务
class PanelService:
    """独立监控运维控制台业务逻辑层（可脱离 Web 框架直接单测）。"""

    def __init__(self, plugin: Any):
        self.plugin = plugin
        self._font_lock = asyncio.Lock()
        self._review_lock = asyncio.Lock()
        self._schale_lock = asyncio.Lock()
        self._arona_last_check: dict[str, Any] | None = None
        self._ops_log: deque[dict[str, Any]] = deque(maxlen=50)

    def _record_log(self, action: str, summary: str, level: str = "info") -> None:
        now = time.time()
        self._ops_log.appendleft(
            {
                "ts": round(now, 3),
                "time": _fmt_ts(now),
                "level": level if level in ("info", "ok", "warn", "error") else "info",
                "action": str(action or ""),
                "summary": str(summary or ""),
            }
        )

    def _logs_snapshot(self) -> list[dict[str, Any]]:
        return list(self._ops_log)

    # ---------- 插件配置读取辅助 ----------
    def _config_obj(self) -> Any:
        cfg = getattr(self.plugin, "_plugin_config", None)
        if cfg is not None:
            return cfg
        return getattr(self.plugin, "config", None)

    def _raw_config_dict(self) -> dict[str, Any]:
        cfg = getattr(self.plugin, "config", None)
        return cfg if isinstance(cfg, dict) else {}

    def _group_values(self, group_key: str) -> dict[str, Any]:
        schema = _GROUP_SCHEMA_MAP[group_key]
        raw_group = self._raw_config_dict().get(group_key)
        raw_group = raw_group if isinstance(raw_group, dict) else {}
        out: dict[str, Any] = {}
        for fkey, spec in schema.items():
            default = spec["default"]
            val = raw_group.get(fkey, default)
            ftype = spec["type"]
            if ftype == "bool":
                out[fkey] = bool(val)
            elif ftype == "int":
                try:
                    n = int(val) if not isinstance(val, bool) else int(default)
                except (TypeError, ValueError):
                    n = int(default)
                out[fkey] = max(spec["min"], min(spec["max"], n))
            else:
                out[fkey] = str(val or "").strip()
        return out

    def _all_values(self) -> dict[str, dict[str, Any]]:
        return {g["key"]: self._group_values(g["key"]) for g in SETTINGS_GROUPS}

    def _include_review_for_card(self) -> bool:
        fn = getattr(self.plugin, "_include_review_for_card", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:  # noqa: BLE001
                pass
        vals = self._all_values()
        return bool(vals["card"]["include_review_card"] and vals["review"]["enable"])

    def _font_mirror_prefix(self) -> str:
        fn = getattr(self.plugin, "_font_mirror_prefix", None)
        if callable(fn):
            try:
                return str(fn() or "").strip()
            except Exception:  # noqa: BLE001
                pass
        return str(self._group_values("font").get("mirror_prefix") or "").strip()

    def _persisted_supported(self) -> bool:
        cfg = self._config_obj()
        return callable(getattr(cfg, "save_config_async", None)) or callable(
            getattr(cfg, "save_config", None)
        )

    def _uptime_info(self) -> tuple[int, str]:
        started = float(getattr(self.plugin, "_started_at", 0.0) or 0.0)
        if started <= 0:
            return 0, "—"
        up = max(0, int(time.time() - started))
        return up, _fmt_duration(up)

    # ---------- 遥测构建辅助 ----------
    def _schaledb_status_sync(self) -> dict[str, Any]:
        data_dir = str(self.plugin.data_dir)
        tel = schaledb.telemetry(data_dir)
        tables = []
        for t in tel["tables"]:
            tables.append(
                {
                    **t,
                    "updated_at": _fmt_ts(t.get("updated_ts")),
                    "next_refresh_at": _fmt_ts(t.get("next_refresh_ts")),
                    "expires_in_human": (
                        "已到期（按需刷新）"
                        if t.get("expired")
                        else (_fmt_duration(t.get("expires_in_s")) if t.get("next_refresh_ts") else "未同步")
                    ),
                }
            )

        return {
            "ready": bool(tel["ready"]),
            "student_count": int(tel["student_count"]),
            "langs_count": int(tel["langs_count"]),
            "tables_ready": int(tel["tables_ready"]),
            "tables_total": int(tel["tables_total"]),
            "aux_ready": int(tel["aux_ready"]),
            "aux_total": int(tel["aux_total"]),
            "tables": tables,
            "etag": tel["etag"],
            "updated_ts": float(tel["updated_ts"]),
            "updated_at": _fmt_ts(tel["updated_ts"]),
            "checked_ts": float(tel["checked_ts"]),
            "checked_at": _fmt_ts(tel["checked_ts"]),
            "check_interval_s": int(tel["check_interval_s"]),
            "max_age_s": int(tel["max_age_s"]),
            "next_probe_ts": float(tel["next_probe_ts"]),
            "next_probe_at": _fmt_ts(tel["next_probe_ts"]),
            "probe_in_s": int(tel["probe_in_s"]),
            "probe_in_human": (
                "已到期（下次查询/刷新触发）"
                if tel["probe_overdue"]
                else (_fmt_duration(tel["probe_in_s"]) if tel["next_probe_ts"] else "未探测")
            ),
            "probe_overdue": bool(tel["probe_overdue"]),
            "next_full_refresh_ts": float(tel["next_full_refresh_ts"]),
            "next_full_refresh_at": _fmt_ts(tel["next_full_refresh_ts"]),
            "full_refresh_in_s": int(tel["full_refresh_in_s"]),
            "full_refresh_in_human": (
                "已到期（下次查询/刷新触发）"
                if tel["full_refresh_overdue"]
                else (_fmt_duration(tel["full_refresh_in_s"]) if tel["next_full_refresh_ts"] else "未同步")
            ),
            "full_refresh_overdue": bool(tel["full_refresh_overdue"]),
            "total_size_bytes": int(tel["total_size_bytes"]),
            "total_size_mb": float(tel["total_size_mb"]),
            "mem_cache_entries": int(tel["mem_cache_entries"]),
        }

    def _kivo_status_sync(self) -> dict[str, Any]:
        data_dir = str(self.plugin.data_dir)
        tel = kivo_src.telemetry(data_dir)
        return {
            "exists": bool(tel["exists"]),
            "ready": bool(tel["ready"]),
            "record_count": int(tel["record_count"]),
            "schale_id_covered": int(tel["schale_id_covered"]),
            "fetched_ts": float(tel["fetched_ts"]),
            "updated_at": _fmt_ts(tel["fetched_ts"]),
            "ttl_s": int(tel["ttl_s"]),
            "next_refresh_ts": float(tel["next_refresh_ts"]),
            "next_refresh_at": _fmt_ts(tel["next_refresh_ts"]),
            "expires_in_s": int(tel["expires_in_s"]),
            "expires_in_human": (
                "已到期（下次查询/刷新触发）"
                if tel["expired"]
                else (_fmt_duration(tel["expires_in_s"]) if tel["next_refresh_ts"] else "未同步")
            ),
            "expired": bool(tel["expired"]),
            "file_size_bytes": int(tel["file_size_bytes"]),
            "file_size_kb": float(tel["file_size_kb"]),
            "file_size_mb": float(tel["file_size_mb"]),
            "mem_cache_entries": int(tel["mem_cache_entries"]),
            "running": _task_running(getattr(self.plugin, "_kivo_task", None)),
        }

    def _review_status_sync(self) -> dict[str, Any]:
        data_dir = str(self.plugin.data_dir)
        tel = review_src.telemetry(data_dir)
        enabled = bool(self._group_values("review").get("enable", True))
        return {
            "enabled": enabled,
            "exists": bool(tel["exists"]),
            "ready": bool(tel["ready"]),
            "card_count": int(tel["card_count"]),
            "article_count": int(tel["article_count"]),
            "version_dist": dict(tel["version_dist"]),
            "updated_ts": float(tel["updated_ts"]),
            "updated_at": _fmt_ts(tel["updated_ts"]),
            "ttl_s": int(tel["ttl_s"]),
            "next_refresh_ts": float(tel["next_refresh_ts"]),
            "next_refresh_at": _fmt_ts(tel["next_refresh_ts"]),
            "expires_in_s": int(tel["expires_in_s"]),
            "expires_in_human": (
                "已在设置中关闭"
                if not enabled
                else (
                    "已到期（下次查询/刷新触发）"
                    if tel["expired"]
                    else (_fmt_duration(tel["expires_in_s"]) if tel["next_refresh_ts"] else "未索引")
                )
            ),
            "expired": bool(tel["expired"]),
            "index_size_bytes": int(tel["index_size_bytes"]),
            "index_size_kb": float(tel["index_size_kb"]),
            "cached_image_count": int(tel["cached_image_count"]),
            "cached_image_bytes": int(tel["cached_image_bytes"]),
            "cached_image_size_mb": float(tel["cached_image_size_mb"]),
            "running": _task_running(getattr(self.plugin, "_review_task", None)) or self._review_lock.locked(),
        }

    def _arona_status_sync(self) -> dict[str, Any]:
        info = _arona_mode_info(str(self.plugin.data_dir))
        cstats = arona.cache_stats()
        info["last_check"] = dict(self._arona_last_check) if self._arona_last_check else None
        info["cache"] = {
            "api_entries": int(cstats["api_entries"]),
            "api_max": int(cstats["api_max"]),
            "api_ttl_s": int(cstats["api_ttl_s"]),
            "assist_entries": int(cstats["assist_entries"]),
            "assist_max": int(cstats["assist_max"]),
            "assist_ttl_s": int(cstats["assist_ttl_s"]),
            "total_entries": int(cstats["total_entries"]),
            "last_call_ts": float(cstats["last_call_ts"]),
            "last_call_at": _fmt_ts(cstats["last_call_ts"]),
            "quota_cooldown_by_domain": dict(cstats.get("quota_cooldown_by_domain") or {}),
            "source_cooldowns_active": int(cstats.get("source_cooldowns_active") or 0),
        }
        return info

    def _bilibili_status_sync(self) -> dict[str, Any]:
        st = bilibili.cache_stats()
        return {
            "ready": True,
            "cache_entries": int(st["entries"]),
            "cache_max": int(st["max"]),
            "cache_ttl_s": int(st["ttl_s"]),
        }

    def _font_status_sync(self) -> dict[str, Any]:
        font_dir = str(self.plugin.font_dir)
        res = font_src.status(font_dir)
        out = dict(res)
        files = out.get("files") if isinstance(out.get("files"), dict) else {}
        total_bytes = 0
        missing_count = 0
        ready_files = 0
        check_len = len([c for c in getattr(font_src, "CHECK_CHARS", "") if not c.isspace()])
        for fname, finfo in files.items():
            fp = os.path.join(font_dir, fname)
            if os.path.isfile(fp):
                try:
                    total_bytes += os.path.getsize(fp)
                except OSError:
                    pass
            if isinstance(finfo, dict):
                if finfo.get("ok"):
                    ready_files += 1
                mc = str(finfo.get("missing_chars") or "")
                if not finfo.get("exists"):
                    missing_count += check_len
                elif mc and mc != "无":
                    missing_count += len(mc)

        out["total_size_bytes"] = total_bytes
        out["total_size_mb"] = round(total_bytes / (1024 * 1024), 2)
        out["missing_count"] = missing_count
        out["ready_files"] = ready_files
        out["total_files"] = len(files) or len(getattr(font_src, "TARGETS", {}))
        out["mirror_prefix"] = self._font_mirror_prefix()
        out["auto_download"] = bool(self._group_values("font").get("auto_download", True))
        out["running"] = _task_running(getattr(self.plugin, "_font_task", None)) or self._font_lock.locked()
        return out

    def _build_schedules(
        self,
        schale: dict[str, Any],
        kivo_st: dict[str, Any],
        rev_st: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        now = time.time()
        items: list[dict[str, Any]] = []

        def _add(
            key: str,
            source: str,
            label: str,
            interval_label: str,
            interval_s: int,
            last_ts: float,
            next_ts: float,
            enabled: bool = True,
        ) -> None:
            if not enabled:
                items.append(
                    {
                        "key": key,
                        "source": source,
                        "label": label,
                        "interval_label": interval_label,
                        "interval_s": interval_s,
                        "enabled": False,
                        "last_ts": last_ts,
                        "last_at": _fmt_ts(last_ts),
                        "next_ts": 0.0,
                        "next_at": "",
                        "in_s": 0,
                        "in_human": "已关闭",
                        "overdue": False,
                    }
                )
                return
            in_s = max(0, int(next_ts - now)) if next_ts > 0 else 0
            overdue = bool(next_ts > 0 and now >= next_ts)
            items.append(
                {
                    "key": key,
                    "source": source,
                    "label": label,
                    "interval_label": interval_label,
                    "interval_s": interval_s,
                    "enabled": True,
                    "last_ts": last_ts,
                    "last_at": _fmt_ts(last_ts),
                    "next_ts": next_ts,
                    "next_at": _fmt_ts(next_ts),
                    "in_s": in_s,
                    "in_human": (
                        "已到期（下次查询/刷新触发）"
                        if overdue
                        else (_fmt_duration(in_s) if next_ts > 0 else "待首次同步")
                    ),
                    "overdue": overdue,
                }
            )

        _add(
            "schaledb_probe",
            "schaledb",
            "SchaleDB ETag 条件探测",
            f"每 {_fmt_duration(schale.get('check_interval_s', 3600))}",
            int(schale.get("check_interval_s") or 3600),
            float(schale.get("checked_ts") or 0.0),
            float(schale.get("next_probe_ts") or 0.0),
            enabled=True,
        )
        _add(
            "schaledb_full",
            "schaledb",
            "SchaleDB 全量兜底刷新",
            f"每 {_fmt_duration(schale.get('max_age_s', 7 * 86400))}",
            int(schale.get("max_age_s") or 7 * 86400),
            float(schale.get("updated_ts") or 0.0),
            float(schale.get("next_full_refresh_ts") or 0.0),
            enabled=True,
        )
        _add(
            "kivo_sync",
            "kivo",
            "kivo.wiki 译名与绰号缓存",
            f"每 {_fmt_duration(kivo_st.get('ttl_s', 86400))}",
            int(kivo_st.get("ttl_s") or 86400),
            float(kivo_st.get("fetched_ts") or 0.0),
            float(kivo_st.get("next_refresh_ts") or 0.0),
            enabled=True,
        )
        _add(
            "review_sync",
            "review",
            "gamekee 测评卡索引",
            f"每 {_fmt_duration(rev_st.get('ttl_s', 7 * 86400))}",
            int(rev_st.get("ttl_s") or 7 * 86400),
            float(rev_st.get("updated_ts") or 0.0),
            float(rev_st.get("next_refresh_ts") or 0.0),
            enabled=bool(rev_st.get("enabled", True)),
        )

        active = [x for x in items if x["enabled"] and x["next_ts"] > 0]
        if active:
            # 优先展示即将触发的最近一项（已到期的按最早到期排前）
            active.sort(key=lambda x: x["next_ts"])
            picked = active[0]
            next_auto = {
                "key": picked["key"],
                "source": picked["source"],
                "label": picked["label"],
                "interval_label": picked["interval_label"],
                "next_ts": picked["next_ts"],
                "next_at": picked["next_at"],
                "in_s": picked["in_s"],
                "in_human": picked["in_human"],
                "overdue": picked["overdue"],
                "schedule_note": "采用按需懒刷新机制：到期后将在下次查询、重载预热或手工刷新时触发更新。",
            }
        else:
            next_auto = {
                "key": "",
                "source": "",
                "label": "暂无已排程记录",
                "interval_label": "",
                "next_ts": 0.0,
                "next_at": "",
                "in_s": 0,
                "in_human": "待首次同步",
                "overdue": False,
                "schedule_note": "尚无已同步数据源，请先执行上游同步。",
            }
        return items, next_auto

    def _memory_caches_sync(self) -> tuple[list[dict[str, Any]], int]:
        data_dir = str(self.plugin.data_dir)
        sc_mem = schaledb.cache_stats()
        dir_mem = directory.cache_stats(data_dir)
        kv_mem = kivo_src.cache_stats()
        ar_mem = arona.cache_stats()
        bi_mem = bilibili.cache_stats()
        cd_mem = card_src.cache_stats()
        sess_fn = getattr(self.plugin, "session_cache_stats", None)
        if callable(sess_fn):
            sess = sess_fn()
        else:
            assist_n = len(getattr(self.plugin, "_assist_state", {}) or {})
            pending_n = len(getattr(self.plugin, "_pending_assist", {}) or {})
            pending_player_n = len(getattr(self.plugin, "_pending_player", {}) or {})
            sess = {
                "assist_sessions": assist_n,
                "assist_ttl_s": 600,
                "pending_assists": pending_n,
                "pending_players": pending_player_n,
                "pending_ttl_s": 180,
                "total": assist_n + pending_n + pending_player_n,
            }
        pending_total = int(sess.get("pending_assists") or 0) + int(sess.get("pending_players") or 0)

        rows: list[dict[str, Any]] = [
            {
                "key": "schaledb",
                "label": "SchaleDB 内存表",
                "entries": int(sc_mem["entries"]),
                "max": None,
                "ttl_s": None,
                "remaining_ttl_s": None,
                "clear_target": "memory",
                "note": "按文件 mtime+size 自动校验",
            },
            {
                "key": "directory",
                "label": "角色目录名称索引",
                "entries": int(dir_mem["entries"]),
                "max": None,
                "ttl_s": int(dir_mem["ttl_s"]),
                "remaining_ttl_s": int(dir_mem["remaining_ttl_s"]) if dir_mem["cached"] else 0,
                "clear_target": "memory",
                "note": (
                    f"已索引 {dir_mem['index_keys']} 个词条，剩余 {_fmt_duration(dir_mem['remaining_ttl_s'])}"
                    if dir_mem["cached"]
                    else "冷态（下次查询自动构建）"
                ),
            },
            {
                "key": "kivo",
                "label": "kivo.wiki 内存表",
                "entries": int(kv_mem["entries"]),
                "max": None,
                "ttl_s": None,
                "remaining_ttl_s": None,
                "clear_target": "memory",
                "note": "含 raw / by_schale_id / by_devname",
            },
            {
                "key": "arona_api",
                "label": "Arona 接口响应缓存",
                "entries": int(ar_mem["api_entries"]),
                "max": int(ar_mem["api_max"]),
                "ttl_s": int(ar_mem["api_ttl_s"]),
                "remaining_ttl_s": None,
                "clear_target": "query",
                "note": f"滑动 TTL {int(ar_mem['api_ttl_s']) // 60} 分钟（上限 {ar_mem['api_max']}）",
            },
            {
                "key": "arona_assist",
                "label": "Arona 助战结果缓存",
                "entries": int(ar_mem["assist_entries"]),
                "max": int(ar_mem["assist_max"]),
                "ttl_s": int(ar_mem["assist_ttl_s"]),
                "remaining_ttl_s": None,
                "clear_target": "query",
                "note": f"跨会话共享，滑动 TTL {int(ar_mem['assist_ttl_s']) // 60} 分钟",
            },
            {
                "key": "bilibili",
                "label": "B站攻略搜索缓存",
                "entries": int(bi_mem["entries"]),
                "max": int(bi_mem["max"]),
                "ttl_s": int(bi_mem["ttl_s"]),
                "remaining_ttl_s": None,
                "clear_target": "query",
                "note": f"TTL {int(bi_mem['ttl_s']) // 60} 分钟（上限 {bi_mem['max']}）",
            },
            {
                "key": "card_mem",
                "label": "综合卡片引擎内部缓存",
                "entries": int(cd_mem["total"]),
                "max": None,
                "ttl_s": None,
                "remaining_ttl_s": None,
                "clear_target": "memory",
                "note": (
                    f"JSON {cd_mem['json_mem']} / 上下文 {cd_mem['derived_ctx']} / "
                    f"字体 {cd_mem['font_path'] + cd_mem['font_sym']} / 失败退避 {cd_mem['failed_urls']}"
                ),
            },
            {
                "key": "sessions",
                "label": "活跃翻页与追问会话",
                "entries": int(sess["total"]),
                "max": None,
                "ttl_s": int(sess["assist_ttl_s"]),
                "remaining_ttl_s": None,
                "clear_target": "sessions",
                "note": (
                    f"翻页会话 {sess['assist_sessions']}（10m）/ "
                    f"待确认追问 {pending_total}（3m）"
                ),
            },
        ]
        total_entries = sum(int(r["entries"]) for r in rows)
        return rows, total_entries

    def _disk_caches_sync(
        self,
        cards_st: dict[str, Any] | None = None,
        review_st: dict[str, Any] | None = None,
        font_st: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], float]:
        data_dir = str(self.plugin.data_dir)
        font_dir = str(self.plugin.font_dir)

        # 1) cards_prebuilt/
        if cards_st and "prebuilt_size_bytes" in cards_st:
            pre_count = int(cards_st.get("prebuilt_file_count") or 0)
            pre_bytes = int(cards_st.get("prebuilt_size_bytes") or 0)
        else:
            pre_count, pre_bytes = card_src._scan_dir_files(card_src.prebuilt_dir(data_dir), suffix=".png")

        # 2) card_assets/
        if cards_st and "assets_size_bytes" in cards_st:
            asset_count = int(cards_st.get("assets_file_count") or 0)
            asset_bytes = int(cards_st.get("assets_size_bytes") or 0)
        else:
            asset_count, asset_bytes = card_src._scan_dir_files(card_src.assets_dir(data_dir))

        # 3) review_cards/
        if review_st and "cached_image_bytes" in review_st:
            rev_img_count = int(review_st.get("cached_image_count") or 0)
            rev_img_bytes = int(review_st.get("cached_image_bytes") or 0)
        else:
            rev_img_count, rev_img_bytes = card_src._scan_dir_files(review_src.image_dir(data_dir))

        # 4) cards_index.db (+WAL/SHM)
        db_bytes = card_src._db_total_bytes(data_dir)
        db_files = sum(
            1
            for suf in ("", "-wal", "-shm")
            if os.path.isfile(card_src.db_path(data_dir) + suf)
        )

        # 5) 严格白名单公开 JSON 数据文件（绝不触碰 arona_token.txt / arona_proxy.json）
        json_count = 0
        json_bytes = 0
        for fname in _PUBLIC_DATA_JSON_FILES:
            fp = os.path.join(data_dir, fname)
            if os.path.isfile(fp):
                try:
                    json_bytes += os.path.getsize(fp)
                    json_count += 1
                except OSError:
                    pass

        # 6) T2I CJK 字体文件
        if font_st and "total_size_bytes" in font_st:
            font_bytes = int(font_st.get("total_size_bytes") or 0)
            font_count = sum(
                1 for finfo in (font_st.get("files") or {}).values()
                if isinstance(finfo, dict) and finfo.get("exists")
            )
        else:
            font_count = 0
            font_bytes = 0
            for fname in getattr(font_src, "TARGETS", {}).keys():
                fp = os.path.join(font_dir, fname)
                if os.path.isfile(fp):
                    try:
                        font_bytes += os.path.getsize(fp)
                        font_count += 1
                    except OSError:
                        pass

        buckets = [
            {
                "key": "cards_prebuilt",
                "label": "综合卡片成品图 (cards_prebuilt/)",
                "file_count": pre_count,
                "size_bytes": pre_bytes,
                "size_mb": round(pre_bytes / (1024 * 1024), 2),
                "clearable": False,
                "clear_target": "",
                "note": "SQLite 索引直发成品图（支持重绘替换）",
            },
            {
                "key": "card_assets",
                "label": "卡片图标素材缓存 (card_assets/)",
                "file_count": asset_count,
                "size_bytes": asset_bytes,
                "size_mb": round(asset_bytes / (1024 * 1024), 2),
                "clearable": True,
                "clear_target": "card_assets",
                "note": "角色立绘/技能/道具图标缓存，清理后重绘时按需补下",
            },
            {
                "key": "review_cards",
                "label": "测评卡本地图片 (review_cards/)",
                "file_count": rev_img_count,
                "size_bytes": rev_img_bytes,
                "size_mb": round(rev_img_bytes / (1024 * 1024), 2),
                "clearable": True,
                "clear_target": "review_images",
                "note": "gamekee 角评长图本地副本，清理不删索引",
            },
            {
                "key": "cards_index_db",
                "label": "卡片 SQLite 索引库 (cards_index.db)",
                "file_count": db_files,
                "size_bytes": db_bytes,
                "size_mb": round(db_bytes / (1024 * 1024), 2),
                "clearable": False,
                "clear_target": "",
                "note": "含 WAL/SHM 日志文件",
            },
            {
                "key": "data_json",
                "label": "公开数据 JSON（SchaleDB / kivo / 索引）",
                "file_count": json_count,
                "size_bytes": json_bytes,
                "size_mb": round(json_bytes / (1024 * 1024), 2),
                "clearable": False,
                "clear_target": "",
                "note": "仅统计公开数据表与别名文件（排除任何凭据）",
            },
            {
                "key": "fonts",
                "label": "T2I CJK 字体文件",
                "file_count": font_count,
                "size_bytes": font_bytes,
                "size_mb": round(font_bytes / (1024 * 1024), 2),
                "clearable": False,
                "clear_target": "",
                "note": "位于 AstrBot data 目录（font.ttf / font-bold.ttf）",
            },
        ]
        total_bytes = sum(int(b["size_bytes"]) for b in buckets)
        return buckets, round(total_bytes / (1024 * 1024), 2)

    def _compute_streams_ready(
        self,
        schale: dict[str, Any],
        kivo_st: dict[str, Any],
        rev_st: dict[str, Any],
        arona_st: dict[str, Any],
        bili_st: dict[str, Any],
        font_st: dict[str, Any],
    ) -> tuple[int, int]:
        checks = [
            bool(schale.get("ready")),
            bool(kivo_st.get("ready")),
            bool(rev_st.get("ready")) or (not bool(rev_st.get("enabled", True))),
            bool(arona_st.get("configured")) or (arona_st.get("mode") == "test_token"),
            bool(bili_st.get("ready", True)),
            bool(font_st.get("ok")),
        ]
        return sum(1 for x in checks if x), len(checks)

    # ---------- 0. 监视大盘（Tab 1 首屏聚合快照） ----------
    async def get_monitor(self) -> dict[str, Any]:
        meta = _read_plugin_meta()
        now = time.time()
        uptime_s, uptime_human = self._uptime_info()

        sources = await self.sources_status()
        cards = await self.cards_status()
        aliases = await self.aliases_list()

        schale = sources["schaledb"]
        kivo_st = sources["kivo"]
        rev_st = sources["review"]
        arona_st = sources["arona"]
        bili_st = sources["bilibili"]
        font_st = sources["font"]

        mem_caches, mem_total = await asyncio.to_thread(self._memory_caches_sync)
        disk_caches, disk_total_mb = await asyncio.to_thread(
            self._disk_caches_sync, cards, rev_st, font_st
        )

        streams_ready = int(sources.get("streams_ready") or 0)
        streams_total = int(sources.get("streams_total") or 6)
        schedules = sources.get("schedules") or []
        next_auto = sources.get("next_auto_update") or {}

        disk_breakdown = {b["key"]: b["size_mb"] for b in disk_caches}

        # 结构化 6 条数据流监视列表（供大盘主表渲染）
        rev_ver_text = (
            " / ".join(f"{v}({c})" for v, c in (rev_st.get("version_dist") or {}).items())
            if rev_st.get("version_dist")
            else "—"
        )
        ar_last = arona_st.get("last_check")
        ar_cache = arona_st.get("cache") or {}
        if arona_st["mode"] == "proxy":
            ar_sc = int(arona_st.get("source_count") or 0)
            ar_hf = int(arona_st.get("healthy_friends") or 0)
            ar_hr = int(arona_st.get("healthy_raid") or 0)
            ar_strat_zh = "主备" if arona_st.get("strategy") == "failover" else "轮询"
            if ar_sc > 1:
                ar_summary = (
                    f"中转池 {ar_sc} 源 ({ar_strat_zh}) · friends {ar_hf}/{ar_sc} · raid {ar_hr}/{ar_sc}"
                )
                ar_health_label = (
                    "中转池就绪"
                    if (ar_hf == ar_sc and ar_hr == ar_sc)
                    else ("部分降级" if (ar_hf > 0 or ar_hr > 0) else "全源冷却")
                )
            else:
                ar_summary = (
                    "中转 1 源"
                    if (ar_hf == 1 and ar_hr == 1)
                    else f"中转 1 源 · friends {ar_hf}/1 · raid {ar_hr}/1"
                )
                ar_health_label = (
                    "中转就绪"
                    if (ar_hf == 1 and ar_hr == 1)
                    else ("部分冷却" if (ar_hf > 0 or ar_hr > 0) else "冷却中")
                )
            if ar_last and not ar_last.get("reachable"):
                ar_health = "danger"
            elif ar_sc > 0 and ar_hf == 0 and ar_hr == 0:
                ar_health = "danger"
            elif ar_sc > 0 and (ar_hf < ar_sc or ar_hr < ar_sc):
                ar_health = "warn"
            else:
                ar_health = "ok"
        else:
            ar_summary = f"{arona_st['mode_label']} · 缓存 {ar_cache.get('total_entries', 0)} 条"
            ar_health_label = "直连就绪" if arona_st["mode"] == "direct" else "测试Token"
            ar_health = (
                "ok"
                if (arona_st["configured"] and (not ar_last or ar_last.get("reachable")))
                else ("danger" if (ar_last and not ar_last.get("reachable")) else "warn")
            )
        ar_ver_bits = [
            f"自检 {ar_last['latency_ms']}ms ({ar_last['server']})"
            if ar_last and ar_last.get("reachable")
            else ("最近自检异常" if ar_last else "尚未自检")
        ]
        if arona_st["mode"] == "proxy":
            ar_ver_bits.append(f"缓存 {ar_cache.get('total_entries', 0)} 条")
        stream_rows = [
            {
                "key": "schaledb",
                "name": "SchaleDB 核心库",
                "health": "ok" if schale["ready"] else "warn",
                "health_label": "正常" if schale["ready"] else "待同步",
                "summary": f"{schale['student_count']} 名学生 · {schale['tables_ready']}/{schale['tables_total']} 表 · {schale['langs_count']} 语",
                "version_info": f"ETag {schale['etag'][:14]}" if schale.get("etag") else "无 ETag",
                "updated_ts": schale["updated_ts"],
                "updated_at": schale["updated_at"] or "未同步",
                "next_refresh_ts": schale["next_probe_ts"] or schale["next_full_refresh_ts"],
                "next_refresh_at": schale["next_probe_at"] or schale["next_full_refresh_at"],
                "countdown": schale["probe_in_human"],
                "cycle_label": "1h ETag探测 / 7d 兜底",
                "overdue": bool(schale["probe_overdue"]),
                "disk_size_mb": schale["total_size_mb"],
                "running": self._schale_lock.locked(),
                "action": "sync_schaledb",
                "expandable": True,
            },
            {
                "key": "kivo",
                "name": "kivo.wiki 译名与绰号",
                "health": "busy" if kivo_st["running"] else ("ok" if kivo_st["ready"] else "warn"),
                "health_label": "同步中" if kivo_st["running"] else ("正常" if kivo_st["ready"] else "待同步"),
                "summary": f"{kivo_st['record_count']} 条记录 · 覆盖 {kivo_st['schale_id_covered']} ID",
                "version_info": "三套中文 + 绰号",
                "updated_ts": kivo_st["fetched_ts"],
                "updated_at": kivo_st["updated_at"] or "未同步",
                "next_refresh_ts": kivo_st["next_refresh_ts"],
                "next_refresh_at": kivo_st["next_refresh_at"],
                "countdown": kivo_st["expires_in_human"],
                "cycle_label": "24h 缓存",
                "overdue": bool(kivo_st["expired"]),
                "disk_size_mb": kivo_st["file_size_mb"],
                "running": bool(kivo_st["running"]),
                "action": "sync_kivo",
                "expandable": False,
            },
            {
                "key": "review",
                "name": "gamekee 测评卡",
                "health": (
                    "muted"
                    if not rev_st["enabled"]
                    else ("busy" if rev_st["running"] else ("ok" if rev_st["ready"] else "warn"))
                ),
                "health_label": (
                    "已关闭"
                    if not rev_st["enabled"]
                    else ("同步中" if rev_st["running"] else ("正常" if rev_st["ready"] else "未索引"))
                ),
                "summary": f"{rev_st['card_count']} 张卡 · {rev_st['article_count']} 篇 · 本地图 {rev_st['cached_image_count']} 张",
                "version_info": f"角评 {rev_ver_text}",
                "updated_ts": rev_st["updated_ts"],
                "updated_at": rev_st["updated_at"] or "未同步",
                "next_refresh_ts": rev_st["next_refresh_ts"] if rev_st["enabled"] else 0.0,
                "next_refresh_at": rev_st["next_refresh_at"] if rev_st["enabled"] else "",
                "countdown": rev_st["expires_in_human"],
                "cycle_label": "7d 缓存",
                "overdue": bool(rev_st["enabled"] and rev_st["expired"]),
                "disk_size_mb": round(
                    (rev_st["index_size_bytes"] + rev_st["cached_image_bytes"]) / (1024 * 1024), 2
                ),
                "running": bool(rev_st["running"]),
                "action": "sync_review",
                "expandable": False,
            },
            {
                "key": "arona",
                "name": "什亭之匣 arona.icu",
                "health": ar_health,
                "health_label": ar_health_label,
                "summary": ar_summary,
                "version_info": " · ".join(ar_ver_bits),
                "updated_ts": float(ar_cache.get("last_call_ts") or 0.0),
                "updated_at": (ar_last or {}).get("checked_at") or ar_cache.get("last_call_at") or "按需实时",
                "next_refresh_ts": 0.0,
                "next_refresh_at": "",
                "countdown": "实时查询（5m 滑动缓存）",
                "cycle_label": "实时 + 5m 缓存",
                "overdue": False,
                "disk_size_mb": 0.0,
                "running": False,
                "action": "check_arona",
                "expandable": False,
            },
            {
                "key": "bilibili",
                "name": "Bilibili 攻略源",
                "health": "ok",
                "health_label": "在线按需",
                "summary": f"内存缓存 {bili_st['cache_entries']} / {bili_st['cache_max']} 条",
                "version_info": f"TTL {bili_st['cache_ttl_s'] // 60} 分钟",
                "updated_ts": 0.0,
                "updated_at": "按需搜索",
                "next_refresh_ts": 0.0,
                "next_refresh_at": "",
                "countdown": "10m 缓存淘汰",
                "cycle_label": "实时 + 10m 缓存",
                "overdue": False,
                "disk_size_mb": 0.0,
                "running": False,
                "action": "clear_query_cache",
                "expandable": False,
            },
            {
                "key": "font",
                "name": "T2I CJK 字体",
                "health": "busy" if font_st["running"] else ("ok" if font_st["ok"] else "danger"),
                "health_label": "修复中" if font_st["running"] else ("就绪" if font_st["ok"] else "缺失/异常"),
                "summary": f"{font_st['ready_files']}/{font_st['total_files']} 字体就绪 · 缺字 {font_st['missing_count']}",
                "version_info": "Noto Sans CJK",
                "updated_ts": 0.0,
                "updated_at": "本地持久校验",
                "next_refresh_ts": 0.0,
                "next_refresh_at": "",
                "countdown": "启动自检" if font_st["auto_download"] else "手动维护",
                "cycle_label": "静态持久",
                "overdue": False,
                "disk_size_mb": font_st["total_size_mb"],
                "running": bool(font_st["running"]),
                "action": "fix_font",
                "expandable": False,
            },
        ]

        return {
            "ok": True,
            "generated_ts": round(now, 3),
            "generated_at": _fmt_ts(now),
            "uptime_s": uptime_s,
            "uptime_human": uptime_human,
            "plugin": {
                "plugin_name": meta["name"],
                "display_name": meta["display_name"],
                "version": meta["version"],
                "data_dir": str(getattr(self.plugin, "data_dir", "") or ""),
                "font_dir": str(getattr(self.plugin, "font_dir", "") or ""),
                "persisted_supported": self._persisted_supported(),
            },
            "kpis": {
                "streams_ready": streams_ready,
                "streams_total": streams_total,
                "schale_tables_ready": schale["tables_ready"],
                "schale_tables_total": schale["tables_total"],
                "students": schale["student_count"],
                "cards_ready": cards.get("ready", 0),
                "cards_total": cards.get("total_students", 0),
                "cards_stale": cards.get("stale", 0),
                "cards_missing": cards.get("missing", 0),
                "cards_progress_pct": cards.get("progress_pct", 0.0),
                "cards_schema_version": cards.get("schema_version", str(card_src.CARD_SCHEMA_VERSION)),
                "cards_schema_version_label": cards.get("schema_version_label", f"v{card_src.CARD_SCHEMA_VERSION}"),
                "cards_latest_rendered_at": cards.get("latest_rendered_at", ""),
                "cards_avg_render_ms": cards.get("avg_render_ms", 0),
                "cards_running": bool(cards.get("running", False)),
                "mem_cache_total_entries": mem_total,
                "disk_cache_total_mb": disk_total_mb,
                "disk_cache_breakdown": disk_breakdown,
                "next_auto_update": next_auto,
                "aliases_total": aliases.get("total", 0),
                "aliases_invalid": aliases.get("invalid_count", 0),
                "font_ok": bool(font_st.get("ok", False)),
                "arona_mode": arona_st["mode"],
                "arona_mode_label": arona_st["mode_label"],
            },
            "stream_rows": stream_rows,
            "schaledb_tables": schale["tables"],
            "streams": {
                "schaledb": schale,
                "kivo": kivo_st,
                "review": rev_st,
                "arona": arona_st,
                "bilibili": bili_st,
                "font": font_st,
            },
            "schedules": schedules,
            "next_auto_update": next_auto,
            "memory_caches": mem_caches,
            "memory_cache_total": mem_total,
            "disk_caches": disk_caches,
            "disk_cache_total_mb": disk_total_mb,
            "cards": cards,
            "tasks": {
                "cards": _task_running(getattr(self.plugin, "_card_task", None)),
                "kivo": _task_running(getattr(self.plugin, "_kivo_task", None)),
                "review": _task_running(getattr(self.plugin, "_review_task", None)) or self._review_lock.locked(),
                "font": _task_running(getattr(self.plugin, "_font_task", None)) or self._font_lock.locked(),
            },
            "logs": self._logs_snapshot(),
        }

    # ---------- 0b. 总览（向下兼容旧 /panel/overview） ----------
    async def get_overview(self) -> dict[str, Any]:
        meta = _read_plugin_meta()
        sources = await self.sources_status()
        cards = await self.cards_status()
        font_st = sources["font"]
        aliases = await self.aliases_list()
        _mem_rows, mem_total = await asyncio.to_thread(self._memory_caches_sync)
        _disk_rows, disk_total_mb = await asyncio.to_thread(
            self._disk_caches_sync, cards, sources["review"], font_st
        )
        uptime_s, uptime_human = self._uptime_info()

        return {
            "ok": True,
            "plugin_name": meta["name"],
            "display_name": meta["display_name"],
            "version": meta["version"],
            "data_dir": str(getattr(self.plugin, "data_dir", "") or ""),
            "font_dir": str(getattr(self.plugin, "font_dir", "") or ""),
            "persisted_supported": self._persisted_supported(),
            "uptime_s": uptime_s,
            "uptime_human": uptime_human,
            "summary": {
                "students": sources["schaledb"]["student_count"],
                "kivo": sources["kivo"]["record_count"],
                "review_cards": sources["review"]["card_count"],
                "cards_ready": cards.get("ready", 0),
                "cards_total": cards.get("total_students", 0),
                "cards_running": bool(cards.get("running", False)),
                "cards_schema_version": cards.get("schema_version_label", f"v{card_src.CARD_SCHEMA_VERSION}"),
                "cards_latest_rendered_at": cards.get("latest_rendered_at", ""),
                "cards_avg_render_ms": cards.get("avg_render_ms", 0),
                "aliases_total": aliases.get("total", 0),
                "aliases_invalid": aliases.get("invalid_count", 0),
                "font_ok": bool(font_st.get("ok", False)),
                "arona_mode": sources["arona"]["mode"],
                "arona_mode_label": sources["arona"]["mode_label"],
                "streams_ready": sources.get("streams_ready", 0),
                "streams_total": sources.get("streams_total", 6),
                "schale_tables_ready": sources["schaledb"]["tables_ready"],
                "schale_tables_total": sources["schaledb"]["tables_total"],
                "mem_cache_total": mem_total,
                "disk_cache_total_mb": disk_total_mb,
                "next_auto_update": sources.get("next_auto_update"),
            },
            "tasks": {
                "cards": _task_running(getattr(self.plugin, "_card_task", None)),
                "kivo": _task_running(getattr(self.plugin, "_kivo_task", None)),
                "review": _task_running(getattr(self.plugin, "_review_task", None)),
                "font": _task_running(getattr(self.plugin, "_font_task", None)),
            },
        }

    # ---------- 0c. 管理员手工清理缓存 ----------
    async def clear_cache(self, payload: dict[str, Any]) -> dict[str, Any]:
        target = str(payload.get("target") or "memory").strip().lower()
        if target not in _CLEAR_CACHE_TARGETS:
            return _error(
                f"不支持的缓存清理目标：{target or '(空)'}（可选 {' / '.join(_CLEAR_CACHE_TARGETS)}）"
            )

        _before_mem_rows, before_mem_total = await asyncio.to_thread(self._memory_caches_sync)
        _before_disk_rows, before_disk_mb = await asyncio.to_thread(self._disk_caches_sync)

        clear_fn = getattr(self.plugin, "_clear_caches", None)
        if callable(clear_fn):
            res = await clear_fn(target)
        else:
            # 降级兼容无 _clear_caches 的旧测试桩
            res = await self._fallback_clear_caches(target)

        if not res.get("ok"):
            return _error(str(res.get("reason") or "清理缓存失败"))

        after_mem_rows, after_mem_total = await asyncio.to_thread(self._memory_caches_sync)
        after_disk_rows, after_disk_mb = await asyncio.to_thread(self._disk_caches_sync)

        cleared_entries = int(res.get("cleared_entries") or 0)
        deleted_files = int(res.get("deleted_files") or 0)
        freed_mb = float(res.get("freed_mb") or 0.0)
        label = str(res.get("label") or target)

        bits = []
        if target in ("memory", "query", "sessions", "all"):
            bits.append(f"清理内存条目 {cleared_entries} 条（当前剩余 {after_mem_total} 条）")
        if target in ("card_assets", "review_images", "all"):
            bits.append(f"删除磁盘缓存文件 {deleted_files} 个（释放 {freed_mb} MB）")
        msg = f"已执行「{label}」：" + "；".join(bits) if bits else f"已执行「{label}」"
        self._record_log("cache_clear", msg, "ok")

        return {
            "ok": True,
            "target": target,
            "label": label,
            "cleared_caches": list(res.get("cleared_caches") or []),
            "cleared_entries": cleared_entries,
            "deleted_files": deleted_files,
            "freed_bytes": int(res.get("freed_bytes") or 0),
            "freed_mb": freed_mb,
            "before": {
                "memory_total": before_mem_total,
                "disk_total_mb": before_disk_mb,
            },
            "after": {
                "memory_total": after_mem_total,
                "disk_total_mb": after_disk_mb,
            },
            "memory_caches": after_mem_rows,
            "disk_caches": after_disk_rows,
            "details": res.get("details") or {},
            "message": msg,
            "logs": self._logs_snapshot(),
        }

    async def _fallback_clear_caches(self, target: str) -> dict[str, Any]:
        data_dir = str(self.plugin.data_dir)
        cleared_names: list[str] = []
        cleared_entries = 0
        deleted_files = 0
        freed_bytes = 0
        if target in ("memory", "all"):
            cleared_entries += int(schaledb.clear_cache() or 0)
            cleared_entries += int(kivo_src.clear_cache() or 0)
            cleared_entries += int(directory.clear_cache() or 0)
            ar_r = arona.clear_cache()
            cleared_entries += int(ar_r.get("total_cleared") or 0) if isinstance(ar_r, dict) else 0
            cleared_entries += int(bilibili.clear_cache() or 0)
            cd_r = card_src.clear_cache()
            cleared_entries += int(cd_r.get("cleared") or 0) if isinstance(cd_r, dict) else 0
            cleared_names.extend(["SchaleDB", "kivo", "名称索引", "arona", "B站搜索", "卡片引擎内存"])
        elif target == "query":
            ar_r = arona.clear_cache()
            cleared_entries += int(ar_r.get("total_cleared") or 0) if isinstance(ar_r, dict) else 0
            cleared_entries += int(bilibili.clear_cache() or 0)
            cleared_names.extend(["arona", "B站搜索"])
        if target in ("card_assets", "all"):
            ca = await asyncio.to_thread(card_src.clear_assets_cache, data_dir)
            deleted_files += int(ca.get("deleted_files") or 0)
            freed_bytes += int(ca.get("freed_bytes") or 0)
            cleared_names.append("卡片图标素材")
        if target in ("review_images", "all"):
            rv = await asyncio.to_thread(review_src.clear_image_cache, data_dir)
            deleted_files += int(rv.get("deleted_files") or 0)
            freed_bytes += int(rv.get("freed_bytes") or 0)
            cleared_names.append("测评卡本地图片")
        return {
            "ok": True,
            "target": target,
            "label": target,
            "cleared_caches": cleared_names,
            "cleared_entries": cleared_entries,
            "deleted_files": deleted_files,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
            "details": {},
        }

    # ---------- 1. 设置读写 ----------
    async def get_settings(self) -> dict[str, Any]:
        groups = [
            {
                "key": g["key"],
                "title": g["title"],
                "hint": g["hint"],
                "fields": [dict(f) for f in g["fields"]],
            }
            for g in SETTINGS_GROUPS
        ]
        return {
            "ok": True,
            "groups": groups,
            "values": self._all_values(),
            "persisted_supported": self._persisted_supported(),
        }

    def _parse_settings_patch(self, payload: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], str | None]:
        """白名单解析并校验设置补丁，返回 (grouped_patch, error_message)。"""
        if not isinstance(payload, dict) or not payload:
            return {}, "提交的配置数据为空"

        src = payload.get("values") if isinstance(payload.get("values"), dict) else payload
        if not isinstance(src, dict) or not src:
            return {}, "提交的配置内容格式无效"

        grouped: dict[str, dict[str, Any]] = {}
        for raw_key, raw_val in src.items():
            key = str(raw_key or "").strip()
            if "." in key:
                gkey, fkey = key.split(".", 1)
                if gkey not in _GROUP_SCHEMA_MAP or fkey not in _GROUP_SCHEMA_MAP[gkey]:
                    return {}, f"不支持的配置项：{key}"
                grouped.setdefault(gkey, {})[fkey] = raw_val
            elif key in _GROUP_SCHEMA_MAP:
                if not isinstance(raw_val, dict):
                    return {}, f"配置分组 {key} 必须是对象"
                for fkey, fval in raw_val.items():
                    if fkey not in _GROUP_SCHEMA_MAP[key]:
                        return {}, f"不支持的配置项：{key}.{fkey}"
                    grouped.setdefault(key, {})[fkey] = fval
            else:
                return {}, f"不支持的配置分组或字段：{key}"

        if not grouped:
            return {}, "未包含任何有效配置项"

        validated: dict[str, dict[str, Any]] = {}
        for gkey, fields in grouped.items():
            g_schema = _GROUP_SCHEMA_MAP[gkey]
            g_out: dict[str, Any] = {}
            for fkey, val in fields.items():
                spec = g_schema[fkey]
                ftype = spec["type"]
                if ftype == "bool":
                    if not isinstance(val, bool):
                        return {}, f"配置项 {gkey}.{fkey} 必须是布尔值"
                    g_out[fkey] = val
                elif ftype == "int":
                    if isinstance(val, bool):
                        return {}, f"配置项 {gkey}.{fkey} 必须是整数"
                    if isinstance(val, int):
                        n = val
                    elif isinstance(val, str) and re.fullmatch(r"\s*-?\d+\s*", val):
                        n = int(val.strip())
                    else:
                        return {}, f"配置项 {gkey}.{fkey} 必须是整数"
                    if n < spec["min"] or n > spec["max"]:
                        return {}, (
                            f"配置项 {gkey}.{fkey} 超出允许范围"
                            f"（{spec['min']} ~ {spec['max']}）"
                        )
                    g_out[fkey] = n
                elif ftype == "string":
                    if not isinstance(val, str):
                        return {}, f"配置项 {gkey}.{fkey} 必须是字符串"
                    s = val.strip()
                    max_len = int(spec.get("max_length", 256))
                    if len(s) > max_len:
                        return {}, f"配置项 {gkey}.{fkey} 长度不能超过 {max_len} 字符"
                    if any(ord(c) < 32 or c.isspace() for c in s):
                        return {}, f"配置项 {gkey}.{fkey} 不能包含空白或控制字符"
                    if gkey == "font" and fkey == "mirror_prefix" and s:
                        s = s.rstrip("/")
                        parsed = urllib.parse.urlparse(s)
                        if parsed.scheme not in ("http", "https") or not parsed.netloc:
                            return {}, "下载加速前缀必须以 http:// 或 https:// 开头并包含有效域名"
                    g_out[fkey] = s
            validated[gkey] = g_out
        return validated, None

    async def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        patch, err = self._parse_settings_patch(payload)
        if err:
            return _error(err)

        raw_cfg = self._raw_config_dict()
        merged_groups: dict[str, dict[str, Any]] = {}
        changed_keys: list[str] = []

        for gkey, fields in patch.items():
            existing = raw_cfg.get(gkey)
            base_group: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
            cur_effective = self._group_values(gkey)
            for fkey, default_val in cur_effective.items():
                base_group.setdefault(fkey, default_val)
            for fkey, new_val in fields.items():
                if cur_effective.get(fkey) != new_val:
                    changed_keys.append(f"{gkey}.{fkey}")
                base_group[fkey] = new_val
            merged_groups[gkey] = base_group

        cfg_obj = self._config_obj()
        persisted = False

        async def _invoke_save(fn: Callable[..., Any]) -> None:
            try:
                sig = inspect.signature(fn)
                accepts_arg = any(
                    p.kind in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        inspect.Parameter.VAR_POSITIONAL,
                    )
                    for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_arg = True

            if accepts_arg:
                res = fn(merged_groups)
            else:
                if isinstance(cfg_obj, dict):
                    cfg_obj.update(merged_groups)
                res = fn()
            if inspect.isawaitable(res):
                await res

        try:
            save_async = getattr(cfg_obj, "save_config_async", None)
            save_sync = getattr(cfg_obj, "save_config", None)
            if callable(save_async):
                await _invoke_save(save_async)
                persisted = True
            elif callable(save_sync):
                await _invoke_save(save_sync)
                persisted = True
            else:
                if isinstance(cfg_obj, dict):
                    cfg_obj.update(merged_groups)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ba_wiki] 保存面板配置失败: {exc}")
            return _error(f"保存配置失败：{exc}")

        if isinstance(getattr(self.plugin, "config", None), dict):
            for gkey, gval in merged_groups.items():
                self.plugin.config[gkey] = dict(gval)

        if "font" in merged_groups:
            try:
                font_src.configure(
                    self.plugin.font_dir,
                    mirror_prefix=self._font_mirror_prefix(),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[ba_wiki] 热更新字体镜像前缀失败: {exc}")

        msg = (
            f"已保存 {len(changed_keys)} 项配置并即时生效"
            if changed_keys
            else "配置无变更，已确认同步"
        )
        if changed_keys:
            self._record_log("settings_save", f"修改配置：{', '.join(changed_keys)}", "ok")

        return {
            "ok": True,
            "values": self._all_values(),
            "changed": changed_keys,
            "persisted": persisted,
            "message": msg,
        }

    # ---------- 2. SQLite 综合卡片库 ----------
    def _card_run_meta(self) -> tuple[dict[str, Any], dict[str, Any] | None]:
        running = _task_running(getattr(self.plugin, "_card_task", None))
        raw_state = getattr(self.plugin, "_card_run_state", None)
        if isinstance(raw_state, dict):
            started_ts = float(raw_state.get("started_ts") or 0.0)
            run_state = {
                "running": running,
                "mode": str(raw_state.get("mode") or "") if running else "",
                "started_ts": started_ts if running else 0.0,
                "started_at": _fmt_ts(started_ts) if running else "",
                "elapsed_s": round(max(0.0, time.time() - started_ts), 1) if (running and started_ts) else 0.0,
            }
        else:
            run_state = {"running": running, "mode": "", "started_ts": 0.0, "started_at": "", "elapsed_s": 0.0}

        raw_last = getattr(self.plugin, "_card_last_run", None)
        last_run: dict[str, Any] | None = None
        if isinstance(raw_last, dict):
            fin_ts = float(raw_last.get("finished_ts") or 0.0)
            last_run = {
                **raw_last,
                "finished_at": _fmt_ts(fin_ts),
            }
        return run_state, last_run

    async def cards_status(self) -> dict[str, Any]:
        data_dir = str(self.plugin.data_dir)
        inc_rev = self._include_review_for_card()
        run_state, last_run = self._card_run_meta()
        running = bool(run_state["running"])
        students_path = os.path.join(data_dir, schaledb.STUDENTS_FILE)

        db_file = card_src.db_path(data_dir)
        db_exists = os.path.isfile(db_file)
        db_size_bytes = card_src._db_total_bytes(data_dir) if db_exists else 0
        db_size_mb = round(db_size_bytes / (1024 * 1024), 2) if db_exists else 0.0
        assets_count, assets_bytes = await asyncio.to_thread(
            card_src._scan_dir_files, card_src.assets_dir(data_dir)
        )

        if not os.path.isfile(students_path):
            return {
                "ok": True,
                "schema_version": str(card_src.CARD_SCHEMA_VERSION),
                "schema_version_label": f"v{card_src.CARD_SCHEMA_VERSION}",
                "total_students": 0,
                "ready": 0,
                "stale": 0,
                "missing": 0,
                "with_review": 0,
                "include_review": inc_rev,
                "total_size_mb": 0.0,
                "prebuilt_file_count": 0,
                "prebuilt_size_bytes": 0,
                "orphan_file_count": 0,
                "assets_file_count": assets_count,
                "assets_size_bytes": assets_bytes,
                "assets_size_mb": round(assets_bytes / (1024 * 1024), 2),
                "db_exists": db_exists,
                "db_size_bytes": db_size_bytes,
                "db_size_mb": db_size_mb,
                "db_name": card_src.INDEX_DB_FILE,
                "progress_pct": 0.0,
                "latest_rendered_ts": 0.0,
                "latest_rendered_at": "",
                "earliest_rendered_ts": 0.0,
                "earliest_rendered_at": "",
                "avg_render_ms": 0,
                "min_render_ms": 0,
                "max_render_ms": 0,
                "stale_items": [],
                "missing_items": [],
                "recent_items": [],
                "running": running,
                "run_state": run_state,
                "last_run": last_run,
                "notice": "SchaleDB 角色数据尚未同步，请先在「运行监视与运维」页拉取上游数据。",
            }

        try:
            res = await asyncio.to_thread(
                card_src.card_store_status,
                data_dir,
                include_review=inc_rev,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(f"读取综合卡片库状态失败：{exc}")

        total = int(res.get("total_students") or 0)
        ready = int(res.get("ready") or 0)
        stale = int(res.get("stale") or 0)
        missing = int(res.get("missing") or 0)
        progress_pct = round(ready * 100.0 / total, 1) if total > 0 else 0.0
        latest_ts = float(res.get("latest_rendered_ts") or 0.0)
        earliest_ts = float(res.get("earliest_rendered_ts") or 0.0)

        stale_items = [
            {**it, "updated_at": _fmt_ts(it.get("updated_ts"))}
            for it in (res.get("stale_items") or [])
        ]
        recent_items = [
            {**it, "updated_at": _fmt_ts(it.get("updated_ts"))}
            for it in (res.get("recent_items") or [])
        ]

        return {
            "ok": True,
            "schema_version": str(res.get("schema_version") or card_src.CARD_SCHEMA_VERSION),
            "schema_version_label": str(res.get("schema_version_label") or f"v{card_src.CARD_SCHEMA_VERSION}"),
            "total_students": total,
            "ready": ready,
            "stale": stale,
            "missing": missing,
            "with_review": int(res.get("with_review") or 0),
            "include_review": bool(res.get("include_review", inc_rev)),
            "total_size_mb": float(res.get("total_size_mb") or 0.0),
            "prebuilt_file_count": int(res.get("prebuilt_file_count") or 0),
            "prebuilt_size_bytes": int(res.get("prebuilt_size_bytes") or 0),
            "orphan_file_count": int(res.get("orphan_file_count") or 0),
            "assets_file_count": int(res.get("assets_file_count") or 0),
            "assets_size_bytes": int(res.get("assets_size_bytes") or 0),
            "assets_size_mb": float(res.get("assets_size_mb") or 0.0),
            "db_exists": db_exists,
            "db_size_bytes": int(res.get("db_size_bytes") or db_size_bytes),
            "db_size_mb": float(res.get("db_size_mb") or db_size_mb),
            "db_name": card_src.INDEX_DB_FILE,
            "progress_pct": progress_pct,
            "latest_rendered_ts": latest_ts,
            "latest_rendered_at": _fmt_ts(latest_ts),
            "earliest_rendered_ts": earliest_ts,
            "earliest_rendered_at": _fmt_ts(earliest_ts),
            "avg_render_ms": int(res.get("avg_render_ms") or 0),
            "min_render_ms": int(res.get("min_render_ms") or 0),
            "max_render_ms": int(res.get("max_render_ms") or 0),
            "stale_items": stale_items,
            "missing_items": list(res.get("missing_items") or []),
            "recent_items": recent_items,
            "running": running,
            "run_state": run_state,
            "last_run": last_run,
            "notice": "",
        }

    async def cards_prebuild(self, payload: dict[str, Any]) -> dict[str, Any]:
        force = bool(payload.get("force", False))
        students_path = os.path.join(str(self.plugin.data_dir), schaledb.STUDENTS_FILE)
        if not os.path.isfile(students_path):
            return _error("本地尚无 SchaleDB 角色数据，请先同步 SchaleDB 后再生成卡片。")

        running = _task_running(getattr(self.plugin, "_card_task", None))
        if running and not force:
            return {
                "ok": True,
                "started": False,
                "already_running": True,
                "running": True,
                "force": False,
                "message": "后台卡片预生成任务已在运行中，请稍候刷新查看进度。",
            }

        kick = getattr(self.plugin, "_kick_card_prebuild", None)
        if not callable(kick):
            return _error("插件实例不支持后台卡片预生成方法")

        task = kick(force=force, delay=0.0)
        now_running = _task_running(task)
        msg = (
            "已启动强制全量重绘任务，页面将自动刷新进度。"
            if force
            else "已启动增量预生成任务，仅重绘缺失或数据已更新的角色。"
        )
        self._record_log("cards_prebuild", "启动全量强制重绘" if force else "启动增量补全预构建", "info")
        return {
            "ok": True,
            "started": True,
            "already_running": False,
            "running": now_running,
            "force": force,
            "message": msg,
            "logs": self._logs_snapshot(),
        }

    async def cards_stop(self) -> dict[str, Any]:
        stop_fn = getattr(self.plugin, "_stop_card_prebuild", None)
        if callable(stop_fn):
            was_running = bool(stop_fn())
        else:
            task = getattr(self.plugin, "_card_task", None)
            stop_ev = getattr(self.plugin, "_card_stop", None)
            was_running = _task_running(task)
            if hasattr(self.plugin, "_card_pending_rerun"):
                self.plugin._card_pending_rerun = False
            if stop_ev is not None:
                try:
                    stop_ev.set()
                except Exception:  # noqa: BLE001
                    pass
            if was_running and task is not None:
                try:
                    task.cancel()
                except Exception:  # noqa: BLE001
                    pass

        msg = (
            "已发送停止信号，预生成任务已中止。"
            if was_running
            else "当前没有正在运行的卡片预生成任务。"
        )
        if was_running:
            self._record_log("cards_stop", "已中止运行中的卡片预构建任务", "warn")
        return {
            "ok": True,
            "stopped": True,
            "was_running": was_running,
            "running": False,
            "message": msg,
            "logs": self._logs_snapshot(),
        }

    async def cards_test(self, payload: dict[str, Any]) -> dict[str, Any]:
        keyword = str(payload.get("keyword") or "").strip()
        if not keyword:
            return _error("请输入要测试重绘的角色名称（例如：若藻、水星野）")
        if len(keyword) > 64:
            return _error("角色名长度不能超过 64 个字符")

        students_path = os.path.join(str(self.plugin.data_dir), schaledb.STUDENTS_FILE)
        if not os.path.isfile(students_path):
            return {
                "ok": False,
                "reason": "本地尚无 SchaleDB 角色数据，请先同步 SchaleDB。",
                "suggest": [],
            }

        force = bool(payload.get("force", True))
        raw_inc = payload.get("include_review", None)
        inc_rev = self._include_review_for_card() if raw_inc is None else bool(raw_inc)

        res = await asyncio.to_thread(
            card_src.render_student_card,
            str(self.plugin.data_dir),
            keyword,
            font_dir=str(getattr(self.plugin, "font_dir", "") or ""),
            include_review=inc_rev,
            force=force,
        )
        if not res.get("ok"):
            return {
                "ok": False,
                "kind": str(res.get("kind") or ""),
                "reason": str(res.get("reason") or "卡片生成失败"),
                "suggest": list(res.get("suggest") or []),
            }

        img_path = str(res.get("image_path") or "")
        size_kb = (
            round(os.path.getsize(img_path) / 1024, 1)
            if img_path and os.path.isfile(img_path)
            else 0.0
        )
        schema_ver = str(res.get("schema_version") or card_src.CARD_SCHEMA_VERSION)
        rendered_ts = float(res.get("rendered_ts") or time.time())
        rendered_at = _fmt_ts(rendered_ts)
        stu_name = str(res.get("name") or keyword)
        elapsed_ms = int(res.get("elapsed_ms") or 0)
        self._record_log(
            "cards_rebuild_one",
            f"单卡{'强制重绘' if force else '检验'}「{stu_name}」({res.get('card_code') or '-'} · v{schema_ver} · {elapsed_ms}ms)",
            "ok",
        )
        return {
            "ok": True,
            "id": str(res.get("id") or ""),
            "name": stu_name,
            "card_code": str(res.get("card_code") or ""),
            "source_hash": str(res.get("source_hash") or "")[:12],
            "schema_version": schema_ver,
            "schema_version_label": f"v{schema_ver}",
            "rendered_ts": rendered_ts,
            "rendered_at": rendered_at,
            "file_name": os.path.basename(img_path) if img_path else "",
            "file_size_kb": size_kb,
            "cached": bool(res.get("cached", False)),
            "has_review": bool(res.get("has_review", False)),
            "elapsed_ms": elapsed_ms,
            "attribution": str(res.get("attribution") or ""),
            "logs": self._logs_snapshot(),
        }

    # ---------- 3. 数据源健康与同步 ----------
    async def sources_status(self) -> dict[str, Any]:
        schale, kivo_st, rev_st, arona_st, bili_st, font_st = await asyncio.to_thread(
            lambda: (
                self._schaledb_status_sync(),
                self._kivo_status_sync(),
                self._review_status_sync(),
                self._arona_status_sync(),
                self._bilibili_status_sync(),
                self._font_status_sync(),
            )
        )
        schedules, next_auto = self._build_schedules(schale, kivo_st, rev_st)
        streams_ready, streams_total = self._compute_streams_ready(
            schale, kivo_st, rev_st, arona_st, bili_st, font_st
        )
        return {
            "ok": True,
            "schaledb": schale,
            "kivo": kivo_st,
            "review": rev_st,
            "arona": arona_st,
            "bilibili": bili_st,
            "font": font_st,
            "streams_ready": streams_ready,
            "streams_total": streams_total,
            "schedules": schedules,
            "next_auto_update": next_auto,
        }

    async def source_sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        source = str(payload.get("source") or "").strip().lower()
        force = bool(payload.get("force", False))
        data_dir = str(self.plugin.data_dir)

        if source == "all":
            sc_res = await self.source_sync({"source": "schaledb", "force": force})
            kv_res = await self.source_sync({"source": "kivo", "force": force})
            rev_enabled = bool(self._group_values("review").get("enable", True))
            if rev_enabled:
                rv_res = await self.source_sync({"source": "review", "force": force})
            else:
                rv_res = {"ok": True, "source": "review", "started": False, "message": "测评卡功能已关闭，已跳过"}
            parts = []
            if sc_res.get("ok"):
                parts.append("SchaleDB " + ("已更新" if sc_res.get("changed") else "已校验"))
            else:
                parts.append(f"SchaleDB 失败({sc_res.get('message')})")
            parts.append("kivo " + ("已排入后台同步" if kv_res.get("started") else "运行中"))
            if rev_enabled:
                parts.append("测评卡 " + ("已同步" if rv_res.get("ok") else f"失败({rv_res.get('message')})"))
            else:
                parts.append("测评卡已关闭")
            summary = "全部上游数据流刷新：" + "；".join(parts)
            self._record_log("source_sync_all", summary, "ok" if sc_res.get("ok") else "warn")
            return {
                "ok": bool(sc_res.get("ok") or kv_res.get("ok") or rv_res.get("ok")),
                "source": "all",
                "force": force,
                "schaledb": sc_res,
                "kivo": kv_res,
                "review": rv_res,
                "message": summary,
                "logs": self._logs_snapshot(),
            }

        if source == "schaledb":
            if self._schale_lock.locked():
                return {
                    "ok": True,
                    "source": "schaledb",
                    "started": False,
                    "running": True,
                    "message": "SchaleDB 正在检查更新中，请稍候。",
                }
            async with self._schale_lock:
                def _do_schale() -> bool:
                    if force:
                        meta = schaledb._load_meta(data_dir)
                        meta["checked_at"] = 0
                        os.makedirs(data_dir, exist_ok=True)
                        schaledb._save_meta(data_dir, meta)
                    changed_flag = bool(schaledb.refresh(data_dir))
                    if changed_flag:
                        directory.invalidate(data_dir)
                    return changed_flag

                try:
                    changed = await asyncio.to_thread(_do_schale)
                except Exception as exc:  # noqa: BLE001
                    self._record_log("sync_schaledb", f"SchaleDB 同步失败：{exc}", "error")
                    return _error(f"SchaleDB 同步失败：{exc}")

                if changed and self._group_values("card").get("prebuild", True):
                    kick = getattr(self.plugin, "_kick_card_prebuild", None)
                    if callable(kick):
                        kick(force=False, delay=1.0)

                st = await asyncio.to_thread(self._schaledb_status_sync)
                msg = (
                    f"SchaleDB 已更新（当前共 {st['student_count']} 名学生）"
                    if changed
                    else f"SchaleDB 已是最新版本（当前共 {st['student_count']} 名学生，304 无变更）"
                )
                self._record_log("sync_schaledb", msg, "ok")
                return {
                    "ok": True,
                    "source": "schaledb",
                    "changed": changed,
                    "running": False,
                    "schaledb": st,
                    "message": msg,
                    "logs": self._logs_snapshot(),
                }

        if source == "kivo":
            if _task_running(getattr(self.plugin, "_kivo_task", None)):
                return {
                    "ok": True,
                    "source": "kivo",
                    "started": False,
                    "running": True,
                    "message": "kivo 名字缓存后台同步任务已在运行中，请稍候刷新状态。",
                }

            async def _run_kivo() -> None:
                try:
                    recs = await asyncio.to_thread(
                        kivo_src.records, data_dir, True, force
                    )
                    directory.invalidate(data_dir)
                    logger.info(f"[ba_wiki] 面板触发 kivo 同步完成：{len(recs)} 条")
                    self._record_log("sync_kivo_done", f"kivo 后台同步完成：{len(recs)} 条记录", "ok")
                    if self._group_values("card").get("prebuild", True):
                        kick = getattr(self.plugin, "_kick_card_prebuild", None)
                        if callable(kick):
                            kick(force=False, delay=1.0)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[ba_wiki] 面板触发 kivo 同步失败: {exc}")
                    self._record_log("sync_kivo_err", f"kivo 后台同步失败：{exc}", "error")

            try:
                self.plugin._kivo_task = asyncio.ensure_future(_run_kivo())
                self.plugin._kivo_checked_at = time.time()
            except RuntimeError as exc:
                return _error(f"无法启动 kivo 后台同步：{exc}")

            msg = "已启动 kivo 后台同步任务（全量约 1~2 分钟，不阻塞查询）。"
            self._record_log("sync_kivo", msg, "info")
            return {
                "ok": True,
                "source": "kivo",
                "started": True,
                "running": True,
                "message": msg,
                "logs": self._logs_snapshot(),
            }

        if source == "review":
            if _task_running(getattr(self.plugin, "_review_task", None)) or self._review_lock.locked():
                return {
                    "ok": True,
                    "source": "review",
                    "started": False,
                    "running": True,
                    "message": "gamekee 测评卡正在同步中，请稍候。",
                }
            async with self._review_lock:
                try:
                    index = await asyncio.to_thread(
                        review_src.cards, data_dir, True, force=force, log=logger.info
                    )
                    self.plugin._review_checked_at = time.time()
                except Exception as exc:  # noqa: BLE001
                    self._record_log("sync_review", f"测评卡同步失败：{exc}", "error")
                    return _error(f"测评卡同步失败：{exc}")

                if self._group_values("card").get("prebuild", True):
                    kick = getattr(self.plugin, "_kick_card_prebuild", None)
                    if callable(kick):
                        kick(force=False, delay=1.0)

                st = await asyncio.to_thread(self._review_status_sync)
                count = len(index.get("entries") or {}) if isinstance(index, dict) else st["card_count"]
                msg = f"测评卡同步完成，当前共索引 {count} 张角评卡。"
                self._record_log("sync_review", msg, "ok")
                return {
                    "ok": True,
                    "source": "review",
                    "started": True,
                    "running": False,
                    "card_count": count,
                    "review": st,
                    "message": msg,
                    "logs": self._logs_snapshot(),
                }

        return _error(f"不支持的数据源类型：{source or '(空)'}（可选 schaledb / kivo / review / all）")

    async def arona_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_srv = payload.get("server", 1)
        try:
            srv = int(raw_srv) if not isinstance(raw_srv, bool) else 1
        except (TypeError, ValueError):
            srv = 1
        if srv not in arona.SERVER_NAME:
            srv = 1

        data_dir = str(self.plugin.data_dir)
        mode_info = _arona_mode_info(data_dir)
        srv_name = arona.SERVER_NAME.get(srv, str(srv))
        t0 = time.perf_counter()
        checked_at = _fmt_ts(time.time())

        try:
            seasons = await asyncio.to_thread(arona.raid_seasons, srv, data_dir)
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            mode_info = _arona_mode_info(data_dir)
            cur = arona._pick_current_season(seasons) if isinstance(seasons, list) else None
            cur_season = cur.get("season") if isinstance(cur, dict) else None
            cur_boss = str(cur.get("boss") or "") if isinstance(cur, dict) else ""
            summary = f"连通正常（{srv_name}，延迟 {latency_ms} ms"
            if cur_season is not None:
                summary += f"，当前 S{cur_season}"
                if cur_boss:
                    summary += f" {cur_boss}"
            summary += "）"

            result = {
                "ok": True,
                "reachable": True,
                "mode": mode_info["mode"],
                "mode_label": mode_info["mode_label"],
                "configured": mode_info["configured"],
                "using_test_token": mode_info["using_test_token"],
                "strategy": mode_info["strategy"],
                "source_count": mode_info["source_count"],
                "healthy_friends": mode_info["healthy_friends"],
                "healthy_raid": mode_info["healthy_raid"],
                "server": srv_name,
                "server_id": srv,
                "latency_ms": latency_ms,
                "season_count": len(seasons) if isinstance(seasons, list) else 0,
                "current_season": cur_season,
                "current_boss": cur_boss,
                "checked_at": checked_at,
                "summary": summary,
            }
            self._record_log("arona_check", f"Arona 自检：{summary}", "ok")
        except Exception as exc:  # noqa: BLE001
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            mode_info = _arona_mode_info(data_dir)
            safe_err = _sanitize_arona_error(str(exc), data_dir)
            result = {
                "ok": False,
                "reachable": False,
                "mode": mode_info["mode"],
                "mode_label": mode_info["mode_label"],
                "configured": mode_info["configured"],
                "using_test_token": mode_info["using_test_token"],
                "strategy": mode_info["strategy"],
                "source_count": mode_info["source_count"],
                "healthy_friends": mode_info["healthy_friends"],
                "healthy_raid": mode_info["healthy_raid"],
                "server": srv_name,
                "server_id": srv,
                "latency_ms": latency_ms,
                "checked_at": checked_at,
                "summary": f"连通失败：{safe_err}",
            }
            self._record_log("arona_check", f"Arona 自检失败（{srv_name}）：{safe_err}", "error")

        self._arona_last_check = {
            "reachable": result["reachable"],
            "latency_ms": result["latency_ms"],
            "server": result["server"],
            "checked_at": result["checked_at"],
            "summary": result["summary"],
        }
        result["logs"] = self._logs_snapshot()
        return result

    # ---------- 4. 别名表 aliases.json 管理 ----------
    def _aliases_file_path(self) -> str:
        return os.path.join(str(self.plugin.data_dir), directory.ALIAS_FILE)

    def _read_aliases_raw_sync(self) -> dict[str, Any]:
        data_dir = str(self.plugin.data_dir)
        for fname in (directory.ALIAS_FILE, directory.LEGACY_ALIAS_FILE):
            p = os.path.join(data_dir, fname)
            if not os.path.isfile(p):
                continue
            try:
                with open(p, encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    return raw
            except Exception:  # noqa: BLE001
                continue
        return {}

    def _resolve_target_sync(self, target: str) -> dict[str, Any]:
        """按 directory.build_index 的精确规则校验别名目标，返回命中的学生或建议。"""
        data_dir = str(self.plugin.data_dir)
        target_clean = str(target or "").strip()
        if not target_clean:
            return {
                "data_ready": False,
                "valid": False,
                "resolved_id": "",
                "resolved_name": "",
                "suggest": [],
            }

        students_path = os.path.join(data_dir, schaledb.STUDENTS_FILE)
        if not os.path.isfile(students_path):
            return {
                "data_ready": False,
                "valid": None,
                "resolved_id": "",
                "resolved_name": "",
                "suggest": [],
            }

        bundle = directory.load_all(data_dir)
        names = bundle["names"]
        profiles = bundle["profiles"]
        sid = directory._resolve_alias_target(target_clean, names, profiles)
        if sid:
            prof = profiles.get(sid) or {}
            disp = str(
                prof.get("display")
                or (names.get(sid) or {}).get(schaledb.PRIMARY_LANG)
                or sid
            )
            return {
                "data_ready": True,
                "valid": True,
                "resolved_id": str(sid),
                "resolved_name": disp,
                "suggest": [],
            }

        sugg = directory.suggest(data_dir, target_clean, limit=5)
        return {
            "data_ready": True,
            "valid": False,
            "resolved_id": "",
            "resolved_name": "",
            "suggest": list(sugg or []),
        }

    def _list_aliases_sync(self) -> dict[str, Any]:
        raw = self._read_aliases_raw_sync()
        items: list[dict[str, Any]] = []
        invalid_count = 0
        data_ready = os.path.isfile(os.path.join(str(self.plugin.data_dir), schaledb.STUDENTS_FILE))

        for k, v in raw.items():
            ks = str(k)
            if ks.startswith("_"):
                continue
            vs = str(v)
            chk = self._resolve_target_sync(vs)
            if chk["valid"] is False:
                invalid_count += 1
            items.append(
                {
                    "alias": ks,
                    "target": vs,
                    "normalized": directory.normalize(ks),
                    "valid": chk["valid"],
                    "resolved_id": chk["resolved_id"],
                    "resolved_name": chk["resolved_name"],
                    "suggest": chk["suggest"],
                }
            )
        return {
            "ok": True,
            "file": directory.ALIAS_FILE,
            "data_ready": data_ready,
            "items": items,
            "total": len(items),
            "invalid_count": invalid_count,
        }

    async def aliases_list(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._list_aliases_sync)

    async def alias_preview(self, payload: dict[str, Any]) -> dict[str, Any]:
        target = str(payload.get("target") or "").strip()
        if not target:
            return {
                "ok": True,
                "target": "",
                "data_ready": os.path.isfile(
                    os.path.join(str(self.plugin.data_dir), schaledb.STUDENTS_FILE)
                ),
                "valid": False,
                "resolved_id": "",
                "resolved_name": "",
                "suggest": [],
            }
        chk = await asyncio.to_thread(self._resolve_target_sync, target)
        return {"ok": True, "target": target, **chk}

    async def alias_save(self, payload: dict[str, Any]) -> dict[str, Any]:
        alias = str(payload.get("alias") or "").strip()
        target = str(payload.get("target") or "").strip()
        old_alias = str(payload.get("old_alias") or "").strip()

        if not alias:
            return _error("别名不能为空")
        if alias.startswith("_"):
            return _error("别名不能以下划线 _ 开头（下划线键保留给说明注释）")
        if len(alias) > 64:
            return _error("别名长度不能超过 64 个字符")
        if not directory.normalize(alias):
            return _error("别名不能全是标点或空白字符")
        if not target:
            return _error("指向目标不能为空（请填写官方名、显示名或角色 ID）")
        if len(target) > 128:
            return _error("指向目标长度不能超过 128 个字符")
        if old_alias and old_alias.startswith("_"):
            return _error("不能修改系统注释键")

        def _write() -> tuple[dict[str, Any], dict[str, Any]]:
            raw = self._read_aliases_raw_sync()
            comments = {str(k): v for k, v in raw.items() if str(k).startswith("_")}
            entries = {str(k): str(v) for k, v in raw.items() if not str(k).startswith("_")}
            if not comments:
                comments["_说明"] = ALIAS_TEMPLATE_COMMENT

            if old_alias and old_alias != alias:
                entries.pop(old_alias, None)
            entries[alias] = target

            merged = {**comments, **entries}
            _write_json_atomic(self._aliases_file_path(), merged)
            directory.invalidate(str(self.plugin.data_dir))
            chk = self._resolve_target_sync(target)
            listing = self._list_aliases_sync()
            item = {
                "alias": alias,
                "target": target,
                "normalized": directory.normalize(alias),
                **chk,
            }
            return item, listing

        try:
            item, listing = await asyncio.to_thread(_write)
        except Exception as exc:  # noqa: BLE001
            return _error(f"保存别名失败：{exc}")

        msg = (
            f"已保存别名「{alias}」→「{item['resolved_name']}」并立即生效"
            if item.get("valid") is True
            else f"已保存别名「{alias}」→「{target}」（注意：当前未能匹配到学生，请核对目标写法）"
        )
        self._record_log("alias_save", msg, "ok" if item.get("valid") is True else "warn")
        return {
            **listing,
            "item": item,
            "message": msg,
        }

    async def alias_delete(self, payload: dict[str, Any]) -> dict[str, Any]:
        alias = str(payload.get("alias") or "").strip()
        if not alias:
            return _error("请指定要删除的别名")
        if alias.startswith("_"):
            return _error("不能删除系统注释键")

        def _delete() -> tuple[bool, dict[str, Any]]:
            raw = self._read_aliases_raw_sync()
            comments = {str(k): v for k, v in raw.items() if str(k).startswith("_")}
            entries = {str(k): str(v) for k, v in raw.items() if not str(k).startswith("_")}
            existed = alias in entries
            if not existed:
                norm = directory.normalize(alias)
                for k in list(entries.keys()):
                    if directory.normalize(k) == norm:
                        entries.pop(k, None)
                        existed = True
                        break
            else:
                entries.pop(alias, None)

            if existed:
                if not comments:
                    comments["_说明"] = ALIAS_TEMPLATE_COMMENT
                _write_json_atomic(self._aliases_file_path(), {**comments, **entries})
                directory.invalidate(str(self.plugin.data_dir))
            return existed, self._list_aliases_sync()

        try:
            existed, listing = await asyncio.to_thread(_delete)
        except Exception as exc:  # noqa: BLE001
            return _error(f"删除别名失败：{exc}")

        if not existed:
            return _error(f"别名「{alias}」不存在或已被删除")
        msg = f"已删除别名「{alias}」并立即生效"
        self._record_log("alias_delete", msg, "info")
        return {
            **listing,
            "deleted": alias,
            "message": msg,
        }

    # ---------- 5. 字体管理（向下兼容原路由） ----------
    async def font_status(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._font_status_sync)

    async def font_download(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._font_lock.locked():
            return _error("字体下载修复正在进行中，请勿重复点击")
        force = bool(payload.get("force", True))
        mirror = self._font_mirror_prefix()
        async with self._font_lock:
            res = await asyncio.to_thread(
                font_src.ensure,
                str(self.plugin.font_dir),
                force,
                logger.info,
                mirror_prefix=mirror,
            )
        extra = await asyncio.to_thread(self._font_status_sync)
        out = dict(res)
        out["total_size_bytes"] = extra.get("total_size_bytes", 0)
        out["total_size_mb"] = extra.get("total_size_mb", 0.0)
        out["missing_count"] = extra.get("missing_count", 0)
        out["ready_files"] = extra.get("ready_files", 0)
        out["total_files"] = extra.get("total_files", 2)
        out["mirror_prefix"] = mirror
        out["auto_download"] = bool(self._group_values("font").get("auto_download", True))
        out["running"] = False
        self._record_log(
            "font_download",
            "字体修复校验通过" if out.get("ok") else "字体修复完成但存在失败项",
            "ok" if out.get("ok") else "warn",
        )
        out["logs"] = self._logs_snapshot()
        return out


# ------------------------------------------------------------------ 路由构造与注册
def get_panel_service(plugin: Any) -> PanelService:
    """获取或创建绑定在插件实例上的 PanelService 单例。"""
    svc = getattr(plugin, "_panel_service", None)
    if not isinstance(svc, PanelService):
        svc = PanelService(plugin)
        plugin._panel_service = svc
    return svc


def build_panel_routes(plugin: Any) -> list[tuple[str, Callable[[], Any], list[str], str]]:
    """构造独立控制台全部 18 条路由定义（全部为零参 async handler，兼容 FastAPI/Quart 与离线单测）。"""
    svc = get_panel_service(plugin)
    prefix = f"/{PLUGIN_NAME}"

    async def handle_monitor():
        return await svc.get_monitor()

    async def handle_overview():
        return await svc.get_overview()

    async def handle_cache_clear():
        body = await _read_json_body()
        return await svc.clear_cache(body)

    async def handle_settings_get():
        return await svc.get_settings()

    async def handle_settings_post():
        body = await _read_json_body()
        return await svc.save_settings(body)

    async def handle_cards_status():
        return await svc.cards_status()

    async def handle_cards_prebuild():
        body = await _read_json_body()
        return await svc.cards_prebuild(body)

    async def handle_cards_stop():
        return await svc.cards_stop()

    async def handle_cards_test():
        body = await _read_json_body()
        return await svc.cards_test(body)

    async def handle_sources_status():
        return await svc.sources_status()

    async def handle_sources_sync():
        body = await _read_json_body()
        return await svc.source_sync(body)

    async def handle_arona_check():
        body = await _read_json_body()
        return await svc.arona_check(body)

    async def handle_aliases_get():
        return await svc.aliases_list()

    async def handle_aliases_preview():
        body = await _read_json_body()
        return await svc.alias_preview(body)

    async def handle_aliases_save():
        body = await _read_json_body()
        return await svc.alias_save(body)

    async def handle_aliases_delete():
        body = await _read_json_body()
        return await svc.alias_delete(body)

    async def handle_font_status():
        return await svc.font_status()

    async def handle_font_download():
        body = await _read_json_body()
        return await svc.font_download(body)

    return [
        (f"{prefix}/panel/monitor", handle_monitor, ["GET"], "BA Wiki 运行监视大盘聚合遥测"),
        (f"{prefix}/panel/overview", handle_overview, ["GET"], "BA Wiki 面板总览（向下兼容）"),
        (f"{prefix}/panel/cache/clear", handle_cache_clear, ["POST"], "管理员按分类安全清理内存或磁盘缓存"),
        (f"{prefix}/panel/settings", handle_settings_get, ["GET"], "读取 BA Wiki 配置"),
        (f"{prefix}/panel/settings/save", handle_settings_post, ["POST"], "保存 BA Wiki 配置"),
        (f"{prefix}/panel/cards/status", handle_cards_status, ["GET"], "查询综合卡片库状态与明细"),
        (f"{prefix}/panel/cards/prebuild", handle_cards_prebuild, ["POST"], "启动综合卡片预生成"),
        (f"{prefix}/panel/cards/stop", handle_cards_stop, ["POST"], "停止综合卡片预生成"),
        (f"{prefix}/panel/cards/test", handle_cards_test, ["POST"], "单张综合卡片强制重绘与诊断"),
        (f"{prefix}/panel/sources/status", handle_sources_status, ["GET"], "查询 6 条数据流健康与周期状态"),
        (f"{prefix}/panel/sources/sync", handle_sources_sync, ["POST"], "手动触发单源或全量数据源同步"),
        (f"{prefix}/panel/sources/arona/check", handle_arona_check, ["POST"], "arona.icu 链路连通自检（脱敏）"),
        (f"{prefix}/panel/aliases", handle_aliases_get, ["GET"], "读取自定义别名表"),
        (f"{prefix}/panel/aliases/preview", handle_aliases_preview, ["POST"], "别名目标实时解析校验"),
        (f"{prefix}/panel/aliases/save", handle_aliases_save, ["POST"], "新增或修改自定义别名"),
        (f"{prefix}/panel/aliases/delete", handle_aliases_delete, ["POST"], "删除自定义别名"),
        (f"{prefix}/font/status", handle_font_status, ["GET"], "字体状态（向下兼容）"),
        (f"{prefix}/font/download", handle_font_download, ["POST"], "下载/修复字体（向下兼容）"),
    ]


def register_panel_apis(plugin: Any) -> int:
    """将全部独立监控运维面板 HTTP 接口挂载到 AstrBot；返回成功注册的路由条数。"""
    ctx = getattr(plugin, "context", None)
    reg = getattr(ctx, "register_web_api", None)
    if not callable(reg):
        logger.info("[ba_wiki] 当前 AstrBot 不支持 register_web_api，跳过独立面板接口注册")
        return 0

    routes = build_panel_routes(plugin)
    registered = 0
    for path, handler, methods, desc in routes:
        try:
            reg(path, handler, methods, desc)
            registered += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ba_wiki] 注册面板接口 {path} ({methods}) 失败: {exc}")

    logger.info(f"[ba_wiki] 已注册独立监控运维面板接口：{registered}/{len(routes)} 条")
    return registered
