# BotBod 中枢多架构容器镜像定义（支持 amd64 与 arm64）
FROM python:3.12-slim

# 可选构建参数：是否在镜像中预装开源语音依赖（edge-tts 与 faster-whisper）
ARG INSTALL_VOICE_DEPS=true

# 运行期与构建期基础环境变量
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    BOTBOD_HTTP_HOST=0.0.0.0 \
    BOTBOD_HTTP_PORT=8080 \
    BOTBOD_MCP_PORT=8081 \
    BOTBOD_DB_PATH=/var/lib/botbod/db/botbod.sqlite3 \
    BOTBOD_AUDIT_LEDGER_PATH=/var/lib/botbod/audit/ledger.jsonl \
    BOTBOD_PLUGINS_DIR=/app/adapters \
    BOTBOD_APPROVAL_TIMEOUT_S=60 \
    BOTBOD_DND_ENABLED=false \
    BOTBOD_MEDIA_STUB_MODE=false \
    BOTBOD_DEFAULT_LANG=en \
    BOTBOD_STT_ENGINE=faster-whisper \
    BOTBOD_WHISPER_MODEL=small \
    BOTBOD_WHISPER_DEVICE=auto \
    BOTBOD_WHISPER_COMPUTE_TYPE=int8 \
    BOTBOD_STT_LANGUAGE=auto \
    BOTBOD_TTS_ENGINE=edge-tts \
    BOTBOD_TTS_VOICE=auto \
    BOTBOD_AUTO_TTS_ON_BOT_REPLY=true \
    BOTBOD_MDNS_ENABLED=true \
    BOTBOD_MDNS_HOSTNAME=botbod.local \
    BOTBOD_DISABLE_PUBLIC_ENDPOINTS=0 \
    HF_HOME=/var/lib/botbod/cache/huggingface \
    HF_HUB_DISABLE_XET=1 \
    PYTHONPATH=/app/hub/src:/app/adapters/_sdk/src:/app

WORKDIR /app

# 安装开源音频转码与本地离线语音合成基础运行库（ffmpeg / espeak-ng），并创建非特权系统用户与持久化目录
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg espeak-ng \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 botbod \
    && useradd --system --uid 10001 --gid 10001 --home-dir /app --shell /sbin/nologin botbod \
    && mkdir -p /var/lib/botbod/db /var/lib/botbod/audit /var/lib/botbod/registry /var/lib/botbod/sockets /var/lib/botbod/cache/huggingface /var/log/botbod /etc/botbod

# 复制根工作区配置、契约、源代码、适配器与内置控制台/刷机台静态前端（构建上下文为仓库根目录）
COPY pyproject.toml ./
COPY spec ./spec
COPY hub ./hub
COPY adapters ./adapters
COPY web ./web
COPY console-dist ./console-dist

# 合并提取根工程、hub、适配器 SDK 及全部适配器子包的运行时三方依赖并安装，再安装本地工作区包
RUN python -c "import pathlib, re, subprocess, sys, tomllib; files = [pathlib.Path('/app/pyproject.toml')]; files.extend([p for p in [pathlib.Path('/app/hub/pyproject.toml'), pathlib.Path('/app/adapters/_sdk/pyproject.toml'), *sorted(pathlib.Path('/app/adapters').glob('*/pyproject.toml'))] if p.is_file()]); local_names = set(); deps = []; seen = set(); [local_names.add(re.sub(r'[-_.]+', '-', d['project']['name']).lower()) for f in files for d in [tomllib.loads(f.read_text(encoding='utf-8'))] if d.get('project', {}).get('name')]; [seen.add(dep) or deps.append(dep) for f in files for dep in tomllib.loads(f.read_text(encoding='utf-8')).get('project', {}).get('dependencies', []) if dep not in seen]; third_party = [d for d in deps if re.sub(r'[-_.]+', '-', re.split(r'[<>=!~;\[\s]', d, 1)[0]).lower() not in local_names]; subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', *third_party]) if third_party else None" \
    && if [ -f /app/hub/pyproject.toml ]; then pip install --no-cache-dir --no-deps /app/hub; fi \
    && if [ -f /app/adapters/_sdk/pyproject.toml ]; then pip install --no-cache-dir --no-deps /app/adapters/_sdk; fi \
    && for plugin_dir in /app/adapters/*; do \
         if [ -d "$plugin_dir" ] && [ "$(basename "$plugin_dir")" != "_sdk" ] && [ -f "$plugin_dir/pyproject.toml" ]; then \
           pip install --no-cache-dir --no-deps "$plugin_dir"; \
         fi; \
       done \
    && if [ "$INSTALL_VOICE_DEPS" = "true" ]; then \
         pip install --no-cache-dir "edge-tts>=6.1.0" "faster-whisper>=1.1.0"; \
       fi \
    && chown -R botbod:botbod /app /var/lib/botbod /var/log/botbod

# 暴露主网关端口与远端物理 MCP 服务端口
EXPOSE 8080 8081

# 切换至非特权用户运行，禁止以 root 身份启动服务
USER botbod

# 使用标准库对容器内部健康检查端点固定发起零额外依赖探测
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; resp = urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3); sys.exit(0 if resp.status == 200 else 1)"]

# 通过 ASGI 工厂入口启动 BotBod 中枢服务（容器内部固定监听 0.0.0.0:8080）
CMD ["uvicorn", "botbod_hub.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
