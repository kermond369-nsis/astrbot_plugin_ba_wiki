# arona 中转镜像

一个最小、纯 Python 标准库的中转服务：用**本机固定出口 IP** 调 `api.arona.icu`，
支持**单源多 Key 按域隔离轮询与自动故障转移**，TLS / 域名 / 鉴权交给前置反代。
适用于 AstrBot 所在网络出口 IP 会变，或单把 token 好友查询配额不够用的场景。

| 做 | 不做 |
|---|---|
| 校验 `X-Proxy-Key` | 不处理 TLS、不签证书 |
| 单/多把 token 按域（`friends` / `raid`）轮询与 `4003/4005/4007` 自动切槽 | 不做 Host/域名校验（交给反代） |
| 原样透传正常响应与确定性业务码（`3025`/`3005`/`4002` 等） | 不落业务数据、不做业务缓存 |
| 按文件 mtime 热加载 token；脱敏访问日志与 `/healthz`（零明文泄露） | 不把任何 token / QQ / 密钥写入日志或接口 |

```
AstrBot（出口 IP 可能变动，支持配置单个或多个外部源）
   │  HTTPS + X-Proxy-Key
   ▼
前置反代（域名 / 证书 / 鉴权）
   │  HTTP 127.0.0.1:3030
   ▼
arona-relay (v0.9.1, 多 Key 轮询池) ──固定出口 IP──▶ api.arona.icu
   └─ /config/arona_token.txt (slot#0, slot#1, ...)    token 只存在这台机器
```

## 获取镜像 / 更新外部源

> **版本号规则**：自 `v0.9.1` 起，`arona-relay` 镜像版本号**跟随插件主版本号**，每次发布 `v*` tag（如 `v0.9.1`、`v0.9.2`、`v1.0.0`）时由 GitHub Actions 自动构建并推送 `linux/amd64` + `linux/arm64` 双架构镜像到 GHCR，同时更新 `:latest`、`:0.9.1`、`:v0.9.1` 与 `:sha-<短哈希>` 标签。

### 方式一：从 GHCR 拉取（推荐，amd64 + arm64 双架构）

```bash
# 拉取最新主版本（compose.yml 默认指向 :latest）
docker pull ghcr.io/kermond369-nsis/arona-relay:latest

# 或锁定具体主版本
docker pull ghcr.io/kermond369-nsis/arona-relay:0.9.1
```

更新已有中转节点：

```bash
cd /opt/aronaproxy
docker compose pull && docker compose up -d
docker compose ps                        # 期望 healthy
curl -s http://127.0.0.1:3030/healthz    # 期望 ok: true, version: "0.9.1", token_count >= 1
```

`compose.yml` 默认指向 `ghcr.io/kermond369-nsis/arona-relay:latest`（如需锁版本可改为 `:0.9.1`），保留原有 `config/` 不变即可无缝升级。

### 方式二：本地离线镜像包更新（外网拉取 GHCR 受限时）

若已在本地导出镜像包 `arona-relay-0.9.1.tar.gz`，按以下步骤导入更新：

```bash
# 1. 把 arona-relay-0.9.1.tar.gz 传到外部中转机（例如 /opt/aronaproxy/）
scp arona-relay-0.9.1.tar.gz user@relay-host:/opt/aronaproxy/

# 2. 登录外部中转机导入镜像
cd /opt/aronaproxy
docker load -i arona-relay-0.9.1.tar.gz

# 3. 确认 compose.yml 中的 image 与包内 tag 一致（例如 :latest 或 :0.9.1），保留原有 config/ 不变
# 4.（可选）在 config/arona_token.txt 追加更多同 IP 绑定的 token（每行一把），
#    或在 config/proxy.env 补充 PROXY_STRATEGY / PROXY_COOLDOWN_4003 / PROXY_COOLDOWN_BAN

# 5. 重建并验收
docker compose up -d
docker compose ps                        # 期望 healthy
curl -s http://127.0.0.1:3030/healthz    # 期望 ok: true, version: "0.9.1", token_count >= 1
```

### 方式三：本地从源码构建

```bash
cd deploy/docker
docker build -t arona-relay:0.9.1 .
# Docker Hub 不可达时换基础镜像源
docker build --build-arg BASE_IMAGE=docker.1panel.live/library/python:3.12-alpine -t arona-relay:0.9.1 .
```

## 全新部署

```bash
mkdir -p /opt/aronaproxy/config && cd /opt/aronaproxy
cp compose.yml .                          # 仓库里的 deploy/docker/compose.yml
cp config/proxy.env.example     config/proxy.env
cp config/arona_token.txt.example config/arona_token.txt

vi config/proxy.env          # 必填 PROXY_KEY（openssl rand -hex 16）
vi config/arona_token.txt    # 写一行或多行 <QQ号>:<密钥>（100% 兼容单行）
chmod 644 config/proxy.env config/arona_token.txt

docker compose up -d
docker compose ps                        # 期望 healthy
curl -s http://127.0.0.1:3030/healthz    # 期望 ok: true
```

目录结构：

```
/opt/aronaproxy/
├── compose.yml
└── config/
    ├── proxy.env          # PROXY_KEY / 轮询策略 / 冷却参数 / 限额
    └── arona_token.txt    # 每行一把 <QQ号>:<密钥>（支持 # 注释与空行）
```

> 权限：容器以 root 运行。rootful Docker 下 600 即可；**rootless Docker** 下容器内 root 映射到子 uid，
> 600 会 `PermissionError: /config/proxy.env`，此时用 644。

## 多 Key 配置、轮询与故障转移策略（v0.9.1+）

### 1. 多 Key 写法与热加载

`config/arona_token.txt` 100% 向下兼容旧版单行格式，也支持多行配置多把 token：

```text
# 注释行与空行会被忽略，自动去除首尾空白并按顺序去重
12345678:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
87654321:yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy
```

- **热加载**：按文件 `(mtime_ns, size)` 检测变动，**增删/替换 key 无需重启容器**。
  - 新增或修改的 key 立即生效，冷却/隔离状态自动清零；
  - 被移除的旧 key 自动清理；
  - 未变动的 key 保留其原有冷却/隔离状态（避免误清 `4005` 封禁隔离）；
  - 启动与热加载日志只打印加载数量（如 `[config] 已加载 2 把 token（来源 /config/arona_token.txt）`），**绝不输出明文**。
- **环境变量兜底**：若 `TOKEN_FILE` 不存在，可选通过 `ARONA_TOKENS`（逗号或换行分隔）注入多把 token。

### 2. 调度策略（`PROXY_STRATEGY`）

| 策略 | 行为 |
|---|---|
| `round_robin`（默认） | 按接口域各自维护轮询游标，在健康槽位间均匀分摊请求额度 |
| `failover` | 固定按文件顺序优先走靠前的健康槽位（`slot#0 -> slot#1 -> ...`），主槽异常时切备槽 |

### 3. 按域隔离（`friends` vs `raid`）与故障转移

中转按请求路径划分两个独立配额域：
- `friends`：`path.startswith("/api/friends/")`（好友码查询、助战、好友刷新等，配额较紧）
- `raid`：其余 `/api/*`（总力战/大决战赛季列表、档线等）

单次请求内最多尝试 `len(tokens)` 次（每把健康 key 最多试 1 次，绝不死循环）：

| 上游业务码 | 槽位处置 | 本次请求行为 |
|---|---|---|
| `200` 或确定性业务码（`3025`/`3005`/`4002` 等） | 若为探测恢复则清除该域冷却 | **不切换、不重试**，逐字节原样返回 |
| `4003`（限流/额度用尽） | 仅对该槽位的**当前域**挂冷却（`PROXY_COOLDOWN_4003`，默认 `600s`），**不影响另一域** | 立即切到下一个健康槽位重试；若全部健康槽均 `4003`，优先返回最后一轮真实的 `4003` 响应 |
| `4005` / `4007`（封禁 / IP 绑定异常） | 对该槽位挂**全局长隔离**（`PROXY_COOLDOWN_BAN`，默认 `3600s`），跨两域生效 | 立即切到下一个健康槽位重试；隔离期内**绝不重打、绝不自动探测**以防续封 |

- **全冷却探测恢复**：当请求进入时所有非隔离槽位都处于当前域 `4003` 冷却，中转仍会挑选**剩余冷却最短的 1 个非隔离槽位**做一次探测，避免全部卡死错过 0 点额度重置；探测成功立即解除该槽位冷却，仍为 `4003` 则刷新冷却并原样返回。
- **全隔离保护**：若所有槽位都处于 `4005`/`4007` 隔离，中转直接返回 `503` 拒绝转发，零上游请求。

## 配置项（config/proxy.env）

| 键 | 默认 | 说明 |
|---|---|---|
| `PROXY_KEY` | 空（必填） | 客户端要带的共享密钥 |
| `PROXY_PORT` | `30303` | 容器内监听端口（改了要同步 compose 端口映射） |
| `UPSTREAM` | `https://api.arona.icu` | 上游地址 |
| `TOKEN_FILE` | `/config/arona_token.txt` | token 文件路径（支持单行/多行） |
| `ARONA_TOKENS` | 空（可选） | 无 `TOKEN_FILE` 时的兜底环境变量（逗号或换行分隔） |
| `PROXY_STRATEGY` | `round_robin` | 调度策略：`round_robin` 或 `failover` |
| `PROXY_COOLDOWN_4003` | `600` | 单槽位 `4003` 当前域冷却秒数 |
| `PROXY_COOLDOWN_BAN` | `3600` | 单槽位 `4005`/`4007` 全局隔离秒数 |
| `MAX_BODY_BYTES` | `131072` | 单请求体上限（字节） |
| `UPSTREAM_TIMEOUT` | `25` | 上游超时（秒） |

## 接口

| 端点 | 说明 |
|---|---|
| `GET /healthz`（含 `HEAD`） | 无需密钥，返回池健康状态与脱敏槽位冷却信息（零明文泄露） |
| `POST /api/*` | 唯一业务端点 |

`GET /healthz` 响应示例（100% 向下兼容 v1.0.0 全部字段）：

```json
{
  "ok": true,
  "version": "0.9.1",
  "upstream": "https://api.arona.icu",
  "token_loaded": true,
  "shared_key_set": true,
  "strategy": "round_robin",
  "token_count": 2,
  "healthy_friends": 1,
  "healthy_raid": 2,
  "slots": [
    {"slot": 0, "friends_cooldown_s": 540, "raid_cooldown_s": 0, "quarantined_s": 0},
    {"slot": 1, "friends_cooldown_s": 0, "raid_cooldown_s": 0, "quarantined_s": 0}
  ]
}
```

请求要求：`X-Proxy-Key` 必须匹配；路径必须 `/api/` 开头；方法必须是 `POST`；
`Content-Type` 非 JSON 时按 `application/json` 转发（上游只吃 JSON）。

响应：成功或确定性业务码响应与上游状态码/body **逐字节原样返回**；全槽位 `4003` 时返回最后一轮真实 `4003` 上游响应。中转自身产生的错误：

| HTTP | 含义 |
|---|---|
| `401` | `X-Proxy-Key` 缺失或不匹配 |
| `404` / `405` | 路径 / 方法不对 |
| `411` / `413` | 缺少 `Content-Length` / 请求体超过上限 |
| `502` | 上游不可达 |
| `503` | 未配置 `PROXY_KEY`、未读到 token，或所有 token 均处于 `4005`/`4007` 隔离保护中 |

## 反代

容器只说 HTTP，只绑 `127.0.0.1:3030`。反代把域名转到该地址即可（鉴权/限流放反代上）：

```caddy
arona.example.com {
    reverse_proxy 127.0.0.1:3030
}
```

```nginx
location / {
    proxy_pass       http://127.0.0.1:3030;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
```

> 反代不要再叠加其他凭证（如 Basic Auth）：插件只会带 `X-Proxy-Key`。
> 反代在另一个容器里时，删掉 compose 的 `ports`，接入同一 docker 网络，用 `http://arona-relay:30303`。

## 接入插件

插件数据目录写 `arona_proxy.json`（填**域名**，支持单源或配合多台外部中转做双层轮询）：

```json
{"url": "https://arona.example.com", "key": "<config/proxy.env 里的 PROXY_KEY>"}
```

```bash
chmod 600 arona_proxy.json
```

该文件存在时插件走中转，忽略 `arona_token.txt`。自检：

```bash
PLUGINS=<AstrBot>/data/plugins bash tools/arona_check.sh
```

## 运维

| 场景 | 做法 |
|---|---|
| 增删 / 换 token | 改 `config/arona_token.txt`，**无需重启**（按 mtime 热加载，日志打印加载数量，不含明文） |
| 改 key / 策略 / 冷却 | 改 `config/proxy.env`，`docker compose restart` |
| 看日志 | `docker compose logs -f`：`时间 客户端IP host=... POST /api/friends/find -> 200 slot#0->slot#1 215ms upstream_code=200` |
| 判断故障位置 | 日志中 `slot#0->slot#1` 表示发生过自动切槽；`upstream_code` 是 arona 业务码；`401/404/413/502/503` 为中转侧 |

排障：

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动即退出，日志 `PermissionError: /config/proxy.env` | 配置 600 且 docker 为 rootless | `chmod 644 config/proxy.env config/arona_token.txt` |
| `docker compose ps` 一直 unhealthy | 同上，或宿主机端口被占用 | 先看 `docker logs`，再查 3030 占用 |
| 插件报 `401` | 两边 `PROXY_KEY` 不一致 | 比对 `proxy.env` 与 `arona_proxy.json` |
| 插件报 `503` | 没读到 token，或所有槽位均在 `4005`/`4007` 隔离中 | 看 `/healthz` 的 `token_count` 与 `slots[].quarantined_s` |
| `healthy_friends` 下降但 `healthy_raid` 正常 | 某槽位触发好友域 `4003` 冷却 | 属正常域隔离行为，冷却到期自动恢复或追加新 key |

## token 与出口 IP

- token 与**首次请求的出口 IP** 绑定，绑定后不可自行修改；换 IP 需站方处理
- 同一份 `arona_token.txt` 中的**所有 token 共享这台中转机的出口 IP**，切勿混入已绑定其他机器 IP 的 token
- 从非绑定 IP 反复请求会触发封禁（`4005`），中转会自动隔离该槽位，请核对绑定关系后从文件移除坏 key

## 安全清单

- [ ] `PROXY_KEY` 用 `openssl rand -hex 16` 以上
- [ ] 3030 只绑 `127.0.0.1`，公网只经反代
- [ ] `config/` 权限收紧，且不提交进任何仓库（`.gitignore` 已覆盖）
- [ ] 镜像构建上下文已排除 `config/`（`.dockerignore`）

## 与 systemd 版转发器的关系

`deploy/arona-proxy.service` + `tools/arona_proxy.py` 是等价的 systemd 实现，协议兼容
（`X-Proxy-Key` + `POST /api/*`），已标 LEGACY，仅作回滚备件。
