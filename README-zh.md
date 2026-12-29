# CrewDesk

把你已经在用的几家 AI 编码命令行工具放进一个群：由一个 AI 调度者分工，代码里的守卫规则管住每一步的边界，属于你的决定由你来做。

[English](README.md)

> **0.1.3 是早期预览版。** 已在 Linux / WSL2 与 macOS（Apple Silicon，`agy-cli`、`dsh-cli`、`codex-cli`）上验证。会有不完善的地方；开始前请先看下面的"平台支持"和"安全、隐私与凭证"。

## 它是什么

- **几家编码 CLI 在一个群里。** CrewDesk 启动你自己安装、自己登录的官方命令行工具（Claude Code、Antigravity CLI、DeepSeek Harness、Codex CLI），也可以通过任意 OpenAI 兼容 API 加只聊天的成员。它不捆绑、不修改这些工具。
- **AI 调度者。** 你选一个成员当调度者。每一轮它读这个任务到目前为止的记录，然后决定：把下一步交给某个成员（带说明、角色、权限档位，可以指定模型），问你，或者结束。它自己做决定的那几轮只能看和说话，永远不改文件。
- **守卫规则写在代码里，不靠提示词。** 每个决定先过守卫规则才执行。成员的权限永远不超过你给它设的上限。第一次改文件之前要你同意（默认开启）。改动不能由做出它的成员自己审查；还有改动没审查也没测试时调度者要结束，先问你。开任务时可用 `--review` / `--reviewer`（或网页勾选"需要审查"）明确要求在改动后完成独立审查，`@名字` 直接派工也支持可选附加审查/测试角色。结束汇报下面，引擎按日志列出做过的审查和测试、是否成功，并客观标注是否观察到读文件或工具调用记录。同一时刻只有一个成员在写。预算（步数、总花费、单个成员的花费）、可配置的单轮超时与内部步数上限、防打转会让任务暂停或熔断。调度者要把改文件的活派给它自己时，任务停下来等你。
- **该你定的事一律等你。** 调度者问你的问题还没回答时，任何会改文件的步骤都不能开始。成员拿到的是你的回答原文，不只是调度者的转述。
- **git 隐藏快照与逐步撤销。** 每个可能改文件的步骤前后，CrewDesk 把项目文件夹记进项目自己的 `.git`，放在隐藏的引用下（`refs/crewdesk/...`），不动你的分支、暂存区和提交。你可以看每一步改了什么，单独撤销一步，回到某一步之前，也可以撤销一次撤销。CrewDesk 从不替你提交或推送。
- **项目记录与存原文。** 新任务开始时，调度者能看到同一个项目以往的任务做了什么。成员的完整回复（方案、规格）可以起个名字留下来，在以后的任务里原样附给成员。
- **几种做法。** *普通*：调度者来定。*`@名字`*：消息直接交给那个成员，默认只读。*竞速*：两个以上成员从同一个起点各做一份，一个接一个做；另一个成员比较各份，你选一份（或都不要），选中的放回项目。*拆分*：调度者提出谁做哪一块（也可以你自己写），你批准后一块一块做。*辩论*：成员按正方、反方、中立只读地辩两轮，调度者给出结论。
- **本机网页加命令行。** `crewdesk serve` 起一个只有本机能连的对话群风格网页：支持跟随系统/暗色/亮色切换、顶栏通知下拉弹层、2 行吸顶任务顶栏、精简侧栏任务卡片、去除界面裸 ID 与 JSON 键名、合并调度者气泡与详情折叠、吸顶待决定跳转条、快捷 `@成员` 芯片、改动和撤销、花费、留下的回复以及团队和设置。服务运行时若包被升级重装，网页和 Windows 启动器会提示先停旧服再重开；重复双击启动器会切回已有窗口。网页自己的文字有中文和英文，快照/撤销等记录提供中文双层说明（下方保留引擎原文）。`crewdesk run` 在终端里做同样的事。
- **只用 Python 标准库。** 后端是纯 Python，没有第三方依赖；网页不需要构建。

## 平台支持

- **Linux 和 WSL2：已验证。** CrewDesk 提供的每个权限档位都在 WSL2（Ubuntu 24.04）里用真实工具实测过。
- **原生 Windows：请用 WSL2。** CrewDesk 本身能在原生 Windows 上启动，但那里各 CLI 适配器一个档位都不声明，这些成员干不了活。要用全部功能，请在 WSL2 里安装和运行；下面的桌面快捷方式可以从 Windows 打开它。
- **macOS（arm64）：`agy-cli`、`dsh-cli`、`codex-cli` 已验证。** 在 macOS 27.2（Apple Silicon）上，`agy-cli`（4 档）、`dsh-cli`（4 档，走 CrewDesk 外置 Seatbelt `sandbox-exec` 盒子）和 `codex-cli`（`read`、`run`，走 Codex 原生 Seatbelt 权限配置）已通过真机冒烟。`claude-cli` 尚未在 macOS 上实测（在 `darwin` 上不声明档位）；Intel Mac 和 macOS 上的 `openai-compatible` 真实请求尚未实测。
- **Python 3.10 或更高**（以安装包的声明为准）。全套自动测试在 Linux（WSL2，Ubuntu 24.04）上用 Python 3.10、3.11 和 3.12 都跑过，在 Windows 上用 Python 3.12 跑过。

## 开始之前

- `git`。任务要求项目是 git 仓库；不是时 CrewDesk 会问要不要运行 `git init`。
- 想当成员的各家官方 CLI，由你自己安装和登录（或者把 API key 放在环境变量里）。见下面的"成员与能力"。
- Linux / WSL2 上的 `dsh-cli` 和 `codex-cli` 需要 `bubblewrap`（`bwrap`）：CrewDesk 把这两个工具整个关在自己的 bubblewrap 盒子里运行，没有它就拒绝运行（Debian 或 Ubuntu 上：`sudo apt install bubblewrap`）。macOS 上 `dsh-cli` 走 CrewDesk 外置 Seatbelt（`sandbox-exec`）盒子，`codex-cli` 走 Codex 原生 Seatbelt 权限配置，不需要 `bwrap`。
- DeepSeek Harness 需要 Node.js 24.9 或更高，key 放在 `DEEPSEEK_API_KEY`。
- `claude-cli` 的 `run` 档会打开 Claude Code 自己的沙箱，沙箱不可用时这一步直接失败；Linux 上它需要什么，请看 Claude Code 的文档。

## 安装

推荐用 pipx：它给 CrewDesk 单独建一个环境，并把 `crewdesk` 命令放进 `PATH`。在 Ubuntu 或 Debian 上装 pipx：

```sh
sudo apt install pipx
pipx ensurepath              # 然后重新打开一个终端
```

```sh
pipx install crewdesk
```

不安装直接运行：

```sh
uvx crewdesk --help
```

从源码目录安装：

```sh
pipx install .
python3 -m crewdesk --help   # 或者不安装，直接在源码目录里运行
```

`pip install .` 在虚拟环境里也可以用。不在虚拟环境里时，如果系统 Python 被标记为外部管理（PEP 668，Ubuntu 24.04 就是这样），pip 会拒绝安装。

### 升级

升级不会改动 `~/.crewdesk`（或 `$CREWDESK_HOME`）里的设置和任务记录。

1. **先停止正在运行的 CrewDesk 服务**（网页侧栏点"停止服务"、双击 `Stop CrewDesk.lnk`，或在终端按 Ctrl-C），避免旧的服务进程在包文件替换后继续被复用。
2. **升级安装包**（Windows 上在 WSL 终端里运行，Linux / macOS 在终端里运行）：

   ```sh
   pipx upgrade crewdesk
   # 如果是用 uv 安装的：
   uv tool upgrade crewdesk
   ```

   如果 `pipx` 报 `this record has no preinstall history`，改跑 `pipx uninstall crewdesk && pipx install crewdesk`（见 [docs/TROUBLESHOOTING-zh.md](docs/TROUBLESHOOTING-zh.md#升级或重装-crewdesk)）。
3. **确认版本并刷新桌面快捷方式**（Windows / WSL2 用户）：

   ```sh
   crewdesk --version
   crewdesk install-shortcut   # 仅 Windows / WSL2：顺便更新启动器和桌面图标
   ```

   如果桌面快捷方式仍显示旧图标，按 F5 刷新桌面或在任务管理器里重启"Windows 资源管理器"即可刷新图标缓存。

## 上手

1. **生成设置文件。**

   ```sh
   crewdesk init
   ```

   它写出 `~/.crewdesk/settings.json`。数据文件夹是 `$CREWDESK_HOME`（设了的话），否则是 `~/.crewdesk`；`--home 目录` 优先于两者，`--settings 文件` 用另一个设置文件。新文件里，`PATH` 上找到的 `claude`、`agy`、`dsh`、`codex` 各有一个成员，上限都是 `read`，还没有调度者。

2. **编辑它。** 选好 `dispatcher`（调度者），按需要调高各成员的 `ceiling`（上限），填 `billing`（计费方式）、预算和 `strengths`（给调度者看的长处）。按 API 计费、工具又不报花费的成员，填上 `price`，CrewDesk 才能估算花费。`vendor`（厂商）可以不写：内置的 CLI 适配器有默认厂商，"审查须来自不同厂商"这条规则就用它。也可以在网页的"团队和设置"里改：保存前列出每一处改动，旧文件留作备份，最多 5 份。网页里成员的 `id` 加了就不能改，厂商只显示、不在表单里改。

   通过 OpenAI 兼容 API 加一个只聊天的成员，是在 `adapters` 下加一项，再加一个用它的成员。文件里只写存放 key 的环境变量的**名字**：

   ```json
   "adapters": {
     "deepseek-api": {
       "type": "openai-compatible",
       "base_url": "https://api.deepseek.com/v1",
       "model": "deepseek-flash",
       "key_env": "DEEPSEEK_API_KEY"
     }
   }
   ```

   ```json
   {"id": "dschat", "name": "DeepSeek chat", "adapter": "deepseek-api",
    "ceiling": "chat", "billing": "api", "vendor": "deepseek"}
   ```

3. **检查成员。**

   ```sh
   crewdesk check
   ```

   列出每个成员的工具装了没有、登录了没有，以及在这台机器上能用哪些档位。网页的首页每次服务启动后也会自动检查一次（有任务在跑时不自动检查），团队页和首页都有"检查成员"按钮。某个成员没登录时，`crewdesk check` 多打印一行登录提示，网页在这个成员下面显示这个工具自己的登录命令（可以复制）和"重新检查"按钮；按 API key 的成员（`dsh-cli`、`openai-compatible`）显示怎样设置环境变量。这些登录命令里，`codex login --device-auth` 已在 WSL2 上实测通过（未在 ChatGPT 安全设置里开启设备码登录时报 `403 Forbidden`，开启后成功）；其余命令（`codex login`、`claude auth login`、`agy login --no-browser`）仍来自工具帮助或厂商文档，CrewDesk 还没有实测过，见 [docs/TROUBLESHOOTING-zh.md](docs/TROUBLESHOOTING-zh.md)。

4. **开始。** 网页：

   ```sh
   crewdesk serve
   ```

   它监听 `127.0.0.1` 的 8787 端口（`--port` 换端口；端口被占用时报错），打印带本次令牌的地址，并尝试打开浏览器：Linux 桌面上用 `xdg-open`，其他系统用默认浏览器。在 WSL 里它不打开浏览器，请在 Windows 的浏览器里打开打印出来的地址，或者用下面说的桌面快捷方式。`--no-browser` 只打印地址。

   或者命令行：

   ```sh
   crewdesk run --project 目录 "要做的事"
   ```

   任务按设置里配好的模型和强度直接开跑，开跑前把它们列出来。开跑前唯一会问的，是目录不是 git 仓库时要不要运行 `git init`。任务进行中，调度者问问题、第一次写入之前、碰到预算上限等情况下会停下来等你。其他命令：`resume`、`stop`、`runs`、`show`、`steps`、`diff`、`undo`、`snapshots`、`record`，各自有 `--help`。

### Windows：桌面快捷方式

在 WSL 里用 `pipx` 装好 CrewDesk 之后：

```sh
crewdesk install-shortcut    # --port 端口；--dry-run 只打印要做什么
```

它把启动器和图标复制到 `%LOCALAPPDATA%\crewdesk`，并生成两个快捷方式：

- Windows 桌面上的 `CrewDesk.lnk`。双击后，`crewdesk serve` 在 WSL 里启动、不显示终端窗口（输出写进数据文件夹里的 `serve.log`，默认是 `~/.crewdesk/serve.log`），网页在一个独立窗口里打开：用 Chrome 或 Edge 的 `--app` 模式和单独的配置文件；两个都没找到时用默认浏览器。
- `%LOCALAPPDATA%\crewdesk` 里的 `Stop CrewDesk.lnk`，用来停止服务。也可以用网页侧栏的"停止服务"。

启动器在 WSL 里找装好的 `crewdesk` 命令（登录 shell 的 `PATH` 里，以及 `~/.local/bin`），所以要用快捷方式，就用 `pipx` 或 `uv tool install crewdesk` 安装。`uvx crewdesk` 不行：它只是临时运行 CrewDesk，不留下命令。这条流程在 Windows 10 + WSL2 上用 Chrome 和 Edge 实测过；测了哪些、哪些还没测（比如 Windows 11）见 [docs/TROUBLESHOOTING-zh.md](docs/TROUBLESHOOTING-zh.md#3-windows-启动器和桌面快捷方式)。

Windows 连着全隧道企业或校园 VPN 时 WSL 连不上网，见 [docs/TROUBLESHOOTING-zh.md](docs/TROUBLESHOOTING-zh.md)。

## 成员与能力

各家 CLI 由你自己安装和登录。CrewDesk 不捆绑、不修改它们：只是带着自己的参数启动它们，有的还关进沙箱盒子里。

四个权限档位：

- `chat`（只聊天）：没有任何工具，只回复文字。
- `read`（只读）：能读文件、搜索，不改任何东西。
- `edit`（改文件）：能改项目文件夹里的文件，不能跑命令。
- `run`（改文件 + 跑命令）：能改文件、跑命令，命令永远在沙箱里跑；能写的是项目文件夹、临时文件夹和工具自己的状态文件夹。没有"不加沙箱跑命令"的档位。

适配器只声明实测能强制执行的档位。要求它没声明的档位会报错，不会悄悄降级。

| 适配器 | 工具 | Linux / WSL 已验证的档位 | `run` 档能否联网 | `run` 档能否写 `.git` | 遇到要批准的操作 | 花费 | 模型列表 |
|---|---|---|---|---|---|---|---|
| `claude-cli` | Claude Code（`claude`） | chat、read、edit、run | 不能 | 能 | 只拒这一次，回合继续 | 工具自报（订阅下是估算） | 别名 haiku、sonnet、opus、fable；设置里可以写完整模型名 |
| `agy-cli` | Antigravity CLI（`agy`） | chat、read、edit、run | 不能 | 不能 | 回合当场结束，没有回复 | 不报 | `agy models` |
| `dsh-cli` | DeepSeek Harness（`dsh`） | chat、read、edit、run | 能 | 不能 | 只拒这一次，回合继续 | 按设置里的价格估算 | DeepSeek API 的模型列表（取不到时用内置列表） |
| `codex-cli` | Codex CLI（`codex`） | read、run | 不能 | 不能 | 只拒这一次，回合继续（由 help 和实测现象推断） | 不报 | `codex debug models`，按登录的账号（取不到时用 codex 自带的目录，并注明没按账号核对） |
| `openai-compatible` | 任意 OpenAI 兼容的聊天 API | chat（所有平台） | 不适用 | 不适用 | 不适用（没有工具） | 按设置里的价格估算 | API 的 `/models` |

说明：

- Linux / WSL2 的档位是在 Claude Code 2.1.337、Antigravity CLI 1.5.25、DeepSeek Harness 0.2.2-rc.5、Codex CLI 0.177.4 上实测的；macOS 27.2（arm64）的档位是在 Antigravity CLI 1.6.4（4 档）、DeepSeek Harness 0.4.0-rc.1（4 档）、Codex CLI 0.180.0（`read`、`run`）上实测的；`claude-cli` 尚未在 macOS 实测。`openai-compatible` 只在 WSL 上对照 DeepSeek 的 API 试过。别的版本行为可能不同。
- 原生 Windows 上四个 CLI 适配器都不声明档位。macOS 上 `claude-cli` 暂不声明档位。
- `codex-cli` 没有 `chat` 和 `edit` 档：找不到可用的办法关掉它的 shell 工具。
- `dsh-cli` 和 `codex-cli` 永远在沙箱盒子里运行：Linux / WSL2 上，CrewDesk 的 bubblewrap 盒子隐藏你自己的文件夹（家目录、`/mnt`、`/media` 等）只露出项目和工具自己的状态文件夹，项目的 `.git` 只读。macOS 上，`dsh-cli` 关在 CrewDesk 的单层 Seatbelt（`sandbox-exec`）盒子里（隐藏 `/Users` 和 `/Volumes`，`.git` 只读），`codex-cli` 使用 Codex 原生 Seatbelt 权限配置（禁读 `/Users` 和 `/Volumes`，`.git` 只读、断网、`GIT_CONFIG_GLOBAL=/dev/null`）。
- `agy-cli` 读不了项目外的文件：无头模式下这种读取要批准，而这会让它的回合结束。
- `openai-compatible` 成员没有工具，读不到项目。它只看得到派工说明，说明里可以有调度者附上的之前几步的回复全文。
- 订阅计费的成员在美元预算里算 0；步数和 token 照常算。

详细的实测记录见 [docs/CLI-NOTES-zh.md](docs/CLI-NOTES-zh.md)。

## 安全、隐私与凭证

**凭证**

- CrewDesk 不读取、不保存、不转发订阅凭证或会话令牌。它只启动你登录过的、未经修改的官方 CLI。判断有没有登录时，它问工具自己（状态命令，或者模型列表能不能取到），从不打开工具的凭证文件；`codex-cli` 只看 `codex login status` 的退出码，不读它的输出。
- 设置文件里从不存 API key，只记存放 key 的环境变量名（`key_env`）。key 在运行时从环境变量读取，只交给对应的工具，或者放进对应 API 的 `Authorization` 请求头；不写进设置、任务日志、事件和错误信息。
- 成员没登录时，网页只显示这个工具自己的登录命令，由你在终端里运行；CrewDesk 不替你运行登录或登出命令，也没有输入 key 的地方。
- 订阅登录的定位是个人在自己的机器上用自己的订阅。请遵守各家的服务条款。团队或商用请用按 API key 计费的成员。

**哪些留在本机，哪些不是**

- CrewDesk 没有自己的服务器，也没有遥测。设置和任务日志（每个任务的全部聊天）留在你本机的数据文件夹里。在项目里，CrewDesk 只往 `.git` 里写：一个项目 id 文件和快照引用 `refs/crewdesk/...`。普通的 `git push` 不推这些引用；`git push --mirror` 会推。
- **你的代码会发给模型厂商。** 每个成员的 CLI 会把派工说明、你的要求和它读到的项目文件发给它自己的厂商，这些工具本来就是这样工作的。`openai-compatible` 成员由 CrewDesk 自己把派工说明发到你设置的 API 地址。列模型时，CrewDesk 用你的 key 问 DeepSeek API（`dsh-cli`）和各个 `openai-compatible` API。
- 每次服务启动后，首页的自动成员检查（第一次显示首页时，设置文件改过以后再一次，有任务在跑时不检查）会运行各工具的版本和状态命令（`claude auth status`、`codex login status`；`agy-cli` 是 `agy models`，会向 Antigravity 取模型列表），并对按 key 计费、设了 key 的成员（`dsh-cli`、`openai-compatible`）用 key 向它的接口请求一次模型列表。"检查成员"和"重新检查"按钮做的是同样的事。
- 各家 CLI 会在各自的文件夹里留会话记录，和你直接用它们时一样。

**各工具的遥测和更新检查**

CrewDesk 关掉每个工具允许在命令行或环境变量里关掉的部分：

- `claude-cli`：设 `DISABLE_TELEMETRY`、`DISABLE_ERROR_REPORTING`、`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`、`CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY`、`CLAUDE_CODE_DISABLE_AUTO_MEMORY`，并且不加载任何 MCP 服务器。
- `agy-cli`：只关掉反馈问卷。Antigravity 的使用遥测是账号设置，CrewDesk 关不了；它的更新检查 CrewDesk 也没有设置。
- `dsh-cli`：关掉它的 OpenTelemetry 两行配置，并设 `DSH_TELEMETRY_MODE=DISABLED`。它的更新检查 CrewDesk 没有设置。
- `codex-cli`：传 `analytics.enabled=false`、`feedback.enabled=false`、三个 OpenTelemetry 导出设为 `"none"`、`check_for_update_on_startup=false`；每次运行和列模型时都带。
- `openai-compatible`：用的是 CrewDesk 自己的 HTTP 请求，没有要关的。

这些设置工具都接受，但是否真的不再发送，没有抓包验证过。内容是否用于训练是各家的账号设置，命令行改不了。

**本机服务**

- 只监听 `127.0.0.1`。
- 每次启动生成一个随机令牌，放在要打开的地址里 `#` 后面，所以不会进任何服务器日志。网页把它移进本标签页的 `sessionStorage`，每次调用 API 时放在请求头里。`crewdesk serve` 自己生成的令牌只在内存里。
- 每个请求的 `Host` 必须是这个服务（`127.0.0.1` 或 `localhost` 加这个端口），防 DNS 重绑定。改动只能用带 JSON 正文、`Origin` 是这个服务的 `POST` 请求。从不发 CORS 头。网页有严格的 Content-Security-Policy（不许内联脚本，不加载任何远程内容）。
- Windows 隐藏启动器把当次令牌存在 `%LOCALAPPDATA%\crewdesk\serve-<端口>.token`，这样下次双击能直接用正在运行的服务。停服时这个文件会被清理；服务被杀或断电留下的文件，下次启动时清掉。`serve.log` 里没有令牌。
- 用 `--app=<网址>` 打开窗口，以及在 Linux 桌面上把地址交给 `xdg-open`，都会让当次令牌出现在那个进程的命令行参数里，本机以同一用户运行的其他程序读得到。

## 文档

- [docs/DESIGN-zh.md](docs/DESIGN-zh.md)：CrewDesk 怎么工作（调度循环、守卫规则、适配器、快照和撤销、项目记录、几种做法）。
- [docs/CLI-NOTES-zh.md](docs/CLI-NOTES-zh.md)：在各家 CLI 上实测到的情况。
- [docs/TROUBLESHOOTING-zh.md](docs/TROUBLESHOOTING-zh.md)：常见问题，包括 VPN 下的 WSL。

## 贡献

欢迎在 [Issues](https://github.com/LhyJason/crewdesk/issues) 提交缺陷报告，在 [Discussions](https://github.com/LhyJason/crewdesk/discussions) 提问交流。目前不接受外部贡献（包括 PR）。

## 许可证

MIT，Copyright (c) 2026 LhyJason。见 [LICENSE](LICENSE)。
