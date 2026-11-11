# learn-claude-code-playground

[learn-claude-code](https://github.com/shareAI-lab/learn-claude-code) 的在线运行版。我们在原教学站每一章的页面里加了一个「▶ 运行」页签，可以在浏览器的终端里直接运行这一章的 agent，同时看到它和模型之间的每一次往来。

## 基于什么

[shareAI-lab/learn-claude-code](https://github.com/shareAI-lab/learn-claude-code)（MIT 许可证）是一门从零构建 agent harness 的课程：

- 共 17 章（s01–s17），从最基本的 agent loop 讲起，依次讲到工具调用、权限、hooks、todo、子 agent、技能加载、上下文压缩、记忆、任务系统、后台任务、定时调度、agent 团队、MCP 插件，最后讲到整合 harness、workflow 运行时和目标循环。
- 每章一个可以直接运行的 `code.py`，配有中、英、日三种语言的讲解。
- 原项目还有一个 Next.js 教学站，提供阅读、模拟演示、源码浏览、版本对比和时间线。

本仓库**不改原项目的任何文件**。原项目以 git submodule 的形式放在 `upstream/`，固定在某个提交上。课程代码在沙箱里原样运行，原教学站的内容也全部保留。

## 我们增加了什么

| | 原项目 | 本仓库增加的 |
|---|---|---|
| 运行代码 | 读者在本机 clone 下来，自己配 API Key 再运行 | 在浏览器里点「▶ 运行」，打开的是一个真实终端，背后是这一章专属的 Docker 沙箱 |
| 看 agent 在做什么 | 读代码、看模拟动画 | **检查器**：网关记录每一次模型调用，按轮次显示 messages 新增了什么、哪些被改写或压缩、tools 和 system prompt 何时变化、thinking 内容、token 用量曲线，还能查看原始 JSON |
| 看 agent 改了什么 | 本机文件 | 实时浏览沙箱里的工作区文件 |
| API Key | 每个读者用自己的 | 由服务器统一提供。Key 只放在网关里，沙箱和浏览器都拿不到。每个沙箱拿到的是一个只对自己会话有效的随机 key |
| 安全 | 在读者本机运行，没有隔离 | 沙箱不能访问外网（只能连到网关）、根文件系统只读、以非 root 身份运行、去掉所有 Linux capabilities，并限制进程数、内存和 CPU |
| 多人使用 | 不涉及 | 账号登录，限制每人和全平台同时运行的会话数，空闲会话自动回收，登录失败会锁定，每天的 token 用量有上限 |
| 每章的引导 | 讲解文档 | 每章有推荐的试运行任务和观察清单（`chapters/chapters.yaml`） |

另外：

- **模型可以换**：网关会固定使用一个模型，所以课程代码不用修改，就能跑在任何提供 Anthropic 兼容接口的模型上。
- **怎么嵌进原站的**：我们的组件放在 `site/overlay/`，再给原站打两个小补丁：一个把「运行」页签挂到章节页上，另一个修改页头的 GitHub 链接，并在页脚加上来源说明。上游更新后可以直接重新构建，补丁对不上时构建会报错。

## 架构

```
浏览器 ──:8310──▶ api（原教学站静态页 + 运行页签 / 登录 / 会话 / 终端 WebSocket / 文件）
                   │ docker.sock
                   ▼
              sandbox-<sid>（原样运行 sXX/code.py，只能访问 gateway）
                   │ ANTHROPIC_BASE_URL=http://gateway:8080/s/<sid>
                   ▼
              gateway（注入 Key、固定模型、记录事件、每日用量上限）──▶ 模型服务
```

课程代码用的是官方 Anthropic SDK。我们只是把 `ANTHROPIC_BASE_URL` 指向网关。每次请求都会带上完整的 `messages[]`，所以网关不用在课程代码里插任何东西，就能看到 harness 每一轮的状态。设计细节见 [PLAN.md](PLAN.md)。

## 本地运行

```sh
git clone --recursive https://github.com/lpfang/learn-claude-code-playground.git
cd learn-claude-code-playground
cp .env.example .env                       # 填 UPSTREAM_API_KEY、MODEL_OVERRIDE、EVENTS_TOKEN
docker compose --profile sandbox build     # 构建 api / gateway / 沙箱镜像
docker compose up -d --no-build            # http://localhost:8310
docker compose exec api python users.py add <用户名>   # 交互输入密码
```

阅读页面不用登录，只有「▶ 运行」需要登录。账号管理命令：`users.py list | add <名> | passwd <名> | del <名>`。

部署到服务器的方法见 [deploy/DEPLOY.md](deploy/DEPLOY.md)。

## 目录

| 路径 | 内容 |
|---|---|
| `upstream/` | 原项目（git submodule，只读） |
| `api/` | FastAPI：登录、章节内容、会话（一个会话一个沙箱容器）、终端桥接、事件转发、工作区文件、静态站点 |
| `gateway/` | LLM 网关：持有 Key、固定模型、把每次调用写成 JSONL 并通过 SSE 推送、每日用量上限 |
| `sandbox/` | 沙箱镜像：Python 3.12 + 课程依赖 + git + pytest |
| `site/` | 教学站：原站 + `overlay/`（运行页签、终端、检查器、文件浏览）+ `patches/`（只改一个文件），由 `build.sh` 构建 |
| `chapters/chapters.yaml` | 每章的推荐任务、观察清单、验证状态 |
| `dev/`、`scripts/` | 模拟上游（不用 Key 也能测试）、事件查看器、命令行运行脚本 |

## 现状

- 用一个 Anthropic 兼容模型实测过 s01–s05：终端、权限确认、hooks、todo、检查器都正常。
- s06–s17 能运行，但还没有逐章验证推荐任务和观察清单。
- 默认使用纯 HTTP。正式对外使用时，请加一层 HTTPS 反向代理（见 DEPLOY.md）。

## 许可证

MIT。课程内容版权归 shareAI Lab 所有，见 [LICENSE](LICENSE) 和 `upstream/LICENSE`。
