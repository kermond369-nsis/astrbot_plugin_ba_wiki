"""kivo.wiki 数据源：三套并列中文名 + 官方绰号，按 DevName 与 SchaleDB 关联。

要解决的问题（见 GOALS.md）：
  - SchaleDB 的 zh 是「通用中文」（阿露），不是国服译名（爱露），也没有官方绰号
  - kivo 同时给 given_name / given_name_cn / given_name_zh_tw / nick_name 四套
  - 未上线角色的 SchaleDB 中文名不可靠（椎名纺在 SchaleDB 里是「䌷」）

关联主键是游戏角色代号（DevName），**不是名字**（两次踩坑都是名字）。
  kivo 详情里的 character_datas[].dev_name 就是 "CH0252"，avatar 路径里也有
  Student_Portrait_CH0252_... → 与 SchaleDB 的 DevName 同源。

缓存：全量 510 条详情一次拉完写 kivo_students.json（24h 内不再请求）。

对外接口：
    records(data_dir=None)    -> list[detail]（已裁剪，只留名字/立绘/角色代号相关字段）
    by_devname(data_dir=None) -> {"CH0252": {zh, cn, tw, jp, kr, en, nick, ...}}
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

BASE = "https://api.kivo.wiki/api/v1/data/students"
CACHE_FILE = "kivo_students.json"
CACHE_TTL = int(os.environ.get("BA_WIKI_KIVO_TTL", str(24 * 3600)))  # 秒
PAGE_SIZE = 100
PAGE_SLEEP = 0.12        # 分页之间的礼貌间隔
DETAIL_WORKERS = 4       # 详情并发数（温和并发，缩短全量同步耗时）
DETAIL_INTERVAL = 0.05   # 详情发车最小间隔（秒），礼貌限流
MAX_RETRIES = 2          # 临时网络/限流错误重试次数
RETRY_BACKOFF = 0.6      # 重试退避基数（秒）
TIMEOUT = 40

UA = {"User-Agent": "Mozilla/5.0 (compatible; astrbot-ba-wiki/0.9)"}
DEVNAME_RE = re.compile(r"Student_Portrait_([A-Za-z0-9]+)", re.I)

_DEFAULT_DIR: list[str | None] = [None]
_MEM_CACHE: dict[tuple[str, str], tuple[int, int, object]] = {}
_MEM_LOCK = threading.Lock()


def _file_sig(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def clear_cache() -> int:
    """清空进程内缓存（测试或强制重载用），返回清理条目数。"""
    with _MEM_LOCK:
        n = len(_MEM_CACHE)
        _MEM_CACHE.clear()
        return n


def cache_stats() -> dict:
    """返回 kivo 进程内缓存统计（只读）。"""
    with _MEM_LOCK:
        entries = len(_MEM_CACHE)
    return {"entries": entries}


def telemetry(data_dir: str | None = None) -> dict:
    """只读采集 kivo.wiki 缓存规模、覆盖度与 24h 刷新倒计时（零网络）。"""
    dir_path = _resolve(data_dir)
    path = os.path.join(dir_path, CACHE_FILE)
    sig = _file_sig(path)
    exists = sig is not None
    size_bytes = int(sig[1]) if sig is not None else 0
    mtime_ts = float(sig[0] / 1e9) if sig is not None else 0.0
    now = time.time()

    record_count = 0
    schale_id_covered = 0
    fetched_ts = 0.0
    if exists:
        cache = _load_cache(dir_path)
        recs = cache.get("records") if isinstance(cache, dict) else None
        if isinstance(recs, list):
            record_count = len(recs)
            covered: set[str] = set()
            for rec in recs:
                if not isinstance(rec, dict):
                    continue
                for ch in rec.get("character_datas") or []:
                    if isinstance(ch, dict) and ch.get("character_id"):
                        covered.add(str(ch["character_id"]))
            schale_id_covered = len(covered)
        try:
            fetched_ts = float((cache.get("fetched_at") if isinstance(cache, dict) else 0.0) or mtime_ts)
        except (TypeError, ValueError):
            fetched_ts = mtime_ts

    next_refresh_ts = (fetched_ts + CACHE_TTL) if fetched_ts > 0 else 0.0
    expires_in_s = max(0, int(next_refresh_ts - now)) if next_refresh_ts > 0 else 0
    expired = bool(next_refresh_ts > 0 and now >= next_refresh_ts)

    return {
        "exists": exists,
        "ready": record_count > 0,
        "record_count": record_count,
        "schale_id_covered": schale_id_covered,
        "fetched_ts": fetched_ts,
        "ttl_s": int(CACHE_TTL),
        "next_refresh_ts": next_refresh_ts,
        "expires_in_s": expires_in_s,
        "expired": expired,
        "file_size_bytes": size_bytes,
        "file_size_kb": round(size_bytes / 1024, 1),
        "file_size_mb": round(size_bytes / (1024 * 1024), 2),
        "mem_cache_entries": cache_stats()["entries"],
    }


# ------------------------------------------------------------------ 目录
def configure(data_dir: str | None) -> None:
    _DEFAULT_DIR[0] = str(data_dir) if data_dir else None


def _resolve(dir_path: str | None = None) -> str:
    d = dir_path if dir_path is not None else _DEFAULT_DIR[0]
    if not d:
        raise RuntimeError("kivo 数据目录未配置：先调用 kivo.configure(data_dir)")
    return str(d)


# ------------------------------------------------------------------ 抓取
def _get(url: str, retries: int = MAX_RETRIES) -> dict:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=UA)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in (429, 500, 502, 503, 504) or attempt >= retries:
                raise
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt >= retries:
                raise
        time.sleep(RETRY_BACKOFF * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def dev_of(rec: dict) -> str:
    """从 kivo 记录里取 DevName：优先 character_datas，其次 avatar 路径。"""
    for ch in rec.get("character_datas") or []:
        dev = str(ch.get("dev_name") or "").strip()
        if dev:
            return dev.upper()
    for url in [rec.get("avatar")] + [s.get("avatar") for s in rec.get("skin_list") or []]:
        m = DEVNAME_RE.search(str(url or ""))
        if m:
            return m.group(1).upper()
    return ""


def _trim(rec: dict) -> dict:
    """只留需要的字段：缓存文件更小，也不怕上游加字段。"""
    chars = [{"character_id": ch.get("character_id"), "dev_name": ch.get("dev_name")}
             for ch in rec.get("character_datas") or []]
    skins = [{"id": s.get("id"), "skin": s.get("skin"), "skin_cn": s.get("skin_cn")}
             for s in rec.get("skin_list") or []]
    return {
        "id": rec.get("id"),
        "family_name": rec.get("family_name"),
        "family_name_cn": rec.get("family_name_cn"),
        "family_name_zh_tw": rec.get("family_name_zh_tw"),
        "family_name_jp": rec.get("family_name_jp"),
        "family_name_kr": rec.get("family_name_kr"),
        "family_name_en": rec.get("family_name_en"),
        "given_name": rec.get("given_name"),
        "given_name_cn": rec.get("given_name_cn"),
        "given_name_zh_tw": rec.get("given_name_zh_tw"),
        "given_name_jp": rec.get("given_name_jp"),
        "given_name_kr": rec.get("given_name_kr"),
        "given_name_en": rec.get("given_name_en"),
        "nick_name": rec.get("nick_name") or "",
        "skin": rec.get("skin") or "",
        "skin_cn": rec.get("skin_cn") or "",
        "skin_jp": rec.get("skin_jp") or "",
        "skin_zh_tw": rec.get("skin_zh_tw") or "",
        "avatar": rec.get("avatar"),
        "character_datas": chars,
        "skin_list": skins,
        "birthday": rec.get("birthday") or "",
        "height": rec.get("height"),
        "age": rec.get("age"),
        "grade": rec.get("grade") or "",
        "hobby": rec.get("hobby") or "",
        "illustrator": rec.get("illustrator") or "",
        "character_voice": rec.get("character_voice") or "",
        "character_voice_cn": rec.get("character_voice_cn") or "",
        "release_date": rec.get("release_date") or "",
        "release_date_cn": rec.get("release_date_cn") or "",
        "release_date_global": rec.get("release_date_global") or "",
        "gift_data": rec.get("gift_data") or [],
        "furniture": rec.get("furniture") or [],
    }


def _fetch_all() -> list[dict]:
    """按 page_size=100 分页拿全量 id，再温和并发抓取详情。单条失败不致命。"""
    first = _get(f"{BASE}/?page=1&page_size={PAGE_SIZE}").get("data") or {}
    max_page = int(first.get("max_page") or 1)
    ids: list = []
    seen: set = set()

    def _collect(students) -> None:
        for s in students or []:
            sid = s.get("id")
            if sid and sid not in seen:
                seen.add(sid)
                ids.append(sid)

    _collect(first.get("students"))
    for page in range(2, max_page + 1):
        time.sleep(PAGE_SLEEP)
        try:
            data = _get(f"{BASE}/?page={page}&page_size={PAGE_SIZE}").get("data") or {}
        except Exception:  # noqa: BLE001
            continue
        _collect(data.get("students"))

    if not ids:
        return []

    rate_lock = threading.Lock()
    next_at = [0.0]

    def _wait_slot() -> None:
        with rate_lock:
            now = time.monotonic()
            slot = max(now, next_at[0])
            next_at[0] = slot + DETAIL_INTERVAL
        delay = slot - now
        if delay > 0:
            time.sleep(delay)

    def _fetch_one(sid) -> dict | None:
        _wait_slot()
        try:
            detail = _get(f"{BASE}/{sid}").get("data") or {}
        except Exception:  # noqa: BLE001
            return None
        return _trim(detail) if detail else None

    with ThreadPoolExecutor(max_workers=DETAIL_WORKERS) as pool:
        results = list(pool.map(_fetch_one, ids))
    return [r for r in results if r]


# ------------------------------------------------------------------ 缓存与读接口
def cache_path(data_dir: str | None = None) -> str:
    return os.path.join(_resolve(data_dir), CACHE_FILE)


def _load_cache(dir_path: str) -> dict:
    p = os.path.join(dir_path, CACHE_FILE)
    sig = _file_sig(p)
    if sig is None:
        with _MEM_LOCK:
            _MEM_CACHE.pop(("raw", p), None)
        return {}
    with _MEM_LOCK:
        hit = _MEM_CACHE.get(("raw", p))
        if hit is not None and hit[0] == sig[0] and hit[1] == sig[1]:
            return hit[2]  # type: ignore[return-value]
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
    except Exception:  # noqa: BLE001
        return {}
    sig_after = _file_sig(p) or sig
    with _MEM_LOCK:
        _MEM_CACHE[("raw", p)] = (sig_after[0], sig_after[1], data)
    return data


def records(data_dir: str | None = None, refresh: bool = True, force: bool = False) -> list[dict]:
    """全量 kivo 记录（带 24h 磁盘缓存）。抓取失败时退回旧缓存。

    force=True 无视缓存直接重抓（sync_data.py 手动同步用）。
    """
    dir_path = _resolve(data_dir)
    os.makedirs(dir_path, exist_ok=True)
    cache = _load_cache(dir_path)
    fresh = bool(cache) and (time.time() - float(cache.get("fetched_at") or 0) < CACHE_TTL)
    if not force and (fresh or not refresh):
        return cache.get("records") or []

    try:
        fetched = _fetch_all()
    except Exception:  # noqa: BLE001
        return cache.get("records") or []
    if not fetched:
        return cache.get("records") or []

    path = os.path.join(dir_path, CACHE_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"fetched_at": time.time(), "records": fetched}, f, ensure_ascii=False)
    os.replace(tmp, path)
    return fetched


def _entries(recs: list[dict]) -> list[dict]:
    """把裁剪后的 kivo 记录整理成「名称补充」条目（含它覆盖的所有 SchaleDB Id）。"""
    out: list[dict] = []
    for rec in recs:
        dev = dev_of(rec)
        ids = [str(c.get("character_id")) for c in rec.get("character_datas") or []
               if c.get("character_id")]
        entry = {
            "kivo_id": rec.get("id"),
            "dev": dev,
            "schale_id": int(ids[0]) if ids else None,
            "_schale_ids": ids,
            "zh": rec.get("given_name") or "",
            "cn": rec.get("given_name_cn") or "",
            "tw": rec.get("given_name_zh_tw") or "",
            "jp": rec.get("given_name_jp") or "",
            "kr": rec.get("given_name_kr") or "",
            "en": rec.get("given_name_en") or "",
            "nick": rec.get("nick_name") or "",
            "family_zh": rec.get("family_name") or "",
            "family_cn": rec.get("family_name_cn") or "",
            "family_tw": rec.get("family_name_zh_tw") or "",
            "family_jp": rec.get("family_name_jp") or "",
            "family_kr": rec.get("family_name_kr") or "",
            "family_en": rec.get("family_name_en") or "",
            "skin": rec.get("skin") or "",
            "skin_cn": rec.get("skin_cn") or "",
            "skin_jp": rec.get("skin_jp") or "",
            # 扩展档案字段（兼容旧缓存：缺失时自动回退默认空值）
            "birthday": rec.get("birthday") or "",
            "height": rec.get("height"),
            "age": rec.get("age"),
            "grade": rec.get("grade") or "",
            "hobby": rec.get("hobby") or "",
            "illustrator": rec.get("illustrator") or "",
            "character_voice": rec.get("character_voice") or "",
            "character_voice_cn": rec.get("character_voice_cn") or "",
            "release_date": rec.get("release_date") or "",
            "release_date_cn": rec.get("release_date_cn") or "",
            "release_date_global": rec.get("release_date_global") or "",
            "gift_data": rec.get("gift_data") or [],
            "furniture": rec.get("furniture") or [],
        }
        out.append(entry)
    return out


def by_schale_id(data_dir: str | None = None, refresh: bool = False) -> dict[str, dict]:
    """{SchaleDB Id: 名称与档案补充}，合并时按这个键挂（带 mtime 内存缓存）。

    kivo 记录里的 character_datas[].character_id 就是 SchaleDB 的 Id，实测 278/278 全覆盖；
    而 DevName 有 _DEFAULT / _SWIMSUIT 之类后缀、与 SchaleDB 并不同源（只覆盖 187/278），
    所以合并主键用 Id，DevName 只用于人工核对。

    refresh=False（默认）只读磁盘/内存缓存：查询路径上绝不阻塞网络刷新。
    """
    dir_path = _resolve(data_dir)
    if refresh:
        records(dir_path, refresh=True)
    p = os.path.join(dir_path, CACHE_FILE)
    sig = _file_sig(p)
    if sig is not None:
        with _MEM_LOCK:
            hit = _MEM_CACHE.get(("by_schale_id", p))
            if hit is not None and hit[0] == sig[0] and hit[1] == sig[1]:
                return hit[2]  # type: ignore[return-value]
    out: dict[str, dict] = {}
    for entry in _entries(records(dir_path, refresh=False)):
        ids = entry.pop("_schale_ids")
        for cid in ids:
            old = out.get(cid)
            if old is None or (old.get("skin") and not entry.get("skin")):
                out[cid] = dict(entry)
    if sig is not None:
        sig_after = _file_sig(p) or sig
        with _MEM_LOCK:
            _MEM_CACHE[("by_schale_id", p)] = (sig_after[0], sig_after[1], out)
    return out


def by_devname(data_dir: str | None = None, refresh: bool = False) -> dict[str, dict]:
    """{DevName: 名称与档案补充}，键统一大写（CH0252），带 mtime 内存缓存。

    只覆盖 187/278（见 by_schale_id 的说明），保留给 DevName 查询和交叉校验用。
    """
    dir_path = _resolve(data_dir)
    if refresh:
        records(dir_path, refresh=True)
    p = os.path.join(dir_path, CACHE_FILE)
    sig = _file_sig(p)
    if sig is not None:
        with _MEM_LOCK:
            hit = _MEM_CACHE.get(("by_devname", p))
            if hit is not None and hit[0] == sig[0] and hit[1] == sig[1]:
                return hit[2]  # type: ignore[return-value]
    out: dict[str, dict] = {}
    for entry in _entries(records(dir_path, refresh=False)):
        dev = entry.get("dev")
        if dev:
            out.setdefault(dev, dict(entry))
    if sig is not None:
        sig_after = _file_sig(p) or sig
        with _MEM_LOCK:
            _MEM_CACHE[("by_devname", p)] = (sig_after[0], sig_after[1], out)
    return out
