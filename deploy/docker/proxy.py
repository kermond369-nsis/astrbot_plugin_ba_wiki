#!/usr/bin/env python3
"""arona.icu 中转（单源多 Key 轮询与按域隔离故障转移）—— 纯标准库 HTTP 转发。

职责：用本机出口 IP 转给 api.arona.icu，按域隔离（friends / raid）轮询多把 token 并在
4003 / 4005 / 4007 时自动切槽故障转移。
- 不处理 TLS：证书 / HTTPS / 域名都交给前置反代，本服务只监听内网明文 HTTP。
- 不改写业务数据：正常响应与确定性业务码（3025/3005/4002 等）逐字节原样透传。
- 零明文泄露：日志、`/healthz` 与错误响应中绝不出现任何明文 token / QQ / 共享密钥。

配置目录（容器内 /config，只读挂载）：
    /config/proxy.env        键值对，见 proxy.env.example
    /config/arona_token.txt  每行一把 <QQ号>:<密钥>（兼容单行，忽略空行与 # 注释，按 mtime 热加载）
"""

from __future__ import annotations

import hmac
import http.client
import json
import math
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

VERSION = "0.9.1"
DOMAINS: tuple[str, ...] = ("friends", "raid")
VALID_STRATEGIES: frozenset[str] = frozenset({"round_robin", "failover"})

CONFIG_DIR = os.environ.get("PROXY_CONFIG_DIR", "/config")
ENV_FILE = os.path.join(CONFIG_DIR, "proxy.env")


# ----------------------------------------------------------------- 配置
def load_env_file(path: str) -> dict[str, str]:
    """读 KEY=VALUE 形式的配置文件（支持 # 注释、引号、export 前缀）。"""
    cfg: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].lstrip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                cfg[k.strip()] = v
    except FileNotFoundError:
        pass
    return cfg


_FILE_CFG = load_env_file(ENV_FILE)


def conf(name: str, default: str = "") -> str:
    """环境变量优先，其次 /config/proxy.env，最后默认值。"""
    return (os.environ.get(name) or _FILE_CFG.get(name) or default).strip()


def _conf_int(name: str, default: int) -> int:
    raw = conf(name, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _conf_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = conf(name, "")
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


def _normalize_strategy(value: str) -> str:
    s = (value or "").strip().lower()
    return s if s in VALID_STRATEGIES else "round_robin"


BIND = conf("PROXY_BIND", "0.0.0.0")
PORT = _conf_int("PROXY_PORT", 30303)
SHARED_KEY = conf("PROXY_KEY")
UPSTREAM = conf("UPSTREAM", "https://api.arona.icu").rstrip("/")
TOKEN_FILE = conf("TOKEN_FILE", os.path.join(CONFIG_DIR, "arona_token.txt"))
MAX_BODY = _conf_int("MAX_BODY_BYTES", 128 * 1024)
TIMEOUT = _conf_float("UPSTREAM_TIMEOUT", 25.0, minimum=1.0)
STRATEGY = _normalize_strategy(conf("PROXY_STRATEGY", "round_robin"))
COOLDOWN_4003 = _conf_float("PROXY_COOLDOWN_4003", 600.0, minimum=0.0)
COOLDOWN_BAN = _conf_float("PROXY_COOLDOWN_BAN", 3600.0, minimum=0.0)

# 上游是域名 + 需固定出口 IP：环境里有 http_proxy 之类的变量会破坏绑定，直接忽略代理
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ----------------------------------------------------------------- 域划分与多 Key 解析
def domain_of(path: str) -> str:
    """按接口路径划分独立配额域：/api/friends/* 归 friends，其余归 raid。"""
    clean = (path or "").split("?", 1)[0]
    return "friends" if clean.startswith("/api/friends/") else "raid"


def parse_tokens_text(text: str, *, allow_comma: bool = False) -> list[str]:
    """解析多行（或逗号分隔）token 文本：忽略空行与 # 注释，去首尾空白并按顺序去重。"""
    tokens: list[str] = []
    seen: set[str] = set()
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(",") if allow_comma else [line]
        for part in parts:
            tok = part.strip()
            if not tok or tok.startswith("#") or tok in seen:
                continue
            seen.add(tok)
            tokens.append(tok)
    return tokens


# ----------------------------------------------------------------- 多 Key 池与热加载
class TokenPool:
    """线程安全的多 token 轮询池：按 (mtime_ns, size) 热加载，按域冷却与全局封禁隔离。

    对外仅暴露整数槽位号（slot#0 / slot#1 / ...），任何日志与状态输出均不含明文 token。
    """

    def __init__(
        self,
        token_file: str | Callable[[], str] = "",
        *,
        env_tokens: str | Callable[[], str] = "",
        strategy: str = "round_robin",
        cooldown_4003: float = 600.0,
        cooldown_ban: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
        log_fn: Callable[[str], None] | None = None,
    ) -> None:
        self._token_file = token_file
        self._env_tokens = env_tokens
        self.strategy = _normalize_strategy(strategy)
        self.cooldown_4003 = max(0.0, float(cooldown_4003))
        self.cooldown_ban = max(0.0, float(cooldown_ban))
        self._clock = clock
        self._log_fn = log_fn if log_fn is not None else self._default_log

        self._lock = threading.Lock()
        self._tokens: list[str] = []
        self._source: str = ""
        self._source_sig: tuple | None = None
        # 仅以整数 slot 编号存储状态，不以明文 token 作为键
        self.cooldown_until: dict[tuple[int, str], float] = {}
        self.quarantine_until: dict[int, float] = {}
        self._rr_cursor: dict[str, int] = {d: 0 for d in DOMAINS}

    @staticmethod
    def _default_log(msg: str) -> None:
        sys.stderr.write(msg)
        sys.stderr.flush()

    def _resolve_token_file(self) -> str:
        val = self._token_file() if callable(self._token_file) else self._token_file
        return (val or "").strip()

    def _resolve_env_tokens(self) -> str:
        val = self._env_tokens() if callable(self._env_tokens) else self._env_tokens
        return (val or "").strip()

    def _apply_tokens_locked(self, new_tokens: list[str], source_label: str, *, log: bool) -> None:
        # 未变更的旧 token 沿用原冷却/隔离状态；新增或修改的 token 自动清零；已移除的旧 token 自动清理
        old_state: dict[str, tuple[dict[str, float], float]] = {}
        for idx, tok in enumerate(self._tokens):
            dom_cd: dict[str, float] = {}
            for d in DOMAINS:
                until = self.cooldown_until.get((idx, d), 0.0)
                if until > 0.0:
                    dom_cd[d] = until
            q_until = self.quarantine_until.get(idx, 0.0)
            old_state[tok] = (dom_cd, q_until)

        new_cooldown: dict[tuple[int, str], float] = {}
        new_quarantine: dict[int, float] = {}
        for new_idx, tok in enumerate(new_tokens):
            prev = old_state.get(tok)
            if prev is not None:
                dom_cd, q_until = prev
                for d, until in dom_cd.items():
                    new_cooldown[(new_idx, d)] = until
                if q_until > 0.0:
                    new_quarantine[new_idx] = q_until

        self._tokens = list(new_tokens)
        self.cooldown_until = new_cooldown
        self.quarantine_until = new_quarantine
        self._source = source_label
        n = len(self._tokens)
        for d in DOMAINS:
            self._rr_cursor[d] = (self._rr_cursor.get(d, 0) % n) if n else 0

        if log:
            if n > 0:
                self._log_fn("[config] 已加载 %d 把 token（来源 %s）\n" % (n, source_label))
            else:
                self._log_fn("[config] 已加载 0 把 token（来源 %s）\n" % source_label)

    def _reload_locked(self) -> list[str]:
        path = self._resolve_token_file()
        if path:
            try:
                st = os.stat(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                err_sig = ("stat_err", path, str(e))
                if err_sig != self._source_sig:
                    self._source_sig = err_sig
                    self._log_fn("[config] 读取 token 文件状态失败：%s\n" % e)
                    self._apply_tokens_locked([], path, log=False)
                return list(self._tokens)
            else:
                sig = ("file", path, st.st_mtime_ns, st.st_size, st.st_ino)
                if sig != self._source_sig:
                    try:
                        with open(path, encoding="utf-8-sig") as f:
                            text = f.read()
                    except OSError as e:
                        err_sig = ("read_err", path, st.st_mtime_ns, st.st_size, str(e))
                        if err_sig != self._source_sig:
                            self._source_sig = err_sig
                            self._log_fn("[config] 读 token 失败：%s\n" % e)
                            self._apply_tokens_locked([], path, log=False)
                        return list(self._tokens)
                    parsed = parse_tokens_text(text, allow_comma=False)
                    self._source_sig = sig
                    self._apply_tokens_locked(parsed, path, log=True)
                return list(self._tokens)

        # 文件不存在或未配置时，兜底读取环境变量 ARONA_TOKENS
        raw_env = self._resolve_env_tokens()
        sig = ("env", raw_env)
        if sig != self._source_sig:
            had_tokens = bool(self._tokens)
            parsed = parse_tokens_text(raw_env, allow_comma=True) if raw_env else []
            self._source_sig = sig
            if parsed:
                self._apply_tokens_locked(parsed, "环境变量 ARONA_TOKENS", log=True)
            else:
                self._apply_tokens_locked([], path or "环境变量 ARONA_TOKENS", log=had_tokens)
        return list(self._tokens)

    def reload_if_changed(self) -> list[str]:
        """检查文件 (mtime_ns, size) 或兜底环境变量，有变更则热加载。"""
        with self._lock:
            return self._reload_locked()

    def tokens(self) -> list[str]:
        return self.reload_if_changed()

    def token_count(self) -> int:
        return len(self.reload_if_changed())

    def _is_quarantined_locked(self, slot: int, now: float) -> bool:
        return self.quarantine_until.get(slot, 0.0) > now

    def _is_cooled_locked(self, slot: int, domain: str, now: float) -> bool:
        return self.cooldown_until.get((slot, domain), 0.0) > now

    def _locate_slot_locked(self, slot: int, token: str | None) -> int | None:
        if token is not None:
            if 0 <= slot < len(self._tokens) and self._tokens[slot] == token:
                return slot
            try:
                return self._tokens.index(token)
            except ValueError:
                return None
        return slot if 0 <= slot < len(self._tokens) else None

    def pick_next(
        self,
        domain: str,
        *,
        exclude_tokens: set[str] | None = None,
        allow_probe: bool = True,
    ) -> tuple[int, str, bool] | None:
        """选择当前域的下一个可用槽位，返回 (slot, token, is_probe) 或 None。

        - 优先从非隔离且当前域未冷却的健康槽位中按策略（round_robin / failover）选取；
        - 若请求刚进入（allow_probe=True）时所有非隔离槽位均处于当前域冷却，则挑冷却剩余
          最短的 1 把尝试探测（避免错过 0 点额度重置）；
        - 对 4005/4007 全局隔离中的槽位绝不选取、绝不自动探测！
        """
        dom = domain if domain in DOMAINS else "raid"
        excluded = exclude_tokens or set()
        with self._lock:
            self._reload_locked()
            n = len(self._tokens)
            if n == 0:
                return None
            now = self._clock()

            if self.strategy == "failover":
                order = list(range(n))
            else:
                start = self._rr_cursor.get(dom, 0) % n
                order = [(start + offset) % n for offset in range(n)]

            for idx in order:
                tok = self._tokens[idx]
                if tok in excluded:
                    continue
                if self._is_quarantined_locked(idx, now):
                    continue
                if self._is_cooled_locked(idx, dom, now):
                    continue
                if self.strategy == "round_robin":
                    self._rr_cursor[dom] = (idx + 1) % n
                return idx, tok, False

            if not allow_probe:
                return None

            # 仅在非隔离、仅当前域冷却的槽位中选剩余冷却最短的 1 把探测
            cooled_candidates: list[tuple[float, int]] = []
            for idx in range(n):
                tok = self._tokens[idx]
                if tok in excluded:
                    continue
                if self._is_quarantined_locked(idx, now):
                    continue
                until = self.cooldown_until.get((idx, dom), 0.0)
                if until > now:
                    cooled_candidates.append((until, idx))

            if not cooled_candidates:
                return None
            cooled_candidates.sort(key=lambda item: (item[0], item[1]))
            best_slot = cooled_candidates[0][1]
            return best_slot, self._tokens[best_slot], True

    def mark_cooldown(self, slot: int, domain: str, *, token: str | None = None) -> None:
        """对指定槽位的当前域挂 4003 冷却（不影响另一域）。"""
        dom = domain if domain in DOMAINS else "raid"
        with self._lock:
            idx = self._locate_slot_locked(slot, token)
            if idx is None:
                return
            if self.cooldown_4003 > 0.0:
                self.cooldown_until[(idx, dom)] = self._clock() + self.cooldown_4003
            else:
                self.cooldown_until.pop((idx, dom), None)

    def mark_quarantine(self, slot: int, *, token: str | None = None) -> None:
        """对指定槽位挂 4005/4007 全局隔离（隔离期内绝不重打，防止续封）。"""
        with self._lock:
            idx = self._locate_slot_locked(slot, token)
            if idx is None:
                return
            if self.cooldown_ban > 0.0:
                self.quarantine_until[idx] = self._clock() + self.cooldown_ban
            else:
                self.quarantine_until.pop(idx, None)

    def mark_success(self, slot: int, domain: str, *, token: str | None = None) -> None:
        """探测或请求成功时清除该槽位当前域的残留冷却。"""
        dom = domain if domain in DOMAINS else "raid"
        with self._lock:
            idx = self._locate_slot_locked(slot, token)
            if idx is None:
                return
            self.cooldown_until.pop((idx, dom), None)

    def min_quarantine_remaining(self) -> int:
        """返回隔离中槽位的最短剩余秒数（向上取整），供 503 提示使用。"""
        with self._lock:
            now = self._clock()
            rems = [
                until - now
                for idx, until in self.quarantine_until.items()
                if 0 <= idx < len(self._tokens) and until > now
            ]
            if not rems:
                return 0
            return int(math.ceil(min(rems)))

    def health_status(self) -> dict:
        """返回严格脱敏的池状态（仅槽位号与剩余秒数，零明文泄露）。"""
        with self._lock:
            self._reload_locked()
            now = self._clock()
            slots_info: list[dict[str, int]] = []
            healthy_friends = 0
            healthy_raid = 0
            for idx in range(len(self._tokens)):
                f_rem = max(0.0, self.cooldown_until.get((idx, "friends"), 0.0) - now)
                r_rem = max(0.0, self.cooldown_until.get((idx, "raid"), 0.0) - now)
                q_rem = max(0.0, self.quarantine_until.get(idx, 0.0) - now)
                f_s = int(math.ceil(f_rem)) if f_rem > 0.0 else 0
                r_s = int(math.ceil(r_rem)) if r_rem > 0.0 else 0
                q_s = int(math.ceil(q_rem)) if q_rem > 0.0 else 0
                if q_s == 0 and f_s == 0:
                    healthy_friends += 1
                if q_s == 0 and r_s == 0:
                    healthy_raid += 1
                slots_info.append(
                    {
                        "slot": idx,
                        "friends_cooldown_s": f_s,
                        "raid_cooldown_s": r_s,
                        "quarantined_s": q_s,
                    }
                )
            return {
                "strategy": self.strategy,
                "token_count": len(self._tokens),
                "healthy_friends": healthy_friends,
                "healthy_raid": healthy_raid,
                "slots": slots_info,
            }


def _default_env_tokens() -> str:
    return (os.environ.get("ARONA_TOKENS") or _FILE_CFG.get("ARONA_TOKENS") or "").strip()


POOL = TokenPool(
    token_file=lambda: TOKEN_FILE,
    env_tokens=_default_env_tokens,
    strategy=STRATEGY,
    cooldown_4003=COOLDOWN_4003,
    cooldown_ban=COOLDOWN_BAN,
)


def current_tokens() -> list[str]:
    """返回默认池当前已加载的全部 token（按文件 mtime 热加载）。"""
    return POOL.reload_if_changed()


def current_token() -> str:
    """向后兼容 v1.0.0：返回首个可用 token，无则返回空串。"""
    toks = current_tokens()
    return toks[0] if toks else ""


# ----------------------------------------------------------------- HTTP 工具
def _json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _json_ctype(value: str | None) -> str:
    """上游只接受 JSON：不认的 Content-Type 一律兜成 application/json。"""
    ct = (value or "").strip()
    return ct if "json" in ct.lower() else "application/json"


def _extract_upstream_code(raw: bytes) -> int | None:
    """从上游 JSON 响应中提取整数 code 字段，失败返回 None。"""
    if not raw:
        return None
    try:
        obj = json.loads(raw.decode("utf-8", "ignore"))
        if isinstance(obj, dict) and "code" in obj:
            val = obj["code"]
            if isinstance(val, int) and not isinstance(val, bool):
                return val
            if isinstance(val, str) and val.strip().lstrip("-").isdigit():
                return int(val.strip())
    except Exception:  # noqa: BLE001
        pass
    return None


def _slot_trace(slots: list[int]) -> str:
    return "->".join("slot#%d" % s for s in slots)


def _format_post_extra(
    tried_slots: list[int],
    cost_ms: int,
    upstream_code: int | None,
    used_probe: bool,
) -> str:
    parts = [_slot_trace(tried_slots), "%dms" % cost_ms]
    if upstream_code is not None:
        parts.append("upstream_code=%d" % upstream_code)
    if used_probe:
        parts.append("probe")
    return " ".join(parts)


class Handler(BaseHTTPRequestHandler):
    server_version = "arona-relay/" + VERSION
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # 访问日志自己打，屏蔽 BaseHTTPRequestHandler 的 stderr 噪音
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass

    # ------------------------------------------------------------ 运行配置解析
    def _pool(self) -> TokenPool:
        p = getattr(self.server, "pool", None)
        return p if p is not None else POOL

    def _shared_key(self) -> str:
        k = getattr(self.server, "shared_key", None)
        return SHARED_KEY if k is None else k

    def _upstream(self) -> str:
        u = getattr(self.server, "upstream", None)
        return UPSTREAM if u is None else u

    def _max_body(self) -> int:
        m = getattr(self.server, "max_body", None)
        return MAX_BODY if m is None else m

    def _timeout(self) -> float:
        t = getattr(self.server, "timeout", None)
        return TIMEOUT if t is None else t

    def _opener(self):
        o = getattr(self.server, "opener", None)
        return _OPENER if o is None else o

    # ------------------------------------------------------------ 工具
    def _client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP") or ""
        first = xff.split(",")[0].strip()
        return first or self.client_address[0]

    def _access_log(self, status: int, extra: str = "") -> None:
        sys.stderr.write(
            "%s %s host=%s %s %s -> %d%s\n"
            % (
                time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                self._client_ip(),
                self.headers.get("Host", "-"),
                self.command,
                self.path,
                status,
                (" " + extra) if extra else "",
            )
        )
        sys.stderr.flush()

    def _send(
        self,
        status: int,
        payload: bytes,
        ctype: str = "application/json; charset=utf-8",
        *,
        close: bool = False,
    ) -> None:
        if close:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        if close:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _send_json(self, status: int, obj, *, close: bool = False) -> None:
        self._send(status, _json_bytes(obj), close=close)

    # ------------------------------------------------------------ 路由
    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0].rstrip("/") in ("/healthz", "/health"):
            pool = self._pool()
            status_info = pool.health_status()
            shared_key_set = bool(self._shared_key())
            token_loaded = status_info["token_count"] > 0
            payload = {
                "ok": shared_key_set and token_loaded,
                "version": VERSION,
                "upstream": self._upstream(),
                "token_loaded": token_loaded,
                "shared_key_set": shared_key_set,
                "strategy": status_info["strategy"],
                "token_count": status_info["token_count"],
                "healthy_friends": status_info["healthy_friends"],
                "healthy_raid": status_info["healthy_raid"],
                "slots": status_info["slots"],
            }
            self._send_json(200, payload)
            self._access_log(200, "healthz")
            return
        self._send_json(404, {"code": 404, "message": "只提供 GET /healthz 与 POST /api/*"})
        self._access_log(404)

    do_HEAD = do_GET

    def do_POST(self) -> None:  # noqa: N802
        started = time.monotonic()
        shared_key = self._shared_key()
        if not shared_key:
            self._send_json(503, {"code": 503, "message": "中转未配置 PROXY_KEY，拒绝服务"}, close=True)
            self._access_log(503, "no-shared-key")
            return

        given = self.headers.get("X-Proxy-Key", "")
        if not hmac.compare_digest(given.strip(), shared_key):
            self._send_json(401, {"code": 401, "message": "X-Proxy-Key 缺失或不匹配"}, close=True)
            self._access_log(401, "bad-key")
            return

        path = self.path.split("?", 1)[0]
        if not path.startswith("/api/"):
            self._send_json(404, {"code": 404, "message": "只转发 /api/*"}, close=True)
            self._access_log(404)
            return

        pool = self._pool()
        tokens_now = pool.reload_if_changed()
        if not tokens_now:
            self._send_json(503, {"code": 503, "message": "中转侧没有可用的 arona token"}, close=True)
            self._access_log(503, "no-token")
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            self._send_json(411, {"code": 411, "message": "需要 Content-Length"}, close=True)
            self._access_log(411)
            return
        max_body = self._max_body()
        if length > max_body:
            self._send_json(413, {"code": 413, "message": "请求体超过 %d 字节" % max_body}, close=True)
            self._access_log(413)
            return
        body = self.rfile.read(length) if length else b""

        domain = domain_of(path)
        upstream = self._upstream()
        timeout = self._timeout()
        opener = self._opener()
        req_ctype = _json_ctype(self.headers.get("Content-Type"))

        max_attempts = max(1, len(tokens_now))
        tried_slots: list[int] = []
        tried_tokens: set[str] = set()
        used_probe = False
        last_4003: tuple[int, str, bytes, int | None] | None = None
        last_resp: tuple[int, str, bytes, int | None] | None = None

        while len(tried_slots) < max_attempts:
            picked = pool.pick_next(
                domain,
                exclude_tokens=tried_tokens,
                allow_probe=(len(tried_slots) == 0),
            )
            if picked is None:
                break
            slot, token, is_probe = picked
            tried_slots.append(slot)
            tried_tokens.add(token)
            if is_probe:
                used_probe = True

            req = urllib.request.Request(
                upstream + path,
                data=body,
                method="POST",
                headers={
                    # 关键：只带 token，不转发客户端的 Authorization / Cookie 之类
                    "Authorization": "ba-token " + token,
                    # arona 只吃 JSON：客户端漏发或发错 Content-Type 时兜成 application/json，
                    # 否则上游会以 HTTP 200 + code 500 的形式报错，看起来像中转的问题
                    "Content-Type": req_ctype,
                    "Accept": "application/json",
                    "User-Agent": "arona-relay/" + VERSION,
                },
            )
            try:
                with opener.open(req, timeout=timeout) as resp:
                    status, ctype, raw = resp.status, resp.headers.get("Content-Type", ""), resp.read()
            except urllib.error.HTTPError as e:  # 上游非 2xx：原样带回（仍解析业务码决定是否切槽）
                status, ctype, raw = e.code, e.headers.get("Content-Type", ""), e.read()
            except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
                cost = int((time.monotonic() - started) * 1000)
                trace = _slot_trace(tried_slots)
                self._send_json(502, {"code": 502, "message": "上游不可达：%s" % e})
                self._access_log(502, "%s %dms upstream-error" % (trace, cost))
                return

            upstream_code = _extract_upstream_code(raw)
            last_resp = (status, ctype, raw, upstream_code)

            if upstream_code == 4003:
                pool.mark_cooldown(slot, domain, token=token)
                last_4003 = last_resp
                if is_probe:
                    break
                continue

            if upstream_code in (4005, 4007):
                pool.mark_quarantine(slot, token=token)
                if is_probe:
                    break
                continue

            # 200 或确定性业务码（3025/3005/4002 等）：不切换，原样透传
            pool.mark_success(slot, domain, token=token)
            self._send(status, raw, ctype or "application/json; charset=utf-8")
            cost = int((time.monotonic() - started) * 1000)
            self._access_log(status, _format_post_extra(tried_slots, cost, upstream_code, used_probe))
            return

        if not tried_slots:
            rem_q = pool.min_quarantine_remaining()
            self._send_json(
                503,
                {
                    "code": 503,
                    "message": "中转侧所有 token 均处于封禁/失效隔离保护中（约 %ds 后恢复）" % rem_q,
                },
            )
            self._access_log(503, "all-quarantined")
            return

        # 全部候选槽位均失败：优先返回最后一轮真实的 4003 上游响应体
        chosen = last_4003 if last_4003 is not None else last_resp
        assert chosen is not None
        status, ctype, raw, upstream_code = chosen
        self._send(status, raw, ctype or "application/json; charset=utf-8")
        cost = int((time.monotonic() - started) * 1000)
        self._access_log(status, _format_post_extra(tried_slots, cost, upstream_code, used_probe))

    def do_PUT(self) -> None:  # noqa: N802
        self._not_allowed()

    do_DELETE = do_PATCH = do_PUT

    def _not_allowed(self) -> None:
        self._send_json(405, {"code": 405, "message": "只支持 GET /healthz、POST /api/*"}, close=True)
        self._access_log(405)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler] = Handler,
        *,
        pool: TokenPool | None = None,
        shared_key: str | None = None,
        upstream: str | None = None,
        max_body: int | None = None,
        timeout: float | None = None,
        opener=None,
    ) -> None:
        self.pool = pool
        self.shared_key = shared_key
        self.upstream = upstream.rstrip("/") if upstream is not None else None
        self.max_body = max_body
        self.timeout = timeout
        self.opener = opener
        super().__init__(server_address, handler_cls)


def main() -> int:
    raw_strategy = conf("PROXY_STRATEGY", "round_robin").lower()
    if raw_strategy and raw_strategy not in VALID_STRATEGIES:
        sys.stderr.write("[warn] 未知 PROXY_STRATEGY=%r，已回退为 round_robin\n" % raw_strategy)
    if not SHARED_KEY:
        sys.stderr.write("[warn] PROXY_KEY 未设置：所有 /api/* 请求都会被 503 拒绝\n")
    toks = current_tokens()
    if toks:
        sys.stderr.write(
            "[boot] token 池就绪（%d 把，策略 %s，4003 冷却 %ds，封禁隔离 %ds），上游 %s\n"
            % (len(toks), POOL.strategy, int(POOL.cooldown_4003), int(POOL.cooldown_ban), UPSTREAM)
        )
    else:
        sys.stderr.write("[warn] %s 不存在或为空（且未配置 ARONA_TOKENS）：现在只有 /healthz 可用\n" % TOKEN_FILE)

    srv = Server((BIND, PORT), Handler)
    sys.stderr.write("[boot] arona-relay %s 监听 %s:%d（HTTP，TLS 交给前置反代）\n" % (VERSION, BIND, PORT))

    def _stop(signum, _frame):
        sys.stderr.write("[boot] 收到信号 %d，退出\n" % signum)
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
