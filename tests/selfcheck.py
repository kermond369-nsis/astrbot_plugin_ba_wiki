# -*- coding: utf-8 -*-
"""常驻自检：全量验收点 + 分层回归（0.9.0）。

不碰线上 AstrBot，联网只发生在数据缓存缺失时（首次拉 SchaleDB 与 kivo 全量，
之后 24h~7d 内走 tests/.data/ 缓存）。

    python tests/selfcheck.py

覆盖：
  1. 插件按 AstrBot 的方式加载；/ba 与 fuzzy_listener 注册；15 个工具注册并绑定到实例
  1b. 启动预热（initialize）、卡片预构建并发重跑防竞态与 terminate() 优雅停止
  2. 工具契约与全部 5 项 P0 Bug 回归（支援属性 / font.mirror_prefix / 无专武不关爱用品 /
     query_ba_stats bond_level+口径 / query_ba_player 字母数字好友码+必带 server）
  3. SchaleDB .min.json、10 表按需读取、zh 复用、ETag 刷新与 mtime 内存缓存延迟
  4. kivo page_size=100、四套中文名、扩展档案字段、旧缓存兼容与 mtime 缓存
  5. 名字解析（七语言 / 形态 / 候选 / 错字 / 绰号 / kivo 别名目标 / ID 索引 / bases 缓存）
  6. 显示策略（已上线国服译名 / 未上线 中文全名+日文）
  7. Arona API（8 服零残留 / 5 类助战枚举 / 好友数上限<=45 与不限传 99 / 缺失玩法追问与翻页保持 /
     总力战档线+难度人数+榜首+降级 / 大决战档线 / findRank+refresh 必带 server / 256 缓存淘汰）
  8. 绑定后 LLM 工具调用（含 query_ba_assist 追问与全部新工具）
  9. 面板算法 + 严格局外/局内分离（compute_split / SquadType=="Support" / 专3地形 / 专4克制）
 10. 指令参数解析（含无专武 vs 无爱用品、带空格英文名、提示去重）
 11. 测评卡（gamekee 离线假索引、8.1 NAME_FIXUPS、关闭开关）
 12. 免斜杠泛指令（fuzzy.py 正反例 + 防误触 + 翻页门控 + 群聊 @ 唤醒 + stop_event + 防与 /ba 重复）
 13. B/C/D 组百科查询（档案/礼物/材料/碎片/召唤物/生日/Boss/日程/筛选/对比 + 热查询延迟基准）
 14. 高清综合卡片（SQLite cards_index.db 命中、单角色 source_hash 增量重绘、prebuild_all 与 stop_event）
"""

import asyncio
import base64
import datetime
import functools
import inspect
import json
import os
import shutil
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _harness as H

TOOL_NAMES = [
    "query_ba_skill",
    "query_ba_stats",
    "search_ba_guide",
    "query_ba_raid_team",
    "query_ba_total_assault",
    "query_ba_player",
    "query_ba_assist",
    "query_ba_review_card",
    "query_ba_student_card",
    "query_ba_student_info",
    "query_ba_birthdays",
    "query_ba_boss",
    "query_ba_schedule",
    "filter_ba_students",
    "compare_ba_students",
]
# 与重构前基线逐字对照的保持不变工具（player / assist / raid_team 在 0.9.0 按新需求扩展了参数与文档）
BASELINE_TOOLS = ["query_ba_skill", "search_ba_guide"]

FAILS = []
CHECKS = [0]
_UNSET = object()


def check(label, got, want=_UNSET):
    CHECKS[0] += 1
    ok = (got == want) if want is not _UNSET else bool(got)
    if not ok:
        FAILS.append((label, got, want))


def section(title):
    print("== %s ==" % title, flush=True)


main = H.load_plugin()
DATA_DIR, _ = H.data_paths("new")
inst = H.new_instance(main, DATA_DIR)
H.ensure_ready(inst)

schale = H.plugin_module("sources.schaledb")
kivo = H.plugin_module("sources.kivo")
font_mod = H.plugin_module("sources.font")
stats_mod = H.plugin_module("sources.stats")
rc = H.plugin_module("sources.reviewcard")
wq = H.plugin_module("sources.wiki_queries")
card_mod = H.plugin_module("sources.card")
dir_mod = H.plugin_module("directory")
fuzzy_mod = H.plugin_module("fuzzy")
cmd_mod = H.plugin_module("commands")
ren_mod = H.plugin_module("render")
tools_mod = H.plugin_module("tools")
arona_mod = H.plugin_module("clients.arona")
bili_mod = H.plugin_module("clients.bilibili")

# ---------------------------------------------------------------- 1. 加载与绑定
section("1) 加载 / 注册 / 绑定")
check("/ba 指令已注册", "ba" in H.COMMANDS)
check("fuzzy_listener 已注册", any(fn == "fuzzy_listener" for _et, fn in H.EVENT_LISTENERS))
check("TOOL_NAMES 与 tools.py 同步", sorted(tools_mod.TOOL_NAMES), sorted(TOOL_NAMES))
check("工具数量", len(H.LLM_TOOLS), len(TOOL_NAMES))
check("工具名", sorted(t.name for t in H.LLM_TOOLS), sorted(TOOL_NAMES))
bound = H.bind_tools(inst)
check("都属于本插件且 active", sorted(t.name for t in bound), sorted(TOOL_NAMES))
check("handler 都绑上了 self", all(isinstance(t.handler, functools.partial) for t in bound))

# ---------------------------------------------------------------- 1b. 启动预热与 terminate
section("1b) 启动预热（initialize）/ 预构建钩子 / terminate()")
warm_dir = os.path.join(H.DATA_ROOT, "warmup")
shutil.rmtree(warm_dir, ignore_errors=True)
os.makedirs(warm_dir)
for f in (schale.STUDENTS_FILE, schale.NAMES_FILE, schale.META_FILE):
    src = os.path.join(DATA_DIR, f)
    if os.path.exists(src):
        shutil.copy2(src, os.path.join(warm_dir, f))

warm = H.new_instance(main, warm_dir, config={"font": {"auto_download": False}, "review": {"enable": False}})
warm_calls = []
prebuild_calls = []
real_kivo_records = kivo.records
real_prebuild_all = card_mod.prebuild_all


def fake_kivo_records(dir_path=None, refresh=True, force=False):
    warm_calls.append((str(dir_path), refresh, force))
    return []


def fake_prebuild_all(data_dir, **kwargs):
    prebuild_calls.append((str(data_dir), bool(kwargs.get("force")), kwargs.get("stop_event")))
    return {"ok": True, "total": 0, "built": 0, "skipped": 0, "failed": 0, "stopped": False, "elapsed_s": 0.0}


kivo.records = fake_kivo_records
card_mod.prebuild_all = fake_prebuild_all


async def _warm_scenario():
    await warm.initialize()
    if warm._warm_task is not None:
        await warm._warm_task          # _warm_up 里才会创建 _kivo_task / _card_task
    if warm._kivo_task is not None:
        await warm._kivo_task
    # 等待 _card_task 以及并发触发的 rerun 完成（或验证 terminate 取消）
    await warm.terminate()


try:
    asyncio.run(_warm_scenario())
finally:
    kivo.records = real_kivo_records
    card_mod.prebuild_all = real_prebuild_all

check("initialize 排了预热任务", warm._warm_task is None, True)   # terminate 后清空
check("启动即触发 kivo 同步", [c for c in warm_calls if c[1] is True], [(warm_dir, True, False)])
check("启动日志有预热记录", any("启动预热" in msg for _lvl, msg in H.LOG), True)
check("kivo 就绪日志", any("kivo 名字缓存就绪" in msg for _lvl, msg in H.LOG), True)

# 验证 _kick_card_prebuild 并发重跑竞态修复 + terminate 停止信号
rerun_count = [0]
started_ev = threading.Event()
release_ev = threading.Event()
captured_stop = [None]


def _blocking_prebuild(data_dir, **kwargs):
    rerun_count[0] += 1
    captured_stop[0] = kwargs.get("stop_event")
    if rerun_count[0] == 1:
        started_ev.set()
        release_ev.wait(timeout=3.0)
    return {"ok": True, "total": 1, "built": 1, "skipped": 0, "failed": 0, "stopped": False, "elapsed_s": 0.01}


card_mod.prebuild_all = _blocking_prebuild
try:
    async def _test_prebuild_rerun_and_terminate():
        p = H.new_instance(main, warm_dir, config={"font": {"auto_download": False}})
        t1 = p._kick_card_prebuild(force=False, delay=0.0)
        await asyncio.to_thread(started_ev.wait, 2.0)
        # 在第一次运行期间再触发一次非强制预构建，应设置 _card_pending_rerun 并在第一次结束时真正重跑
        p._kick_card_prebuild(force=False, delay=0.0)
        release_ev.set()
        if t1 is not None:
            await t1
        # 等待第二次重跑任务（delay=0.5s）
        for _ in range(30):
            if rerun_count[0] >= 2:
                break
            await asyncio.sleep(0.05)
        if p._card_task is not None:
            await p._card_task

        # 测试 terminate() 立即设置 stop_event 并取消进行中任务
        long_stop = [None]

        def _slow_prebuild(data_dir, **kwargs):
            long_stop[0] = kwargs.get("stop_event")
            for _ in range(40):
                if long_stop[0] is not None and long_stop[0].is_set():
                    return {"ok": True, "total": 1, "built": 0, "skipped": 0, "failed": 0, "stopped": True, "elapsed_s": 0.0}
                time.sleep(0.05)
            return {"ok": True, "total": 1, "built": 0, "skipped": 0, "failed": 0, "stopped": False, "elapsed_s": 2.0}

        card_mod.prebuild_all = _slow_prebuild
        p._kick_card_prebuild(force=False, delay=0.0)
        await asyncio.sleep(0.08)
        await p.terminate()
        return long_stop[0] is not None and long_stop[0].is_set(), p._card_task is None

    term_stopped, term_cleared = asyncio.run(_test_prebuild_rerun_and_terminate())
    check("_kick_card_prebuild 并发重跑真正执行 2 次", rerun_count[0], 2)
    check("terminate 触发预构建 stop_event", term_stopped, True)
    check("terminate 清空 _card_task", term_cleared, True)
finally:
    card_mod.prebuild_all = real_prebuild_all
    shutil.rmtree(warm_dir, ignore_errors=True)

sync_src = open(os.path.join(H.PLUGIN_SRC, "sync_data.py"), encoding="utf-8").read()
check("sync_data 同时同步 kivo", "kivo.records(DATA_DIR, force=True)" in sync_src)

# ---------------------------------------------------------------- 2. 工具契约与 P0 回归
section("2) 工具契约（docstring / 签名）与 P0 全 5 项回归")
baseline = H.baseline_dir()
if baseline:
    old = H.load_baseline(baseline)
    for name in BASELINE_TOOLS:
        new_fn = getattr(main.BAWikiPlugin, name)
        old_fn = getattr(old.BAWikiPlugin, name)
        check("docstring 一致 %s" % name, new_fn.__doc__, old_fn.__doc__)
        check("签名一致 %s" % name, str(inspect.signature(new_fn)),
              str(inspect.signature(old_fn)))
    check("/ba docstring 一致", main.BAWikiPlugin.ba_cmd.__doc__,
          old.BAWikiPlugin.ba_cmd.__doc__)
else:
    print("（没有 backup-pre-t1.zip，跳过 docstring/签名对照）")

# P0-1: 支援属性严格按 SquadType == "Support"
su_all = schale.students(DATA_DIR)
main_sup = next(
    (s for s in su_all.values() if s.get("SquadType") == "Main" and s.get("TacticRole") in ("Supporter", "Healer")),
    None,
)
spec_dps = next(
    (s for s in su_all.values() if s.get("SquadType") == "Support" and s.get("TacticRole") == "DamageDealer"),
    None,
)
check("找到前锋辅助/治疗样本", main_sup is not None)
check("找到后援输出样本", spec_dps is not None)
if main_sup and spec_dps:
    check("P0-1 is_support_student 前锋辅助为 False", stats_mod.is_support_student(main_sup), False)
    check("P0-1 is_support_student 后援输出为 True", stats_mod.is_support_student(spec_dps), True)
    p_ms = tools_mod.build_stats_payload(DATA_DIR, str(main_sup["Id"]))
    p_sd = tools_mod.build_stats_payload(DATA_DIR, str(spec_dps["Id"]))
    check("P0-1 前锋辅助无 support_bonus", p_ms.get("support_bonus"), {})
    check("P0-1 后援输出有 support_bonus", bool(p_sd.get("support_bonus")), True)
    # 校验支援属性严格来自局外面板（而非局内面板）
    lobby_atk = p_sd["lobby"]["stats_full"]["攻击力"]
    check("P0-1 支援攻击力严格按局外 10% 折算", p_sd["support_bonus"]["攻击力"], int(lobby_atk * 0.1 // 1))

# P0-2: font.mirror_prefix 生效
orig_font_dir, orig_font_prefix = font_mod._DEFAULT_DIR, font_mod._DEFAULT_MIRROR_PREFIX
try:
    font_mod.configure(DATA_DIR, mirror_prefix="https://my-proxy.example/")
    urls = font_mod._mirror_urls("NotoSansCJK-Regular")
    check(
        "P0-2 configure mirror_prefix 排第一",
        urls[0],
        "https://my-proxy.example/https://github.com/notofonts/noto-cjk/raw/main/Sans/OTC/NotoSansCJK-Regular.ttc",
    )
    check("P0-2 回退内置 MIRRORS 保留", len(urls), len(font_mod.MIRRORS) + 1)
    urls_ov = font_mod._mirror_urls("NotoSansCJK-Regular", mirror_prefix="https://ghfast.top/")
    check("P0-2 重复前缀自动去重", len(urls_ov), len(font_mod.MIRRORS))
    p_font = H.new_instance(main, DATA_DIR, config={"font": {"mirror_prefix": "https://cfg.mirror/"}})
    check("P0-2 main.py __init__ 贯通 mirror_prefix", font_mod._DEFAULT_MIRROR_PREFIX, "https://cfg.mirror")
    check("P0-2 _font_mirror_prefix 读取配置", p_font._font_mirror_prefix(), "https://cfg.mirror/")
finally:
    font_mod.configure(orig_font_dir or DATA_DIR, mirror_prefix=orig_font_prefix)

# P0-3: 面板「无专武」不再误关爱用品
kw_nw, opt_nw = cmd_mod.parse_stats_query("若藻 无专武")
check("P0-3 无专武：名字干净", kw_nw, "若藻")
check("P0-3 无专武：weapon_level=0", opt_nw.get("weapon_level"), 0)
check("P0-3 无专武：ue_tier=0", opt_nw.get("ue_tier"), 0)
check("P0-3 无专武：不关 favorite_item", "favorite_item" in opt_nw, False)

kw_ng, opt_ng = cmd_mod.parse_stats_query("若藻 无爱用品")
check("P0-3 无爱用品：favorite_item=False", opt_ng.get("favorite_item"), False)
check("P0-3 无爱用品：不动 weapon_level", "weapon_level" in opt_ng, False)

wakamo_nw = tools_mod.build_stats_payload(DATA_DIR, "若藻", weapon_level=0, ue_tier=0)
check("P0-3 若藻无专武仍保留爱用品", wakamo_nw["build"]["favorite_item"], True)
check("P0-3 若藻无专武 weapon_level=0", wakamo_nw["build"]["weapon_level"], 0)
check("P0-3 若藻无专武 ue_tier=0", wakamo_nw["build"]["ue_tier"], 0)

# P0-4: query_ba_stats 含 bond_level / mode 且 docstring 与实际一致
sig_stats = inspect.signature(main.BAWikiPlugin.query_ba_stats)
doc_stats = main.BAWikiPlugin.query_ba_stats.__doc__ or ""
check("P0-4 query_ba_stats 含 bond_level 参数", "bond_level" in sig_stats.parameters)
check("P0-4 query_ba_stats 含 mode 参数", "mode" in sig_stats.parameters)
check("P0-4 docstring 不再写不含潜在能力", "不含潜在能力" not in doc_stats)
check("P0-4 docstring 说明局外与局内", "局外" in doc_stats and "局内" in doc_stats)
check("P0-4 docstring 默认满配口径一致", "T10/T10/T10" in doc_stats and "武器60" in doc_stats)

# P0-5: query_ba_player 好友码说明修正且支持 server/refresh
sig_player = inspect.signature(main.BAWikiPlugin.query_ba_player)
doc_player = main.BAWikiPlugin.query_ba_player.__doc__ or ""
check("P0-5 query_ba_player 含 server 参数", "server" in sig_player.parameters)
check("P0-5 query_ba_player 含 refresh 参数", "refresh" in sig_player.parameters)
check("P0-5 docstring 说明字母数字串而非纯数字", "字母数字串" in doc_player and "8~9 位" not in doc_player)
player_tool = next(t for t in bound if t.name == "query_ba_player")
empty_player = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="")))
check("P0-5 空好友码提示字母数字串", "字母数字串" in (empty_player.get("ask_user") or ""))

# ---------------------------------------------------------------- 3. SchaleDB .min.json + 10 表 + mtime 缓存
section("3) SchaleDB .min.json / 10 表 / ETag / mtime 热缓存")
check("SchaleDB 使用 students.min.json", schale.BASE.endswith("students.min.json"))
st = schale.students(DATA_DIR)
nm = schale.names(DATA_DIR)
check("students 非空", len(st) > 200)
check("names 覆盖所有学生", sorted(nm.keys()), sorted(st.keys()))
check("zh 名存在", all((v or {}).get("zh") for v in nm.values()))

# 验证 10 个按需读接口
check("equipment 非空", len(schale.equipment(DATA_DIR)) > 50)
check("items 非空", len(schale.items(DATA_DIR)) > 100)
check("furniture 非空", len(schale.furniture(DATA_DIR)) > 100)
check("stages 非空", len(schale.stages(DATA_DIR)) > 100)
check("summons 非空", len(schale.summons(DATA_DIR)) > 10)
check("raids 含 Raid", bool(schale.raids(DATA_DIR).get("Raid")))
check("localization 非空", bool(schale.localization(DATA_DIR)))
check("config 含 Regions", bool(schale.config(DATA_DIR).get("Regions")))

# mtime 内存缓存热查询延迟基准
_ = schale.students(DATA_DIR)
t_hot0 = time.perf_counter()
for _ in range(100):
    schale.students(DATA_DIR)
hot_ms = (time.perf_counter() - t_hot0) * 1000 / 100.0
print(f"   [bench] schaledb.students 热缓存均值: {hot_ms:.4f} ms/call")
check("schaledb 热缓存均值 < 2ms", hot_ms < 2.0)

calls = []
real_download = schale._download


def _counting(url, etag=None):
    calls.append(url)
    return real_download(url, etag)


schale._download = _counting
try:
    m1 = os.path.getmtime(os.path.join(DATA_DIR, schale.STUDENTS_FILE))
    schale.students(DATA_DIR)
    schale.names(DATA_DIR)
    m2 = os.path.getmtime(os.path.join(DATA_DIR, schale.STUDENTS_FILE))
finally:
    schale._download = real_download
check("未到期不探测上游", calls, [])
check("未到期不动文件", m1, m2)

# ETag 变了要更新 + _rebuild_names 复用 students_zh.json 不重复下载 zh
tmp_dir = os.path.join(H.DATA_ROOT, "etag-test")
shutil.rmtree(tmp_dir, ignore_errors=True)
shutil.copytree(DATA_DIR, tmp_dir)
meta_path = os.path.join(tmp_dir, schale.META_FILE)
meta = json.load(open(meta_path, encoding="utf-8"))
meta["checked_at"] = 0
json.dump(meta, open(meta_path, "w", encoding="utf-8"), ensure_ascii=False)

fake_students = {"999999": {"Id": 999999, "Name": "测试新生", "DevName": "TEST01",
                            "IsReleased": [True, True, True]}}
dl_urls = []


def _fake_download(url, etag=None):
    dl_urls.append(url)
    if url == schale.BASE.format(lang=schale.PRIMARY_LANG):
        return 200, json.dumps(fake_students, ensure_ascii=False).encode(), "etag-2"
    return 200, json.dumps({"999999": {"Id": 999999, "Name": "测试新生"}}).encode(), None


schale._download = _fake_download
try:
    changed = schale.refresh(tmp_dir)
    replaced = list(schale.students(tmp_dir))
    rebuilt = (schale.names(tmp_dir).get("999999") or {}).get("zh")
finally:
    schale._download = real_download
    shutil.rmtree(tmp_dir, ignore_errors=True)
check("ETag 变了要更新数据", changed, True)
check("数据已替换（mtime 缓存自动失效）", replaced, ["999999"])
check("名称表跟着重建", rebuilt, "测试新生")
check("_rebuild_names 不重复下载 zh", dl_urls.count(schale.BASE.format(lang=schale.PRIMARY_LANG)), 1)

# ---------------------------------------------------------------- 4. kivo
section("4) kivo 扩展字段与 mtime 缓存")
check("kivo 分页 page_size=100", kivo.PAGE_SIZE, 100)
recs = kivo.records(DATA_DIR)
check("kivo 缓存文件存在", os.path.exists(kivo.cache_path(DATA_DIR)))
check("kivo 记录数 > 400", len(recs) > 400)
by_dev = kivo.by_devname(DATA_DIR)
entry = by_dev.get("CH0252") or {}
check("CH0252 通用中文", entry.get("zh"), "纺")
check("CH0252 国服译名", entry.get("cn"), "纺")
check("CH0252 国际服繁中", entry.get("tw"), "紬")
check("CH0252 日文", entry.get("jp"), "ツムギ")
check("CH0252 绰号为空", entry.get("nick"), "")
by_id = kivo.by_schale_id(DATA_DIR)
su = schale.students(DATA_DIR)
covered = [sid for sid in su if sid in by_id]
check("kivo 按 SchaleDB Id 全覆盖", len(covered), len(su))
wakamo_kv = by_id.get("10033") or {}
for ext_k in ("birthday", "height", "age", "grade", "hobby", "illustrator",
              "character_voice", "character_voice_cn", "release_date",
              "release_date_cn", "release_date_global", "gift_data", "furniture"):
    check(f"kivo 含扩展字段 {ext_k}", ext_k in wakamo_kv)

# 旧缓存兼容：缺失扩展字段时仍能正常读出默认值
old_kv_dir = os.path.join(H.DATA_ROOT, "kivo-legacy")
shutil.rmtree(old_kv_dir, ignore_errors=True)
os.makedirs(old_kv_dir)
try:
    json.dump(
        {"fetched_at": time.time(), "records": [{"id": 1, "given_name": "测试", "character_datas": [{"character_id": 10033, "dev_name": "CH0001"}]}]},
        open(os.path.join(old_kv_dir, kivo.CACHE_FILE), "w", encoding="utf-8"),
        ensure_ascii=False,
    )
    leg_map = kivo.by_schale_id(old_kv_dir, refresh=False)
    check("kivo 兼容旧缓存缺失扩展字段", leg_map.get("10033", {}).get("gift_data"), [])
finally:
    shutil.rmtree(old_kv_dir, ignore_errors=True)

# ---------------------------------------------------------------- 5. T4 解析
section("5) 名字解析 / bases 缓存 / ID 索引 / kivo 别名目标")
bundle_all = dir_mod.load_all(DATA_DIR)
check("load_all 缓存了 bases", isinstance(bundle_all.get("bases"), dict) and len(bundle_all["bases"]) > 100)
check("学生 ID 直接索引入 index", any(src == "id" for _sid, src, _a in bundle_all["index"].get("10033", [])))

HITS = [
    ("若藻", 10033), ("Wakamo", 10033), ("ワカモ", 10033), ("わかも", 10033),
    ("와카모", 10033), ("10033", 10033),
    ("阿露", 10000), ("爱露", 10000), ("亞瑠", 10000), ("Aru", 10000),
    ("アル", 10000), ("아루", 10000),
    ("椎名纺", 10152), ("ツムギ", 10152), ("紬", 10152), ("Tsumugi", 10152),
    ("星野", 10005), ("白子", 10010), ("アリス", 10015),
    ("泳装星野", 10045), ("星野泳装", 10045), ("泳裝星野", 10045),
    ("水着星野", 10045), ("ホシノ水着", 10045),
    ("水星野", 10045),
    ("大叔", 10005), ("社长", 10000), ("春露", 10031),
    ("CH0252", 10152), ("ch0252", 10152),
]
for kw, want_id in HITS:
    res = dir_mod.resolve(DATA_DIR, kw)
    got = int(res["matches"][0]["id"]) if res.get("ok") else res.get("kind")
    check("命中 %s" % kw, got, want_id)

VARIANT = dir_mod.resolve(DATA_DIR, "星野水")
check("星野水 走候选", VARIANT.get("kind"), "variant")
check("星野水 候选内容", VARIANT.get("suggest"), ["星野（泳装）", "星野（临战）", "星野"])

teacher = dir_mod.resolve(DATA_DIR, "星野老师")
check("星野老师 给候选", teacher.get("kind"), "variant")

for kw in ("若澡", "星也"):
    res = dir_mod.resolve(DATA_DIR, kw)
    check("拼写 %s 走 typo" % kw, res.get("kind"), "typo")
    check("拼写 %s 有候选" % kw, bool(res.get("suggest")))

# 老文件 nicknames.json 仍然兼容
legacy_dir = os.path.join(H.DATA_ROOT, "alias-legacy")
shutil.rmtree(legacy_dir, ignore_errors=True)
os.makedirs(legacy_dir, exist_ok=True)
try:
    json.dump({"藻哥": "若藻"}, open(os.path.join(legacy_dir, "nicknames.json"), "w",
                                     encoding="utf-8"), ensure_ascii=False)
    check("兼容老 nicknames.json", dir_mod.load_aliases(legacy_dir).get("藻哥"), "若藻")
finally:
    shutil.rmtree(legacy_dir, ignore_errors=True)

# 不再引用已废弃的数据文件
code = ""
for root, _dirs, files in os.walk(H.PLUGIN_SRC):
    _dirs[:] = [d for d in _dirs if d not in H.PLUGIN_IGNORE_DIRS]
    if "__pycache__" in root:
        continue
    for f in files:
        if f.endswith(".py"):
            code += open(os.path.join(root, f), encoding="utf-8").read()
check("不再引用 variants.json", "variants.json" in code, False)
check("不再引用 names_kivo.json", "names_kivo.json" in code, False)

# 用户别名表 aliases.json（含 kivo 绰号作为目标值）
alias_path = os.path.join(DATA_DIR, dir_mod.ALIAS_FILE)
json.dump({"_说明": "自检用", "藻哥": "若藻", "错名": "查无此人", "石头": "10007", "便利屋老板": "社长"},
          open(alias_path, "w", encoding="utf-8"), ensure_ascii=False)
dir_mod.invalidate(DATA_DIR)
check("用户别名命中", dir_mod.resolve(DATA_DIR, "藻哥").get("matches", [{}])[0].get("id"), "10033")
check("用户别名可用 ID", dir_mod.resolve(DATA_DIR, "石头").get("matches", [{}])[0].get("id"), "10007")
check("用户别名可用 kivo 绰号做目标", dir_mod.resolve(DATA_DIR, "便利屋老板").get("matches", [{}])[0].get("id"), "10000")
check("坏别名不影响查询", dir_mod.resolve(DATA_DIR, "错名").get("kind"), "typo")

# ---------------------------------------------------------------- 6. T4 显示
section("6) 显示策略")
DISPLAY = {
    10000: "爱露",
    10033: "若藻",
    10005: "星野",
    10045: "星野（泳装）",
    10152: "椎名纺（ツムギ）",
}
for cid, want in DISPLAY.items():
    check("显示名 %s" % cid, dir_mod.display_name(DATA_DIR, cid), want)
check("未上线判定", dir_mod.load_all(DATA_DIR)["profiles"]["10152"]["released_cn"], False)

# ---------------------------------------------------------------- 7. Arona API + /ba 端到端
section("7) Arona 新接口（8服/5类助战/好友数上限/总力战/大决战/好友码）与 /ba 分支")

# 7a. 8 服解析零残留 + 英文角色名边界保护
SRV_CASES = [
    ("官服 若藻", ("若藻", 1)),
    ("国服 若藻", ("若藻", 1)),
    ("B服 若藻", ("若藻", 2)),
    ("日服 若藻", ("若藻", 3)),
    ("全球服 若藻", ("若藻", 5)),
    ("国际服 若藻", ("若藻", 5)),
    ("港澳台 若藻", ("若藻", 6)),
    ("韩服 若藻", ("若藻", 7)),
    ("亚服 若藻", ("若藻", 8)),
    ("北美服 若藻", ("若藻", 9)),
    ("Kanna", ("Kanna", None)),
    ("Hina", ("Hina", None)),
]
for raw_s, want_s in SRV_CASES:
    check(f"extract_server({raw_s!r})", arona_mod.extract_server(raw_s), want_s)

# 7b. 5 类助战枚举精确校准与提取
check("ASSIST_TYPE_LABEL 含 5 类精确枚举", arona_mod.ASSIST_TYPE_LABEL,
      {2: "总力战", 15: "战术考试", 24: "无限制决战", 11: "占领战", 0: "全部"})
ATYPE_CASES = [
    ("若藻 总力战", ("若藻", 2)),
    ("若藻 大决战", ("若藻", 2)),
    ("若藻 战术考试", ("若藻", 15)),
    ("若藻 演习", ("若藻", 15)),
    ("若藻 无限制决战", ("若藻", 24)),
    ("若藻 制约解除", ("若藻", 24)),
    ("若藻 占领战", ("若藻", 11)),
    ("若藻 全部", ("若藻", 0)),
    ("若藻 5星", ("若藻 5星", None)),
]
for raw_t, want_t in ATYPE_CASES:
    check(f"extract_assist_type({raw_t!r})", arona_mod.extract_assist_type(raw_t), want_t)

# 7c. Arona 底层请求契约（_post 打桩，不发真实网络请求）
POST_LOG = []
orig_arona_post = arona_mod._post


def _mock_arona_post(path, body, data_dir=None, *, use_cache=True):
    POST_LOG.append((path, dict(body), use_cache))
    if path == "/api/friends/findRank":
        return {"code": 200, "data": {"nickname": "测试老师", "friendCode": body["friend"], "level": 90, "maxFavorRank": 50}}
    if path in ("/api/friends/find", "/api/friends/refresh"):
        return {"code": 200, "data": {
            "nickname": "测试老师", "friendCode": body["friend"], "level": 90,
            "clanName": "夏莱", "friendCount": 38, "maxFavorRank": 50,
            "assistInfoList": [{"uniqueId": 10033, "starGrade": 5, "level": 90, "echelonType": 2}],
        }}
    if path == "/api/friends/assist_query":
        return {"code": 200, "data": {
            "totalData": 12, "totalPages": 2, "page": body.get("page", 1), "size": body.get("size", 10),
            "records": [{
                "nickname": "大佬甲", "friendCode": "alhu4mb", "friendCount": 39,
                "level": 90, "comment": "欢迎加好友",
                "assistInfoList": [{"uniqueId": 10033, "starGrade": 5, "level": 90,
                                    "weaponStarGrade": 3, "exSkillLevel": 5, "echelonType": 24}],
            }],
        }}
    if path == "/api/season/list":
        return {"code": 200, "data": [
            {"season": 77, "boss": "霍德", "bossId": 7, "map": {"value": "市街"},
             "startTime": "2099-05-01 04:00", "endTime": "2099-05-08 04:00"},
            {"season": 76, "boss": "格武拉", "bossId": 12, "map": {"value": "室外"},
             "startTime": "2026-01-01 04:00", "endTime": "2026-01-08 04:00"},
        ]}
    if path == "/api/v2/rank/list_top":
        return {"code": 200, "data": [
            {"rank": 20000, "bestRankingPoint": 26382466, "hard": "INS", "battleTime": "13:24.966"},
            {"rank": 120000, "bestRankingPoint": 15000000, "hard": "EX", "battleTime": "03:10.000"},
        ]}
    if path == "/api/v2/rank/list_by_last_rank":
        return {"code": 200, "data": [
            {"rank": 1, "bestRankingPoint": 53705066, "hard": "LU", "battleTime": "03:58.866",
             "labelInfo": [{"dataType": 1, "tryNumber": 0}]},
            {"rank": 700, "bestRankingPoint": 50394411, "hard": "LU", "battleTime": "23:08.399",
             "labelInfo": [{"dataType": 0, "tryNumber": 0}]},
            {"rank": 701, "bestRankingPoint": 40000000, "hard": "TM", "battleTime": "04:00.000",
             "labelInfo": [{"dataType": 1, "tryNumber": 0}]},
            {"rank": 5875, "bestRankingPoint": 38000000, "hard": "TM", "battleTime": "12:00.000",
             "labelInfo": [{"dataType": 0, "tryNumber": 0}]},
        ]}
    if path == "/api/v2/rank/list_1":
        return {"code": 200, "data": {"76": {
            "rank": 1, "nickname": "榜首玩家", "bestRankingPoint": 53705066,
            "level": 90, "hard": "LU", "battleTime": "03:58.866", "tier": 4,
            "tryNumberInfos": [{"tryNumber": 1,
                                "mainCharacters": [{"uniqueId": 10033, "isAssist": False}],
                                "supportCharacters": [{"uniqueId": 20015, "isAssist": True}]}],
        }}}
    if path == "/api/season/eliminate_raid_season_list":
        return {"code": 200, "data": [{
            "season": 22, "seasonName": "大蛇", "startTime": "2026-01-01 04:00", "endTime": "2026-01-08 04:00",
            "bossInfo": [{"groupIndex": 0, "name": "大蛇", "armorType": 0, "maxDifficulty": 6, "map": {"value": "室外"}}],
        }]}
    if path == "/api/eliminate_raid_rank/list_1":
        return {"code": 200, "data": {"22": {
            "rank": 1, "nickname": "决战榜首", "bestRankingPoint": 78900000, "level": 90,
            "tryNumberInfos": [{"bossGroupIndex": 0, "bestRankingPoint": 26300000,
                                "tryNumberInfos": [{"tryNumber": 1,
                                                    "mainCharacters": [{"uniqueId": 10033, "isAssist": False}],
                                                    "supportCharacters": []}]}],
        }}}
    if path == "/api/eliminate_raid_rank/list_top":
        return {"code": 200, "data": [{"rank": 20000, "bestRankingPoint": 75000000, "hard": "", "battleTime": "00:00"}]}
    raise RuntimeError(f"unexpected mock path: {path}")


arona_mod._post = _mock_arona_post
arona_mod.clear_cache()
try:
    pr = arona_mod.player_rank("alhu4mb", server=2)
    check("friends/findRank 必带 server", POST_LOG[-1][0:2], ("/api/friends/findRank", {"server": 2, "friend": "alhu4mb"}))
    check("player_rank 返回 profile", (pr.get("profile") or {}).get("nickname"), "测试老师")

    rf = arona_mod.refresh_friend("alhu4mb", server=1)
    check("friends/refresh 必带 server 且跳过缓存", POST_LOG[-1],
          ("/api/friends/refresh", {"server": 1, "friend": "alhu4mb", "assistType": 0}, False))
    check("refresh_friend 标记 refreshed=True", rf.get("refreshed"), True)

    ap_lim = arona_mod.assist_players(1, 10033, 1, 10, max_friend_count=45, echelon_type=24)
    check("assist_players 传 friend=45 与 assistType=24",
          (POST_LOG[-1][1].get("friend"), POST_LOG[-1][1].get("assistType")), (45, 24))
    check("assist_players 回显 assist_type_label", ap_lim.get("assist_type_label"), "无限制决战")
    check("assist_players 回显 friend_count", ap_lim["players"][0].get("friend_count"), 39)

    ap_unlim = arona_mod.assist_players(1, 10033, 1, 10, max_friend_count=0, echelon_type=0)
    check("assist_players 好友不限自动传 friend=99", POST_LOG[-1][1].get("friend"), 99)
    check("assist_players 好友不限不入 filters", "max_friend_count" in ap_unlim["filters"], False)

    rs = arona_mod.raid_summary(1)
    check("raid_summary 跳过未来期选 S76", rs.get("season"), 76)
    check("raid_summary 附下期预告 S77", (rs.get("next_season") or {}).get("season"), 77)
    check("raid_summary 档线数量", len(rs.get("tier_lines") or []), 2)
    check("raid_summary LU 通关人数=700", rs["difficulties"][0]["count"], 700)
    check("raid_summary TM 通关人数=5175", rs["difficulties"][1]["count"], 5175)
    check("raid_summary 总参与人数=5875", rs.get("total_players"), 5875)
    check("raid_summary 榜首配队", rs["players"][0]["nickname"], "榜首玩家")

    rp = arona_mod.rank_players(1)
    check("rank_players 附大决战档线 tier_lines", len(rp.get("tier_lines") or []), 1)
    check("rank_players 档线分数", rp["tier_lines"][0]["score"], 75000000)

    # 缓存容量上限 256 校验（arona + bilibili）
    for i in range(270):
        arona_mod._cache_set(arona_mod._cache, f"k{i}", i, 300, arona_mod._CACHE_MAX)
    check("arona _cache 容量上限 <= 256", len(arona_mod._cache) <= 256)
    bili_mod._CACHE.clear()
    now_ts = time.time()
    for i in range(270):
        bili_mod._CACHE[f"b{i}"] = (now_ts + i * 0.001, [])
    bili_mod._prune_cache(now_ts + 1.0)
    check("bilibili _CACHE 容量上限 <= 256", len(bili_mod._CACHE) <= 256)
    bili_mod._CACHE.clear()
finally:
    arona_mod._post = orig_arona_post
    arona_mod.clear_cache()

# 7d. /ba 端到端分支（上游方法打桩）
CALLS = []
orig_assist = arona_mod.assist_players
orig_rank = arona_mod.rank_players
orig_raid_summary = arona_mod.raid_summary
orig_player_detail = arona_mod.player_detail
orig_player_rank = arona_mod.player_rank
orig_refresh_friend = arona_mod.refresh_friend
orig_bili_search = bili_mod.search


def fake_assist(server=1, student_id=None, page=1, size=10, min_star=None, min_level=None,
                min_weapon_star=None, min_ex_level=None, data_dir=None,
                max_friend_count=None, min_weapon_level=None, echelon_type=None, sort=None):
    CALLS.append(("assist", server, student_id, page, size, min_star, min_level,
                  min_weapon_star, min_ex_level, max_friend_count, echelon_type))
    et_eff = 0 if echelon_type is None else int(echelon_type)
    et_lbl = arona_mod.ASSIST_TYPE_LABEL.get(et_eff, "全部")
    flts = {k: v for k, v in {
        "min_star": min_star, "min_level": min_level,
        "min_weapon_star": min_weapon_star, "min_ex_level": min_ex_level,
        "max_friend_count": max_friend_count,
    }.items() if v}
    if echelon_type is not None:
        flts["assist_type"] = et_eff
        flts["assist_type_label"] = et_lbl
    return {
        "ok": True, "server": arona_mod.SERVER_NAME.get(server, "国服"),
        "student_id": student_id, "assist_type": et_eff, "assist_type_label": et_lbl,
        "filters": flts, "total_players": 168, "total_pages": 17, "page": page, "size": size,
        "players": [{"nickname": "甲", "friend_code": "abcd123", "friend_count": 39, "comment": "常挂满配",
                     "student": {"star": 5, "level": 90, "weapon_star": 2, "ex_skill": 5,
                                 "echelon_type": et_eff or 2,
                                 "echelon_label": arona_mod.ECHELON_LABEL.get(et_eff or 2, "总力战")}}],
        "attribution": "数据来源：什亭之匣 https://arona.icu",
    }


def fake_rank(server=1, season=None, tier=1, top=3, data_dir=None):
    CALLS.append(("rank", server, season, tier, top))
    return {
        "ok": True, "server": arona_mod.SERVER_NAME.get(server, "国服"), "season": season or 21,
        "season_range": "2026-10-01 04:00 ~ 2026-10-08 04:00",
        "boss_info": [{"group": 0, "armor": "红甲", "max_difficulty_label": "INS"},
                      {"group": 1, "armor": "紫甲", "max_difficulty_label": "TM"}],
        "tier_lines": [{"tier": 1, "label": "一档", "rank": 20000, "score": 75000000, "hard": "", "battle_time": ""}],
        "players": [{"rank": 1, "nickname": "玩家一", "score": 123456, "teams": {
            0: {"characters": [{"id": 10033, "borrowed": False}],
                "support": [{"id": 10020, "borrowed": True}]}}}],
        "attribution": "数据来源：什亭之匣 https://arona.icu",
    }


def fake_raid_summary(server=1, season=None, tier=1, top=3, data_dir=None):
    CALLS.append(("raid_summary", server, season, tier, top))
    return {
        "ok": True, "server": arona_mod.SERVER_NAME.get(server, "国服"), "server_id": server,
        "season": season or 76, "boss": "格武拉", "map": "室外", "status": "ongoing",
        "season_range": "2026-10-01 04:00 ~ 2026-10-08 04:00",
        "next_season": {"season": 77, "boss": "霍德", "map": "市街", "season_range": "2026-10-15 ~ 2026-10-22"},
        "tier_lines": [{"tier": 1, "label": "一档", "rank": 20000, "score": 26382466, "hard": "INS", "battle_time": "13:24.966"}],
        "total_players": 5875,
        "difficulties": [{"hard": "LU", "count": 700, "max_score": 53705066, "min_score": 50394411}],
        "players": [{"rank": 1, "nickname": "总力榜首", "score": 53705066, "hard": "LU", "battle_time": "03:58.866",
                     "tries": [{"try": 1, "characters": [{"id": 10033, "borrowed": False}], "support": []}]}],
        "notice": None, "attribution": "数据来源：什亭之匣 https://arona.icu",
    }


def fake_player_detail(code, server=1, data_dir=None):
    CALLS.append(("player_detail", code, server))
    return {
        "ok": True, "server": arona_mod.SERVER_NAME.get(server, "国服"), "server_id": server,
        "friend_code": code,
        "profile": {"nickname": "玩家丙", "friend_code": code, "level": 90, "clan_name": "夏莱", "friend_count": 38},
        "assists": [{"id": 10033, "star": 5, "level": 90, "weapon_star": 3, "echelon_label": "总力战"}],
        "data": {}, "attribution": "数据来源：什亭之匣 https://arona.icu",
    }


def fake_player_rank(code, server=1, data_dir=None):
    CALLS.append(("player_rank", code, server))
    return {
        "ok": True, "server": arona_mod.SERVER_NAME.get(server, "国服"), "friend_code": code,
        "profile": {"nickname": "玩家丙", "friend_code": code, "level": 90},
        "data": {"rank": 123, "bestRankingPoint": 26000000},
        "attribution": "数据来源：什亭之匣 https://arona.icu",
    }


def fake_refresh_friend(code, server=1, data_dir=None, assist_type=0):
    CALLS.append(("refresh_friend", code, server))
    res = fake_player_detail(code, server, data_dir)
    res["refreshed"] = True
    return res


def fake_search(keyword, limit=5):
    CALLS.append(("bili", keyword, limit))
    return {"ok": True, "keyword": keyword, "videos": [
        {"title": "视频甲", "url": "https://www.bilibili.com/video/BV1", "play": "1.2万",
         "date": "2026-10-01"}]}


arona_mod.assist_players = fake_assist
arona_mod.rank_players = fake_rank
arona_mod.raid_summary = fake_raid_summary
arona_mod.player_detail = fake_player_detail
arona_mod.player_rank = fake_player_rank
arona_mod.refresh_friend = fake_refresh_friend
bili_mod.search = fake_search
_orig_inst_review_kick = inst._kick_review_sync
inst._kick_review_sync = lambda: None  # 离线回归，不在后台真的抓 gamekee 整站


def run_ba(msg, umo="umo-test"):
    return asyncio.run(H.run_ba(inst, msg, umo))


try:
    out = run_ba("")
    check("空指令给用法", "用法：/ba <角色> [槽位] [等级]" in out[0])

    out = run_ba("若藻")
    check("技能概览含槽位", "· EX技能：" in out[0])

    out = run_ba("若藻 ns")
    check("NS 有数值", "194%" in out[0] and "369%" in out[0])
    check("NS 标题", "普通技能(NS)" in out[0])

    out = run_ba("Swimsuit Hoshino ex")
    check("带空格英文名 + 槽位命中泳装星野", "星野（泳装）" in out[0] and "EX技能" in out[0])

    out = run_ba("椎名纺")
    check("未上线学生也能查", out[0].startswith("椎名纺（ツムギ）"))

    out = run_ba("若澡")
    check("错字提示", out[0].startswith("没查到：") and "你是不是想找：" in out[0])

    out = run_ba("借")
    check("借的用法", "用法：/ba 借 <学生>" in out[0])

    # 缺失玩法类型 -> 主动追问 1~5 -> 下一条回复 "3" 接续查询并写入翻页状态
    out_ask = run_ba("借 若藻 5星 Lv90 专2 EX5", umo="umo-ask")
    check("助战缺玩法触发追问", "你要借哪种玩法的「若藻」助战" in out_ask[0] and "3. 无限制决战" in out_ask[0])
    check("追问后写入 _pending_assist", inst._pending_assist_get("umo-ask") is not None)

    ev_reply = asyncio.run(H.run_fuzzy(inst, "3", umo="umo-ask", is_group=True, wake=False))
    check("回复 3 接续查询成功", bool(ev_reply.results) and "国服「若藻」无限制决战助战" in ev_reply.results[0])
    check("回复 3 截断 LLM", ev_reply.is_stopped(), True)
    check("回复 3 回显默认好友≤45", "好友≤45" in ev_reply.results[0] and "好友 39/50" in ev_reply.results[0])
    check("回复 3 上游参数含默认好友45与类型24", CALLS[-1], ("assist", 1, 10033, 1, 10, 5, 90, 2, 5, 45, 24))

    out_p2 = run_ba("下页", umo="umo-ask")
    check("翻页到第 2 页且保持类型与好友数",
          "第 2/17 页" in out_p2[0] and CALLS[-1] == ("assist", 1, 10033, 2, 10, 5, 90, 2, 5, 45, 24))
    check("新会话没状态", "没有可翻页的查询" in run_ba("下页", umo="umo-other")[0])
    check("上页回第 1 页", "第 1/17 页" in run_ba("上页", umo="umo-ask")[0])

    # 直接带玩法 + 自定义好友数上限（<=40 / <40 / 好友不限）
    out_at = run_ba("借 若藻 全球服 总力战 好友<=40", umo="umo-f1")
    check("借：全球服+总力战+好友<=40", "国际服「若藻」总力战助战" in out_at[0] and CALLS[-1][1] == 5 and CALLS[-1][9] == 40 and CALLS[-1][10] == 2)
    out_lt = run_ba("借 若藻 全部 好友<40", umo="umo-f2")
    check("借：好友<40 转成 39", CALLS[-1][9] == 39 and CALLS[-1][10] == 0 and "全部助战" in out_lt[0])
    out_un = run_ba("借 若藻 占领战 好友不限", umo="umo-f3")
    check("借：好友不限为 None", CALLS[-1][9] is None and CALLS[-1][10] == 11 and "占领战助战" in out_un[0])

    # 关闭 ask_type_if_missing -> 默认直接按总力战查询
    inst.config = {"assist": {"ask_type_if_missing": False, "default_max_friends": 35}}
    out_noask = run_ba("借 若藻", umo="umo-noask")
    check("关闭追问直查默认总力战+配置好友35",
          "总力战助战" in out_noask[0] and CALLS[-1][9] == 35 and CALLS[-1][10] == 2)
    inst.config = {}

    out = run_ba("总力战 B服 76")
    check("总力战抬头+Boss", "B服 总力战 season 76 · 格武拉" in out[0])
    check("总力战含档线与LU人数", "【档线】" in out[0] and "LU：700 人" in out[0] and "下期预告" in out[0])

    out = run_ba("大决战 B服 22 二档")
    check("大决战解析B服/22期/二档", CALLS[-1], ("rank", 2, 22, 20001, 3))
    check("大决战展示档线", "【档线】" in out[0] and "75,000,000" in out[0])
    check("大决战护甲+上限", "红甲（上限 INS）" in out[0])
    check("大决战借人标记", "(借)" in out[0] and "后排：" in out[0])
    check("大决战来源行", "数据来源：什亭之匣 https://arona.icu" in out[0])

    out = run_ba("查玩家 alhu4mb B服")
    check("查玩家调用 B服", ("player_detail", "alhu4mb", 2) in CALLS and ("player_rank", "alhu4mb", 2) in CALLS)
    check("查玩家输出档案与助战", "玩家「玩家丙」" in out[0] and "若藻" in out[0])

    out = run_ba("刷新好友码 alhu4mb 官服")
    check("刷新好友码输出刷新标记", "已强制刷新" in out[0] and ("refresh_friend", "alhu4mb", 1) in CALLS)

    out = run_ba("攻略 国服 大决战 大蛇")
    check("攻略标题", "B 站「国服 大决战 大蛇」相关视频：" in out[0])
    check("攻略链接", "https://www.bilibili.com/video/BV1" in out[0])

    # ---------------------------------------------------------------- 8. 工具调用
    section("8) 工具调用（绑定后）")
    skill_tool = next(t for t in bound if t.name == "query_ba_skill")
    payload = json.loads(asyncio.run(H.call_tool(skill_tool, "x", student="爱露", skill="ns")))
    check("工具 ok", payload.get("ok"), True)
    check("工具 name 用显示名", payload.get("name"), "爱露")
    check("工具槽位", payload.get("skill", {}).get("slot_cn"), "普通技能(NS)")
    check("aliases：SchaleDB zh 标注为通用中文", payload.get("aliases", {}).get("通用中文"), "阿露")
    check("aliases：国服译名来自 kivo", payload.get("aliases", {}).get("国服"), "爱露")

    assist_tool = next(t for t in bound if t.name == "query_ba_assist")
    clar = json.loads(asyncio.run(H.call_tool(assist_tool, "x", student="水星野", server="国服")))
    check("助战工具缺 assist_type 返回 need_clarification", clar.get("ok") is False and clar.get("need_clarification") is True)
    check("助战工具追问文案完整", "总力战" in (clar.get("ask_user") or "") and "无限制决战" in (clar.get("ask_user") or ""))

    res = json.loads(asyncio.run(H.call_tool(assist_tool, "x", student="水星野", server="国服", assist_type="无限制决战")))
    check("助战工具带 assist_type 成功", res.get("ok"), True)
    check("助战工具用显示名", res.get("student_name"), "星野（泳装）")
    check("助战工具透传类型24与默认好友45", CALLS[-1][9] == 45 and CALLS[-1][10] == 24)
    check("助战工具带 rendered", "无限制决战助战" in res.get("rendered", ""))

    ta_tool = next(t for t in bound if t.name == "query_ba_total_assault")
    ta_res = json.loads(asyncio.run(H.call_tool(ta_tool, "x", server="国服")))
    check("总力战工具 ok 且带 rendered", ta_res.get("ok") is True and "格武拉" in ta_res.get("rendered", ""))

    pl_res = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="alhu4mb", server="B服", refresh=True)))
    check("玩家工具 refresh=True 成功", pl_res.get("ok") is True and pl_res.get("refreshed") is True)

    stats_tool = next(t for t in bound if t.name == "query_ba_stats")
    st_res = json.loads(asyncio.run(H.call_tool(stats_tool, "x", student="若藻", bond_level=20, mode="both")))
    check("面板工具含 lobby/battle/diff", "lobby" in st_res and "battle" in st_res and "diff" in st_res)
    check("面板工具透传 bond_level=20", st_res["build"]["bond_level"], 20)

    # ---------------------------------------------------------------- 9) 面板算法与局外/局内严格分离
    section("9) 面板算法与局外/局内严格分离（compute_split）")
    check("等级 90 曲线系数", stats_mod.level_scale(90), 0.899)
    check("等级 1 曲线系数", stats_mod.level_scale(1), 0.0)
    check("曲线四舍五入到 4 位", stats_mod.level_scale(50), 0.4949)
    check("1 级取 stat1", stats_mod.interpolate(2907, 48600, 1, 1.0), 2907)
    check("90 级插值 + 星级", stats_mod.interpolate(2907, 48600, 90, stats_mod.star_multiplier("MaxHP", 3)), 49264)
    check("5★ 生命系数", stats_mod.star_multiplier("MaxHP", 5), 1.35)
    check("5★ 攻击系数", round(stats_mod.star_multiplier("AttackPower", 5), 4), 1.53)
    check("防御不吃星级", stats_mod.star_multiplier("DefensePower", 5), 1.0)

    REC = {"MaxHP1": 1000, "MaxHP100": 10000, "AttackPower1": 100, "AttackPower100": 1000,
           "DefensePower1": 50, "DefensePower100": 500, "HealPower1": 80, "HealPower100": 800,
           "CriticalDamageRate": 20000, "RegenCost": 700,
           "FavorStatType": ["MaxHP", "AttackPower"],
           "FavorStatValue": [[3, 0], [5, 0], [7, 48], [9, 58], [2, 10], [3, 15], [6, 25]]}

    check("能力解放 90 级前不生效", stats_mod.potential_bonus(REC, "MaxHP", 89, 25), 0)
    check("能力解放 90 级生效", stats_mod.potential_bonus(REC, "MaxHP", 90, 25), 455)
    check("能力解放 0 级为 0", stats_mod.potential_bonus(REC, "MaxHP", 90, 0), 0)
    check("好感上限随星级 1★=10", stats_mod.BOND_MAX_BY_STAR[0], 10)
    check("好感上限随星级 5★=50", stats_mod.BOND_MAX_BY_STAR[4], 50)
    check("装备槽解锁等级", stats_mod.EQUIP_UNLOCK_LEVEL, (0, 15, 35))
    check("专1 武器上限 30", stats_mod.WEAPON_CAP_BY_TIER[1], 30)
    check("专4 武器上限 60", stats_mod.WEAPON_CAP_BY_TIER[4], 60)
    check("等级反推阶位 30", stats_mod.weapon_tier_for_level(30), 1)
    check("等级反推阶位 60", stats_mod.weapon_tier_for_level(60), 4)
    check("专2 装 60 级会被夹到 40", stats_mod.clamp_weapon_level(60, 2), (40, 2))
    check("只给 60 级自动推成专4", stats_mod.clamp_weapon_level(60, 0), (60, 4))

    s_basic = stats_mod.from_record(REC, 90, 1)
    check("基础面板生命", s_basic.total("MaxHP"), 9091)
    check("会心伤害默认值", s_basic.total("CriticalDamageRate"), 20000)
    check("COST 回复默认值", s_basic.total("RegenCost"), 700)

    s2 = stats_mod.from_record(REC, 90, 1)
    s2.add_buff("MaxHP_Coefficient", 2000)
    s2.add_buff("AttackPower_Coefficient", 500)
    check("装备百分比：生命", s2.total("MaxHP"), 10909)
    check("装备百分比：攻击", s2.total("AttackPower"), 954)

    s3 = stats_mod.from_record(REC, 90, 1)
    s3.add_buff("MaxHP_Base", 1000)
    check("平坦加成先加后乘", s3.total("MaxHP"), 10091)

    p = stats_mod.compute(REC, {}, level=90, star=1, equip_tiers=[0, 0, 0], ue=False,
                          weapon_level=0, bond_level=0, potential=0)
    check("compute 不装备不专武", p["MaxHP"], 9091)
    check("compute 口径回填", (p["potential"]["MaxHP"], p["bond"]), (0, 0))

    p2 = stats_mod.compute(REC, {}, level=90, star=1, equip_tiers=[0, 0, 0], ue=False,
                           weapon_level=0, bond_level=0,
                           potential={"MaxHP": 0, "AttackPower": 25, "HealPower": 0})
    check("分项能力解放：生命不变", p2["MaxHP"], 9091)
    check("分项能力解放：攻击提升", p2["AttackPower"] > 909, True)
    check("分项能力解放：治愈不变", p2["HealPower"], 727)

    # 真实角色局外 vs 局内面板严格分离校验（若藻 Main + 伊吕波 Support）
    eq_tbl = schale.equipment(DATA_DIR)
    wakamo_split = stats_mod.compute_split(
        su_all["10033"], eq_tbl, level=90, star=5, weapon_level=60, ue_tier=4, students=su_all,
    )
    check("若藻局内攻击 > 局外攻击",
          wakamo_split["battle"]["full"]["AttackPower"] > wakamo_split["lobby"]["full"]["AttackPower"])
    check("若藻局外无专4克制", wakamo_split["lobby"]["full"]["EnhanceMysticRate"], 10000)
    check("若藻局内有专4神秘克制 +10%", wakamo_split["battle"]["full"]["EnhanceMysticRate"], 11000)
    check("若藻局外无专3地形升阶", wakamo_split["lobby"]["terrain"]["Indoor"], "S")
    check("若藻局内专3室内 S→SS", wakamo_split["battle"]["terrain"]["Indoor"], "SS")
    check("若藻 Main 无支援属性", wakamo_split["support_bonus"], {})

    iroha_rec = su_all.get("20016")
    check("找到伊吕波（20016）记录", iroha_rec is not None)
    if iroha_rec:
        iroha_split = stats_mod.compute_split(
            iroha_rec, eq_tbl, level=90, star=5, weapon_level=60, ue_tier=4, students=su_all,
        )
        check("伊吕波 Support 局内攻击 > 局外攻击",
              iroha_split["battle"]["full"]["AttackPower"] > iroha_split["lobby"]["full"]["AttackPower"])
        check("伊吕波 Support 局内不加专4克制率", iroha_split["battle"]["full"]["EnhanceMysticRate"], 10000)
        check("伊吕波支援攻击力严格取局外 10%",
              iroha_split["support_bonus"]["攻击力"],
              int(iroha_split["lobby"]["full"]["AttackPower"] * 0.1 // 1))

    out_both = run_ba("面板 若藻")[0]
    out_lobby = run_ba("局外面板 若藻")[0]
    out_battle = run_ba("局内面板 若藻")[0]
    check("/ba 面板 分块输出局外与局内", "【局外面板" in out_both and "【局内面板" in out_both and "局内变化项" in out_both)
    check("/ba 局外面板 只出局外", "【局外面板" in out_lobby and "【局内面板" not in out_lobby)
    check("/ba 局内面板 只出局内", "【局内面板" in out_battle and "【局外面板" not in out_battle)

    # ---------------------------------------------------------------- 10) 指令参数解析
    section("10) 指令参数解析 / 提示去重")
    kw, opts = cmd_mod.parse_stats_query(
        "爱丽丝（临战） Lv90 5星 专4 武器60 装备10/10/10 能力解放25/25/25 好感150")
    check("参数解析：名字干净", kw, "爱丽丝（临战）")
    check("参数解析：装备分槽", opts.get("equip_tiers"), "10/10/10")
    check("参数解析：能力解放分项", opts.get("potential"), "25/25/25")
    check("参数解析：好感原样保留", opts.get("bond_level"), 150)
    check("参数解析：专精阶位", opts.get("ue_tier"), 4)
    check("参数解析：等级", opts.get("level"), 90)

    kw2, _o = cmd_mod.parse_stats_query("爱丽丝（临战）")
    check("纯名字不被参数正则误吃", kw2, "爱丽丝（临战）")
    kw3, _o3 = cmd_mod.parse_stats_query("临战爱丽丝")
    check("前缀形态词不被误吃", kw3, "临战爱丽丝")

    kwb, optb = cmd_mod.parse_stats_query("爱丽丝（临战） 好感150")
    check("好感三位数能解析", optb.get("bond_level"), 150)

    REC2 = dict(REC)
    REC2["FavorAlts"] = [9001, 9002]
    ALT = {"IsReleased": [True, True, True], "FavorStatType": ["MaxHP", "AttackPower"],
           "FavorStatValue": [[3, 0], [5, 0], [7, 48], [9, 58], [2, 10], [3, 15], [6, 25]]}
    p3 = stats_mod.compute(REC2, {}, level=90, star=3, equip_tiers=[0, 0, 0], ue=False,
                           weapon_level=0, bond_level=50, potential=0,
                           students={9001: ALT, 9002: ALT})
    MINI = {i: {"Category": c, "Tier": 10} for i, c in enumerate(["Hat", "Hairpin", "Watch"])}
    check("默认装备吃满 T10", stats_mod.default_equip_tiers({"Equipment": ["Hat", "Hairpin", "Watch"]}, MINI), [10, 10, 10])
    check("延伸好感版本数", p3["bond_variants"], 2)
    check("延伸好感本体按星级上限", p3["bond"], 20)
    check("延伸好感单份按 50", p3["bond_alt_level"], 50)
    check("延伸好感合计 120", p3["bond_total"], 120)
    FAKE = {"name": "X", "build": {"level": 90, "star": 5, "equipment_tiers": [10, 10, 9],
            "favorite_item": True, "weapon_level": 60, "weapon_cap": 60, "ue_tier": 4,
            "bond_level": 50, "bond_requested": 150,
            "bond_alt_level": 50, "bond_variants": 2, "bond_total": 150,
            "potential": {"MaxHP": 0, "AttackPower": 25, "HealPower": 0}},
            "profile": {}, "stats": {}}
    check("好感口径显示合计", "好感150" in ren_mod.stats_text(FAKE), True)
    msg = ren_mod.skill_not_found("没查到该学生：形态词或叫法不认识", ["爱丽丝（临战）"])
    check("提示只出现一次想找", msg.count("想找"), 1)
    check("提示仍带候选", "爱丽丝（临战）" in msg, True)

    # ---------------------------------------------------------------- 11. 测评卡
    section("11) 测评卡（gamekee 角评，离线假索引 + 8.1 修复项）")
    check("NAME_FIXUPS 补齐 菫->堇", rc.NAME_FIXUPS.get("菫"), "堇")
    check("NAME_FIXUPS 补齐 瞬(小)->瞬（幼女）", rc.NAME_FIXUPS.get("瞬(小)"), "瞬（幼女）")

    CARD_ID = "10096"                     # 康娜（泳装）
    FAKE_CARD = {
        "name": "康娜（泳装）", "raw_name": "康娜(泳装)",
        "note": "泳七「Say-Bing!」活动追加常驻",
        "image": "https://cdnimg-v2.gamekee.com/fake/fake.png",
        "article": 708996, "article_title": "角色评分8.0版 - 瓦尔基里警察学校", "version": 8.0,
    }
    with open(rc.index_path(DATA_DIR), "w", encoding="utf-8") as _f:
        json.dump({"updated": int(time.time()), "source": "test", "attribution": "测评卡：测试数据",
                   "articles": [], "entries": {CARD_ID: FAKE_CARD}}, _f, ensure_ascii=False)

    hit = rc.find(DATA_DIR, "康娜（泳装）")
    check("测评卡：国服译名+形态能命中", hit.get("ok"), True)
    check("测评卡：命中的是同一个角色", hit.get("name"), "康娜（泳装）")
    check("测评卡：带角评版本", hit.get("version"), 8.0)
    check("测评卡：绰号也能找（水局）", rc.find(DATA_DIR, "水局").get("name"), "康娜（泳装）")
    check("测评卡：未覆盖角色如实返回 false", rc.find(DATA_DIR, "若藻").get("ok"), False)
    check("测评卡：未覆盖时给原因", bool(rc.find(DATA_DIR, "若藻").get("reason")), True)

    pic = os.path.join(DATA_DIR, "fake_card.png")
    with open(pic, "wb") as _f:
        _f.write(base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
    _orig_local_image, _orig_kick = rc.local_image, inst._kick_review_sync
    rc.local_image = lambda data_dir, url, force=False: pic
    inst._kick_review_sync = lambda: None
    try:
        ev_card = asyncio.run(H.run_ba_event(inst, "ba 测评 康娜（泳装）"))
        check("测评指令：发了图片", ev_card.images, [pic])
        check("测评指令：跟了一行说明", any("测评卡" in r for r in ev_card.results), True)

        review_tool = next(t for t in bound if t.name == "query_ba_review_card")
        ev_tool = H.FakeEvent("康娜泳装值得抽吗")
        card_payload = json.loads(asyncio.run(review_tool.handler(event=ev_tool, student="康娜（泳装）")))
        check("测评工具：ok", card_payload.get("ok"), True)
        check("测评工具：图片已发出", card_payload.get("sent"), "ok")
        check("测评工具：事件里是 image 组件",
              any(getattr(c, "type", "") == "image" for c in ev_tool.sent), True)
        check("测评工具：带 attribution", bool(card_payload.get("attribution")), True)
        miss_payload = json.loads(asyncio.run(
            review_tool.handler(event=H.FakeEvent("x"), student="若藻")))
        check("测评工具：未覆盖时 ok=false", miss_payload.get("ok"), False)
        check("测评工具：未覆盖时不编结论", "不" in (miss_payload.get("hint") or ""), True)

        inst.config = {"review": {"enable": False}}
        off = asyncio.run(inst._review_card("康娜（泳装）"))
        check("测评卡：配置关闭后不可用", off.get("ok"), False)
        check("测评卡：关闭时的提示", "关闭" in (off.get("reason") or ""), True)
        inst.config = {}
    finally:
        rc.local_image = _orig_local_image
        inst._kick_review_sync = _orig_kick
        for _p in (rc.index_path(DATA_DIR), pic):
            if os.path.exists(_p):
                os.remove(_p)

    # ---------------------------------------------------------------- 12. 泛指令路由与事件拦截
    section("12) 泛指令（fuzzy.py 正反例 + 群聊 @ 开关 + stop_event + 防重复）")
    FUZZY_POS = [
        ("ba 若藻 ns", "若藻 ns", False, True),
        ("BA 面板 若藻", "面板 若藻", False, True),
        ("档案 若藻", "档案 若藻", False, True),
        ("若藻技能", "若藻", False, True),
        ("若藻 ns", "若藻 ns", False, True),
        ("若藻专武技能", "若藻 wp", False, True),
        ("若藻面板", "面板 若藻", False, True),
        ("若藻局外面板", "局外面板 若藻", False, True),
        ("若藻局内面板", "局内面板 若藻", False, True),
        ("和纱面板", "面板 和纱", False, True),
        ("康娜泳装值得抽吗", "测评 康娜泳装", False, True),
        ("借若藻 无限制决战 好友<=40", "借 若藻 无限制决战 好友<=40", False, True),
        ("这期总力战", "总力战", False, True),
        ("B服大决战档线", "大决战 B服", False, True),
        ("查玩家 alhu4mb B服", "查玩家 alhu4mb B服", False, True),
        ("刷新好友码 alhu4mb", "刷新好友码 alhu4mb", False, True),
        ("若藻礼物", "礼物 若藻", False, True),
        ("若藻材料", "材料 若藻", False, True),
        ("星野碎片", "碎片 星野", False, True),
        ("伊吕波召唤物", "召唤物 伊吕波", False, True),
        ("近期生日", "生日", False, True),
        ("boss 大蛇", "boss 大蛇", False, True),
        ("日服日程", "日程 日服", False, True),
        ("筛选 神秘 室内 SS 输出", "筛选 神秘 室内 SS 输出", False, True),
        ("大蛇作业", "攻略 大蛇", False, True),
        ("下页", "下页", True, True),
        ("若藻", "卡片 若藻", False, True),
    ]
    for phrase, want_cmd, has_pg, allow_b in FUZZY_POS:
        check(
            f"fuzzy 正例 {phrase!r}",
            fuzzy_mod.parse_fuzzy(phrase, DATA_DIR, has_page_state=has_pg, allow_bare=allow_b),
            want_cmd,
        )

    FUZZY_NEG = [
        ("/ba 若藻", False, True),
        ("!ba 若藻", False, True),
        ("！ba 若藻", False, True),
        ("下页", False, True),                                  # 无翻页状态不触发
        ("今天写作业", False, True),                              # 校园闲聊防误触
        ("未花和若藻哪个强", False, True),                         # 多角色对比放行给 LLM
        ("我的日程安排", False, True),                            # 无上下文日程防误触
        ("若藻", False, False),                                 # allow_bare=False 不触发
        ("这是一段超过四十个字的日常聊天消息，里面随便提一下若藻面板但是绝对不能误触发泛指令", False, True),
    ]
    for phrase, has_pg, allow_b in FUZZY_NEG:
        check(
            f"fuzzy 反例 {phrase[:16]!r}",
            fuzzy_mod.parse_fuzzy(phrase, DATA_DIR, has_page_state=has_pg, allow_bare=allow_b),
            None,
        )

    # 群聊唤醒开关与私聊直出 + stop_event + 防与 /ba 重复响应
    inst.config = {}  # 默认 group_require_wake=True, bare_student=True, enable=True
    ev_grp_nowake = asyncio.run(H.run_fuzzy(inst, "若藻 ns", is_group=True, wake=False))
    check("群聊默认未 @ 不触发", (ev_grp_nowake.results, ev_grp_nowake.is_stopped()), ([], False))

    ev_grp_wake = asyncio.run(H.run_fuzzy(inst, "若藻 ns", is_group=True, wake=True))
    check("群聊 @ 触发并 stop_event", bool(ev_grp_wake.results) and "普通技能(NS)" in ev_grp_wake.results[0] and ev_grp_wake.is_stopped())

    ev_priv = asyncio.run(H.run_fuzzy(inst, "若藻 ns", is_group=False, wake=False))
    check("私聊免 @ 直出并 stop_event", bool(ev_priv.results) and "普通技能(NS)" in ev_priv.results[0] and ev_priv.is_stopped())

    inst.config = {"fuzzy": {"enable": True, "group_require_wake": False}}
    ev_grp_open = asyncio.run(H.run_fuzzy(inst, "若藻 ns", is_group=True, wake=False))
    check("关闭群唤醒开关后群聊直出", bool(ev_grp_open.results) and ev_grp_open.is_stopped())

    inst.config = {"fuzzy": {"enable": False}}
    ev_off = asyncio.run(H.run_fuzzy(inst, "若藻 ns", is_group=False, wake=True))
    check("关闭 fuzzy.enable 后不触发", (ev_off.results, ev_off.is_stopped()), ([], False))
    inst.config = {}

    # 验证 /ba 与 fuzzy_listener 同事件不重复响应
    async def _no_dup_with_ba():
        ev = H.FakeEvent("ba 若藻 ns", raw_message_str="/ba 若藻 ns")
        async for _ in inst.ba_cmd(ev):
            pass
        async for _ in inst.fuzzy_listener(ev):
            pass
        return len(ev.results), ev.is_stopped()

    dup_cnt, dup_stopped = asyncio.run(_no_dup_with_ba())
    check("/ba 与 fuzzy_listener 不重复响应", dup_cnt, 1)
    check("/ba 执行后 stop_event", dup_stopped, True)

    # ---------------------------------------------------------------- 13. B/C/D 组百科查询
    section("13) B/C/D 组百科查询（wiki_queries + /ba + 工具 + 延迟基准）")
    prof_r = wq.student_profile(DATA_DIR, "若藻")
    check("B1 profile ok", prof_r.get("ok"), True)
    check("B1 profile 含学院/CV/互动家具", bool(prof_r.get("school")) and bool((prof_r.get("bio") or {}).get("cv_jp")))

    gifts_r = wq.student_gifts(DATA_DIR, "若藻")
    check("B2 gifts ok", gifts_r.get("ok"), True)
    check("B2 gifts 有专属礼物与通用礼物", bool(gifts_r.get("favorite_gifts")) and bool(gifts_r.get("universal_gifts")))

    mats_r = wq.student_materials(DATA_DIR, "若藻")
    check("B3 materials ok", mats_r.get("ok"), True)
    check("B3 materials 含技能材料与 3 槽设计图",
          bool(mats_r["totals"]["skill_all"]) and len(mats_r["equipment"]["slots"]) == 3)

    farm_r = wq.student_farm_stages(DATA_DIR, "星野")
    check("B4 farm 星野困难本可刷", farm_r.get("ok") is True and farm_r.get("farmable") is True and bool(farm_r.get("stages")))

    summ_r = wq.student_summons(DATA_DIR, "伊吕波")
    check("B5 summons 伊吕波有召唤物", summ_r.get("ok") is True and summ_r.get("has_summons") is True)

    bday_r = wq.upcoming_birthdays(DATA_DIR, days=14, today=datetime.date(2026, 12, 25))
    check("B6 birthdays 跨年窗口 ok", bday_r.get("ok") is True and len(bday_r.get("birthdays") or []) > 0)

    boss_r = wq.query_boss(DATA_DIR, "大蛇")
    check("C7 boss 大蛇命中", boss_r.get("ok") is True and bool(boss_r.get("skills")))
    boss_ta = wq.query_boss(DATA_DIR, "演习")
    check("C7 boss 综合战术测试命中", boss_ta.get("ok") is True and boss_ta.get("category") == "TimeAttack")

    sched_jp = wq.current_schedule(DATA_DIR, server="日服")
    check("C8 schedule 日服 ok", sched_jp.get("ok") is True and sched_jp.get("server_key") == "Jp")
    sched_gl = wq.current_schedule(DATA_DIR, server="全球服")
    check("C8 schedule 全球服走 Global", sched_gl.get("ok") is True and sched_gl.get("server_key") == "Global")
    # 复刻活动不重复拼接（复刻）
    fake_sched_txt = ren_mod.schedule_text({
        "server": "日服",
        "events": [{"name": "夏日活动（复刻）", "is_rerun": True, "status": "进行中", "start": "2026-01-01", "end": "2026-01-14"}],
    })
    check("C8 schedule_text 不重复拼（复刻）", "（复刻）（复刻）" not in fake_sched_txt and "夏日活动（复刻）" in fake_sched_txt)

    flt_r = wq.filter_students(DATA_DIR, bullet="神秘", terrain="室内", min_adapt="SS", role="输出")
    check("D9 filter 神秘室内 SS 输出有结果", flt_r.get("ok") is True and flt_r.get("total", 0) > 0)
    flt_collab_out = run_ba("筛选 联动")[0]
    check("D9 /ba 筛选 联动 不报错", "学生筛选结果" in flt_collab_out and "无法识别" not in flt_collab_out)

    cmp_r = wq.compare_students(DATA_DIR, "若藻", "未花")
    check("D10 compare ok 且含局外/局内差异", cmp_r.get("ok") is True and "lobby" in cmp_r["diff"] and "battle" in cmp_r["diff"])
    cmp_txt = ren_mod.compare_students(cmp_r)
    check("D10 compare_students 渲染含生命值/治愈力/射程",
          "生命值" in cmp_txt and "治愈力" in cmp_txt and "射程" in cmp_txt)

    # B/C/D /ba 端到端指令 + 工具调用
    check("/ba 档案 若藻", "角色档案" in run_ba("档案 若藻")[0])
    check("/ba 礼物 若藻", "喜欢的礼物" in run_ba("礼物 若藻")[0])
    check("/ba 材料 若藻", "养成材料汇总" in run_ba("材料 若藻")[0])
    check("/ba 碎片 星野", "困难本可刷取" in run_ba("碎片 星野")[0])
    check("/ba 召唤物 伊吕波", "召唤物" in run_ba("召唤物 伊吕波")[0])
    check("/ba 生日", "近期学生生日" in run_ba("生日")[0])
    check("/ba boss 大蛇", "核心技能机制" in run_ba("boss 大蛇")[0])
    check("/ba 日程 日服", "日服 当前与预告日程" in run_ba("日程 日服")[0])
    check("/ba 对比 若藻 未花", "【局外面板对比】" in run_ba("对比 若藻 未花")[0] and "【局内面板对比】" in run_ba("对比 若藻 未花")[0])

    info_tool = next(t for t in bound if t.name == "query_ba_student_info")
    bday_tool = next(t for t in bound if t.name == "query_ba_birthdays")
    boss_tool = next(t for t in bound if t.name == "query_ba_boss")
    sched_tool = next(t for t in bound if t.name == "query_ba_schedule")
    flt_tool = next(t for t in bound if t.name == "filter_ba_students")
    cmp_tool = next(t for t in bound if t.name == "compare_ba_students")
    check("tool query_ba_student_info ok", json.loads(asyncio.run(H.call_tool(info_tool, "x", student="若藻", section="gifts"))).get("ok"), True)
    check("tool query_ba_birthdays ok", json.loads(asyncio.run(H.call_tool(bday_tool, "x", days=14))).get("ok"), True)
    check("tool query_ba_boss ok", json.loads(asyncio.run(H.call_tool(boss_tool, "x", keyword="大蛇"))).get("ok"), True)
    check("tool query_ba_schedule ok", json.loads(asyncio.run(H.call_tool(sched_tool, "x", server="日服"))).get("ok"), True)
    check("tool filter_ba_students ok", json.loads(asyncio.run(H.call_tool(flt_tool, "x", bullet="神秘", role="输出"))).get("ok"), True)
    check("tool compare_ba_students ok", json.loads(asyncio.run(H.call_tool(cmp_tool, "x", student_a="若藻", student_b="未花"))).get("ok"), True)

    # 热查询延迟基准
    t_b0 = time.perf_counter()
    for _ in range(20):
        wq.student_profile(DATA_DIR, "若藻")
        wq.student_materials(DATA_DIR, "若藻")
        wq.filter_students(DATA_DIR, bullet="神秘", role="输出")
        wq.compare_students(DATA_DIR, "若藻", "未花")
    avg_wq_ms = (time.perf_counter() - t_b0) * 1000 / 80.0
    print(f"   [bench] wiki_queries 热查询均值: {avg_wq_ms:.2f} ms/call")
    check("wiki_queries 热查询均值 < 10ms", avg_wq_ms < 10.0)

    # ---------------------------------------------------------------- 14. 综合卡片 + SQLite 预构建
    section("14) 高清综合卡片（SQLite cards_index.db / source_hash 增量重绘 / prebuild_all）")
    card_dir = os.path.join(H.DATA_ROOT, "card-test")
    shutil.rmtree(card_dir, ignore_errors=True)
    os.makedirs(card_dir)
    sample_ids = ["10033", "10045", "10000"]  # 若藻 / 星野（泳装） / 爱露
    sub_students = {sid: su_all[sid] for sid in sample_ids if sid in su_all}
    sub_names = {sid: nm[sid] for sid in sample_ids if sid in nm}
    json.dump(sub_students, open(os.path.join(card_dir, schale.STUDENTS_FILE), "w", encoding="utf-8"), ensure_ascii=False)
    json.dump(sub_names, open(os.path.join(card_dir, schale.NAMES_FILE), "w", encoding="utf-8"), ensure_ascii=False)
    json.dump({"etag": "card-test", "checked_at": time.time()},
              open(os.path.join(card_dir, schale.META_FILE), "w", encoding="utf-8"), ensure_ascii=False)
    for fn in (schale.EQUIP_FILE, schale.ITEMS_FILE, schale.FURNITURE_FILE,
               schale.LOCALIZATION_FILE, schale.CONFIG_FILE, kivo.CACHE_FILE):
        src_p = os.path.join(DATA_DIR, fn)
        if os.path.exists(src_p):
            shutil.copy2(src_p, os.path.join(card_dir, fn))

    # 写入一张离线假测评卡（仅覆盖 10033 若藻），并关闭外网图标拉取确保测试离线且秒跑
    from PIL import Image as PILImage
    fake_rev_png = os.path.join(card_dir, "fake_rev_10033.png")
    PILImage.new("RGB", (600, 320), (240, 245, 255)).save(fake_rev_png, format="PNG")
    rev_idx_p = rc.index_path(card_dir)
    json.dump({
        "updated": int(time.time()), "source": "test", "attribution": "test-rev", "articles": [],
        "entries": {"10033": {
            "name": "若藻", "raw_name": "若藻", "note": "测试v8.0",
            "image": "https://cdnimg-v2.gamekee.com/fake/wakamo_v80.png",
            "article": 1, "article_title": "角色评分8.0版", "version": 8.0,
        }},
    }, open(rev_idx_p, "w", encoding="utf-8"), ensure_ascii=False)

    orig_prefetch = card_mod._AssetStore.prefetch
    orig_rc_local = rc.local_image
    card_mod._AssetStore.prefetch = lambda self, reqs: None
    rc.local_image = lambda d, url, force=False: fake_rev_png if "wakamo" in str(url) else None
    dir_mod.invalidate(card_dir)
    try:
        # 14.1 首次渲染入库 -> 二次查询直命中 SQLite (cached=True)
        r1 = card_mod.render_student_card(card_dir, "若藻", include_review=True)
        check("卡片首渲 ok", r1.get("ok"), True)
        check("卡片首渲 cached=False", r1.get("cached"), False)
        check("卡片首渲拼接测评卡 has_review=True", r1.get("has_review"), True)
        check("卡片 PNG 落盘且非空", os.path.isfile(r1["image_path"]) and os.path.getsize(r1["image_path"]) > 4096)
        check("cards_index.db 已创建", os.path.isfile(card_mod.db_path(card_dir)))

        t_hit0 = time.perf_counter()
        r2 = card_mod.render_student_card(card_dir, "若藻", include_review=True)
        hit_ms = (time.perf_counter() - t_hit0) * 1000.0
        print(f"   [bench] render_student_card SQLite 命中耗时: {hit_ms:.2f} ms")
        check("卡片二次命中 SQLite cached=True", r2.get("cached"), True)
        check("卡片二次返回同一文件路径", r2.get("image_path"), r1.get("image_path"))
        check("卡片二次命中 < 50ms", hit_ms < 50.0)

        ready_row = card_mod.get_ready_card(card_dir, "10033", include_review=True, check_hash=True)
        check("get_ready_card 校验 hash 命中", ready_row is not None and ready_row["card_code"] == r1["card_code"])

        # 14.2 prebuild_all 补齐其余 2 人；再跑全跳过
        pb1 = card_mod.prebuild_all(card_dir, include_review=True, concurrency=2)
        check("prebuild_all 跳过已建 1 人、补建 2 人", (pb1["total"], pb1["built"], pb1["skipped"]), (3, 2, 1))
        pb2 = card_mod.prebuild_all(card_dir, include_review=True, concurrency=2)
        check("prebuild_all 数据未变全跳过", (pb2["built"], pb2["skipped"]), (0, 3))
        st_all_ready = card_mod.card_store_status(card_dir, include_review=True)
        check("card_store_status 全就绪", (st_all_ready["ready"], st_all_ready["stale"], st_all_ready["missing"]), (3, 0, 0))

        # 14.3 修改单个角色源数据 -> source_hash 自动变动 -> 仅重绘该角色且删旧图
        old_png_10000 = card_mod.get_ready_card(card_dir, "10000", include_review=True)["image_path"]
        mut_students = json.loads(json.dumps(sub_students, ensure_ascii=False))
        mut_students["10000"]["ProfileIntroduction"] = "修改测试简介-触发增量重绘"
        time.sleep(0.02)
        json.dump(mut_students, open(os.path.join(card_dir, schale.STUDENTS_FILE), "w", encoding="utf-8"), ensure_ascii=False)
        dir_mod.invalidate(card_dir)

        st_mut = card_mod.card_store_status(card_dir, include_review=True)
        check("修改 10000 源数据后 ready=2, stale=1", (st_mut["ready"], st_mut["stale"]), (2, 1))
        pb3 = card_mod.prebuild_all(card_dir, include_review=True, concurrency=2)
        check("增量 prebuild_all 仅重绘 1 人", (pb3["built"], pb3["skipped"]), (1, 2))
        new_png_10000 = card_mod.get_ready_card(card_dir, "10000", include_review=True)["image_path"]
        check("增量重绘生成新 card_code 且清理旧 PNG", new_png_10000 != old_png_10000 and not os.path.exists(old_png_10000))

        # 14.4 修改单个角色测评卡版本 -> 仅该角色变 stale
        time.sleep(0.02)
        json.dump({
            "updated": int(time.time()), "source": "test", "attribution": "test-rev", "articles": [],
            "entries": {"10033": {
                "name": "若藻", "raw_name": "若藻", "note": "测试v8.1",
                "image": "https://cdnimg-v2.gamekee.com/fake/wakamo_v81.png",
                "article": 2, "article_title": "角色评分8.1版", "version": 8.1,
            }},
        }, open(rev_idx_p, "w", encoding="utf-8"), ensure_ascii=False)
        st_rev = card_mod.card_store_status(card_dir, include_review=True)
        check("修改 10033 测评卡后仅该角色 stale", (st_rev["ready"], st_rev["stale"]), (2, 1))

        # 14.5 stop_event 预置时立即停止
        ev_stop = threading.Event()
        ev_stop.set()
        pb_stop = card_mod.prebuild_all(card_dir, include_review=True, force=True, stop_event=ev_stop)
        check("prebuild_all 响应 stop_event 立即停止", pb_stop["stopped"] is True and pb_stop["built"] == 0)

        # 14.6 /ba 卡片、裸角色名直出与 query_ba_student_card 工具
        card_inst = H.new_instance(main, card_dir, config={"font": {"auto_download": False}, "card": {"prebuild": False}})
        card_inst._kick_review_sync = lambda: None
        card_bound = H.bind_tools(card_inst)
        ev_cmd_card = asyncio.run(H.run_ba_event(card_inst, "ba 卡片 若藻"))
        check("/ba 卡片 输出图片", len(ev_cmd_card.images) == 1 and os.path.isfile(ev_cmd_card.images[0]))
        ev_bare_card = asyncio.run(H.run_fuzzy(card_inst, "若藻", is_group=False, wake=False))
        check("私聊裸角色名默认直出综合卡片", len(ev_bare_card.images) == 1 and ev_bare_card.is_stopped())
        ev_status_card = asyncio.run(H.run_ba_event(card_inst, "ba 卡片 状态"))
        check("/ba 卡片 状态 正常输出", bool(ev_status_card.results) and "综合卡片预生成状态" in ev_status_card.results[0])

        sc_tool = next(t for t in card_bound if t.name == "query_ba_student_card")
        ev_sc_tool = H.FakeEvent("给我看若藻一图流")
        sc_res = json.loads(asyncio.run(sc_tool.handler(event=ev_sc_tool, student="若藻")))
        check("tool query_ba_student_card ok 且发图",
              sc_res.get("ok") is True and sc_res.get("sent") == "ok"
              and any(getattr(c, "type", "") == "image" for c in ev_sc_tool.sent))
    finally:
        card_mod._AssetStore.prefetch = orig_prefetch
        rc.local_image = orig_rc_local
        dir_mod.invalidate(card_dir)
        shutil.rmtree(card_dir, ignore_errors=True)
finally:
    inst._kick_review_sync = _orig_inst_review_kick
    arona_mod.assist_players = orig_assist
    arona_mod.rank_players = orig_rank
    arona_mod.raid_summary = orig_raid_summary
    arona_mod.player_detail = orig_player_detail
    arona_mod.player_rank = orig_player_rank
    arona_mod.refresh_friend = orig_refresh_friend
    bili_mod.search = orig_bili_search

# ---------------------------------------------------------------- 汇总
print()
print("检查项: %d  失败: %d" % (CHECKS[0], len(FAILS)))
for label, got, want in FAILS:
    print("-" * 60)
    print("FAIL:", label)
    print("  got :", repr(got)[:500])
    print("  want:", repr(want)[:500])
sys.exit(1 if FAILS else 0)
