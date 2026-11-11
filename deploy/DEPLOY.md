# 部署到一台 Linux 服务器

前提：服务器能运行 Docker（Compose v2），对外开放一个端口（默认 8310），并且能访问你所用的模型服务。

## 首次部署

```sh
git clone --recursive https://github.com/lpfang/learn-claude-code-playground.git /opt/lcc
cd /opt/lcc
cp .env.example .env
# 编辑 .env：
#   UPSTREAM_BASE_URL 模型服务的 Anthropic 兼容接口地址
#   UPSTREAM_API_KEY  你的模型 Key（只放在 gateway 里，沙箱拿不到）
#   MODEL_OVERRIDE    固定使用的模型
#   EVENTS_TOKEN      随机字符串：openssl rand -hex 24
#   LCC_BIND=0.0.0.0  对外监听
docker compose --profile sandbox build      # 构建 api / gateway / 沙箱三个镜像
docker compose up -d --no-build
docker compose exec api python users.py add <用户名>   # 交互输入密码
```

然后访问 `http://<服务器>:8310`。

**注意**：一定要在仓库目录里执行 compose 命令。`HOST_COURSE_DIR` 和 `HOST_WORKSPACES_DIR` 取的是当前目录 `${PWD}`，api 用它们给沙箱挂载课程代码和工作区。

## 国内服务器

- 在 `.env` 里打开 `DEBIAN_MIRROR / PIP_INDEX_URL / PIP_TRUSTED_HOST / NPM_REGISTRY` 这几项镜像设置，构建能从十几分钟缩短到约 2 分钟。阿里云 ECS 可以用内网镜像 `mirrors.cloud.aliyuncs.com`。
- 如果 Docker Hub 连不上，给 dockerd 配代理（`/etc/systemd/system/docker.service.d/http-proxy.conf`）。BuildKit 查询基础镜像元数据时不走这个代理，所以清理磁盘时不要删 `node:22-slim` 和 `python:3.12-slim` 这两个基础镜像，只用 `docker builder prune -af`。真删了，先用 `docker pull` 拉回来再构建。
- 如果从本机上传很慢，就在服务器上构建，只同步源码，不要传镜像。

## 磁盘保护（对外开放前建议做）

沙箱能写的地方有三处，都要有上限，否则恶意程序可以写满服务器磁盘：

- `/tmp` 和 home：沙箱里是限定大小的 tmpfs（64M / 32M），算在沙箱的内存限额里。
- 终端输出：Docker 日志每个沙箱最多 5MB。
- 工作区：api 每 5 秒检查一次，超过 `WORKSPACE_MAX_MB` 或 `WORKSPACE_MAX_FILES` 就停止沙箱。但轮询期间仍可能多写几百 MB，所以硬上限要靠给 `workspaces/` 单独挂一个固定大小的文件系统，这样写满了也只是这个文件系统满，碰不到系统盘：

```sh
cd /opt/lcc && docker compose stop api          # 确认没有运行中的沙箱
fallocate -l 1536M workspaces.img && mkfs.ext4 -q -m 0 workspaces.img
mkdir -p /mnt/ws && mount -o loop workspaces.img /mnt/ws
cp -a workspaces/. /mnt/ws/ && rm -rf /mnt/ws/lost+found && umount /mnt/ws
mv workspaces workspaces.old && mkdir workspaces
echo "/opt/lcc/workspaces.img /opt/lcc/workspaces ext4 loop,nodev,nosuid,nofail 0 0" >> /etc/fstab
systemctl daemon-reload && mount /opt/lcc/workspaces && rm -rf workspaces.old
docker compose up -d
```

`nofail` 的作用：即使这个挂载失败，服务器也能正常开机。

## 更新

```sh
cd /opt/lcc && git pull --recurse-submodules
docker compose --profile sandbox build && docker compose up -d --no-build && docker builder prune -af
```

只改了沙箱镜像时不用重启服务，下一个新会话就会用上新镜像。

## 资源与安全设置（都在 `.env` 里）

| 变量 | 默认 | 作用 |
|---|---|---|
| `SANDBOX_MEM` / `SANDBOX_CPUS` | 1g / 1 | 每个沙箱的内存和 CPU（小机器可以设成 512m / 0.5） |
| `MAX_RUNS_PER_USER` / `MAX_RUNS_TOTAL` | 2 / 6 | 每人、全平台同时运行的会话数 |
| `IDLE_TIMEOUT` | 1800 | 没有浏览器连着、且空闲超过这个秒数的会话，会被删除容器；程序已经退出的会话也算 |
| `RETAIN_DAYS` | 7 | 已关闭的会话，过了这么多天删除工作区、事件记录和会话记录；设为 0 表示一直保留 |
| `WORKSPACE_MAX_MB` / `WORKSPACE_MAX_FILES` | 200 / 20000 | 每个会话工作区的大小和文件数上限，每 5 秒检查一次，超出就停止沙箱 |
| `LOGIN_MAX_FAILS` / `LOGIN_LOCK_SECONDS` | 5 / 900 | 同一 IP 或同一用户名连续输错这么多次，就锁定这么多秒 |
| `DAILY_TOKENS_PER_USER` / `DAILY_TOKENS_TOTAL` | 200 万 / 600 万 | 每人、全平台每天最多用的 tokens，北京时间 0 点重置，设为 0 表示不限。启用额度时必须固定 `MODEL_OVERRIDE`。每次调用前，网关先用供应商的 `count_tokens` 算出本次输入（加 2% 余量），再加上最大输出，在发送前把这笔预留写入账本，结算时退回没用掉的部分。计数失败时改为预留 `UPSTREAM_MAX_INPUT_TOKENS`（供应商保证的最大计费输入量，即上下文窗口，含缓存输入；没配置就拒绝这次调用）。预算保证依赖上游的计数与计费一致，并遵守输出上限。网关只接受纯文本、非流式的请求（课程代码不需要别的）。调用超时或中途失败时，按预占量全额计费 |
| `MAX_OUTPUT_TOKENS` | 16384 | 单次调用的 `max_tokens` 上限。用量上限在每次调用前检查，单次调用最多超出这么多 |
| `REQUEST_DEADLINE` / `MAX_REQUEST_BYTES` | 300 / 1MB | 单次模型调用的总时限和请求体上限 |
| `COOKIE_SECURE` | 0 | 用 HTTPS 访问时设为 1 |

## 账号

```sh
docker compose exec api python users.py list | add <名> | passwd <名> | del <名>
```

没有注册页面，账号只能由管理员创建。密码默认至少 8 位，加 `--allow-short` 可以放宽。

## 运维

- 日志：`docker compose logs -f api gateway`
- 正在运行的沙箱：`docker ps --filter label=lcc.sid`
- 数据：
  - `data/api/api.db`：账号和会话
  - `data/gateway/sessions/*.jsonl`：每次模型调用的完整记录
  - `data/gateway/usage.json`：当天用量
  - `workspaces/<sid>/`：各会话的工作区

  已关闭的会话按 `RETAIN_DAYS` 自动清理；运行中的会话不会被清理，过期的登录也会被清掉。

## HTTPS

默认是纯 HTTP，登录密码明文传输。正式对外使用时，建议加一个 TLS 反向代理（比如 Caddy），由它监听对外端口，并设 `COOKIE_SECURE=1`，同时让 api 只在内网监听。如果 80/443 端口没开，可以用 DNS-01 方式签证书。
