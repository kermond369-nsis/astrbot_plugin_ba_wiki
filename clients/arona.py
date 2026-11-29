"""arona.icu（什亭之匣）总力战 / 大决战 / 助战 / 玩家查询客户端。

鉴权两种模式（默认直连，转发用于出口 IP 不稳定场景）：

1) 直连（token 与首次请求的 IP 绑定）
   `Authorization: ba-token <token>`，token 格式必须是 `<QQ号>:<密钥>`。
   注意：token 绑定首次请求的 IP 且不可更改；同一 token 从非绑定 IP 反复请求
   会被封 24h（`4005`）。AstrBot 换了出口 IP 后要重新申请 token。

2) 经 HTTPS 转发
   在插件数据目录放 `arona_proxy.json`：
       {"url": "https://<转发机IP>:8443", "key": "<共享密钥>"}
   转发机用自己（已绑定的）IP 去调 arona，客户端不需要持有 token。
   证书为自签，需在客户端把该证书装进系统信任库（update-ca-certificates）。
   注意：中转机通常只转发 `/api/*` 路径。

token 读取顺序（仅直连模式）：data 目录 `arona_token.txt` → 环境变量 ARONA_TOKEN → 测试 token。

公告变更提醒：
- 好友码相关接口（`friends/findRank`、`friends/refresh`、`friends/find`、
  `friends/assist_query`、`friends/eliminate_raid_history`）均强制携带 `server` 参数。
- 好友码为字母数字串（常见 7 位，如 `alhu4mb`），不是纯数字 QQ 号。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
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
_last_call = 0.0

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


def clear_cache() -> None:
    """清空客户端内存缓存（含底层响应缓存与助战结果缓存）。"""
    with _cache_lock:
        _cache.clear()
        _assist_cache.clear()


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


def _proxy_cfg(data_dir: str | None) -> tuple[str, str] | None:
    """读取 HTTPS 转发配置，存在则走转发、不持有 token。"""
    if not data_dir:
        return None
    p = os.path.join(data_dir, PROXY_FILE)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            cfg = json.load(f)
        url = str(cfg.get("url") or "").rstrip("/")
        if url:
            return url, str(cfg.get("key") or "")
    except Exception:  # noqa: BLE001
        return None
    return None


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

    payload = json.dumps(body).encode()
    proxy = _proxy_cfg(data_dir)
    if proxy:
        url = proxy[0] + path
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "astrbot-ba-wiki/0.9",
            "X-Proxy-Key": proxy[1],
        }
    else:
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
                    raise RuntimeError(
                        _format_error(err_json.get("code", exc.code), err_json.get("message"))
                    ) from exc
            except json.JSONDecodeError:
                pass
            raise RuntimeError(f"HTTP {exc.code}") from exc
        finally:
            _last_call = time.time()

    if raw.get("code") != 200:
        raise RuntimeError(_format_error(raw.get("code"), raw.get("message")))

    if use_cache:
        _cache_set(_cache, key, raw, _CACHE_TTL, _CACHE_MAX)
    return raw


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
    """按好友码反查玩家信息与排名（`/api/friends/findRank`，强制携带 `server`）。

    注意：**不支持昵称**，只认好友码（字母数字串，如 7 位 `alhu4mb`）。
    保留原始 `data` 字段以保持向后兼容，同时附带结构化 `profile` 摘要。
    """
    code = str(friend_code or "").strip()
    if not code:
        return {"ok": False, "reason": "缺少好友码"}
    srv = int(server)
    raw = _post("/api/friends/findRank", {"server": srv, "friend": code}, data_dir)
    raw_data = raw.get("data")
    profile, _assists = _parse_friend_data(raw_data, code)
    return {
        "ok": True,
        "server": SERVER_NAME.get(srv, str(srv)),
        "friend_code": code,
        "profile": profile,
        "data": raw_data,
        "attribution": ATTRIBUTION,
    }


def player_detail(friend_code: str, server: int = 1, data_dir: str | None = None) -> dict:
    """按好友码查玩家档案与助战列表（`/api/friends/find`，强制携带 `server`）。

    好友码为字母数字串（如 7 位 `alhu4mb`），不支持昵称。
    """
    code = str(friend_code or "").strip()
    if not code:
        return {"ok": False, "reason": "缺少好友码"}
    srv = int(server)
    raw = _post("/api/friends/find", {"server": srv, "friend": code}, data_dir)
    raw_data = raw.get("data")
    profile, assists = _parse_friend_data(raw_data, code)
    return {
        "ok": True,
        "server": SERVER_NAME.get(srv, str(srv)),
        "server_id": srv,
        "friend_code": code,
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
    """触发刷新好友最新游戏数据（`/api/friends/refresh`，强制携带 `server`）。

    绕过缓存实时请求，并自动清除该好友码在本地缓存中的 `find` / `findRank` 旧记录。
    `assist_type`：0=全部（默认）。好友码为字母数字串（如 7 位 `alhu4mb`）。
    """
    code = str(friend_code or "").strip()
    if not code:
        return {"ok": False, "reason": "缺少好友码"}
    srv = int(server)
    body = {"server": srv, "friend": code, "assistType": int(assist_type)}
    raw = _post("/api/friends/refresh", body, data_dir, use_cache=False)

    # 刷新成功后失效对应的旧缓存
    _cache_delete(_cache, _post_cache_key("/api/friends/find", {"server": srv, "friend": code}))
    _cache_delete(_cache, _post_cache_key("/api/friends/findRank", {"server": srv, "friend": code}))

    raw_data = raw.get("data")
    profile, assists = _parse_friend_data(raw_data, code)
    return {
        "ok": True,
        "refreshed": True,
        "server": SERVER_NAME.get(srv, str(srv)),
        "server_id": srv,
        "friend_code": code,
        "profile": profile,
        "assists": assists,
        "data": raw_data,
        "attribution": ATTRIBUTION,
    }


def player_eliminate_history(
    friend_code: str,
    server: int = 1,
    limit: int = 5,
    data_dir: str | None = None,
) -> dict:
    """按好友码查询玩家大决战历史战绩（`/api/friends/eliminate_raid_history`，强制携带 `server`）。"""
    code = str(friend_code or "").strip()
    if not code:
        return {"ok": False, "reason": "缺少好友码"}
    srv = int(server)
    raw = _post("/api/friends/eliminate_raid_history", {"server": srv, "friend": code}, data_dir)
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
        "server": SERVER_NAME.get(srv, str(srv)),
        "server_id": srv,
        "friend_code": code,
        "records": records[: max(1, int(limit))],
        "attribution": ATTRIBUTION,
    }


# ------------------------------------------------------------------ 区服与助战类型解析
# 区服关键词 -> arona server id（官网下拉 8 服：1官服/2B服/3日服/5全球服/6港澳台/7韩服/8亚服/9北美服；4=综合 为空）
SERVER_KEYWORDS = {
    "国服": 1, "官服": 1, "官方服": 1,
    "b服": 2, "b站服": 2, "bilibili服": 2, "哔哩哔哩服": 2,
    "日服": 3, "日文服": 3, "日本服": 3,
    "全球服": 5, "全球": 5, "国际服": 5, "国际": 5, "global": 5,
    "港澳台服": 6, "港澳台": 6, "繁中服": 6, "繁中": 6, "台湾服": 6, "台服": 6, "tw": 6,
    "韩服": 7, "韩国服": 7, "kr": 7,
    "亚服": 8, "亚洲服": 8, "asia": 8,
    "北美服": 9, "北美": 9, "na": 9,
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


def extract_server(text: str) -> tuple[str, int | None]:
    """从文本里摘出区服关键词，返回 (剩余文本, server_id)。"""
    t = text or ""
    for kw in sorted(SERVER_KEYWORDS, key=len, reverse=True):
        m = _match_keyword(t, kw)
        if m:
            t = (t[:m.start()] + " " + t[m.end():]).strip()
            return " ".join(t.split()), SERVER_KEYWORDS[kw]
    return " ".join(t.split()), None


def extract_assist_type(text: str) -> tuple[str, int | None]:
    """从文本里摘出助战玩法类型关键词，返回 (剩余文本, assist_type_id)。未提及返回 (text, None)。"""
    t = text or ""
    for kw in sorted(ASSIST_TYPE_KEYWORDS, key=len, reverse=True):
        m = _match_keyword(t, kw)
        if m:
            t = (t[:m.start()] + " " + t[m.end():]).strip()
            return " ".join(t.split()), ASSIST_TYPE_KEYWORDS[kw]
    return " ".join(t.split()), None
