# BotBod 部署与运维指南

本目录提供 BotBod 自托管智能体物理中枢的容器化配置、系统服务单元模板、树莓派与普通主机一键安装脚本以及离线自动化部署测试。

## 目录结构

```text
deploy/
├── Dockerfile               # 基于 Python 3.12 精简镜像的非特权生产容器定义
├── docker-compose.yml       # 安全容器编排配置（无特权模式、无宿主机根挂载、含健康检查与可选隧道边车）
├── .env.example             # 全量中枢环境变量模板与部署端口/隧道配置指引
├── botbod-hub.service     # 具备最小权限沙箱加固的 systemd 服务单元模板
├── quickstart.sh            # 零手工配置、自动生成密钥的普通用户一键快速启动脚本（兼容 Bash 3.2）
├── install.sh               # 兼顾模拟预检与实际落盘的一键部署脚本（兼容 Bash 3.2）
├── README.md                # 本运维文档
└── tests/                   # 部署配置与脚本离线验证测试套件
```

## 1. 零门槛一键快速体验（quickstart.sh）与公网加密隧道

对于希望免去手工复制 `.env`、免去手工调用 `openssl` 生成密钥的普通用户，可直接运行 `deploy/quickstart.sh` 一键初始化并启动 BotBod 中枢与内置控制台：

```bash
# 先执行零副作用预检，查看执行计划与探测结果
./deploy/quickstart.sh --dry-run

# 一键自动生成高熵密钥并启动本地中枢（自动探测 .venv/Python 3.12 或 Docker Compose）
./deploy/quickstart.sh
```

脚本首次运行时会自动完成以下安全初始化（再次运行自动幂等复用已有密钥，绝不覆盖用户既有配置）：

- 在 `--data-dir`（默认 `$HOME/.botbod`，权限 `0700`）下创建 `db/`、`audit/`、`secrets/` 目录；
- 自动生成 64 位十六进制配网 HMAC 密钥，以及 Ed25519 OAuth 公私钥对（`secrets/oauth_private.pem` 与 `secrets/oauth_public.pem`，权限均为 `0600`）；
- 自动写入权限为 `0600` 的 `$DATA_DIR/botbod.env`，默认开启 `BOTBOD_AUTO_BOOTSTRAP=true` 与 `BOTBOD_CONSOLE_ENABLED=true`；
- 本地模式（`--mode local`）会在等待 `GET /healthz` 就绪后输出控制台地址 `http://127.0.0.1:8080/`，并在未传 `--no-browser` 时尝试自动打开浏览器。

常用运行示例：

```bash
# 指定本地模式、自定义端口与数据目录，并不自动打开浏览器
./deploy/quickstart.sh --mode local --data-dir "$HOME/.botbod" --port 8080 --mcp-port 8081 --no-browser

# 仅执行目录与密钥初始化（生成 botbod.env 后立即退出，不拉起进程）
./deploy/quickstart.sh --init-only --data-dir "$HOME/.botbod"

# 使用 Docker 容器模式一键拉起，并叠加 Cloudflare 公网加密隧道边车
./deploy/quickstart.sh \
  --mode docker \
  --tunnel-token "<YOUR_CLOUDFLARE_TUNNEL_TOKEN>" \
  --public-url "https://hub.example.com"
```

### 启用可选公网加密隧道边车（`--profile tunnel`）

`deploy/docker-compose.yml` 内置了非特权、全能力剥离的 `botbod-tunnel`（`cloudflare/cloudflared:latest`）可选边车服务，仅在显式启用 `--profile tunnel` 且提供 `BOTBOD_CLOUDFLARE_TUNNEL_TOKEN` 时启动，等待 `botbod-hub` 健康就绪后再建立加密出站隧道（无需在路由器开放入站端口）：

```bash
# 手动通过 Docker Compose 叠加启用加密隧道配置档
BOTBOD_CLOUDFLARE_TUNNEL_TOKEN="<YOUR_CLOUDFLARE_TUNNEL_TOKEN>" \
BOTBOD_PUBLIC_BASE_URL="https://hub.example.com" \
docker compose -f deploy/docker-compose.yml --env-file "$HOME/.botbod/botbod.env" --profile tunnel up -d --build
```

> 安全提示：若通过公网隧道对外访问内置控制台，请先在反向代理或 Cloudflare Access 层启用访问控制，再按需评估是否设置 `BOTBOD_CONSOLE_ALLOW_REMOTE=true`。

## 2. 手工生成运行密钥与环境变量（生产部署）

在任何环境启动前，请复制模板并替换三项必填安全密钥占位符，切勿沿用示例字符串或将真实密钥提交至版本库：

```bash
cp deploy/.env.example deploy/.env
# 生成自主设备配网签名密钥（64 位十六进制）
openssl rand -hex 32
```

请务必核对 `deploy/.env` 中的核心配置：

- `BOTBOD_PROVISIONING_HMAC_SECRET`：HTTP 配网设备令牌铸造与刷新签名密钥。
- `BOTBOD_OAUTH_PUBLIC_KEY`：远端物理服务 OAuth 2.1 公钥文本或本地公钥文件路径。
- `BOTBOD_HTTP_HOST` 与 `BOTBOD_PLUGINS_DIR` / `BOTBOD_DB_PATH` / `BOTBOD_AUDIT_LEDGER_PATH`：用于宿主机原生服务部署；在 Docker Compose 容器编排模式下，容器内部已自动锁定监听 `0.0.0.0:8080`/`8081`、插件目录 `/app/adapters` 与命名数据卷 `/var/lib/botbod`，宿主机侧暴露地址与映射端口通过 `BOTBOD_BIND_ADDR`、`BOTBOD_HTTP_PORT`、`BOTBOD_MCP_PORT` 控制。

## 3. 容器化一键编排（Docker Compose）

本配置默认采用非特权容器用户（身份编号 `10001`）、禁用特权模式、剥离全部内核特权能力、阻止提权并仅挂载命名数据卷 `botbod_data`，宿主机映射端口默认仅绑定本机回环地址。`docker-compose.yml` 已配置可选 `env_file`（`.env` 非强制存在），同时支持直接通过 `--env-file` 或宿主机环境变量注入配置。

1. 在工作区根目录或本目录启动中枢容器：
   ```bash
   docker compose -f deploy/docker-compose.yml --env-file deploy/.env up -d --build
   ```
2. 若需同时启动网页烧录与配参台静态服务，可叠加启用网页配置档：
   ```bash
   docker compose -f deploy/docker-compose.yml --env-file deploy/.env --profile web up -d
   ```
3. 查看健康检查状态（容器定期探测 `GET /healthz`）：
   ```bash
   docker compose -f deploy/docker-compose.yml ps
   ```

如需对外网提供服务，请在宿主机前置配置具备传输层加密的反向代理，不建议直接将未加密端口暴露至公网。

## 4. Linux 与树莓派主机部署（systemd 服务）

### 第一步：无副作用模拟预检

正式写入系统目录前，推荐先执行 `--dry-run` 校验必需环境变量完整性与数据卷目录可写性：

```bash
./deploy/install.sh --env-file deploy/.env --dry-run
```

说明：
- 若缺失任何必需环境变量，`install.sh` 将立即拒收并准确列出缺失变量名称。
- 若 `--data-dir` 指向不可写路径，预检阶段将直接报错拦截。
- 若希望拒绝未替换的示例占位符，可附加 `--strict-secrets` 参数。

### 第二步：正式安装与激活服务

1. 确保系统已创建低权限运行账号 `botbod`（首次部署可通过系统命令添加无登录系统账号）。
2. 使用管理员权限执行安装，或在非特权账户下通过 `--prefix`、`--config-dir`、`--service-dir`、`--data-dir` 与 `--log-dir` 指定用户可写目录（无网纯配置渲染场景可附加 `--skip-venv`，离线轮子包安装可附加 `--wheelhouse DIR`）：
   ```bash
   sudo ./deploy/install.sh install --env-file deploy/.env --strict-secrets
   ```
3. 若安装于系统服务目录，可执行服务重载与开机自启：
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now botbod-hub.service
   sudo systemctl status botbod-hub.service
   ```

## 5. 安全与合规注意事项

- **最小权限运行**：禁止以超级用户身份运行中枢进程；服务单元默认开启 `NoNewPrivileges=true`、`PrivateTmp=true`、`ProtectSystem=strict` 与 `ProtectHome=true`。
- **严禁外部专有凭据与禁止组件**：部署脚本、环境变量模板与容器镜像严禁携带外部厂商专有个人令牌、专有控制面域名、公开测试私钥及非许可编码组件。
- **构建上下文忽略建议**：在具备独立构建忽略规则的部署环境中，建议忽略 `.git`、`.venv`、`tests` 与缓存目录以减小镜像传输体积。

## 6. 离线测试与合规验证

在工作区根目录可执行以下离线验证命令，无需启动容器守护进程或联网：

```bash
bash -n deploy/install.sh
bash -n deploy/quickstart.sh
.venv/bin/pytest deploy/tests -p no:cacheprovider -v --tb=short
.venv/bin/ruff check deploy/tests
.venv/bin/python scripts/check_compliance.py --root . --format json
```
