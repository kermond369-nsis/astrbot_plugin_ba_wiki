# arona 中转（单源多 Key 轮询与按域隔离故障转移）—— 最小镜像
#
# 只做一件事：用本机出口 IP 去调 api.arona.icu，按域隔离轮询多把 token 并在 4003/4005/4007 时自动切槽。
# 容器**不处理 TLS**：域名、证书、HTTPS 全部交给前置反代；这里只听内网明文 HTTP。
#
# 构建（镜像里不含任何密钥，配置一律运行时挂载）：
#   docker build -t arona-relay:0.9.1 .
# 国内拉不动 Docker Hub 时：
#   docker build --build-arg BASE_IMAGE=docker.1panel.live/library/python:3.12-alpine -t arona-relay:0.9.1 .
ARG BASE_IMAGE=python:3.12-alpine
FROM ${BASE_IMAGE}

LABEL org.opencontainers.image.title="arona-relay" \
      org.opencontainers.image.description="arona.icu multi-key token-injecting relay (HTTP only, TLS by reverse proxy)" \
      org.opencontainers.image.version="0.9.1" \
      org.opencontainers.image.licenses="AGPL-3.0"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PROXY_CONFIG_DIR=/config \
    PROXY_PORT=30303

WORKDIR /app
COPY proxy.py /app/proxy.py
RUN chmod 0555 /app/proxy.py && mkdir -p /config

EXPOSE 30303

HEALTHCHECK --interval=30s --timeout=5s --start-period=3s --retries=3 \
    CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PROXY_PORT','30303'), timeout=4)"

# 刻意不指定 USER：容器要读 /config 里的密钥文件，跑成 root 最省事；
# 隔离靠 compose 的 read_only / cap_drop: ALL / no-new-privileges。
# 注意（rootless docker）：容器内 root 会映射到子 uid，宿主机上 600 的配置文件读不到，
# 那种环境下 config/ 里的文件要给 644（README 排障表有记）。
ENTRYPOINT ["python", "/app/proxy.py"]
