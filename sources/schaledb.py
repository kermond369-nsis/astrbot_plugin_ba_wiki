"""SchaleDB 数据源：students.min.json 的下载、ETag 条件刷新、全量按需表与 mtime 内存缓存。

上层统一通过读接口访问，不要再自己拼路径、自己 json.load（全部内置 (path, mtime_ns, size) 内存缓存）：
    students(data_dir=None)                 -> {id_str: record}       缺失/过期时会自动同步
    names(data_dir=None)                    -> {id_str: {lang: name}}
    equipment(data_dir=None, force=False)   -> {id_int: record}       7 天缓存，按需下载
    items(data_dir=None, force=False)       -> {id_int: record}       7 天缓存，按需下载
    furniture(data_dir=None, force=False)   -> {id_int: record}       7 天缓存，按需下载
    stages(data_dir=None, force=False)      -> {id_int: record}       7 天缓存，按需下载
    raids(data_dir=None, force=False)       -> dict                   7 天缓存，按需下载
    summons(data_dir=None, force=False)     -> {id_int: record}       7 天缓存，按需下载
    localization(data_dir=None, force=False)-> dict                   7 天缓存，按需下载
    config(data_dir=None, force=False)      -> dict                   7 天缓存，按需下载

数据目录由上层 schaledb.configure(data_dir) 指定（测试里也可以显式传参）。

七套名称共用同一批角色 ID：
  zh 国服简体（输出用）/ tw 繁中 / en 英文 / jp 日文 / kr 韩文 / th 泰文 / vi 越南文

追新策略（三级）：
  1. 缓存缺失                     -> 全量下载 + 重建名称表
  2. 距上次检查 >= CHECK_INTERVAL -> 带 If-None-Match 条件请求
                                    304 表示上游没变，零下载；200 则替换并重建名称表
  3. 距文件修改 > MAX_AGE_SECONDS  -> 无条件全量下载（防止上游不返回 ETag）
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request

BASE = "https://schaledb.com/data/{lang}/students.min.json"
# 顺序有意义：第一个是输出用语言（国服简体）
LANGS = ["zh", "tw", "en", "jp", "kr", "th", "vi"]
PRIMARY_LANG = "zh"
LANG_CN = {"zh": "国服", "tw": "繁中", "en": "英文", "jp": "日服", "kr": "韩文", "th": "泰文", "vi": "越南文"}

MAX_AGE_SECONDS = 7 * 24 * 3600

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
}

CHECK_INTERVAL = int(os.environ.get("BA_WIKI_CHECK_INTERVAL", "3600"))  # 秒：多久探一次上游

STUDENTS_FILE = "students_zh.json"
NAMES_FILE = "names.json"
META_FILE = "meta.json"
EQUIP_FILE = "equipment_zh.json"
EQUIP_URL = "https://schaledb.com/data/zh/equipment.min.json"
ITEMS_FILE = "items_zh.json"
ITEMS_URL = "https://schaledb.com/data/zh/items.min.json"
FURNITURE_FILE = "furniture_zh.json"
FURNITURE_URL = "https://schaledb.com/data/zh/furniture.min.json"
STAGES_FILE = "stages_zh.json"
STAGES_URL = "https://schaledb.com/data/zh/stages.min.json"
RAIDS_FILE = "raids_zh.json"
RAIDS_URL = "https://schaledb.com/data/zh/raids.min.json"
SUMMONS_FILE = "summons_zh.json"
SUMMONS_URL = "https://schaledb.com/data/zh/summons.min.json"
LOCALIZATION_FILE = "localization_zh.json"
LOCALIZATION_URL = "https://schaledb.com/data/zh/localization.min.json"
CONFIG_FILE = "config.json"
CONFIG_URL = "https://schaledb.com/data/config.json"

_DEFAULT_DIR: list[str | None] = [None]
_MEM_CACHE: dict[str, tuple[int, int, object]] = {}   # cache_key -> (mtime_ns, size, parsed_obj)
_MEM_LOCK = threading.Lock()


# ------------------------------------------------------------------ 内存缓存
def _file_sig(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _load_json_cached(path: str, *, key: str | None = None, transform=None):
    """按 (path, mtime_ns, size) 校验的进程内 JSON 缓存；文件变化自动重载。"""
    cache_key = key or path
    sig = _file_sig(path)
    if sig is None:
        with _MEM_LOCK:
            _MEM_CACHE.pop(cache_key, None)
        raise FileNotFoundError(path)
    with _MEM_LOCK:
        hit = _MEM_CACHE.get(cache_key)
        if hit is not None and hit[0] == sig[0] and hit[1] == sig[1]:
            return hit[2]
    with open(path, encoding="utf-8") as f:
        obj = json.load(f)
    if transform is not None:
        obj = transform(obj)
    sig_after = _file_sig(path) or sig
    with _MEM_LOCK:
        _MEM_CACHE[cache_key] = (sig_after[0], sig_after[1], obj)
    return obj


def clear_cache() -> int:
    """清空进程内 JSON 缓存（测试或强制重载用），返回清理条目数。"""
    with _MEM_LOCK:
        n = len(_MEM_CACHE)
        _MEM_CACHE.clear()
        return n


def cache_stats() -> dict:
    """返回进程内 JSON 内存缓存统计（只读）。"""
    with _MEM_LOCK:
        entries = len(_MEM_CACHE)
        keys = sorted(
            os.path.basename(k[:-12] if k.endswith(":transformed") else k)
            for k in _MEM_CACHE.keys()
        )
    return {"entries": entries, "keys": keys}


# 10 张核心与辅助表的规范清单：(文件名, 中文名, 分类, 刷新周期秒数)
TABLES: tuple[tuple[str, str, str, int], ...] = (
    (STUDENTS_FILE, "学生核心表", "core", MAX_AGE_SECONDS),
    (NAMES_FILE, "七语言名称表", "core", MAX_AGE_SECONDS),
    (EQUIP_FILE, "装备表", "aux", MAX_AGE_SECONDS),
    (ITEMS_FILE, "道具与礼物表", "aux", MAX_AGE_SECONDS),
    (FURNITURE_FILE, "互动家具表", "aux", MAX_AGE_SECONDS),
    (STAGES_FILE, "主线与困难关卡表", "aux", MAX_AGE_SECONDS),
    (RAIDS_FILE, "Boss 与总力表", "aux", MAX_AGE_SECONDS),
    (SUMMONS_FILE, "召唤物表", "aux", MAX_AGE_SECONDS),
    (LOCALIZATION_FILE, "中文词条表", "aux", MAX_AGE_SECONDS),
    (CONFIG_FILE, "区服日程配置表", "aux", MAX_AGE_SECONDS),
)


def _count_table_records(filename: str, raw: object) -> int:
    if isinstance(raw, list):
        return len(raw)
    if not isinstance(raw, dict):
        return 0
    if filename == RAIDS_FILE:
        total = 0
        for v in raw.values():
            if isinstance(v, (list, dict)):
                total += len(v)
        return total or len(raw)
    return len(raw)


def telemetry(data_dir: str | None = None) -> dict:
    """只读采集 SchaleDB 10 张表与 ETag/刷新周期遥测，绝不触发网络请求。"""
    dir_path = _resolve(data_dir)
    now = time.time()
    with _MEM_LOCK:
        mem_keys = set(_MEM_CACHE.keys())

    tables: list[dict] = []
    tables_ready = 0
    aux_ready = 0
    aux_total = 0
    student_count = 0
    langs_count = 0
    students_mtime = 0.0
    total_size_bytes = 0

    for fname, label, kind, ttl_s in TABLES:
        if kind == "aux":
            aux_total += 1
        path = os.path.join(dir_path, fname)
        sig = _file_sig(path)
        exists = sig is not None
        size_bytes = int(sig[1]) if sig is not None else 0
        updated_ts = float(sig[0] / 1e9) if sig is not None else 0.0
        total_size_bytes += size_bytes

        rec_count = 0
        if exists:
            try:
                raw = _load_json_cached(path)
                rec_count = _count_table_records(fname, raw)
                if fname == STUDENTS_FILE:
                    student_count = rec_count
                    students_mtime = updated_ts
                elif fname == NAMES_FILE and isinstance(raw, dict) and raw:
                    first = next(iter(raw.values()))
                    if isinstance(first, dict):
                        langs_count = len(first)
            except Exception:  # noqa: BLE001
                rec_count = 0

        ready = exists and rec_count > 0
        if ready:
            tables_ready += 1
            if kind == "aux":
                aux_ready += 1

        next_refresh_ts = (updated_ts + ttl_s) if updated_ts > 0 else 0.0
        expires_in_s = max(0, int(next_refresh_ts - now)) if next_refresh_ts > 0 else 0
        expired = bool(next_refresh_ts > 0 and now >= next_refresh_ts)
        in_mem = (path in mem_keys) or (f"{path}:transformed" in mem_keys)

        tables.append(
            {
                "file": fname,
                "label": label,
                "kind": kind,
                "exists": exists,
                "ready": ready,
                "record_count": rec_count,
                "size_bytes": size_bytes,
                "size_kb": round(size_bytes / 1024, 1),
                "updated_ts": updated_ts,
                "ttl_s": int(ttl_s),
                "next_refresh_ts": next_refresh_ts,
                "expires_in_s": expires_in_s,
                "expired": expired,
                "in_mem_cache": in_mem,
            }
        )

    meta = _load_meta(dir_path)
    meta_sig = _file_sig(os.path.join(dir_path, META_FILE))
    if meta_sig is not None:
        total_size_bytes += int(meta_sig[1])

    etag = str(meta.get("etag") or "").strip()
    try:
        checked_ts = float(meta.get("checked_at") or 0.0)
    except (TypeError, ValueError):
        checked_ts = 0.0

    next_probe_ts = (checked_ts + CHECK_INTERVAL) if checked_ts > 0 else 0.0
    probe_in_s = max(0, int(next_probe_ts - now)) if next_probe_ts > 0 else 0
    probe_overdue = bool(next_probe_ts > 0 and now >= next_probe_ts)

    next_full_refresh_ts = (students_mtime + MAX_AGE_SECONDS) if students_mtime > 0 else 0.0
    full_refresh_in_s = max(0, int(next_full_refresh_ts - now)) if next_full_refresh_ts > 0 else 0
    full_refresh_overdue = bool(next_full_refresh_ts > 0 and now >= next_full_refresh_ts)

    with _MEM_LOCK:
        mem_entries = len(_MEM_CACHE)

    return {
        "ready": student_count > 0,
        "student_count": student_count,
        "langs_count": langs_count,
        "tables_ready": tables_ready,
        "tables_total": len(TABLES),
        "aux_ready": aux_ready,
        "aux_total": aux_total,
        "tables": tables,
        "etag": etag,
        "updated_ts": students_mtime,
        "checked_ts": checked_ts,
        "check_interval_s": int(CHECK_INTERVAL),
        "max_age_s": int(MAX_AGE_SECONDS),
        "next_probe_ts": next_probe_ts,
        "probe_in_s": probe_in_s,
        "probe_overdue": probe_overdue,
        "next_full_refresh_ts": next_full_refresh_ts,
        "full_refresh_in_s": full_refresh_in_s,
        "full_refresh_overdue": full_refresh_overdue,
        "total_size_bytes": total_size_bytes,
        "total_size_mb": round(total_size_bytes / (1024 * 1024), 2),
        "mem_cache_entries": mem_entries,
    }


def _index_by_id(raw) -> dict[int, dict]:
    entries = raw.values() if isinstance(raw, dict) else raw
    return {
        int(item["Id"]): item
        for item in entries
        if isinstance(item, dict) and item.get("Id") is not None
    }


def _as_dict(raw) -> dict:
    return raw if isinstance(raw, dict) else {}


# ------------------------------------------------------------------ 目录
def configure(data_dir: str | None) -> None:
    """指定默认数据目录（插件启动时调一次）。"""
    _DEFAULT_DIR[0] = str(data_dir) if data_dir else None


def _resolve(dir_path: str | None = None) -> str:
    d = dir_path if dir_path is not None else _DEFAULT_DIR[0]
    if not d:
        raise RuntimeError("SchaleDB 数据目录未配置：先调用 schaledb.configure(data_dir)")
    return str(d)


# ------------------------------------------------------------------ 辅助表（7 天缓存 + mtime 内存缓存）
def _cached_json(data_dir: str | None, filename: str, url: str, label: str,
                 force: bool = False, transform=None):
    """通用 7 天按需缓存：新鲜直接走 mtime 内存缓存，缺失/过期下载并原子落盘，失败退回旧缓存。"""
    d = _resolve(data_dir)
    path = os.path.join(d, filename)
    cache_key = f"{path}:transformed" if transform is not None else path

    def _load():
        return _load_json_cached(path, key=cache_key, transform=transform)

    sig = _file_sig(path)
    fresh = sig is not None and (time.time() - sig[0] / 1e9) < MAX_AGE_SECONDS
    if fresh and not force:
        try:
            return _load()
        except Exception:  # noqa: BLE001
            pass
    try:
        status, body, _etag = _download(url)
        if status == 200 and body:
            os.makedirs(d, exist_ok=True)
            _write_atomic(path, body)
            return _load()
    except Exception:  # noqa: BLE001
        pass
    if os.path.exists(path):
        return _load()
    raise FileNotFoundError(f"{label}缺失且下载失败：{url}")


def equipment(data_dir: str | None = None, force: bool = False) -> dict[int, dict]:
    """装备表 {Id: 记录}，用于面板计算与材料统计。缓存 7 天，按需下载。"""
    return _cached_json(data_dir, EQUIP_FILE, EQUIP_URL, "装备表", force=force, transform=_index_by_id)


def items(data_dir: str | None = None, force: bool = False) -> dict[int, dict]:
    """道具/礼物/BD/笔记/欧帕兹表 {Id: 记录}。缓存 7 天，按需下载。"""
    return _cached_json(data_dir, ITEMS_FILE, ITEMS_URL, "道具表", force=force, transform=_index_by_id)


def furniture(data_dir: str | None = None, force: bool = False) -> dict[int, dict]:
    """咖啡厅互动家具表 {Id: 记录}。缓存 7 天，按需下载。"""
    return _cached_json(data_dir, FURNITURE_FILE, FURNITURE_URL, "家具表", force=force, transform=_index_by_id)


def stages(data_dir: str | None = None, force: bool = False) -> dict[int, dict]:
    """主线/困难本关卡及掉落表 {Id: 记录}。缓存 7 天，按需下载。"""
    return _cached_json(data_dir, STAGES_FILE, STAGES_URL, "关卡表", force=force, transform=_index_by_id)


def raids(data_dir: str | None = None, force: bool = False) -> dict:
    """总力战/大决战/制约解除决战/演习 Boss 与技能数据 dict。缓存 7 天，按需下载。"""
    return _cached_json(data_dir, RAIDS_FILE, RAIDS_URL, "Boss 表", force=force, transform=_as_dict)


def summons(data_dir: str | None = None, force: bool = False) -> dict[int, dict]:
    """召唤物数据表 {Id: 记录}。缓存 7 天，按需下载。"""
    return _cached_json(data_dir, SUMMONS_FILE, SUMMONS_URL, "召唤物表", force=force, transform=_index_by_id)


def localization(data_dir: str | None = None, force: bool = False) -> dict:
    """官方中文词条表（活动名/地形/属性/社团/技能词条等）dict。缓存 7 天，按需下载。"""
    return _cached_json(data_dir, LOCALIZATION_FILE, LOCALIZATION_URL, "词条表", force=force, transform=_as_dict)


def config(data_dir: str | None = None, force: bool = False) -> dict:
    """SchaleDB 全局配置（各区服上限、CurrentGacha/Events/Raid、CommonFavorItemTags）。缓存 7 天。"""
    return _cached_json(data_dir, CONFIG_FILE, CONFIG_URL, "配置表", force=force, transform=_as_dict)


# ------------------------------------------------------------------ 下载与缓存
def _download(url: str, etag: str | None = None) -> tuple[int, bytes | None, str | None]:
    """返回 (http 状态, 内容, 新 etag)。304 时内容为 None。"""
    headers = dict(HEADERS)
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(url, headers=headers)  # 不带 UA 会被 CDN 拒（403）
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, resp.read(), resp.headers.get("ETag")
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return 304, None, None
        raise


def _load_meta(dir_path: str) -> dict:
    p = os.path.join(dir_path, META_FILE)
    try:
        raw = _load_json_cached(p, transform=_as_dict)
        return dict(raw)
    except Exception:  # noqa: BLE001
        return {}


def _save_meta(dir_path: str, meta: dict) -> None:
    try:
        _write_atomic(
            os.path.join(dir_path, META_FILE),
            json.dumps(meta, ensure_ascii=False).encode("utf-8"),
        )
    except Exception:  # noqa: BLE001
        pass


def _write_atomic(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _extract_names(obj) -> dict[str, str]:
    entries = obj.values() if isinstance(obj, dict) else obj
    return {
        str(s.get("Id")): str(s.get("Name") or "")
        for s in entries
        if isinstance(s, dict) and s.get("Id")
    }


def _fetch_names(lang: str) -> dict:
    _status, raw, _etag = _download(BASE.format(lang=lang))
    return _extract_names(json.loads(raw or b"{}"))


def _rebuild_names(dir_path: str) -> None:
    merged: dict[str, dict[str, str]] = {}
    primary_path = os.path.join(dir_path, STUDENTS_FILE)
    for lang in LANGS:
        try:
            lang_names = None
            if lang == PRIMARY_LANG and os.path.exists(primary_path):
                try:
                    with open(primary_path, encoding="utf-8") as f:
                        lang_names = _extract_names(json.load(f))
                except Exception:  # noqa: BLE001
                    lang_names = None
            if lang_names is None:
                lang_names = _fetch_names(lang)
            for sid, name in lang_names.items():
                if name:
                    merged.setdefault(sid, {})[lang] = name
        except Exception:  # noqa: BLE001
            continue  # 少一种语言不致命
    if merged:
        _write_atomic(
            os.path.join(dir_path, NAMES_FILE),
            json.dumps(merged, ensure_ascii=False).encode("utf-8"),
        )


def refresh(data_dir: str | None = None) -> bool:
    """按策略检查上游；返回「这次是否真的改了数据」。304/未到期时为 False。"""
    dir_path = _resolve(data_dir)
    path = os.path.join(dir_path, STUDENTS_FILE)
    sig = _file_sig(path)
    meta = _load_meta(dir_path)
    now = time.time()
    names_dirty = not os.path.exists(os.path.join(dir_path, NAMES_FILE))
    changed = False
    meta_dirty = False

    if sig is None:
        os.makedirs(dir_path, exist_ok=True)
        _status, body, etag = _download(BASE.format(lang=PRIMARY_LANG))
        if body:
            _write_atomic(path, body)
            meta.update({"etag": etag, "checked_at": now})
            changed = names_dirty = meta_dirty = True
    elif now - sig[0] / 1e9 > MAX_AGE_SECONDS:
        _status, body, etag = _download(BASE.format(lang=PRIMARY_LANG))
        if body:
            _write_atomic(path, body)
            meta.update({"etag": etag, "checked_at": now})
            changed = names_dirty = meta_dirty = True
    elif now - float(meta.get("checked_at") or 0) >= CHECK_INTERVAL:
        try:
            status, body, etag = _download(BASE.format(lang=PRIMARY_LANG), meta.get("etag"))
            if status == 304:
                meta["checked_at"] = now          # 上游未变，零下载
                meta_dirty = True
            elif body:
                _write_atomic(path, body)
                meta.update({"etag": etag, "checked_at": now})
                changed = names_dirty = meta_dirty = True
        except Exception:  # noqa: BLE001
            meta["checked_at"] = now              # 探测失败也别高频重试
            meta_dirty = True
    if meta_dirty:
        _save_meta(dir_path, meta)

    if names_dirty:
        os.makedirs(dir_path, exist_ok=True)
        _rebuild_names(dir_path)
    return changed


# ------------------------------------------------------------------ 读接口
def students(data_dir: str | None = None) -> dict:
    """{id: record}。调用时按追新策略自检一次，热查询走 mtime 内存缓存（<0.2ms）。"""
    dir_path = _resolve(data_dir)
    refresh(dir_path)
    return _load_json_cached(os.path.join(dir_path, STUDENTS_FILE))


def names(data_dir: str | None = None) -> dict:
    """{id: {lang: name}}。名称表缺失时返回空字典（不抛错），热查询走 mtime 内存缓存。"""
    p = os.path.join(_resolve(data_dir), NAMES_FILE)
    if not os.path.exists(p):
        return {}
    return _load_json_cached(p, transform=_as_dict)
