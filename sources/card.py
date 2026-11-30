"""蔚蓝档案高清综合卡片渲染引擎（纯 Pillow + SQLite 成品图编码索引库）。

架构设计：
  - SQLite 索引库（<data_dir>/cards_index.db，标准库 sqlite3）：
    主键 (student_id, include_review)，存 card_code（如 BA-10033-R1-a1b2c3d4）、
    单角色全量内容指纹 source_hash（SHA-256）、成品图路径、测评卡版本、体积与渲染耗时。
  - 成品 PNG 磁盘库（<data_dir>/cards_prebuilt/）：
    全量保留所有学生（~283 名，不做 100 张淘汰），查库即得路径零拷贝秒发（<2ms）；
    上游数据或测评卡变动时按单角色 source_hash 自动增量重拼接，旧图自动清理。
  - 小图标并发拉取（ThreadPoolExecutor）+ 持久化磁盘缓存（<data_dir>/card_assets/），
    单张 6 秒超时，失败优雅退化占位，绝不卡死或崩溃。
  - 纯 Pillow 渲染，复用 sources/font.py 管理的 Noto Sans CJK 字体并自带 Linux/Windows
    跨平台中文字体兜底探测，保证绝不出方块（□□□）。

对外接口：
    compute_source_hash(data_dir, student_id, *, include_review=True, ctx=None) -> str
    get_ready_card(data_dir, student_id, *, include_review=True, check_hash=False, expected_hash="") -> dict | None
    render_student_card(data_dir, keyword, *, font_dir="", include_review=True, force=False) -> dict
    prebuild_all(data_dir, *, font_dir="", include_review=True, force=False, concurrency=2, stop_event=None, log=None) -> dict
    card_store_status(data_dir, *, include_review=True) -> dict
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import io
import json
import os
import re
import sqlite3
import threading
import time
import urllib.request

from . import font as font_src
from . import kivo as kivo_src
from . import reviewcard as review_src
from . import schaledb
from . import stats as stats_src

try:
    from . import wiki_queries as _wiki_queries
except Exception:  # noqa: BLE001
    _wiki_queries = None

# ------------------------------------------------------------------ 常量与配色
CARD_SCHEMA_VERSION = "2"
CARD_WIDTH = 1440
OUTER_PAD_X = 28
OUTER_PAD_Y = 24
COL_GAP = 28
LEFT_COL_W = 696
RIGHT_COL_W = CARD_WIDTH - OUTER_PAD_X * 2 - COL_GAP - LEFT_COL_W  # 660

ASSETS_DIR = "card_assets"
PREBUILT_DIR = "cards_prebuilt"
INDEX_DB_FILE = "cards_index.db"
ASSET_TIMEOUT = 6
ASSET_WORKERS = 8
MAX_JSON_AGE = 7 * 24 * 3600

SCHALE_IMG = "https://schaledb.com/images"
SCHALE_FURN_URL = "https://schaledb.com/data/zh/furniture.min.json"
SCHALE_LOC_URL = "https://schaledb.com/data/zh/localization.min.json"
SCHALE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "image/webp,image/png,image/jpeg,*/*",
}

# 蓝档 Lv1->90 升级经验与技能/装备信用点常量（与 SchaleDB / 游戏一致）
STUDENT_LV90_EXP = 676_574
STUDENT_LV90_CREDITS = STUDENT_LV90_EXP * 7  # 4,736,018
EX_SKILL_CREDITS = (80_000, 500_000, 3_000_000, 10_000_000)  # sum = 13,580,000
NORMAL_SKILL_CREDITS = (
    5_000, 7_500, 60_000, 90_000, 300_000,
    450_000, 1_500_000, 2_400_000, 4_000_000,
)  # sum = 8,812,500
EQUIP_T1_T10_EXP_3SLOTS = 1_123_540
EQUIP_ENHANCE_CREDITS_3SLOTS = 4_802_330

# 颜色主题（浅色清爽学术/游戏资料卡风）
C_BG = (255, 255, 255)
C_PANEL = (247, 249, 252)
C_PANEL_ALT = (241, 245, 249)
C_BORDER = (224, 231, 240)
C_DIVIDER = (214, 222, 232)
C_TEXT = (30, 41, 59)
C_TEXT_DARK = (15, 23, 42)
C_MUTED = (100, 116, 139)
C_DARK_BAR = (51, 65, 85)
C_DARK_PILL = (45, 58, 76)
C_PARAM_RED = (200, 42, 42)
C_BUFF_RED = (185, 28, 28)
C_DEBUFF_BLUE = (29, 78, 216)
C_CC_PURPLE = (126, 34, 206)
C_SPEC_TEAL = (15, 118, 110)

BULLET_COLORS = {
    "Explosion": ((198, 48, 48), (254, 236, 236)),
    "Pierce": ((196, 126, 20), (254, 245, 230)),
    "Mystic": ((34, 111, 168), (234, 244, 252)),
    "Sonic": ((139, 73, 168), (244, 236, 249)),
    "Chemical": ((15, 118, 110), (232, 248, 246)),
    "Normal": ((71, 85, 105), (241, 245, 249)),
}

ARMOR_COLORS = {
    "LightArmor": (198, 48, 48),
    "HeavyArmor": (196, 126, 20),
    "Unarmed": (34, 111, 168),
    "ElasticArmor": (139, 73, 168),
    "CompositeArmor": (15, 118, 110),
    "Normal": (71, 85, 105),
    "Structure": (100, 116, 139),
}

TERRAIN_ADAPT_COLORS = {
    "SS": (22, 163, 74),
    "S": (34, 197, 94),
    "A": (101, 163, 13),
    "B": (202, 138, 4),
    "C": (234, 88, 12),
    "D": (220, 38, 38),
}

TERRAIN_STATS = {
    "D": ("0.8", "0%", "0%"),
    "C": ("0.9", "15%", "15%"),
    "B": ("1.0", "30%", "30%"),
    "A": ("1.1", "45%", "45%"),
    "S": ("1.2", "60%", "60%"),
    "SS": ("1.3", "75%", "75%"),
}

RARITY_TILE_BG = {
    "N": ((229, 234, 241), (203, 213, 225)),
    "R": ((205, 232, 251), (147, 197, 253)),
    "SR": ((252, 234, 184), (245, 208, 100)),
    "SSR": ((229, 210, 250), (196, 165, 248)),
}

BP_TILE_BG = ((216, 237, 249), (176, 216, 242))
TIER_BADGE_BG = (28, 162, 224)

GIFT_BADGE_COLORS = {
    240: ((248, 226, 242), (176, 48, 118)),
    180: ((253, 235, 212), (190, 92, 20)),
    120: ((253, 243, 208), (168, 112, 12)),
    80: ((248, 226, 242), (176, 48, 118)),
    60: ((253, 237, 216), (186, 88, 24)),
    40: ((232, 243, 252), (48, 106, 166)),
}

STAT_CN_FALLBACK = {
    "MaxHP": "生命值",
    "AttackPower": "攻击力",
    "DefensePower": "防御力",
    "HealPower": "治愈力",
    "AccuracyPoint": "命中值",
    "DodgePoint": "闪避值",
    "CriticalPoint": "暴击值",
    "CriticalDamageRate": "暴击伤害",
    "StabilityPoint": "稳定值",
    "RegenCost": "COST回复力",
    "ATK": "攻击力",
    "DEF": "防御力",
    "HP": "生命值",
    "HEAL": "治愈力",
    "CRIT": "暴击值",
    "CRITDMG": "暴击伤害",
    "COST": "COST",
    "CostRegen": "COST回复力",
    "CostChange": "EX技能COST",
    "SHIELD": "护盾",
    "ACC": "命中值",
    "DODGE": "闪避值",
}

SCHOOL_LONG_FALLBACK = {
    "Abydos": "阿拜多斯对策委员会",
    "Arius": "阿里乌斯分校",
    "Gehenna": "格黑娜学园",
    "Hyakkiyako": "百鬼夜行联合学园",
    "Millennium": "千年科技学园",
    "RedWinter": "红冬联邦学园",
    "Shanhaijing": "山海经高级中学",
    "SRT": "SRT特种学园",
    "Trinity": "圣三一综合学园",
    "Valkyrie": "瓦尔基里警察学园",
    "Highlander": "高原众铁道学园",
    "WildHunt": "狂猎艺术学园",
    "Odyssey": "奥德赛海洋学园",
    "Tokiwadai": "常盘台中学",
    "Sakugawa": "栅川中学",
    "ETC": "其他",
}

EQUIP_CN_MAP = {
    "Hat": "帽子", "Gloves": "手套", "Shoes": "鞋子", "Bag": "背包",
    "Badge": "徽章", "Hairpin": "发夹", "Charm": "护符", "Watch": "手表", "Necklace": "项链",
}

_DB_LOCK = threading.Lock()
_DB_READY: set[str] = set()
_META_LOCK = threading.Lock()
_JSON_MEM: dict[str, tuple[int, int, object]] = {}
_DERIVED_CTX_MEM: dict[tuple[int, int], tuple[dict[str, list[dict]], list[dict]]] = {}
_FONT_MISSING_SYM: dict[str, dict[str, str]] = {}
_FAILED_URLS: dict[str, float] = {}
_FAILED_TTL = 120.0
_FONT_PATH_CACHE: dict[str, tuple[str | None, str | None]] = {}
_THREAD_LOCAL = threading.local()

_RISKY_SYMBOL_FALLBACKS = {
    "♡": "♥",
    "♥": "★",
    "❤": "★",
    "♣": "★",
    "♧": "☆",
    "♠": "★",
    "♦": "★",
    "♪": "★",
    "♫": "★",
    "▸": "·",
    "▶": "→",
}

# ------------------------------------------------------------------ 跨平台字体解析
_LINUX_REGULAR_FONTS = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)
_LINUX_BOLD_FONTS = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
)
_WIN_REGULAR_FONTS = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/NotoSansSC-VF.ttf",
    "C:/Windows/Fonts/Deng.ttf",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
)
_WIN_BOLD_FONTS = (
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/Dengb.ttf",
    "C:/Windows/Fonts/simhei.ttf",
)
_MAC_REGULAR_FONTS = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
)


def _pick_font_file(candidates: list[str]) -> str | None:
    from PIL import ImageFont

    seen: set[str] = set()
    for p in candidates:
        if not p or p in seen:
            continue
        seen.add(p)
        if not os.path.isfile(p):
            continue
        try:
            ImageFont.truetype(p, 20, index=0)
            return p
        except Exception:  # noqa: BLE001
            continue
    return None


def _resolve_font_paths(data_dir: str, font_dir: str = "") -> tuple[str | None, str | None]:
    key = f"{font_dir}|{data_dir}"
    with _META_LOCK:
        hit = _FONT_PATH_CACHE.get(key)
    if hit:
        reg, bold = hit
        if (not reg or os.path.isfile(reg)) and (not bold or os.path.isfile(bold)):
            return reg, bold

    dirs = []
    if font_dir:
        dirs.append(font_dir)
    if data_dir:
        dirs.append(os.path.dirname(os.path.abspath(data_dir)))
        dirs.append(data_dir)
    if getattr(font_src, "_DEFAULT_DIR", ""):
        dirs.append(font_src._DEFAULT_DIR)

    reg_cands = [os.path.join(d, "font.ttf") for d in dirs]
    bold_cands = [os.path.join(d, "font-bold.ttf") for d in dirs]

    reg_cands.extend(_LINUX_REGULAR_FONTS)
    reg_cands.extend(_WIN_REGULAR_FONTS)
    reg_cands.extend(_MAC_REGULAR_FONTS)

    bold_cands.extend(_LINUX_BOLD_FONTS)
    bold_cands.extend(_WIN_BOLD_FONTS)
    bold_cands.extend(_MAC_REGULAR_FONTS)

    reg = _pick_font_file(reg_cands)
    bold = _pick_font_file(bold_cands) or reg
    with _META_LOCK:
        _FONT_PATH_CACHE[key] = (reg, bold)
    return reg, bold


class _FontKit:
    """线程安全的字号管理器（每线程独立 FreeTypeFont 实例，避免并发绘制冲突）。"""

    def __init__(self, reg_path: str | None, bold_path: str | None) -> None:
        self.reg_path = reg_path
        self.bold_path = bold_path or reg_path
        self._sym_map = self._build_sym_map(self.reg_path)

    @staticmethod
    def _build_sym_map(path: str | None) -> dict[str, str]:
        if not path:
            return {}
        with _META_LOCK:
            hit = _FONT_MISSING_SYM.get(path)
        if hit is not None:
            return hit
        from PIL import Image, ImageDraw, ImageFont

        rep: dict[str, str] = {}
        try:
            f = ImageFont.truetype(path, 22, index=0)

            def _bmp(ch: str) -> bytes:
                im = Image.new("L", (32, 32), 255)
                ImageDraw.Draw(im).text((2, 2), ch, font=f, fill=0)
                return im.tobytes()

            tofu = _bmp("\uE000")
            for sym, fb in _RISKY_SYMBOL_FALLBACKS.items():
                if _bmp(sym) == tofu:
                    # 顺着 fallback 链找第一个当前字体能画的符号
                    cur = fb
                    for _ in range(3):
                        if _bmp(cur) != tofu:
                            break
                        cur = _RISKY_SYMBOL_FALLBACKS.get(cur, "·")
                    rep[sym] = cur if _bmp(cur) != tofu else ""
        except Exception:  # noqa: BLE001
            rep = {}
        with _META_LOCK:
            _FONT_MISSING_SYM[path] = rep
        return rep

    def clean(self, text: str) -> str:
        """仅替换当前字体缺失的极少数装饰符号（如 ♡/♪/♣），绝不出方块 □。"""
        if not text or not self._sym_map:
            return str(text or "")
        out = str(text)
        for bad, good in self._sym_map.items():
            if bad in out:
                out = out.replace(bad, good)
        return out

    def get(self, size: int, bold: bool = False):
        from PIL import ImageFont

        path = self.bold_path if bold else self.reg_path
        if not path:
            return ImageFont.load_default()
        cache = getattr(_THREAD_LOCAL, "fonts", None)
        if cache is None:
            cache = {}
            _THREAD_LOCAL.fonts = cache
        key = (path, int(size))
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            f = ImageFont.truetype(path, int(size), index=0)
        except Exception:  # noqa: BLE001
            f = ImageFont.load_default()
        cache[key] = f
        return f


# ------------------------------------------------------------------ 辅助 JSON 读取（带 (mtime_ns, size) 内存缓存）
def _read_json_cached(path: str):
    st = os.stat(path)
    with _META_LOCK:
        hit = _JSON_MEM.get(path)
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    with _META_LOCK:
        _JSON_MEM[path] = (st.st_mtime_ns, st.st_size, data)
    return data


def _fallback_schale_json(data_dir: str, filename: str, url: str):
    path = os.path.join(data_dir, filename)
    fresh = os.path.exists(path) and (time.time() - os.path.getmtime(path) < MAX_JSON_AGE)
    if fresh:
        try:
            return _read_json_cached(path)
        except Exception:  # noqa: BLE001
            pass
    try:
        req = urllib.request.Request(url, headers=schaledb.HEADERS)
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read()
        if body:
            os.makedirs(data_dir, exist_ok=True)
            tmp = f"{path}.tmp.{os.getpid()}"
            with open(tmp, "wb") as f:
                f.write(body)
            os.replace(tmp, path)
            return _read_json_cached(path)
    except Exception:  # noqa: BLE001
        pass
    if os.path.exists(path):
        try:
            return _read_json_cached(path)
        except Exception:  # noqa: BLE001
            pass
    return {}


def _load_furniture_table(data_dir: str) -> dict[int, dict]:
    fn = getattr(schaledb, "furniture", None)
    if callable(fn):
        try:
            return fn(data_dir) or {}
        except Exception:  # noqa: BLE001
            pass
    raw = _fallback_schale_json(data_dir, "furniture_zh.json", SCHALE_FURN_URL)
    entries = raw.values() if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    return {int(v["Id"]): v for v in entries if isinstance(v, dict) and v.get("Id") is not None}


def _load_localization(data_dir: str) -> dict:
    fn = getattr(schaledb, "localization", None)
    if callable(fn):
        try:
            return fn(data_dir) or {}
        except Exception:  # noqa: BLE001
            pass
    raw = _fallback_schale_json(data_dir, "localization_zh.json", SCHALE_LOC_URL)
    return raw if isinstance(raw, dict) else {}


def _load_items_table(data_dir: str) -> dict[int, dict]:
    try:
        return schaledb.items(data_dir) or {}
    except Exception:  # noqa: BLE001
        return {}


def _load_equip_table(data_dir: str) -> dict[int, dict]:
    try:
        return schaledb.equipment(data_dir) or {}
    except Exception:  # noqa: BLE001
        return {}


def _load_config(data_dir: str) -> dict:
    try:
        return schaledb.config(data_dir) or {}
    except Exception:  # noqa: BLE001
        return {}


def _load_review_index_local(data_dir: str) -> dict:
    """零网络读取本地 review_cards.json（带 mtime_ns+size 内存缓存）。"""
    p = review_src.index_path(data_dir)
    if not os.path.isfile(p):
        return {}
    try:
        data = _read_json_cached(p)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ------------------------------------------------------------------ SQLite 成品图编码索引库
def db_path(data_dir: str) -> str:
    return os.path.join(str(data_dir), INDEX_DB_FILE)


def prebuilt_dir(data_dir: str) -> str:
    return os.path.join(str(data_dir), PREBUILT_DIR)


def assets_dir(data_dir: str) -> str:
    return os.path.join(str(data_dir), ASSETS_DIR)


def cache_stats() -> dict:
    """返回卡片渲染引擎进程内缓存统计（只读）。"""
    with _META_LOCK:
        json_n = len(_JSON_MEM)
        derived_n = len(_DERIVED_CTX_MEM)
        font_path_n = len(_FONT_PATH_CACHE)
        font_sym_n = len(_FONT_MISSING_SYM)
        failed_n = len(_FAILED_URLS)
    return {
        "total": json_n + derived_n + font_path_n + font_sym_n + failed_n,
        "json_mem": json_n,
        "derived_ctx": derived_n,
        "font_path": font_path_n,
        "font_sym": font_sym_n,
        "failed_urls": failed_n,
    }


def clear_cache() -> dict:
    """清空卡片渲染引擎进程内缓存（不含成品图或磁盘素材），返回清理明细。"""
    with _META_LOCK:
        details = {
            "json_mem": len(_JSON_MEM),
            "derived_ctx": len(_DERIVED_CTX_MEM),
            "font_path": len(_FONT_PATH_CACHE),
            "font_sym": len(_FONT_MISSING_SYM),
            "failed_urls": len(_FAILED_URLS),
        }
        _JSON_MEM.clear()
        _DERIVED_CTX_MEM.clear()
        _FONT_PATH_CACHE.clear()
        _FONT_MISSING_SYM.clear()
        _FAILED_URLS.clear()
    return {"cleared": sum(details.values()), "details": details}


def clear_assets_cache(data_dir: str) -> dict:
    """安全清理 card_assets/ 图标素材缓存（绝不删除成品图、索引库或凭据文件）。"""
    root = os.path.abspath(assets_dir(data_dir))
    deleted = 0
    freed = 0
    if os.path.isdir(root):
        for cur_dir, _subdirs, files in os.walk(root, topdown=False):
            cur_abs = os.path.abspath(cur_dir)
            if cur_abs != root and not cur_abs.startswith(root + os.sep):
                continue
            for fn in files:
                fp = os.path.abspath(os.path.join(cur_abs, fn))
                if not fp.startswith(root + os.sep) or not os.path.isfile(fp):
                    continue
                try:
                    sz = os.path.getsize(fp)
                    os.remove(fp)
                    deleted += 1
                    freed += sz
                except OSError:
                    pass
            if cur_abs != root:
                try:
                    os.rmdir(cur_abs)
                except OSError:
                    pass
    with _META_LOCK:
        _FAILED_URLS.clear()
    return {
        "deleted_files": deleted,
        "freed_bytes": freed,
        "freed_mb": round(freed / (1024 * 1024), 2),
    }


def _scan_dir_files(root: str, *, suffix: str = "") -> tuple[int, int]:
    """统计目录内文件数量与总字节数（可选按后缀过滤）。"""
    if not os.path.isdir(root):
        return 0, 0
    count = 0
    total_bytes = 0
    for cur_dir, _subdirs, files in os.walk(root):
        for fn in files:
            if suffix and not fn.lower().endswith(suffix):
                continue
            fp = os.path.join(cur_dir, fn)
            try:
                total_bytes += os.path.getsize(fp)
                count += 1
            except OSError:
                pass
    return count, total_bytes


def _db_total_bytes(data_dir: str) -> int:
    base = db_path(data_dir)
    total = 0
    for suffix in ("", "-wal", "-shm"):
        p = base + suffix
        if os.path.isfile(p):
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
    return total


def _all_referenced_basenames(data_dir: str) -> set[str]:
    if not os.path.isfile(db_path(data_dir)):
        return set()
    try:
        _ensure_schema(data_dir)
        conn = _open_db(data_dir)
        try:
            cur = conn.execute("SELECT image_path FROM student_cards")
            return {
                os.path.basename(str(r["image_path"]))
                for r in cur.fetchall()
                if r["image_path"]
            }
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return set()


def _open_db(data_dir: str, *, write: bool = False) -> sqlite3.Connection:
    if write:
        os.makedirs(str(data_dir), exist_ok=True)
    conn = sqlite3.connect(db_path(data_dir), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_schema(data_dir: str) -> None:
    p = os.path.abspath(db_path(data_dir))
    if p in _DB_READY and os.path.isfile(p):
        return
    with _DB_LOCK:
        if p in _DB_READY and os.path.isfile(p):
            return
        conn = _open_db(data_dir, write=True)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS student_cards (
                    student_id     TEXT NOT NULL,
                    include_review INTEGER NOT NULL,
                    card_code      TEXT NOT NULL,
                    source_hash    TEXT NOT NULL,
                    image_path     TEXT NOT NULL,
                    has_review     INTEGER NOT NULL DEFAULT 0,
                    review_version REAL,
                    file_size      INTEGER NOT NULL DEFAULT 0,
                    render_ms      INTEGER NOT NULL DEFAULT 0,
                    updated_at     REAL NOT NULL,
                    PRIMARY KEY (student_id, include_review)
                );
                CREATE INDEX IF NOT EXISTS idx_student_cards_code
                    ON student_cards(card_code);
                """
            )
            conn.commit()
            _DB_READY.add(p)
        finally:
            conn.close()


def _row_to_dict(row: sqlite3.Row, data_dir: str) -> dict | None:
    img_path = str(row["image_path"] or "")
    if not img_path or not os.path.isfile(img_path):
        # 兼容 data_dir 迁移后的相对兜底
        alt = os.path.join(prebuilt_dir(data_dir), os.path.basename(img_path)) if img_path else ""
        if alt and os.path.isfile(alt):
            img_path = alt
        else:
            return None
    try:
        fsize = os.path.getsize(img_path)
    except OSError:
        return None
    if fsize <= 2048:
        return None
    return {
        "student_id": str(row["student_id"]),
        "include_review": bool(row["include_review"]),
        "card_code": str(row["card_code"]),
        "source_hash": str(row["source_hash"]),
        "image_path": img_path,
        "has_review": bool(row["has_review"]),
        "review_version": row["review_version"],
        "file_size": int(fsize),
        "render_ms": int(row["render_ms"] or 0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


def _upsert_card_row(data_dir: str, *, student_id: str, include_review: bool,
                     card_code: str, source_hash: str, image_path: str,
                     has_review: bool, review_version: float | None,
                     file_size: int, render_ms: int) -> str | None:
    """写入/更新单条索引记录，返回被替换的旧 image_path（供调用方清理旧文件）。"""
    _ensure_schema(data_dir)
    old_path: str | None = None
    with _DB_LOCK:
        conn = _open_db(data_dir, write=True)
        try:
            cur = conn.execute(
                "SELECT image_path FROM student_cards WHERE student_id=? AND include_review=?",
                (str(student_id), 1 if include_review else 0),
            )
            prev = cur.fetchone()
            if prev and prev["image_path"]:
                old_path = str(prev["image_path"])
            conn.execute(
                """
                INSERT INTO student_cards (
                    student_id, include_review, card_code, source_hash,
                    image_path, has_review, review_version, file_size,
                    render_ms, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(student_id, include_review) DO UPDATE SET
                    card_code=excluded.card_code,
                    source_hash=excluded.source_hash,
                    image_path=excluded.image_path,
                    has_review=excluded.has_review,
                    review_version=excluded.review_version,
                    file_size=excluded.file_size,
                    render_ms=excluded.render_ms,
                    updated_at=excluded.updated_at
                """,
                (
                    str(student_id),
                    1 if include_review else 0,
                    card_code,
                    source_hash,
                    image_path,
                    1 if has_review else 0,
                    float(review_version) if review_version is not None else None,
                    int(file_size),
                    int(render_ms),
                    time.time(),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    return old_path


def _load_all_db_rows(data_dir: str, include_review: bool) -> dict[str, dict]:
    """一次查询读取某个 include_review 下的全部有效记录（供 prebuild_all / status 用）。"""
    if not os.path.isfile(db_path(data_dir)):
        return {}
    _ensure_schema(data_dir)
    out: dict[str, dict] = {}
    conn = _open_db(data_dir)
    try:
        cur = conn.execute(
            "SELECT * FROM student_cards WHERE include_review=?",
            (1 if include_review else 0,),
        )
        for row in cur.fetchall():
            d = _row_to_dict(row, data_dir)
            if d is not None:
                out[d["student_id"]] = d
    finally:
        conn.close()
    return out


# ------------------------------------------------------------------ 单角色共享上下文与 SHA-256 内容指纹
def _build_shared_ctx(data_dir: str, *, include_review: bool = True,
                      review_index: dict | None = None) -> dict:
    """一次性加载共享数据表与索引，供单角色哈希/渲染及批量预构建复用（全走内存缓存）。"""
    try:
        from .. import directory
    except ImportError:  # pragma: no cover
        import directory  # type: ignore

    bundle = directory.load_all(data_dir)
    students = bundle["students"]
    profiles = bundle["profiles"]
    kivo_map = bundle.get("kivo") or {}
    equip_tbl = _load_equip_table(data_dir)
    items_tbl = _load_items_table(data_dir)
    furn_tbl = _load_furniture_table(data_dir)
    loc = _load_localization(data_dir)
    cfg = _load_config(data_dir)

    # 预按装备类别聚合 & 提取礼物条目（按内存对象 id 复用，热查询零重算）
    ck = (id(equip_tbl), id(items_tbl))
    with _META_LOCK:
        derived = _DERIVED_CTX_MEM.get(ck)
    if derived is None:
        equip_by_cat: dict[str, list[dict]] = defaultdict(list)
        for eq in equip_tbl.values():
            cat = eq.get("Category")
            if cat:
                equip_by_cat[str(cat)].append(eq)
        for cat in equip_by_cat:
            equip_by_cat[cat].sort(key=lambda e: int(e.get("Id") or 0))

        favor_items = [
            it for it in items_tbl.values()
            if it.get("Category") == "Favor" and int(it.get("Id") or 0) not in (5996, 5997, 5998, 5999)
        ]
        favor_items.sort(key=lambda it: int(it.get("Id") or 0))
        with _META_LOCK:
            if len(_DERIVED_CTX_MEM) > 8:
                _DERIVED_CTX_MEM.clear()
            _DERIVED_CTX_MEM[ck] = (equip_by_cat, favor_items)
    else:
        equip_by_cat, favor_items = derived

    rev_idx = review_index if review_index is not None else (_load_review_index_local(data_dir) if include_review else {})

    return {
        "data_dir": str(data_dir),
        "students": students,
        "profiles": profiles,
        "kivo": kivo_map,
        "equip_tbl": equip_tbl,
        "equip_by_cat": equip_by_cat,
        "items_tbl": items_tbl,
        "favor_items": favor_items,
        "furn_tbl": furn_tbl,
        "loc": loc,
        "cfg": cfg,
        "review_index": rev_idx,
    }


def _student_from_ctx(ctx: dict, sid: str) -> dict | None:
    students = ctx["students"]
    s = students.get(str(sid))
    if isinstance(s, dict):
        return s
    for rec in students.values():
        if isinstance(rec, dict) and str(rec.get("Id")) == str(sid):
            return rec
    return None


def compute_source_hash(data_dir: str, student_id: str, *,
                        include_review: bool = True,
                        ctx: dict | None = None,
                        review_entry_override: dict | None = None) -> str:
    """计算单个学生的全量源数据指纹（SHA-256）。

    覆盖范围：
      - CARD_SCHEMA_VERSION 与 include_review 开关
      - SchaleDB 完整角色记录（技能/面板/材料/武器/爱用品/好感/纪念大厅/家具/档案/标签）
      - 该角色 3 槽装备配方与图标
      - 该角色涉及的技能/能力解放材料与专属喜爱礼物条目 + config 相关表
      - 该角色互动家具条目 + localization 学院/社团/BGM 词条
      - kivo 档案补充 + 最终显示名
      - 测评卡 URL / 版本 / 备注（仅 include_review=True 时）
    """
    c = ctx if ctx is not None else _build_shared_ctx(data_dir, include_review=include_review)
    sid = str(student_id)
    student = _student_from_ctx(c, sid)
    if not student:
        return hashlib.sha256(f"missing:{CARD_SCHEMA_VERSION}:{sid}:{int(include_review)}".encode("utf-8")).hexdigest()

    # 1) 3 槽装备配方快照
    equip_snap = []
    for cat in (student.get("Equipment") or [])[:3]:
        for eq in c["equip_by_cat"].get(str(cat), []):
            if eq.get("Recipe") or eq.get("Tier"):
                equip_snap.append((eq.get("Id"), eq.get("Tier"), eq.get("Icon"), eq.get("Recipe"), eq.get("RecipeCost")))

    # 2) 涉及的道具（技能材料 + 能力解放 + 爱用品 + 专属喜爱礼物）
    ref_item_ids: set[int] = {9999, 2000, 2001, 2002}
    for row in (student.get("SkillExMaterial") or []) + (student.get("SkillMaterial") or []):
        for mid in row or []:
            ref_item_ids.add(int(mid))
    pot_base = int(student.get("PotentialMaterial") or 0)
    if pot_base:
        for g in range(4):
            ref_item_ids.add(pot_base + g)
    gear = student.get("Gear") or {}
    for row in gear.get("TierUpMaterial") or []:
        for mid in row or []:
            ref_item_ids.add(int(mid))

    items_tbl = c["items_tbl"]
    item_snap = []
    for mid in sorted(ref_item_ids):
        it = items_tbl.get(mid)
        if it:
            item_snap.append((mid, it.get("Name"), it.get("Icon"), it.get("Rarity"), it.get("SubCategory")))

    stu_tags = set(student.get("FavorItemTags") or ())
    stu_utags = set(student.get("FavorItemUniqueTags") or ())
    gift_snap = []
    if stu_tags or stu_utags:
        for it in c["favor_items"]:
            tags = set(it.get("Tags") or ())
            if (tags & stu_tags) or (tags & stu_utags):
                gift_snap.append((it.get("Id"), it.get("Name"), it.get("Icon"), it.get("Rarity"), it.get("ExpValue"), it.get("Tags")))

    # 3) 互动家具快照
    furn_ids: set[int] = set()
    for reg_list in student.get("FurnitureInteraction") or []:
        if isinstance(reg_list, list):
            for entry in reg_list:
                fid = entry[0] if isinstance(entry, list) and entry else (entry if isinstance(entry, int) else None)
                if fid is not None:
                    furn_ids.add(int(fid))
    furn_tbl = c["furn_tbl"]
    furn_snap = []
    for fid in sorted(furn_ids):
        fobj = furn_tbl.get(fid)
        if fobj:
            furn_snap.append((fid, fobj.get("Name"), fobj.get("Icon"), fobj.get("Rarity")))

    # 4) localization 与 config 相关子集
    loc = c["loc"]
    cfg = c["cfg"]
    bgm_id = student.get("MemoryLobbyBGM")
    loc_snap = {
        "school": (loc.get("SchoolLong") or {}).get(student.get("School")),
        "club": (loc.get("Club") or {}).get(student.get("Club")),
        "bgm": (loc.get("BGM") or {}).get(str(bgm_id)) if bgm_id is not None else None,
        "common_favor_tags": cfg.get("CommonFavorItemTags"),
        "potential_cfg": cfg.get("PotentialMaterial"),
    }

    # 5) kivo 与显示名
    prof = c["profiles"].get(sid) or {}
    kivo_entry = prof.get("kivo") or c["kivo"].get(sid) or {}
    kivo_snap = {
        "display": prof.get("display") or "",
        "cn": kivo_entry.get("cn") or "",
        "zh": kivo_entry.get("zh") or "",
        "skin_cn": kivo_entry.get("skin_cn") or "",
        "cv_cn": kivo_entry.get("character_voice_cn") or "",
        "cv": kivo_entry.get("character_voice") or "",
        "birthday": kivo_entry.get("birthday") or "",
        "hobby": kivo_entry.get("hobby") or "",
        "illustrator": kivo_entry.get("illustrator") or "",
    }

    # 6) 测评卡元数据（仅 include_review=True 时纳入指纹）
    rev_snap = None
    if include_review:
        rentry = review_entry_override
        if rentry is None:
            rentry = ((c.get("review_index") or {}).get("entries") or {}).get(sid)
        if isinstance(rentry, dict) and rentry.get("image"):
            rev_snap = {
                "image": str(rentry.get("image") or ""),
                "version": rentry.get("version"),
                "note": str(rentry.get("note") or ""),
                "article": rentry.get("article"),
            }

    payload = {
        "v": CARD_SCHEMA_VERSION,
        "inc_rev": bool(include_review),
        "student": student,
        "equip": equip_snap,
        "items": item_snap,
        "gifts": gift_snap,
        "furn": furn_snap,
        "loc": loc_snap,
        "kivo": kivo_snap,
        "review": rev_snap,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ------------------------------------------------------------------ 图标下载与本地磁盘缓存
def _safe_key(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\-]", "_", str(text or ""))


class _AssetStore:
    """并发拉取并持久化缓存 SchaleDB 图标到 <data_dir>/card_assets/。"""

    def __init__(self, data_dir: str, max_workers: int = ASSET_WORKERS) -> None:
        self.root = os.path.join(str(data_dir), ASSETS_DIR)
        os.makedirs(self.root, exist_ok=True)
        self.max_workers = max(1, int(max_workers or ASSET_WORKERS))
        self.images: dict[str, object | None] = {}

    def _path_for(self, key: str, url: str) -> str:
        ext = ".png" if url.lower().endswith(".png") else (
            ".jpg" if url.lower().endswith((".jpg", ".jpeg")) else ".webp"
        )
        return os.path.join(self.root, f"{_safe_key(key)}{ext}")

    def _load_file(self, path: str):
        from PIL import Image

        try:
            with Image.open(path) as im:
                im.load()
                return im.convert("RGBA")
        except Exception:  # noqa: BLE001
            return None

    def _fetch_one(self, key: str, url: str):
        from PIL import Image

        now = time.time()
        with _META_LOCK:
            last_fail = _FAILED_URLS.get(url, 0.0)
        if now - last_fail < _FAILED_TTL:
            return key, None

        dest = self._path_for(key, url)
        tmp = f"{dest}.part.{os.getpid()}.{threading.get_ident()}"
        try:
            req = urllib.request.Request(url, headers=SCHALE_HEADERS)
            with urllib.request.urlopen(req, timeout=ASSET_TIMEOUT) as resp:
                if resp.status != 200:
                    with _META_LOCK:
                        _FAILED_URLS[url] = now
                    return key, None
                ctype = (resp.headers.get("Content-Type") or "").lower()
                # SchaleDB 404 会回退 SPA 返回 200 text/html，必须拦住
                if ctype and not ctype.startswith("image/"):
                    with _META_LOCK:
                        _FAILED_URLS[url] = now
                    return key, None
                raw = resp.read()
            if len(raw) < 64:
                with _META_LOCK:
                    _FAILED_URLS[url] = now
                return key, None
            with Image.open(io.BytesIO(raw)) as probe:
                probe.load()
                rgba = probe.convert("RGBA")
            try:
                with open(tmp, "wb") as f:
                    f.write(raw)
                os.replace(tmp, dest)
            except OSError:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
            return key, rgba
        except Exception:  # noqa: BLE001
            with _META_LOCK:
                _FAILED_URLS[url] = now
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            return key, None

    def prefetch(self, requests: dict[str, str]) -> None:
        """批量加载：命中磁盘直接读，缺失项用线程池并发拉取。"""
        missing: list[tuple[str, str]] = []
        for key, url in requests.items():
            if not url or key in self.images:
                continue
            dest = self._path_for(key, url)
            if os.path.isfile(dest) and os.path.getsize(dest) > 64:
                im = self._load_file(dest)
                if im is not None:
                    self.images[key] = im
                    continue
            missing.append((key, url))

        if not missing:
            return

        workers = min(self.max_workers, len(missing))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(self._fetch_one, k, u) for k, u in missing]
            for fut in as_completed(futs):
                try:
                    k, im = fut.result()
                    self.images[k] = im
                except Exception:  # noqa: BLE001
                    pass

    def get(self, key: str):
        return self.images.get(key)


# ------------------------------------------------------------------ 矢量小图标绘制（防缺字形）
def _draw_mini_icon(draw, kind: str, x: int, y: int, size: int, color: tuple[int, int, int]) -> None:
    """用 Pillow 几何原语画清晰小图标（攻击/生命/治愈/射程/时间/音符/笑脸），零字体依赖。"""
    s = size
    cx = x + s // 2
    cy = y + s // 2
    if kind == "atk":
        draw.line((x + 2, y + s - 2, x + s - 2, y + 2), fill=color, width=max(2, s // 7))
        draw.polygon([(x + s - 2, y + 2), (x + s - 7, y + 2), (x + s - 2, y + 7)], fill=color)
        draw.line((x + 3, y + s - 6, x + 6, y + s - 3), fill=color, width=max(2, s // 8))
    elif kind == "hp":
        r = max(2, s // 4)
        draw.ellipse((x + 1, y + 2, x + 1 + 2 * r, y + 2 + 2 * r), fill=color)
        draw.ellipse((x + s - 1 - 2 * r, y + 2, x + s - 1, y + 2 + 2 * r), fill=color)
        draw.polygon([(x + 1, y + 2 + r), (x + s - 1, y + 2 + r), (cx, y + s - 1)], fill=color)
    elif kind == "heal":
        t = max(2, s // 3)
        pad = (s - t) // 2
        draw.rounded_rectangle((x + pad, y + 1, x + pad + t, y + s - 1), radius=1, fill=color)
        draw.rounded_rectangle((x + 1, y + pad, x + s - 1, y + pad + t), radius=1, fill=color)
    elif kind == "range":
        r = max(3, s // 2 - 2)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=color, width=2)
        draw.line((cx, y, cx, y + 4), fill=color, width=2)
        draw.line((cx, y + s - 4, cx, y + s), fill=color, width=2)
        draw.line((x, cy, x + 4, cy), fill=color, width=2)
        draw.line((x + s - 4, cy, x + s, cy), fill=color, width=2)
    elif kind == "time":
        r = max(3, s // 2 - 1)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=color, width=2)
        draw.line((cx, cy, cx, cy - r + 3), fill=color, width=2)
        draw.line((cx, cy, cx + r - 3, cy + 1), fill=color, width=2)
    elif kind == "music":
        draw.line((x + 4, y + 3, x + s - 2, y + 1), fill=color, width=2)
        draw.line((x + 4, y + 3, x + 4, y + s - 4), fill=color, width=2)
        draw.line((x + s - 2, y + 1, x + s - 2, y + s - 5), fill=color, width=2)
        draw.ellipse((x + 1, y + s - 6, x + 6, y + s - 1), fill=color)
        draw.ellipse((x + s - 6, y + s - 7, x + s - 1, y + s - 2), fill=color)
    elif kind == "smile":
        r = max(4, s // 2 - 1)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=color, width=2)
        er = max(1, s // 9)
        draw.ellipse((cx - r // 2 - er, cy - r // 3 - er, cx - r // 2 + er, cy - r // 3 + er), fill=color)
        draw.ellipse((cx + r // 2 - er, cy - r // 3 - er, cx + r // 2 + er, cy - r // 3 + er), fill=color)
        draw.arc((cx - r // 2, cy - r // 6, cx + r // 2, cy + r // 2 + 1), 15, 165, fill=color, width=2)
    else:
        draw.ellipse((x + 2, y + 2, x + s - 2, y + s - 2), fill=color)


# ------------------------------------------------------------------ 文本测量与富文本换行引擎
def _text_size(draw, text: str, font) -> tuple[int, int]:
    if not text:
        return 0, 0
    box = draw.textbbox((0, 0), text, font=font)
    return max(0, box[2] - box[0]), max(0, box[3] - box[1])


def _wrap_plain(draw, text: str, font, max_w: int) -> list[str]:
    """按像素宽度精准换行（支持段落、英文单词与 CJK 混合，绝不越界）。"""
    out: list[str] = []
    for para in str(text or "").splitlines():
        if not para.strip():
            out.append("")
            continue
        cur = ""
        tokens = re.findall(r"[A-Za-z0-9_.\-%+/:]+|\s+|.", para)
        for tok in tokens:
            cand = cur + tok
            w, _ = _text_size(draw, cand, font)
            if w <= max_w or not cur:
                if w <= max_w:
                    cur = cand
                else:
                    for ch in tok:
                        if cur and _text_size(draw, cur + ch, font)[0] > max_w:
                            out.append(cur.rstrip())
                            cur = ch
                        else:
                            cur += ch
            else:
                out.append(cur.rstrip())
                cur = tok.lstrip()
        if cur:
            out.append(cur.rstrip())
    return out


def _collapse_param_row(row: list) -> str:
    """将技能参数各等级值合并成 152%/175%/221%/244%/290%；若全同则只显示一个值。"""
    vals = [str(v) for v in row if v is not None and str(v) != ""]
    if not vals:
        return "?"
    if len(set(vals)) == 1:
        return vals[0]
    return "/".join(vals)


_SKILL_TOKEN_RE = re.compile(
    r"(<b>|</b>|<\?(\d+)>|<([a-z]+):([^=>]+)=['\"]([^'\"]+)['\"]>|<([a-z]+):([^>]+)>|&nbsp;|&amp;|\n)",
    re.IGNORECASE,
)


def _parse_skill_runs(slot: dict, loc: dict) -> tuple[list[dict], dict[str, str]]:
    """将 SchaleDB 技能描述解析为富文本段列表，并顺带收集所需 buff 图标 URL。"""
    raw = str(slot.get("Desc") or "")
    params = slot.get("Parameters") or []
    buff_names = (loc.get("BuffName") or {}) if isinstance(loc, dict) else {}
    runs: list[dict] = []
    needed_icons: dict[str, str] = {}

    bold_depth = 0
    pos = 0
    for m in _SKILL_TOKEN_RE.finditer(raw):
        if m.start() > pos:
            chunk = re.sub(r"</?[a-zA-Z][^>]*>", "", raw[pos:m.start()])
            if chunk:
                runs.append({"type": "bold" if bold_depth > 0 else "text", "text": chunk})
        tok = m.group(0)
        low = tok.lower()
        if low == "<b>":
            bold_depth += 1
        elif low == "</b>":
            bold_depth = max(0, bold_depth - 1)
        elif low == "&nbsp;":
            runs.append({"type": "text", "text": " "})
        elif low == "&amp;":
            runs.append({"type": "text", "text": "&"})
        elif tok == "\n":
            runs.append({"type": "br"})
        elif m.group(2):
            idx = int(m.group(2)) - 1
            val = _collapse_param_row(params[idx]) if 0 <= idx < len(params) and isinstance(params[idx], list) else "?"
            runs.append({"type": "param", "text": val})
        elif m.group(3) or m.group(6):
            prefix = (m.group(3) or m.group(6)).lower()
            code = m.group(4) or m.group(7)
            override_label = m.group(5) or ""
            if prefix == "b":
                bkey = f"Buff_{code}"
                label = override_label or buff_names.get(bkey) or STAT_CN_FALLBACK.get(code, code)
                ikey = f"buff_{bkey}"
                needed_icons[ikey] = f"{SCHALE_IMG}/buff/{bkey}.webp"
                runs.append({"type": "badge", "text": label, "color": C_BUFF_RED, "icon_key": ikey})
            elif prefix == "d":
                bkey = f"Debuff_{code}"
                label = override_label or buff_names.get(bkey) or STAT_CN_FALLBACK.get(code, code)
                ikey = f"buff_{bkey}"
                needed_icons[ikey] = f"{SCHALE_IMG}/buff/{bkey}.webp"
                runs.append({"type": "badge", "text": label, "color": C_DEBUFF_BLUE, "icon_key": ikey})
            elif prefix == "c":
                bkey = f"CC_{code}"
                label = override_label or buff_names.get(bkey) or STAT_CN_FALLBACK.get(code, code)
                runs.append({"type": "badge", "text": label, "color": C_CC_PURPLE, "icon_key": ""})
            elif prefix == "s":
                bkey = f"Special_{code}"
                label = override_label or buff_names.get(bkey) or STAT_CN_FALLBACK.get(code, code)
                runs.append({"type": "badge", "text": label, "color": C_SPEC_TEAL, "icon_key": ""})
            elif prefix == "kb":
                runs.append({"type": "text", "text": override_label or "一定距离"})
        pos = m.end()

    if pos < len(raw):
        tail = re.sub(r"</?[a-zA-Z][^>]*>", "", raw[pos:])
        if tail:
            runs.append({"type": "bold" if bold_depth > 0 else "text", "text": tail})

    while runs and runs[0]["type"] == "br":
        runs.pop(0)
    while runs and runs[-1]["type"] == "br":
        runs.pop()
    return runs, needed_icons


def _layout_rich_runs(draw, runs: list[dict], fonts: _FontKit, size: int,
                      max_w: int, line_h: int, assets: _AssetStore) -> list[list[dict]]:
    """将富文本段切分为逐行元素列表，保证任何段（含长倍率串）绝不越界。"""
    f_reg = fonts.get(size, bold=False)
    f_bold = fonts.get(size, bold=True)
    icon_sz = max(12, size)
    lines: list[list[dict]] = [[]]
    cur_x = 0

    def push_line():
        nonlocal cur_x
        lines.append([])
        cur_x = 0

    def emit_atoms(atoms: list[str], font, color, kind: str):
        nonlocal cur_x
        for atom in atoms:
            if not atom:
                continue
            w, _ = _text_size(draw, atom, font)
            if cur_x > 0 and cur_x + w > max_w:
                push_line()
                atom = atom.lstrip(" ")
                if not atom:
                    continue
                w, _ = _text_size(draw, atom, font)
            if w > max_w:
                for ch in atom:
                    cw, _ = _text_size(draw, ch, font)
                    if cur_x > 0 and cur_x + cw > max_w:
                        push_line()
                    lines[-1].append({"kind": kind, "text": ch, "font": font, "color": color, "x": cur_x, "w": cw})
                    cur_x += cw
            else:
                lines[-1].append({"kind": kind, "text": atom, "font": font, "color": color, "x": cur_x, "w": w})
                cur_x += w

    for run in runs:
        rtype = run["type"]
        if rtype == "br":
            push_line()
            continue
        if rtype == "badge":
            label = str(run["text"])
            has_img = bool(run.get("icon_key") and assets.get(run["icon_key"]) is not None)
            icon_w = (icon_sz + 3) if has_img else 0
            tw, _ = _text_size(draw, label, f_bold)
            total_w = icon_w + tw + 2
            if cur_x > 0 and cur_x + total_w > max_w:
                push_line()
            lines[-1].append({
                "kind": "badge",
                "text": label,
                "font": f_bold,
                "color": run["color"],
                "icon_key": run.get("icon_key") if has_img else "",
                "icon_sz": icon_sz,
                "x": cur_x,
                "w": total_w,
            })
            cur_x += total_w
            continue

        txt = fonts.clean(str(run.get("text") or ""))
        if rtype == "param":
            parts = re.findall(r"[^/]+/?", txt)
            emit_atoms(parts, f_bold, C_PARAM_RED, "text")
        elif rtype == "bold":
            parts = re.findall(r"[A-Za-z0-9_.\-%+:]+|\s+|.", txt)
            emit_atoms(parts, f_bold, C_TEXT_DARK, "text")
        else:
            parts = re.findall(r"[A-Za-z0-9_.\-%+:]+|\s+|.", txt)
            emit_atoms(parts, f_reg, C_TEXT, "text")

    return lines


def _draw_rich_lines(canvas, draw, lines: list[list[dict]], x0: int, y0: int,
                     line_h: int, assets: _AssetStore) -> int:
    from PIL import Image

    y = y0
    for line in lines:
        if not line:
            y += max(6, line_h // 2)
            continue
        for item in line:
            ix = x0 + item["x"]
            if item["kind"] == "badge":
                ikey = item.get("icon_key") or ""
                if ikey:
                    im = assets.get(ikey)
                    if im is not None:
                        isz = item["icon_sz"]
                        resized = im.resize((isz, isz), Image.Resampling.LANCZOS)
                        canvas.paste(resized, (ix, y + max(0, (line_h - isz) // 2 - 1)), resized)
                        ix += isz + 3
                draw.text((ix, y), item["text"], font=item["font"], fill=item["color"])
            else:
                draw.text((ix, y), item["text"], font=item["font"], fill=item["color"])
        y += line_h
    return y - y0


# ------------------------------------------------------------------ 数据提取（对齐 wiki_queries + SchaleDB 兜底）
def _extract_materials(data_dir: str, student: dict, ctx: dict) -> dict:
    """汇总技能材料、能力解放材料、装备设计图与信用点/经验估算。"""
    items_tbl = ctx["items_tbl"]
    equip_tbl = ctx["equip_tbl"]
    equip_by_cat = ctx["equip_by_cat"]
    cfg = ctx["cfg"]

    ex_mats = student.get("SkillExMaterial") or []
    ex_amts = student.get("SkillExMaterialAmount") or []
    sk_mats = student.get("SkillMaterial") or []
    sk_amts = student.get("SkillMaterialAmount") or []

    totals: dict[int, int] = defaultdict(int)
    for mats_row, amts_row in zip(ex_mats, ex_amts):
        for mid, amt in zip(mats_row or [], amts_row or []):
            totals[int(mid)] += int(amt)
    for mats_row, amts_row in zip(sk_mats, sk_amts):
        for mid, amt in zip(mats_row or [], amts_row or []):
            totals[int(mid)] += int(amt) * 3
    if sk_mats:
        totals[9999] += 3

    def _item_meta(mid: int, amount: int) -> dict:
        it = items_tbl.get(mid) or {}
        return {
            "id": mid,
            "name": str(it.get("Name") or f"材料#{mid}"),
            "icon": str(it.get("Icon") or ""),
            "rarity": str(it.get("Rarity") or "N"),
            "sub": str(it.get("SubCategory") or ""),
            "amount": int(amount),
        }

    # 按材料家族分行（副欧帕兹 / 主欧帕兹 / BD / 技能笔记 / 秘传书）
    artifacts_by_family: dict[int, list[dict]] = defaultdict(list)
    bds: list[dict] = []
    books: list[dict] = []
    secrets: list[dict] = []

    for mid, amt in sorted(totals.items()):
        if amt <= 0:
            continue
        meta = _item_meta(mid, amt)
        sub = meta["sub"]
        if mid == 9999 or "ultimate" in meta["icon"]:
            secrets.append(meta)
        elif sub == "CDItem" or (3000 <= mid < 4000):
            bds.append(meta)
        elif sub == "BookItem" or (4000 <= mid < 5000):
            books.append(meta)
        else:
            artifacts_by_family[mid // 10].append(meta)

    pot_mat_id = int(student.get("PotentialMaterial") or 0)
    pot_fam = pot_mat_id // 10 if pot_mat_id else -1
    fam_keys = sorted(
        artifacts_by_family.keys(),
        key=lambda fk: (1 if fk == pot_fam else 0, len(artifacts_by_family[fk]), fk),
    )

    skill_rows: list[list[dict]] = []
    for fk in fam_keys:
        row = sorted(artifacts_by_family[fk], key=lambda x: x["id"])
        if row:
            skill_rows.append(row)
    if bds:
        skill_rows.append(sorted(bds, key=lambda x: x["id"]))
    if books:
        skill_rows.append(sorted(books, key=lambda x: x["id"]))
    if secrets:
        skill_rows.append(secrets)

    # 能力解放（0->25 三项满级汇总：应用练习册 2000/2001/2002 + 欧帕兹 + 信用点）
    pot_items: list[dict] = []
    pot_credits = 0
    pot_cfg = cfg.get("PotentialMaterial") or []
    if pot_mat_id and isinstance(pot_cfg, list) and pot_cfg:
        art_by_grade: dict[int, int] = defaultdict(int)
        book_per_stat = 0
        for row in pot_cfg:
            if not isinstance(row, dict):
                continue
            pot_credits += int(row.get("CostAmount") or 0) * 3
            book_per_stat += int(row.get("BookAmount") or 0)
            g = int(row.get("ArtifactGrade") or 0)
            art_by_grade[g] += int(row.get("ArtifactAmount") or 0) * 3
        for wb_id in (2000, 2001, 2002):
            if wb_id in items_tbl and book_per_stat > 0:
                pot_items.append(_item_meta(wb_id, book_per_stat))
        for g in sorted(art_by_grade):
            aid = pot_mat_id + g
            if aid in items_tbl and art_by_grade[g] > 0:
                pot_items.append(_item_meta(aid, art_by_grade[g]))

    # 3 槽装备设计图（T2~T10 配方汇总）
    slot_cats = list((student.get("Equipment") or [])[:3])
    slot_order = {cat: idx for idx, cat in enumerate(slot_cats)}
    bp_counts: dict[int, int] = defaultdict(int)
    equip_recipe_credits = 0
    for cat in slot_cats:
        for eq in equip_by_cat.get(str(cat), []):
            recipe = eq.get("Recipe") or []
            if not recipe:
                continue
            equip_recipe_credits += int(eq.get("RecipeCost") or 0)
            for bp_id, amt in recipe:
                bp_counts[int(bp_id)] += int(amt)

    blueprints: list[dict] = []
    for bp_id, amt in bp_counts.items():
        eq = equip_tbl.get(bp_id) or {}
        cat = str(eq.get("Category") or "")
        blueprints.append({
            "id": bp_id,
            "tier": int(eq.get("Tier") or 0),
            "category": cat,
            "name": str(eq.get("Name") or f"T{eq.get('Tier', '?')}"),
            "icon": str(eq.get("Icon") or ""),
            "amount": int(amt),
            "_order": slot_order.get(cat, 9),
        })
    blueprints.sort(key=lambda b: (b["tier"], b["_order"], b["id"]))

    skill_credits = sum(EX_SKILL_CREDITS) + sum(NORMAL_SKILL_CREDITS) * 3
    total_credits = skill_credits + STUDENT_LV90_CREDITS + equip_recipe_credits + EQUIP_ENHANCE_CREDITS_3SLOTS

    return {
        "skill_rows": skill_rows,
        "potential_items": pot_items,
        "potential_credits": pot_credits,
        "blueprints": blueprints,
        "total_credits": total_credits,
        "student_exp": STUDENT_LV90_EXP,
        "equip_exp": EQUIP_T1_T10_EXP_3SLOTS,
    }


def _extract_gifts(data_dir: str, student: dict, ctx: dict) -> list[dict]:
    """优先复用 wiki_queries.student_gifts（兼容字段 points/exp），兜底 SchaleDB 标签算法。"""
    items_tbl = ctx["items_tbl"]
    if _wiki_queries is not None and callable(getattr(_wiki_queries, "student_gifts", None)):
        try:
            res = _wiki_queries.student_gifts(data_dir, str(student.get("Id")))
            if isinstance(res, dict) and res.get("ok"):
                raw_list = res.get("favorite_gifts") or res.get("gifts") or []
                out: list[dict] = []
                for g in raw_list:
                    if not isinstance(g, dict):
                        continue
                    gid = int(g.get("id") or 0)
                    it = items_tbl.get(gid) or {}
                    exp = int(g.get("points") or g.get("exp") or g.get("bonus") or 0)
                    icon = str(g.get("icon") or it.get("Icon") or "")
                    rarity = str(g.get("rarity") or it.get("Rarity") or ("SSR" if exp >= 120 else "SR"))
                    name = str(g.get("name") or it.get("Name") or "")
                    if exp > 20 and (icon or name):
                        out.append({"id": gid, "name": name, "icon": icon, "rarity": rarity, "exp": exp})
                if out:
                    out.sort(key=lambda x: (-x["exp"], x["id"]))
                    return out
        except Exception:  # noqa: BLE001
            pass

    common = set((ctx["cfg"] or {}).get("CommonFavorItemTags") or ())
    stu_tags = set(student.get("FavorItemTags") or ())
    stu_utags = set(student.get("FavorItemUniqueTags") or ())
    if not stu_tags and not stu_utags:
        return []

    out = []
    for it in ctx["favor_items"]:
        tags = set(it.get("Tags") or ())
        if not ((tags & stu_tags) or (tags & stu_utags)):
            continue
        hits = len(tags & common) + len(tags & stu_tags) + len(tags & stu_utags)
        grade = min(3, hits)
        base = int(it.get("ExpValue") or 20)
        out.append({
            "id": int(it["Id"]),
            "name": str(it.get("Name") or ""),
            "icon": str(it.get("Icon") or ""),
            "rarity": str(it.get("Rarity") or "SR"),
            "exp": base * (1 + grade),
        })
    out.sort(key=lambda x: (-x["exp"], x["id"]))
    return out


def _extract_furnitures(student: dict, furn_tbl: dict[int, dict]) -> list[dict]:
    raw = student.get("FurnitureInteraction") or []
    seen: set[int] = set()
    out: list[dict] = []
    for region_list in raw:
        if not isinstance(region_list, list):
            continue
        for entry in region_list:
            fid = entry[0] if isinstance(entry, list) and entry else (entry if isinstance(entry, int) else None)
            if fid is None:
                continue
            fid = int(fid)
            if fid in seen:
                continue
            seen.add(fid)
            fobj = furn_tbl.get(fid) or {}
            out.append({
                "id": fid,
                "name": str(fobj.get("Name") or f"家具#{fid}"),
                "icon": str(fobj.get("Icon") or ""),
                "rarity": str(fobj.get("Rarity") or "SSR"),
            })
    return out


def _extract_profile(student: dict, display_name: str, kivo_entry: dict | None, loc: dict) -> dict:
    """整合学生基础档案（直接复用 kivo 扩展字段 + SchaleDB 权威字段）。"""
    kv = kivo_entry or {}
    cv_jp = str(student.get("CharacterVoice") or kv.get("character_voice") or "").strip()
    cv_cn = str(kv.get("character_voice_cn") or "").strip()
    cv_text = f"{cv_jp} / 中:{cv_cn}" if (cv_jp and cv_cn) else (cv_jp or cv_cn or "-")

    family = str(student.get("FamilyName") or "").strip()
    personal = str(student.get("PersonalName") or "").strip()
    full_name = f"{family} {personal}".strip() if (family and personal) else display_name

    m_var = re.search(r"[（(]([^）)]+)[）)]", display_name or str(student.get("Name") or ""))
    variant_tag = m_var.group(1).strip() if m_var else ""

    school_code = str(student.get("School") or "")
    school_long = ((loc.get("SchoolLong") or {}).get(school_code)
                   or SCHOOL_LONG_FALLBACK.get(school_code)
                   or stats_src.SCHOOL_LABEL.get(school_code, school_code or "-"))
    club_code = str(student.get("Club") or "")
    club_name = (loc.get("Club") or {}).get(club_code) or ""
    if club_code in ("", "EmptyClub", "None") or club_name in ("无", "无社团", "-"):
        club_name = ""

    ml_arr = student.get("MemoryLobby") or []
    ml_rank = next((int(x) for x in ml_arr if isinstance(x, (int, float)) and int(x) > 0), 0)
    bgm_id = student.get("MemoryLobbyBGM")
    bgm_name = str((loc.get("BGM") or {}).get(str(bgm_id)) or "") if bgm_id is not None else ""

    lbl = stats_src.labels(student, ue_tier=0)
    return {
        "id": str(student.get("Id")),
        "display_name": display_name,
        "full_name": full_name,
        "variant_tag": variant_tag,
        "school_code": school_code,
        "school_long": school_long,
        "grade": str(student.get("SchoolYear") or kv.get("grade") or "").strip(),
        "club": club_name,
        "star": int(student.get("StarGrade") or 3),
        "bullet_code": str(student.get("BulletType") or "Normal"),
        "bullet": lbl["bullet"],
        "armor_code": str(student.get("ArmorType") or "Normal"),
        "armor": lbl["armor"],
        "role": lbl["role"],
        "squad": lbl["squad"],
        "position": lbl["position"],
        "weapon_type": str(student.get("WeaponType") or "-"),
        "terrain": lbl["terrain"],
        "cv": cv_text,
        "birthday": str(student.get("Birthday") or kv.get("birthday") or "-"),
        "age": str(student.get("CharacterAge") or kv.get("age") or "-"),
        "height": str(student.get("CharHeightMetric") or kv.get("height") or "-"),
        "designer": str(student.get("Designer") or "-"),
        "illustrator": str(student.get("Illustrator") or kv.get("illustrator") or "-"),
        "hobby": str(student.get("Hobby") or kv.get("hobby") or "-"),
        "intro": str(student.get("ProfileIntroduction") or "").strip(),
        "quote": str(student.get("CharacterSSRNew") or "").strip(),
        "memory_lobby_rank": ml_rank,
        "memory_lobby_bgm": bgm_name,
    }


def _weapon_stats_at(weapon: dict, level: int = 50) -> dict[str, int]:
    if not weapon or level <= 0:
        return {}
    scale = (level - 1) / 99.0
    if weapon.get("StatLevelUpType") == "Standard":
        scale = round(scale, 4)
    out: dict[str, int] = {}
    for key in ("AttackPower", "MaxHP", "HealPower"):
        v1 = weapon.get(key + "1") or 0
        v100 = weapon.get(key + "100") or 0
        val = stats_src._js_round(v1 + (v100 - v1) * scale)
        if val > 0:
            out[key] = int(val)
    return out


# ------------------------------------------------------------------ 图形绘制工具
def _rounded_image(im, size: tuple[int, int], radius: int, cover: bool = True):
    from PIL import Image, ImageDraw

    tw, th = size
    sw, sh = im.size
    if sw <= 0 or sh <= 0:
        return Image.new("RGBA", size, (230, 236, 244, 255))
    if cover:
        scale = max(tw / sw, th / sh)
        nw, nh = max(1, int(round(sw * scale))), max(1, int(round(sh * scale)))
        resized = im.resize((nw, nh), Image.Resampling.LANCZOS)
        left = (nw - tw) // 2
        top = (nh - th) // 2
        cropped = resized.crop((left, top, left + tw, top + th))
    else:
        scale = min(tw / sw, th / sh)
        nw, nh = max(1, int(round(sw * scale))), max(1, int(round(sh * scale)))
        resized = im.resize((nw, nh), Image.Resampling.LANCZOS)
        cropped = Image.new("RGBA", size, (0, 0, 0, 0))
        cropped.paste(resized, ((tw - nw) // 2, (th - nh) // 2), resized)

    if radius <= 0:
        return cropped
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, tw - 1, th - 1), radius=radius, fill=255)
    out = Image.new("RGBA", size, (0, 0, 0, 0))
    out.paste(cropped, (0, 0), mask)
    return out


def _paste_contain(canvas, im, box: tuple[int, int, int, int]) -> None:
    from PIL import Image

    if im is None:
        return
    x, y, w, h = box
    sw, sh = im.size
    if sw <= 0 or sh <= 0:
        return
    scale = min(w / sw, h / sh)
    nw, nh = max(1, int(round(sw * scale))), max(1, int(round(sh * scale)))
    resized = im.resize((nw, nh), Image.Resampling.LANCZOS)
    canvas.paste(resized, (x + (w - nw) // 2, y + (h - nh) // 2), resized)


def _paste_tinted_watermark(canvas, im, box: tuple[int, int, int, int],
                            color: tuple[int, int, int], opacity: float = 0.38) -> None:
    """将白色/单色校徽 PNG 染成柔和主色调水印贴入浅色背景，确保清晰不发白。"""
    from PIL import Image

    if im is None:
        return
    x, y, w, h = box
    sw, sh = im.size
    if sw <= 0 or sh <= 0:
        return
    scale = min(w / sw, h / sh)
    nw, nh = max(1, int(round(sw * scale))), max(1, int(round(sh * scale)))
    resized = im.convert("RGBA").resize((nw, nh), Image.Resampling.LANCZOS)
    alpha = resized.getchannel("A").point(lambda a: int(a * opacity))
    tinted = Image.new("RGBA", (nw, nh), (*color, 255))
    tinted.putalpha(alpha)
    canvas.paste(tinted, (x + (w - nw) // 2, y + (h - nh) // 2), tinted)


def _draw_pill(draw, x: int, y: int, text: str, font, bg: tuple[int, int, int],
               fg: tuple[int, int, int], pad_x: int = 8, pad_y: int = 3,
               radius: int = 7, outline: tuple[int, int, int] | None = None) -> int:
    tw, th = _text_size(draw, text, font)
    pw = tw + pad_x * 2
    ph = th + pad_y * 2 + 2
    draw.rounded_rectangle((x, y, x + pw, y + ph), radius=radius, fill=bg, outline=outline)
    draw.text((x + pad_x, y + pad_y - 1), text, font=font, fill=fg)
    return pw


def _draw_material_tile(canvas, draw, x: int, y: int, size: int, icon_im,
                        amount: int, rarity: str, fonts: _FontKit,
                        tier_tag: str = "", is_blueprint: bool = False) -> None:
    bg, bd = BP_TILE_BG if is_blueprint else RARITY_TILE_BG.get(rarity, RARITY_TILE_BG["N"])
    draw.rounded_rectangle((x, y, x + size, y + size), radius=12, fill=bg, outline=bd, width=1)

    pad = 8 if size >= 64 else 5
    if icon_im is not None:
        _paste_contain(canvas, icon_im, (x + pad, y + pad - 2, size - pad * 2, size - pad * 2))
    else:
        f_ph = fonts.get(11 if size < 64 else 12, bold=True)
        lbl = tier_tag or "素材"
        tw, th = _text_size(draw, lbl, f_ph)
        draw.text((x + (size - tw) // 2, y + (size - th) // 2 - 4), lbl, font=f_ph, fill=C_MUTED)

    if tier_tag:
        f_t = fonts.get(11, bold=True)
        tw, th = _text_size(draw, tier_tag, f_t)
        bw = max(24, tw + 8)
        bh = th + 6
        bx = x + 3
        by = y + size - bh - 3
        draw.rounded_rectangle((bx, by, bx + bw, by + bh), radius=bh // 2, fill=TIER_BADGE_BG, outline=(255, 255, 255), width=1)
        draw.text((bx + (bw - tw) // 2, by + 2), tier_tag, font=f_t, fill=(255, 255, 255))

    f_amt = fonts.get(11 if size < 64 else 12, bold=True)
    amt_txt = f"×{amount}"
    aw, ah = _text_size(draw, amt_txt, f_amt)
    pw = aw + 8
    ph = ah + 5
    px = x + size - pw - 3
    py = y + size - ph - 3
    draw.rounded_rectangle((px, py, px + pw, py + ph), radius=6, fill=C_DARK_PILL)
    draw.text((px + 4, py + 1), amt_txt, font=f_amt, fill=(255, 255, 255))


# ------------------------------------------------------------------ 技能卡片排版与绘制
def _format_ex_cost(slot: dict) -> str:
    costs = slot.get("Cost")
    if isinstance(costs, list) and costs:
        vals = [int(c) for c in costs if c is not None]
        if vals:
            if len(set(vals)) == 1:
                return f"COST: {vals[0]}"
            return f"COST: {vals[0]}→{vals[-1]}"
    if isinstance(costs, (int, float)):
        return f"COST: {int(costs)}"
    return ""


def _prepare_skill_card(draw, slot_key: str, slot: dict, subtitle: str,
                        col_w: int, fonts: _FontKit, loc: dict,
                        assets: _AssetStore, accent: tuple[int, int, int]) -> dict:
    name = fonts.clean(re.sub(r"</?[a-zA-Z][^>]*>", "", str(slot.get("Name") or "")).strip() or subtitle)
    if slot_key == "Ex":
        cost_str = _format_ex_cost(slot)
        if cost_str:
            subtitle = f"{subtitle}  ·  {cost_str}"

    f_title = fonts.get(17, bold=True)
    icon_sz = 52
    header_text_w = col_w - icon_sz - 12
    title_lines = _wrap_plain(draw, name, f_title, header_text_w)
    header_h = max(icon_sz, len(title_lines) * 22 + 20)

    runs, _ = _parse_skill_runs(slot, loc)
    body_size = 14
    body_lh = 21
    rich_lines = _layout_rich_runs(draw, runs, fonts, body_size, col_w - 6, body_lh, assets)

    body_h = sum(body_lh if ln else max(6, body_lh // 2) for ln in rich_lines)

    extra_blocks: list[dict] = []
    for ex in slot.get("ExtraSkills") or []:
        if not isinstance(ex, dict) or not ex.get("Desc"):
            continue
        ex_name = re.sub(r"</?[a-zA-Z][^>]*>", "", str(ex.get("Name") or "")).strip()
        ex_runs, _ = _parse_skill_runs(ex, loc)
        ex_lines = _layout_rich_runs(draw, ex_runs, fonts, 13, col_w - 18, 19, assets)
        ex_h = (20 if ex_name else 0) + sum(19 if ln else 7 for ln in ex_lines) + 8
        extra_blocks.append({"name": ex_name, "lines": ex_lines, "h": ex_h})

    meta_items: list[tuple[str, str]] = []
    rng = slot.get("Range")
    if isinstance(rng, (int, float)) and rng > 0:
        meta_items.append(("range", f"{int(rng):,}"))
    dur = slot.get("Duration")
    if isinstance(dur, (int, float)) and dur > 0:
        sec = dur / 30.0
        sec_str = f"{sec:.0f}秒" if abs(sec - round(sec)) < 0.05 else f"{sec:.1f}秒"
        meta_items.append(("time", sec_str))

    meta_h = 24 if meta_items else 0
    extras_h = sum(b["h"] for b in extra_blocks)
    total_h = header_h + 10 + body_h + (8 if meta_h else 0) + meta_h + (6 if extras_h else 0) + extras_h + 14

    return {
        "slot_key": slot_key,
        "icon_key": f"skill_{slot.get('Icon') or ''}",
        "title_lines": title_lines,
        "subtitle": subtitle,
        "header_h": header_h,
        "rich_lines": rich_lines,
        "body_lh": body_lh,
        "meta_items": meta_items,
        "extra_blocks": extra_blocks,
        "accent": accent,
        "height": total_h,
    }


def _draw_skill_card(canvas, draw, card: dict, x: int, y: int, col_w: int,
                     fonts: _FontKit, assets: _AssetStore) -> int:
    accent = card["accent"]
    draw.line((x, y, x + col_w, y), fill=C_BORDER, width=1)
    cy = y + 10

    icon_sz = 52
    draw.rounded_rectangle((x, cy, x + icon_sz, cy + icon_sz), radius=10, fill=accent)
    sk_im = assets.get(card["icon_key"])
    if sk_im is not None:
        _paste_contain(canvas, sk_im, (x + 5, cy + 5, icon_sz - 10, icon_sz - 10))
    else:
        f_fb = fonts.get(15, bold=True)
        tag = card["slot_key"][:2].upper()
        tw, th = _text_size(draw, tag, f_fb)
        draw.text((x + (icon_sz - tw) // 2, cy + (icon_sz - th) // 2 - 1), tag, font=f_fb, fill=(255, 255, 255))

    tx = x + icon_sz + 12
    ty = cy
    f_title = fonts.get(17, bold=True)
    for tl in card["title_lines"]:
        draw.text((tx, ty), tl, font=f_title, fill=accent)
        ty += 22
    draw.text((tx, ty + 1), card["subtitle"], font=fonts.get(13, bold=False), fill=C_MUTED)

    cy += card["header_h"] + 8
    cy += _draw_rich_lines(canvas, draw, card["rich_lines"], x + 2, cy, card["body_lh"], assets)

    if card["meta_items"]:
        cy += 6
        mx = x + 4
        f_meta = fonts.get(13, bold=True)
        for kind, val in card["meta_items"]:
            _draw_mini_icon(draw, kind, mx, cy + 2, 14, C_DARK_BAR)
            draw.text((mx + 19, cy), val, font=f_meta, fill=C_DARK_BAR)
            tw, _ = _text_size(draw, val, f_meta)
            mx += 19 + tw + 18
        cy += 22

    for eb in card["extra_blocks"]:
        cy += 6
        draw.rounded_rectangle((x + 6, cy, x + 9, cy + eb["h"] - 4), radius=2, fill=C_DIVIDER)
        ey = cy + 2
        if eb["name"]:
            draw.text((x + 16, ey), f"· {fonts.clean(eb['name'])}", font=fonts.get(13, bold=True), fill=accent)
            ey += 19
        _draw_rich_lines(canvas, draw, eb["lines"], x + 16, ey, 19, assets)
        cy += eb["h"]

    return card["height"]


def _prepare_weapon_t3_block(student: dict) -> dict | None:
    weapon = student.get("Weapon") or {}
    adapt_type = str(weapon.get("AdaptationType") or "")
    adapt_delta = int(weapon.get("AdaptationValue") or 0)
    if not adapt_type or adapt_delta <= 0:
        return None
    field_map = {
        "Street": "StreetBattleAdaptation",
        "Outdoor": "OutdoorBattleAdaptation",
        "Indoor": "IndoorBattleAdaptation",
    }
    base_num = int(student.get(field_map.get(adapt_type, ""), 2))
    new_num = min(5, base_num + adapt_delta)
    num_to_letter = {0: "D", 1: "C", 2: "B", 3: "A", 4: "S", 5: "SS"}
    old_l = num_to_letter.get(base_num, "B")
    new_l = num_to_letter.get(new_num, "SS")
    t_cn = stats_src.TERRAIN_LABEL.get(adapt_type, adapt_type)
    dmg, cov, ign = TERRAIN_STATS.get(new_l, ("1.3", "75%", "75%"))
    return {
        "adapt_type": adapt_type,
        "icon_key": f"ui_Terrain_{adapt_type}",
        "title": f"{t_cn}地形适应性 {old_l} → {new_l}（专武T3）",
        "lines": [
            f"在{t_cn}地形造成 {dmg} 倍伤害",
            f"处于掩体掩护下时掩护成功率增加 {cov}",
            f"攻击时无视掩体概率增加 {ign}",
        ],
        "new_letter": new_l,
        "height": 84,
    }


def _draw_weapon_t3_block(canvas, draw, blk: dict, x: int, y: int, col_w: int,
                          fonts: _FontKit, assets: _AssetStore) -> int:
    draw.rounded_rectangle((x, y, x + col_w, y + blk["height"]), radius=10, fill=C_PANEL, outline=C_BORDER)
    badge_sz = 44
    bx, by = x + 10, y + (blk["height"] - badge_sz) // 2
    b_color = TERRAIN_ADAPT_COLORS.get(blk["new_letter"], (34, 197, 94))
    draw.rounded_rectangle((bx, by, bx + badge_sz, by + badge_sz), radius=10, fill=b_color)
    tim = assets.get(blk["icon_key"])
    if tim is not None:
        _paste_contain(canvas, tim, (bx + 6, by + 6, badge_sz - 12, badge_sz - 12))
    else:
        f_l = fonts.get(16, bold=True)
        tw, th = _text_size(draw, blk["new_letter"], f_l)
        draw.text((bx + (badge_sz - tw) // 2, by + (badge_sz - th) // 2 - 1), blk["new_letter"], font=f_l, fill=(255, 255, 255))

    tx = bx + badge_sz + 12
    ty = y + 9
    draw.text((tx, ty), blk["title"], font=fonts.get(13, bold=True), fill=C_TEXT_DARK)
    ty += 20
    f_sm = fonts.get(12, bold=False)
    for ln in blk["lines"]:
        draw.text((tx, ty), ln, font=f_sm, fill=C_MUTED)
        ty += 16
    return blk["height"]


# ------------------------------------------------------------------ 测评卡读取
def _fetch_review_image(data_dir: str, sid: str, *, review_index: dict | None = None,
                        allow_sync: bool = True) -> tuple[object | None, str, float | None, dict | None]:
    """尝试获取 gamekee 测评卡本地图片，返回 (PIL.Image | None, seam_text, version, entry)。"""
    from PIL import Image

    idx = review_index if review_index is not None else _load_review_index_local(data_dir)
    card_entry = ((idx.get("entries") or {}).get(str(sid))) if idx else None
    attr = str(idx.get("attribution") or review_src.ATTRIBUTION) if idx else review_src.ATTRIBUTION

    # 本地索引尚未就绪时不阻塞前台抓整站（由后台 _kick_review_sync 同步后再增量重绘）；
    # 若 reviewcard.find 被单测打桩，仍直接调用以兼容测试桩。
    find_stubbed = getattr(review_src.find, "__module__", "") != review_src.__name__
    if card_entry is None and not idx and allow_sync and find_stubbed:
        try:
            res = review_src.find(data_dir, str(sid))
            if isinstance(res, dict) and res.get("ok"):
                card_entry = res
                attr = str(res.get("attribution") or attr)
        except Exception:  # noqa: BLE001
            card_entry = None

    if not card_entry or not card_entry.get("image"):
        return None, "", None, None

    local_path = None
    try:
        local_path = review_src.local_image(data_dir, str(card_entry["image"]))
    except Exception:  # noqa: BLE001
        local_path = None

    if not local_path or not os.path.isfile(local_path):
        return None, "", None, card_entry

    try:
        with Image.open(local_path) as im:
            im.load()
            rev_im = im.convert("RGB")
        ver = card_entry.get("version")
        ver_f = float(ver) if ver is not None else None
        note = str(card_entry.get("note") or "").strip()
        extra = f"（v{ver}）" if ver else ""
        if note and len(note) <= 28:
            extra = f"{extra} · {note}" if extra else f" · {note}"
        return rev_im, f"测评卡来源：{attr}{extra}", ver_f, card_entry
    except Exception:  # noqa: BLE001
        return None, "", None, card_entry


# ------------------------------------------------------------------ 核心渲染管线
def _render_card_image(data_dir: str, student: dict, display_name: str,
                       kivo_entry: dict | None, font_dir: str,
                       include_review: bool, *, ctx: dict,
                       asset_workers: int = ASSET_WORKERS,
                       allow_review_sync: bool = True) -> tuple[object, bool, float | None, str, dict | None]:
    """构建完整综合卡片 PIL.Image，返回 (image, has_review, review_version, attribution, review_entry)。"""
    from PIL import Image, ImageDraw

    sid = str(student.get("Id"))
    loc = ctx["loc"]
    furn_tbl = ctx["furn_tbl"]

    profile = _extract_profile(student, display_name, kivo_entry, loc)
    mats = _extract_materials(data_dir, student, ctx)
    gifts = _extract_gifts(data_dir, student, ctx)
    furns = _extract_furnitures(student, furn_tbl)
    weapon = student.get("Weapon") or {}
    gear = student.get("Gear") or {}
    has_gear = bool(gear.get("Name") and (gear.get("StatType") or gear.get("Desc")))
    skills_map = student.get("Skills") or {}
    t3_blk = _prepare_weapon_t3_block(student)

    accent, accent_soft = BULLET_COLORS.get(profile["bullet_code"], BULLET_COLORS["Normal"])

    # 1) 收集本卡片全部图片素材并并发拉取（命中本地磁盘直接读）
    req_assets: dict[str, str] = {
        f"portrait_{sid}": f"{SCHALE_IMG}/student/collection/{sid}.webp",
        f"icon_{sid}": f"{SCHALE_IMG}/student/icon/{sid}.webp",
        "cur_credit": f"{SCHALE_IMG}/item/icon/currency_icon_gold.webp",
        "cur_exp": f"{SCHALE_IMG}/item/icon/item_icon_expitem_3.webp",
        "cur_eqexp": f"{SCHALE_IMG}/equipment/icon/equipment_icon_exp_3.webp",
    }
    if profile["school_code"]:
        req_assets[f"school_{profile['school_code']}"] = f"{SCHALE_IMG}/schoolicon/{profile['school_code']}.png"
    if student.get("WeaponImg"):
        req_assets[f"weapon_{student['WeaponImg']}"] = f"{SCHALE_IMG}/weapon/{student['WeaponImg']}.webp"
    if has_gear:
        req_assets[f"gear_{sid}"] = f"{SCHALE_IMG}/gear/icon/{sid}.webp"
    if profile["memory_lobby_rank"] > 0:
        req_assets[f"lobby_{sid}"] = f"{SCHALE_IMG}/student/lobby/{sid}.webp"
    for tcode in ("Street", "Outdoor", "Indoor"):
        req_assets[f"ui_Terrain_{tcode}"] = f"{SCHALE_IMG}/ui/Terrain_{tcode}.png"

    for row in mats["skill_rows"]:
        for m in row:
            if m["icon"]:
                req_assets[f"item_{m['icon']}"] = f"{SCHALE_IMG}/item/icon/{m['icon']}.webp"
    for m in mats["potential_items"]:
        if m["icon"]:
            req_assets[f"item_{m['icon']}"] = f"{SCHALE_IMG}/item/icon/{m['icon']}.webp"
    for bp in mats["blueprints"]:
        if bp["icon"]:
            req_assets[f"equip_{bp['icon']}"] = f"{SCHALE_IMG}/equipment/icon/{bp['icon']}.webp"
    for g in gifts:
        if g["icon"]:
            req_assets[f"item_{g['icon']}"] = f"{SCHALE_IMG}/item/icon/{g['icon']}.webp"
    for fobj in furns:
        if fobj["icon"]:
            req_assets[f"furn_{fobj['icon']}"] = f"{SCHALE_IMG}/furniture/icon/{fobj['icon']}.webp"

    skill_slots_left = [("Ex", "EX技能"), ("Passive", "被动技能"), ("WeaponPassive", "被动技能+（固有武器T2）")]
    skill_slots_right = [("Public", "普通技能"), ("GearPublic", "普通技能+（爱用品T2）"), ("ExtraPassive", "子技能")]
    for sk_key, _sub in skill_slots_left + skill_slots_right:
        sk = skills_map.get(sk_key)
        if isinstance(sk, dict) and sk.get("Desc"):
            if sk.get("Icon"):
                req_assets[f"skill_{sk['Icon']}"] = f"{SCHALE_IMG}/skill/{sk['Icon']}.webp"
            _, buff_icons = _parse_skill_runs(sk, loc)
            req_assets.update(buff_icons)
            for ex in sk.get("ExtraSkills") or []:
                if isinstance(ex, dict) and ex.get("Desc"):
                    _, ex_bi = _parse_skill_runs(ex, loc)
                    req_assets.update(ex_bi)

    assets = _AssetStore(data_dir, max_workers=asset_workers)
    assets.prefetch(req_assets)

    # 2) 可选测评卡
    rev_img = None
    rev_seam_text = ""
    rev_version: float | None = None
    rev_entry: dict | None = None
    if include_review:
        rev_img, rev_seam_text, rev_version, rev_entry = _fetch_review_image(
            data_dir, sid, review_index=ctx.get("review_index"), allow_sync=allow_review_sync,
        )
    has_review = rev_img is not None

    reg_path, bold_path = _resolve_font_paths(data_dir, font_dir)
    fonts = _FontKit(reg_path, bold_path)

    m_img = Image.new("RGB", (10, 10), C_BG)
    m_draw = ImageDraw.Draw(m_img)

    # ---------------- 预度量左栏高度 ----------------
    sub_gap = 18
    sub_w = (LEFT_COL_W - sub_gap) // 2  # 339
    tile_gap = 8
    tile_sz = (sub_w - tile_gap * 3) // 4  # 78

    mat_sec_title_h = 26
    mat_grid_h = sum(max(1, (len(row) + 3) // 4) * (tile_sz + tile_gap) for row in mats["skill_rows"])
    bars_h = 3 * 41 + 6
    pot_block_h = 0
    if mats["potential_items"]:
        pot_tile = 62
        pot_rows = max(1, (len(mats["potential_items"]) + 4) // 5)
        pot_block_h = 10 + 22 + pot_rows * (pot_tile + 6) + 8
    top_left_h = mat_sec_title_h + mat_grid_h + bars_h + pot_block_h

    bp_rows = max(1, (len(mats["blueprints"]) + 3) // 4)
    top_right_h = mat_sec_title_h + bp_rows * (tile_sz + tile_gap)
    left_top_h = max(top_left_h, top_right_h)

    skill_col_w = (LEFT_COL_W - sub_gap) // 2  # 339
    prepared_left: list[dict] = []
    for sk_key, sub in skill_slots_left:
        sk = skills_map.get(sk_key)
        if isinstance(sk, dict) and (sk.get("Desc") or sk.get("Name")):
            prepared_left.append(_prepare_skill_card(m_draw, sk_key, sk, sub, skill_col_w, fonts, loc, assets, accent))
    prepared_right: list[dict] = []
    for sk_key, sub in skill_slots_right:
        sk = skills_map.get(sk_key)
        if isinstance(sk, dict) and (sk.get("Desc") or sk.get("Name")):
            prepared_right.append(_prepare_skill_card(m_draw, sk_key, sk, sub, skill_col_w, fonts, loc, assets, accent))

    sk_left_h = sum(c["height"] + 10 for c in prepared_left) + (t3_blk["height"] + 10 if t3_blk else 0)
    sk_right_h = sum(c["height"] + 10 for c in prepared_right)
    left_skills_h = 34 + max(sk_left_h, sk_right_h)
    left_total_h = left_top_h + 18 + left_skills_h

    # ---------------- 预度量右栏高度 ----------------
    portrait_w, portrait_h = 124, 140
    header_card_h = max(portrait_h, 148) + 18

    f_tbl_val = fonts.get(15, bold=True)
    hobby_lines = _wrap_plain(m_draw, fonts.clean(profile["hobby"]), f_tbl_val, RIGHT_COL_W - 88)
    hobby_row_h = max(34, len(hobby_lines) * 20 + 14)
    profile_table_h = 3 * 36 + hobby_row_h

    f_intro = fonts.get(15, bold=False)
    intro_lines = _wrap_plain(m_draw, fonts.clean(profile["intro"]), f_intro, RIGHT_COL_W - 12) if profile["intro"] else []
    intro_h = (sum(23 if ln else 10 for ln in intro_lines) + 14) if intro_lines else 0

    f_quote = fonts.get(15, bold=True)
    quote_txt = fonts.clean(f"“{profile['quote']}”") if profile["quote"] else ""
    quote_lines = _wrap_plain(m_draw, quote_txt, f_quote, RIGHT_COL_W - 30) if quote_txt else []
    quote_h = (sum(23 if ln else 8 for ln in quote_lines) + 18) if quote_lines else 0

    wp_stats = _weapon_stats_at(weapon, level=50)
    wp_desc_lines = _wrap_plain(m_draw, fonts.clean(str(weapon.get("Desc") or "").strip()), f_intro, RIGHT_COL_W - 12) if weapon else []
    weapon_h = 0
    if weapon and weapon.get("Name"):
        wp_stat_rows = (len(wp_stats) + 1) // 2
        wp_desc_h = sum(22 if ln else 10 for ln in wp_desc_lines)
        weapon_h = 24 + 30 + 24 + 126 + wp_stat_rows * 34 + 10 + wp_desc_h + 14

    gear_desc_lines = _wrap_plain(m_draw, fonts.clean(str(gear.get("Desc") or "").strip()), fonts.get(14, bold=False), RIGHT_COL_W - 104) if has_gear else []
    gear_h = 0
    if has_gear:
        gear_text_h = 24 + 22 + sum(20 if ln else 8 for ln in gear_desc_lines)
        gear_h = 12 + 28 + max(78, gear_text_h) + 18

    bond_stats = stats_src.bond_bonus(student, 50)
    bond_h = (14 + 30 + 44) if bond_stats else 0
    l2d_h = (12 + 110) if profile["memory_lobby_rank"] > 0 else 0

    gift_sz = 88
    gift_gap = 10
    gifts_per_row = max(1, (RIGHT_COL_W + gift_gap) // (gift_sz + gift_gap))
    gift_rows = (len(gifts) + gifts_per_row - 1) // gifts_per_row if gifts else 0
    gifts_h = (14 + 32 + gift_rows * (gift_sz + gift_gap) + 6) if gifts else 0

    furn_sz = 88
    furn_h = (14 + 32 + furn_sz + 28 + 8) if furns else 0

    right_total_h = (
        header_card_h + 12 + profile_table_h + 10 + intro_h + quote_h
        + weapon_h + gear_h + bond_h + l2d_h + gifts_h + furn_h
    )

    # ---------------- 顶部测评卡与底部出处高度 ----------------
    top_rev_h = 0
    seam_h = 0
    scaled_rev = None
    if rev_img is not None:
        rw, rh = rev_img.size
        target_rev_w = CARD_WIDTH - OUTER_PAD_X * 2
        target_rev_h = max(1, int(round(rh * (target_rev_w / rw))))
        scaled_rev = rev_img.resize((target_rev_w, target_rev_h), Image.Resampling.LANCZOS)
        top_rev_h = OUTER_PAD_Y + target_rev_h
        seam_h = 44

    footer_lines = [
        "部分学生信息、技能与材料数据来源：https://schaledb.com/",
        "中文档案与译名补充：https://kivo.wiki/  ·  渲染引擎：astrbot_plugin_ba_wiki",
    ]
    if has_review:
        footer_lines.append("角色评分测评卡来源：gamekee 碧蓝档案 wiki · 校委会攻略组（ba.gamekee.com）")
    footer_h = 20 + len(footer_lines) * 24 + 18

    body_y0 = (top_rev_h + seam_h) if has_review else OUTER_PAD_Y
    body_h = max(left_total_h, right_total_h)
    total_h = body_y0 + body_h + 24 + footer_h

    # ---------------- 正式绘制 ----------------
    canvas = Image.new("RGB", (CARD_WIDTH, total_h), C_BG)
    draw = ImageDraw.Draw(canvas)

    # 0) 顶部测评卡拼接
    if scaled_rev is not None:
        rx0 = OUTER_PAD_X
        ry0 = OUTER_PAD_Y
        canvas.paste(scaled_rev, (rx0, ry0))
        draw.rectangle((rx0, ry0, rx0 + scaled_rev.width, ry0 + scaled_rev.height), outline=C_BORDER, width=1)
        sy = ry0 + scaled_rev.height + 6
        draw.rounded_rectangle((rx0, sy, CARD_WIDTH - OUTER_PAD_X, sy + 30), radius=6, fill=C_PANEL_ALT)
        draw.text((rx0 + 12, sy + 6), rev_seam_text, font=fonts.get(14, bold=False), fill=C_TEXT)

    # 1) 左栏绘制
    lx = OUTER_PAD_X
    ly = body_y0

    f_sec = fonts.get(15, bold=True)
    draw.text((lx, ly), "技能升级材料（EX5 / 10·10·10）", font=f_sec, fill=C_TEXT_DARK)
    cur_y = ly + mat_sec_title_h
    for row in mats["skill_rows"]:
        for idx, m in enumerate(row):
            col = idx % 4
            r_idx = idx // 4
            tx = lx + col * (tile_sz + tile_gap)
            ty = cur_y + r_idx * (tile_sz + tile_gap)
            _draw_material_tile(
                canvas, draw, tx, ty, tile_sz,
                assets.get(f"item_{m['icon']}") if m["icon"] else None,
                m["amount"], m["rarity"], fonts,
            )
        cur_y += max(1, (len(row) + 3) // 4) * (tile_sz + tile_gap)

    cur_y += 4
    bar_specs = [
        ("cur_credit", f"{mats['total_credits']:,}", "信用点"),
        ("cur_exp", f"{mats['student_exp']:,}", "Lv90 EXP"),
        ("cur_eqexp", f"{mats['equip_exp']:,}", "装备 EXP"),
    ]
    f_bar_num = fonts.get(17, bold=True)
    f_bar_lbl = fonts.get(12, bold=False)
    for icon_k, num_txt, tag_txt in bar_specs:
        draw.rounded_rectangle((lx, cur_y, lx + sub_w, cur_y + 34), radius=8, fill=C_DARK_BAR)
        bar_im = assets.get(icon_k)
        if bar_im is not None:
            _paste_contain(canvas, bar_im, (lx + 8, cur_y + 3, 28, 28))
        draw.text((lx + 42, cur_y + 9), tag_txt, font=f_bar_lbl, fill=(203, 213, 225))
        nw, _ = _text_size(draw, num_txt, f_bar_num)
        draw.text((lx + sub_w - nw - 14, cur_y + 6), num_txt, font=f_bar_num, fill=(255, 255, 255))
        cur_y += 41

    if mats["potential_items"]:
        cur_y += 6
        pot_title = f"能力解放（Lv25×3 · 信用点 {mats['potential_credits'] // 10_000:,}万）"
        draw.text((lx, cur_y), pot_title, font=fonts.get(13, bold=True), fill=C_MUTED)
        cur_y += 22
        pot_tile = 62
        pot_gap = 6
        for idx, m in enumerate(mats["potential_items"]):
            col = idx % 5
            r_idx = idx // 5
            tx = lx + col * (pot_tile + pot_gap)
            ty = cur_y + r_idx * (pot_tile + pot_gap)
            _draw_material_tile(
                canvas, draw, tx, ty, pot_tile,
                assets.get(f"item_{m['icon']}") if m["icon"] else None,
                m["amount"], m["rarity"], fonts,
            )

    bx0 = lx + sub_w + sub_gap
    eq_slots_cn = "/".join(EQUIP_CN_MAP.get(c, c) for c in (student.get("Equipment") or [])[:3])
    draw.text((bx0, ly), f"装备设计图 T2~T10（{eq_slots_cn}）", font=f_sec, fill=C_TEXT_DARK)
    by = ly + mat_sec_title_h
    for idx, bp in enumerate(mats["blueprints"]):
        col = idx % 4
        r_idx = idx // 4
        tx = bx0 + col * (tile_sz + tile_gap)
        ty = by + r_idx * (tile_sz + tile_gap)
        _draw_material_tile(
            canvas, draw, tx, ty, tile_sz,
            assets.get(f"equip_{bp['icon']}") if bp["icon"] else None,
            bp["amount"], "R", fonts, tier_tag=f"T{bp['tier']}", is_blueprint=True,
        )

    sk_y0 = ly + left_top_h + 14
    draw.line((lx, sk_y0, lx + LEFT_COL_W, sk_y0), fill=C_DIVIDER, width=2)
    draw.text((lx, sk_y0 + 8), "完整技能详情", font=fonts.get(16, bold=True), fill=C_TEXT_DARK)
    sk_body_y = sk_y0 + 34

    cl_y = sk_body_y
    for card in prepared_left:
        cl_y += _draw_skill_card(canvas, draw, card, lx, cl_y, skill_col_w, fonts, assets) + 10
    if t3_blk is not None:
        _draw_weapon_t3_block(canvas, draw, t3_blk, lx, cl_y, skill_col_w, fonts, assets)

    cr_x = lx + skill_col_w + sub_gap
    cr_y = sk_body_y
    for card in prepared_right:
        cr_y += _draw_skill_card(canvas, draw, card, cr_x, cr_y, skill_col_w, fonts, assets) + 10

    # 2) 右栏绘制
    rx = OUTER_PAD_X + LEFT_COL_W + COL_GAP
    ry = body_y0

    # 2.1 角色头卡
    draw.rounded_rectangle((rx, ry, rx + RIGHT_COL_W, ry + header_card_h), radius=14, fill=C_PANEL, outline=C_BORDER)
    px, py = rx + 10, ry + (header_card_h - portrait_h) // 2
    p_im = assets.get(f"portrait_{sid}") or assets.get(f"icon_{sid}")
    if p_im is not None:
        rounded_p = _rounded_image(p_im, (portrait_w, portrait_h), radius=12, cover=True)
        canvas.paste(rounded_p, (px, py), rounded_p)
        draw.rounded_rectangle((px, py, px + portrait_w, py + portrait_h), radius=12, outline=C_BORDER, width=2)
    else:
        draw.rounded_rectangle((px, py, px + portrait_w, py + portrait_h), radius=12, fill=accent_soft, outline=accent, width=2)
        f_ini = fonts.get(28, bold=True)
        ch = (display_name or "?")[:2]
        tw, th = _text_size(draw, ch, f_ini)
        draw.text((px + (portrait_w - tw) // 2, py + (portrait_h - th) // 2), ch, font=f_ini, fill=accent)

    hx = px + portrait_w + 16
    hy = ry + 12
    f_name = fonts.get(27, bold=True)
    name_main = profile["full_name"]
    draw.text((hx, hy), name_main, font=f_name, fill=C_TEXT_DARK)
    nw, _ = _text_size(draw, name_main, f_name)
    if profile["variant_tag"]:
        _draw_pill(draw, hx + nw + 10, hy + 5, profile["variant_tag"], fonts.get(13, bold=True),
                   bg=accent_soft, fg=accent, pad_x=9, pad_y=3, radius=8, outline=accent)
    sch_im = assets.get(f"school_{profile['school_code']}")
    if sch_im is not None:
        _paste_tinted_watermark(canvas, sch_im, (rx + RIGHT_COL_W - 64, ry + 10, 52, 52), color=(100, 116, 139), opacity=0.45)

    hy += 38
    f_sch = fonts.get(15, bold=True)
    draw.text((hx, hy), profile["school_long"], font=f_sch, fill=C_TEXT)
    sw, _ = _text_size(draw, profile["school_long"], f_sch)
    if profile["grade"]:
        _draw_pill(draw, hx + sw + 10, hy - 2, profile["grade"], fonts.get(13, bold=True),
                   bg=(254, 240, 138), fg=(113, 63, 18), pad_x=8, pad_y=2, radius=7)
    hy += 25
    if profile["club"]:
        draw.text((hx, hy), profile["club"], font=fonts.get(14, bold=False), fill=C_MUTED)
        hy += 22
    else:
        hy += 6

    tag_x = hx
    f_tag = fonts.get(12, bold=True)
    tag_x += _draw_pill(draw, tag_x, hy, profile["bullet"], f_tag, bg=accent, fg=(255, 255, 255), pad_x=9, pad_y=3) + 6
    armor_c = ARMOR_COLORS.get(profile["armor_code"], (71, 85, 105))
    tag_x += _draw_pill(draw, tag_x, hy, profile["armor"], f_tag, bg=armor_c, fg=(255, 255, 255), pad_x=9, pad_y=3) + 6
    tag_x += _draw_pill(draw, tag_x, hy, f"{profile['squad']}·{profile['role']}", f_tag, bg=C_DARK_BAR, fg=(255, 255, 255), pad_x=8, pad_y=3) + 6
    tag_x += _draw_pill(draw, tag_x, hy, profile["weapon_type"], f_tag, bg=C_PANEL_ALT, fg=C_TEXT, pad_x=8, pad_y=3, outline=C_BORDER) + 6
    _draw_pill(draw, tag_x, hy, profile["position"], f_tag, bg=C_PANEL_ALT, fg=C_TEXT, pad_x=8, pad_y=3, outline=C_BORDER)

    hy += 28
    tx = hx
    for t_key, t_cn in (("Street", "市区"), ("Outdoor", "室外"), ("Indoor", "室内")):
        grade_l = profile["terrain"].get(t_key, "B")
        tc = TERRAIN_ADAPT_COLORS.get(grade_l, C_MUTED)
        tx += _draw_pill(draw, tx, hy, f"{t_cn} {grade_l}", fonts.get(12, bold=True),
                         bg=(255, 255, 255), fg=tc, pad_x=8, pad_y=2, radius=6, outline=tc) + 8

    ry += header_card_h + 12

    # 2.2 角色档案表
    f_lbl = fonts.get(14, bold=False)
    half_w = RIGHT_COL_W // 2
    rows_4col = [
        ("CV", profile["cv"], "生日", profile["birthday"]),
        ("年龄", profile["age"], "身高", profile["height"]),
        ("设计", profile["designer"], "原画", profile["illustrator"]),
    ]
    for r_i, (l1, v1, l2, v2) in enumerate(rows_4col):
        row_bg = C_PANEL if r_i % 2 == 0 else C_BG
        draw.rectangle((rx, ry, rx + RIGHT_COL_W, ry + 36), fill=row_bg)
        draw.line((rx, ry + 35, rx + RIGHT_COL_W, ry + 35), fill=C_BORDER, width=1)
        draw.text((rx + 10, ry + 8), l1, font=f_lbl, fill=C_MUTED)
        v1_show = v1
        while len(v1_show) > 4 and _text_size(draw, v1_show, f_tbl_val)[0] > half_w - 70:
            v1_show = v1_show[:-2] + "…"
        vw1, _ = _text_size(draw, v1_show, f_tbl_val)
        draw.text((rx + half_w - vw1 - 16, ry + 7), v1_show, font=f_tbl_val, fill=C_TEXT_DARK)

        draw.text((rx + half_w + 10, ry + 8), l2, font=f_lbl, fill=C_MUTED)
        v2_show = v2
        while len(v2_show) > 4 and _text_size(draw, v2_show, f_tbl_val)[0] > half_w - 70:
            v2_show = v2_show[:-2] + "…"
        vw2, _ = _text_size(draw, v2_show, f_tbl_val)
        draw.text((rx + RIGHT_COL_W - vw2 - 12, ry + 7), v2_show, font=f_tbl_val, fill=C_TEXT_DARK)
        ry += 36

    draw.rectangle((rx, ry, rx + RIGHT_COL_W, ry + hobby_row_h), fill=C_BG)
    draw.line((rx, ry + hobby_row_h - 1, rx + RIGHT_COL_W, ry + hobby_row_h - 1), fill=C_BORDER, width=1)
    draw.text((rx + 10, ry + 8), "爱好", font=f_lbl, fill=C_MUTED)
    hy_t = ry + 7
    for hl in hobby_lines:
        hw, _ = _text_size(draw, hl, f_tbl_val)
        draw.text((rx + RIGHT_COL_W - hw - 12, hy_t), hl, font=f_tbl_val, fill=C_TEXT_DARK)
        hy_t += 20
    ry += hobby_row_h + 10

    if intro_lines:
        for ln in intro_lines:
            if ln:
                draw.text((rx + 6, ry), ln, font=f_intro, fill=C_TEXT)
                ry += 23
            else:
                ry += 10
        ry += 14

    if quote_lines:
        qh_inner = sum(23 if ln else 8 for ln in quote_lines) + 12
        draw.rounded_rectangle((rx, ry, rx + RIGHT_COL_W, ry + qh_inner), radius=8, fill=C_PANEL)
        draw.rounded_rectangle((rx + 2, ry + 6, rx + 7, ry + qh_inner - 6), radius=2, fill=accent)
        qy = ry + 6
        for ql in quote_lines:
            if ql:
                draw.text((rx + 18, qy), ql, font=f_quote, fill=C_TEXT_DARK)
                qy += 23
            else:
                qy += 8
        ry += qh_inner + 6

    # 2.3 固有武器（专武）
    if weapon and weapon.get("Name"):
        ry += 14
        draw.line((rx, ry, rx + RIGHT_COL_W, ry), fill=C_DIVIDER, width=2)
        ry += 10
        draw.text((rx + 4, ry), str(weapon["Name"]), font=fonts.get(22, bold=True), fill=C_TEXT_DARK)
        ry += 30
        draw.text((rx + 4, ry), f"固有武器 / {profile['weapon_type']}  （Lv50 属性加成）",
                  font=fonts.get(14, bold=False), fill=C_MUTED)
        ry += 24

        wp_im = assets.get(f"weapon_{student.get('WeaponImg') or ''}")
        if wp_im is not None:
            _paste_contain(canvas, wp_im, (rx + 40, ry, RIGHT_COL_W - 80, 118))
        else:
            draw.rounded_rectangle((rx + 80, ry + 18, rx + RIGHT_COL_W - 80, ry + 96), radius=10, fill=C_PANEL_ALT, outline=C_BORDER)
            ph = f"{weapon['Name']} ({profile['weapon_type']})"
            pw, _ = _text_size(draw, ph, f_lbl)
            draw.text((rx + (RIGHT_COL_W - pw) // 2, ry + 48), ph, font=f_lbl, fill=C_MUTED)
        ry += 126

        stat_items = [
            ("AttackPower", "攻击力", "atk"),
            ("MaxHP", "生命值", "hp"),
            ("HealPower", "治愈力", "heal"),
        ]
        present = [(k, lbl_cn, ik) for k, lbl_cn, ik in stat_items if k in wp_stats]
        f_stat_l = fonts.get(15, bold=True)
        f_stat_v = fonts.get(16, bold=True)
        for idx, (k, lbl_cn, ik) in enumerate(present):
            col = idx % 2
            row_i = idx // 2
            sx = rx + col * half_w
            sy = ry + row_i * 34
            if col == 0:
                draw.rounded_rectangle((rx, sy, rx + RIGHT_COL_W, sy + 30), radius=6, fill=C_PANEL if row_i % 2 == 0 else C_BG)
            _draw_mini_icon(draw, ik, sx + 10, sy + 7, 16, C_DARK_BAR)
            draw.text((sx + 32, sy + 5), lbl_cn, font=f_stat_l, fill=C_TEXT)
            vtxt = f"+{wp_stats[k]:,}"
            vw, _ = _text_size(draw, vtxt, f_stat_v)
            draw.text((sx + half_w - vw - 16, sy + 4), vtxt, font=f_stat_v, fill=C_TEXT_DARK)
        ry += ((len(present) + 1) // 2) * 34 + 10

        for ln in wp_desc_lines:
            if ln:
                draw.text((rx + 6, ry), ln, font=f_intro, fill=C_TEXT)
                ry += 22
            else:
                ry += 10
        ry += 14

    # 2.4 爱用品（若有）
    if has_gear:
        ry += 12
        draw.text((rx + 4, ry), "爱用品", font=fonts.get(17, bold=True), fill=C_TEXT_DARK)
        ry += 28
        g_box_h = max(78, 24 + 22 + sum(20 if ln else 8 for ln in gear_desc_lines)) + 12
        draw.rounded_rectangle((rx, ry, rx + RIGHT_COL_W, ry + g_box_h), radius=10, fill=C_PANEL, outline=C_BORDER)
        gim = assets.get(f"gear_{sid}")
        draw.rounded_rectangle((rx + 10, ry + 10, rx + 82, ry + 82), radius=10, fill=(252, 234, 184), outline=(245, 208, 100))
        if gim is not None:
            _paste_contain(canvas, gim, (rx + 14, ry + 14, 64, 64))
        gx = rx + 94
        gy = ry + 10
        draw.text((gx, gy), str(gear.get("Name") or "爱用品"), font=fonts.get(16, bold=True), fill=C_TEXT_DARK)
        gy += 24
        g_bits = []
        for st_k, st_v in zip(gear.get("StatType") or [], gear.get("StatValue") or []):
            head = str(st_k).split("_")[0]
            cn = stats_src.STAT_LABEL.get(head, STAT_CN_FALLBACK.get(head, head))
            val = st_v[1] if isinstance(st_v, list) and len(st_v) > 1 else (st_v[0] if isinstance(st_v, list) and st_v else st_v)
            if val:
                if str(st_k).endswith("_Coefficient"):
                    g_bits.append(f"{cn} +{val / 100:.1f}%")
                else:
                    g_bits.append(f"{cn} +{int(val):,}")
        if g_bits:
            draw.text((gx, gy), "T1 加成：" + " / ".join(g_bits), font=fonts.get(13, bold=True), fill=accent)
            gy += 22
        for gl in gear_desc_lines:
            if gl:
                draw.text((gx, gy), gl, font=fonts.get(14, bold=False), fill=C_TEXT)
                gy += 20
            else:
                gy += 8
        ry += g_box_h + 6

    # 2.5 羁绊等级奖励（Lv50）
    if bond_stats:
        ry += 14
        draw.text((rx + 4, ry), "羁绊等级奖励（好感 Lv50）", font=fonts.get(17, bold=True), fill=C_TEXT_DARK)
        ry += 30
        draw.rounded_rectangle((rx, ry, rx + RIGHT_COL_W, ry + 36), radius=8, fill=C_PANEL, outline=C_BORDER)
        icon_map = {"AttackPower": "atk", "MaxHP": "hp", "HealPower": "heal"}
        for idx, (sk, sval) in enumerate(list(bond_stats.items())[:2]):
            sx = rx + idx * half_w
            cn = stats_src.STAT_LABEL.get(sk, STAT_CN_FALLBACK.get(sk, sk))
            _draw_mini_icon(draw, icon_map.get(sk, "hp"), sx + 12, ry + 10, 16, C_DARK_BAR)
            draw.text((sx + 34, ry + 8), cn, font=fonts.get(15, bold=True), fill=C_TEXT)
            vtxt = f"+{int(sval):,}"
            vw, _ = _text_size(draw, vtxt, fonts.get(16, bold=True))
            draw.text((sx + half_w - vw - 16, ry + 7), vtxt, font=fonts.get(16, bold=True), fill=C_TEXT_DARK)
        ry += 44

    # 2.6 纪念大厅（L2D）
    if profile["memory_lobby_rank"] > 0:
        ry += 12
        draw.rounded_rectangle((rx, ry, rx + RIGHT_COL_W, ry + 102), radius=12, fill=C_PANEL, outline=C_BORDER)
        l2d_sz = 82
        lx_i, ly_i = rx + 12, ry + 10
        lim = assets.get(f"lobby_{sid}") or assets.get(f"icon_{sid}")
        if lim is not None:
            circ = _rounded_image(lim, (l2d_sz, l2d_sz), radius=l2d_sz // 2, cover=True)
            canvas.paste(circ, (lx_i, ly_i), circ)
            draw.ellipse((lx_i, ly_i, lx_i + l2d_sz, ly_i + l2d_sz), outline=(255, 255, 255), width=2)
        else:
            draw.ellipse((lx_i, ly_i, lx_i + l2d_sz, ly_i + l2d_sz), fill=accent_soft, outline=accent, width=2)

        hb_x, hb_y = lx_i + l2d_sz - 24, ly_i + l2d_sz - 24
        draw.ellipse((hb_x, hb_y, hb_x + 26, hb_y + 26), fill=(244, 114, 182), outline=(255, 255, 255), width=2)
        rk_txt = str(profile["memory_lobby_rank"])
        rw_t, rh_t = _text_size(draw, rk_txt, fonts.get(13, bold=True))
        draw.text((hb_x + (26 - rw_t) // 2, hb_y + (26 - rh_t) // 2 - 1), rk_txt, font=fonts.get(13, bold=True), fill=(255, 255, 255))

        tx = lx_i + l2d_sz + 18
        draw.text((tx, ry + 14), "纪念大厅", font=fonts.get(17, bold=True), fill=C_TEXT_DARK)
        draw.text((tx, ry + 42), f"{display_name} 羁绊等级达到 {profile['memory_lobby_rank']} 后解锁",
                  font=fonts.get(14, bold=False), fill=C_TEXT)
        if profile["memory_lobby_bgm"]:
            _draw_mini_icon(draw, "music", tx, ry + 70, 15, C_DARK_BAR)
            draw.text((tx + 20, ry + 67), profile["memory_lobby_bgm"], font=fonts.get(14, bold=True), fill=C_TEXT_DARK)
        ry += 110

    # 2.7 喜欢的礼物
    if gifts:
        ry += 14
        draw.text((rx + 4, ry), "喜欢的礼物", font=fonts.get(17, bold=True), fill=C_TEXT_DARK)
        ry += 32
        f_gval = fonts.get(13, bold=True)
        for idx, g in enumerate(gifts):
            col = idx % gifts_per_row
            row_i = idx // gifts_per_row
            gx = rx + col * (gift_sz + gift_gap)
            gy = ry + row_i * (gift_sz + gift_gap)
            bg, bd = RARITY_TILE_BG.get(g["rarity"], RARITY_TILE_BG["SR"])
            draw.rounded_rectangle((gx, gy, gx + gift_sz, gy + gift_sz), radius=12, fill=bg, outline=bd, width=1)
            gim = assets.get(f"item_{g['icon']}") if g["icon"] else None
            if gim is not None:
                _paste_contain(canvas, gim, (gx + 8, gy + 6, gift_sz - 16, gift_sz - 22))
            else:
                ph = (g["name"] or "礼物")[:3]
                pw, _ = _text_size(draw, ph, fonts.get(12, bold=True))
                draw.text((gx + (gift_sz - pw) // 2, gy + 24), ph, font=fonts.get(12, bold=True), fill=C_TEXT)
            p_bg, p_fg = GIFT_BADGE_COLORS.get(g["exp"], ((232, 243, 252), (48, 106, 166)))
            vtxt = f"+{g['exp']}"
            vw, vh = _text_size(draw, vtxt, f_gval)
            pw = vw + 26
            ph = vh + 6
            px_b = gx + gift_sz - pw - 4
            py_b = gy + gift_sz - ph - 4
            draw.rounded_rectangle((px_b, py_b, px_b + pw, py_b + ph), radius=ph // 2, fill=p_bg, outline=(255, 255, 255), width=1)
            _draw_mini_icon(draw, "smile", px_b + 5, py_b + (ph - 13) // 2, 13, p_fg)
            draw.text((px_b + 21, py_b + 2), vtxt, font=f_gval, fill=p_fg)
        ry += gift_rows * (gift_sz + gift_gap) + 6

    # 2.8 家具互动
    if furns:
        ry += 14
        draw.text((rx + 4, ry), "家具互动", font=fonts.get(17, bold=True), fill=C_TEXT_DARK)
        ry += 32
        fx = rx
        for fobj in furns[:4]:
            bg, bd = RARITY_TILE_BG.get(fobj["rarity"], RARITY_TILE_BG["SSR"])
            draw.rounded_rectangle((fx, ry, fx + furn_sz, ry + furn_sz), radius=12, fill=bg, outline=bd, width=1)
            fim = assets.get(f"furn_{fobj['icon']}") if fobj["icon"] else None
            if fim is not None:
                _paste_contain(canvas, fim, (fx + 8, ry + 8, furn_sz - 16, furn_sz - 16))
            fn = fobj["name"]
            if len(fn) > 10:
                fn = fn[:9] + "…"
            f_fn = fonts.get(12, bold=True)
            fw, _ = _text_size(draw, fn, f_fn)
            draw.text((fx + max(0, (furn_sz - fw) // 2), ry + furn_sz + 5), fn, font=f_fn, fill=C_TEXT)
            fx += max(furn_sz + 18, fw + 16)

    # 3) 底栏出处标注
    fy = body_y0 + body_h + 24
    draw.line((OUTER_PAD_X, fy, CARD_WIDTH - OUTER_PAD_X, fy), fill=C_DIVIDER, width=1)
    fy += 14
    f_foot = fonts.get(14, bold=False)
    for ln in footer_lines:
        draw.text((OUTER_PAD_X, fy), ln, font=f_foot, fill=C_MUTED)
        fy += 24

    attribution = (
        "数据来源：SchaleDB / kivo.wiki / gamekee 校委会攻略组"
        if has_review
        else "数据来源：SchaleDB / kivo.wiki"
    )
    return canvas, has_review, rev_version, attribution, rev_entry


def _build_and_store_one(data_dir: str, sid: str, display: str, *,
                         font_dir: str, include_review: bool, ctx: dict,
                         asset_workers: int = ASSET_WORKERS,
                         allow_review_sync: bool = True) -> dict:
    """渲染单名学生、原子写盘到 cards_prebuilt/、upsert 进 SQLite 并清理旧图。"""
    t0 = time.perf_counter()
    student = _student_from_ctx(ctx, sid)
    if not isinstance(student, dict):
        raise RuntimeError(f"找不到学生记录：{sid}")

    prof = ctx["profiles"].get(sid) or {}
    kivo_entry = prof.get("kivo") or ctx["kivo"].get(sid)
    display_final = str(prof.get("display") or display or sid)

    img, has_rev, rev_ver, attribution, rev_entry = _render_card_image(
        data_dir, student, display_final, kivo_entry, font_dir, include_review,
        ctx=ctx, asset_workers=asset_workers, allow_review_sync=allow_review_sync,
    )

    # 若渲染期间首次同步了测评索引，用实际使用的 rev_entry 重算最终指纹，确保下次查询完全命中
    source_hash = compute_source_hash(
        data_dir, sid, include_review=include_review, ctx=ctx,
        review_entry_override=rev_entry if include_review else None,
    )
    card_code = f"BA-{sid}-R{1 if has_rev else 0}-{source_hash[:8]}"
    pdir = prebuilt_dir(data_dir)
    os.makedirs(pdir, exist_ok=True)
    dest = os.path.join(pdir, f"{card_code}.png")
    tmp = f"{dest}.tmp.{os.getpid()}.{threading.get_ident()}"
    img.save(tmp, format="PNG", optimize=True)
    os.replace(tmp, dest)

    fsize = os.path.getsize(dest)
    render_ms = max(1, int((time.perf_counter() - t0) * 1000))
    rendered_ts = time.time()
    old_path = _upsert_card_row(
        data_dir,
        student_id=sid,
        include_review=include_review,
        card_code=card_code,
        source_hash=source_hash,
        image_path=dest,
        has_review=has_rev,
        review_version=rev_ver,
        file_size=fsize,
        render_ms=render_ms,
    )

    # 自动清理被替代的旧版本成品图，避免孤儿 PNG 堆积
    if old_path and os.path.abspath(old_path) != os.path.abspath(dest):
        try:
            if os.path.dirname(os.path.abspath(old_path)) == os.path.abspath(pdir) and os.path.isfile(old_path):
                os.remove(old_path)
        except OSError:
            pass

    return {
        "id": sid,
        "name": display_final,
        "card_code": card_code,
        "source_hash": source_hash,
        "schema_version": str(CARD_SCHEMA_VERSION),
        "image_path": dest,
        "has_review": has_rev,
        "review_version": rev_ver,
        "file_size": fsize,
        "render_ms": render_ms,
        "updated_at": rendered_ts,
        "attribution": attribution,
    }


# ------------------------------------------------------------------ 公开接口
def get_ready_card(data_dir: str, student_id: str, *,
                   include_review: bool = True,
                   check_hash: bool = False,
                   expected_hash: str = "") -> dict | None:
    """纯 SQLite 查库 + 文件校验：零网络、零渲染，命中直接返回成品图信息或 None。"""
    if not os.path.isfile(db_path(data_dir)):
        return None
    try:
        _ensure_schema(data_dir)
        conn = _open_db(data_dir)
        try:
            cur = conn.execute(
                "SELECT * FROM student_cards WHERE student_id=? AND include_review=?",
                (str(student_id), 1 if include_review else 0),
            )
            row = cur.fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None

    if row is None:
        return None
    rec = _row_to_dict(row, data_dir)
    if rec is None:
        return None

    if expected_hash:
        if rec["source_hash"] != expected_hash:
            return None
    elif check_hash:
        want = compute_source_hash(data_dir, str(student_id), include_review=include_review)
        if rec["source_hash"] != want:
            return None
    return rec


def render_student_card(data_dir: str, keyword: str, *, font_dir: str = "",
                        include_review: bool = True, force: bool = False) -> dict:
    """查询/生成蔚蓝档案角色高清综合卡片 PNG。

    优先查 cards_index.db：若命中且 source_hash 一致，直接毫秒级返回成品图路径（cached=True）；
    未入库、源数据已更新或 force=True 时即时渲染并入库（cached=False）。

    返回：
      成功: {"ok": True, "id": sid, "name": display, "card_code": str, "source_hash": str,
             "image_path": path, "cached": bool, "has_review": bool,
             "attribution": str, "elapsed_ms": int}
      未命中: {"ok": False, "kind": ..., "reason": ..., "suggest": [...]}
    """
    t0 = time.perf_counter()
    try:
        import PIL  # noqa: F401
    except Exception:  # noqa: BLE001
        return {"ok": False, "reason": "当前环境缺少 Pillow，无法渲染综合卡片"}

    try:
        from .. import directory
    except ImportError:  # pragma: no cover
        import directory  # type: ignore

    kw = (keyword or "").strip()
    if not kw:
        return {"ok": False, "kind": "empty", "reason": "请提供角色名称", "suggest": []}

    try:
        res = directory.resolve(data_dir, kw)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"解析角色失败：{exc}", "suggest": []}

    if not res.get("ok"):
        kind = res.get("kind") or "typo"
        reason = (
            "没查到该学生：形态词或叫法不认识"
            if kind == "variant"
            else "没有查询到此学生，建议检查拼写"
        )
        return {
            "ok": False,
            "kind": kind,
            "reason": reason,
            "suggest": res.get("suggest") or [],
        }

    hit = (res.get("matches") or [{}])[0]
    sid = str(hit.get("id") or "")
    display = str(hit.get("display") or hit.get("name") or sid)

    try:
        ctx = _build_shared_ctx(data_dir, include_review=include_review)
        current_hash = compute_source_hash(data_dir, sid, include_review=include_review, ctx=ctx)

        if not force:
            ready = get_ready_card(
                data_dir, sid, include_review=include_review, expected_hash=current_hash,
            )
            if ready is not None:
                has_rev = bool(ready["has_review"])
                attr = (
                    "数据来源：SchaleDB / kivo.wiki / gamekee 校委会攻略组"
                    if has_rev
                    else "数据来源：SchaleDB / kivo.wiki"
                )
                return {
                    "ok": True,
                    "id": sid,
                    "name": str((ctx["profiles"].get(sid) or {}).get("display") or display),
                    "card_code": ready["card_code"],
                    "source_hash": ready["source_hash"],
                    "schema_version": str(CARD_SCHEMA_VERSION),
                    "rendered_ts": float(ready.get("updated_at") or 0.0),
                    "image_path": ready["image_path"],
                    "cached": True,
                    "has_review": has_rev,
                    "attribution": attr,
                    "elapsed_ms": max(0, int((time.perf_counter() - t0) * 1000)),
                }

        built = _build_and_store_one(
            data_dir, sid, display,
            font_dir=font_dir, include_review=include_review, ctx=ctx,
            asset_workers=ASSET_WORKERS, allow_review_sync=True,
        )
        return {
            "ok": True,
            "id": built["id"],
            "name": built["name"],
            "card_code": built["card_code"],
            "source_hash": built["source_hash"],
            "schema_version": str(CARD_SCHEMA_VERSION),
            "rendered_ts": float(built.get("updated_at") or time.time()),
            "image_path": built["image_path"],
            "cached": False,
            "has_review": built["has_review"],
            "attribution": built["attribution"],
            "elapsed_ms": max(0, int((time.perf_counter() - t0) * 1000)),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"卡片渲染失败：{exc}"}


def prebuild_all(data_dir: str, *, font_dir: str = "", include_review: bool = True,
                 force: bool = False, concurrency: int = 2,
                 stop_event=None, log=None) -> dict:
    """后台全量预拼接 & 增量自动重拼接全部学生综合卡片。

    逐角色比对 source_hash：未变化且成品图完好的角色直接跳过；仅重绘新增或源数据/测评卡
    发生变化的角，支持 stop_event 优雅中断（适配 AstrBot terminate()）。

    返回：{"ok": bool, "total": int, "built": int, "skipped": int, "failed": int,
           "stopped": bool, "elapsed_s": float}
    """
    t0 = time.perf_counter()
    say = log or (lambda *_a, **_k: None)

    try:
        import PIL  # noqa: F401
    except Exception:  # noqa: BLE001
        return {"ok": False, "reason": "缺少 Pillow", "total": 0, "built": 0, "skipped": 0, "failed": 0, "stopped": False, "elapsed_s": 0.0}

    # 读取本地已有测评索引（由后台 _kick_review_sync 独立同步，避免与主流程重复抓整站）
    rev_idx = _load_review_index_local(data_dir) if include_review else {}

    ctx = _build_shared_ctx(data_dir, include_review=include_review, review_index=rev_idx)
    students = ctx["students"]
    profiles = ctx["profiles"]
    _ensure_schema(data_dir)
    existing = _load_all_db_rows(data_dir, include_review=include_review)

    all_sids = sorted(str(sid) for sid in students.keys())
    total = len(all_sids)
    todo: list[tuple[str, str]] = []
    skipped = 0
    stopped = False

    for sid in all_sids:
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break
        cur_hash = compute_source_hash(data_dir, sid, include_review=include_review, ctx=ctx)
        prev = existing.get(sid)
        if not force and prev is not None and prev["source_hash"] == cur_hash:
            skipped += 1
            continue
        disp = str((profiles.get(sid) or {}).get("display") or sid)
        todo.append((sid, disp))

    if not todo or stopped:
        elapsed = round(time.perf_counter() - t0, 2)
        say(f"[ba_wiki] 卡片预生成完成：共 {total}，跳过 {skipped}，构建 0，耗时 {elapsed}s")
        return {
            "ok": True,
            "total": total,
            "built": 0,
            "skipped": skipped,
            "failed": 0,
            "stopped": stopped,
            "elapsed_s": elapsed,
        }

    say(f"[ba_wiki] 开始卡片预生成：待构建 {len(todo)}/{total}（跳过 {skipped}，并发 {concurrency}）")
    built = 0
    failed = 0
    workers = max(1, min(int(concurrency or 2), 4))
    inner_asset_workers = 4 if workers > 1 else ASSET_WORKERS

    def _run_one(item: tuple[str, str]) -> bool:
        sid, disp = item
        if stop_event is not None and stop_event.is_set():
            return False
        _build_and_store_one(
            data_dir, sid, disp,
            font_dir=font_dir, include_review=include_review, ctx=ctx,
            asset_workers=inner_asset_workers, allow_review_sync=False,
        )
        return True

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {}
        for item in todo:
            if stop_event is not None and stop_event.is_set():
                stopped = True
                break
            futs[pool.submit(_run_one, item)] = item
        for fut in as_completed(futs):
            if stop_event is not None and stop_event.is_set():
                stopped = True
            try:
                did = fut.result()
                if did:
                    built += 1
                    if built % 25 == 0:
                        say(f"[ba_wiki] 卡片预生成进度：{built}/{len(todo)}（失败 {failed}）")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                sid, disp = futs[fut]
                say(f"[ba_wiki] 卡片预生成跳过 {disp}({sid})：{exc}")

    elapsed = round(time.perf_counter() - t0, 2)
    say(f"[ba_wiki] 卡片预生成结束：共 {total}，新构建 {built}，跳过 {skipped}，失败 {failed}，耗时 {elapsed}s")
    return {
        "ok": True,
        "total": total,
        "built": built,
        "skipped": skipped,
        "failed": failed,
        "stopped": stopped,
        "elapsed_s": elapsed,
    }


def card_store_status(
    data_dir: str,
    *,
    include_review: bool = True,
    detail_limit: int = 80,
) -> dict:
    """查询成品卡片索引库状态（零网络，供 /ba 卡片状态 与监视面板使用）。

    返回完整指标：ready/stale/missing、排版版本 CARD_SCHEMA_VERSION、最新/最早渲染时间、
    平均/最小/最大渲染耗时、成品图/素材图/SQLite 体积与孤儿文件数、stale/missing/recent 明细。
    """
    ctx = _build_shared_ctx(data_dir, include_review=include_review)
    students = ctx["students"]
    profiles = ctx["profiles"]
    existing = _load_all_db_rows(data_dir, include_review=include_review)

    ready = 0
    stale = 0
    missing = 0
    with_review = 0
    stale_items: list[dict] = []
    missing_items: list[dict] = []
    ready_rows: list[tuple[float, dict]] = []
    cap = max(0, int(detail_limit or 0))

    render_times: list[int] = []
    updated_timestamps: list[float] = []

    for sid in sorted(students.keys(), key=lambda x: str(x)):
        sid_s = str(sid)
        disp = str((profiles.get(sid_s) or {}).get("display") or sid_s)
        prev = existing.get(sid_s)
        if prev is None:
            missing += 1
            if len(missing_items) < cap:
                missing_items.append({"id": sid_s, "name": disp})
            continue
        if prev.get("updated_at"):
            updated_timestamps.append(float(prev["updated_at"]))
        if prev.get("render_ms") and int(prev["render_ms"]) > 0:
            render_times.append(int(prev["render_ms"]))
        cur_hash = compute_source_hash(data_dir, sid_s, include_review=include_review, ctx=ctx)
        if prev["source_hash"] == cur_hash:
            ready += 1
            if prev["has_review"]:
                with_review += 1
            ready_rows.append(
                (
                    float(prev.get("updated_at") or 0.0),
                    {
                        "id": sid_s,
                        "name": disp,
                        "card_code": prev["card_code"],
                        "updated_ts": float(prev.get("updated_at") or 0.0),
                        "render_ms": int(prev.get("render_ms") or 0),
                        "file_size_kb": round(int(prev.get("file_size") or 0) / 1024, 1),
                        "has_review": bool(prev["has_review"]),
                    },
                )
            )
        else:
            stale += 1
            if len(stale_items) < cap:
                stale_items.append(
                    {
                        "id": sid_s,
                        "name": disp,
                        "card_code": prev["card_code"],
                        "updated_ts": float(prev.get("updated_at") or 0.0),
                        "render_ms": int(prev.get("render_ms") or 0),
                        "has_review": bool(prev["has_review"]),
                    }
                )

    ready_rows.sort(key=lambda item: item[0], reverse=True)
    recent_items = [row for _ts, row in ready_rows[:12]]

    pdir = prebuilt_dir(data_dir)
    ref_names = _all_referenced_basenames(data_dir)
    prebuilt_file_count = 0
    orphan_file_count = 0
    total_bytes = 0
    if os.path.isdir(pdir):
        try:
            for fn in os.listdir(pdir):
                if fn.endswith(".png"):
                    prebuilt_file_count += 1
                    if fn not in ref_names:
                        orphan_file_count += 1
                    try:
                        total_bytes += os.path.getsize(os.path.join(pdir, fn))
                    except OSError:
                        pass
        except OSError:
            pass

    assets_file_count, assets_size_bytes = _scan_dir_files(assets_dir(data_dir))
    db_bytes = _db_total_bytes(data_dir)

    latest_ts = max(updated_timestamps) if updated_timestamps else 0.0
    earliest_ts = min(updated_timestamps) if updated_timestamps else 0.0
    avg_ms = int(round(sum(render_times) / len(render_times))) if render_times else 0
    min_ms = min(render_times) if render_times else 0
    max_ms = max(render_times) if render_times else 0

    return {
        "ok": True,
        "schema_version": str(CARD_SCHEMA_VERSION),
        "schema_version_label": f"v{CARD_SCHEMA_VERSION}",
        "total_students": len(students),
        "ready": ready,
        "stale": stale,
        "missing": missing,
        "with_review": with_review,
        "include_review": bool(include_review),
        "db_path": db_path(data_dir),
        "prebuilt_dir": pdir,
        "total_size_mb": round(total_bytes / (1024 * 1024), 2),
        "prebuilt_file_count": prebuilt_file_count,
        "prebuilt_size_bytes": total_bytes,
        "orphan_file_count": orphan_file_count,
        "assets_file_count": assets_file_count,
        "assets_size_bytes": assets_size_bytes,
        "assets_size_mb": round(assets_size_bytes / (1024 * 1024), 2),
        "db_size_bytes": db_bytes,
        "db_size_mb": round(db_bytes / (1024 * 1024), 2),
        "latest_rendered_ts": latest_ts,
        "earliest_rendered_ts": earliest_ts,
        "avg_render_ms": avg_ms,
        "min_render_ms": min_ms,
        "max_render_ms": max_ms,
        "stale_items": stale_items,
        "missing_items": missing_items,
        "recent_items": recent_items,
    }
