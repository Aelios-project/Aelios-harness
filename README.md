# Aelios Harness

Aelios Harness 是一个放在本机的白盒编码 harness，基于 [microsoft/FreeHand](https://github.com/microsoft/FreeHand)，加上了 [Aelios](https://github.com/Aelios-project) 的记忆和工作方式。

FreeHand 的思路没变：给前沿模型一段很短的运行说明和一个 `bash`，上下文怎么管、下一步做什么都由模型决定。这个分支在它上面补了几样长时间干活需要的东西：

- 后台任务
- 图片
- 交接信
- 白盒记忆
- 项目
- 原生 `edit` / `grep`

所有东西都是普通文件，打开就能看、能改、能回滚。

> Alpha。和 FreeHand 一样**没有沙箱**：模型的命令以你的权限直接运行，不会先问。不信任的代码请放进容器或虚拟机里跑（见 [docs/container.md](docs/container.md) 和 [docs/security.md](docs/security.md)）。

## 比 FreeHand 多了什么

| 功能 | 说明 |
|---|---|
| **后台任务** `job` | `bash` 超时后命令不会被杀，转成后台任务继续跑。模型用 `job` 列出任务、按游标读新增日志、停止进程组。重启后任务记录还在。 |
| **图片** `read_image` | 图片只在当轮发给模型，之后折叠成带 32 位 key 的占位符，用 `<pic-summary>` 留下文字摘要。以后要再看，就用 key 重新打开。会话里原有的历史图片不折叠。 |
| **交接信** `/handoff` | 上下文快满时（默认窗口的 78%），同一个模型按固定五段，用第一人称给下一个自己写一封信：目标与约束、已确认的事实、已完成改动、现场状态、下一步。写完后旧对话归档，只保留最近几轮原文。`/compact` 是它的别名。 |
| **白盒记忆** | 与 [Aelios Lite](https://git.dan9.si/Aelios-project/Aelios-lite) 兼容的记忆库，默认在 `~/.freehand/memory`：`core.md` 加 `entries/*.md`，索引在 `.aelios-lite/index.db`。每轮自动注入核心和命中的条目。模型可以检索、写入、修改，每次改动都有历史。默认每 6 轮或空闲 3 分钟跑一次 `/remember`，把值得记的决定和偏好存下来。聊天只归档可见文字。 |
| **项目** | 类似 Claude Projects：一个文件夹，加上它的说明和共享资料。元数据放在 `~/.freehand/projects/<slug>/`，不进仓库。记忆按 `global` 和 `project:<slug>` 分作用域，跨项目读写会被拒绝。 |
| **`edit` / `grep`** | `edit` 做精确、唯一匹配的文本替换，原子写入、可撤销。`grep` 用固定版本的 [sift-light](https://www.npmjs.com/package/sift-light) 做普通精确搜索，需要 Node.js 22.19+；不需要的话在配置里设 `"grep": false`。 |
| **Aelios 外观** | Web 界面换成 Aelios 的星夜 / 晨雾主题，多了“今天”概览：正在跑的会话、下一次交接的位置、后台任务、交接记录、记忆和图片。交接信的正文和路径不会发到页面。 |

配置项都在 [docs/config.md](docs/config.md)，见其中 Native edit and grep、Handoff letters、White-box memory 几节。

## 安装

支持 macOS 和 Linux（Windows 可用 WSL2）。一行安装（没有 [uv](https://docs.astral.sh/uv/) 会先自动装上，再用它自带的 Python 3.12 装 Aelios Harness）：

```bash
curl -LsSf https://raw.githubusercontent.com/Aelios-project/Aelios-harness/main/install.sh | sh
```

已经有 uv 的话，等价于：

```bash
uv tool install --python 3.12 git+https://github.com/Aelios-project/Aelios-harness
```

装好后运行 `freehand login` 登录（或配置自己的网关），然后在项目目录里运行 `freehand`。以后用 `freehand update` 升级，会从本仓库拉最新版。

装好后命令仍然叫 `freehand`，会和上游 FreeHand 的安装互相覆盖，两个只能留一个。

## 用法

```bash
cd your/project
freehand            # 终端界面
freehand web        # 浏览器界面
freehand -p "修一下失败的测试"   # 一次性无头运行
```

登录、模型、网关等用法和上游一样，见 [docs/usage.md](docs/usage.md) 和 [docs/gateway.md](docs/gateway.md)。

### 桌面版

桌面版可选，会把文件、改动、Git 和终端放在对话旁边，和终端共用会话与设置。目前支持 macOS（Apple Silicon / Intel）和 Linux (x64)，原生 Windows coming soon。这个分支还没发布安装包，需要从源码构建（Node 22.12 或以上，并先装好上面的 `freehand`）：

```bash
git clone https://github.com/Aelios-project/Aelios-harness.git && cd Aelios-harness/desktop
npm install
npm run app        # 构建 desktop/dist/mac-arm64/Freehand.app；`npm start` 不构建直接运行
```

更多见 [desktop/README.md](desktop/README.md)、[docs/web-ui.md](docs/web-ui.md) 和 [docs/workbench.md](docs/workbench.md)。

### 共用一份记忆

记忆库就是一个 Aelios Lite 目录。想让 Claude Code、Pi 等其他工具和它共用同一份记忆，把 Aelios Lite 的 stdio MCP 指向同一个目录即可：

```bash
node /path/to/Aelios-lite/bin/aelios-lite-mcp.mjs --vault ~/.freehand/memory
```

## 开发

```bash
uv sync --extra dev
uv run pyflakes src tests .github/scripts          # 必须没有输出
uv run pytest -q tests/test_runtime.py -k <name>   # 改哪里跑哪里
uv run --no-sync python .github/scripts/ci.py parallel --shards 3 -- uv run --no-sync pytest -q --suite=core
```

更多约定见 [AGENTS.md](AGENTS.md) 和 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 仓库与同步

- 日常开发在 [git.dan9.si/Aelios-project/Aelios-harness](https://git.dan9.si/Aelios-project/Aelios-harness)，GitHub 上的 [Aelios-project/Aelios-harness](https://github.com/Aelios-project/Aelios-harness) 是镜像。
- 会定期合并上游 FreeHand 的 `main`。
- 改动记录在 [CHANGELOG.md](CHANGELOG.md)。

## 许可

本仓库以 **AGPL-3.0-only** 发布，全文见 [LICENSE-AGPL.md](LICENSE-AGPL.md)。它派生自 Microsoft 的 FreeHand，FreeHand 原有的 MIT 许可保留在 [LICENSE](LICENSE)。第三方组件见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

FreeHand 的论文和基准测试结果见 [上游项目页](https://microsoft.github.io/FreeHand/) 与 [arXiv:2612.02442](https://arxiv.org/abs/2612.02442)。
