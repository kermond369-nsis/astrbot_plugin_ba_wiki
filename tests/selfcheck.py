# -*- coding: utf-8 -*-
"""常驻自检：全量验收点 + 分层回归（0.9.0+）。

不碰线上 AstrBot，联网只发生在数据缓存缺失时（首次拉 SchaleDB 与 kivo 全量，
之后 24h~7d 内走 tests/.data/ 缓存）。

    python tests/selfcheck.py

覆盖：
  1. 插件按 AstrBot 4.29.4 的方式加载；@filter.command_group("ba") 与 priority=-10 fuzzy_listener 注册；15 个工具注册并绑定到实例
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
 15. 规范化 /ba 指令组（23 公开 + 6 管理员单层子指令、装饰器顺序校验、权限分级、/ba <学生> 兜底与防禁用复活）
 16. 运行监视大盘与运维后端 panel_api.py（18 条路由、6 流/10 表/8 内存/6 磁盘遥测、缓存清理、卡片重绘、深合并持久化、别名、arona 严苛脱敏）
 17. 侧边栏 i18n、Bridge 加载顺序与前端 pages/settings/（单入口无冲突、HTML 闭合、DOM ID/路由全匹配、0 XSS、0 外链 CDN）
 18. 双层轮询与故障转移（层 1 deploy/docker/proxy.py 单源多 Key + 层 2 clients/arona.py 多外部源池 + 双层 2×2=4 Key 真实回环级联 E2E + 面板池状态严苛脱敏）
"""

import ast
import asyncio
import base64
import datetime
import functools
from html.parser import HTMLParser
import inspect
import json
import os
import re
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

panel_mod = H.plugin_module("panel_api")

# ---------------------------------------------------------------- 1. 加载与绑定
section("1) 加载 / 注册 / 绑定")
check("无顶层 @filter.command('ba') 冲突", "ba" not in H.COMMANDS)
check("@filter.command_group('ba') 指令组已注册", "ba" in H.COMMAND_GROUPS)
check(
    "fuzzy_listener 已注册且 priority=-10",
    any(fn == "fuzzy_listener" and prio == -10 for _et, fn, prio in H.EVENT_LISTENERS),
)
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

# 7a2. parse_server_intent：精确区服 vs 歧义国际服统称 vs 组合写法（长词优先、不误反问）
check("INTL_SERVER_CHOICES 为 5 个独立国际子服",
      arona_mod.INTL_SERVER_CHOICES,
      ((5, "全球服"), (6, "港澳台"), (7, "韩服"), (8, "亚服"), (9, "北美服")))
check("PLAYER_SERVER_CHOICES 为 7 个标准区服",
      len(arona_mod.PLAYER_SERVER_CHOICES) == 7
      and [sid for sid, _lbl in arona_mod.PLAYER_SERVER_CHOICES] == [1, 3, 5, 6, 7, 8, 9])
INTENT_EXACT = [
    ("国服", 1, ""),
    ("官服", 1, ""),
    ("B服", 2, ""),
    ("b服", 2, ""),
    ("bilibili服", 2, ""),
    ("b站服", 2, ""),
    ("日服", 3, ""),
    ("日文服", 3, ""),
    ("全球服 若藻", 5, "若藻"),
    ("全球 若藻", 5, "若藻"),
    ("global 若藻", 5, "若藻"),
    ("港澳台 若藻", 6, "若藻"),
    ("台服 若藻", 6, "若藻"),
    ("繁中服 若藻", 6, "若藻"),
    ("tw 若藻", 6, "若藻"),
    ("韩服 若藻", 7, "若藻"),
    ("韩国服 若藻", 7, "若藻"),
    ("kr 若藻", 7, "若藻"),
    ("亚服 若藻", 8, "若藻"),
    ("亚洲服 若藻", 8, "若藻"),
    ("asia 若藻", 8, "若藻"),
    ("北美服 若藻", 9, "若藻"),
    ("北美 若藻", 9, "若藻"),
    ("na 若藻", 9, "若藻"),
    ("国际服 港澳台", 6, ""),
    ("国际服北美", 9, ""),
    ("若藻 国际服 港澳台 总力战", 6, "若藻 总力战"),
    ("国际服(全球) 港澳台", 6, ""),
    ("海外服 韩服", 7, ""),
    ("国际服 全球服", 5, ""),
]
for raw_i, want_sid, want_rest in INTENT_EXACT:
    got_i = arona_mod.parse_server_intent(raw_i)
    check(f"parse_server_intent 精确({raw_i!r})",
          (got_i["ambiguous"], got_i["server_id"], got_i["rest"], got_i["choices"]),
          (False, want_sid, want_rest, ()))

for amb_w in ("国际服(全球)", "国际服（全球）", "国际服", "国际区", "国际", "海外服", "外服"):
    got_a = arona_mod.parse_server_intent(f"若藻 {amb_w} 总力战")
    check(f"parse_server_intent 歧义({amb_w!r})",
          (got_a["ambiguous"], got_a["kind"], got_a["server_id"], got_a["rest"], got_a["choices"]),
          (True, "intl", None, "若藻 总力战", arona_mod.INTL_SERVER_CHOICES))

for none_w in ("p6xq9v2", "Hina", "Kanna", "若藻"):
    got_n = arona_mod.parse_server_intent(none_w)
    check(f"parse_server_intent 未提及({none_w!r})",
          (got_n["ambiguous"], got_n["server_id"], got_n["matched"], got_n["rest"]),
          (False, None, "", none_w))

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
    if path == "/api/friends/find":
        if body.get("friend") == "P6XQ9V2":
            raise RuntimeError("code=3025 好友码不存在")
        if body.get("friend") == "p6xq9v2":
            return {"code": 200, "data": {
                "server": 2, "nickname": "B服老师", "friendCode": "p6xq9v2", "level": 90,
                "clanName": "千禧年", "friendCount": 24, "maxFavorRank": 50,
                "assistInfoList": [{"uniqueId": 10033, "starGrade": 5, "level": 90, "echelonType": 2}],
            }}
        return {"code": 200, "data": {
            "nickname": "测试老师", "friendCode": body["friend"], "level": 90,
            "clanName": "夏莱", "friendCount": 38, "maxFavorRank": 50,
            "assistInfoList": [{"uniqueId": 10033, "starGrade": 5, "level": 90, "echelonType": 2}],
        }}
    if path == "/api/friends/refresh":
        if body.get("friend") == "p6xq9v2":
            raise RuntimeError("code=3025 服务器未收录该用户")
        return {"code": 200, "data": {
            "nickname": "测试老师", "friendCode": body["friend"], "level": 90,
            "clanName": "夏莱", "friendCount": 38, "maxFavorRank": 50,
            "assistInfoList": [{"uniqueId": 10033, "starGrade": 5, "level": 90, "echelonType": 2}],
        }}
    if path in ("/api/friends/raid_history", "/api/friends/eliminate_raid_history"):
        return {"code": 200, "data": [
            {"seasonId": 76, "rank": 512, "bestRankingPoint": 39500000, "hard": "TM", "tier": 1, "level": 90, "nickname": "B服老师"},
        ]}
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
    # 7c-1. 好友码区服归一化（对齐 arona.icu SearchFriendDetail / FavorRank 源码）
    check("normalize_friend_server(2) 归一化为 1（B服与国服合并）", arona_mod.normalize_friend_server(2), 1)
    check("normalize_friend_server 保留合法区服 3/5/6/7/8/9",
          [arona_mod.normalize_friend_server(s) for s in (1, 3, 5, 6, 7, 8, 9)], [1, 3, 5, 6, 7, 8, 9])
    check("normalize_friend_server 非法值回退 1", arona_mod.normalize_friend_server(99), 1)
    check("normalize_find_rank_server(2->1, 5/6->4, 3->3)",
          [arona_mod.normalize_find_rank_server(s) for s in (1, 2, 3, 5, 6, 7, 8, 9)], [1, 1, 3, 4, 4, 4, 4, 4])

    pr = arona_mod.player_rank("alhu4mb", server=2)
    check("friends/findRank 自动归一化 B服 2->1", POST_LOG[-1][0:2], ("/api/friends/findRank", {"server": 1, "friend": "alhu4mb"}))
    check("player_rank 返回 profile", (pr.get("profile") or {}).get("nickname"), "测试老师")

    # p6xq9v2 根因回归：无论用户传 server=1 或 server=2，均走 /api/friends/find server=1 且由 data.server=2 反标 B服
    pd_b = arona_mod.player_detail("p6xq9v2", server=2)
    check("player_detail(p6xq9v2, B服) 调 /api/friends/find server=1",
          POST_LOG[-1][0:2], ("/api/friends/find", {"server": 1, "friend": "p6xq9v2"}))
    check("player_detail 按响应体 data.server=2 反标 B服",
          (pd_b.get("server"), pd_b.get("server_id"), pd_b.get("query_server_id")), ("B服", 2, 1))
    check("player_detail profile 同步标注真实区服 B服", (pd_b.get("profile") or {}).get("server"), "B服")

    pd_cn = arona_mod.player_detail("p6xq9v2", server=1)
    check("未指定 B服（默认国服）查 p6xq9v2 同样命中并反标 B服",
          (pd_cn.get("ok"), pd_cn.get("server"), pd_cn.get("server_id")), (True, "B服", 2))

    # 大写码 3025 自动回退小写重试一次
    pd_up = arona_mod.player_detail("P6XQ9V2", server=1)
    check("大写好友码 3025 回退小写一次命中",
          (pd_up.get("ok"), pd_up.get("friend_code"), pd_up.get("server")), (True, "p6xq9v2", "B服"))

    # refresh_friend 未收录新码 3025 自动回退 /api/friends/find 完成收录
    rf_new = arona_mod.refresh_friend("p6xq9v2", server=2)
    check("refresh_friend(p6xq9v2, B服) 3025 自动回退 find 收录并反标 B服",
          (rf_new.get("ok"), rf_new.get("refreshed"), rf_new.get("indexed_via_find"), rf_new.get("server")),
          (True, True, True, "B服"))

    rh = arona_mod.player_raid_history("p6xq9v2", server=2)
    check("player_raid_history 自动归一化 B服 2->1",
          POST_LOG[-1][0:2], ("/api/friends/raid_history", {"server": 1, "friend": "p6xq9v2"}))
    check("player_raid_history 返回战绩列表", len(rh.get("records") or []), 1)

    eh = arona_mod.player_eliminate_history("p6xq9v2", server=2)
    check("player_eliminate_history 自动归一化 B服 2->1",
          POST_LOG[-1][0:2], ("/api/friends/eliminate_raid_history", {"server": 1, "friend": "p6xq9v2"}))
    check("player_eliminate_history 返回战绩列表", len(eh.get("records") or []), 1)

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

# 7c-2. 4003 额度熔断按接口域隔离验证（friends 与 raid 互不影响，clear_cache 重置全部域）
import io as _io

check("_quota_domain 划分 friends 域",
      [arona_mod._quota_domain(p) for p in ("/api/friends/find", "/api/friends/assist_query", "/api/friends/refresh")],
      ["friends", "friends", "friends"])
check("_quota_domain 划分 raid 域",
      [arona_mod._quota_domain(p) for p in ("/api/season/list", "/api/v2/rank/list_top", "/api/eliminate_raid_rank/list_1")],
      ["raid", "raid", "raid"])

_orig_urlopen = arona_mod.urllib.request.urlopen
_urlopen_urls = []
_fail_paths = {"/api/friends/find"}
_fail_http_paths = set()


class _FakeJsonResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._raw


def _mock_urlopen_domain(req, timeout=25):
    url = getattr(req, "full_url", str(req))
    _urlopen_urls.append(url)
    for fp in _fail_http_paths:
        if url.endswith(fp):
            raise arona_mod.urllib.error.HTTPError(
                url,
                429,
                "Too Many Requests",
                {},
                _io.BytesIO(json.dumps({"code": 4003, "message": "您的tokens额度已用完"}, ensure_ascii=False).encode("utf-8")),
            )
    for fp in _fail_paths:
        if url.endswith(fp):
            return _FakeJsonResp({"code": 4003, "message": "您的tokens额度已用完"})
    return _FakeJsonResp({"code": 200, "data": [{"ok": True, "url": url}]})


arona_mod.urllib.request.urlopen = _mock_urlopen_domain
arona_mod.clear_cache()
try:
    # 1) /api/friends/find 触发 4003 -> 仅熔断 friends 域
    _err1 = ""
    try:
        arona_mod._post("/api/friends/find", {"server": 1, "friend": "p6xq9v2"}, use_cache=False)
    except Exception as _e:  # noqa: BLE001
        _err1 = str(_e)
    check("4003 首次响应抛出额度错误", arona_mod.is_quota_error(_err1), True)
    check("4003 friends 域冷却 > 0s", arona_mod.quota_cooldown_remaining("friends") > 0, True)
    check("4003 raid 域冷却保持 0s", arona_mod.quota_cooldown_remaining("raid"), 0)
    check("4003 无参调用向后兼容 > 0s", arona_mod.quota_cooldown_remaining() > 0, True)
    _cs_cd = arona_mod.cache_stats().get("quota_cooldown_by_domain") or {}
    check("cache_stats 暴露 quota_cooldown_by_domain（friends>0, raid==0）",
          _cs_cd.get("friends", 0) > 0 and _cs_cd.get("raid") == 0, True)

    # 2) 同域 /api/friends/find 与 /api/friends/assist_query 在冷却期内快速拦截且不发网络
    _err2 = ""
    try:
        arona_mod._post("/api/friends/find", {"server": 3, "friend": "p6xq9v2"}, use_cache=False)
    except Exception as _e:  # noqa: BLE001
        _err2 = str(_e)
    _err3 = ""
    try:
        arona_mod._post("/api/friends/assist_query", {"server": 1, "uniqueId": 10033, "page": 1, "size": 10}, use_cache=False)
    except Exception as _e:  # noqa: BLE001
        _err3 = str(_e)
    check("4003 冷却期内同域 find 直接快速失败且不继续打网络",
          len(_urlopen_urls) == 1 and arona_mod.is_quota_error(_err2) and "冷却保护" in _err2, True)
    check("4003 冷却期内同域 assist_query 快速拦截且不打网络",
          len(_urlopen_urls) == 1 and arona_mod.is_quota_error(_err3) and "冷却保护" in _err3, True)

    # 3) 跨域 /api/season/list 与 /api/v2/rank/list_top 不受影响、照常返回 200
    _res_season = arona_mod._post("/api/season/list", {"server": 1}, use_cache=False)
    _res_top = arona_mod._post("/api/v2/rank/list_top", {"server": 1, "season": 76}, use_cache=False)
    check("friends 熔断期内 /api/season/list 照常返回 200", _res_season.get("code"), 200)
    check("friends 熔断期内 /api/v2/rank/list_top 照常返回 200", _res_top.get("code"), 200)
    check("跨域请求真实经过 urlopen（总计 3 次：find + season + list_top）", len(_urlopen_urls), 3)

    # 4) clear_cache 清空所有域冷却
    arona_mod.clear_cache()
    check("clear_cache 清空 friends 域冷却", arona_mod.quota_cooldown_remaining("friends"), 0)
    check("clear_cache 清空 raid 域冷却", arona_mod.quota_cooldown_remaining("raid"), 0)
    check("clear_cache 清空无参冷却", arona_mod.quota_cooldown_remaining(), 0)
    check("clear_cache 后 cache_stats 域冷却归零",
          arona_mod.cache_stats().get("quota_cooldown_by_domain"), {"friends": 0, "raid": 0})

    # 5) 反向隔离 + HTTPError 4003 路径：raid 域熔断不阻塞 friends 域
    _urlopen_urls.clear()
    _fail_paths = set()
    _fail_http_paths = {"/api/season/list"}
    _err_raid = ""
    try:
        arona_mod._post("/api/season/list", {"server": 1}, use_cache=False)
    except Exception as _e:  # noqa: BLE001
        _err_raid = str(_e)
    check("HTTPError 4003 仅熔断 raid 域",
          arona_mod.is_quota_error(_err_raid)
          and arona_mod.quota_cooldown_remaining("raid") > 0
          and arona_mod.quota_cooldown_remaining("friends") == 0,
          True)
    _err_raid2 = ""
    try:
        arona_mod._post("/api/v2/rank/list_top", {"server": 1, "season": 76}, use_cache=False)
    except Exception as _e:  # noqa: BLE001
        _err_raid2 = str(_e)
    check("raid 域冷却期快速拦截 /api/v2/rank/list_top",
          len(_urlopen_urls) == 1 and "冷却保护" in _err_raid2, True)
    _res_fr = arona_mod._post("/api/friends/find", {"server": 1, "friend": "alhu4mb"}, use_cache=False)
    check("raid 熔断期内 /api/friends/find 照常返回 200", _res_fr.get("code"), 200)
    arona_mod.clear_cache()
    check("反向测试后 clear_cache 全域归零", arona_mod.quota_cooldown_remaining(), 0)
finally:
    arona_mod.urllib.request.urlopen = _orig_urlopen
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

    CALLS.clear()
    out = run_ba("查玩家 alhu4mb B服")
    check("查玩家仅调 player_detail（不再浪费额度盲发 findRank）",
          ("player_detail", "alhu4mb", 2) in CALLS and not any(c[0] == "player_rank" for c in CALLS))
    check("查玩家输出档案与助战", "玩家「玩家丙」" in out[0] and "若藻" in out[0])

    out = run_ba("刷新好友码 alhu4mb 官服")
    check("刷新好友码输出刷新标记", "已强制刷新" in out[0] and ("refresh_friend", "alhu4mb", 1) in CALLS)

    # 7e. 好友码与助战区服缺失/国际服歧义 0 请求反问 + 多轮续查回归
    # (1) /ba 查玩家 p6xq9v2（无区服）-> 0 上游调用 -> 反问 7 项 -> 回复 1 / B服 / 4 / /ba 港澳台 / 国际服 续查
    CALLS.clear()
    out_p_miss = run_ba("查玩家 p6xq9v2", umo="umo-pl-1")
    check("查玩家无区服：0 上游调用并反问 7 项",
          len(CALLS) == 0 and "1. 国服（官服/B服）" in out_p_miss[0] and "4. 港澳台" in out_p_miss[0]
          and "7. 北美服" in out_p_miss[0] and inst._pending_player_get("umo-pl-1") is not None)
    ev_pl_1 = asyncio.run(H.run_fuzzy(inst, "1", umo="umo-pl-1", is_group=True, wake=False))
    check("查玩家无区服回复 1 立刻续查 server=1 并 stop_event",
          ev_pl_1.is_stopped() is True and CALLS == [("player_detail", "p6xq9v2", 1)]
          and inst._pending_player_get("umo-pl-1") is None)

    CALLS.clear()
    run_ba("查玩家 p6xq9v2", umo="umo-pl-2")
    check("查玩家无区服再次触发仍 0 调用", len(CALLS), 0)
    ev_pl_b = asyncio.run(H.run_fuzzy(inst, "B服", umo="umo-pl-2", is_group=True, wake=False))
    check("查玩家无区服回复 B服 立刻续查 server=2",
          ev_pl_b.is_stopped() is True and CALLS == [("player_detail", "p6xq9v2", 2)])

    CALLS.clear()
    run_ba("查玩家 p6xq9v2", umo="umo-pl-3")
    ev_pl_4 = asyncio.run(H.run_fuzzy(inst, "4", umo="umo-pl-3", is_group=True, wake=False))
    check("查玩家无区服回复 4（港澳台）立刻续查 server=6",
          ev_pl_4.is_stopped() is True and CALLS == [("player_detail", "p6xq9v2", 6)])

    # 兼容 /ba <编号或区服名> 直接回复（真实 AstrBot fuzzy_listener 兜底路径 + ba_cmd 直调路径）
    CALLS.clear()
    run_ba("查玩家 p6xq9v2", umo="umo-pl-slash")
    ev_pl_slash = H.FakeEvent("ba 港澳台", umo="umo-pl-slash", raw_message_str="/ba 港澳台")
    async def _run_slash_reply():
        async for _ in inst.fuzzy_listener(ev_pl_slash):
            pass
    asyncio.run(_run_slash_reply())
    check("查玩家回复 /ba 港澳台（fuzzy 兜底）续查 server=6 并 stop_event",
          ev_pl_slash.is_stopped() is True and CALLS == [("player_detail", "p6xq9v2", 6)])

    CALLS.clear()
    run_ba("查玩家 p6xq9v2", umo="umo-pl-bacmd")
    out_pl_bacmd = run_ba("4", umo="umo-pl-bacmd")
    check("查玩家回复 /ba 4（ba_cmd 路径）续查 server=6",
          bool(out_pl_bacmd) and CALLS == [("player_detail", "p6xq9v2", 6)])

    # 在 7 项反问后仍回复「国际服」-> 0 调用细化为 5 个国际子服 -> 再回「北美服」续查 server=9
    CALLS.clear()
    run_ba("查玩家 p6xq9v2", umo="umo-pl-refine")
    ev_ref = asyncio.run(H.run_fuzzy(inst, "国际服", umo="umo-pl-refine", is_group=True, wake=False))
    check("7 项后回复国际服：0 调用并细化反问 5 个国际子服",
          len(CALLS) == 0 and ev_ref.is_stopped() is True and "1. 全球服" in ev_ref.results[0] and "5. 北美服" in ev_ref.results[0])
    ev_ref2 = asyncio.run(H.run_fuzzy(inst, "北美服", umo="umo-pl-refine", is_group=True, wake=False))
    check("细化后回复北美服续查 server=9",
          ev_ref2.is_stopped() is True and CALLS == [("player_detail", "p6xq9v2", 9)])

    # (2) /ba 查玩家 p6xq9v2 国际服 -> 0 调用反问 5 子服 -> 回 2 / 港澳台 续查 server=6
    CALLS.clear()
    out_p_intl = run_ba("查玩家 p6xq9v2 国际服", umo="umo-pl-intl1")
    check("查玩家国际服：0 上游调用并反问 5 个国际子服",
          len(CALLS) == 0 and "1. 全球服" in out_p_intl[0] and "2. 港澳台" in out_p_intl[0] and "5. 北美服" in out_p_intl[0])
    ev_pi_2 = asyncio.run(H.run_fuzzy(inst, "2", umo="umo-pl-intl1", is_group=True, wake=False))
    check("查玩家国际服回复 2 续查 server=6",
          ev_pi_2.is_stopped() is True and CALLS == [("player_detail", "p6xq9v2", 6)])

    CALLS.clear()
    run_ba("查玩家 p6xq9v2 海外服", umo="umo-pl-intl2")
    check("查玩家海外服：0 上游调用", len(CALLS), 0)
    ev_pi_tw = asyncio.run(H.run_fuzzy(inst, "港澳台", umo="umo-pl-intl2", is_group=True, wake=False))
    check("查玩家海外服回复 港澳台 续查 server=6",
          ev_pi_tw.is_stopped() is True and CALLS == [("player_detail", "p6xq9v2", 6)])

    # (3) /ba 刷新好友码 缺区服与国际服反问续查
    CALLS.clear()
    out_rf_miss = run_ba("刷新好友码 p6xq9v2", umo="umo-rf-1")
    check("刷新好友码无区服：0 上游调用并反问", len(CALLS) == 0 and "刷新好友码" in out_rf_miss[0])
    ev_rf_b = asyncio.run(H.run_fuzzy(inst, "B服", umo="umo-rf-1", is_group=True, wake=False))
    check("刷新好友码回复 B服 续查 refresh_friend server=2",
          ev_rf_b.is_stopped() is True and ("refresh_friend", "p6xq9v2", 2) in CALLS
          and "已强制刷新" in (ev_rf_b.results[0] if ev_rf_b.results else ""))

    CALLS.clear()
    run_ba("刷新好友码 p6xq9v2 国际服", umo="umo-rf-2")
    check("刷新好友码国际服：0 上游调用", len(CALLS), 0)
    ev_rf_kr = asyncio.run(H.run_fuzzy(inst, "韩服", umo="umo-rf-2", is_group=True, wake=False))
    check("刷新好友码国际服回复 韩服 续查 refresh_friend server=7",
          ev_rf_kr.is_stopped() is True and ("refresh_friend", "p6xq9v2", 7) in CALLS
          and "已强制刷新" in (ev_rf_kr.results[0] if ev_rf_kr.results else ""))

    # (4) /ba 借 若藻 国际服 总力战 -> 0 上游调用反问 5 子服 -> 回复 北美服 续查 server=9
    CALLS.clear()
    out_as_intl = run_ba("借 若藻 国际服 总力战", umo="umo-as-intl1")
    check("借若藻国际服总力战：0 上游调用并反问 5 子服",
          len(CALLS) == 0 and "1. 全球服" in out_as_intl[0] and "5. 北美服" in out_as_intl[0]
          and (inst._pending_assist_get("umo-as-intl1") or {}).get("awaiting") == "server")
    ev_as_na = asyncio.run(H.run_fuzzy(inst, "北美服", umo="umo-as-intl1", is_group=True, wake=False))
    check("借若藻国际服总力战回复 北美服 续查 server=9, assistType=2",
          ev_as_na.is_stopped() is True and len(CALLS) == 1
          and CALLS[-1][0] == "assist" and CALLS[-1][1] == 9 and CALLS[-1][10] == 2)

    # (5) /ba 借 若藻 国际服（缺玩法 + 歧义区服）-> 先反问 5 子服 -> 回 2 衔接追问 5 玩法（仍 0 调用）-> 回 1 出助战
    CALLS.clear()
    run_ba("借 若藻 国际服", umo="umo-as-chain")
    check("借若藻国际服（缺玩法）第一步 0 调用", len(CALLS), 0)
    ev_ch1 = asyncio.run(H.run_fuzzy(inst, "2", umo="umo-as-chain", is_group=True, wake=False))
    check("借若藻国际服回 2 衔接追问 5 玩法且仍 0 调用",
          len(CALLS) == 0 and ev_ch1.is_stopped() is True and "你要借哪种玩法的「若藻」助战" in ev_ch1.results[0]
          and (inst._pending_assist_get("umo-as-chain") or {}).get("server") == 6)
    ev_ch2 = asyncio.run(H.run_fuzzy(inst, "1", umo="umo-as-chain", is_group=True, wake=False))
    check("借若藻衔接回 1 续查 server=6, assistType=2",
          ev_ch2.is_stopped() is True and len(CALLS) == 1
          and CALLS[-1][0] == "assist" and CALLS[-1][1] == 6 and CALLS[-1][10] == 2)

    # ask_type_if_missing=False 时回复国际子服直接出助战
    inst.config = {"assist": {"ask_type_if_missing": False}}
    CALLS.clear()
    run_ba("借 若藻 国际服", umo="umo-as-noask-intl")
    check("关闭玩法追问但区服为国际服仍 0 调用反问子服", len(CALLS), 0)
    ev_na_i = asyncio.run(H.run_fuzzy(inst, "韩服", umo="umo-as-noask-intl", is_group=True, wake=False))
    check("关闭玩法追问回复韩服直接出 server=7 总力战助战",
          ev_na_i.is_stopped() is True and len(CALLS) == 1
          and CALLS[-1][0] == "assist" and CALLS[-1][1] == 7 and CALLS[-1][10] == 2)
    inst.config = {}

    # (6) 全部精确区服写法（含 国际服 港澳台）零反问直接 1 枪查询
    for exact_srv, want_sid in (
        ("全球服", 5), ("港澳台", 6), ("韩服", 7), ("亚服", 8),
        ("北美服", 9), ("日服", 3), ("国服", 1), ("B服", 2), ("国际服 港澳台", 6),
    ):
        CALLS.clear()
        out_ex = run_ba(f"查玩家 p6xq9v2 {exact_srv}", umo=f"umo-ex-{want_sid}")
        check(f"查玩家精确区服 {exact_srv!r} 零反问 1 枪查 server={want_sid}",
              CALLS == [("player_detail", "p6xq9v2", want_sid)] and "玩家「玩家丙」" in out_ex[0])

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

    # 助战工具歧义国际服 / 未知区服 -> 0 上游请求强制反问
    for amb_as in ("国际服", "国际", "国际服(全球)", "海外服", "外服"):
        CALLS.clear()
        as_amb = json.loads(asyncio.run(H.call_tool(assist_tool, "x", student="若藻", server=amb_as, assist_type="总力战")))
        check(f"query_ba_assist({amb_as!r}) 0 上游调用并返回 need_clarification+stop_retry",
              len(CALLS) == 0 and as_amb.get("ok") is False
              and as_amb.get("need_clarification") is True and as_amb.get("stop_retry") is True
              and len(as_amb.get("choices") or []) == 5)
    CALLS.clear()
    as_unk = json.loads(asyncio.run(H.call_tool(assist_tool, "x", student="若藻", server="火星服", assist_type="总力战")))
    check("query_ba_assist 无法识别区服 0 调用返回 need_clarification+stop_retry",
          len(CALLS) == 0 and as_unk.get("ok") is False
          and as_unk.get("need_clarification") is True and as_unk.get("stop_retry") is True)
    CALLS.clear()
    as_exact_tw = json.loads(asyncio.run(H.call_tool(assist_tool, "x", student="若藻", server="国际服 港澳台", assist_type="总力战")))
    check("query_ba_assist('国际服 港澳台') 零反问直查 server=6",
          as_exact_tw.get("ok") is True and len(CALLS) == 1 and CALLS[-1][1] == 6)

    ta_tool = next(t for t in bound if t.name == "query_ba_total_assault")
    ta_res = json.loads(asyncio.run(H.call_tool(ta_tool, "x", server="国服")))
    check("总力战工具 ok 且带 rendered", ta_res.get("ok") is True and "格武拉" in ta_res.get("rendered", ""))

    # 玩家工具：server 默认为空串；缺失 / 歧义国际服 / 未知区服 -> 0 上游请求强制反问
    check("query_ba_player server 默认值为空串",
          inspect.signature(main.BAWikiPlugin.query_ba_player).parameters["server"].default, "")
    CALLS.clear()
    pl_empty_srv = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="p6xq9v2", server="")))
    check("query_ba_player(server='') 0 调用反问 7 服",
          len(CALLS) == 0 and pl_empty_srv.get("ok") is False
          and pl_empty_srv.get("need_clarification") is True and pl_empty_srv.get("stop_retry") is True
          and len(pl_empty_srv.get("choices") or []) == 7
          and "p6xq9v2" in (pl_empty_srv.get("ask_user") or ""))
    CALLS.clear()
    pl_omit_srv = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="p6xq9v2")))
    check("query_ba_player(省略 server) 0 调用反问 7 服",
          len(CALLS) == 0 and pl_omit_srv.get("need_clarification") is True and pl_omit_srv.get("stop_retry") is True)
    for amb_ps in ("国际服", "国际", "国际服(全球)", "海外服", "外服"):
        CALLS.clear()
        pl_amb = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="p6xq9v2", server=amb_ps)))
        check(f"query_ba_player(server={amb_ps!r}) 0 调用反问 5 国际子服",
              len(CALLS) == 0 and pl_amb.get("ok") is False
              and pl_amb.get("need_clarification") is True and pl_amb.get("stop_retry") is True
              and len(pl_amb.get("choices") or []) == 5
              and "港澳台" in (pl_amb.get("ask_user") or "") and "北美服" in (pl_amb.get("ask_user") or ""))
    CALLS.clear()
    pl_unk = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="p6xq9v2", server="火星服")))
    check("query_ba_player(未知区服) 0 调用反问不回退 server=1",
          len(CALLS) == 0 and pl_unk.get("ok") is False
          and pl_unk.get("need_clarification") is True and pl_unk.get("stop_retry") is True)

    CALLS.clear()
    pl_find = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="p6xq9v2", server="国服", refresh=False)))
    check("玩家工具默认走 player_detail 不再调 player_rank",
          pl_find.get("ok") is True and ("player_detail", "p6xq9v2", 1) in CALLS
          and not any(c[0] == "player_rank" for c in CALLS))
    check("玩家工具 docstring 明确禁止盲目轮询全服与猜测区服",
          "严禁" in (main.BAWikiPlugin.query_ba_player.__doc__ or "")
          and "合并" in (main.BAWikiPlugin.query_ba_player.__doc__ or "")
          and "反问" in (main.BAWikiPlugin.query_ba_player.__doc__ or ""))
    CALLS.clear()
    pl_combo = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="p6xq9v2", server="国际服 港澳台")))
    check("query_ba_player('国际服 港澳台') 零反问直查 server=6",
          pl_combo.get("ok") is True and CALLS == [("player_detail", "p6xq9v2", 6)])

    pl_res = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="alhu4mb", server="B服", refresh=True)))
    check("玩家工具 refresh=True 成功", pl_res.get("ok") is True and pl_res.get("refreshed") is True)

    # 玩家工具失败时必须带 stop_retry=True，4003 额外带 quota_exhausted=True
    def _boom_3025(code, server=1, data_dir=None):
        raise RuntimeError("code=3025 好友码不存在")

    def _boom_4003(code, server=1, data_dir=None):
        raise RuntimeError("code=4003 您的tokens额度已用完（请求过于频繁或额度用尽，请稍后再试）")

    arona_mod.player_detail = _boom_3025
    pl_3025 = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="badcode1", server="国服")))
    check("玩家工具 3025 失败带 stop_retry=True 且提示勿轮询",
          pl_3025.get("ok") is False and pl_3025.get("stop_retry") is True and "勿轮询" in (pl_3025.get("hint") or ""))
    arona_mod.player_detail = _boom_4003
    pl_4003 = json.loads(asyncio.run(H.call_tool(player_tool, "x", friend_code="p6xq9v2", server="国服")))
    check("玩家工具 4003 失败带 stop_retry=True 与 quota_exhausted=True",
          pl_4003.get("ok") is False and pl_4003.get("stop_retry") is True and pl_4003.get("quota_exhausted") is True)
    arona_mod.player_detail = fake_player_detail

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
        ("p6xq9v2 查练度", "查玩家 p6xq9v2", False, True),
        ("查一下 p6xq9v2 练度", "查玩家 p6xq9v2", False, True),
        ("B服 p6xq9v2 练度", "查玩家 p6xq9v2 B服", False, True),
        ("全球服 p6xq9v2 练度", "查玩家 p6xq9v2 全球服", False, True),
        ("国际服 p6xq9v2 练度", "查玩家 p6xq9v2 国际服", False, True),
        ("海外服 p6xq9v2 练度", "查玩家 p6xq9v2 国际服", False, True),
        ("国际服 港澳台 p6xq9v2 练度", "查玩家 p6xq9v2 港澳台", False, True),
        ("借若藻 海外服 总力战", "借 若藻 海外服 总力战", False, True),
        ("查好友码p6xq9v2", "查玩家 p6xq9v2", False, True),
        ("刷新 p6xq9v2", "刷新好友码 p6xq9v2", False, True),
        ("CH0252面板", "面板 CH0252", False, True),
        ("CH0252档案", "档案 CH0252", False, True),
        ("CH0252助战", "借 CH0252", False, True),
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
        ("p6xq9v2", False, True),                               # 裸好友码不误触
        ("看看 abc123", False, True),                            # 无玩家意图词不误触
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
        ev_status_card_denied = asyncio.run(H.run_ba_event(card_inst, "ba 卡片 状态", is_admin=False))
        check("/ba 卡片 状态 非管理员被拦截", bool(ev_status_card_denied.results) and "仅限管理员" in ev_status_card_denied.results[0])
        ev_status_card = asyncio.run(H.run_ba_event(card_inst, "ba 卡片 状态", is_admin=True))
        check("/ba 卡片 状态 管理员正常输出", bool(ev_status_card.results) and "综合卡片预生成状态" in ev_status_card.results[0])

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

    # ---------------------------------------------------------------- 15. 规范化 /ba 指令组与权限分级
    section("15) 规范化 /ba 指令组（单层 29 子指令 / 装饰器顺序 / 权限分级 / 兜底与防禁用复活）")
    ba_grp = H.COMMAND_GROUPS.get("ba")
    check("command_group('ba') 存在", ba_grp is not None)
    check("ba 指令组有中文描述", bool(ba_grp and ba_grp.desc))
    check("ba 指令组严格单层（无二级嵌套子组）", len(ba_grp.sub_groups), 0)

    expected_pub = [name for name, _al in main.PUBLIC_SUBCOMMANDS]
    expected_adm = [name for name, _al in main.ADMIN_SUBCOMMANDS]
    expected_all = expected_pub + expected_adm
    check("公开子指令数量 = 23", len(expected_pub), 23)
    check("管理员子指令数量 = 6", len(expected_adm), 6)
    check("管理员子指令含卡片重绘与清缓存",
          "卡片重绘" in expected_adm and "清缓存" in expected_adm)
    check("注册子指令总数 = 29", len(ba_grp.sub_commands), 29)
    check("注册子指令名与声明清单一致", [m.command_name for m in ba_grp.sub_commands], expected_all)

    # 校验全部子指令：module 对齐、非空中文描述、sub_command=True 不丢失、无重名/别名冲突、无角色名冲突
    check("全部子指令 handler_module_path 对齐主模块",
          all(m.handler_module_path == main.__name__ for m in ba_grp.sub_commands))
    check("全部子指令均有非空中文 docstring 描述",
          all(bool(m.desc) and any("\u4e00" <= ch <= "\u9fff" for ch in m.desc) for m in ba_grp.sub_commands))
    check("全部子指令保留 extras_configs['sub_command']=True（含 6 条管理员指令）",
          all(m.extras_configs.get("sub_command") is True for m in ba_grp.sub_commands))

    adm_registered = [m.command_name for m in ba_grp.sub_commands if m.permission == "admin"]
    pub_registered = [m.command_name for m in ba_grp.sub_commands if m.permission != "admin"]
    check("管理员权限严格仅授予 6 条维护指令", adm_registered, expected_adm)
    check("23 条查询指令为所有人可用权限", pub_registered, expected_pub)

    # 验证 _harness 确实复刻了 AstrBot 4.29.4 装饰器顺序敏感性（写反会丢失 sub_command）
    import astrbot.api.event as _ab_ev
    _tmp_grp = _ab_ev.filter.command_group("_selftest_order_grp")(lambda self: None)

    @_tmp_grp.command("_bad_order_cmd")
    @_ab_ev.filter.permission_type(_ab_ev.filter.PermissionType.ADMIN)
    async def _bad_order_fn(self, event):
        """反向装饰器自证"""

    _bad_meta = _tmp_grp.sub_commands[0]
    check("桩忠实复刻：permission_type 写在内层时确实丢失 sub_command",
          _bad_meta.extras_configs.get("sub_command") is True, False)
    H.COMMAND_GROUPS.pop("_selftest_order_grp", None)
    H.STAR_HANDLERS.pop(_bad_meta.handler_full_name, None)

    # AST 核验 main.py 中管理员装饰器顺序与无冲突 @filter.command
    _main_ast = ast.parse(open(os.path.join(H.PLUGIN_SRC, "main.py"), encoding="utf-8").read())
    _cls_ast = next(n for n in _main_ast.body if isinstance(n, ast.ClassDef) and n.name == "BAWikiPlugin")
    _bad_ast_orders = []
    for _node in _cls_ast.body:
        if isinstance(_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _dnames = [
                f"{getattr(d.func.value, 'id', '')}.{d.func.attr}"
                for d in _node.decorator_list
                if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
            ]
            if "filter.permission_type" in _dnames and "ba_group.command" in _dnames:
                if _dnames.index("filter.permission_type") > _dnames.index("ba_group.command"):
                    _bad_ast_orders.append(_node.name)
    check("main.py AST 核验：所有管理员指令 permission_type 均在 ba_group.command 外层", _bad_ast_orders, [])

    # 别名无重复 + 不与任何 SchaleDB 角色名冲突
    _seen_toks = {}
    _dup_toks = []
    for _m in ba_grp.sub_commands:
        for _t in (_m.command_name, *_m.aliases):
            _tl = _t.lower()
            if _tl in _seen_toks:
                _dup_toks.append((_tl, _seen_toks[_tl], _m.command_name))
            _seen_toks[_tl] = _m.command_name
    check("27 条子指令及别名全局零重复", _dup_toks, [])
    check("REGISTERED_SUBCOMMAND_TOKENS 覆盖全部已注册词条",
          set(_seen_toks.keys()), set(main.REGISTERED_SUBCOMMAND_TOKENS))
    _name_collisions = [
        (sid, lang, nm_v)
        for sid, lmap in nm.items()
        for lang, nm_v in (lmap or {}).items()
        if nm_v and nm_v.strip().lower() in _seen_toks
    ]
    check("子指令及别名与 SchaleDB 角色名零冲突", _name_collisions, [])

    # WebUI 改名兜底：_extract_subcommand_args 剥离自定义组名/子指令名
    check("WebUI 改名兼容 _extract_subcommand_args",
          main._extract_subcommand_args("blue prop 若藻 Lv90", "面板"), "面板 若藻 Lv90")
    check("保留局外面板触发词",
          main._extract_subcommand_args("ba 局外面板 若藻", "面板", aliases={"局外面板"}, preserve_aliases={"局外面板"}),
          "局外面板 若藻")
    check("保留清缓存触发词",
          main._extract_subcommand_args("ba 清缓存", "刷新数据", aliases={"清缓存"}, preserve_aliases={"清缓存"}),
          "清缓存")

    # AstrBot 4.29.4 完整链路调度仿真（priority=0 子指令 -> priority=-10 fuzzy_listener）
    ev_tree = asyncio.run(H.dispatch_astrbot_event(inst, "/ba"))
    check("仅发 /ba 返回指令组树并截断",
          bool(ev_tree.results) and "ba 指令组下有如下指令" in ev_tree.results[0] and ev_tree.is_stopped())

    ev_sub_sk = asyncio.run(H.dispatch_astrbot_event(inst, "/ba 技能 若藻 ns"))
    check("规范子指令 /ba 技能 若藻 ns 命中且不重复",
          len(ev_sub_sk.results) == 1 and "普通技能(NS)" in ev_sub_sk.results[0] and ev_sub_sk.is_stopped())

    ev_sub_st = asyncio.run(H.dispatch_astrbot_event(inst, "/ba 局外面板 若藻"))
    check("别名子指令 /ba 局外面板 若藻 只出局外面板",
          len(ev_sub_st.results) == 1 and "【局外面板" in ev_sub_st.results[0] and "【局内面板" not in ev_sub_st.results[0])

    ev_sub_bt = asyncio.run(H.dispatch_astrbot_event(inst, "/ba 局内面板 若藻"))
    check("别名子指令 /ba 局内面板 若藻 只出局内面板",
          len(ev_sub_bt.results) == 1 and "【局内面板" in ev_sub_bt.results[0] and "【局外面板" not in ev_sub_bt.results[0])

    ev_sub_help = asyncio.run(H.dispatch_astrbot_event(inst, "/ba 帮助"))
    check("规范子指令 /ba 帮助 含公开与管理员分级说明",
          len(ev_sub_help.results) == 1 and "【查询指令（所有人可用）】" in ev_sub_help.results[0]
          and "【维护指令（仅管理员可用）】" in ev_sub_help.results[0])

    # /ba <角色> [槽位] 低优先级兜底：开启与关闭 fuzzy 时均正常且零重复
    ev_fb_on = asyncio.run(H.dispatch_astrbot_event(inst, "/ba 若藻 ns"))
    check("/ba 若藻 ns 兜底命中（fuzzy 开启）且零重复",
          len(ev_fb_on.results) == 1 and "普通技能(NS)" in ev_fb_on.results[0] and ev_fb_on.is_stopped())

    ev_fb_en = asyncio.run(H.dispatch_astrbot_event(inst, "/ba Swimsuit Hoshino ex"))
    check("/ba Swimsuit Hoshino ex 兜底命中带空格英文名",
          len(ev_fb_en.results) == 1 and "星野（泳装）" in ev_fb_en.results[0] and "EX技能" in ev_fb_en.results[0])

    inst.config = {"fuzzy": {"enable": False}}
    ev_fb_off = asyncio.run(H.dispatch_astrbot_event(inst, "/ba 若藻 ns"))
    check("关闭 fuzzy 后 /ba 若藻 ns 兜底依然可用",
          len(ev_fb_off.results) == 1 and "普通技能(NS)" in ev_fb_off.results[0] and ev_fb_off.is_stopped())
    inst.config = {}

    # 管理员权限分级 + 防绕过 + 防 WebUI 禁用复活
    for adm_cmd in (
        "/ba 字体", "/ba 卡片状态", "/ba 卡片预生成 停止",
        "/ba 卡片重绘 若藻", "/ba 刷新数据 缓存", "/ba 清缓存", "/ba 清缓存 素材",
        "/ba 卡片 若藻 重绘",
    ):
        ev_deny = asyncio.run(H.dispatch_astrbot_event(inst, adm_cmd, is_admin=False))
        check(f"非管理员执行 {adm_cmd} 被拦截",
              bool(ev_deny.results) and ("权限" in ev_deny.results[0] or "管理员" in ev_deny.results[0]) and ev_deny.is_stopped())

    # 管理员直跑维护指令（清缓存各分类 / 停止无运行预构建任务 / 卡片重绘）
    ev_adm_cache = asyncio.run(H.dispatch_astrbot_event(inst, "/ba 清缓存", is_admin=True))
    check("管理员执行 /ba 清缓存 成功",
          len(ev_adm_cache.results) == 1 and "已清理内存缓存" in ev_adm_cache.results[0] and "仅执行缓存清理" in ev_adm_cache.results[0])

    ev_adm_cache_q = asyncio.run(H.dispatch_astrbot_event(inst, "/ba 清缓存 查询", is_admin=True))
    check("管理员执行 /ba 清缓存 查询 成功",
          len(ev_adm_cache_q.results) == 1 and "Arona / B站查询缓存" in ev_adm_cache_q.results[0])

    ev_adm_cache_bad = asyncio.run(H.dispatch_astrbot_event(inst, "/ba 清缓存 未知参数", is_admin=True))
    check("管理员执行 /ba 清缓存 非法参数给用法",
          len(ev_adm_cache_bad.results) == 1 and "用法：/ba 清缓存" in ev_adm_cache_bad.results[0])

    ev_adm_stop = asyncio.run(H.dispatch_astrbot_event(inst, "/ba 卡片预生成 停止", is_admin=True))
    check("管理员执行 /ba 卡片预生成 停止 成功",
          len(ev_adm_stop.results) == 1 and "卡片预构建任务" in ev_adm_stop.results[0])

    _cs_rendered = ren_mod.card_store_status({
        "total_students": 283, "ready": 283, "stale": 0, "missing": 0, "with_review": 278,
        "total_size_mb": 120.5, "assets_size_mb": 45.2, "db_size_mb": 0.4,
        "schema_version": "2", "latest_rendered_ts": time.time(), "avg_render_ms": 380, "running": False,
    })
    check("render.card_store_status 含排版版本/素材体积/渲染统计",
          "排版 v2" in _cs_rendered and "图标素材 45.2 MB" in _cs_rendered and "平均耗时 380 ms" in _cs_rendered)

    # WebUI 禁用子指令后，低优先级兜底绝不复活被禁用的子指令（包括公开和管理员指令）
    ev_dis_pub = asyncio.run(
        H.dispatch_astrbot_event(inst, "/ba 面板 若藻", is_admin=False, disabled_subcommands={"面板"})
    )
    check("WebUI 禁用 /ba 面板 后兜底不复活", (ev_dis_pub.results, ev_dis_pub.is_stopped()), ([], False))

    ev_dis_adm = asyncio.run(
        H.dispatch_astrbot_event(inst, "/ba 刷新数据 缓存", is_admin=True, disabled_subcommands={"刷新数据"})
    )
    check("WebUI 禁用 /ba 刷新数据 后兜底不复活", (ev_dis_adm.results, ev_dis_adm.is_stopped()), ([], False))

    # 免斜杠泛指令路径也绝不绕过管理员权限守卫
    ev_fuz_adm = asyncio.run(H.run_fuzzy(inst, "卡片状态", is_group=False, wake=False, is_admin=False))
    check("免斜杠『卡片状态』拦截非管理员",
          bool(ev_fuz_adm.results) and "仅限管理员" in ev_fuz_adm.results[0])
    ev_fuz_font = asyncio.run(H.run_fuzzy(inst, "ba 字体", is_group=False, wake=False, is_admin=False))
    check("免斜杠『ba 字体』拦截非管理员",
          bool(ev_fuz_font.results) and "仅限管理员" in ev_fuz_font.results[0])
    ev_fuz_rb = asyncio.run(H.run_fuzzy(inst, "ba 卡片重绘 若藻", is_group=False, wake=False, is_admin=False))
    check("免斜杠『ba 卡片重绘』拦截非管理员",
          bool(ev_fuz_rb.results) and "仅限管理员" in ev_fuz_rb.results[0])
    ev_fuz_cc = asyncio.run(H.run_fuzzy(inst, "ba 清缓存", is_group=False, wake=False, is_admin=False))
    check("免斜杠『ba 清缓存』拦截非管理员",
          bool(ev_fuz_cc.results) and "仅限管理员" in ev_fuz_cc.results[0])
finally:
    inst._kick_review_sync = _orig_inst_review_kick
    arona_mod.assist_players = orig_assist
    arona_mod.rank_players = orig_rank
    arona_mod.raid_summary = orig_raid_summary
    arona_mod.player_detail = orig_player_detail
    arona_mod.player_rank = orig_player_rank
    arona_mod.refresh_friend = orig_refresh_friend
    bili_mod.search = orig_bili_search

# ---------------------------------------------------------------- 16. 独立设置面板与监视运维后端 panel_api.py
section("16) 运行监视大盘与运维后端 panel_api.py（18 路由 / 6流10表 / 缓存清理 / 严苛脱敏）")
panel_dir = os.path.join(H.DATA_ROOT, "panel-test")
panel_font_dir = os.path.join(H.DATA_ROOT, "panel-font-test")
shutil.rmtree(panel_dir, ignore_errors=True)
shutil.rmtree(panel_font_dir, ignore_errors=True)
os.makedirs(panel_dir)
os.makedirs(panel_font_dir)

# 复制全部 10 张 SchaleDB 表 + kivo 缓存用于离线全功能监视大盘验证
for _fn in (schale.STUDENTS_FILE, schale.NAMES_FILE, schale.META_FILE,
            schale.EQUIP_FILE, schale.ITEMS_FILE, schale.FURNITURE_FILE,
            schale.STAGES_FILE, schale.RAIDS_FILE, schale.SUMMONS_FILE,
            schale.LOCALIZATION_FILE, schale.CONFIG_FILE, kivo.CACHE_FILE):
    _sp = os.path.join(DATA_DIR, _fn)
    if os.path.exists(_sp):
        shutil.copy2(_sp, os.path.join(panel_dir, _fn))

# 写入模拟测评卡索引（含 8.0 / 8.1 双版本分布）与本地缓存图，供监视与清理校验
_panel_rev_idx = rc.index_path(panel_dir)
json.dump({
    "updated": int(time.time()) - 3600,
    "source": "test",
    "attribution": "test-rev",
    "articles": [{"id": 1, "title": "角色评分8.1版"}],
    "entries": {
        "10033": {"name": "若藻", "raw_name": "若藻", "image": "https://cdnimg-v2.gamekee.com/fake/1.png", "article": 1, "version": 8.1},
        "10045": {"name": "星野（泳装）", "raw_name": "星野(泳装)", "image": "https://cdnimg-v2.gamekee.com/fake/2.png", "article": 1, "version": 8.0},
    },
}, open(_panel_rev_idx, "w", encoding="utf-8"), ensure_ascii=False)
os.makedirs(rc.image_dir(panel_dir), exist_ok=True)
with open(os.path.join(rc.image_dir(panel_dir), "sample_rev.png"), "wb") as _rf:
    _rf.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 2048)

# 16.1 AstrBotConfig 保留与 18 条路由注册 + 旧版无 register_web_api 降级
fake_cfg = H.FakeAstrBotConfig({
    "fuzzy": {"enable": True, "group_require_wake": True, "bare_student": True},
    "assist": {"default_max_friends": 45, "ask_type_if_missing": True},
    "card": {"include_review_card": True, "prebuild": False},
    "review": {"enable": True},
    "font": {"auto_download": False, "mirror_prefix": ""},
}, async_save=True)
ctx_ok = H.FakeContext(support_web_api=True)
p_inst = H.new_instance(main, panel_dir, config=fake_cfg, context=ctx_ok)
p_inst.font_dir = panel_font_dir
p_inst._kick_review_sync = lambda: None

check("main.py 保留原 AstrBotConfig 对象（未转普通 dict）", p_inst.config is fake_cfg and p_inst._plugin_config is fake_cfg)
check("独立监控运维面板注册 18 条 Web API（7 GET + 11 POST）", len(ctx_ok.web_apis), 18)
_reg_paths = [r["path"] for r in ctx_ok.web_apis]
check("18 条路由路径全部唯一", len(set(_reg_paths)), 18)
check("18 条路由全部以 /astrbot_plugin_ba_wiki/ 开头",
      all(p.startswith(f"/{H.PLUGIN_NAME}/") for p in _reg_paths))
check("新增 panel/monitor 与 panel/cache/clear 路由已注册",
      f"/{H.PLUGIN_NAME}/panel/monitor" in _reg_paths and f"/{H.PLUGIN_NAME}/panel/cache/clear" in _reg_paths)
check("向下兼容保留 /font/status 与 /font/download",
      f"/{H.PLUGIN_NAME}/font/status" in _reg_paths and f"/{H.PLUGIN_NAME}/font/download" in _reg_paths)

ctx_legacy = H.FakeContext(support_web_api=False)
p_legacy = H.new_instance(main, panel_dir, config={}, context=ctx_legacy)
check("不支持 register_web_api 时优雅降级返回 0", panel_mod.register_panel_apis(p_legacy), 0)

# 16.2 GET overview / settings & Schema 一致性
def _no_top_data(resp):
    return isinstance(resp, dict) and "data" not in resp

ov_res = asyncio.run(H.call_web_api(ctx_ok, "GET", "panel/overview"))
check("GET panel/overview ok 且无顶层 data 键", ov_res.get("ok") is True and _no_top_data(ov_res))
check("overview 含学生数与 persisted_supported=True",
      ov_res["summary"]["students"] > 200 and ov_res.get("persisted_supported") is True)

st_get = asyncio.run(H.call_web_api(ctx_ok, "GET", "panel/settings"))
check("GET panel/settings ok 且无顶层 data 键", st_get.get("ok") is True and _no_top_data(st_get))
_conf_schema = json.loads(open(os.path.join(H.PLUGIN_SRC, "_conf_schema.json"), encoding="utf-8").read())
_schema_map = {
    f"{g}.{f}": (fi["type"], fi["default"])
    for g, gi in _conf_schema.items()
    for f, fi in (gi.get("items") or {}).items()
}
_panel_map = {
    f"{g['key']}.{f['key']}": (f["type"], f["default"])
    for g in st_get["groups"]
    for f in g["fields"]
}
check("_conf_schema.json 与 panel_api SETTINGS_GROUPS 100% 对齐", _panel_map, _schema_map)

# 16.3 POST settings/save：async 按组深合并 + font.mirror_prefix 热生效 + 白名单校验
orig_fp = font_mod._DEFAULT_MIRROR_PREFIX
try:
    sv_res = asyncio.run(H.call_web_api(
        ctx_ok, "POST", "panel/settings/save",
        body={"values": {
            "fuzzy": {"bare_student": False},
            "assist": {"default_max_friends": 38},
            "font": {"mirror_prefix": "https://mirror.example.org/"},
        }},
    ))
    check("POST panel/settings/save ok 且无顶层 data 键", sv_res.get("ok") is True and _no_top_data(sv_res))
    check("settings/save 调用了 save_config_async 且 persisted=True",
          sv_res.get("persisted") is True and len(fake_cfg.save_calls) == 1 and fake_cfg.save_calls[0][0] == "async")
    check("按组深合并：fuzzy.bare_student=False 且兄弟键 fuzzy.enable/group_require_wake 不丢失",
          (fake_cfg["fuzzy"]["bare_student"], fake_cfg["fuzzy"]["enable"], fake_cfg["fuzzy"]["group_require_wake"]),
          (False, True, True))
    check("按组深合并：assist.default_max_friends=38 且兄弟键 ask_type_if_missing 保留",
          (fake_cfg["assist"]["default_max_friends"], fake_cfg["assist"]["ask_type_if_missing"]),
          (38, True))
    check("font.mirror_prefix 去除末尾斜杠并热更新 font_src",
          fake_cfg["font"]["mirror_prefix"] == "https://mirror.example.org"
          and font_mod._DEFAULT_MIRROR_PREFIX == "https://mirror.example.org")

    # 同步 save_config 回退路径测试
    sync_cfg = H.FakeAstrBotConfig({"fuzzy": {"enable": True, "group_require_wake": True, "bare_student": True}}, async_save=False)
    ctx_sync = H.FakeContext(support_web_api=True)
    p_sync = H.new_instance(main, panel_dir, config=sync_cfg, context=ctx_sync)
    p_sync.font_dir = panel_font_dir
    sv_sync = asyncio.run(H.call_web_api(ctx_sync, "POST", "panel/settings/save", body={"fuzzy.enable": False}))
    check("无 save_config_async 时回退调用同步 save_config",
          sv_sync.get("ok") is True and sv_sync.get("persisted") is True
          and sync_cfg.save_calls[-1][0] == "sync" and sync_cfg["fuzzy"]["enable"] is False
          and sync_cfg["fuzzy"]["group_require_wake"] is True)

    # 非法参数白名单拒绝（必须返回 status="error"）
    for bad_label, bad_body in (
        ("空载荷", {}),
        ("未知分组", {"evil_group": {"x": 1}}),
        ("未知字段", {"fuzzy": {"evil_key": True}}),
        ("布尔传整型", {"fuzzy": {"enable": 1}}),
        ("整型传布尔", {"assist": {"default_max_friends": True}}),
        ("好友数越界", {"assist": {"default_max_friends": 99}}),
        ("非法协议前缀", {"font": {"mirror_prefix": "ftp://bad.example"}}),
        ("含空白控制符前缀", {"font": {"mirror_prefix": "https://a.com/ bad"}}),
    ):
        err_r = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/settings/save", body=bad_body))
        check(f"配置白名单拦截 {bad_label}", err_r.get("ok") is False and err_r.get("status") == "error")
finally:
    font_mod.configure(DATA_DIR, mirror_prefix=orig_fp)

# 16.4 别名表管理（实时解析校验、_说明 保留、新增/编辑/删除并立即 directory.invalidate 生效）
al_init = asyncio.run(H.call_web_api(ctx_ok, "GET", "panel/aliases"))
check("GET panel/aliases ok 且无顶层 data 键", al_init.get("ok") is True and _no_top_data(al_init))

pv_ok = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/aliases/preview", body={"target": "若藻"}))
check("POST panel/aliases/preview 命中学生", pv_ok.get("ok") is True and pv_ok.get("valid") is True and pv_ok.get("resolved_id") == "10033")

pv_bad = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/aliases/preview", body={"target": "若澡"}))
check("POST panel/aliases/preview 错字给候选", pv_bad.get("ok") is True and pv_bad.get("valid") is False and bool(pv_bad.get("suggest")))

al_add = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/aliases/save", body={"alias": "面板测试狐狸", "target": "若藻"}))
check("POST panel/aliases/save 新增成功", al_add.get("ok") is True and _no_top_data(al_add) and al_add["item"]["valid"] is True)
check("新增别名免重载立即被 directory.resolve 解析命中",
      dir_mod.resolve(panel_dir, "面板测试狐狸").get("matches", [{}])[0].get("id"), "10033")
_raw_al_file = json.loads(open(os.path.join(panel_dir, dir_mod.ALIAS_FILE), encoding="utf-8").read())
check("aliases.json 保留 _说明 注释键", "_说明" in _raw_al_file and _raw_al_file.get("面板测试狐狸") == "若藻")

al_edit = asyncio.run(H.call_web_api(
    ctx_ok, "POST", "panel/aliases/save",
    body={"alias": "面板测试水叔", "target": "水星野", "old_alias": "面板测试狐狸"},
))
check("编辑别名重命名并更新目标立即生效",
      al_edit.get("ok") is True and dir_mod.resolve(panel_dir, "面板测试水叔").get("matches", [{}])[0].get("id") == "10045"
      and not dir_mod.resolve(panel_dir, "面板测试狐狸").get("ok"))

al_bad_key = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/aliases/save", body={"alias": "_evil", "target": "若藻"}))
check("禁止以 _ 开头别名覆盖注释键", al_bad_key.get("ok") is False and al_bad_key.get("status") == "error")

al_del = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/aliases/delete", body={"alias": "面板测试水叔"}))
check("POST panel/aliases/delete 删除成功且立即失效",
      al_del.get("ok") is True and _no_top_data(al_del) and not dir_mod.resolve(panel_dir, "面板测试水叔").get("ok"))
check("删除后 aliases.json 仍保留 _说明",
      "_说明" in json.loads(open(os.path.join(panel_dir, dir_mod.ALIAS_FILE), encoding="utf-8").read()))

# 16.5 卡片库状态 / 启停 / 单卡重绘测试
_orig_card_prefetch2 = card_mod._AssetStore.prefetch
_orig_pb_all2 = card_mod.prebuild_all
card_mod._AssetStore.prefetch = lambda self, reqs: None
try:
    cs_res = asyncio.run(H.call_web_api(ctx_ok, "GET", "panel/cards/status"))
    check("GET panel/cards/status ok 且无顶层 data 键", cs_res.get("ok") is True and _no_top_data(cs_res) and cs_res["total_students"] > 200)

    ct_ok = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/cards/test", body={"keyword": "若藻", "force": True}))
    check("POST panel/cards/test 命中若藻并回显编码/排版版本/渲染时间/耗时",
          ct_ok.get("ok") is True and _no_top_data(ct_ok) and bool(ct_ok.get("card_code"))
          and ct_ok.get("id") == "10033"
          and ct_ok.get("schema_version") == str(card_mod.CARD_SCHEMA_VERSION)
          and ct_ok.get("schema_version_label") == f"v{card_mod.CARD_SCHEMA_VERSION}"
          and bool(ct_ok.get("rendered_at")) and float(ct_ok.get("rendered_ts") or 0) > 0)
    check("cards/test 不泄露服务器绝对目录路径",
          panel_dir not in json.dumps(ct_ok, ensure_ascii=False))

    cs_after_one = asyncio.run(H.call_web_api(ctx_ok, "GET", "panel/cards/status"))
    check("cards/status 暴露排版版本/最新与最早渲染时间/平均耗时/明细",
          cs_after_one.get("schema_version_label") == f"v{card_mod.CARD_SCHEMA_VERSION}"
          and bool(cs_after_one.get("latest_rendered_at"))
          and bool(cs_after_one.get("earliest_rendered_at"))
          and cs_after_one.get("avg_render_ms", 0) > 0
          and len(cs_after_one.get("recent_items") or []) >= 1
          and isinstance(cs_after_one.get("missing_items"), list)
          and isinstance(cs_after_one.get("stale_items"), list)
          and isinstance(cs_after_one.get("run_state"), dict))

    # 再次单卡强刷，验证 rendered_ts 更新
    time.sleep(0.05)
    ct_ok2 = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/cards/test", body={"keyword": "若藻", "force": True}))
    check("再次单卡强制重绘刷新 rendered_ts 时间戳",
          ct_ok2.get("ok") is True and float(ct_ok2.get("rendered_ts") or 0) >= float(ct_ok.get("rendered_ts") or 0))

    ct_miss = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/cards/test", body={"keyword": "若澡"}))
    check("POST panel/cards/test 错字返回候选", ct_miss.get("ok") is False and bool(ct_miss.get("suggest")))

    # 测试 prebuild 启动与 stop 停止
    _pb_gate = threading.Event()
    def _mock_pb_wait(dd, **kw):
        se = kw.get("stop_event")
        _pb_gate.set()
        for _ in range(30):
            if se is not None and se.is_set():
                return {"ok": True, "total": 1, "built": 0, "skipped": 0, "failed": 0, "stopped": True, "elapsed_s": 0.0}
            time.sleep(0.03)
        return {"ok": True, "total": 1, "built": 0, "skipped": 0, "failed": 0, "stopped": False, "elapsed_s": 0.9}

    card_mod.prebuild_all = _mock_pb_wait

    async def _test_panel_card_start_stop():
        r_start = await H.call_web_api(ctx_ok, "POST", "panel/cards/prebuild", body={"force": False})
        await asyncio.to_thread(_pb_gate.wait, 2.0)
        r_dup = await H.call_web_api(ctx_ok, "POST", "panel/cards/prebuild", body={"force": False})
        r_stop = await H.call_web_api(ctx_ok, "POST", "panel/cards/stop", body={})
        if p_inst._card_task is not None:
            try:
                await p_inst._card_task
            except BaseException:
                pass
        return r_start, r_dup, r_stop

    r_pb_start, r_pb_dup, r_pb_stop = asyncio.run(_test_panel_card_start_stop())
    check("POST panel/cards/prebuild 启动成功", r_pb_start.get("ok") is True and r_pb_start.get("started") is True)
    check("运行中重复点击增量预生成提示 already_running", r_pb_dup.get("ok") is True and r_pb_dup.get("already_running") is True)
    check("POST panel/cards/stop 中止运行中任务", r_pb_stop.get("ok") is True and r_pb_stop.get("was_running") is True)
finally:
    card_mod._AssetStore.prefetch = _orig_card_prefetch2
    card_mod.prebuild_all = _orig_pb_all2

# 16.6 数据源状态 / 同步 + arona.icu 严苛脱敏测试（中转模式 + 直连 Token + 异常栈清洗）
_FAKE_PROXY_HOST = "10.99.88.77"
_FAKE_PROXY_URL = f"https://{_FAKE_PROXY_HOST}:8443"
_FAKE_PROXY_KEY = "SUPER_SECRET_PROXY_KEY_XYZ987"
_FAKE_TOKEN_USER = "987654321"
_FAKE_TOKEN_PASS = "SECRET_ARONA_TOKEN_ABC999"
_FAKE_TOKEN = f"{_FAKE_TOKEN_USER}:{_FAKE_TOKEN_PASS}"
_SECRETS_ALL = (
    _FAKE_PROXY_HOST, _FAKE_PROXY_URL, _FAKE_PROXY_KEY,
    _FAKE_TOKEN, _FAKE_TOKEN_USER, _FAKE_TOKEN_PASS,
)

_proxy_p = os.path.join(panel_dir, arona_mod.PROXY_FILE)
_tok_p = os.path.join(panel_dir, "arona_token.txt")
json.dump({"url": _FAKE_PROXY_URL, "key": _FAKE_PROXY_KEY}, open(_proxy_p, "w", encoding="utf-8"))
open(_tok_p, "w", encoding="utf-8").write(_FAKE_TOKEN)

_orig_raid_seasons = arona_mod.raid_seasons
_orig_schale_refresh = schale.refresh
_orig_font_ensure = font_mod.ensure
try:
    src_st = asyncio.run(H.call_web_api(ctx_ok, "GET", "panel/sources/status"))
    src_dump = json.dumps(src_st, ensure_ascii=False)
    check("GET panel/sources/status ok 且无顶层 data 键", src_st.get("ok") is True and _no_top_data(src_st))
    check("arona 中转模式识别准确", src_st["arona"]["mode"] == "proxy" and src_st["arona"]["proxy_key_configured"] is True)
    check("sources/status 零明文密钥/主机泄露", all(sec not in src_dump for sec in _SECRETS_ALL))

    # 1) 中转模式连通成功
    arona_mod.raid_seasons = lambda srv, dd=None: [
        {"season": 76, "boss": "格武拉", "startTime": "2026-01-01 04:00", "endTime": "2026-01-08 04:00"}
    ]
    ac_ok = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/sources/arona/check", body={"server": 1}))
    ac_ok_dump = json.dumps(ac_ok, ensure_ascii=False)
    check("POST panel/sources/arona/check 连通成功且无顶层 data 键",
          ac_ok.get("ok") is True and ac_ok.get("reachable") is True and _no_top_data(ac_ok))
    check("arona/check 成功响应零密钥/主机泄露", all(sec not in ac_ok_dump for sec in _SECRETS_ALL))

    # 2) 中转模式异常含 URL/IP/X-Proxy-Key/ba-token 必须全部脱敏！
    def _boom_arona(srv, dd=None):
        raise RuntimeError(
            f"connect failed to {_FAKE_PROXY_URL}/api/season/list "
            f"host={_FAKE_PROXY_HOST} X-Proxy-Key: {_FAKE_PROXY_KEY} "
            f"Authorization: ba-token {_FAKE_TOKEN}"
        )

    arona_mod.raid_seasons = _boom_arona
    ac_err = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/sources/arona/check", body={"server": 1}))
    ac_err_dump = json.dumps(ac_err, ensure_ascii=False)
    check("arona/check 失败响应 reachable=False", ac_err.get("ok") is False and ac_err.get("reachable") is False)
    check("arona/check 报错严苛脱敏（URL/IP/ProxyKey/Token 零残留）",
          all(sec not in ac_err_dump for sec in _SECRETS_ALL))

    # 3) 删除 proxy 文件 -> 切换直连 Token 模式再检一次脱敏
    os.remove(_proxy_p)
    src_direct = asyncio.run(H.call_web_api(ctx_ok, "GET", "panel/sources/status"))
    src_direct_dump = json.dumps(src_direct, ensure_ascii=False)
    check("arona 直连模式识别准确", src_direct["arona"]["mode"] == "direct" and src_direct["arona"]["configured"] is True)
    check("直连模式 sources/status 零明文 Token 泄露", all(sec not in src_direct_dump for sec in _SECRETS_ALL))

    # 4) 数据源同步接口（schaledb / all 离线模拟 + 非法 source 拒绝）
    schale.refresh = lambda dd: False
    _orig_kivo_recs_sync = kivo.records
    _orig_rc_cards_sync = rc.cards
    kivo.records = lambda dd, refresh=True, force=False: []
    rc.cards = lambda dd, refresh=True, force=False, log=None: {"entries": {"10033": {"version": 8.1}}}
    try:
        sy_sc = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/sources/sync", body={"source": "schaledb", "force": False}))
        check("POST panel/sources/sync(schaledb) 成功", sy_sc.get("ok") is True and sy_sc.get("source") == "schaledb" and _no_top_data(sy_sc))

        async def _sync_all_and_wait():
            r_all = await H.call_web_api(ctx_ok, "POST", "panel/sources/sync", body={"source": "all", "force": False})
            if p_inst._kivo_task is not None:
                await p_inst._kivo_task
            return r_all

        sy_all = asyncio.run(_sync_all_and_wait())
        check("POST panel/sources/sync(all) 成功汇总三源且无顶层 data 键",
              sy_all.get("ok") is True and sy_all.get("source") == "all" and _no_top_data(sy_all)
              and isinstance(sy_all.get("schaledb"), dict)
              and isinstance(sy_all.get("kivo"), dict)
              and isinstance(sy_all.get("review"), dict))
    finally:
        kivo.records = _orig_kivo_recs_sync
        rc.cards = _orig_rc_cards_sync
    sy_bad = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/sources/sync", body={"source": "unknown_src"}))
    check("POST panel/sources/sync 非法源报错", sy_bad.get("ok") is False and sy_bad.get("status") == "error")

    # 16.6b 监视大盘 GET panel/monitor 全景遥测（6 流 / 10 表 / 下次更新倒计时 / 8 内存 / 6 磁盘 / 脱敏）
    # 恢复 proxy 文件以确保代理+Token 双凭据同时在磁盘上受脱敏与白名单保护验证
    json.dump({"url": _FAKE_PROXY_URL, "key": _FAKE_PROXY_KEY}, open(_proxy_p, "w", encoding="utf-8"))
    # 预填内存与磁盘素材缓存
    arona_mod._cache_set(arona_mod._cache, "mon_test_k", {"code": 200}, 300, 256)
    arona_mod._cache_set(arona_mod._assist_cache, "mon_assist_k", {"ok": True}, 300, 256)
    bili_mod._CACHE["mon_bili_k"] = (time.time(), [{"title": "x"}])
    p_inst._state_set("umo-mon-1", {"sid": 10033, "page": 1, "total_pages": 2})
    p_inst._pending_assist_set("umo-mon-2", {"sid": 10033, "name": "若藻", "server": 1, "filters": {}})
    p_inst._pending_player_set("umo-mon-3", {"code": "p6xq9v2", "refresh": False, "kind": "intl", "choices": arona_mod.INTL_SERVER_CHOICES})
    os.makedirs(card_mod.assets_dir(panel_dir), exist_ok=True)
    with open(os.path.join(card_mod.assets_dir(panel_dir), "dummy_icon.png"), "wb") as _af:
        _af.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 4096)

    mon = asyncio.run(H.call_web_api(ctx_ok, "GET", "panel/monitor"))
    mon_dump = json.dumps(mon, ensure_ascii=False)
    check("GET panel/monitor ok 且无顶层 data 键", mon.get("ok") is True and _no_top_data(mon))
    check("panel/monitor 严苛脱敏（零 URL/IP/ProxyKey/Token 泄露）",
          all(sec not in mon_dump for sec in _SECRETS_ALL))
    check("panel/monitor 覆盖 6 条数据流",
          [r["key"] for r in mon.get("stream_rows") or []],
          ["schaledb", "kivo", "review", "arona", "bilibili", "font"])
    check("panel/monitor 覆盖 SchaleDB 10 张表且全就绪",
          len(mon.get("schaledb_tables") or []) == 10
          and mon["kpis"]["schale_tables_total"] == 10
          and mon["kpis"]["schale_tables_ready"] == 10)
    check("schaledb.cache_stats()['keys'] 跨平台正确提取文件名（无 Windows 盘符截断）",
          all(k.endswith(".json") for k in schale.cache_stats()["keys"]) and len(schale.cache_stats()["keys"]) > 0)
    check("panel/monitor 暴露 gamekee 角评版本分布 8.1/8.0 与本地图数",
          mon["streams"]["review"]["version_dist"] == {"8.1": 1, "8.0": 1}
          and mon["streams"]["review"]["cached_image_count"] == 1)
    check("panel/monitor 暴露 bilibili 与 font 体积/缺字统计",
          mon["streams"]["bilibili"]["cache_entries"] >= 1
          and "total_size_mb" in mon["streams"]["font"]
          and "missing_count" in mon["streams"]["font"])
    check("panel/monitor 暴露全局下次自动更新倒计时与 4 项周期明细",
          len(mon.get("schedules") or []) == 4
          and bool((mon.get("next_auto_update") or {}).get("next_at"))
          and bool((mon.get("next_auto_update") or {}).get("schedule_note")))
    check("panel/monitor 暴露卡片排版版本与最新渲染时间",
          mon["kpis"]["cards_schema_version_label"] == f"v{card_mod.CARD_SCHEMA_VERSION}"
          and bool(mon["kpis"]["cards_latest_rendered_at"]))
    check("panel/monitor 覆盖 8 项内存缓存与 6 项白名单磁盘缓存",
          [r["key"] for r in mon.get("memory_caches") or []]
          == ["schaledb", "directory", "kivo", "arona_api", "arona_assist", "bilibili", "card_mem", "sessions"]
          and [r["key"] for r in mon.get("disk_caches") or []]
          == ["cards_prebuilt", "card_assets", "review_cards", "cards_index_db", "data_json", "fonts"])

    # 16.6c 管理员缓存清理 POST panel/cache/clear（计数真实归零 + 零删凭据/别名/成品图/索引）
    _prebuilt_before = [f for f in os.listdir(card_mod.prebuilt_dir(panel_dir)) if f.endswith(".png")]

    cc_q = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/cache/clear", body={"target": "query"}))
    check("POST panel/cache/clear(query) 清空 arona+bilibili 且保留活跃会话",
          cc_q.get("ok") is True and _no_top_data(cc_q)
          and cc_q["cleared_entries"] >= 3
          and arona_mod.cache_stats()["total_entries"] == 0
          and bili_mod.cache_stats()["entries"] == 0
          and p_inst.session_cache_stats()["total"] == 3
          and p_inst.session_cache_stats()["pending_players"] == 1)

    cc_s = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/cache/clear", body={"target": "sessions"}))
    check("POST panel/cache/clear(sessions) 清空翻页与追问会话（含 _pending_player）",
          cc_s.get("ok") is True and cc_s["cleared_entries"] == 3
          and p_inst.session_cache_stats()["total"] == 0
          and p_inst._pending_player_get("umo-mon-3") is None)

    cc_m = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/cache/clear", body={"target": "memory"}))
    check("POST panel/cache/clear(memory) 内存总条目真实归零",
          cc_m.get("ok") is True and _no_top_data(cc_m)
          and cc_m["before"]["memory_total"] > 0 and cc_m["after"]["memory_total"] == 0)

    cc_a = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/cache/clear", body={"target": "card_assets"}))
    check("POST panel/cache/clear(card_assets) 清空图标素材目录",
          cc_a.get("ok") is True and cc_a["deleted_files"] == 1 and cc_a["freed_bytes"] > 0
          and card_mod._scan_dir_files(card_mod.assets_dir(panel_dir))[0] == 0)

    cc_r = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/cache/clear", body={"target": "review_images"}))
    check("POST panel/cache/clear(review_images) 清空测评卡本地图但保留索引",
          cc_r.get("ok") is True and cc_r["deleted_files"] == 1 and cc_r["freed_bytes"] > 0
          and os.path.isfile(_panel_rev_idx))

    cc_bad = asyncio.run(H.call_web_api(ctx_ok, "POST", "panel/cache/clear", body={"target": "evil_dir"}))
    check("POST panel/cache/clear 拦截非法 target", cc_bad.get("ok") is False and cc_bad.get("status") == "error")

    check("缓存清理绝不触碰凭据/别名表/成品图/SQLite 索引",
          os.path.isfile(_proxy_p) and os.path.isfile(_tok_p)
          and os.path.isfile(os.path.join(panel_dir, dir_mod.ALIAS_FILE))
          and os.path.isfile(card_mod.db_path(panel_dir))
          and [f for f in os.listdir(card_mod.prebuilt_dir(panel_dir)) if f.endswith(".png")] == _prebuilt_before)
    check("运维环形日志记录全部维护动作",
          isinstance(cc_r.get("logs"), list) and any(x.get("action") == "cache_clear" for x in cc_r["logs"]))

    # 16.7 字体管理旧路由向下兼容 + mirror_prefix 透传 + 体积/缺字字段
    ft_st = asyncio.run(H.call_web_api(ctx_ok, "GET", "font/status"))
    check("GET font/status 向下兼容且含 total_size_mb/missing_count 且无顶层 data 键",
          isinstance(ft_st, dict) and "files" in ft_st and "total_size_mb" in ft_st
          and "missing_count" in ft_st and _no_top_data(ft_st))
    _dl_seen = []
    def _fake_font_ensure(fdir, force=False, log=None, *, mirror_prefix=None):
        _dl_seen.append((str(fdir), bool(force), mirror_prefix))
        return {"ok": True, "files": {}, "actions": ["mock ok"], "errors": [], "elapsed": 0.1, "summary": "ok"}

    font_mod.ensure = _fake_font_ensure
    ft_dl = asyncio.run(H.call_web_api(ctx_ok, "POST", "font/download", body={"force": True}))
    check("POST font/download 向下兼容且透传配置 mirror_prefix",
          ft_dl.get("ok") is True and _no_top_data(ft_dl)
          and _dl_seen == [(panel_font_dir, True, "https://mirror.example.org")])
finally:
    arona_mod.raid_seasons = _orig_raid_seasons
    schale.refresh = _orig_schale_refresh
    font_mod.ensure = _orig_font_ensure
    shutil.rmtree(panel_dir, ignore_errors=True)
    shutil.rmtree(panel_font_dir, ignore_errors=True)

# ---------------------------------------------------------------- 17. 侧边栏 i18n、Bridge 顺序与前端静态安全审计
section("17) 侧边栏 i18n / Bridge 加载顺序 / pages/settings/ 静态与 XSS 审计")
check("不存在 views/ 目录（避免屏蔽 pages/）", os.path.exists(os.path.join(H.PLUGIN_SRC, "views")), False)
check("已移除旧 pages/font/（单入口无割裂）", os.path.exists(os.path.join(H.PLUGIN_SRC, "pages", "font")), False)

# 17.1 侧边栏与组件页 i18n 规范校验（规避 AstrBot 4.29.4 serialize_plugin_page 硬编码 pages.<name> 坑）
for _loc, _want_title in (("zh-CN", "蔚蓝档案数值查询"), ("en-US", "Blue Archive Wiki")):
    _i18n_p = os.path.join(H.PLUGIN_SRC, ".astrbot-plugin", "i18n", f"{_loc}.json")
    check(f".astrbot-plugin/i18n/{_loc}.json 存在", os.path.isfile(_i18n_p))
    if os.path.isfile(_i18n_p):
        _i18n_d = json.loads(open(_i18n_p, encoding="utf-8").read())
        check(f"i18n/{_loc} 含 metadata.display_name", _i18n_d.get("metadata", {}).get("display_name"), _want_title)
        check(f"i18n/{_loc} 同时声明 views.settings 与 pages.settings 标题",
              (_i18n_d.get("views", {}).get("settings", {}).get("title"),
               _i18n_d.get("pages", {}).get("settings", {}).get("title")),
              (_want_title, _want_title))

_settings_dir = os.path.join(H.PLUGIN_SRC, "pages", "settings")
for _fname in ("index.html", "style.css", "app.js"):
    check(f"pages/settings/{_fname} 存在", os.path.isfile(os.path.join(_settings_dir, _fname)))

_html_txt = open(os.path.join(_settings_dir, "index.html"), encoding="utf-8").read()
_css_txt = open(os.path.join(_settings_dir, "style.css"), encoding="utf-8").read()
_js_txt = open(os.path.join(_settings_dir, "app.js"), encoding="utf-8").read()

# 17.2 Bridge 加载顺序致命竞态回归校验（根治 const bridge = null 首屏崩坏 Bug）
_bridge_pos = _html_txt.find("/api/plugin/page/bridge-sdk.js")
_appjs_pos = _html_txt.find("./app.js")
check("index.html 显式声明 bridge-sdk.js 且位于 ./app.js 之前",
      _bridge_pos >= 0 and _appjs_pos > _bridge_pos)
check("index.html 中 ./app.js 使用 defer 或 type='module'",
      bool(re.search(r'<script\b[^>]*\b(?:defer|type="module")[^>]*src="\./app\.js"', _html_txt)))
check("index.html 默认首屏激活运行监视 Tab（tab-monitor）",
      'data-tab="monitor"' in _html_txt and 'id="tab-monitor"' in _html_txt
      and 'class="tab-panel active" id="tab-monitor"' in _html_txt)
check("app.js 不在顶层冻结 const bridge（使用动态 getBridge()）",
      not re.search(r"\bconst\s+bridge\s*=", _js_txt) and "function getBridge()" in _js_txt
      and "DOMContentLoaded" in _js_txt)

_VOID_TAGS = {"meta", "link", "input", "br", "hr", "img", "area", "base", "col", "embed", "param", "source", "track", "wbr"}


class _StrictHTMLAudit(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.ids = set()
        self.dup_ids = []
        self.inline_events = []
        self.errors = []

    def handle_starttag(self, tag, attrs):
        ad = dict(attrs)
        if "id" in ad:
            if ad["id"] in self.ids:
                self.dup_ids.append(ad["id"])
            self.ids.add(ad["id"])
        for k in ad:
            if k.lower().startswith("on"):
                self.inline_events.append((tag, k))
        if tag not in _VOID_TAGS:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in _VOID_TAGS:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"mismatch </{tag}>")
        else:
            self.stack.pop()

    def handle_startendtag(self, tag, attrs):
        ad = dict(attrs)
        if "id" in ad:
            if ad["id"] in self.ids:
                self.dup_ids.append(ad["id"])
            self.ids.add(ad["id"])
        for k in ad:
            if k.lower().startswith("on"):
                self.inline_events.append((tag, k))


_ha = _StrictHTMLAudit()
_ha.feed(_html_txt)
check("index.html 标签严格闭合无语法错误", (_ha.stack, _ha.errors), ([], []))
check("index.html 无重复 DOM ID", _ha.dup_ids, [])
check("index.html 无内联 on* 事件属性", _ha.inline_events, [])

_js_dom_ids = set(re.findall(r'\$\("([^"]+)"\)', _js_txt))
check("app.js 引用的全部 DOM ID 在 index.html 中存在", sorted(_js_dom_ids - _ha.ids), [])

_XSS_SINKS = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function")
check("app.js 零危险 XSS 拼接/执行 sink", [s for s in _XSS_SINKS if s in _js_txt], [])
check("pages/settings/* 零外链 CDN URL", re.findall(r"https?://[^\s'\"<>]+", _html_txt + _css_txt + _js_txt), [])

_js_get_eps = sorted(set(re.findall(r'apiGet\("([^"]+)"\)', _js_txt)))
_js_post_eps = sorted(set(re.findall(r'apiPost\("([^"]+)"', _js_txt)))
_py_get_eps = sorted(r["path"][len(f"/{H.PLUGIN_NAME}/"):] for r in ctx_ok.web_apis if "GET" in r["methods"])
_py_post_eps = sorted(r["path"][len(f"/{H.PLUGIN_NAME}/"):] for r in ctx_ok.web_apis if "POST" in r["methods"])
check("前端 apiGet 端点与后端 GET 路由 100% 一一匹配", _js_get_eps, _py_get_eps)
check("前端 apiPost 端点与后端 POST 路由 100% 一一匹配", _js_post_eps, _py_post_eps)
check("前端端点不带插件名前缀或开头斜杠",
      all(not ep.startswith("/") and H.PLUGIN_NAME not in ep for ep in (*_js_get_eps, *_js_post_eps)))

_meta_txt = open(os.path.join(H.PLUGIN_SRC, "metadata.yaml"), encoding="utf-8").read()
check("metadata.yaml 声明 astrbot_version", "astrbot_version:" in _meta_txt)
check("_conf_schema.json 已清理废弃字段 font.open_page", "open_page" not in json.dumps(_conf_schema))

# ---------------------------------------------------------------- 18. 双层轮询与按域故障转移回归
section("18) 双层轮询与按域故障转移（层1 proxy.py 多Key + 层2 arona.py 多源池 + 2×2=4Key 联合 E2E）")
import importlib.util as _ilu
import urllib.error as _urllib_error
import urllib.request as _urllib_request
from http.server import BaseHTTPRequestHandler as _BaseHTTPHandler, ThreadingHTTPServer as _ThreadingHTTPServer

_proxy_py_path = os.path.join(H.PLUGIN_SRC, "deploy", "docker", "proxy.py")
check("deploy/docker/proxy.py 存在", os.path.isfile(_proxy_py_path))
_proxy_spec = _ilu.spec_from_file_location("_selftest_arona_relay_proxy", _proxy_py_path)
_proxy_mod = _ilu.module_from_spec(_proxy_spec)
_proxy_spec.loader.exec_module(_proxy_mod)

check("proxy.py 版本跟随主版本 0.9.1", _proxy_mod.VERSION, "0.9.1")
check("proxy.py domain_of 正确划分 friends 与 raid",
      [_proxy_mod.domain_of(p) for p in ("/api/friends/find", "/api/friends/assist_query?x=1", "/api/season/list", "/api/v2/rank/list_top")],
      ["friends", "friends", "raid", "raid"])

_e2e_dir = os.path.join(H.DATA_ROOT, "dual-layer-e2e")
shutil.rmtree(_e2e_dir, ignore_errors=True)
os.makedirs(_e2e_dir)


def _bump_write(path: str, content: str, step: int = 1) -> None:
    """写入文件并显式推进 mtime_ns，避免同毫秒内重写触发相同 stat 签名。"""
    with open(path, "w", encoding="utf-8") as _f:
        _f.write(content)
    st = os.stat(path)
    ns = st.st_mtime_ns + step * 2_000_000_000
    os.utime(path, ns=(ns, ns))


class _MockAronaUpstream(_ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        self.req_lock = threading.Lock()
        self.calls: list[tuple[str, str]] = []
        # (token, domain) -> (http_status, payload_dict)
        self.rules: dict[tuple[str, str], tuple[int, dict]] = {}
        # (path) -> (http_status, payload_dict)
        self.path_rules: dict[str, tuple[int, dict]] = {}
        super().__init__(("127.0.0.1", 0), _MockAronaUpstreamHandler)


class _MockAronaUpstreamHandler(_BaseHTTPHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        _body = self.rfile.read(length) if length else b""
        auth = (self.headers.get("Authorization") or "").strip()
        tok = auth[len("ba-token "):].strip() if auth.startswith("ba-token ") else ""
        path = self.path.split("?", 1)[0]
        dom = "friends" if path.startswith("/api/friends/") else "raid"

        srv = self.server
        with srv.req_lock:
            srv.calls.append((tok, path))
            rule = srv.path_rules.get(path) or srv.rules.get((tok, dom)) or srv.rules.get((tok, "*"))

        if rule is not None:
            status, payload = rule
        else:
            status, payload = 200, {"code": 200, "data": {"ok": True, "path": path, "domain": dom, "via": "mock-upstream"}}

        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _start_bg_server(srv) -> tuple[threading.Thread, str]:
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    host, port = srv.server_address
    return t, f"http://{host}:{port}"


def _stop_bg_server(srv, th: threading.Thread) -> None:
    try:
        srv.shutdown()
    except Exception:
        pass
    try:
        srv.server_close()
    except Exception:
        pass
    th.join(timeout=2.0)


_local_opener = _urllib_request.build_opener(_urllib_request.ProxyHandler({}))


def _local_http(method: str, url: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = "application/json"
    req = _urllib_request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _local_opener.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "ignore"))
    except _urllib_error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8", "ignore"))


_orig_min_interval = arona_mod.MIN_INTERVAL
_orig_urlopen_18 = arona_mod.urllib.request.urlopen
_orig_no_proxy = os.environ.get("NO_PROXY")
_orig_no_proxy_lo = os.environ.get("no_proxy")
_bg_servers: list[tuple[object, threading.Thread]] = []

try:
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ["no_proxy"] = "127.0.0.1,localhost"
    arona_mod.MIN_INTERVAL = 0.0
    arona_mod.clear_cache()

    # ---------- 18.1 层 1：deploy/docker/proxy.py 单源多 Key 回归 ----------
    _up1 = _MockAronaUpstream()
    _up1_t, _up1_url = _start_bg_server(_up1)
    _bg_servers.append((_up1, _up1_t))

    _L1_K0 = "100001001:L1_SECRET_TOKEN_ALPHA"
    _L1_K1 = "100001002:L1_SECRET_TOKEN_BETA"
    _L1_K2 = "100001003:L1_SECRET_TOKEN_GAMMA"
    _L1_PKEY = "L1_SHARED_PROXY_KEY_998877"
    _L1_SECRETS = (
        _L1_K0, _L1_K1, _L1_K2, _L1_PKEY,
        "100001001", "100001002", "100001003",
        "L1_SECRET_TOKEN_ALPHA", "L1_SECRET_TOKEN_BETA", "L1_SECRET_TOKEN_GAMMA",
    )

    _l1_tok_file = os.path.join(_e2e_dir, "l1_tokens.txt")
    _l1_logs: list[str] = []
    _l1_clock = [1000.0]

    # (a) 单行旧格式向后兼容
    _bump_write(_l1_tok_file, _L1_K0 + "\n", step=1)
    _l1_pool = _proxy_mod.TokenPool(
        _l1_tok_file,
        strategy="round_robin",
        cooldown_4003=600.0,
        cooldown_ban=3600.0,
        clock=lambda: _l1_clock[0],
        log_fn=_l1_logs.append,
    )
    _l1_srv = _proxy_mod.Server(
        ("127.0.0.1", 0),
        _proxy_mod.Handler,
        pool=_l1_pool,
        shared_key=_L1_PKEY,
        upstream=_up1_url,
        opener=_local_opener,
    )
    _l1_t, _l1_url = _start_bg_server(_l1_srv)
    _bg_servers.append((_l1_srv, _l1_t))

    _st, _hz1 = _local_http("GET", _l1_url + "/healthz")
    check("层1 单行兼容：/healthz ok=True 且保留旧字段+新增池字段",
          _st == 200 and _hz1.get("ok") is True and _hz1.get("version") == "0.9.1"
          and _hz1.get("token_loaded") is True and _hz1.get("shared_key_set") is True
          and _hz1.get("token_count") == 1 and _hz1.get("healthy_friends") == 1 and _hz1.get("healthy_raid") == 1)

    _st, _r1 = _local_http("POST", _l1_url + "/api/season/list", {"server": 1}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 单行兼容：POST /api/season/list 200 且使用 K0",
          _st == 200 and _r1.get("code") == 200 and _up1.calls[-1] == (_L1_K0, "/api/season/list"))

    # (b) mtime 热加载升级为双 key（含空行、注释、空白与重复行去重）
    _bump_write(
        _l1_tok_file,
        f"\n# 注释行应忽略\n  {_L1_K0}  \n\n{_L1_K1}\n{_L1_K0}\n# 尾部注释\n",
        step=2,
    )
    _st, _hz2 = _local_http("GET", _l1_url + "/healthz")
    check("层1 mtime 热加载：去重+去注释后 token_count=2",
          _st == 200 and _hz2.get("token_count") == 2 and len(_hz2.get("slots") or []) == 2)

    # 双 key 轮询（friends 域）
    _up1.calls.clear()
    _local_http("POST", _l1_url + "/api/friends/find", {"server": 1, "friend": "a"}, {"X-Proxy-Key": _L1_PKEY})
    _local_http("POST", _l1_url + "/api/friends/find", {"server": 1, "friend": "b"}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 双 Key round_robin 均匀轮询 K0 -> K1",
          [c[0] for c in _up1.calls], [_L1_K0, _L1_K1])

    # (c) K0 friends 4003 自动切 K1，且 K0 仍可服务 raid
    _up1.calls.clear()
    _up1.rules[(_L1_K0, "friends")] = (200, {"code": 4003, "message": "quota exhausted"})
    _st_f, _rf = _local_http("POST", _l1_url + "/api/friends/find", {"server": 1, "friend": "c"}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 K0 friends 4003 单请求自动切 K1 返回 200",
          _st_f == 200 and _rf.get("code") == 200 and [c[0] for c in _up1.calls] == [_L1_K0, _L1_K1])
    _st_hz, _hz_cd = _local_http("GET", _l1_url + "/healthz")
    check("层1 仅 friends 冷却：healthy_friends=1, healthy_raid=2",
          (_hz_cd.get("healthy_friends"), _hz_cd.get("healthy_raid")) == (1, 2)
          and _hz_cd["slots"][0]["friends_cooldown_s"] > 0 and _hz_cd["slots"][0]["raid_cooldown_s"] == 0)

    # raid 域仍可走 K0（按域完全隔离）
    _up1.calls.clear()
    _local_http("POST", _l1_url + "/api/season/list", {"server": 1}, {"X-Proxy-Key": _L1_PKEY})
    _local_http("POST", _l1_url + "/api/season/list", {"server": 1}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 K0 friends 冷却期间仍正常服务 raid",
          set(c[0] for c in _up1.calls), {_L1_K0, _L1_K1})

    # (d) 全冷却探测恢复（K1 也 4003 后，进入全冷却再恢复 K0 应由最短冷却槽探测恢复）
    _l1_clock[0] += 50.0  # 让 K0 剩余冷却 < K1
    _up1.rules[(_L1_K1, "friends")] = (429, {"code": 4003, "message": "quota exhausted K1"})
    _st_all4003, _r_all4003 = _local_http("POST", _l1_url + "/api/friends/find", {"server": 1, "friend": "d"}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 全部槽 friends 4003 返回真实 4003 响应体",
          _st_all4003 == 429 and _r_all4003.get("code") == 4003)
    # 恢复 K0，此时两槽均在冷却但 K0 剩余更短 -> 自动探测 K0 成功并清冷却
    _up1.rules.pop((_L1_K0, "friends"), None)
    _up1.calls.clear()
    _st_prb, _r_prb = _local_http("POST", _l1_url + "/api/friends/find", {"server": 1, "friend": "e"}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 全冷却时探测剩余最短槽 K0 恢复 200 并清冷却",
          _st_prb == 200 and _r_prb.get("code") == 200 and [c[0] for c in _up1.calls] == [_L1_K0]
          and _local_http("GET", _l1_url + "/healthz")[1]["slots"][0]["friends_cooldown_s"] == 0)

    # (e) 确定性业务码 3025 不切换、不重试
    _up1.rules.clear()
    _up1.path_rules["/api/friends/find"] = (200, {"code": 3025, "message": "好友码不存在"})
    _up1.calls.clear()
    _st_3025, _r_3025 = _local_http("POST", _l1_url + "/api/friends/find", {"server": 1, "friend": "none"}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 确定性业务码 3025 原样透传且绝不切槽重试",
          _st_3025 == 200 and _r_3025.get("code") == 3025 and len(_up1.calls) == 1)
    _up1.path_rules.clear()

    # (f) K0 4005 / K1 4007 全局隔离绝不重打，全隔离直接返回 503 且零上游请求
    _l1_pool.strategy = "failover"
    _up1.rules[(_L1_K0, "*")] = (200, {"code": 4005, "message": "ip banned"})
    _up1.calls.clear()
    _st_b1, _r_b1 = _local_http("POST", _l1_url + "/api/season/list", {"server": 1}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 failover：K0 返回 4005 自动切 K1 成功",
          _st_b1 == 200 and _r_b1.get("code") == 200 and [c[0] for c in _up1.calls] == [_L1_K0, _L1_K1])
    _up1.calls.clear()
    _local_http("POST", _l1_url + "/api/season/list", {"server": 1}, {"X-Proxy-Key": _L1_PKEY})
    _local_http("POST", _l1_url + "/api/friends/find", {"server": 1, "friend": "x"}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 K0 4005 隔离后两域均绝不重打 K0",
          all(c[0] == _L1_K1 for c in _up1.calls) and len(_up1.calls) == 2)

    _up1.rules[(_L1_K1, "*")] = (200, {"code": 4007, "message": "token invalid"})
    _st_b2, _r_b2 = _local_http("POST", _l1_url + "/api/season/list", {"server": 1}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 K1 4007 也被全局隔离", _r_b2.get("code") == 4007)
    _up1.calls.clear()
    _st_q503, _r_q503 = _local_http("POST", _l1_url + "/api/season/list", {"server": 1}, {"X-Proxy-Key": _L1_PKEY})
    check("层1 全槽隔离返回 HTTP 503 且绝不向发上游探测",
          _st_q503 == 503 and _up1.calls == [])

    # (g) mtime 热加载替换/新增 key 自动清零隔离，旧 key 移除清理；ARONA_TOKENS 无文件兜底
    _bump_write(_l1_tok_file, f"{_L1_K2}\n", step=3)
    _st_hz3, _hz3 = _local_http("GET", _l1_url + "/healthz")
    check("层1 mtime 热加载替换新 key 自动清零旧隔离并收缩为 1 槽",
          _hz3.get("token_count") == 1 and _hz3.get("healthy_friends") == 1
          and _hz3.get("healthy_raid") == 1 and _hz3["slots"][0]["quarantined_s"] == 0)

    _env_pool = _proxy_mod.TokenPool(
        os.path.join(_e2e_dir, "nonexistent_tokens.txt"),
        env_tokens=f"{_L1_K0}, {_L1_K1}\n{_L1_K0}",
        log_fn=_l1_logs.append,
    )
    check("层1 无文件时 ARONA_TOKENS 逗号/换行兜底解析去重", _env_pool.tokens(), [_L1_K0, _L1_K1])

    # (h) 层 1 全链路零明文泄露校验
    _l1_dump = json.dumps([_hz1, _hz2, _hz_cd, _hz3, _r_q503], ensure_ascii=False) + "\n".join(_l1_logs)
    check("层1 /healthz + 错误响应 + 日志零明文 token/QQ/共享密钥泄露",
          all(sec not in _l1_dump for sec in _L1_SECRETS))

    # ---------- 18.2 层 2：clients/arona.py 多外部源池 + panel_api 脱敏回归 ----------
    _l2_dir = os.path.join(_e2e_dir, "l2_pool")
    os.makedirs(_l2_dir, exist_ok=True)
    _l2_proxy_file = os.path.join(_l2_dir, arona_mod.PROXY_FILE)

    _S0_URL = "https://relay-alpha.secret.internal:8443"
    _S0_KEY = "L2_KEY_ALPHA_SECRET_111"
    _S1_URL = "https://10.88.77.66:9443"
    _S1_KEY = "L2_KEY_BETA_SECRET_222"
    _S2_URL = "https://disabled-node.secret.internal"
    _S2_KEY = "L2_KEY_DISABLED_SECRET_333"
    _L2_SECRETS = (
        _S0_URL, "relay-alpha.secret.internal", _S0_KEY,
        _S1_URL, "10.88.77.66", _S1_KEY,
        _S2_URL, "disabled-node.secret.internal", _S2_KEY,
    )

    # (a) 旧单源兼容
    _bump_write(_l2_proxy_file, json.dumps({"url": _S0_URL, "key": _S0_KEY}), step=1)
    check("层2 旧单源格式 _proxy_cfg 向后兼容", arona_mod._proxy_cfg(_l2_dir), (_S0_URL, _S0_KEY))
    check("层2 旧单源格式 proxy_pool_status source_count=1", arona_mod.proxy_pool_status(_l2_dir)["source_count"], 1)

    # (b) 简洁数组格式 + 过滤空 url / enabled=false
    _bump_write(
        _l2_proxy_file,
        json.dumps([
            {"url": _S0_URL, "key": _S0_KEY},
            {"url": "", "key": "ignored"},
            {"url": _S2_URL, "key": _S2_KEY, "enabled": False},
            {"url": _S1_URL, "key": _S1_KEY},
        ]),
        step=2,
    )
    _pool_arr = arona_mod._proxy_pool(_l2_dir)
    check("层2 数组格式解析过滤空 url 与 enabled=false",
          len(_pool_arr["endpoints"]) == 2 and _pool_arr["strategy"] == "round_robin"
          and [e["id"] for e in _pool_arr["endpoints"]] == ["source#0", "source#1"])

    # (c) 推荐多源对象格式（含恶意敏感 name 脱敏校验）
    _bump_write(
        _l2_proxy_file,
        json.dumps({
            "strategy": "round_robin",
            "cooldown_4003": 300,
            "cooldown_error": 60,
            "cooldown_ban": 1800,
            "proxies": [
                {"name": "relay-1", "url": _S0_URL, "key": _S0_KEY, "enabled": True},
                {"name": "https://10.88.77.66:9443", "url": _S1_URL, "key": _S1_KEY, "enabled": True},
                {"name": "disabled-bak", "url": _S2_URL, "key": _S2_KEY, "enabled": False},
            ],
        }),
        step=3,
    )
    _st_l2 = arona_mod.proxy_pool_status(_l2_dir)
    check("层2 推荐多源对象解析且敏感 name 自动脱敏为 source#1",
          _st_l2["mode"] == "proxy" and _st_l2["source_count"] == 2
          and [_s["label"] for _s in _st_l2["sources"]] == ["relay-1", "source#1"])
    check("层2 proxy_pool_status 零 URL/IP/Key 泄露",
          all(sec not in json.dumps(_st_l2, ensure_ascii=False) for sec in _L2_SECRETS))

    # (d) 层 2 轮询 / failover / 按域 4003 / 502 / 401 / 4005 / 3025 / mtime 热加载行为
    _l2_calls: list[tuple[str, str]] = []
    _l2_behaviors: dict[tuple[str, str], object] = {}

    def _mock_l2_urlopen(req, timeout=25):
        u = getattr(req, "full_url", str(req))
        base = _S0_URL if u.startswith(_S0_URL) else (_S1_URL if u.startswith(_S1_URL) else u)
        path = u[len(base):]
        dom = arona_mod._quota_domain(path)
        _l2_calls.append((base, path))
        beh = _l2_behaviors.get((base, dom)) or _l2_behaviors.get((base, path)) or _l2_behaviors.get((base, "*"))
        if callable(beh):
            return beh(u)
        if isinstance(beh, Exception):
            raise beh
        if isinstance(beh, dict):
            return _FakeJsonResp(beh)
        return _FakeJsonResp({"code": 200, "data": [{"ok": True}]})

    arona_mod.urllib.request.urlopen = _mock_l2_urlopen
    try:
        arona_mod.clear_cache()
        # round_robin 轮询
        arona_mod._post("/api/friends/find", {"server": 1, "friend": "u1"}, _l2_dir, use_cache=False)
        arona_mod._post("/api/friends/find", {"server": 1, "friend": "u2"}, _l2_dir, use_cache=False)
        check("层2 round_robin 在源0与源1间轮询",
              [c[0] for c in _l2_calls], [_S0_URL, _S1_URL])

        # 源0 friends 4003 自动切源1，且源0仍可服务 raid
        _l2_calls.clear()
        _l2_behaviors[(_S0_URL, "friends")] = {"code": 4003, "message": "quota exhausted"}
        _r_sw = arona_mod._post("/api/friends/find", {"server": 1, "friend": "u3"}, _l2_dir, use_cache=False)
        check("层2 源0 friends 4003 自动切源1成功",
              _r_sw.get("code") == 200 and [c[0] for c in _l2_calls] == [_S0_URL, _S1_URL])
        _ps_after_4003 = arona_mod.proxy_pool_status(_l2_dir)
        check("层2 源0 仅 friends 冷却：healthy_friends=1, healthy_raid=2",
              (_ps_after_4003["healthy_friends"], _ps_after_4003["healthy_raid"]), (1, 2))
        _l2_calls.clear()
        arona_mod._post("/api/season/list", {"server": 1}, _l2_dir, use_cache=False)
        arona_mod._post("/api/season/list", {"server": 2}, _l2_dir, use_cache=False)
        check("层2 源0 friends 冷却时 raid 域仍正常轮询两源",
              set(c[0] for c in _l2_calls), {_S0_URL, _S1_URL})

        # 源0 HTTP 502 自动切源1
        arona_mod.clear_cache()
        _l2_behaviors.clear()
        _l2_calls.clear()
        _l2_behaviors[(_S0_URL, "*")] = arona_mod.urllib.error.HTTPError(
            _S0_URL + "/api/season/list", 502, "Bad Gateway", {}, _io.BytesIO(b"bad gateway")
        )
        _r_502 = arona_mod._post("/api/season/list", {"server": 1}, _l2_dir, use_cache=False)
        check("层2 源0 HTTP 502 短冷却并自动切源1成功",
              _r_502.get("code") == 200 and [c[0] for c in _l2_calls] == [_S0_URL, _S1_URL]
              and arona_mod.proxy_pool_status(_l2_dir)["sources"][0]["error_cooldown_s"] > 0)

        # 源0 4005 / 401 长隔离不探测，切换源1
        arona_mod.clear_cache()
        _l2_behaviors.clear()
        _l2_calls.clear()
        _l2_behaviors[(_S0_URL, "*")] = {"code": 4005, "message": f"banned {_S0_URL} {_S0_KEY}"}
        _r_4005 = arona_mod._post("/api/friends/find", {"server": 1, "friend": "u4"}, _l2_dir, use_cache=False)
        check("层2 源0 4005 长隔离并自动切源1成功",
              _r_4005.get("code") == 200 and arona_mod.proxy_pool_status(_l2_dir)["sources"][0]["quarantined_s"] > 0)
        _l2_calls.clear()
        arona_mod._post("/api/season/list", {"server": 1}, _l2_dir, use_cache=False)
        check("层2 源0 隔离后后续请求绝不重打源0", [c[0] for c in _l2_calls], [_S1_URL])

        # 3025 确定性业务码不切源、不重试
        arona_mod.clear_cache()
        _l2_behaviors.clear()
        _l2_calls.clear()
        _l2_behaviors[(_S0_URL, "*")] = {"code": 3025, "message": "好友码不存在"}
        _err_3025 = ""
        try:
            arona_mod._post("/api/friends/find", {"server": 1, "friend": "missing"}, _l2_dir, use_cache=False)
        except Exception as _e:
            _err_3025 = str(_e)
        check("层2 3025 不切换源、不重试且报错保留业务信息",
              len(_l2_calls) == 1 and "好友码不存在" in _err_3025)

        # HTTP 401 中转密钥错误触发长隔离 -> mtime 热加载换新 key 自动清旧隔离并切 failover
        arona_mod.clear_cache()
        _l2_behaviors.clear()
        _l2_calls.clear()
        _l2_behaviors[(_S0_URL, "*")] = arona_mod.urllib.error.HTTPError(
            _S0_URL + "/api/season/list", 401, "Unauthorized", {}, _io.BytesIO(b'{"code":401,"message":"bad key"}')
        )
        _r_401 = arona_mod._post("/api/season/list", {"server": 1}, _l2_dir, use_cache=False)
        check("层2 源0 HTTP 401 长隔离并自动切源1成功",
              _r_401.get("code") == 200 and arona_mod.proxy_pool_status(_l2_dir)["sources"][0]["quarantined_s"] > 0)

        # failover 策略 + mtime 热加载清除被改源的旧隔离
        _bump_write(
            _l2_proxy_file,
            json.dumps({
                "strategy": "failover",
                "proxies": [
                    {"name": "primary", "url": _S0_URL, "key": _S0_KEY + "_ROTATED", "enabled": True},
                    {"name": "backup", "url": _S1_URL, "key": _S1_KEY, "enabled": True},
                ],
            }),
            step=4,
        )
        _l2_behaviors.clear()
        _l2_calls.clear()
        arona_mod._post("/api/season/list", {"server": 1}, _l2_dir, use_cache=False)
        arona_mod._post("/api/season/list", {"server": 2}, _l2_dir, use_cache=False)
        _ps_after_reload = arona_mod.proxy_pool_status(_l2_dir)
        check("层2 failover 始终优先走健康主源且 mtime 热加载自动清旧隔离",
              [c[0] for c in _l2_calls] == [_S0_URL, _S0_URL]
              and _ps_after_reload["strategy"] == "failover"
              and _ps_after_reload["sources"][0]["quarantined_s"] == 0)

        # panel/monitor 与 panel/sources/status 暴露多源池状态且零明文泄露
        _p_ctx2 = H.FakeContext(support_web_api=True)
        _p_inst2 = H.new_instance(main, _l2_dir, config={"font": {"auto_download": False}, "review": {"enable": False}}, context=_p_ctx2)
        _p_inst2.font_dir = _l2_dir
        _p_inst2._kick_review_sync = lambda: None
        _mon2 = asyncio.run(H.call_web_api(_p_ctx2, "GET", "panel/monitor"))
        _src2 = asyncio.run(H.call_web_api(_p_ctx2, "GET", "panel/sources/status"))
        _mon2_dump = json.dumps({"mon": _mon2, "src": _src2}, ensure_ascii=False)
        _ar2 = _mon2["streams"]["arona"]
        check("层2 panel/monitor 暴露多源池脱敏字段（source_count/strategy/healthy_*）",
              _ar2["mode"] == "proxy" and _ar2["source_count"] == 2 and _ar2["strategy"] == "failover"
              and _ar2["healthy_friends"] == 2 and _ar2["healthy_raid"] == 2
              and _src2["arona"]["source_count"] == 2)
        check("层2 panel/monitor + sources/status 严苛脱敏（零 URL/IP/Key 泄露，含禁用源）",
              all(sec not in _mon2_dump for sec in _L2_SECRETS))
    finally:
        arona_mod.urllib.request.urlopen = _orig_urlopen_18
        arona_mod.clear_cache()

    # ---------- 18.3 双层联合端到端测试（2 个真实 proxy.py × 2 Key = 4 Key + mock 上游） ----------
    _up_e2e = _MockAronaUpstream()
    _up_e2e_t, _up_e2e_url = _start_bg_server(_up_e2e)
    _bg_servers.append((_up_e2e, _up_e2e_t))

    _A1, _A2 = "200001001:E2E_KEY_A1", "200001002:E2E_KEY_A2"
    _B1, _B2 = "200002001:E2E_KEY_B1", "200002002:E2E_KEY_B2"
    _R1_PKEY, _R2_PKEY = "E2E_RELAY1_SECRET_KEY", "E2E_RELAY2_SECRET_KEY"

    _tok_r1 = os.path.join(_e2e_dir, "r1_tokens.txt")
    _tok_r2 = os.path.join(_e2e_dir, "r2_tokens.txt")
    _bump_write(_tok_r1, f"{_A1}\n{_A2}\n", step=1)
    _bump_write(_tok_r2, f"{_B1}\n{_B2}\n", step=1)

    _e2e_logs: list[str] = []
    _pool_r1 = _proxy_mod.TokenPool(_tok_r1, strategy="round_robin", cooldown_4003=600.0, cooldown_ban=3600.0, log_fn=_e2e_logs.append)
    _pool_r2 = _proxy_mod.TokenPool(_tok_r2, strategy="round_robin", cooldown_4003=600.0, cooldown_ban=3600.0, log_fn=_e2e_logs.append)

    _srv_r1 = _proxy_mod.Server(("127.0.0.1", 0), _proxy_mod.Handler, pool=_pool_r1, shared_key=_R1_PKEY, upstream=_up_e2e_url, opener=_local_opener)
    _srv_r2 = _proxy_mod.Server(("127.0.0.1", 0), _proxy_mod.Handler, pool=_pool_r2, shared_key=_R2_PKEY, upstream=_up_e2e_url, opener=_local_opener)
    _t_r1, _url_r1 = _start_bg_server(_srv_r1)
    _t_r2, _url_r2 = _start_bg_server(_srv_r2)
    _bg_servers.extend([(_srv_r1, _t_r1), (_srv_r2, _t_r2)])

    _e2e_client_dir = os.path.join(_e2e_dir, "client_data")
    os.makedirs(_e2e_client_dir, exist_ok=True)
    _bump_write(
        os.path.join(_e2e_client_dir, arona_mod.PROXY_FILE),
        json.dumps({
            "strategy": "round_robin",
            "cooldown_4003": 300,
            "cooldown_error": 60,
            "cooldown_ban": 1800,
            "proxies": [
                {"name": "relay-1", "url": _url_r1, "key": _R1_PKEY, "enabled": True},
                {"name": "relay-2", "url": _url_r2, "key": _R2_PKEY, "enabled": True},
            ],
        }),
        step=1,
    )

    # 1) 正常情况下 4 次 friends 请求级联轮询覆盖全部 4 把 Key
    _up_e2e.calls.clear()
    for _i in range(4):
        _res_rr = arona_mod._post("/api/friends/find", {"server": 1, "friend": f"f{_i}"}, _e2e_client_dir, use_cache=False)
        check(f"双层E2E 正常轮询第 {_i + 1} 次 200", _res_rr.get("code"), 200)
    check("双层E2E 4 次请求均匀覆盖 2 外部源 × 2 Key = 全部 4 把 Key",
          set(c[0] for c in _up_e2e.calls), {_A1, _A2, _B1, _B2})

    # 2) 逐级耗尽前 3 把 Key 的 friends 额度（A1, A2, B1 -> 4003），单次请求无缝穿透由第 4 把 B2 成功！
    _up_e2e.rules[(_A1, "friends")] = (200, {"code": 4003, "message": "A1 quota exhausted"})
    _up_e2e.rules[(_A2, "friends")] = (200, {"code": 4003, "message": "A2 quota exhausted"})
    _up_e2e.rules[(_B1, "friends")] = (200, {"code": 4003, "message": "B1 quota exhausted"})
    _up_e2e.calls.clear()
    _res_cascade = arona_mod._post("/api/friends/find", {"server": 1, "friend": "cascade_ok"}, _e2e_client_dir, use_cache=False)
    check("双层E2E 前 3 把 Key friends 4003 无缝级联穿透至第 4 把 B2 返回 200",
          _res_cascade.get("code") == 200 and _up_e2e.calls[-1] == (_B2, "/api/friends/find")
          and set(c[0] for c in _up_e2e.calls) == {_A1, _A2, _B1, _B2})

    # 后续 friends 请求直接命中仅剩健康的 relay-2/B2（不再重打已冷却的 A1/A2/B1）
    _up_e2e.calls.clear()
    _res_b2_direct = arona_mod._post("/api/friends/find", {"server": 1, "friend": "direct_b2"}, _e2e_client_dir, use_cache=False)
    check("双层E2E 冷却生效：下一次 friends 直接命中 B2（零多余重试）",
          _res_b2_direct.get("code") == 200 and _up_e2e.calls == [(_B2, "/api/friends/find")])

    # 3) 前 3 把 Key 在 friends 耗尽的同时，依然全部正常服务 raid 域！
    _up_e2e.calls.clear()
    for _srv_id in (1, 2, 3, 5):
        _res_raid = arona_mod._post("/api/season/list", {"server": _srv_id}, _e2e_client_dir, use_cache=False)
        check(f"双层E2E friends 冷却期间 raid(server={_srv_id}) 200", _res_raid.get("code"), 200)
    check("双层E2E 前 3 把 Key 继续正常服务 raid 域（4 把全命中）",
          set(c[0] for c in _up_e2e.calls), {_A1, _A2, _B1, _B2})

    # 4) 检查两台中转 /healthz 与客户端池状态一致且零明文泄露
    _, _hz_r1 = _local_http("GET", _url_r1 + "/healthz")
    _, _hz_r2 = _local_http("GET", _url_r2 + "/healthz")
    _e2e_client_st = arona_mod.proxy_pool_status(_e2e_client_dir)
    check("双层E2E relay-1 /healthz 反映 friends=0/2, raid=2/2",
          (_hz_r1["healthy_friends"], _hz_r1["healthy_raid"], _hz_r1["token_count"]), (0, 2, 2))
    check("双层E2E relay-2 /healthz 反映 friends=1/2, raid=2/2",
          (_hz_r2["healthy_friends"], _hz_r2["healthy_raid"], _hz_r2["token_count"]), (1, 2, 2))
    check("双层E2E 客户端池状态反映 friends=1/2, raid=2/2",
          (_e2e_client_st["healthy_friends"], _e2e_client_st["healthy_raid"], _e2e_client_st["source_count"]), (1, 2, 2))

    # 5) 第 4 把 B2 也 friends 4003 -> 触发全局 friends 域短熔断，而 raid 域仍正常！
    _up_e2e.rules[(_B2, "friends")] = (200, {"code": 4003, "message": "B2 quota exhausted"})
    _err_all4 = ""
    try:
        arona_mod._post("/api/friends/find", {"server": 1, "friend": "all4_out"}, _e2e_client_dir, use_cache=False)
    except Exception as _e:
        _err_all4 = str(_e)
    check("双层E2E 全部 4 把 Key friends 耗尽后触发 friends 域短熔断",
          arona_mod.is_quota_error(_err_all4)
          and arona_mod.quota_cooldown_remaining("friends") > 0
          and arona_mod.quota_cooldown_remaining("raid") == 0)
    _res_raid_after_all4 = arona_mod._post("/api/season/list", {"server": 6}, _e2e_client_dir, use_cache=False)
    check("双层E2E 全部 friends 熔断后 raid 域仍正常 200", _res_raid_after_all4.get("code"), 200)

    _e2e_all_secrets = (_A1, _A2, _B1, _B2, _R1_PKEY, _R2_PKEY, _url_r1, _url_r2)
    _e2e_dump = json.dumps([_hz_r1, _hz_r2, _e2e_client_st, _err_all4], ensure_ascii=False) + "\n".join(_e2e_logs)
    check("双层E2E 全链路状态/日志/报错零明文 Key/Token/中转URL 泄露",
          all(sec not in _e2e_dump for sec in _e2e_all_secrets))
finally:
    for _s, _th in reversed(_bg_servers):
        _stop_bg_server(_s, _th)
    arona_mod.MIN_INTERVAL = _orig_min_interval
    arona_mod.urllib.request.urlopen = _orig_urlopen_18
    arona_mod.clear_cache()
    if _orig_no_proxy is None:
        os.environ.pop("NO_PROXY", None)
    else:
        os.environ["NO_PROXY"] = _orig_no_proxy
    if _orig_no_proxy_lo is None:
        os.environ.pop("no_proxy", None)
    else:
        os.environ["no_proxy"] = _orig_no_proxy_lo
    shutil.rmtree(_e2e_dir, ignore_errors=True)

# ---------------------------------------------------------------- 汇总
print()
print("检查项: %d  失败: %d" % (CHECKS[0], len(FAILS)))
for label, got, want in FAILS:
    print("-" * 60)
    print("FAIL:", label)
    print("  got :", repr(got)[:500])
    print("  want:", repr(want)[:500])
sys.exit(1 if FAILS else 0)
