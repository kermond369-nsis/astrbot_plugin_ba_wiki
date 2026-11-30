"""arona.icu（什亭之匣）总力战 / 大决战 / 助战 / 玩家查询客户端。

鉴权两种模式（默认直连，转发用于出口 IP 不稳定场景）：

1) 直连（token 与首次请求的 IP 绑定）
   `Authorization: ba-token <token>`，token 格式必须是 `<QQ号>:<密钥>`。
   注意：token 绑定首次请求的 IP 且不可更改；同一 token 从非绑定 IP 反复请求
   会被封 24h（`4005`）。AstrBot 换了出口 IP 后要重新申请 token。

2) 经 HTTPS 转发（支持单源与多外部中转服务源轮询 / 故障转移）
   在插件数据目录放 `arona_proxy.json`（按 mtime+size 热加载，改完免重启 AstrBot）：
   - 单源兼容格式：{"url": "https://<转发域名>", "key": "<共享密钥>"}
   - 多源推荐格式：{"strategy": "round_robin", "proxies": [{"name": "relay-1", "url": "...", "key": "..."}, ...]}
   - 简洁数组格式：[{"url": "...", "key": "..."}, ...]
   转发机用自己（已绑定的）IP 去调 arona，客户端不需要持有 token。
   注意：中转机通常只转发 `/api/*` 路径。

token 读取顺序（仅直连模式）：data 目录 `arona_token.txt` → 环境变量 ARONA_TOKEN → 测试 token。

公告变更提醒：
- 好友码相关接口（`friends/findRank`、`friends/refresh`、`friends/find`、
  `friends/assist_query`、`friends/eliminate_raid_history`）均强制携带 `server` 参数。
- 好友码为字母数字串（常见 7 位，如 `alhu4mb`），不是纯数字 QQ 号。
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://api.arona.icu"
TEST_TOKEN = "uuz:uuz"          # 公告提供的开发测试 token，限 5 req/s
MIN_INTERVAL = 0.25             # 本地节流：不超过 4 请求/秒
PROXY_FILE = "arona_proxy.json"
ATTRIBUTION = "数据来源：什亭之匣 https://arona.icu"

ASSIST_PAGE_SIZE = 10           # 助战分页每页人数（请求参数 size 的默认值）
DEFAULT_MAX_FRIEND_COUNT = 45   # 助战默认好友数上限（避免查到满好友 50/50）
FRIEND_CAP = 50                 # 游戏内好友上限
_UNLIMITED_FRIEND_PARAM = 99    # 上游 friend 缺省会按 0 处理（只出 friendCount==0），不限时必须显式传大值

SERVER_NAME = {
    1: "国服", 2: "B服", 3: "日服", 4: "综合", 5: "国际服",
    6: "港澳台", 7: "韩服", 8: "亚服", 9: "北美服",
}

# 官网 SearchFriendDetail（/api/friends/find、refresh、raid_history、eliminate_raid_history）
# 仅认 7 个区服：1(国服=官服+B服)、3(日服)、5(国际服)、6(港澳台)、7(韩服)、8(亚服)、9(北美服)；
# B服(2) 必须归一化为 1 发给后端，由响应体 data.server 反标真实归属（1=官服 / 2=B服）。
FRIEND_DETAIL_SERVERS: frozenset[int] = frozenset({1, 3, 5, 6, 7, 8, 9})
# 官网 FavorRank（/api/friends/findRank）仅认 3 个区服：1(国服=官服+B服)、3(日服)、4(国际服大区)
FIND_RANK_SERVERS: frozenset[int] = frozenset({1, 3, 4})

# 国际服 5 个独立子服选项（遇到「国际服 / 海外服 / 外服」等歧义统称时反问，绝不默认回退 5）
INTL_SERVER_CHOICES: tuple[tuple[int, str], ...] = (
    (5, "全球服"),
    (6, "港澳台"),
    (7, "韩服"),
    (8, "亚服"),
    (9, "北美服"),
)

# 好友详情 7 个标准区服选项（未提供区服时追问；国服 1 自动覆盖官服+B服无需拆问）
PLAYER_SERVER_CHOICES: tuple[tuple[int, str], ...] = (
    (1, "国服（官服/B服）"),
    (3, "日服"),
    (5, "全球服"),
    (6, "港澳台"),
    (7, "韩服"),
    (8, "亚服"),
    (9, "北美服"),
)


def normalize_friend_server(server: int | str | None) -> int:
    """将区服 ID 归一化为 /api/friends/find 等好友详情接口认可的枚举值（B服 2 -> 1）。"""
    n = _safe_int(server, 1)
    if n == 2:
        return 1
    return n if n in FRIEND_DETAIL_SERVERS else 1


def normalize_find_rank_server(server: int | str | None) -> int:
    """将区服 ID 归一化为 /api/friends/findRank 认可的枚举值（2 -> 1，5/6/7/8/9 -> 4）。"""
    n = _safe_int(server, 1)
    if n == 2:
        return 1
    if n in (5, 6, 7, 8, 9):
        return 4
    return n if n in FIND_RANK_SERVERS else 1

TIER_LABEL = {
    1: "一档",
    2: "二档",
    3: "三档",
}

# arona 自己的难度枚举（实测校准）：国服 season 21 三甲为 5/5/6，
# 正好对应大决战规则「一个甲开 TM，另外两个甲开 INS」，故 5=INS、6=TM。
DIFFICULTY_LABEL = {
    1: "Normal", 2: "Hard", 3: "VeryHard", 4: "HardCore",
    5: "INS", 6: "TM", 7: "LU", 8: "LU+",
}

# armorType → 玩家习惯叫法
#   0 / 2 / 5：由用户在真实榜单队伍上人工确认（红 / 蓝 / 紫）
#   1        ：由数据反推 —— 国服 23 期大决战只出现过 0/1/2/5 四个值，
#              大决战三色恰好是 红/黄/蓝/紫，扣掉已确认的三个，1 只能是黄甲。
#              交叉验证：type=0 的队伍输出为 Explosion、type=2 为 Mystic、type=5 为 Sonic。
#   其余值   ：回落成「甲N」，宁可不写也不写错。
ARMOR_LABEL = {
    0: "红甲",
    1: "黄甲",
    2: "蓝甲",
    5: "紫甲",
}

# 助战类型枚举（与官网 arona.icu 下拉 5 项及 /api/friends/assist_query assistType 严格一致；
# 实测大决战与总力战共用 2，assistType=19 返回 0 条）
DEFAULT_ASSIST_TYPE = 2
ASSIST_TYPE_LABEL = {
    2: "总力战",
    15: "战术考试",
    24: "无限制决战",
    11: "占领战",
    0: "全部",
}
# 追问编号顺序（1~5）
ASSIST_TYPE_CHOICES: tuple[tuple[int, str], ...] = (
    (2, "总力战（含大决战）"),
    (15, "战术考试"),
    (24, "无限制决战（制约解除）"),
    (11, "占领战"),
    (0, "全部"),
)

# 助战栏位类型（assistInfoList[].echelonType，经官网前端与线上实测校准）
ECHELON_LABEL = {
    2: "总力战",
    11: "占领战",
    15: "战术考试",
    24: "无限制决战",
}

_lock = threading.Lock()
_cache_lock = threading.Lock()
_pool_lock = threading.Lock()
_last_call = 0.0
_QUOTA_DOMAINS: tuple[str, ...] = ("friends", "raid")
_quota_blocked_until: dict[str, float] = {}
_QUOTA_COOLDOWN_S = 45.0

_PROXY_STRATEGIES: tuple[str, ...] = ("round_robin", "failover")
_DEFAULT_PROXY_STRATEGY = "round_robin"
_DEFAULT_PROXY_COOLDOWN_4003 = 300.0
_DEFAULT_PROXY_COOLDOWN_ERROR = 60.0
_DEFAULT_PROXY_COOLDOWN_BAN = 1800.0

# 多外部中转服务源配置热加载缓存与运行态冷却表（均由 _pool_lock 保护）
_proxy_cfg_cache: dict[str, tuple[tuple[int, int], dict]] = {}
_source_domain_cooldown: dict[tuple[tuple[str, str, str, str], str], float] = {}
_source_error_cooldown: dict[tuple[str, str, str, str], float] = {}
_source_quarantine: dict[tuple[str, str, str, str], float] = {}
_rr_cursor: dict[tuple[str, str], int] = {}
_last_call_by_target: dict[tuple[str, str, str, str], float] = {}

_cache: dict[str, tuple[float, object]] = {}
_CACHE_TTL = 300
_CACHE_MAX = 256

# 助战查询结果缓存（跨会话共享）：同一条件在 5 分钟内被再次查询时直接复用，
# 且每次命中都把过期时间往后推 5 分钟（滑动过期），避免热门条件反复打上游。
_assist_cache: dict[str, tuple[float, dict]] = {}
_ASSIST_TTL = 300
_ASSIST_MAX = 256


# ------------------------------------------------------------------ 缓存治理
def _cache_get(store: dict, key: str, ttl: float):
    now = time.time()
    with _cache_lock:
        hit = store.get(key)
        if not hit:
            return None
        if now - hit[0] >= ttl:
            store.pop(key, None)
            return None
        store[key] = (now, hit[1])  # 命中即续期（滑动过期）
        return hit[1]


def _cache_set(store: dict, key: str, value, ttl: float, max_size: int) -> None:
    now = time.time()
    with _cache_lock:
        expired = [k for k, (ts, _v) in store.items() if now - ts >= ttl]
        for k in expired:
            store.pop(k, None)
        store[key] = (now, value)
        if len(store) > max_size:
            overflow = len(store) - max_size
            victims = sorted(store.items(), key=lambda kv: kv[1][0])[:overflow]
            for k, _ in victims:
                store.pop(k, None)


def _cache_delete(store: dict, key: str) -> None:
    with _cache_lock:
        store.pop(key, None)


def _quota_domain(path: str) -> str:
    """按接口路径划分 4003 熔断冷却域：/api/friends/* 归为 friends，其余归为 raid。"""
    p = str(path or "").strip()
    return "friends" if p.startswith("/api/friends/") else "raid"


def clear_cache() -> dict:
    """清空客户端内存缓存（含底层响应缓存、助战结果缓存、各域 4003 熔断冷却与多源池冷却/轮询状态），返回清理前后计数。"""
    with _cache_lock:
        api_n = len(_cache)
        assist_n = len(_assist_cache)
        _cache.clear()
        _assist_cache.clear()
        _quota_blocked_until.clear()
    with _pool_lock:
        _proxy_cfg_cache.clear()
        _source_domain_cooldown.clear()
        _source_error_cooldown.clear()
        _source_quarantine.clear()
        _rr_cursor.clear()
        _last_call_by_target.clear()
    return {
        "api_cleared": api_n,
        "assist_cleared": assist_n,
        "total_cleared": api_n + assist_n,
    }


def is_quota_error(err: object) -> bool:
    s = str(err or "")
    return ("4003" in s) or ("额度" in s)


def is_fatal_auth_error(err: object) -> bool:
    s = str(err or "")
    return any(k in s for k in ("4003", "4005", "4007", "额度", "封禁", "token 无效"))


def quota_cooldown_remaining(domain: str | None = None) -> int:
    """返回指定域的 4003 熔断剩余冷却秒数；domain=None 时返回全部域中的最大剩余秒数（向后兼容）。"""
    now = time.time()
    with _cache_lock:
        if domain is not None:
            rem = float(_quota_blocked_until.get(str(domain), 0.0) or 0.0) - now
        else:
            rem = max((float(v or 0.0) - now for v in _quota_blocked_until.values()), default=0.0)
    return 0 if rem <= 0 else int(math.ceil(rem))


def _trip_quota_cooldown(seconds: float = _QUOTA_COOLDOWN_S, domain: str = "friends") -> None:
    dom = str(domain or "friends")
    until = time.time() + max(1.0, float(seconds))
    with _cache_lock:
        prev = float(_quota_blocked_until.get(dom, 0.0) or 0.0)
        _quota_blocked_until[dom] = max(prev, until)


def _count_active_source_cooldowns(now: float) -> int:
    with _pool_lock:
        for k in [k for k, v in _source_domain_cooldown.items() if float(v or 0.0) <= now]:
            _source_domain_cooldown.pop(k, None)
        for k in [k for k, v in _source_error_cooldown.items() if float(v or 0.0) <= now]:
            _source_error_cooldown.pop(k, None)
        for k in [k for k, v in _source_quarantine.items() if float(v or 0.0) <= now]:
            _source_quarantine.pop(k, None)
        return (
            len(_source_domain_cooldown)
            + len(_source_error_cooldown)
            + len(_source_quarantine)
        )


def cache_stats() -> dict:
    """返回 arona 进程内缓存统计（只读、零凭据；统计前自动剔除已过期条目）。"""
    now = time.time()
    with _cache_lock:
        for k in [k for k, (ts, _v) in _cache.items() if now - ts >= _CACHE_TTL]:
            _cache.pop(k, None)
        for k in [k for k, (ts, _v) in _assist_cache.items() if now - ts >= _ASSIST_TTL]:
            _assist_cache.pop(k, None)
        api_n = len(_cache)
        assist_n = len(_assist_cache)
        domains = list(_QUOTA_DOMAINS) + [
            d for d in _quota_blocked_until if d not in _QUOTA_DOMAINS
        ]
        cooldown_by_domain = {}
        for d in domains:
            rem = float(_quota_blocked_until.get(d, 0.0) or 0.0) - now
            cooldown_by_domain[d] = 0 if rem <= 0 else int(math.ceil(rem))
    source_cd_active = _count_active_source_cooldowns(now)
    return {
        "api_entries": api_n,
        "api_max": int(_CACHE_MAX),
        "api_ttl_s": int(_CACHE_TTL),
        "assist_entries": assist_n,
        "assist_max": int(_ASSIST_MAX),
        "assist_ttl_s": int(_ASSIST_TTL),
        "total_entries": api_n + assist_n,
        "last_call_ts": float(_last_call or 0.0),
        "quota_cooldown_by_domain": cooldown_by_domain,
        "source_cooldowns_active": source_cd_active,
    }


def _post_cache_key(path: str, body: dict) -> str:
    return path + json.dumps(body, sort_keys=True, ensure_ascii=False)


def _assist_key(
    server: int,
    student_id,
    page: int,
    size: int,
    min_star,
    min_level,
    min_weapon_star,
    min_ex_level,
    max_friend_count=None,
    min_weapon_level=None,
    echelon_type=None,
    sort=None,
) -> str:
    return json.dumps(
        [
            int(server), student_id, int(page), int(size),
            min_star, min_level, min_weapon_star, min_ex_level,
            max_friend_count, min_weapon_level, echelon_type, sort,
        ],
        ensure_ascii=False,
    )


def _safe_int(val, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ 鉴权与请求
def _token(data_dir: str | None = None) -> tuple[str, bool]:
    """返回 (token, 是否为测试 token)。"""
    if data_dir:
        p = os.path.join(data_dir, "arona_token.txt")
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    v = f.read().strip()
                if v:
                    return v, False
            except Exception:  # noqa: BLE001
                pass
    v = (os.environ.get("ARONA_TOKEN") or "").strip()
    if v:
        return v, False
    return TEST_TOKEN, True


_LABEL_SCHEME_RE = re.compile(r"://")
_LABEL_IPV4_RE = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")
_LABEL_IPV6_RE = re.compile(r"(?:\[[0-9a-fA-F:]+\]|(?:[0-9a-fA-F]{1,4}:){2,}[0-9a-fA-F:]*)")
_LABEL_PORT_RE = re.compile(r":\d{2,5}(?:\b|$)")
_LABEL_DOMAIN_RE = re.compile(r"\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.[a-z]{2,}\b", re.I)
_LABEL_QQ_TOKEN_RE = re.compile(r"\b\d{5,15}:\S+")
_LABEL_HEX_SECRET_RE = re.compile(r"\b[0-9a-f]{16,}\b", re.I)
_LABEL_SECRET_WORD_RE = re.compile(
    r"(?:ba-token|x-proxy-key|authorization|secret|token|api[_-]?key|proxy[_-]?key|passwd|password)",
    re.I,
)
_LABEL_OPAQUE_SECRET_RE = re.compile(r"^[A-Za-z0-9_+/=-]{24,}$")

_ERR_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.I)
_ERR_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_ERR_SECRET_HEADER_RE = re.compile(
    r"(?:ba-token\s+\S+|x-proxy-key\s*[:=]\s*\S+|authorization\s*[:=]\s*\S+)",
    re.I,
)
_ERR_QQ_TOKEN_RE = re.compile(r"\b\d{5,15}:[A-Za-z0-9_\-]{4,}\b")


def _parse_positive_float(val, default: float) -> float:
    if isinstance(val, bool) or val is None:
        return float(default)
    try:
        f = float(val)
    except (TypeError, ValueError):
        return float(default)
    if math.isnan(f) or math.isinf(f) or f <= 0:
        return float(default)
    return f


def _norm_proxy_path(data_dir: str | os.PathLike | None) -> str:
    if not data_dir:
        return ""
    return os.path.normcase(os.path.abspath(os.path.join(os.fspath(data_dir), PROXY_FILE)))


def _empty_proxy_pool() -> dict:
    return {
        "strategy": _DEFAULT_PROXY_STRATEGY,
        "endpoints": [],
        "cooldown_4003": float(_DEFAULT_PROXY_COOLDOWN_4003),
        "cooldown_error": float(_DEFAULT_PROXY_COOLDOWN_ERROR),
        "cooldown_ban": float(_DEFAULT_PROXY_COOLDOWN_BAN),
    }


def _source_state_key(cfg_path: str, ep: dict) -> tuple[str, str, str, str]:
    return (
        cfg_path,
        str(ep.get("id") or ""),
        str(ep.get("url") or ""),
        str(ep.get("key") or ""),
    )


def _prune_config_states_locked(
    cfg_path: str,
    valid_keys: set[tuple[str, str, str, str]],
) -> None:
    for k in [k for k in _source_domain_cooldown if k[0][0] == cfg_path and k[0] not in valid_keys]:
        _source_domain_cooldown.pop(k, None)
    for k in [k for k in _source_error_cooldown if k[0] == cfg_path and k not in valid_keys]:
        _source_error_cooldown.pop(k, None)
    for k in [k for k in _source_quarantine if k[0] == cfg_path and k not in valid_keys]:
        _source_quarantine.pop(k, None)
    for k in [k for k in _last_call_by_target if k[0] == cfg_path and k not in valid_keys]:
        _last_call_by_target.pop(k, None)
    if not valid_keys:
        for k in [k for k in _rr_cursor if k[0] == cfg_path]:
            _rr_cursor.pop(k, None)


def _sanitize_source_label(raw_name: str, fallback_id: str, url: str = "", key: str = "") -> str:
    """严格脱敏中转源显示名称：含 URL/域名/IP/端口/密钥特征时强制回退为匿名 source#N。"""
    s = str(raw_name or "").strip()
    if not s or len(s) > 32 or any(ord(c) < 32 for c in s):
        return fallback_id
    s_low = s.lower()
    if "localhost" in s_low:
        return fallback_id
    if key and (s == key or (len(key) >= 4 and key.lower() in s_low)):
        return fallback_id
    if url:
        if url.lower() in s_low:
            return fallback_id
        try:
            parsed = urllib.parse.urlparse(url)
            for part in (parsed.netloc, parsed.hostname):
                if part and len(part) >= 3 and part.lower() in s_low:
                    return fallback_id
        except Exception:  # noqa: BLE001
            pass
    if (
        _LABEL_SCHEME_RE.search(s)
        or _LABEL_IPV4_RE.search(s)
        or _LABEL_IPV6_RE.search(s)
        or _LABEL_PORT_RE.search(s)
        or _LABEL_DOMAIN_RE.search(s)
        or _LABEL_QQ_TOKEN_RE.search(s)
        or _LABEL_HEX_SECRET_RE.search(s)
        or _LABEL_SECRET_WORD_RE.search(s)
    ):
        return fallback_id
    if (
        _LABEL_OPAQUE_SECRET_RE.fullmatch(s)
        and any(c.isdigit() for c in s)
        and any(c.isalpha() for c in s)
    ):
        return fallback_id
    return s


def _sanitize_error_text(text: str, endpoints: list[dict] | None = None) -> str:
    """清理错误文本中可能残留的私密中转 URL、主机名、IP、Proxy Key 或 Token。"""
    s = str(text or "").strip()
    if not s:
        return "请求失败"
    secrets: list[str] = []
    for ep in endpoints or []:
        url = str(ep.get("url") or "")
        key = str(ep.get("key") or "")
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
        if key and len(key) >= 4:
            secrets.append(key)
    for sec in sorted({x for x in secrets if x}, key=len, reverse=True):
        s = s.replace(sec, "[已脱敏]")
    s = _ERR_SECRET_HEADER_RE.sub("[已脱敏]", s)
    s = _ERR_URL_RE.sub("[已脱敏地址]", s)
    s = _ERR_IPV4_RE.sub("[已脱敏主机]", s)
    s = _ERR_QQ_TOKEN_RE.sub("[已脱敏]", s)
    return s


def _parse_proxy_payload(cfg) -> dict:
    """解析单源对象 / 多源 proxies 对象 / 简洁数组三种 arona_proxy.json 配置格式。"""
    strategy = _DEFAULT_PROXY_STRATEGY
    cd_4003 = _DEFAULT_PROXY_COOLDOWN_4003
    cd_err = _DEFAULT_PROXY_COOLDOWN_ERROR
    cd_ban = _DEFAULT_PROXY_COOLDOWN_BAN
    raw_items: list = []

    if isinstance(cfg, list):
        raw_items = cfg
    elif isinstance(cfg, dict):
        st = str(cfg.get("strategy") or "").strip().lower()
        if st in _PROXY_STRATEGIES:
            strategy = st
        cd_4003 = _parse_positive_float(cfg.get("cooldown_4003"), _DEFAULT_PROXY_COOLDOWN_4003)
        cd_err = _parse_positive_float(cfg.get("cooldown_error"), _DEFAULT_PROXY_COOLDOWN_ERROR)
        cd_ban = _parse_positive_float(cfg.get("cooldown_ban"), _DEFAULT_PROXY_COOLDOWN_BAN)
        if isinstance(cfg.get("proxies"), list):
            raw_items = cfg["proxies"]
        elif cfg.get("url") is not None:
            raw_items = [cfg]

    endpoints: list[dict] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        if item.get("enabled") is False:
            continue
        raw_url = item.get("url")
        url = str(raw_url or "").strip().rstrip("/") if isinstance(raw_url, str) else ""
        if not url:
            continue
        sid = f"source#{len(endpoints)}"
        raw_name = str(item.get("name") or "").strip()
        key = str(item.get("key") or "").strip()
        endpoints.append(
            {
                "id": sid,
                "name": raw_name or sid,
                "url": url,
                "key": key,
            }
        )

    return {
        "strategy": strategy,
        "endpoints": endpoints,
        "cooldown_4003": float(cd_4003),
        "cooldown_error": float(cd_err),
        "cooldown_ban": float(cd_ban),
    }


def _proxy_pool(data_dir: str | None) -> dict:
    """按 (path, mtime_ns, size) 热加载并解析多外部中转服务源配置（改配置免重启）。"""
    cfg_path = _norm_proxy_path(data_dir)
    if not cfg_path:
        return _empty_proxy_pool()
    try:
        st = os.stat(cfg_path)
    except OSError:
        with _pool_lock:
            _proxy_cfg_cache.pop(cfg_path, None)
            _prune_config_states_locked(cfg_path, set())
        return _empty_proxy_pool()

    sig = (st.st_mtime_ns, st.st_size)
    with _pool_lock:
        cached = _proxy_cfg_cache.get(cfg_path)
        if cached is not None and cached[0] == sig:
            base = cached[1]
            return {
                "strategy": base["strategy"],
                "endpoints": [dict(ep) for ep in base["endpoints"]],
                "cooldown_4003": base["cooldown_4003"],
                "cooldown_error": base["cooldown_error"],
                "cooldown_ban": base["cooldown_ban"],
            }

    try:
        with open(cfg_path, encoding="utf-8") as f:
            raw_cfg = json.load(f)
        parsed = _parse_proxy_payload(raw_cfg)
    except Exception:  # noqa: BLE001
        with _pool_lock:
            _proxy_cfg_cache.pop(cfg_path, None)
            _prune_config_states_locked(cfg_path, set())
        return _empty_proxy_pool()

    valid_keys = {_source_state_key(cfg_path, ep) for ep in parsed["endpoints"]}
    with _pool_lock:
        _proxy_cfg_cache[cfg_path] = (sig, parsed)
        _prune_config_states_locked(cfg_path, valid_keys)
    return {
        "strategy": parsed["strategy"],
        "endpoints": [dict(ep) for ep in parsed["endpoints"]],
        "cooldown_4003": parsed["cooldown_4003"],
        "cooldown_error": parsed["cooldown_error"],
        "cooldown_ban": parsed["cooldown_ban"],
    }


def _proxy_cfg(data_dir: str | None) -> tuple[str, str] | None:
    """读取 HTTPS 转发配置（向后兼容旧签名）：存在至少 1 个有效源时返回首个 (url, key)。"""
    pool = _proxy_pool(data_dir)
    endpoints = pool["endpoints"]
    if endpoints:
        first = endpoints[0]
        return first["url"], first["key"]
    return None


def proxy_pool_status(data_dir: str | None = None) -> dict:
    """返回严格脱敏的多外部中转源池健康状态（严禁包含任何 URL、域名、IP、端口或 key）。"""
    pool = _proxy_pool(data_dir)
    endpoints = pool["endpoints"]
    if not endpoints:
        return {
            "mode": "direct",
            "strategy": "direct",
            "source_count": 0,
            "healthy_friends": 0,
            "healthy_raid": 0,
            "sources": [],
        }

    cfg_path = _norm_proxy_path(data_dir)
    now = time.time()
    sources: list[dict] = []
    healthy_friends = 0
    healthy_raid = 0

    with _pool_lock:
        for ep in endpoints:
            sk = _source_state_key(cfg_path, ep)

            q_rem = float(_source_quarantine.get(sk, 0.0) or 0.0) - now
            if q_rem <= 0:
                _source_quarantine.pop(sk, None)
                q_s = 0
            else:
                q_s = int(math.ceil(q_rem))

            err_rem = float(_source_error_cooldown.get(sk, 0.0) or 0.0) - now
            if err_rem <= 0:
                _source_error_cooldown.pop(sk, None)
                err_s = 0
            else:
                err_s = int(math.ceil(err_rem))

            f_rem = float(_source_domain_cooldown.get((sk, "friends"), 0.0) or 0.0) - now
            if f_rem <= 0:
                _source_domain_cooldown.pop((sk, "friends"), None)
                f_s = 0
            else:
                f_s = int(math.ceil(f_rem))

            r_rem = float(_source_domain_cooldown.get((sk, "raid"), 0.0) or 0.0) - now
            if r_rem <= 0:
                _source_domain_cooldown.pop((sk, "raid"), None)
                r_s = 0
            else:
                r_s = int(math.ceil(r_rem))

            if q_s == 0 and err_s == 0 and f_s == 0:
                healthy_friends += 1
            if q_s == 0 and err_s == 0 and r_s == 0:
                healthy_raid += 1

            safe_label = _sanitize_source_label(
                ep.get("name", ""),
                ep["id"],
                url=ep.get("url", ""),
                key=ep.get("key", ""),
            )
            sources.append(
                {
                    "id": ep["id"],
                    "label": safe_label,
                    "configured": True,
                    "key_configured": bool(ep.get("key")),
                    "friends_cooldown_s": f_s,
                    "raid_cooldown_s": r_s,
                    "error_cooldown_s": err_s,
                    "quarantined_s": q_s,
                }
            )

    return {
        "mode": "proxy",
        "strategy": pool["strategy"],
        "source_count": len(sources),
        "healthy_friends": healthy_friends,
        "healthy_raid": healthy_raid,
        "sources": sources,
    }


def _select_proxy_candidates(
    cfg_path: str,
    pool: dict,
    domain: str,
) -> tuple[list[dict], int]:
    """按策略与当前域健康状态选出本次请求的候选外部源列表（隔离源绝不探测）。"""
    endpoints = pool["endpoints"]
    n = len(endpoints)
    if n == 0:
        return [], 0

    now = time.time()
    healthy_indices: list[int] = []
    cooled_candidates: list[tuple[float, int]] = []
    quarantined_rems: list[float] = []

    with _pool_lock:
        for idx, ep in enumerate(endpoints):
            sk = _source_state_key(cfg_path, ep)
            q_rem = float(_source_quarantine.get(sk, 0.0) or 0.0) - now
            if q_rem > 0:
                quarantined_rems.append(q_rem)
                continue
            _source_quarantine.pop(sk, None)

            err_rem = float(_source_error_cooldown.get(sk, 0.0) or 0.0) - now
            if err_rem <= 0:
                _source_error_cooldown.pop(sk, None)
                err_rem = 0.0

            dom_rem = float(_source_domain_cooldown.get((sk, domain), 0.0) or 0.0) - now
            if dom_rem <= 0:
                _source_domain_cooldown.pop((sk, domain), None)
                dom_rem = 0.0

            rem = max(err_rem, dom_rem)
            if rem <= 0:
                healthy_indices.append(idx)
            else:
                cooled_candidates.append((rem, idx))

        if healthy_indices:
            if pool["strategy"] == "failover":
                return [endpoints[i] for i in healthy_indices], 0
            cur_key = (cfg_path, domain)
            start = _rr_cursor.get(cur_key, 0) % n
            healthy_set = set(healthy_indices)
            rotated = [
                (start + off) % n
                for off in range(n)
                if (start + off) % n in healthy_set
            ]
            _rr_cursor[cur_key] = (rotated[0] + 1) % n
            return [endpoints[i] for i in rotated], 0

        if cooled_candidates:
            cooled_candidates.sort(key=lambda item: (item[0], item[1]))
            return [endpoints[cooled_candidates[0][1]]], 0

        min_q = int(math.ceil(min(quarantined_rems))) if quarantined_rems else 1
        return [], max(1, min_q)


def _mark_source_domain_cooldown(cfg_path: str, ep: dict, domain: str, seconds: float) -> None:
    sk = _source_state_key(cfg_path, ep)
    until = time.time() + max(1.0, float(seconds))
    with _pool_lock:
        prev = float(_source_domain_cooldown.get((sk, domain), 0.0) or 0.0)
        _source_domain_cooldown[(sk, domain)] = max(prev, until)


def _mark_source_error_cooldown(cfg_path: str, ep: dict, seconds: float) -> None:
    sk = _source_state_key(cfg_path, ep)
    until = time.time() + max(1.0, float(seconds))
    with _pool_lock:
        prev = float(_source_error_cooldown.get(sk, 0.0) or 0.0)
        _source_error_cooldown[sk] = max(prev, until)


def _mark_source_quarantine(cfg_path: str, ep: dict, seconds: float) -> None:
    sk = _source_state_key(cfg_path, ep)
    until = time.time() + max(1.0, float(seconds))
    with _pool_lock:
        prev = float(_source_quarantine.get(sk, 0.0) or 0.0)
        _source_quarantine[sk] = max(prev, until)


def _clear_source_transient_cooldown(cfg_path: str, ep: dict, domain: str) -> None:
    sk = _source_state_key(cfg_path, ep)
    with _pool_lock:
        _source_domain_cooldown.pop((sk, domain), None)
        _source_error_cooldown.pop(sk, None)


def _all_sources_4003_or_quarantined(cfg_path: str, endpoints: list[dict], domain: str) -> bool:
    now = time.time()
    with _pool_lock:
        for ep in endpoints:
            sk = _source_state_key(cfg_path, ep)
            in_q = float(_source_quarantine.get(sk, 0.0) or 0.0) > now
            in_4003 = float(_source_domain_cooldown.get((sk, domain), 0.0) or 0.0) > now
            if not (in_q or in_4003):
                return False
    return bool(endpoints)


def _format_error(code, message: str | None) -> str:
    msg = message or f"code={code}"
    if code == 4002:
        msg += "（需在 arona.icu 完成「数据来源备注」声明）"
    elif code == 4003:
        msg += "（请求过于频繁或额度用尽，请稍后再试）"
    elif code == 4005:
        msg += "（账号或 IP 已被封禁，请停止请求并核对出口 IP）"
    elif code == 4007:
        msg += "（token 无效，或已绑定到别的 IP）"
    return msg


def _post_direct(
    path: str,
    payload: bytes,
    data_dir: str | None,
    domain: str,
    cache_key: str,
    use_cache: bool,
) -> dict:
    global _last_call
    token, _is_test = _token(data_dir)
    url = BASE + path
    headers = {
        "Authorization": f"ba-token {token}",
        "Content-Type": "application/json",
        "User-Agent": "astrbot-ba-wiki/0.9",
    }
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with _lock:
        wait = MIN_INTERVAL - (time.time() - _last_call)
        if wait > 0:
            time.sleep(wait)
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = json.loads(resp.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", "ignore")
            try:
                err_json = json.loads(err_body)
                if isinstance(err_json, dict) and (err_json.get("message") or err_json.get("code")):
                    err_code = err_json.get("code", exc.code)
                    if err_code == 4003:
                        _trip_quota_cooldown(domain=domain)
                    raise RuntimeError(
                        _format_error(err_code, err_json.get("message"))
                    ) from exc
            except json.JSONDecodeError:
                pass
            raise RuntimeError(f"HTTP {exc.code}") from exc
        finally:
            _last_call = time.time()

    if raw.get("code") != 200:
        if raw.get("code") == 4003:
            _trip_quota_cooldown(domain=domain)
        raise RuntimeError(_format_error(raw.get("code"), raw.get("message")))

    if use_cache:
        _cache_set(_cache, cache_key, raw, _CACHE_TTL, _CACHE_MAX)
    return raw


def _post(
    path: str,
    body: dict,
    data_dir: str | None = None,
    *,
    use_cache: bool = True,
) -> dict:
    global _last_call
    key = _post_cache_key(path, body)
    if use_cache:
        hit = _cache_get(_cache, key, _CACHE_TTL)
        if hit is not None:
            return hit  # type: ignore[return-value]

    domain = _quota_domain(path)
    rem_cd = quota_cooldown_remaining(domain)
    if rem_cd > 0:
        raise RuntimeError(
            f"code=4003 什亭之匣令牌额度暂用尽，冷却保护中（{domain} 域约 {rem_cd}s 后自动恢复，请勿重复请求）"
        )

    payload = json.dumps(body).encode()
    pool = _proxy_pool(data_dir)
    endpoints = pool["endpoints"]
    if not endpoints:
        return _post_direct(path, payload, data_dir, domain, key, use_cache)

    cfg_path = _norm_proxy_path(data_dir)
    candidates, min_q = _select_proxy_candidates(cfg_path, pool, domain)
    if not candidates:
        raise RuntimeError(
            f"code=4005 所有外部中转源均处于封禁/鉴权隔离冷却中（约 {min_q}s 后恢复，请检查中转配置与密钥）"
        )

    saw_4003 = False
    last_4003_msg = ""
    last_err_msg = ""

    for ep in candidates:
        sk = _source_state_key(cfg_path, ep)
        url = ep["url"] + path
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "astrbot-ba-wiki/0.9",
            "X-Proxy-Key": ep["key"],
        }
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")

        raw = None
        with _lock:
            with _pool_lock:
                last_t = float(_last_call_by_target.get(sk, 0.0) or 0.0)
            wait = MIN_INTERVAL - (time.time() - last_t)
            if wait > 0:
                time.sleep(wait)
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    resp_text = resp.read().decode("utf-8", "ignore")
                try:
                    raw = json.loads(resp_text)
                except json.JSONDecodeError:
                    _mark_source_error_cooldown(cfg_path, ep, pool["cooldown_error"])
                    last_err_msg = "中转响应不是合法 JSON"
                    continue
                if not isinstance(raw, dict):
                    _mark_source_error_cooldown(cfg_path, ep, pool["cooldown_error"])
                    last_err_msg = "中转响应格式无效"
                    continue
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", "ignore")
                err_json = None
                try:
                    parsed_err = json.loads(err_body)
                    if isinstance(parsed_err, dict):
                        err_json = parsed_err
                except json.JSONDecodeError:
                    pass

                body_code = err_json.get("code") if err_json else None
                body_msg = err_json.get("message") if err_json else None

                if exc.code == 401:
                    _mark_source_quarantine(cfg_path, ep, pool["cooldown_ban"])
                    last_err_msg = "HTTP 401（中转密钥校验失败，该源已隔离）"
                    continue
                if body_code == 4003:
                    _mark_source_domain_cooldown(cfg_path, ep, domain, pool["cooldown_4003"])
                    saw_4003 = True
                    last_4003_msg = _sanitize_error_text(_format_error(4003, body_msg), endpoints)
                    last_err_msg = last_4003_msg
                    continue
                if body_code in (4005, 4007):
                    _mark_source_quarantine(cfg_path, ep, pool["cooldown_ban"])
                    last_err_msg = _sanitize_error_text(_format_error(body_code, body_msg), endpoints)
                    continue
                if exc.code in (502, 503, 504):
                    _mark_source_error_cooldown(cfg_path, ep, pool["cooldown_error"])
                    last_err_msg = f"HTTP {exc.code}"
                    continue

                if err_json and (body_msg or body_code is not None):
                    err_code = body_code if body_code is not None else exc.code
                    raise RuntimeError(
                        _sanitize_error_text(_format_error(err_code, body_msg), endpoints)
                    ) from None
                raise RuntimeError(f"HTTP {exc.code}") from None
            except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
                _mark_source_error_cooldown(cfg_path, ep, pool["cooldown_error"])
                last_err_msg = _sanitize_error_text(str(exc) or "网络请求失败", endpoints)
                continue
            finally:
                now_done = time.time()
                _last_call = now_done
                with _pool_lock:
                    _last_call_by_target[sk] = now_done

        code = raw.get("code")
        if code == 200:
            _clear_source_transient_cooldown(cfg_path, ep, domain)
            if use_cache:
                _cache_set(_cache, key, raw, _CACHE_TTL, _CACHE_MAX)
            return raw
        if code == 4003:
            _mark_source_domain_cooldown(cfg_path, ep, domain, pool["cooldown_4003"])
            saw_4003 = True
            last_4003_msg = _sanitize_error_text(_format_error(4003, raw.get("message")), endpoints)
            last_err_msg = last_4003_msg
            continue
        if code in (4005, 4007):
            _mark_source_quarantine(cfg_path, ep, pool["cooldown_ban"])
            last_err_msg = _sanitize_error_text(_format_error(code, raw.get("message")), endpoints)
            continue

        # 确定性业务错误码（如 3005 / 3025 / 60017 / 4002 等）：不切换源、不重试，直接返回/抛出
        _clear_source_transient_cooldown(cfg_path, ep, domain)
        raise RuntimeError(
            _sanitize_error_text(_format_error(code, raw.get("message")), endpoints)
        )

    if saw_4003 and _all_sources_4003_or_quarantined(cfg_path, endpoints, domain):
        _trip_quota_cooldown(domain=domain)
        raise RuntimeError(last_4003_msg or _format_error(4003, "额度用尽"))
    raise RuntimeError(last_err_msg or "所有外部中转源请求失败")


# ------------------------------------------------------------------ 赛期辅助
def _season_status(season_info: dict | None, now: str | None = None) -> str:
    if not isinstance(season_info, dict):
        return "unknown"
    now = now or time.strftime("%Y-%m-%d %H:%M")
    start = str(season_info.get("startTime") or "")
    end = str(season_info.get("endTime") or "")
    if not start:
        return "unknown"
    if start > now:
        return "upcoming"
    if end and now > end:
        return "ended"
    return "ongoing"


def _pick_current_season(seasons: list[dict], now: str | None = None) -> dict | None:
    """从赛期列表中选出当前进行中赛期；无进行中则选最近已开始的赛期，避免误选未来预告。"""
    if not seasons:
        return None
    now = now or time.strftime("%Y-%m-%d %H:%M")
    ordered = sorted(
        seasons,
        key=lambda s: (str(s.get("startTime") or ""), _safe_int(s.get("season"), -999)),
        reverse=True,
    )
    # 1. 进行中：startTime <= now <= endTime
    for s in ordered:
        start = str(s.get("startTime") or "")
        end = str(s.get("endTime") or "9999")
        if start and start <= now <= end:
            return s
    # 2. 最近已开始/已结束：startTime <= now（含无 startTime 的兼容数据）
    for s in ordered:
        start = str(s.get("startTime") or "")
        if not start or start <= now:
            return s
    # 3. 全部是未来赛期时，退回到最近即将开始的一期
    return ordered[-1]


def _pick_next_season(seasons: list[dict], now: str | None = None) -> dict | None:
    """从赛期列表中选出距离现在最近的未来预告赛期（startTime > now）。"""
    if not seasons:
        return None
    now = now or time.strftime("%Y-%m-%d %H:%M")
    upcoming = [s for s in seasons if str(s.get("startTime") or "") > now]
    if not upcoming:
        return None
    return min(
        upcoming,
        key=lambda s: (str(s.get("startTime") or ""), _safe_int(s.get("season"), 10**9)),
    )


def _season_range(meta: dict | None) -> str | None:
    if not isinstance(meta, dict):
        return None
    st = meta.get("startTime")
    et = meta.get("endTime")
    if st or et:
        return f"{st or '?'} ~ {et or '?'}"
    return None


def _armor_name(armor_type) -> str:
    return ARMOR_LABEL.get(armor_type, f"甲{armor_type}")


def _pack_characters(chars: list[dict] | None) -> list[dict]:
    return [
        {
            "id": c.get("uniqueId"),
            "star": c.get("starGrade"),
            "level": c.get("level"),
            "weapon_star": c.get("weaponStarGrade"),
            "borrowed": bool(c.get("isAssist")),
            "slot": c.get("slotIndex"),
        }
        for c in (chars or [])
        if isinstance(c, dict)
    ]


def _parse_tier_lines(items: list[dict] | None) -> list[dict]:
    rows = [x for x in (items or []) if isinstance(x, dict) and x.get("rank")]
    rows.sort(key=lambda x: _safe_int(x.get("rank"), 10**9))
    out: list[dict] = []
    for idx, item in enumerate(rows, start=1):
        bt = str(item.get("battleTime") or "").strip()
        if bt == "00:00":
            bt = ""
        out.append({
            "tier": idx,
            "label": TIER_LABEL.get(idx, f"{idx}档"),
            "rank": _safe_int(item.get("rank"), 0),
            "score": _safe_int(item.get("bestRankingPoint"), 0),
            "hard": str(item.get("hard") or "").strip(),
            "battle_time": bt,
        })
    return out


def _parse_difficulties(items: list[dict] | None) -> tuple[list[dict], int | None]:
    """解析 `/api/v2/rank/list_by_last_rank` 返回的各难度边界与总参与人数。

    上游字段约定（Apipost `UserRankLabelInfo`）：
      - `dataType == 1, tryNumber == 0`：该难度最高排名（上边界）
      - `dataType == 0, tryNumber == 0`：该难度最低排名（下边界）
      - `tryNumber >= 1`：按出刀数拆分的子边界（本汇总不混入总人数计算）
    """
    rows = [x for x in (items or []) if isinstance(x, dict) and x.get("hard")]
    if not rows:
        return [], None

    total_players = max((_safe_int(x.get("rank"), 0) for x in rows), default=0) or None
    has_any_label = any(x.get("labelInfo") for x in rows)

    order: list[str] = []
    buckets: dict[str, dict] = {}

    for row in rows:
        hard = str(row.get("hard") or "").strip()
        if not hard:
            continue
        if hard not in buckets:
            order.append(hard)
            buckets[hard] = {
                "hard": hard,
                "first_rank": None,
                "last_rank": None,
                "count": None,
                "max_score": None,
                "min_score": None,
                "best_time": "",
                "last_time": "",
            }
        b = buckets[hard]
        rank = _safe_int(row.get("rank"), 0) or None
        score = _safe_int(row.get("bestRankingPoint"), 0) or None
        bt = str(row.get("battleTime") or "").strip()
        labels = row.get("labelInfo") or []

        if has_any_label:
            is_upper = any(
                isinstance(lb, dict) and lb.get("dataType") == 1 and lb.get("tryNumber") == 0
                for lb in labels
            )
            is_lower = any(
                isinstance(lb, dict) and lb.get("dataType") == 0 and lb.get("tryNumber") == 0
                for lb in labels
            )
            if is_upper:
                b["first_rank"] = rank
                b["max_score"] = score
                b["best_time"] = bt
            if is_lower:
                b["last_rank"] = rank
                b["min_score"] = score
                b["last_time"] = bt
        else:
            b["last_rank"] = rank
            b["min_score"] = score
            b["last_time"] = bt

    out: list[dict] = []
    prev_last = 0
    for hard in order:
        b = buckets[hard]
        fr, lr = b["first_rank"], b["last_rank"]
        if fr is not None and lr is not None and lr >= fr:
            b["count"] = lr - fr + 1
        elif not has_any_label and lr is not None and lr >= prev_last:
            b["first_rank"] = prev_last + 1
            b["count"] = lr - prev_last
        if lr is not None:
            prev_last = lr
        out.append(b)
    return out, total_players


def _extract_rank_records(data, season: int) -> list[dict]:
    """统一抽取 list_1 / list_20001 返回的记录列表（兼容按期数映射、单对象、数组）。"""
    if isinstance(data, dict):
        if data.get("rank"):
            records = [data]
        else:
            rec = data.get(str(season))
            if isinstance(rec, dict):
                records = [rec]
            else:
                records = [v for v in data.values() if isinstance(v, dict)]
    elif isinstance(data, list):
        records = [v for v in data if isinstance(v, dict)]
    else:
        records = []
    records = [r for r in records if r.get("rank")]
    records.sort(key=lambda r: _safe_int(r.get("rank"), 10**9))
    return records


def _extract_teams(record: dict) -> dict[int, dict]:
    """从一条大决战玩家记录里抽出每个甲最优一次尝试的配队（前排 4 + 后排支援 2）。"""
    out: dict[int, dict] = {}
    for group in record.get("tryNumberInfos") or []:
        if not isinstance(group, dict):
            continue
        gi = group.get("bossGroupIndex")
        best = None
        for attempt in group.get("tryNumberInfos") or []:
            if not isinstance(attempt, dict):
                continue
            mains = attempt.get("mainCharacters") or []
            if not mains:
                continue
            score = group.get("bestRankingPoint") or 0
            if best is None or score > best[0]:
                best = (score, mains, attempt.get("supportCharacters") or [], attempt.get("tryNumber"))
        if best:
            out[gi] = {
                "best_point": best[0],
                "try": best[3],
                "characters": _pack_characters(best[1]),
                "support": _pack_characters(best[2]),
            }
    return out


def _extract_raid_tries(record: dict) -> list[dict]:
    """从一条总力战玩家记录里抽出各刀配队（前排 4 + 后排支援 2）。"""
    out: list[dict] = []
    for attempt in record.get("tryNumberInfos") or []:
        if not isinstance(attempt, dict):
            continue
        mains = _pack_characters(attempt.get("mainCharacters"))
        sups = _pack_characters(attempt.get("supportCharacters"))
        if not mains and not sups:
            continue
        out.append({
            "try": attempt.get("tryNumber"),
            "characters": mains,
            "support": sups,
        })
    out.sort(key=lambda t: _safe_int(t.get("try"), 10**9))
    return out


def _fmt_timestamp_ms(ts) -> str:
    val = _safe_int(ts, 0)
    if val <= 0:
        return ""
    sec = val / 1000.0 if val > 10**11 else float(val)
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(sec))
    except Exception:  # noqa: BLE001
        return ""


def _resolve_actual_server(raw_data, fallback_srv: int) -> int:
    """优先使用接口响应体 data.server 标注真实归属区服（如国服合并查询返回 2=B服）。"""
    if isinstance(raw_data, dict) and raw_data.get("server") is not None:
        sv = _safe_int(raw_data.get("server"), 0)
        if sv in SERVER_NAME:
            return sv
    return fallback_srv if fallback_srv in SERVER_NAME else 1


def _parse_friend_data(data, friend_code: str) -> tuple[dict | None, list[dict]]:
    """解析 FriendsAssistView，返回 (profile, assists)。"""
    if not isinstance(data, dict) or not data:
        return None, []
    assists: list[dict] = []
    for a in data.get("assistInfoList") or []:
        if not isinstance(a, dict):
            continue
        et = a.get("echelonType")
        gear = a.get("gearInfo") if isinstance(a.get("gearInfo"), dict) else {}
        assists.append({
            "id": a.get("uniqueId"),
            "star": a.get("starGrade"),
            "level": a.get("level"),
            "favor_rank": a.get("favorRank"),
            "weapon_star": a.get("weaponStarGrade"),
            "weapon_level": a.get("weaponLevel"),
            "ex_skill": a.get("exSkillLevel"),
            "public_skill": a.get("publicSkillLevel"),
            "passive": a.get("passiveSkillLevel"),
            "extra_passive": a.get("extraPassiveSkillLevel"),
            "echelon_type": et,
            "echelon_label": ECHELON_LABEL.get(et, f"助战位{et}" if et is not None else ""),
            "slot": a.get("slotIndex"),
            "gear_tier": gear.get("tier", 0),
        })
    srv_val = _safe_int(data.get("server"), 0)
    profile = {
        "nickname": data.get("nickname") or "",
        "friend_code": data.get("friendCode") or friend_code,
        "level": data.get("level"),
        "clan_name": data.get("clanName") or "",
        "comment": data.get("comment") or "",
        "friend_count": data.get("friendCount"),
        "max_favor_rank": data.get("maxFavorRank"),
        "represent_character_id": data.get("representCharacterUniqueId"),
        "normal_stage": data.get("lastNormalCampaignClearStageId"),
        "hard_stage": data.get("lastHardCampaignClearStageId"),
        "updated_at": _fmt_timestamp_ms(data.get("updateTime")),
        "assist_count": len(assists),
    }
    if srv_val in SERVER_NAME:
        profile["server_id"] = srv_val
        profile["server"] = SERVER_NAME[srv_val]
    return profile, assists


# ------------------------------------------------------------------ 总力战查询
def raid_seasons(server: int = 1, data_dir: str | None = None) -> list[dict]:
    """查询总力战赛期列表（`/api/season/list`，上游按期数倒序，可能包含未来预告期）。"""
    raw = _post("/api/season/list", {"server": int(server)}, data_dir)
    return raw.get("data") or []


def current_raid_season(server: int = 1, data_dir: str | None = None) -> dict | None:
    """获取当前进行中或最近一期已开始的总力战赛期（自动跳过未来预告期）。"""
    seasons = raid_seasons(server, data_dir)
    return _pick_current_season(seasons)


def next_raid_season(server: int = 1, data_dir: str | None = None) -> dict | None:
    """获取最近一期总力战未来预告赛期（无预告则返回 None）。"""
    seasons = raid_seasons(server, data_dir)
    return _pick_next_season(seasons)


def raid_summary(
    server: int = 1,
    season: int | None = None,
    tier: int = 1,
    top: int = 3,
    data_dir: str | None = None,
) -> dict:
    """总力战综合查询：聚合赛期（含下期预告）、档线、各难度人数/最低分与榜首配队。

    子接口（`list_top` / `list_by_last_rank` / `list_{tier}`）各自独立优雅降级，
    单个子接口失败不会导致整体崩溃。
    """
    srv = int(server)
    seasons = raid_seasons(srv, data_dir)
    now = time.strftime("%Y-%m-%d %H:%M")

    meta = None
    if season is None:
        meta = _pick_current_season(seasons, now)
        if not meta:
            raise RuntimeError("拿不到总力战赛期")
        season_id = _safe_int(meta.get("season"), 0)
    else:
        season_id = int(season)
        meta = next((s for s in seasons if _safe_int(s.get("season"), -999) == season_id), None)

    upcoming = _pick_next_season(seasons, now)
    next_info = None
    if upcoming and _safe_int(upcoming.get("season"), -999) != season_id:
        next_info = {
            "season": _safe_int(upcoming.get("season"), 0),
            "boss": upcoming.get("boss") or "",
            "boss_id": upcoming.get("bossId"),
            "map": (upcoming.get("map") or {}).get("value") or "",
            "season_range": _season_range(upcoming),
        }

    errors: list[str] = []

    # 1. 一二三档分数线
    tier_lines: list[dict] = []
    try:
        raw_top = _post("/api/v2/rank/list_top", {"server": srv, "season": season_id}, data_dir)
        tier_lines = _parse_tier_lines(raw_top.get("data"))
    except Exception as exc:  # noqa: BLE001
        errors.append(f"档线：{exc}")

    # 2. 各难度通关人数与最低分
    difficulties: list[dict] = []
    total_players: int | None = None
    try:
        raw_last = _post("/api/v2/rank/list_by_last_rank", {"server": srv, "season": season_id}, data_dir)
        difficulties, total_players = _parse_difficulties(raw_last.get("data"))
    except Exception as exc:  # noqa: BLE001
        errors.append(f"难度统计：{exc}")

    # 3. 榜首 / 指定档位配队（/api/v2/rank/list_1 或 list_20001 等）
    players: list[dict] = []
    rank_path = "/api/v2/rank/list_1" if int(tier) == 1 else f"/api/v2/rank/list_{int(tier)}"
    try:
        raw_rank = _post(rank_path, {"server": srv, "season": season_id}, data_dir)
        records = _extract_rank_records(raw_rank.get("data"), season_id)
        for r in records[: max(1, int(top))]:
            players.append({
                "rank": r.get("rank"),
                "nickname": r.get("nickname"),
                "score": r.get("bestRankingPoint"),
                "level": r.get("level"),
                "hard": str(r.get("hard") or "").strip(),
                "battle_time": str(r.get("battleTime") or "").strip(),
                "tier": r.get("tier"),
                "tries": _extract_raid_tries(r),
            })
    except Exception as exc:  # noqa: BLE001
        errors.append(f"榜首配队：{exc}")

    notice: str | None = None
    if not tier_lines and not difficulties and not players:
        if errors:
            notice = f"该服本期暂无实时榜单数据（{errors[0]}）"
        else:
            notice = "该服本期暂无实时榜单数据"
    elif errors:
        notice = "部分子数据暂不可用（" + "；".join(errors) + "）"

    return {
        "ok": True,
        "server": SERVER_NAME.get(srv, str(srv)),
        "server_id": srv,
        "season": season_id,
        "boss": (meta.get("boss") or "") if meta else "",
        "boss_id": meta.get("bossId") if meta else None,
        "map": ((meta.get("map") or {}).get("value") or "") if meta else "",
        "season_range": _season_range(meta),
        "status": _season_status(meta, now),
        "next_season": next_info,
        "tier_lines": tier_lines,
        "total_players": total_players,
        "difficulties": difficulties,
        "players": players,
        "notice": notice,
        "attribution": ATTRIBUTION,
    }


# ------------------------------------------------------------------ 大决战查询
def eliminate_seasons(server: int = 1, data_dir: str | None = None) -> list[dict]:
    raw = _post("/api/season/eliminate_raid_season_list", {"server": int(server)}, data_dir)
    return raw.get("data") or []


def current_season(server: int = 1, data_dir: str | None = None) -> dict | None:
    seasons = eliminate_seasons(server, data_dir)
    return _pick_current_season(seasons)


def next_season(server: int = 1, data_dir: str | None = None) -> dict | None:
    """获取最近一期大决战未来预告赛期（无预告则返回 None）。"""
    seasons = eliminate_seasons(server, data_dir)
    return _pick_next_season(seasons)


def eliminate_tier_lines(
    server: int = 1,
    season: int | None = None,
    data_dir: str | None = None,
) -> list[dict]:
    """查询大决战一二三档分数线（`/api/eliminate_raid_rank/list_top`）。"""
    srv = int(server)
    if season is None:
        cur = current_season(srv, data_dir)
        if not cur:
            return []
        season = _safe_int(cur.get("season"), 0)
    raw = _post(
        "/api/eliminate_raid_rank/list_top",
        {"server": srv, "season": int(season)},
        data_dir,
    )
    return _parse_tier_lines(raw.get("data"))


def rank_players(
    server: int = 1,
    season: int | None = None,
    tier: int = 1,
    top: int = 3,
    data_dir: str | None = None,
) -> dict:
    """取某一档（1=一档，20001=二档…）前 top 名玩家及其各甲配队，附大决战档线。"""
    srv = int(server)
    if season is None:
        cur = current_season(srv, data_dir)
        if not cur:
            raise RuntimeError("拿不到大决战赛期")
        season = int(cur["season"])

    path = "/api/eliminate_raid_rank/list_1" if tier == 1 else f"/api/eliminate_raid_rank/list_{tier}"
    raw = _post(path, {"server": srv, "season": int(season)}, data_dir)
    records = _extract_rank_records(raw.get("data"), int(season))

    seasons = eliminate_seasons(srv, data_dir)
    meta = next((s for s in seasons if _safe_int(s.get("season"), -999) == int(season)), None)
    boss_info = []
    if meta:
        for b in meta.get("bossInfo") or []:
            boss_info.append({
                "group": b.get("groupIndex"),
                "name": b.get("name"),
                "armor": _armor_name(b.get("armorType")),
                "max_difficulty": b.get("maxDifficulty"),
                "max_difficulty_label": DIFFICULTY_LABEL.get(b.get("maxDifficulty"), str(b.get("maxDifficulty"))),
                "map": (b.get("map") or {}).get("value"),
            })

    players = []
    for r in records[:top]:
        teams = _extract_teams(r)
        players.append({
            "rank": r.get("rank"),
            "nickname": r.get("nickname"),
            "score": r.get("bestRankingPoint"),
            "level": r.get("level"),
            "teams": teams,
        })

    # 附带档线（失败时优雅降级为空列表，不影响既有配队输出）
    tier_lines: list[dict] = []
    try:
        tier_lines = eliminate_tier_lines(srv, int(season), data_dir)
    except Exception:  # noqa: BLE001
        tier_lines = []

    return {
        "ok": True,
        "server": SERVER_NAME.get(srv, str(srv)),
        "season": season,
        "season_range": f"{meta.get('startTime')} ~ {meta.get('endTime')}" if meta else None,
        "season_name": meta.get("seasonName") if meta else None,
        "boss_info": boss_info,
        "tier_lines": tier_lines,
        "players": players,
        "attribution": ATTRIBUTION,
    }


# ------------------------------------------------------------------ 助战与好友码查询
def assist_players(
    server: int = 1,
    student_id: int | None = None,
    page: int = 1,
    size: int = 10,
    min_star: int | None = None,
    min_level: int | None = None,
    min_weapon_star: int | None = None,
    min_ex_level: int | None = None,
    data_dir: str | None = None,
    max_friend_count: int | None = None,
    min_weapon_level: int | None = None,
    echelon_type: int | None = None,
    sort: int | None = None,
) -> dict:
    """查「谁把这个学生挂在助战位」，返回好友码，可按练度下限与好友数上限筛选。

    接口要点：
    - 端点 `/api/friends/assist_query`，**必须带 server**
    - 过滤学生用 `uniqueId`（`studentId` 会被静默忽略）
    - 好友数上限用原生字段 `friend`（**<= 语义**，如 `friend=45` 返回好友数 ≤ 45 的玩家）；
      **重要实测**：上游若省略 `friend` 会按 Java 默认值 `0` 处理（仅返回 `friendCount==0` 的记录），
      因此本函数在 `max_friend_count` 为 `None` 或 `<= 0`（表示不限）时自动传 `friend=99`。
    - 练度过滤参数是 **>= 语义**（`level:80` 会返回 Lv80~90 的玩家）：
        starGrade / level / weaponStarGrade / weaponLevel / exSkillLevel
    - 助战类型过滤用 `assistType`（经官网与线上实测校准：
        2=总力战[含大决战]、15=战术考试、24=无限制决战[制约解除]、11=占领战、0=全部）
    - 排序用 `sort`（0=默认，1/2=好感降/升，3/4=好友数降/升）
    - 好友码是**字母数字串**（常见 7 位，如 `alhu4mb`），不是纯数字 QQ 号
    """
    srv = int(server)
    max_fc: int | None = None
    if max_friend_count is not None and int(max_friend_count) > 0:
        max_fc = int(max_friend_count)
    w_lv = int(min_weapon_level) if min_weapon_level else None
    et_explicit: int | None = int(echelon_type) if echelon_type is not None else None
    et_eff: int = et_explicit if et_explicit is not None else 0
    et_label: str = ASSIST_TYPE_LABEL.get(et_eff, f"类型{et_eff}")
    srt = int(sort) if sort else None

    body: dict = {
        "server": srv,
        "page": int(page),
        "size": int(size),
        "friend": max_fc if max_fc is not None else _UNLIMITED_FRIEND_PARAM,
    }
    if student_id is not None:
        body["uniqueId"] = int(student_id)
    if min_star:
        body["starGrade"] = int(min_star)
    if min_level:
        body["level"] = int(min_level)
    if min_weapon_star:
        body["weaponStarGrade"] = int(min_weapon_star)
    if w_lv:
        body["weaponLevel"] = w_lv
    if min_ex_level:
        body["exSkillLevel"] = int(min_ex_level)
    if et_explicit is not None:
        body["assistType"] = et_explicit
    if srt:
        body["sort"] = srt

    # 结果级缓存：同一条件被多次查询（多人/多群）时直接复用，并滑续 5 分钟
    ck = _assist_key(
        srv, student_id, page, size,
        min_star, min_level, min_weapon_star, min_ex_level,
        max_fc, w_lv, et_explicit, srt,
    )
    hit = _cache_get(_assist_cache, ck, _ASSIST_TTL)
    if hit is not None:
        cached = json.loads(json.dumps(hit, ensure_ascii=False))
        cached["cached"] = True
        return cached

    raw = _post("/api/friends/assist_query", body, data_dir)
    data = raw.get("data") or {}
    records = data.get("records") or []

    players = []
    for r in records:
        mine = None
        for a in r.get("assistInfoList") or []:
            if student_id is not None and a.get("uniqueId") == int(student_id):
                if et_eff == 0 or a.get("echelonType") == et_eff:
                    mine = a
                    break
        if mine is None and student_id is not None:
            for a in r.get("assistInfoList") or []:
                if a.get("uniqueId") == int(student_id):
                    mine = a
                    break
        fc = r.get("friendCount")
        players.append({
            "nickname": r.get("nickname"),
            "friend_code": r.get("friendCode"),
            "friend_count": fc,
            "player_level": r.get("level"),
            "clan_name": r.get("clanName") or "",
            "comment": (r.get("comment") or "")[:40],
            "updated_at": _fmt_timestamp_ms(r.get("updateTime")),
            "server": SERVER_NAME.get(srv, str(srv)),
            "student": None if not mine else {
                "id": mine.get("uniqueId"),
                "star": mine.get("starGrade"),
                "level": mine.get("level"),
                "favor_rank": mine.get("favorRank"),
                "weapon_star": mine.get("weaponStarGrade"),
                "weapon_level": mine.get("weaponLevel"),
                "ex_skill": mine.get("exSkillLevel"),
                "passive": mine.get("passiveSkillLevel"),
                "extra_passive": mine.get("extraPassiveSkillLevel"),
                "public_skill": mine.get("publicSkillLevel"),
                "echelon_type": mine.get("echelonType"),
                "echelon_label": ECHELON_LABEL.get(mine.get("echelonType"), ""),
            },
        })

    filters = {
        k: v for k, v in {
            "min_star": min_star,
            "min_level": min_level,
            "min_weapon_star": min_weapon_star,
            "min_weapon_level": w_lv,
            "min_ex_level": min_ex_level,
            "max_friend_count": max_fc,
        }.items() if v
    }
    if et_explicit is not None:
        filters["assist_type"] = et_explicit
        filters["assist_type_label"] = et_label

    result = {
        "ok": True,
        "server": SERVER_NAME.get(srv, str(srv)),
        "student_id": student_id,
        "assist_type": et_eff,
        "assist_type_label": et_label,
        "filters": filters,
        "total_players": data.get("totalData"),
        "total_pages": data.get("totalPages"),
        "page": data.get("page"),
        "size": data.get("size"),
        "players": players,
        "attribution": ATTRIBUTION,
        "cached": False,
    }
    _cache_set(
        _assist_cache,
        ck,
        json.loads(json.dumps(result, ensure_ascii=False)),
        _ASSIST_TTL,
        _ASSIST_MAX,
    )
    return result


def player_rank(friend_code: str, server: int = 1, data_dir: str | None = None) -> dict:
    """按好友码反查好感榜排名（`/api/friends/findRank`，仅已收录玩家；server 自动归一化到 {1,3,4}）。

    注意：**不支持昵称**，只认好友码（字母数字串，如 7 位 `alhu4mb`）。
    查玩家资料与助战请使用 `player_detail`（`/api/friends/find`），首次查询会自动收录新码。
    """
    code = str(friend_code or "").strip()
    if not code:
        return {"ok": False, "reason": "缺少好友码"}
    req_srv = _safe_int(server, 1)
    query_srv = normalize_find_rank_server(req_srv)
    raw = _post("/api/friends/findRank", {"server": query_srv, "friend": code}, data_dir)
    raw_data = raw.get("data")
    profile, _assists = _parse_friend_data(raw_data, code)
    actual_srv = _resolve_actual_server(raw_data, req_srv if req_srv in SERVER_NAME else query_srv)
    return {
        "ok": True,
        "server": SERVER_NAME.get(actual_srv, str(actual_srv)),
        "server_id": actual_srv,
        "query_server_id": query_srv,
        "friend_code": code,
        "profile": profile,
        "data": raw_data,
        "attribution": ATTRIBUTION,
    }


def player_detail(friend_code: str, server: int = 1, data_dir: str | None = None) -> dict:
    """按好友码查玩家档案与助战列表（`/api/friends/find`，与官网 SearchFriendDetail 同步）。

    国服（官服=1 与 B服=2）统一传 `server=1` 给上游，由响应体 `data.server` 反标真实区服；
    首次查询新好友码时上游会自动实时拉取并收录。好友码为字母数字串（如 7 位 `alhu4mb`），不支持昵称。
    """
    code = str(friend_code or "").strip()
    if not code:
        return {"ok": False, "reason": "缺少好友码"}
    req_srv = _safe_int(server, 1)
    query_srv = normalize_friend_server(req_srv)
    used_code = code
    try:
        raw = _post("/api/friends/find", {"server": query_srv, "friend": used_code}, data_dir)
    except Exception as exc:  # noqa: BLE001
        if is_fatal_auth_error(exc):
            raise
        low_code = code.lower()
        msg = str(exc)
        if low_code != code and any(k in msg for k in ("3025", "好友码", "未找到", "未收录")):
            used_code = low_code
            raw = _post("/api/friends/find", {"server": query_srv, "friend": used_code}, data_dir)
        else:
            raise
    raw_data = raw.get("data")
    profile, assists = _parse_friend_data(raw_data, used_code)
    actual_srv = _resolve_actual_server(raw_data, req_srv if req_srv in SERVER_NAME else query_srv)
    return {
        "ok": True,
        "server": SERVER_NAME.get(actual_srv, str(actual_srv)),
        "server_id": actual_srv,
        "query_server_id": query_srv,
        "friend_code": used_code,
        "profile": profile,
        "assists": assists,
        "data": raw_data,
        "attribution": ATTRIBUTION,
    }


def refresh_friend(
    friend_code: str,
    server: int = 1,
    data_dir: str | None = None,
    assist_type: int = 0,
) -> dict:
    """触发刷新好友最新游戏数据（`/api/friends/refresh`，server 自动归一化：B服 2 -> 1）。

    绕过缓存实时请求，并自动清除该好友码在本地缓存中的 `find` / `findRank` 旧记录。
    若上游报 3025/未收录（首次未入库的新码），自动回退调用一次 `player_detail`（`/api/friends/find`）完成收录与实时拉取。
    """
    code = str(friend_code or "").strip()
    if not code:
        return {"ok": False, "reason": "缺少好友码"}
    req_srv = _safe_int(server, 1)
    query_srv = normalize_friend_server(req_srv)
    body = {"server": query_srv, "friend": code, "assistType": int(assist_type)}

    # 清除旧缓存（按归一化后的真实请求键）
    _cache_delete(_cache, _post_cache_key("/api/friends/find", {"server": query_srv, "friend": code}))
    _cache_delete(_cache, _post_cache_key("/api/friends/find", {"server": query_srv, "friend": code.lower()}))
    _cache_delete(
        _cache,
        _post_cache_key("/api/friends/findRank", {"server": normalize_find_rank_server(req_srv), "friend": code}),
    )

    try:
        raw = _post("/api/friends/refresh", body, data_dir, use_cache=False)
    except Exception as exc:  # noqa: BLE001
        if is_fatal_auth_error(exc):
            raise
        msg = str(exc)
        if any(k in msg for k in ("3025", "好友码", "未收录", "未找到")):
            detail = player_detail(code, req_srv, data_dir)
            if isinstance(detail, dict) and detail.get("ok"):
                return {**detail, "refreshed": True, "indexed_via_find": True}
        raise

    raw_data = raw.get("data")
    profile, assists = _parse_friend_data(raw_data, code)
    actual_srv = _resolve_actual_server(raw_data, req_srv if req_srv in SERVER_NAME else query_srv)
    return {
        "ok": True,
        "refreshed": True,
        "server": SERVER_NAME.get(actual_srv, str(actual_srv)),
        "server_id": actual_srv,
        "query_server_id": query_srv,
        "friend_code": code,
        "profile": profile,
        "assists": assists,
        "data": raw_data,
        "attribution": ATTRIBUTION,
    }


def player_raid_history(
    friend_code: str,
    server: int = 1,
    limit: int = 5,
    data_dir: str | None = None,
) -> dict:
    """按好友码查询玩家总力战历史战绩（`/api/friends/raid_history`，server 自动归一化：B服 2 -> 1）。"""
    code = str(friend_code or "").strip()
    if not code:
        return {"ok": False, "reason": "缺少好友码"}
    req_srv = _safe_int(server, 1)
    query_srv = normalize_friend_server(req_srv)
    raw = _post("/api/friends/raid_history", {"server": query_srv, "friend": code}, data_dir)
    items = raw.get("data") or []
    records = []
    for item in items:
        if not isinstance(item, dict):
            continue
        records.append({
            "season": item.get("seasonId") if item.get("seasonId") is not None else item.get("season"),
            "rank": item.get("rank"),
            "score": item.get("bestRankingPoint") if item.get("bestRankingPoint") is not None else item.get("score"),
            "tier": item.get("tier"),
            "hard": item.get("hard") or "",
            "level": item.get("level"),
            "nickname": item.get("nickname"),
        })
    records.sort(key=lambda r: _safe_int(r.get("season"), -999), reverse=True)
    return {
        "ok": True,
        "server": SERVER_NAME.get(req_srv, str(req_srv)),
        "server_id": req_srv,
        "query_server_id": query_srv,
        "friend_code": code,
        "records": records[: max(1, int(limit))],
        "attribution": ATTRIBUTION,
    }


def player_eliminate_history(
    friend_code: str,
    server: int = 1,
    limit: int = 5,
    data_dir: str | None = None,
) -> dict:
    """按好友码查询玩家大决战历史战绩（`/api/friends/eliminate_raid_history`，server 自动归一化：B服 2 -> 1）。"""
    code = str(friend_code or "").strip()
    if not code:
        return {"ok": False, "reason": "缺少好友码"}
    req_srv = _safe_int(server, 1)
    query_srv = normalize_friend_server(req_srv)
    raw = _post("/api/friends/eliminate_raid_history", {"server": query_srv, "friend": code}, data_dir)
    items = raw.get("data") or []
    records = []
    for item in items:
        if not isinstance(item, dict):
            continue
        records.append({
            "season": item.get("seasonId"),
            "rank": item.get("rank"),
            "score": item.get("bestRankingPoint"),
            "tier": item.get("tier"),
            "level": item.get("level"),
            "nickname": item.get("nickname"),
            "teams": _extract_teams(item),
        })
    records.sort(key=lambda r: _safe_int(r.get("season"), -999), reverse=True)
    return {
        "ok": True,
        "server": SERVER_NAME.get(req_srv, str(req_srv)),
        "server_id": req_srv,
        "query_server_id": query_srv,
        "friend_code": code,
        "records": records[: max(1, int(limit))],
        "attribution": ATTRIBUTION,
    }


# ------------------------------------------------------------------ 区服与助战类型解析
# 精确无歧义区服关键词 -> arona server id（长词优先；不含「国际服 / 国际 / 海外服 / 外服」等歧义统称）
EXACT_SERVER_KEYWORDS: dict[str, int] = {
    "国服（官服/b服）": 1, "国服(官服/b服)": 1,
    "国服（含官服/b服）": 1, "国服(含官服/b服)": 1,
    "官服(国服)": 1, "官服（国服）": 1,
    "国服/b服": 1, "官服/b服": 1,
    "b服": 2, "b站服": 2, "bilibili服": 2, "哔哩哔哩服": 2,
    "国服": 1, "官服": 1, "官方服": 1,
    "日服": 3, "日文服": 3, "日本服": 3,
    "全球服": 5, "全球": 5, "global": 5,
    "港澳台服": 6, "港澳台": 6, "繁中服": 6, "繁中": 6, "台湾服": 6, "台服": 6, "tw": 6,
    "韩服": 7, "韩国服": 7, "kr": 7,
    "亚服": 8, "亚洲服": 8, "asia": 8,
    "北美服": 9, "北美": 9, "na": 9,
}

# 歧义国际服统称（不可默认回退为 5，必须反问 5 个独立国际子服）
_AMBIGUOUS_INTL_COMPOUND_RE = re.compile(r"国际服\s*[\(（]\s*全球\s*[\)）]")
AMBIGUOUS_INTL_KEYWORDS: tuple[str, ...] = (
    "国际服(全球)",
    "国际服（全球）",
    "国际服",
    "国际区",
    "海外服",
    "外服",
    "国际",
)

# 兼容既有 SERVER_KEYWORDS（供 extract_server 与好友码词保护使用）
SERVER_KEYWORDS = {
    **EXACT_SERVER_KEYWORDS,
    "国际服": 5, "国际": 5,
}

# 助战类型关键词 -> arona assistType 枚举值（长词优先匹配）
ASSIST_TYPE_KEYWORDS = {
    "无限制决战": 24, "制约解除决战": 24, "制约解除": 24, "无限制": 24, "制约": 24, "爬塔": 24,
    "综合战术考试": 15, "综合战术测试": 15, "综合战术演习": 15,
    "战术考试": 15, "战术测试": 15, "战术演习": 15, "合同火力演习": 15, "火力演习": 15,
    "演习": 15, "考试": 15,
    "占领战": 11, "占领": 11,
    "总力战": 2, "大决战": 2, "总力": 2, "大决": 2,
    "全部类型": 0, "全类型": 0, "不限类型": 0, "所有类型": 0, "全玩法": 0, "不限玩法": 0, "全部": 0,
}


def _match_keyword(text: str, kw: str) -> re.Match[str] | None:
    """大小写不敏感匹配关键词；ASCII 起止端自动加边界，避免误吃英文角色名（如 Hina 里的 na）。"""
    esc = re.escape(kw)
    prefix = r"(?<![a-z0-9])" if kw[0].isascii() and kw[0].isalnum() else ""
    suffix = r"(?![a-z0-9])" if kw[-1].isascii() and kw[-1].isalnum() else ""
    return re.search(prefix + esc + suffix, text, flags=re.IGNORECASE)


def _strip_ambiguous_intl(text: str) -> str:
    """剥离文本中残留的歧义国际服统称词与空括号。"""
    t = _AMBIGUOUS_INTL_COMPOUND_RE.sub(" ", text or "")
    for kw in sorted(AMBIGUOUS_INTL_KEYWORDS, key=len, reverse=True):
        while True:
            m = _match_keyword(t, kw)
            if not m:
                break
            t = (t[:m.start()] + " " + t[m.end():]).strip()
    t = re.sub(r"[\(（]\s*[\)）]", " ", t)
    return " ".join(t.split())


def parse_server_intent(text: str) -> dict:
    """统一解析文本中的区服意图，严格区分精确区服与歧义国际服统称。

    返回 dict:
      - 命中精确区服词：{"ambiguous": False, "kind": None, "server_id": sid, "matched": word, "rest": rest, "choices": ()}
        （长词优先；若同时写了「国际服 港澳台」或「国际服北美」，优先命中精确子服并把多余的「国际服」剥干净，不误反问）
      - 仅命中歧义国际服统称（国际服(全球)/国际服/国际区/国际/海外服/外服）：
        {"ambiguous": True, "kind": "intl", "server_id": None, "matched": word, "rest": rest, "choices": INTL_SERVER_CHOICES}
      - 未提及区服：{"ambiguous": False, "kind": None, "server_id": None, "matched": "", "rest": text_clean, "choices": ()}
    """
    t = text or ""
    work = t
    compound_matched = ""
    m_comp = _AMBIGUOUS_INTL_COMPOUND_RE.search(work)
    if m_comp:
        compound_matched = m_comp.group(0)
        work = (work[:m_comp.start()] + " " + work[m_comp.end():]).strip()

    for kw in sorted(EXACT_SERVER_KEYWORDS, key=len, reverse=True):
        m = _match_keyword(work, kw)
        if m:
            matched = m.group(0)
            sid = EXACT_SERVER_KEYWORDS[kw]
            left = (work[:m.start()] + " " + work[m.end():]).strip()
            left = _strip_ambiguous_intl(left)
            return {
                "ambiguous": False,
                "kind": None,
                "server_id": sid,
                "matched": matched,
                "rest": left,
                "choices": (),
            }

    if compound_matched:
        return {
            "ambiguous": True,
            "kind": "intl",
            "server_id": None,
            "matched": compound_matched,
            "rest": _strip_ambiguous_intl(work),
            "choices": INTL_SERVER_CHOICES,
        }

    for kw in sorted(AMBIGUOUS_INTL_KEYWORDS, key=len, reverse=True):
        m = _match_keyword(t, kw)
        if m:
            matched = m.group(0)
            left = (t[:m.start()] + " " + t[m.end():]).strip()
            left = _strip_ambiguous_intl(left)
            return {
                "ambiguous": True,
                "kind": "intl",
                "server_id": None,
                "matched": matched,
                "rest": left,
                "choices": INTL_SERVER_CHOICES,
            }

    return {
        "ambiguous": False,
        "kind": None,
        "server_id": None,
        "matched": "",
        "rest": " ".join(t.split()),
        "choices": (),
    }


def extract_server(text: str) -> tuple[str, int | None]:
    """从文本里摘出区服关键词，返回 (剩余文本, server_id)（向后兼容既有调用方与单测）。"""
    intent = parse_server_intent(text)
    if intent["server_id"] is not None:
        return intent["rest"], int(intent["server_id"])
    if intent["ambiguous"] and intent["kind"] == "intl":
        return intent["rest"], 5
    return intent["rest"], None


def extract_assist_type(text: str) -> tuple[str, int | None]:
    """从文本里摘出助战玩法类型关键词，返回 (剩余文本, assist_type_id)。未提及返回 (text, None)。"""
    t = text or ""
    for kw in sorted(ASSIST_TYPE_KEYWORDS, key=len, reverse=True):
        m = _match_keyword(t, kw)
        if m:
            t = (t[:m.start()] + " " + t[m.end():]).strip()
            return " ".join(t.split()), ASSIST_TYPE_KEYWORDS[kw]
    return " ".join(t.split()), None
