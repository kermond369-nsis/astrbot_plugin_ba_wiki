# arona.icu（什亭之匣）API 参考

依据官方 Apipost 文档（[蔚蓝档案公开API](https://docs.apipost.net/docs/detail/319054856464000?target_id=0)）、官方开发群公告以及线上实测结果整理的接口参考，便于排障与二次开发。

## 基础约定

| 项 | 值 |
|---|---|
| Base URL | `https://api.arona.icu` |
| 方法 | 绝大多数为 `POST`（JSON 请求/响应），少数辅助端点为 `GET` |
| 公共请求头 | `Content-Type: application/json`、`Content-Language: zh-CN` |
| 鉴权 | `Authorization: ba-token <token>`（个人 token 形如 `<QQ号>:<密钥>`；测试 token 为 `uuz:uuz`，全局共享 5 req/s） |
| 业务状态 | HTTP 200 + 响应体 `code == 200` 才算成功（部分 404/错误也可能返回非 200 HTTP 状态码） |
| 中转机说明 | 若走 `arona_proxy.json` HTTPS 中转，中转机通常**仅转发 `/api/*` 路径**，`/raids/*` 仅直连模式可用 |

> **重要群公告变更（必须遵守）**：
> 好友码相关接口请求已强制要求携带 `server` 参数，受影响接口包含 **`/api/friends/refresh`** 与 **`/api/friends/findRank`**（官方 Apipost 旧文档中这两项尚未补写 `server`，必须以群公告为准）。
> 实测好友码为**字母数字串**（常见 7 位，如 `alhu4mb`、`vlhy4mw`），不是纯数字 QQ 号。

---

## 一、赛期接口（期数数据）

| 状态 | 用途 | 方法与路径 | 请求体 / 参数 | 说明 |
|---|---|---|---|---|
| 可用 | 总力战赛季列表 | `POST /api/season/list` | `{"server":1}` | **按期数倒序返回**，顶部通常包含尚未开始的未来预告期；每项含 `season`、`boss`、`bossId`、`map:{key,value}`、`startTime`、`endTime` |
| 可用 | 大决战赛季列表 | `POST /api/season/eliminate_raid_season_list` | `{"server":1}` | 按期数升序返回；含 `season`、`seasonName`、`bossInfo[]`（`groupIndex`/`name`/`armorType`/`maxDifficulty`/`map`）、`startTime`、`endTime` |
| 文档接口 | 期数记录时间查询 | `GET /api/season/record_time/{season}?server=1` | 路径 `season` + 查询 `server` | 返回该期时间点列表 `[{key, value}]` |

---

## 二、总力战实时数据（`/api/v2/rank/*`）

> 提示：Apipost 示例里写 `"season": "latest"`，但当期数表顶部存在未来预告期时，传 `"latest"` 实测会报 `code=3005 赛季记录时间不存在！`。**应先从 `/api/season/list` 过滤掉 `startTime > now` 的未来期，再传具体整数 `season`。**

| 状态 | 用途 | 路径 | 请求体 | 实测响应结构与说明 |
|---|---|---|---|---|
| **可用** | 各档线分数 | `/api/v2/rank/list_top` | `{"server":1,"season":76}` | `data` 为数组：`[{rank, bestRankingPoint, hard, battleTime, labelInfo}]`；国服/日服一般返回 3 档（20000/120000/240000），B服返回 2 档（8000/48000）；国际服等无实时记录的服会返回 `code=3005` |
| **可用** | 各难度通关边界 | `/api/v2/rank/list_by_last_rank` | `{"server":1,"season":76}` | `data` 为数组，结构同 `list_top`。通过 `labelInfo` 区分边界：`dataType=1, tryNumber=0` 为该难度最高排名（上界），`dataType=0, tryNumber=0` 为最低排名（下界），`tryNumber>=1` 为按刀数拆分边界；列表最大 `rank` 即总参与人数 |
| **可用** | 榜首配队（第 1 名） | `/api/v2/rank/list_1` | `{"server":1,"season":76}` | `data` 为按期数映射的对象 `{"76": UserRankInfo}`；含 `rank`、`nickname`、`bestRankingPoint`、`level`、`hard`、`battleTime`、`tier`、`tryNumberInfos[]`（每刀为 `{tryNumber, mainCharacters[], supportCharacters[]}`） |
| **可用** | 第 20001 名配队 | `/api/v2/rank/list_20001` | `{"server":1,"season":76}` | 结构同 `/api/v2/rank/list_1` |
| **可用** | 总力档线追踪曲线 | `/api/v2/rank/new/charts` | `{"server":1,"season":76}` | `data: {time: [ms...], data: {...}}` |
| 文档接口 | 分数分布 / 人数变化 | `/api/v2/rank/season/score_distribute_list/list`、`/api/v2/rank/season/topRank/charts`、`/api/v2/rank/season/lastRank/charts` | `{"server":1,"season":76}` | 曲线图统计接口 |
| **失效 (500)** | 总力战分页排行榜 | `/api/v2/rank/list` | `{"server":1,"season":76,"type":2,"page":1,"size":10}` | **线上实测返回 `code=500 服务器内部错误`**，客户端不要依赖 |

---

## 三、大决战数据（`/api/eliminate_raid_rank/*`）

> 大决战不在 Apipost 公开文档目录中，属于站内实际提供并经线上验证的端点。区服以国服（`1`）、B服（`2`）为主，其余区服常无数据。

| 状态 | 用途 | 路径 | 请求体 | 实测响应结构与说明 |
|---|---|---|---|---|
| **可用** | 大决战档线 | `/api/eliminate_raid_rank/list_top` | `{"server":1,"season":22}` | `data` 为数组：`[{rank, bestRankingPoint, hard:"", battleTime:"00:00"}]`；国服 3 档（20000/120000/240000），B服 2 档（8000/48000） |
| **可用** | 大决战榜首 / 固定点位配队 | `/api/eliminate_raid_rank/list_1`、`/api/eliminate_raid_rank/list_20001` | `{"server":1,"season":22}` | `data` 按期数映射 `{"22": record}`；`tryNumberInfos` 按 `bossGroupIndex`（0/1/2 三甲）嵌套出刀配队 |
| **受限 (60017)** | 大决战分页榜单 | `/api/eliminate_raid_rank/list` | `{"server":1,"season":22,...}` | 实测返回 `code=60017 内容不符合规范` |
| **受限 (60017)** | 大决战 Boss 列表 | `/api/eliminate_raid_rank/boss_list` | `{"server":1}` | 实测返回 `code=60017 内容不符合规范`（Boss 信息已包含在 `/api/season/eliminate_raid_season_list`） |
| **失效 (404)** | 大决战各难度最低排名 | `/api/eliminate_raid_rank/list_by_last_rank` | `{"server":1,"season":22}` | 实测 HTTP 404 `数据不存在` |

---

## 四、好友与助战接口（`/api/friends/*`）

> **全部强制携带 `server: int(server)`**！所有接口均只认**好友码**（字母数字串，如 `alhu4mb`），不支持昵称查询。

| 状态 | 用途 | 路径 | 请求体 | 实测响应结构与说明 |
|---|---|---|---|---|
| **可用** | 助战查询 | `/api/friends/assist_query` | `{"server":1,"uniqueId":10033,"page":1,"size":10,"friend":45,"assistType":2}` | 必带 `server`；过滤学生必须用 `uniqueId`（`studentId` 会被忽略）；**`friend` 为好友数上限（`<=` 语义，推荐默认 `45`）——重要实测：若省略 `friend`，上游按 Java 默认值 `0` 处理，仅返回 `friendCount==0` 的极少数记录，故「不限好友」时必须显式传 `friend: 99`（或 `50`）**；练度过滤均为 `>=` 语义：`starGrade`/`level`/`weaponLevel`/`weaponStarGrade`/`exSkillLevel`/`publicSkillLevel`/`passiveSkillLevel`/`extraPassiveSkillLevel`；`assistType` 官网 5 项精确枚举为 `2`=总力战（含大决战，实测 `19` 返回 0 条）、`15`=战术考试、`24`=无限制决战（制约解除）、`11`=占领战、`0`=全部；`sort` 为 `0` 默认、`1`/`2` 好感降/升、`3`/`4` 好友数降/升；返回记录含 `friendCount`、`updateTime`（毫秒）、`clanName`、`comment` |
| **可用** | 查询好友最新数据（档案+助战） | `/api/friends/find` | `{"server":1,"friend":"alhu4mb"}` | 必带 `server`；返回 `FriendsAssistView`（含 `nickname`、`level`、`clanName`、`comment`、`friendCode`、`friendCount`、`maxFavorRank`、`updateTime`（毫秒时间戳）、`assistInfoList[]` 等） |
| **可用** | 反查玩家信息/排名 | `/api/friends/findRank` | `{"server":1,"friend":"alhu4mb"}` | **群公告新增必带 `server`**；返回 `FriendsAssistView`（实测 `assistInfoList` 常为空数组，包含昵称/等级/社团/推图进度/最高好感/`updateTime` 等基础档案） |
| **可用** | 刷新好友最新数据 | `/api/friends/refresh` | `{"server":1,"friend":"alhu4mb","assistType":0}` | **群公告新增必带 `server`**；触发从游戏服拉取最新数据并返回刷新后的 `FriendsAssistView`；客户端调用时必须跳过本地缓存并清除旧缓存 |
| **可用** | 玩家大决战历史 | `/api/friends/eliminate_raid_history` | `{"server":1,"friend":"alhu4mb"}` | 必带 `server`；返回数组，每项含 `seasonId`、`server`、`rank`、`bestRankingPoint`、`tier`、`level`、`nickname`、`tryNumberInfos` |
| **可用** | 学生好感/练度排行榜 | `/api/friends/rank` | `{"server":1,"studentId":10033,"page":1,"size":10}` | 分页返回挂该学生的玩家排名（含 `baRank` / `baGlobalRank`） |
| **可用** | 满好感数量统计 | `/api/friends/rank_by_max_favor_count` | `{"server":1}` | 返回 `{studentId: count}` 映射 |
| 文档接口 | 满好感用户列表 | `/api/friends/rank_by_max_favor_user_info` | `{}` | 返回 `[{server, nickname, studentIds[]}]` |

---

## 五、其他 Apipost 公开接口（备查）

| 状态 | 分类 | 方法与路径 | 说明 |
|---|---|---|---|
| 文档接口 | 学生信息 | `POST /api/student/info/list` | `{"server":1}`，返回服务器学生基础列表 |
| 仅直连 | Boss 算分 | `POST /raids/boss/info`、`POST /raids/boss/info/id`、`GET /raids/calculate/{server}`、`GET /raids/calculate_time/{server}`、`GET /raids/boss/hardSource` | 非 `/api/*` 前缀，**HTTPS 中转机返回 404（仅转发 `/api/*`）**，仅直连可用 |
| **受限 (60017)** | 总力战作业 | `POST /api/job/query_list`、`POST /api/job/query_one` | 实测 `query_list` 返回 `code=60017 内容不符合规范` |
| 文档接口 | 竞技场作业 | `POST /api/job/jjc/season`、`/query`、`/add`、`/like`、`/query_comments`、`/add_comments`、`/delete_comments` | 需登录或特定参数 |
| 文档接口 | 账号登录 | `POST /api/auth/sso/login`、`/logout` | 站点账号体系，插件不使用 |

---

## 枚举对照

**区服（`server`）**

```
1 国服   2 B服   3 日服   4 综合（无数据）   5 国际服（全球）
6 港澳台 7 韩服  8 亚服   9 北美服
```

**大决战难度（`maxDifficulty`，按国服三甲 5/5/6 校准）**

```
1 Normal  2 Hard  3 VeryHard  4 HardCore  5 INS  6 TM  7 LU  8 LU+
```

**大决战装甲类型（`armorType`）**

```
0 红甲  1 黄甲  2 蓝甲  5 紫甲      其余值显示为「甲N」，不做猜测
```

**助战类型 / 栏位类型（`assistType` / `echelonType`，经官网前端 `SearchAssists` 与线上实测严格校准）**

```
2  总力战（含大决战，大决战与总力战共用 2；实测 19 返回 0 条）
15 战术考试（综合战术测试）
24 无限制决战（制约解除决战）
11 占领战
0  全部（实测 2+15+24+11 总和与 0 严格相等）
```

---

## 常见错误码

| `code` | 含义 | 处理建议 |
|---|---|---|
| `200` | 正常 | —— |
| `404` | 数据不存在或路由未转发 | 检查路径是否为 `/api/*` 或该接口是否已下线 |
| `500` | 上游服务器内部错误 | 已知 `/api/v2/rank/list` 返回 500，改用 `list_top` / `list_by_last_rank` / `list_1` |
| `3005` | 赛季记录时间不存在 | 传了未来预告期（或 `"latest"` 指向未来期），或该服无实时榜单记录 |
| `3025` | 好友码错误 / 未找到 | 核对好友码（字母数字串）与区服 `server` 是否匹配 |
| `4002` | 缺少/未识别 token，或未完成「数据来源备注」 | 检查 `Authorization` 头与站点声明 |
| `4003` | 限流 / 额度用尽（测试 token 全局 5 req/s） | 降频或申请个人 token |
| `4005` | 账号封禁（常见于非绑定 IP 请求） | **立即停止请求**，核对出口 IP |
| `4007` | token 无效或已绑定到其他 IP | **立即停止请求**，核对配置或重新申请 |
| `60017` | 内容不符合规范（常见于受限/已调整参数的旧接口） | 检查参数或停用受限接口 |

---

## 使用约束与插件实现

- **IP 绑定安全**：个人 token 绑定首次请求出口 IP，切勿把生产机 token / 中转配置拉回本地调试，日志中严禁打印密钥。
- **缓存与限流**：`clients/arona.py` 内置 0.25s 请求节流，以及带 5 分钟滑动过期与 256 条容量上限的 `_cache` / `_assist_cache`（`refresh_friend` 自动绕过并失效对应旧缓存）。
- **来源署名**：所有面向用户展示的什亭之匣数据必须附带：`数据来源：什亭之匣 https://arona.icu`。
