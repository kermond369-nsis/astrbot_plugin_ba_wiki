#!/usr/bin/env bash
# arona 链路自检：不依赖 QQ，直接用插件自己的客户端验证核心接口（直连 / 单源 / 多源中转池都适用）。
#
# 用法（环境变量二选一，另一个会自动推导）：
#   PLUGINS=<AstrBot>/data/plugins bash tools/arona_check.sh [--raid-only | --status-only]
#   DD=<AstrBot>/data/plugin_data/astrbot_plugin_ba_wiki bash tools/arona_check.sh [--raid-only | --status-only]
# 选项：
#   --raid-only    仅检测总力战 / 大决战，跳过 /api/friends/*（不消耗好友查询额度，推荐日常巡检）
#   --status-only  仅打印脱敏鉴权模式与多源池配置状态（零网络请求）
# 退出码：0 = 正常；1 = 调用失败（看打印的错误码）；2 = 环境不对（缺插件/缺解释器/参数错）
set -u

RAID_ONLY=0
STATUS_ONLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --raid-only)
      RAID_ONLY=1
      ;;
    --status-only|--pool-only)
      STATUS_ONLY=1
      ;;
    -h|--help)
      echo "用法: PLUGINS=<AstrBot>/data/plugins bash $0 [--raid-only | --status-only]"
      echo "  --raid-only    仅测总力战与大决战，跳过 /api/friends/*（不消耗好友查询额度）"
      echo "  --status-only  仅展示当前脱敏模式与多源池状态（不发任何网络请求）"
      exit 0
      ;;
    *)
      echo "未知选项: $1（支持 --raid-only / --status-only / --help）"
      exit 2
      ;;
  esac
  shift
done

PLUGINS=${PLUGINS:-}
DD=${DD:-}
if [ -z "$DD" ] && [ -n "$PLUGINS" ]; then DD=$(dirname "$PLUGINS")/plugin_data/astrbot_plugin_ba_wiki; fi
if [ -z "$PLUGINS" ] && [ -n "$DD" ]; then PLUGINS=$(cd "$(dirname "$DD")/.." 2>/dev/null && pwd)/plugins; fi
if [ -z "$PLUGINS" ] || [ -z "$DD" ]; then
  echo "用法: PLUGINS=<AstrBot>/data/plugins bash $0 [--raid-only | --status-only]   （或指定 DD=<...>/plugin_data/astrbot_plugin_ba_wiki）"
  exit 2
fi
export PLUGINS
# 插件客户端只用标准库，系统 python3 就够；有专用解释器时用 PY=... 覆盖
PY=${PY:-$(command -v python3 || command -v python || true)}

[ -d "$PLUGINS/astrbot_plugin_ba_wiki" ] || { echo "缺插件目录: $PLUGINS/astrbot_plugin_ba_wiki"; exit 2; }
[ -n "$PY" ] || { echo "找不到 python3，请用 PY=/path/to/python 指定"; exit 2; }
[ -x "$PY" ] || { echo "PY 不可执行: $PY"; exit 2; }

cd "$PLUGINS" || exit 2
exec "$PY" - "$DD" "$RAID_ONLY" "$STATUS_ONLY" <<'PY'
import os, sys, time
dd = sys.argv[1]
raid_only = sys.argv[2] == '1'
status_only = sys.argv[3] == '1'
sys.path.insert(0, os.environ['PLUGINS'])
from astrbot_plugin_ba_wiki.clients import arona

pool_st = arona.proxy_pool_status(dd)
print('数据目录 :', dd)
if pool_st.get('mode') == 'proxy':
    sc = int(pool_st.get('source_count') or 0)
    strat = str(pool_st.get('strategy') or 'round_robin')
    strat_zh = '主备(failover)' if strat == 'failover' else '轮询(round_robin)'
    hf = int(pool_st.get('healthy_friends') or 0)
    hr = int(pool_st.get('healthy_raid') or 0)
    if sc > 1:
        print('鉴权模式 : HTTPS 多源中转池（token 由中转机持有，已严格脱敏）')
    else:
        print('鉴权模式 : HTTPS 转发（token 由中转机持有，已严格脱敏）')
    print('中转池   : %d 源 | 策略=%s | 健康 friends=%d/%d raid=%d/%d' % (sc, strat_zh, hf, sc, hr, sc))
    for src in pool_st.get('sources') or []:
        print(
            '  - %s (%s) | key=%s | cd: friends=%ds raid=%ds err=%ds ban=%ds'
            % (
                src.get('id'),
                src.get('label'),
                '已配置' if src.get('key_configured') else '未配置',
                int(src.get('friends_cooldown_s') or 0),
                int(src.get('raid_cooldown_s') or 0),
                int(src.get('error_cooldown_s') or 0),
                int(src.get('quarantined_s') or 0),
            )
        )
else:
    tok, is_test = arona._token(dd)
    print('鉴权模式 : 直连')
    if is_test:
        print('token    : 官方测试 token uuz:uuz（未找到 arona_token.txt / ARONA_TOKEN）')
    else:
        print('token    : 已配置个人 token（%d 字符，已脱敏）' % len(tok))

if status_only:
    sys.exit(0)

def safe_err(exc: Exception) -> str:
    pool = arona._proxy_pool(dd)
    return arona._sanitize_error_text(str(exc), pool.get('endpoints') or [])

def is_fatal_auth(exc: Exception) -> bool:
    s = str(exc)
    return ('4005' in s) or ('4007' in s)

rc = 0

# 1. 总力战综合（赛期 + 档线 + 难度人数 + 榜首）
try:
    rs = arona.raid_summary(1, data_dir=dd)
    tiers = ', '.join('%s=%s(%s)' % (t['label'], t['score'], t['hard'] or '-') for t in rs.get('tier_lines') or [])
    p0 = (rs.get('players') or [{}])[0]
    print('总力战   : S%s %s (%s) | 参与=%s | 榜首=%s | 档线=[%s]' % (
        rs.get('season'), rs.get('boss'), rs.get('status'),
        rs.get('total_players'), p0.get('nickname') or '-', tiers or '无',
    ))
    if rs.get('notice'):
        print('  提示   :', rs['notice'])
except Exception as e:
    rc = 1
    print('总力战   : 失败 ->', type(e).__name__, safe_err(e))
    if is_fatal_auth(e):
        sys.exit(rc)

time.sleep(0.15)

# 2. 大决战赛期 + 档线
try:
    s = arona.current_season(1, dd)
    sid = (s or {}).get('season')
    lines = arona.eliminate_tier_lines(1, sid, dd) if sid is not None else []
    tiers = ', '.join('%s=%s' % (t['label'], t['score']) for t in lines)
    print('大决战   : S%s | 档线=[%s]' % (sid, tiers or '无'))
except Exception as e:
    rc = 1
    print('大决战   : 失败 ->', type(e).__name__, safe_err(e))
    if is_fatal_auth(e):
        sys.exit(rc)

if raid_only:
    print('好友/助战: 已跳过（--raid-only 安全模式，不消耗 /api/friends/* 额度）')
    sys.exit(rc)

time.sleep(0.15)

# 3. 助战查询（带默认好友数上限 ≤ 45，并验证好友码详情/反查均带 server）
sample_fc = None
try:
    r = arona.assist_players(
        1, 10033, 1, 2, data_dir=dd,
        max_friend_count=arona.DEFAULT_MAX_FRIEND_COUNT,
    )
    p0 = (r.get('players') or [{}])[0]
    print('助战查询 :', r.get('ok'), '共', r.get('total_players'),
          '人 (好友≤%s, 首条好友=%s/%s)' % (
              arona.DEFAULT_MAX_FRIEND_COUNT, p0.get('friend_count'), arona.FRIEND_CAP))
    if r.get('players'):
        sample_fc = p0.get('friend_code')
except Exception as e:
    rc = 1
    print('助战查询 : 失败 ->', type(e).__name__, safe_err(e))
    if is_fatal_auth(e):
        sys.exit(rc)

if sample_fc:
    time.sleep(0.15)
    try:
        pd = arona.player_detail(sample_fc, 1, dd)
        prof = pd.get('profile') or {}
        print('玩家详情 :', pd.get('ok'), 'Lv%s 助战=%d' % (prof.get('level'), len(pd.get('assists') or [])))
    except Exception as e:
        rc = 1
        print('玩家详情 : 失败 ->', type(e).__name__, safe_err(e))
        if is_fatal_auth(e):
            sys.exit(rc)

    time.sleep(0.15)
    try:
        pr = arona.player_rank(sample_fc, 1, dd)
        prof = pr.get('profile') or {}
        print('玩家反查 :', pr.get('ok'), 'Lv%s 最高好感=%s' % (prof.get('level'), prof.get('max_favor_rank')))
    except Exception as e:
        rc = 1
        print('玩家反查 : 失败 ->', type(e).__name__, safe_err(e))

sys.exit(rc)
PY
