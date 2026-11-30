# arona.icu 鉴权与配置

插件通过 [什亭之匣 arona.icu](https://arona.icu) 的 `/api/*` 接口获取大决战榜单与助战位，需要 token。
本文只讲**鉴权机制、配置方式与错误码**，不涉及具体部署环境。

## token 的形态与语义

| 项 | 事实 |
|---|---|
| 格式 | `<QQ号>:<密钥>`，整行一个 token |
| 请求头 | `Authorization: ba-token <token>`（注意：不是 `token: <token>`） |
| 绑定 | 与**首次请求的出口 IP** 绑定，绑定后不可自行修改；换 IP 需站方处理 |
| 后果 | 从非绑定 IP 请求会失败；反复请求可能触发封禁（`4005`） |
| 公共测试 token | `uuz:uuz`，免申请、不限 IP，但**全局共享 5 次/秒**，仅供试用 |

## 两种鉴权模式

| 模式 | 插件数据目录里的文件 | token 在哪 | 适用 |
|---|---|---|---|
| **直连** | `arona_token.txt` | 插件所在机器 | 出口 IP 稳定（固定 IP / 长期不变的线路） |
| **中转** | `arona_proxy.json` | 一台固定出口 IP 的中转机 | 出口 IP 会变（家宽重播等） |

选择逻辑（`astrbot_plugin_ba_wiki/clients/arona.py`）：

```
读到 arona_proxy.json  → 走中转，请求带 X-Proxy-Key，不带 token
否则读 arona_token.txt → 直连
否则读环境变量 ARONA_TOKEN → 直连
否则用 uuz:uuz（测试 token）
```

> `arona_proxy.json` 的优先级高于 `arona_token.txt`：同时存在时走中转，token 文件被忽略。

## 直连配置

```bash
cd <AstrBot>/data/plugin_data/astrbot_plugin_ba_wiki
printf '%s\n' '<QQ号>:<密钥>' > arona_token.txt
chmod 600 arona_token.txt
```

token 在首次请求时绑定当前出口 IP。**首次使用务必在最终运行的这台机器上发起**，
不要先在笔记本/别的主机上试（会把绑定打到那台机器）。

## 中转配置

### 单源配置（完全向后兼容）

插件数据目录写 `arona_proxy.json`：

```json
{"url": "https://你的中转域名", "key": "<中转机配置里的 PROXY_KEY>"}
```

```bash
chmod 600 arona_proxy.json
```

中转服务只需做一件事：用它自己的出口 IP 调 `api.arona.icu` 并注入 token。
可用的镜像与协议说明见 [deploy/docker](../deploy/docker/README.md)。协议要点：

| 项 | 值 |
|---|---|
| 请求 | `POST <url>/api/<path>`，头 `X-Proxy-Key: <key>` |
| 中转行为 | 校验 key → 注入 `Authorization: ba-token <token>` → 转发 |
| 响应 | 上游状态码与 body **原样返回** |

---

## 多外部源轮询 + 单外部源多 Key 轮询（双层组合）

当单把 token 的每日 `/api/friends/*`（好友/助战）额度不够用，或需要多台中转节点高可用容灾时，
可以单独启用任意一层，也可以**两层叠加组合**，获得「节点数 × 每节点 token 数」的成倍额度与自动故障转移：

```
AstrBot 插件（层 2：clients/arona.py 多外部源池 · 按域隔离轮询/主备）
   ├──▶ 外部中转节点 relay-1（层 1：arona-relay 0.9.1 · 多 Key 按域轮询）──▶ api.arona.icu
   │       └─ arona_token.txt: token A1 / token A2（绑定节点 1 出口 IP）
   └──▶ 外部中转节点 relay-2（层 1：arona-relay 0.9.1 · 多 Key 按域轮询）──▶ api.arona.icu
           └─ arona_token.txt: token B1 / token B2（绑定节点 2 出口 IP）
```

### 层 1：单外部源多 Key 轮询（中转侧 `arona-relay 0.9.1`）

同一台固定出口 IP 的中转机可同时托管多把不同 QQ 申请的 token（每把都会在首次请求时绑定到这台机器的同一出口 IP）：

1. 在中转机 `config/arona_token.txt` 按**每行一把**写入（支持空行与 `#` 注释，自动去重，**按 mtime 热加载，修改免重启容器**；无文件时也支持环境变量 `ARONA_TOKENS` 逗号/换行分隔兜底）：
   ```text
   # 主 token 与备用 token（每行一个 <QQ号>:<密钥>）
   100000001:secret_key_1
   100000002:secret_key_2
   ```
2. 在中转机 `config/proxy.env` 按需调整轮询与冷却参数：
   | 环境变量 | 默认值 | 说明 |
   |---|---|---|
   | `PROXY_STRATEGY` | `round_robin` | `round_robin`（轮询分摊额度）或 `failover`（固定顺序主备） |
   | `PROXY_COOLDOWN_4003` | `600` | 单把 key 返回 `4003` 时仅冷却当前域（`friends` 或 `raid`）的秒数 |
   | `PROXY_COOLDOWN_BAN` | `3600` | 单把 key 返回 `4005`/`4007` 时的全局长隔离秒数（绝不反复重打） |
3. 通过 `GET /healthz` 可查看严格脱敏的槽位健康度（含 `strategy`、`token_count`、`healthy_friends`、`healthy_raid`、`slots`，零明文泄露）。

### 层 2：多外部源轮询（插件侧 `arona_proxy.json`）

插件按 `(path, mtime_ns, size)` **内存热加载** `arona_proxy.json`，新增、禁用或替换外部源均**免重启 AstrBot**。同时兼容以下三种格式：

1. **推荐多源对象格式**（可配置策略、冷却时间、自定义名称与独立启停）：
   ```json
   {
     "strategy": "round_robin",
     "cooldown_4003": 300,
     "cooldown_error": 60,
     "cooldown_ban": 1800,
     "proxies": [
       {"name": "relay-1", "url": "https://a.example.com", "key": "<NODE1_PROXY_KEY>", "enabled": true},
       {"name": "relay-2", "url": "https://b.example.com", "key": "<NODE2_PROXY_KEY>", "enabled": true},
       {"name": "relay-bak", "url": "https://c.example.com", "key": "<NODE3_PROXY_KEY>", "enabled": false}
     ]
   }
   ```
2. **简洁数组格式**（默认使用 `round_robin` 与默认冷却值）：
   ```json
   [
     {"url": "https://a.example.com", "key": "<NODE1_PROXY_KEY>"},
     {"url": "https://b.example.com", "key": "<NODE2_PROXY_KEY>"}
   ]
   ```
3. **旧单源对象格式**（100% 向下兼容）：
   ```json
   {"url": "https://a.example.com", "key": "<NODE1_PROXY_KEY>"}
   ```

字段说明：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `strategy` | `round_robin` | `round_robin`（在当前域健康的外部源间按域轮询分摊配额）；`failover`（固定按配置顺序优先使用前面的健康源） |
| `cooldown_4003` | `300` | 某源返回 `4003` 时，仅对该源的**当前域（`friends` 或 `raid`）**挂冷却的秒数 |
| `cooldown_error` | `60` | 某源网络失败/超时或返回 HTTP `502`/`503`/`504` 时的短冷却秒数 |
| `cooldown_ban` | `1800` | 某源返回 `4005`/`4007` 或 HTTP `401`（中转密钥错）时的长隔离秒数 |
| `proxies[].name` | `source#N` | 仅用于面板展示的匿名代号；**请勿填写 URL/域名/IP/密钥**（检测到敏感特征时会自动脱敏为 `source#N`） |
| `proxies[].enabled` | `true` | 设为 `false` 时直接跳过该源，无需删除配置行 |

### 按域隔离与故障转移规则

插件按接口路径将请求划分为两个独立域：
- **`friends` 域**：`/api/friends/*`（助战查询、玩家详情、刷新好友、反查排名、好友战绩）。因每日好友额度有限，插件对好友码与助战查询内置**精确区服校验与歧义反问**：国服（官服/B服）底层自动合并；国际服拆分为 **全球服 / 港澳台 / 韩服 / 亚服 / 北美服** 5 个独立子服，未指明区服或仅说「国际服」「海外服」时零请求先反问，绝不静默回退消耗额度。
- **`raid` 域**：其余全部接口（`/api/season/*`、`/api/v2/rank/*`、`/api/eliminate_raid_rank/*` 等总力战/大决战接口）

单次请求遇到异常时的自动处理行为：

| 触发条件 | 对该外部源的处理 | 是否立即切换下一健康源 |
|---|---|---|
| 业务 `code == 4003`（含 HTTP 429 + 4003） | 仅挂**当前域**冷却（`cooldown_4003`，**不影响该源另一域**） | **是**；仅当所有源当前域均 `4003` 耗尽时才触发 45s 全局域级短熔断 |
| 业务 `code in (4005, 4007)` 或中转 `HTTP 401` | 挂**长隔离**（`cooldown_ban`，默认 1800s，绝不探测或反复重打） | **是** |
| 网络错误 / 超时 / `HTTP 502` / `503` / `504` | 挂**短冷却**（`cooldown_error`，默认 60s） | **是** |
| `code == 200` 或确定性业务码（`3005`/`3025`/`60017`/`4002` 等） | 视为该源正常可达 | **否**（直接返回或报错，绝不误重试） |
| 进入请求时全部源仅在 `4003`/网络冷却且 45s 域级熔断已过 | 挑剩余冷却最短的 **1 个非隔离源** 探测恢复（避免卡死错过零点额度重置） | 隔离源（`4005`/`4007`/`401`）绝不参与探测 |

### 双层配合建议

- **冷却时间搭配**：内层中转默认 `PROXY_COOLDOWN_4003=600`，外层插件默认 `cooldown_4003=300`——当节点 1 内全部 key 的 `friends` 额度都耗尽并返回 `4003` 时，外层立即切到节点 2，且节点 1 仍能继续服务 `raid` 域；节点 1 中有任意一把 key 提前恢复后，外层 5 分钟后即可自动探活恢复。
- **独立面板监视**：在 AstrBot 侧边栏独立控制台「运行监视与运维」的 **什亭之匣 arona.icu** 行，可直接查看脱敏后的多源池概况（如 `中转池 2 源 (轮询) · friends 2/2 · raid 2/2`），点击「清理 Arona / B站查询缓存」也会同步重置本地池冷却与轮询状态。

## 错误码

arona 的业务错误是 `HTTP 200 + body.code`，插件按 `code` 分类提示：

| code | 含义 | 处理 |
|---|---|---|
| `4002` | 请求没带可识别的 token（与未登录同码）；也可能未完成「数据来源备注」声明 | 检查配置与请求头形态；仍不行则到站点补声明 |
| `4003` | 限流 / 额度用尽（`uuz:uuz` 为全局 5 次/秒共享） | 降低频率或换自己的 token |
| `4005` | 账号封禁（多为非绑定 IP 反复请求触发） | 停止请求，等封禁结束；先核对出口 IP |
| `4007` | token 无效，或已绑定到别的 IP | 确认格式；必要时重新申请 |

中转层自己产生的错误（不经上游）：

| HTTP | 含义 |
|---|---|
| `401` | `X-Proxy-Key` 缺失或不匹配 |
| `404` / `405` | 路径不是 `/api/*` / 方法不是 `POST` |
| `413` | 请求体超过 `MAX_BODY_BYTES` |
| `502` | 中转连不上上游 |
| `503` | 中转没配 `PROXY_KEY` 或没读到 token |

## 自检

`tools/arona_check.sh` 直接调用插件自己的客户端验证配置与接口，不依赖 QQ，且**严格脱敏（不打印任何 URL/IP/key/token）**：

```bash
# 指定 AstrBot 的插件目录（数据目录会自动推导）
PLUGINS=<AstrBot>/data/plugins bash tools/arona_check.sh
# 仅测总力战 / 大决战（安全模式：不请求 /api/friends/*，不消耗好友查询额度）
PLUGINS=<AstrBot>/data/plugins bash tools/arona_check.sh --raid-only
# 仅查看当前模式与多源池脱敏状态（零网络请求）
PLUGINS=<AstrBot>/data/plugins bash tools/arona_check.sh --status-only
# 或直接指定插件数据目录
DD=<AstrBot>/data/plugin_data/astrbot_plugin_ba_wiki bash tools/arona_check.sh --raid-only
```

输出当前生效的模式（直连 / 单源中转 / 多源中转池与策略）、赛期与（非 `--raid-only` 时的）助战查询结果；退出码 `0` 正常、`1` 调用失败、`2` 环境不对。

## 常见问题与排障

| 现象 | 常见原因 | 处理方式 |
|---|---|---|
| 控制台显示某源 `隔离 1800s` | 该外部源返回了 `HTTP 401`（`X-Proxy-Key` 不一致）或上游 `4005`/`4007` | 核对中转机 `proxy.env` 的 `PROXY_KEY` 与 `arona_proxy.json`；若是 `4005`/`4007`，检查中转机出口 IP 与 token 绑定。**修改并保存 `arona_proxy.json` 后热加载会自动清掉旧隔离** |
| `friends` 全部冷却但 `raid` 仍正常 | 当日所有源的 `/api/friends/*` 额度均已耗尽 | 属正常按域隔离保护：总力战/大决战不受影响；可补充新的中转源或在中转机 `arona_token.txt` 追加新 token（两层均热加载免重启） |
| 控制台某源 `异常 60s` | 该外部源超时、反代断连、或返回 `502`/`503`/`504` | 检查中转容器 `docker compose ps`、`GET /healthz` 及反代日志；恢复后插件会自动重新纳入健康池 |
| 改完 `arona_proxy.json` 未生效 | JSON 语法错误或 `enabled: false` / `url` 为空 | 用 `bash tools/arona_check.sh --status-only` 立即核对生效源数量与策略 |
| `name` 字段在面板里显示为 `source#0` | `name` 中包含了 URL、域名、IP、端口或密钥样式字符串 | 属于自动安全脱敏保护；把 `name` 改为简短无敏感信息的别名（如 `relay-1`、`tokyo-node`）即可 |

## 选型建议

| 出口 IP / 额度需求 | 建议 |
|---|---|
| 固定 IP、轻度使用 | 直连，最简单 |
| 会变（家宽 PPPoE 等） | 单外部中转（`arona-relay:latest` / `0.9.1`），出口 IP 稳定；额度紧张时直接往 `arona_token.txt` 加多行 token |
| 高并发 / 多群防断流 / 多地出口 | 双层组合：多台 `arona-relay:latest` / `0.9.1` + 插件侧 `arona_proxy.json` 多源池（`round_robin` 或 `failover`） |
| 只是临时试用 | `uuz:uuz`（注意 5 次/秒是全局共享的） |

## 安全

- token 与中转配置永不入库：`arona_token.txt`、`arona_proxy.json` 已在 `.gitignore`
- 文件权限 600；中转机的 `config/` 同样只给服务账号可读
- 出现 `4005` 后不要循环重试，封禁期内重试没有收益（插件与中转均会自动长隔离）
- 换 token 或增减外部源均按文件 mtime 热加载，无需重启容器或 AstrBot
