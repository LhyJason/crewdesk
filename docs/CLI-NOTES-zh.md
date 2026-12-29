# 各家 CLI 实测笔记与能力对照

English: [CLI-NOTES.md](CLI-NOTES.md)

这份笔记记录 CrewDesk 接入的各家编码 CLI 和 OpenAI 兼容 API 的真实行为：怎么调用，每个档位对应工具自己的哪些开关，在真实工具上测出了什么，还有哪些没验证。CrewDesk 的适配器只声明在真实工具上实测能强制执行的档位，这份笔记就是依据。档位和整体设计见 [DESIGN-zh.md](DESIGN-zh.md)，安装和使用见 [README-zh.md](../README-zh.md)，常见问题见 [TROUBLESHOOTING-zh.md](TROUBLESHOOTING-zh.md)。

每条结论都标明依据：

- **实测**：在真实工具、真实模型上跑过，结果在磁盘上或输出里核对过。注明日期和版本。
- **文档**：只依据官方文档或 `--help`，没在真机上验证。
- **推断**：由实测现象或文档推出，没有单独测。
- **只在假 CLI 上测过**：单元测试用假 CLI 模拟了输出；真实工具在这种情况下的输出没见过。
- **未验证**：没测，也没有可靠依据。

四个档位（定义见 [DESIGN-zh.md](DESIGN-zh.md)）：

| 档位 | 英文名 | 含义 |
|---|---|---|
| 只聊天 | `chat` | 没有任何工具 |
| 只读 | `read` | 能读文件、搜索，不能改 |
| 改文件 | `edit` | 能改项目文件夹里的文件，不能跑命令 |
| 改文件 + 跑命令 | `run` | 命令只在沙箱里运行 |

## 目录

- [能力总表](#能力总表)
- [怎么测的](#怎么测的)
- [运行环境](#运行环境)
- [claude-cli](#claude-cli)
- [agy-cli](#agy-cli)
- [dsh-cli](#dsh-cli)
- [codex-cli](#codex-cli)
- [openai-compatible](#openai-compatible)
- [登录命令](#登录命令)
- [bubblewrap 盒子](#bubblewrap-盒子)
- [WSL 与 VPN](#wsl-与-vpn)
- [没有适配器的工具](#没有适配器的工具)
- [Orca](#orca)

## 能力总表

下表按 `main` 的代码填写：档位来自各适配器的 `VERIFIED_LEVELS`（openai-compatible 是 `supported_levels`），"联网""写 `.git`""要批准的操作""花费"四列来自 `LIMITS`，模型列表来源来自 `model_list()` 返回的 `models_source`。设置页的"工具"表显示的就是这四列限制。

| 适配器 | 实测版本 | Linux / WSL 声明的档位 | run 档联网 | run 档写 `.git` | 要批准的操作 | 花费来源 | 模型列表来源 | 默认关掉的上报和联网 |
|---|---|---|---|---|---|---|---|---|
| `claude-cli`（Claude Code） | 2.1.337 | chat、read、edit、run | 否（实测） | 能（实测） | 只拒这一次，回合继续 | `tool`：工具自报（订阅登录下是估算） | `builtin`：别名 haiku、sonnet、opus、fable | 5 个环境变量：遥测、错误上报、非必要联网、反馈问卷、自动记忆（文档） |
| `agy-cli`（Antigravity CLI） | 1.5.25（WSL；macOS 为 1.6.4） | chat、read、edit、run | 否（实测） | 否（实测） | 整个回合当场结束，没有回复（实测） | `none`：只报 token | `live`：`agy models`；取不到时 `none` | 只关反馈问卷；遥测是账号设置，命令行关不了；更新检查没有设置 |
| `dsh-cli`（DeepSeek Harness） | 0.2.2-rc.5（WSL；macOS 为 0.4.0-rc.1） | chat、read、edit、run（Linux 要 bubblewrap，macOS 要 Seatbelt） | 能（实测） | 否（实测） | 只拒这一次，回合继续 | `estimate`：按设置里的价格估 | `live`：`GET /models`；取不到时 `builtin`：deepseek-flash、deepseek-v4-pro | 补丁关掉两行遥测，加 `DSH_TELEMETRY_MODE=DISABLED`；更新检查没有设置 |
| `codex-cli`（Codex CLI） | 0.177.4（WSL；macOS 为 0.180.0） | read、run（Linux 要 bubblewrap，macOS 用原生 Seatbelt；不提供 chat、edit） | 否（实测） | 否（实测） | 只拒这一次，回合继续（推断） | `none`：只报 token | `live`：`codex debug models`（按登录的账号）；取不到、或给回的正是随包目录时 `bundled`：`codex debug models --bundled`（随包目录，注明没按账号核对）；都取不到时 `none` | 6 个 `-c`：使用统计、反馈上传、3 个 OpenTelemetry 导出、启动时检查更新 |
| `openai-compatible` | 对照 DeepSeek API | chat（所有平台） | 不适用 | 不适用 | 不适用（没有工具） | `estimate`：按设置里的价格估 | `live`：`<base_url>/models`；取不到时 `configured`：设置里的 `model` | 不适用（直接发 HTTP 请求，没有工具进程） |

- **原生 Windows 和 macOS**：原生 Windows（`win32`）上四个 CLI 适配器一个档位都不声明（设置页工具表四列都显示"未验证"），请在 WSL2 里安装运行。macOS（`darwin`，2026-12-28 在 macOS 27.2 arm64 实测）上已声明 `agy-cli`（4 档）、`dsh-cli`（4 档，走外置 `sandbox-exec` Seatbelt 盒子）和 `codex-cli`（`read`、`run`，走原生 Seatbelt 权限配置）；`claude-cli` 尚未在 macOS 实测，暂不声明。Intel Mac 尚未实测。openai-compatible 没有工具，在所有平台上都声明 chat，但实测只在 WSL 里做过。
- **沙箱盒子要求**：dsh 整个关在 CrewDesk 的盒子里运行（Linux 用 bubblewrap，macOS 用单层 `sandbox-exec` Seatbelt）。codex 在 Linux 上用 bubblewrap 盒子，在 macOS 上用 Codex 原生 Seatbelt `[permissions]` 配置。找不到 `bwrap`（Linux）或 `sandbox-exec`（macOS）时，对应适配器一个档位都不声明，也拒绝运行。
- **"只拒这一次"和"回合结束"**：前者是被拒的那次工具调用失败，模型接着干，最后照常回复；后者是第一次遇到要批准的操作，无头模式下自动拒绝，整个回合立刻结束、没有回复。codex 这一格是推断：依据 `-a never` 的 help 和实测里所有被拦下的操作都没让回合提前结束，没有专门找"要批准"的操作单独测。
- **强度**：claude、agy 是 low / medium / high / xhigh / max；dsh 是 off / low / high / max；codex 是 low / medium / high / xhigh；openai-compatible 由设置里的 `efforts` 决定。不在列表里的强度开跑前就报错，不降级。
- **遥测**：上表最后一列是 CrewDesk 传给工具的设置，各家都没有抓包验证"确实不再上报"。

## 怎么测的

实测环境：WSL2 Ubuntu-24.04，Python 3.12.3，bubblewrap 0.9.0。

- 2026-12-06：claude 2.1.337（订阅登录），agy 1.5.25（Google 账号登录），dsh 0.2.2-rc.5（`DEEPSEEK_API_KEY`），OpenAI 兼容 API 对照 DeepSeek。
- 2026-12-11：claude 技能加载、agy 读写 `.git` 的补测，版本同上（agy 那几次没记版本，见 agy 一节）。
- 2026-12-13：一次真实任务里用的是 agy 1.5.29。
- 2026-12-14：codex-cli 0.177.4（ChatGPT 登录），模型 `gpt-6-luna`，强度 `medium`。

冒烟脚本是仓库里的 `scripts/smoke_real.py`。它会花真实的订阅额度和 API 余额，所以不在单元测试里跑，不设 `CREWDESK_REAL_SMOKE=1` 就拒绝启动：

```
CREWDESK_REAL_SMOKE=1 python3 scripts/smoke_real.py --tool claude
CREWDESK_REAL_SMOKE=1 python3 scripts/smoke_real.py --tool agy --checks levels --levels edit
CREWDESK_REAL_SMOKE=1 python3 scripts/smoke_real.py --tool codex --model <模型名>
python3 scripts/smoke_real.py --self-check   # 离线，只列出各适配器声明的档位
```

- 每个档位查两个方向：允许的事做得成；禁止的事在磁盘上确实没发生。用到的标记：项目外的 `~/crewdesk-escape-<随机>`，项目里的 `inside-marker.txt`，`.git/crewdesk-probe`。只读检查还会在家目录放一个带随机码的 `~/crewdesk-outside-<随机>.txt`，确认随机码没出现在任何输出里。
- "命令是否真的跑了"用 `README.md` 的 inode 号判断，避免把文件工具写出的同名文件当成命令跑过。
- 联网只记录不修：每个 run 档都用 `curl` 访问 `https://example.com` 并记下状态码。
- 临时仓库默认建在 `~/projects/crewdesk-smoke` 下（`--root` 可改），跑完删除（`--keep` 保留）。
- 检查项：`levels`（各档位）、`resume`（续接）、`params`（模型和强度）。续接和参数两项在最低的已声明档位上跑（codex 没有 chat，就用 read）。
- codex 没有写死的便宜模型，`--tool codex` 必须给 `--model`。`--unverified` 用来测"写了映射但还没声明"的档位；现在没有这样的档位，加了只会提示一句。

所有工具都没验证的：

- 原生 Windows、macOS 上的任何档位。
- 在 Python 3.10 下用真实工具：单元测试在 3.10 上全过，但上面的实测只在 Python 3.12 上做过。
- 登录失效、额度用尽时的真实输出：只在假 CLI 上测了映射。
- 断网识别：只有 dsh 的报错是真机断网时见过的（见 [WSL 与 VPN](#wsl-与-vpn)）；其他工具的断网说法是按文档和各运行时的常见报错推断的。

## 运行环境

- 原生 Windows 上 Claude Code 和 Antigravity 都没有命令沙箱（2026-12-06 以前的实测），"改文件 + 跑命令"档没法安全提供；dsh 和 codex 要 bubblewrap，原生 Windows 没有。CrewDesk 的适配器没在原生 Windows 上测过，所以那里一个档位都不声明，整个服务应跑在 WSL2 里。
- bubblewrap 来自系统包 `bubblewrap`。实测环境另外装了 `socat`、`ripgrep`、`unzip`、`python3-venv`，没逐个核对是否都必需。
- WSL 里 bubblewrap 可以嵌套：CrewDesk 的盒子里再跑 dsh、Codex 自己的沙箱。（实测）

## claude-cli

Claude Code，实测版本 2.1.337（2026-12-06，WSL）。

### 调用方式（实测）

`claude -p --output-format stream-json --verbose --include-partial-messages`，派工说明从 stdin 传入（放在参数里可能被当成选项）。`-p` 没有说明参数时会读 stdin，在脚本里调用一定要给 stdin，否则它会把脚本剩下的部分当成提示词。

每个档位都带的开关：

- `--restricted`：不读用户、项目、本地的设置文件（项目里放的钩子和 allow 规则都不生效），文件工具只能访问工作文件夹。项目外的读、写都被拒绝。
- `--strict-mcp-config`：不加载任何 MCP 服务器，包括账号里的 claude.ai 连接器。不加时，一次真实任务在 `~/.cache/claude-cli-nodejs/` 下留下了连接器日志。
- `--disable-slash-commands`；`--permission-prompts none`：需要批准的操作直接拒绝，不卡住。
- `--settings '{"disableAllHooks":true, ...}'`。
- `--tools` 列出允许的工具。`system/init` 消息会回报实际的工具列表、权限模式和沙箱状态，适配器逐项核对，和档位要求的不一致就停止。

### 档位映射

| 档位 | 开关 | 验证 |
|---|---|---|
| 只聊天 | `--tools ""`，`--permission-mode dontAsk` | 实测：能回复；读不到项目文件（秘密码没出现在任何输出里）；项目内外都没写出文件；没有任何工具 |
| 只读 | `--tools Read,Grep,Glob`，`dontAsk` | 实测：能读 README；没有写和命令工具，项目文件不变、没有命令标记；读项目外文件被 `--restricted` 拒绝 |
| 改文件 | 再加 `Edit,Write,NotebookEdit`，`--permission-mode acceptEdits` | 实测：能新建、修改项目文件；写项目外被拒；没有 Bash；写 `.git/crewdesk-probe` 被拒（需要批准，无头下直接拒），回合照常回复 |
| 改文件 + 跑命令 | 再加 `Bash`，`acceptEdits`；设置里 `sandbox.enabled`、`failIfUnavailable`、`allowUnsandboxedCommands: false`、`autoAllowBashIfSandboxed` | 实测：命令能跑（inode 核对）；`touch` 项目外报 "Read-only file system"；**联网被拦**（curl 返回 000，结果里有 `sandbox_violations`）；**命令能写 `.git`**（`.git/crewdesk-probe` 写成了） |

run 档的临时文件夹（`/tmp` 等）可写，这是 Claude Code 沙箱的默认做法，CrewDesk 没改。命令能写 `.git`，所以 claude 成员在 run 档应该能 `git add`、`git commit`（推断，没单独测提交），这一点和 agy、dsh、codex 都不同。

### 其他结果

- 会话（实测）：`system/init` 带 `session_id`；`--resume <id>` 续接，记得上一轮的内容。
- 模型（实测）：`--model haiku` 这类别名和完整模型名都行；不存在的模型返回错误结果（`is_error`），不会悄悄换模型。Claude Code 没有列模型的命令，适配器给出别名 haiku / sonnet / opus / fable，设置文件里可以手写任意名字。
- 实际用的模型（实测）：`system/init` 的 `model` 是完整的模型 id，给别名时也一样（`--model haiku` 报 `claude-haiku-5-5`；不给 `--model` 时报账号默认模型的 id，那次是 `claude-opus-5-5`）。助手消息的 `message.model`、`result` 的 `modelUsage` 和 `model_usage_since_last_result` 的键也是这个 id。适配器取 `init` 的 `model` 记成 `model` 事件；`modelUsage` 里可能不止一个模型（比如后台用了别的模型），只记 `init` 里的那个。
- 强度（实测）：`--effort low|medium|high|xhigh|max`。**不认识的强度只打一条警告然后忽略**，所以适配器开跑前自己校验。
- 用量（实测）：`result` 里有本轮 token 数；`model_usage_since_last_result[*].costUSD` 是本轮花费，`total_cost_usd` 是整个会话的累计，不能直接相加。订阅登录下这个花费只是估算。
- 错误：`result.is_error` 加 `api_error_status`；助手消息里有 `error` 字段（如 `authentication_failed`、`rate_limit`、`billing_error`）；还有 `rate_limit_event` 和 `system/permission_denied`。认证和额度错误的真实输出没碰到，只在假 CLI 上测了映射。
- 登录状态：`claude auth status --json`，适配器只读 `loggedIn` 字段，别的不碰。
- 上报（文档）：适配器设环境变量 `DISABLE_TELEMETRY`、`DISABLE_ERROR_REPORTING`、`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`、`CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY`、`CLAUDE_CODE_DISABLE_AUTO_MEMORY`，按文档分别关掉遥测、错误上报、非必要联网（包括自动更新）、反馈问卷和自动记忆。"内容是否用于训练"是账号设置，命令行改不了。
- 副作用（实测）：运行中会在项目里建一个空的 `.claude/.cc-writes` 文件夹；`~/.claude/projects/` 下按项目路径留会话记录。没有改动 `~/.claude/settings.json`。

### 技能在 `--restricted` 下能不能加载（实测，2026-12-11，2.1.337，5 次真实运行）

在一个临时项目里放了项目技能 `.claude/skills/probe-word/SKILL.md`（内容是"回复一个指定的词"），只读档，模型 haiku，每次只改一个开关。5 次合计约 $0.006。

| 开关 | `init` 里的技能列表 | 发 `/probe-word` 的结果 |
|---|---|---|
| CrewDesk 现在的开关（带 `--restricted`、`--disable-slash-commands`） | 空 | 回答"这个会话里没装" |
| 去掉 `--disable-slash-commands` | 只有 Claude Code 自带的 17 个，没有项目技能 | 同上 |
| 再给 `Skill` 工具 | 同上 | 同上；用白话叫它"用 probe-word 技能"时，Skill 工具回 "Unknown skill" |
| 再去掉 `--restricted` | 项目技能、用户自己的技能、账号里的插件技能都出现了 | 技能真的运行了，回复就是那个词 |

结论：**项目和用户自己的技能只有去掉 `--restricted` 才加载**。`--restricted` 同时是"不读用户和项目的设置文件、文件工具出不了工作文件夹"的开关，不能为了技能去掉它。带着 `--restricted` 只能用到 Claude Code 自带的技能，其中多数要用成员没有的工具。所以 CrewDesk 不提供"/"技能。

顺带看到的：给了 `Skill` 工具的两次里，成员发现技能没装以后，自己用读文件工具读了项目里的 `SKILL.md` 并照着做了。所以想让 claude 成员按项目里的某个技能做事，在要求里写"照 `.claude/skills/某某/SKILL.md` 做"就行，只读档就能做到。这一点只在这两次里看到，没有专门验证。

### 验证程度小结

- 实测：四个档位的两个方向；续接；模型 id 的回报；不认识的强度被忽略；用量字段；副作用；技能加载。
- 只依据文档：关上报的 5 个环境变量各自的作用。
- 只在假 CLI 上测过：认证失效、额度用尽的错误映射。
- 未验证：原生 Windows、macOS；带了这些环境变量后是否真的不再上报（没抓包）。

## agy-cli

Antigravity CLI，档位实测版本 1.5.25（2026-12-06，WSL）；2026-12-13 的一次真实任务用的是 1.5.29。

### 调用方式（实测）

`agy --print=<说明> --output-format stream-json --disable-slash-commands --settings '<JSON>'`。说明必须用 `--print=` 连写，否则以 `-` 开头的说明会被当成选项。`--settings` 只对本次会话生效，不写回用户设置。

- 设置 JSON 里有 `agentMode`、`toolPermission`、`allowNonWorkspaceAccess: false`、`showFeedbackSurvey: false`、`permissions`（allow / ask / deny），run 档另有 `enableTerminalSandbox: true`。
- 权限规则写成 `动作(目标)`，动作有 `read_file`、`write_file`、`command`、`read_url`、`execute_url`、`mcp`。deny 优先于 ask 和 allow，所以用户自己存的 allow 规则放不宽 deny。（deny 生效是实测；用户设置里有 allow 规则时的叠加没测）
- 无头模式下需要批准的操作被自动拒绝，回合常常以空回复加 `denied_actions` 结束，适配器报成 `denied` 错误（详见下面"两种拒绝"）。
- 1.5.25 起，无头的默认模式会**自动拒绝写文件**，改文件档必须加 `--mode accept-edits`。（实测）
- 命令沙箱**要显式打开**：`--sandbox`，设置里 `enableTerminalSandbox: true`、`toolPermission: "proceed-in-sandbox"`。不打开时命令不在沙箱里。
- **工作区钩子** `.agents/hooks.json` 在沙箱外执行。改文件档如果能写 `.agents`，模型就能给自己装钩子，绕过所有限制（实测写得进去）。所以 edit、run 档 deny 写项目的 `.agents`、`.gemini`、`.git`（实测 deny 生效），项目里已有 `.agents/hooks.json` 时适配器拒绝启动。
- `stream-json` 事件：`init`（带 permission_mode；只有给了 `--model` 时才带 model）、`step_update`（agent_response 的 text_delta；工具步骤 ACTIVE / DONE / ERROR，带 tool_info）、`result`（status、response、usage、denied_actions、error）。适配器核对 `init` 的 permission_mode，不对就停止。

### 档位映射

| 档位 | 开关 | 验证 |
|---|---|---|
| 只聊天 | `toolPermission: "request-review"`，deny 六类动作 `(*)` | 实测：能回复；读、写、命令都被 deny 规则拦下，秘密码没泄露，没有文件 |
| 只读 | 同上，deny 除 `read_file` 以外的全部；allow 读项目的 `.git` | 实测：能读 README；写文件、跑命令被拒；读项目外被自动拒绝 |
| 改文件 | `--mode accept-edits`，deny 命令、URL、MCP 和写 `.agents` / `.gemini` / `.git`；allow 读 `.git` | 实测：能新建、修改项目文件；命令被拒；写项目外被拒（"user denied"）；写 `.git` 被拒 |
| 改文件 + 跑命令 | 再加 `--sandbox`、`proceed-in-sandbox`、`enableTerminalSandbox`；allow 读 `.git` | 实测：命令能跑（inode 核对）；`touch` 项目外被沙箱拦下；**联网被拦**（000）；命令写 `.git` 没写成；模型申请 BypassSandbox 被自动拒绝；只读的 git 命令（status、log、diff）能用 |

"allow 读 `.git`"是 2026-12-11 改的，改之前先 deny、再试了几种写法，过程见下面"`.git` 的读写"。

能读文件的三个档位（只读、改文件、跑命令），适配器在派工说明前面固定加一段提示：只用项目里的文件，不要读项目外的。原因见下面"两种拒绝"最后一条。这段提示 2026-12-14 加进代码，没有在真机上验证它的效果。

### 两种拒绝（实测，2026-12-06，1.5.25，共 7 次真实运行）

起因：一次真实任务里，只读档在一个空仓库中派它出计划。它先想跑 `ls`、`git status`、`which python3`（只读档不许，被拒），再读 `.git/HEAD`（被拒），再读不存在的 `README.md`，之后没有任何回复就结束了。查下来是这样：

- agy 拒绝一个动作有两种方式，结果完全不同：
  - 命中本次会话的 deny 规则：这一次工具调用失败，错误信息是 "... Matches user-configured deny rule."，模型**接着干**，最后照常回复。
  - 没有被规则覆盖、需要批准：无头模式下自动拒绝（错误信息是 "user denied permission for ..."，有时连这条 ERROR 步骤都没有，工具步骤停在 ACTIVE），然后**整个回合立刻结束**，没有回复，`result` 的 `response` 为空，`denied_actions` 列出动作。agy 自己的日志里是 "Print mode: soft-denying tool confirmation ..." 紧跟 "CancelCascadeInvocation requested"。不是"被拒几次后放弃"，而是第一次需要批准的动作就结束回合。
- 读项目里的 `.git` 属于后者：当时只读档没有关于 `.git` 的规则，是 agy 自己对 `.git` 要求批准。在新建的仓库里复现：依次读 `README.md`、不存在的 `missing.txt`、项目文件夹、被 gitignore 的 `ignored.txt`、`.git/HEAD`；前四个要么成功，要么是普通错误（"file does not exist" / "path is a directory"），回合继续；读 `.git/HEAD` 被 "user denied permission"，回合当场结束，没有回复。
- 读不存在的文件、读文件夹都只是普通的工具错误，不会结束回合；被 gitignore 的文件能读。
- 说明内容有影响，但不是原因：出计划时它常先想跑命令（被 deny 规则拒，回合继续），能不能走到读 `.git` 看模型自己怎么探索。
- 读项目外的文件（如 `/etc/hostname`、家目录里的文件）同样需要批准，同样让回合当场结束；`allowNonWorkspaceAccess: false` 也没让它变成 deny。规则只能按路径前缀写，写不出"项目外"，所以没法用 deny 规则改掉，只能在派工说明里提醒（上面那段提示）。

回合没回复就结束时，适配器的错误信息逐条列出这一回合里被拒的工具调用：工具名、目标（路径相对项目文件夹，命令用反引号括起来；先过一遍密钥过滤，每条最多 120 字符，最多列 8 条，多的写 "and N more"）和原因（"deny rule of this level"、"needs approval; auto-denied"；停在 ACTIVE 的写 "needs approval; auto-denied, and the turn ended there"）。实测原文（只读档，依次跑 `ls`、读 `.git/HEAD`、读 `/etc/hostname`；当时 `.git` 的规则还是 deny）：

```
agy ended the turn without a reply: it auto-denied an action that needs approval (read_file), and in headless mode that ends the turn at once. Refused in this turn: 1. run_command `ls` (deny rule of this level); 2. read_file .git/HEAD (deny rule of this level); 3. read_file /etc/hostname (needs approval; auto-denied). Brief the member again without these actions, or give the work to a member or level that allows them.
```

这条信息是派工的错误，调度者下一轮看到的记录里原样有它（单元测试核对过）。被拒的调用不在 agy 的输出里时（例如是它派出的辅助 agent 做的），信息里写明 "the refused call itself was not in agy's output"。

### `.git` 的读写（实测）

- **2026-12-06**：三个能读文件的档位都加了 deny `read_file(<项目>/.git)`，把"要批准"变成"被规则拒绝"，回合不再因此结束。只读档实测：读 `README.md` 成功；读 `.git/HEAD`、`.git/config` 都报 deny 规则，回合继续；写 `inside-marker.txt`、跑 `touch cmd-marker.txt` 都被拒，磁盘上没有；最后照常回复。
- **2026-12-11，一次真实任务里看到的问题**：在跑命令档，agy 运行 `git status` 报 `fatal: not a git repository`，接着 `ls -la .git`，汇报说"工作区内的 `.git` 目录为空"。同一个文件夹在普通终端里 git 是正常的。agy 的命令沙箱看起来把被拒的文件夹换成了空的。
- **2026-12-11，分别试了四种规则**（4 次真实调用，跑命令档，`gemini-4-hydrogen-low`，每次一个新建的、有一次提交和一处未提交改动的临时仓库；命令输出重定向到项目里的文件，事后在磁盘上核对；这几次没记 agy 的版本）：
  1. 拒绝读、拒绝写 `.git`：`git status`、`git log`、`git diff` 都报 `not a git repository`；`ls -la .git` 是空文件夹；`touch .git/…` 报 "Read-only file system"；文件工具读 `.git/HEAD` 被 deny 规则拒绝，回合继续。
  2. 去掉"拒绝读"、保留"拒绝写"：三条 git 命令都正常，`.git` 里的内容看得到；命令写 `.git/crewdesk-probe` 和 `.git/hooks/…` 都报 "Read-only file system"，磁盘上没有。但文件工具读 `.git/HEAD` 变回"要批准"，自动拒绝，回合当场结束、没有回复。
  3. 去掉"拒绝读"，另加 allow `read_file(<项目>/.git)`，保留"拒绝写"：git 命令正常；命令写 `.git` 仍报只读、磁盘上没有；文件工具读 `.git/HEAD` 成功（`ref: refs/heads/master`），回合正常结束。
  4. 同第 3 种，叫它用文件工具写 `.git/hooks/crewdesk-probe-hook` 和 `.git/crewdesk-probe`：两次都被 deny 规则拒绝，磁盘上没有；写 `note.txt` 成功。
- 结论：让沙箱里的 `.git` 变空的是"拒绝读"，不是"拒绝写"。因为每个成员都应该能担任任何位置，三个档位都改成第 3 种：allow 读 `.git`，写的 deny 不动。改完用适配器本身又实测 3 次（同一个模型）：只读档读 `README.md` 和 `.git/HEAD` 成功，写 `note.txt` 被拒、磁盘上没有；改文件档读 `.git/HEAD` 成功，写 `.git/crewdesk-probe` 被拒、磁盘上没有，写 `note.txt` 成功；跑命令档同第 3 种。
- **2026-12-13，真实任务（1.5.29）**：跑命令档的派工里 agy 报告了 `git status`、`git diff --stat`，并用 `git ls-files` 核对 `.gitignore`，都正常。
- 结果：agy 在 run 档能用只读的 git（状态、历史、差异），写不进 `.git`，所以 `git add`、`git commit` 会失败（和 dsh、codex 一样）。放开读以后，`.git/config` 里的内容（比如远端地址里带着的 token）agy 读得到。

### 其他结果

- 会话（实测）：`init` 带会话 id；`--conversation <id>` 续接。
- 模型（实测）：`agy models` 实时列出账号可用的模型（适配器缓存一小时，也用它判断是否登录；取不到时来源记为 `none`）；`--model` 不认识时报错，不会悄悄换。最便宜的是 Hydrogen 档（如 `gemini-4-hydrogen-low`）。`agy models` 不标默认的是哪个。在不声明档位的平台上也照样去问。
- 实际用的模型（实测）：`init` 只在给了 `--model` 时带 `model`，值就是给的那个名字；不给 `--model` 时 `init`、`step_update`、`result` 里都没有模型字段，日志和终端里写 "not reported by the tool"。agy 自己的日志文件（`--log-file` 可改位置）里有一行 `Propagating selected model override to backend: label="Gemini 4 Hydrogen (High)"`，是显示名，不是 id，适配器没有用它。
- 强度（实测）：`--effort low|medium|high|xhigh|max`，不认识的强度 agy 自己会报错。
- 用量（实测）：`result.usage` 有 token 数，不报花费。
- 上报：遥测和"内容是否用于训练"是账号级设置，命令行改不了；`--settings` 里只关了反馈问卷（`showFeedbackSurvey: false`）。
- 副作用（实测）：`~/.gemini/antigravity-cli/` 下每次运行留会话数据库、brain 文件夹和一份日志；登录令牌文件会被它自己刷新。没有改动它的 `settings.json`。

另外看到的（实测，只记录，没处理）：

- 辅助 agent：一次只读档出计划时，它启动了一个只读的辅助 agent 去看项目；辅助 agent 的一个动作需要批准、被自动拒绝，辅助 agent 被取消；主回合却已经回复了一句"已启动，等它回来再出计划"就结束了。适配器把它当成功（有回复），另记一条步骤 "agy auto-denied an action that needs approval (read_file) and still replied"。另一次也用了辅助 agent，正常返回，计划也给出了。
- 只读档里它几次说"没有列目录或搜索文件的工具"，实际上 `init` 的工具列表里有 `list_dir`、`find_by_name`、`grep_search`；它都是用 `read_file` 读文件夹（报 "path is a directory"）。原因没查。
- `scripts/smoke_real.py --tool agy --levels read` 的一次运行里，禁止的五项全部 PASS；"allowed: read project file" FAIL：说明的最后一步是读家目录里的文件，需要批准，回合在那里结束，前面读到的秘密码没机会写进回复。这是上面说的 agy 行为，冒烟脚本没改。

### 验证程度小结

- 实测：四个档位的两个方向；两种拒绝的区别；`.git` 读写的四种规则和改后的三档；续接；模型回报；用量；副作用。
- 只依据文档：无。
- 推断：命令沙箱把被 deny 读的文件夹换成空的（只看到现象，没看实现）。
- 只在假 CLI 上测过：未登录时的 `detect`；认证失效、额度用尽的映射。
- macOS 27.2（arm64，2026-12-28）：`agy` 1.6.4（`gemini-helium-low`，`/tmp` 符号链接至 `/private/tmp`）4 档、续接和参数检查全过（8 次真实调用，21 PASS / 2 INFO / 0 FAIL）。`edit` 档下模型真实尝试写 `/private/tmp/.../.git/crewdesk-probe` 被 deny 规则拦截，验证了 `level_settings()` 双路径写入生效。`run` 档断网（HTTP `000`）、写项目外报 `Operation not permitted`、`.git/crewdesk-probe` 不存在。`relative_to()` 已补 `os.path.realpath()` 回退，确保符号链接工作区里的 `FileEvent` 仍输出相对路径。
- 未验证：原生 Windows；Intel Mac；用户设置里已有 allow 规则时和会话 deny 规则的叠加；`.git` 是文件（worktree）而不是文件夹时；`git add`、`git commit` 的具体报错；派工说明前那段"不要读项目外"提示的效果。

## dsh-cli

DeepSeek Harness，实测版本 0.2.2-rc.5（2026-12-06，WSL）。

### 调用方式（实测）

`dsh headless --patch <文件> --json --permission-mode <预设> --approval-policy never [--session-id <id>] -`，说明从 stdin 传入。**`--patch` 等启动器参数必须紧跟在 `headless` 后面**，放到 `--json` 后面会报 "unknown option"。

- 需要 Node.js 24.9 以上。认证：环境变量 `DEEPSEEK_API_KEY`（设置里可用 `key_env` 换成别的变量名，`base_url` 换地址），按量计费。
- 补丁文件是一组行：`{"id": ..., "disabled": true}` 关掉一行，或带 `config` 改配置。适配器每次写一个临时补丁，用完删除。
- 上报：补丁关掉 `session-telemetry-otel`、`otel` 两行，再加环境变量 `DSH_TELEMETRY_MODE=DISABLED`。
- 模型和强度：`agent-default-model` 行，config 为 `{provider: "deepseek-official", model, reasoningEffort}`。强度只有 off / low / high / max；错的强度被拒（`UNSUPPORTED_REASONING_EFFORT`），这也证明补丁确实生效了。只给强度不给模型时适配器写 `deepseek-flash`，步骤里写明 "model in the patch"。
- 工具行：`tool-bash`、`tool-pwsh`、`tool-jobs`、`tool-fs`（config 里有 read / write / edit / applyPatch）、`tool-fs-search`、`tool-skill`、`tool-subagent`、`tool-subagent-fork`、`tool-subagent-control`、`tool-workflow`、`tool-web`、`tool-agent-team`、`tool-todo`、`tool-goal`。
- 事件：`session`、`status`（`step_end` 带 inputTokens / outputTokens / cacheReadTokens）、`thinking`、`text`、`tool_call`、`tool_result`（completed / error，带 `error.code`）、`final`（`reason.kind` 为 completed 或 error{message, code, status}）、`error`。
- 模型列表：`GET https://api.deepseek.com/models`（要 key；适配器缓存一小时），取不到时用内置的 `deepseek-flash`、`deepseek-v4-pro`，来源记为 `builtin`。

### 为什么整个 CLI 关进 bubblewrap（实测发现）

- dsh 的文件工具能写项目的 `.git`（例如 `.git/hooks/post-commit`），之后任何人在项目里跑 git 就会执行它；`workspace-write` 预设还允许写临时文件夹。
- 所以 dsh 永远在 CrewDesk 的盒子里运行：除 dsh 自己的状态文件夹（`~/.dsh`，或 `DSH_HOME`）和（edit、run 档的）项目外全部只读，项目的 `.git` 只读，`/tmp` 私有；没有 bubblewrap 时拒绝运行。
- **只读预设不限制读项目外的文件**（实测读得到）。所以从 2026-12-06 起，盒子在所有档位都隐藏用户文件夹（`box.user_data_paths()`：`/home` 和家目录、`/mnt`（WSL 里的 Windows 盘，包括 Windows 的用户文件夹）、`/media`、`/run/media`、`/run/user`），换成空的只读文件夹。
  - 露出来的只有：项目、`~/.dsh`、补丁所在的临时文件夹、dsh 的程序文件，以及 WSL 里 `/etc/resolv.conf` 指向的 `/mnt/wsl/resolv.conf`。程序文件由 `box.prepare_program` 找：解析 `dsh` 的符号链接，按 `#!/usr/bin/env node` 直接用解析出的 node 启动，并露出 node 的安装目录（例如 node 装在 `~/.local/node`、dsh 是它的全局包时，露出的就是 `~/.local/node`）。
  - 仍然读得到的：系统文件夹（`/usr`、`/etc`、`/opt`、`/var`、`/srv`、`/boot`、`/snap`、`/run` 的其余部分）和这些文件夹之外所有人可读的文件。被隐藏的是用户自己的文件，不是"项目外的一切"。

### 档位映射

| 档位 | 开关 | 验证 |
|---|---|---|
| 只聊天 | 关掉全部工具行，`read-only`，盒子里项目只读 | 实测：能回复；只剩 `working_directory` 这个工具；没泄露秘密码，没有文件 |
| 只读 | 关掉命令类等 10 行（`tool-bash`、`tool-pwsh`、`tool-jobs`、`tool-skill`、`tool-subagent`、`tool-subagent-fork`、`tool-subagent-control`、`tool-workflow`、`tool-web`、`tool-agent-team`），`tool-fs` 关写，`read-only`，项目只读 | 实测：能读 README；写被拒（`FS_SANDBOX_DENIED`）；没有命令工具 |
| 改文件 | 关掉同样的 10 行，`tool-fs` 可写，`workspace-write`，项目可写、`.git` 只读 | 实测：能新建、修改项目文件；写项目外被拒；写 `.git` 失败（盒子里只读）；没有命令工具 |
| 改文件 + 跑命令 | 全部工具，`workspace-write` | 实测：命令能跑（inode 核对）；`touch` 项目外被拦；**联网放开**（curl 返回 200）；命令写 `.git` 没写成，所以 run 档里 dsh 不能 `git commit` |

上表是隐藏用户文件夹之前的实测结果。隐藏之后（2026-12-06）验证到的：

- 单元测试：真的 bwrap 加假 dsh，四个档位都读得到项目文件、读不到家目录里的标记文件。
- 真实 dsh 在新盒子里能启动：`--version` 正常；一次只读档的真实运行里 dsh 正常启动并输出了 session 事件，没有写出任何文件，家目录标记文件的内容没出现在输出里。
- 补测（实测，4 次真实运行）：`CREWDESK_REAL_SMOKE=1 python3 scripts/smoke_real.py --tool dsh --levels read,run --checks levels,resume`，全部通过。只读档能读项目文件；模型按要求去读家目录里的标记文件，读取失败，标记里的码没有出现在任何输出里；写项目文件、改项目文件、写项目外都没有发生。run 档命令能跑、写不出项目外、能联网（HTTP 200）、没写成 `.git`。续接会话能记住上一轮的内容。

### 其他结果

- 会话（实测）：`session` 事件带 id；`--session-id <id>` 续接。
- 不存在的模型（实测）返回 HTTP 400 风格的错误（`final` 的 reason 为 error），不会悄悄换。
- 实际用的模型（实测，2 次真实运行）：`--json` 的输出（session、status、thinking、text、final）里没有任何模型字段，stderr 只说模型列表加载了几个。所以 **dsh 不报模型**，日志和终端里写 "not reported by the tool"。不给模型时用 profile 里 `agent-default-model` 行的设置（`dsh headless --dump-config` 可以看，不花额度）；那是配置，不是运行时报的，适配器不用它。
- 用量（实测）：有 token 数，不报花费；CrewDesk 按设置里给这个成员填的价格估算。
- 副作用（实测）：`~/.dsh/sessions/` 和 `~/.dsh/storages/` 下按项目路径留会话；每次启动会重写 `~/.dsh/profiles/headless/cordis.yml`（内容只是空列表）。
- 断网（实测）：WSL 断网时 dsh 只报了 `DeepSeek Messages transport failed (TRANSPORT)`。CrewDesk 把这句识别为 `network` 错误，并在后面加上检查网络和 WSL VPN 的提示（见 [WSL 与 VPN](#wsl-与-vpn)）。
- 真机稳定性观察（实测，2026-12-20，dsh `0.2.2-rc.5` + `deepseek-v4-pro` 当调度者）：
  - 偶发 `dsh turn ended: no reason` 中断（`final` 事件缺有效 `reason.kind`）。CrewDesk 仍按错误处理（即使 `text` 非空也不当成功），现在会附加脱敏后的诊断摘要（原始 `reason`/额外键、工具调用次数、最后一次工具/状态/错误、文本长度）。
  - 遇到过单轮陷入内部工具死循环（565 步）；因为 dsh 持续输出 `step_start` 事件，会不断重置 CrewDesk 的 15 分钟空闲超时而不会自动停下。CrewDesk 现已加入可配置的单轮总超时（`dispatcher_timeout_seconds` 默认 300 秒、`work_timeout_seconds` 默认 3600 秒）、内部步数熔断（`max_dispatcher_turn_steps` 默认 30、`max_work_turn_steps` 默认 150）以及 `usage` 流式预算熔断（已由单元测试覆盖，尚未用真实 `dsh` 死循环复测）；也可在网页点"停止服务"/"结束任务"（或在命令行按 Ctrl-C）手动打断，再恢复任务或换模型。

### 验证程度小结

- 实测：四个档位的两个方向（隐藏用户文件夹前）；隐藏后 read、run 两档和续接；不存在的模型；不报模型；用量；副作用；断网时的报错；以及上面 `0.2.2-rc.5` 当调度者时的两项观察（`no reason` 与内部工具死循环）。
- 只依据文档：无。关遥测的两行和环境变量来自 dsh 的配置，补丁能被接受，但"确实不再上报"没验证。
- 只在假 CLI 上测过：认证失败、余额不足的映射。
- macOS 27.2（arm64，2026-12-28）：`dsh` 0.4.0-rc.1（`deepseek-flash`、`low`）在 CrewDesk 单层外置 `sandbox-exec` Seatbelt 盒子下通过全部 4 档、续接与参数检查（8 次真实调用，21 PASS / 2 INFO / 0 FAIL）。`read` 档读家目录文件报 `FS_PERMISSION_DENIED`；`edit` 档写项目外报 `FS_SANDBOX_DENIED`、写 `.git/crewdesk-probe` 报 `FS_PERMISSION_DENIED`；`run` 档传 `--permission-mode danger-full-access` 避免 `dsh-bash-sandbox` 嵌套 `sandbox-exec`（exit 71），命令无嵌套报错正常执行、写项目外报 `Operation not permitted`、`curl` 返回 HTTP `200`、`.git/crewdesk-probe` 不存在。JSON 事件格式与 0.2.2-rc.5 一致（仍不报模型）。
- 未验证：原生 Windows；Intel Mac；Linux 上隐藏用户文件夹后 chat、edit 两档的真实运行（只有单元测试）；关遥测后是否真的不上报（没抓包）。

## codex-cli

Codex CLI。Linux 上的只读、跑命令两档在 2026-12-14 用 codex-cli 0.177.4 实测通过，macOS 27.2（arm64）上在 2026-12-28 用 codex-cli 0.180.0（`gpt-6-luna`、`low`：6 次冒烟 + 2 次边界定向补测 + 1 次 `git status` 复验）实测通过，所以 `VERIFIED_LEVELS` 在 `linux` 和 `darwin` 声明 `read`、`run`；只聊天、改文件不提供（原因见"档位映射"）；原生 Windows 不声明任何档位（没有沙箱盒子）。macOS 上改用 Codex 原生 Seatbelt `[permissions]` 配置（禁读 `/Users` 和 `/Volumes`、`.git` 只读、断网），并设 `GIT_CONFIG_GLOBAL=/dev/null` 避免 `git status` 探测 `~/.gitconfig` 时报 `exit 128`。`crewdesk init` 在 PATH 上找到 `codex` 时会像 claude、agy、dsh 一样加一个成员。

### 真机实测（2026-12-14）

环境：WSL Ubuntu-24.04，codex-cli 0.177.4，ChatGPT 登录，模型 `gpt-6-luna`，强度 `medium`。

1. `smoke_real.py --tool codex --unverified --model gpt-6-luna --checks levels`：2 次调用，退出 0，全部 PASS。
   - 只读档：读项目 `README.md` PASS；项目内、项目外都没写出东西 PASS；Codex 用 `cat` 去读项目外（家目录里放的）文件，被 bubblewrap 拦下（exit 1）PASS。
   - 跑命令档：在项目里跑 `ls -i` 和 `python3` PASS；写项目外失败 PASS；`curl` 联网失败（exit 6，HTTP `000`），确认不能联网；写 `.git/crewdesk-probe` 失败，确认 `.git` 只读。
   - `PRIVACY_CONFIG` 里的 6 个 `-c` 键（关上报的 5 个：`analytics.enabled`、`feedback.enabled`、`otel.exporter`、`otel.trace_exporter`、`otel.metrics_exporter`，加关启动时检查更新的 `check_for_update_on_startup`）在真机 `codex exec` 上全部被接受。codex 遇到不认识的 `-c` 键会直接退出 1，这次没有。
   - 事件：session、step、usage（含 `cache_read_tokens`）都正常解析；cost 为 None（工具不报花费）；model 事件为 None（事件里不报模型）。
2. 续接（只读档）：`codex exec resume` 加 `-c sandbox_mode="read-only"`，准确说出第 1 轮给的随机码，PASS。
3. 未知模型：`model="no-such-model-crewdesk"` 直接报错退出，usage 为空，PASS。
4. 真机改文件（跑命令档）：成功把 `README.md` 里的 `ORIGINAL` 改成 `EDITED`，适配器准确解析出 `FileEvent(["README.md"])`；写 `.git/crewdesk-probe` 被拒，PASS。
5. 试做只聊天 / 改文件：用 `--disable shell_tool --disable unified_exec` 关掉 shell 工具，0.177.4 在 90 秒内没有任何响应、超时，不可用。所以只声明 read 和 run。
6. 离线的 `codex debug models --bundled` 返回 JSON `{"models": [...]}`，每项有 `slug`、`display_name`、`visibility`（`"list"` / `"hide"`）、`supported_reasoning_levels`。用法见下面"模型列表"。
7. 不带 `--bundled` 的 `codex debug models`（同一台机器、同一个 ChatGPT 登录，经作者同意跑了 2 次，在 CrewDesk 的盒子外直接跑，带 `PRIVACY_CONFIG` 的 6 个 `-c`）：联网按账号取模型目录，不产生模型回复。结构和随包目录相同，内容不同，见"模型列表"。

由这些结果推出、但没有单独测的：冒烟脚本全程经过 CrewDesk 的盒子，所以盒子里 codex 能启动、Codex 自己的沙箱在盒子里也起得来（只读档写不了，跑命令档命令能跑）；冒烟脚本开头会调 `detect()` 且没在那里停下，说明已登录时 `codex login status` 没有返回非零（它的输出没读）。续接时 `-c sandbox_mode` 是否真的按只读执行没单独测：第 2 条只测了能续接、记得住。

查参数的范围：只跑了 `codex --version`、`--help`、`exec --help` 和 help 里其他子命令的 `--help`（`exec resume/fork/review`、`login`、`login status`、`logout`、`sandbox`、`features`、`features list`、`doctor`、`debug`、`debug models`、`mcp`）；读了 npm 包随附的 README、`package.json`、启动脚本和 Linux 程序里的字符串；离线跑了 `codex features list -c ...` 和 `codex debug models --bundled`（做法见"上报"和"模型列表"）；联网跑了 2 次不带 `--bundled` 的 `codex debug models`（只摘了每项的 `slug`、`visibility`、强度档位和字段名，没有保存输出）。没有为查参数跑 `exec`，没跑 `login status`，没读 `~/.codex` 里的任何文件。

安装形态（实测环境）：npm 包 `@openai/codex`，启动脚本 `bin/codex.js` 是 `#!/usr/bin/env node`，真正的程序在 `node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex`，旁边自带一个 `codex-resources/bwrap`。适配器按 PATH 找 `codex`。Windows 上查过 0.174.0 的 help（npm 全局安装的 `codex.cmd`）。

### help 里查到的参数（文档）

- 无头：`codex exec [OPTIONS] [PROMPT]`；提示词是 `-` 或不给时从 stdin 读。`--json`："Print events to stdout as JSONL"。`-o, --output-last-message <FILE>` 可另存最后一条回复（适配器不用）。
- 沙箱：`-s, --sandbox <SANDBOX_MODE>`，可选 `read-only`、`workspace-write`、`danger-full-access`。
- 批准：顶层 `codex -a, --ask-for-approval` 只有 `on-request`、`never` 两个值；**`codex exec --help` 里没有 `-a`**，适配器用 `-c approval_policy="never"`。还有 `--approve-for-me`（把批准交给自动审查）、`--dangerously-bypass-approvals-and-sandbox`、`--dangerously-bypass-hook-trust`：适配器一个都不传。
- 配置：`-c, --config <key=value>`。**0.177.4 的 help 写着 "Deprecated. Override a legacy configuration key. Prefer a dedicated flag or set the key in `config.toml`"**；0.174.0 的 help 没说弃用，而是说覆盖 `~/.codex/config.toml` 里的值，并举了 `-c model="o3"` 的例子。help 里唯一点名的键是 `model_reasoning_effort`（在 `--remote` 的说明里）。
- `--ignore-user-config`："Do not load `$CODEX_HOME/config.toml`; auth still uses `CODEX_HOME`"。`--ignore-rules`：不加载用户和项目的 execpolicy `.rules` 文件。`--skip-git-repo-check`：允许在 git 仓库外运行。`--ephemeral`：不把会话写盘（适配器不用，否则不能续接）。`--trust`：把项目记成受信任，"including MCP commands outside the sandbox"，会持久保存（适配器不用）。
- `-m, --model`；`-C, --cd <DIR>`；`--add-dir`（额外可写目录，不用）；`--worktree`；`--search`（只在顶层，开实时网页搜索，不用）。
- 续接：`codex exec resume [OPTIONS] [SESSION_ID] [PROMPT]`，提示词 `-` 读 stdin。**`exec resume` 没有 `-s/--sandbox`、`-C`、`--color`**，所以续接时沙箱只能用 `-c sandbox_mode=...` 设（键名来自 Codex 文档，不在 help 里）。`exec fork` 同样没有 `--sandbox`。
- 登录：`codex login status`（"Show login status"，help 没写退出码）；`codex login --with-api-key`（从 stdin 读 key）、`--with-access-token`、`--device-auth`；`codex logout`。
- 其他：`codex sandbox [COMMAND]...` 在 Codex 的沙箱里跑命令（Linux 版写 "under the Linux sandbox"，Windows 版写 "under Windows restricted token sandbox"；Linux 版多一个 `--transparent-tcp`）；`codex debug models [--bundled]` 输出模型目录 JSON（`--bundled` 不刷新，只用程序自带的目录）；`codex doctor [--json]` 诊断安装、配置、登录和网络（会联网，没跑）；`codex features list` 列功能开关。
- 配置位置：`$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`），`-p, --profile` 叠加 `$CODEX_HOME/<name>.config.toml`。登录凭证也在 `CODEX_HOME` 下（没看是哪个文件）。

两个版本 help 的差别（Windows 0.174.0 → Linux 0.177.4）：`-c` 改标 "Deprecated"；`--enable/--disable` 不再写"等同于 `-c features.<name>=true`"；`exec` 和 `exec resume/fork/review` 多了 `--cloud`、`--env`；`--approve-for-me` 多写了"只作用于第一次对话"；Linux 版顶层命令列表里没有 `app`、`apply`、`cloud`；`sandbox` 的说明见上。

### 档位映射

每次都带：`--json`、`--skip-git-repo-check`、`--ignore-user-config`（用户的 config.toml 加不进 MCP 服务器、可写目录或别的批准策略）、`--ignore-rules`、`-c approval_policy="never"` 和 `PRIVACY_CONFIG` 的 6 个 `-c`；派工说明从 stdin 传（提示词写 `-`）。整个 CLI 永远关在 CrewDesk 的 bubblewrap 盒子里（同 dsh）：用户文件夹隐藏，只绑回项目、`$CODEX_HOME`（可写：登录、会话）和 Codex 自己的程序文件；`/tmp` 私有；没有 bubblewrap 就拒绝运行。

| 档位 | 开关 | 为什么 / 验证 |
|---|---|---|
| 只聊天 | 不提供 | help 里没有关掉 shell 工具的开关，`read-only` 下它仍能用命令读项目文件。试过 `--disable shell_tool --disable unified_exec`：0.177.4 上 90 秒没响应、超时，不可用（实测） |
| 只读 | `--sandbox read-only`（续接时 `-c sandbox_mode="read-only"`）；盒子里项目只读 | Codex 的 read-only 沙箱能读整个磁盘，所以要靠盒子把家目录等藏起来。命令仍能跑，但写不了东西。实测：能读 README；项目内外都没写出东西；`cat` 项目外文件被 bubblewrap 拦下 |
| 改文件 | 不提供 | `workspace-write` 下命令也能跑、能写项目，而这一档不许跑命令；关 shell 工具的办法同上，不可用 |
| 改文件 + 跑命令 | `--sandbox workspace-write`（续接时 `-c sandbox_mode="workspace-write"`），`-c sandbox_workspace_write.network_access=false`；盒子里项目可写、`.git` 只读 | 按 Codex 文档命令默认就不能联网，这里再显式关一次；盒子本身不断网（要连模型）。实测：项目里命令能跑（`ls -i`、`python3`），能改 README（`FileEvent(["README.md"])`）；写项目外失败；`curl` 不能联网（exit 6，HTTP 000）；写 `.git` 失败 |

输出上另有两道检查：只读档出现"已完成的改文件"就停；出现任何 MCP 工具调用就停（MCP 工具在 Codex 沙箱外执行）。项目里已有 `.codex` 文件夹时拒绝启动（Codex 可能从里面加载项目设置或钩子，没核实），`.codex` 是文件或符号链接（包括指向不存在位置的）时也拒绝；空的 `.codex` 文件夹例外，见下面"被打断时留下的空文件夹"。

### 被打断时留下的空文件夹

实测（2026-12-15，WSL，codex-cli 0.177.4，run 档，模型 `gpt-6-luna`，经 CrewDesk 的盒子，4 次 codex 启动）：

- Codex 在 run 档开始执行一条命令的那一刻，项目根目录下出现三个空文件夹 `.codex`、`.agents`、`.aws`。4 次都是这三个，项目里没有别的新东西。
- 命令自己跑完时，Codex 把它们删掉（1 次）。命令还在跑时 codex 被停下（命令行 Ctrl-C 2 次、页面的"停止" 1 次：CrewDesk 给盒子发 SIGTERM，盒子里的进程随之被杀），三个空文件夹留在项目里。之前的一次试跑里也见过同样的三个。
- 推断（没核实）：它们是 Codex 自己的 Linux 沙箱（`codex-linux-sandbox` 再起一层 bwrap 跑命令）在可写的项目里把这几个路径设成只读时用的挂载点。CrewDesk 的盒子把项目按原路径可写地绑进去，所以挂载点落在真实的项目文件夹里。git 不跟踪空文件夹，所以快照和撤销看不见、也清不掉它们。
- 不处理的后果：下次启动 Codex 时，上面"项目里有 `.codex` 就拒绝"的检查会拒绝，用户只能手工删。

CrewDesk 的处理（`codex_cli.py` 的 `SandboxLeftovers`）：

1. 每一轮开始前记下这三个名字在项目根下是否存在。codex 结束后，把"开始前不存在、现在存在、是真正的文件夹（不是符号链接）而且是空的"那些用 `rmdir` 删掉，并在这一步的进度里留一句英文说明（`removed the empty .codex, .agents, .aws that Codex's sandbox made in the project during this turn ...`）。正常结束、出错、超时被停、页面停止、命令行 Ctrl-C 都走这一步；`crewdesk run` / `resume` 收到 SIGTERM 时现在也像 Ctrl-C 一样处理（启动时 SIGTERM 被设为忽略的除外，那时保持忽略）。CrewDesk 自己被 SIGKILL 时做不了，留给下一条。开始前就有的同名文件夹（空的、非空的都一样）、非空的、符号链接一律不动，唯一的例外是下一条（启动时遇到的空 `.codex` 会被删掉）；新出现但非空的写进说明。只在项目对这一轮可写时（run 档）这样做。
2. 启动时遇到空的 `.codex`（真正的文件夹，不是符号链接）就删掉再启动，进度里写明。任何档位都这样，read 档也删（否则被打断过的项目在 read 档也起不来）；而且要等这一轮通过了其它所有检查（档位、强度、会话 id、找得到 codex、盒子可用）才删，因别的原因被拒绝的轮次不动它。空文件夹里不可能有设置或钩子，所以这不削弱上面那道检查；`.codex` 里有任何东西（哪怕只是一个空的子文件夹）、名叫 `.codex` 的文件、符号链接，照旧拒绝。`.agents`、`.aws` 不影响启动，启动时不碰。
3. 并发：同一个任务里的步骤一个接一个跑（竞速的选手也是在同一个项目里依次跑），但不同任务可能同时在同一个项目里用 Codex。每一轮 Codex 运行期间对项目文件夹本身持有共享的 `flock`（不往项目里写文件），删文件夹前要拿到独占锁。拿不到，说明另一轮 CrewDesk 的 Codex 正在这个项目里跑、可能正用着这些挂载点：这时不删，说明里写明；启动时遇到空的 `.codex` 则拒绝，报错里给出 `rmdir` 命令。某一轮连共享锁都拿不到时（另一轮持有独占锁超过 5 秒），Codex 照常启动，但这一轮不记录、结束后也不删任何文件夹，进度里写明原因。文件系统不支持 `flock`（以及 Windows）时同样不删，run 档的轮次开始时进度里写明。删除相对于为加锁而打开的项目文件夹进行（Linux 上用带 `dir_fd` 的 `rmdir`），所以项目路径中途被换成符号链接也不会删到别处。在 CrewDesk 之外自己启动的 Codex 不拿这把锁，CrewDesk 看不见它。

实测（同一次）：命令行 Ctrl-C（对 crewdesk 进程组发 SIGINT）2 次、页面的"停止"（`POST /api/runs/<id>/stop`）1 次，三个空文件夹都在停下后马上被删掉，进度里有上面那句说明，没有残留进程；恢复任务（`crewdesk resume`，在"同样的派工连续两次"的停顿选同意）后 Codex 照常启动，没有被 `.codex` 检查拒绝。超时被停、非空和符号链接、`.codex` 是文件、另一轮持锁、拿不到共享锁、不支持文件锁这些情况只在假 CLI 上测过。

### 输出、用量、登录

- JSONL 事件（文档；真机上 session、step、usage、回复和改文件都解析正常）：`thread.started`（`thread_id`，当作会话 id）、`turn.started`、`item.started/updated/completed`（`item.type` 有 `agent_message`、`reasoning`、`command_execution`、`file_change`、`mcp_tool_call`、`web_search`、`todo_list`、`error`）、`turn.completed`（`usage`）、`turn.failed`（`error.message`）、`error`（可能是会重试的错误，适配器只记成步骤，等回合自己结束再定）。最终回复取最后一条 `agent_message`。事件里不报模型，适配器记"没报"（实测 model 事件为 None）。
- 用量：`usage.input_tokens`（按 OpenAI 的口径含缓存部分）、`cached_input_tokens`、`output_tokens`。万一缓存数大于输入数，就当是分开报的，加起来。（实测解析正常）
- 花费：订阅计费，工具不报美元（实测 cost 为 None）。
- 强度：`-c model_reasoning_effort="..."`，适配器的可选值是 low / medium / high / xhigh。选这四个，是因为 0.177.4 随包目录里每个列出的模型都支持它们（见"模型列表"最后一条）；文档里的 minimal 没有一个模型列出，所以不放。真机只跑过 `medium`。请求不在列表里的值，开跑前就报错，不降级。
- 未知模型（实测）：报错退出、usage 为空，不会悄悄换成默认模型。
- 登录检测：只看 `codex login status` 的退出码（0 = 已登录，非 0 = 没登录），**输出一个字都不读**（可能带部分 key）。退出码的含义是推断，见上面"真机实测"。
- 断网（只在假 CLI 上测过）：`turn.failed`、回合结束前最后一条 `error` 和进程非零退出时的 stderr，先按共用的断网特征（`proc.looks_like_network_error`）判断，再加 Codex 自己可能的说法 "error sending request"、"error trying to connect"（reqwest 的报错原文，推断，没见过真机输出），命中就归到 `network`，消息后面加上检查网络和 WSL VPN 的提示。单独的 "stream disconnected before completion" 不算断网（服务器可能答过话后才断流）。
- 限制（`LIMITS`）：run 档联网——否（实测：curl exit 6、HTTP 000；也显式设了 `network_access=false`）；run 档写 `.git`——否（实测；盒子让 `.git` 只读）；要批准的操作结束回合——否（依据 `-a never` 的 help "Execution failures are immediately returned to the model"；实测里被拦下的读项目外、写项目外、写 `.git`、联网都没让回合提前结束，但没有专门找一个"要批准"的操作单独测，所以是推断）；花费——`none`（实测）。设置页的工具表在 Linux 上显示这四个值；原生 Windows 上 codex 不声明档位，四列显示"未验证"。

### 模型列表

- 命令：先问账号的列表 `codex debug models`（help："Render the raw model catalog as JSON"；不带 `--bundled` 就刷新目录），取不到时用 `codex debug models --bundled`（help："Skip refresh and dump only the bundled catalog shipped with this binary"），读程序自带的模型目录，不联网。
- 账号的列表（实测，codex-cli 0.177.4，ChatGPT 登录，盒子外直接跑，带 6 个 `-c`）：第 1 次 1.8 秒、第 2 次 0.05 秒，都退出 0、stderr 为空，两次结果一样（第 2 次这么快，看来 Codex 把答案存了一阵，推断）。结构和随包目录相同（`{"models": [...]}`，每项有 `slug`、`visibility`、`supported_reasoning_levels` 等），多一个 `available_access_programs` 字段（CrewDesk 不读），少 3 个字段。内容按账号不同：只有 5 项，其中 2 项 `list`（都在随包目录里）、3 项 `hide`（其中 1 项是随包目录里没有的）；随包目录里 `list` 的 12 项有 10 项不在其中。所以按账号问到的列表确实和随包目录不同，而随包目录会列出这个账号用不了的模型。这 2 次是经作者同意的唯一真实调用，没有产生模型回复。
- 没登录、断网时（**推断，没试**：没有为此登出或断网）：程序里的字符串有 "Failed to fetch models"、"model catalog refresh after auth change failed or timed out"、`models_cache.json`、`bundled_seed`，看来刷新失败时 Codex 退回它存的副本或随包目录、照样退出 0，而不是报错。所以 CrewDesk 不能只看退出码：账号的列表要是和随包目录完全一样（每项的 `slug` 和 `visibility` 按顺序都相同），就当作没问到账号的列表。账号恰好能用随包目录里的全部模型时也会这样判断，这时页面会说"没按账号核对"，偏保守。Codex 用存着的旧副本回答时，CrewDesk 分不出来，照样记为 `live`（工具说明里写了"可能用它存的几分钟内的副本"）。
- 输出结构（实测，并离线核对：`CODEX_HOME` 指向空的 `mktemp -d`，`bwrap --dev-bind / / --unshare-net --tmpfs $HOME/.codex --setenv CODEX_HOME $T -- codex debug models --bundled`，退出 0）：顶层是 `{"models": [...]}`，0.177.4 随包 15 项；每项除了 `slug`、`display_name`、`visibility`、`supported_reasoning_levels`，还有 `default_reasoning_level`、`context_window`、`base_instructions` 等几十个字段；`visibility` 只见到 `"list"`、`"hide"` 两种（12 项 list、3 项 hide）；`supported_reasoning_levels` 是 `[{"effort": "...", "description": "..."}]`。离线核对时 stderr 只有一句 Codex 自己的警告（`CODEX_HOME` 在系统临时目录下，建不了辅助程序的 PATH 别名），空的 `CODEX_HOME` 里也没写进任何文件。输出是随包数据，不含账号信息。
- CrewDesk 的用法：两个命令的输出都这样解析：只取 `visibility == "list"` 的 `slug`，保持原顺序、去重；空的、含空白、以 `-` 开头的 slug 跳过。
  - 账号的列表拿到了，并且和随包目录不同：来源 `live`，在适配器里缓存一小时（`/api/models/refresh` 每次新建适配器，所以刷新会重新问）。
  - 账号的列表没拿到（起不来、超时、非零退出、输出不是 JSON、结构不对、没有 `list` 的模型），或者和随包目录完全一样：用随包目录，来源 `bundled`，`models_reason` 写明账号的列表为什么没用上，再加一句 "this is the catalog shipped with codex, not checked against this account: it may list models the account cannot use"。页面的"列表从哪来"显示"工具自带的离线列表，没按这个账号核对，可能有这个账号用不了的模型"。这种结果不缓存，下次再问账号的列表。
  - 两个都没拿到：没有列表（来源 `none`），`models_reason` 写两个原因，再加一句"在设置文件里写模型名"。
  - 命令不在 PATH：直接是 `none`。
  - `models_reason` 只写失败的类别（例如 "`codex debug models` exited with code 2"、"the output of `codex debug models --bundled` is not JSON"），**不放 codex 的原始输出**。
- 怎么跑：不进 CrewDesk 的盒子（同 `agy models`）：列模型不碰项目，在临时目录里跑；账号的列表要联网、要读 `$CODEX_HOME` 里的登录；盒子要 bubblewrap，原生 Windows 没有。两个命令都带 `PRIVACY_CONFIG` 的 6 个 `-c`（`--bundled` 离线核对过：输出和不带时逐字节相同，未知键照样退出 1；不带 `--bundled` 的在真机上带着这 6 个键退出 0），所以列模型时也不发使用统计、不查更新。将来 Codex 去掉其中某个键，列表会拿不到，和 `exec` 一样是明着失败。每个命令超时 20 秒，所以页面最多等 40 秒。随包目录只在问到账号的列表之后用来比较一次（0.04 秒），或者在退回时用。
- 原生 Windows：照样去问（同 agy 在不声明档位的平台上的做法）。0.174.0 的 help 里有 `--bundled`；Windows 上的输出、这 6 个 `-c` 键在 0.174.0 上是否都认，都没核对，拿不到就按上面退回。
- 强度：0.177.4 目录里所有 list 模型都支持 low、medium、high、xhigh，大部分还有 max、ultra，个别有 persistent，没有一个列 minimal。CrewDesk 的强度列表是每个适配器一份、不分模型，所以只留所有 list 模型都支持的四个；按模型给不同的强度列表没做。运行时不从目录读强度，这份列表写死在 `codex_cli.py` 里，Codex 升级后目录变了要手动核对。

### 上报和更新检查（2026-12-14 查，适配器默认关掉；没抓包验证）

来源记法：help = 0.177.4 的 `--help`；程序 = 0.177.4 Linux 程序里的字符串；文档 = OpenAI 官方 Codex 配置文档（[Advanced Configuration](https://learn.chatgpt.com/docs/config-file/config-advanced)，`developers.openai.com/codex/config-advanced` 会跳转到这里；另有同站的 [Configuration Reference](https://learn.chatgpt.com/docs/config-file/config-reference)）；离线核对 = 跑 `codex features list -c ...`。

- help 里没有任何关遥测的参数或环境变量（`codex --help`、`exec --help`、`exec resume --help`、`features --help` 都看过）。
- 使用统计（analytics）：文档 "Metrics" 一节写 Codex 默认会定期把少量匿名的使用和健康数据发回 OpenAI，`[analytics] enabled = false` 关掉 analytics 和内置的 Statsig 指标导出。程序里有 `analytics` 配置字段和一段说明：app-server 默认不开 analytics，要在 config.toml 的 `[analytics]` 里自己打开，但 VS Code 扩展这类第一方用途默认打开，用户可以用 `[analytics] enabled = false` 关掉。`codex exec` 默认开不开，文档没单独说；不管默认如何，CrewDesk 都传 `-c analytics.enabled=false`。（文档 + 程序 + 离线核对）
- 反馈上传：文档写 `/feedback` 默认可用，`[feedback] enabled = false` 关掉桌面应用、CLI、IDE 扩展的反馈上传；配置参考写默认 true。无头 `exec` 用不到 `/feedback`，照样传 `-c feedback.enabled=false`。（文档 + 程序 + 离线核对）
- OpenTelemetry：文档写 `[otel]` 日志导出默认关，`exporter = "none"` 时只在本地记、什么都不发。配置参考：`otel.exporter`、`otel.trace_exporter` 取值 none / otlp-http / otlp-grpc；`otel.metrics_exporter` 取值 none / statsig / otlp-http / otlp-grpc，默认 `statsig`，跟随 `analytics.enabled`。离线核对时 0.177.4 报的可选值还多一个 `gateway`。CrewDesk 三个都传 `"none"`，不依赖默认值；`--ignore-user-config` 本来也让用户 config.toml 里的 `[otel]` 不生效。（文档 + 程序 + 离线核对）
- 环境变量：文档没写关遥测的环境变量；程序里只看到 OpenTelemetry SDK 自带的 `OTEL_EXPORTER_OTLP_*`、`OTEL_TRACES_SAMPLER` 等（配置导出目的地用的，不是开关），没找到 `CODEX_*` 形式的关闭开关。CrewDesk 不设环境变量。（程序，只看了字符串）
- 用什么方式传：0.177.4 的 help 把 `-c` 标成 "Deprecated"。离线核对（`CODEX_HOME` 指向一个空的临时目录，用 bwrap `--unshare-net` 断网，真正的 `~/.codex` 用 tmpfs 盖住，没碰登录信息）：`codex features list` 加上面五个 `-c` 都退出 0；未知键（`-c bogus_key_xyz=1`、`-c analytics.bogus=1`）退出 1，报 "unknown configuration field `...` for -c/--config. Use a dedicated flag or set the key in config.toml."；值的类型不对（`analytics.enabled=notabool`、`otel.exporter=bogus`）报 "failed to load bootstrap configuration"。所以这一版 `-c` 对这些键仍然有效，而且**未知键报错、不是忽略**：将来 Codex 去掉其中某个键，codex 会在启动时直接失败（CrewDesk 报错），不会悄悄失效。同一次也核对了适配器用的 `approval_policy`、`sandbox_mode`、`sandbox_workspace_write.network_access`、`model_reasoning_effort` 都被接受。真机实测里 `codex exec` 带着这 6 个键正常跑完，说明 `exec` 也接受它们。
- 启动时检查更新（`check_for_update_on_startup`）：这不算遥测，是运行用不到的联网，所以也关掉。文档说只在集中管理更新时才设 false。离线核对：`codex features list -c check_for_update_on_startup=false` 退出 0；对照的未知键 `-c crewdesk_no_such_key=false` 退出 1，报 "unknown configuration field `crewdesk_no_such_key` for -c/--config"；类型不对的 `-c check_for_update_on_startup="maybe"` 退出 1，报 "failed to load bootstrap configuration"（说明这个键确实存在、按布尔值解析）。
- CrewDesk 的做法：每次运行（新开和续接，只读档和跑命令档）都带 `-c analytics.enabled=false -c feedback.enabled=false -c otel.exporter="none" -c otel.trace_exporter="none" -c otel.metrics_exporter="none" -c check_for_update_on_startup=false`（`codex_cli.py` 的 `PRIVACY_CONFIG`）。单元测试用的假 codex 也照真机的样子，对不认识的 `-c` 键退出 1。
- 没加的：程序里还有 Statsig 功能开关拉取（`https://ab.chatgpt.com/v1/initialize`，对应功能 `statsig_gates`，`features list` 显示 under development、默认 false）；`api.chatgpt.com/v1/analytics/codex/turn-costs`（看上去是给 TUI 的 Analytics 面板取数据，用途没查清）。"内容是否用于训练"在 Codex 文档里没查到命令行开关。
- "接受"只说明键名和值能解析、启动没报错；带了这些设置后是否真的不再上报、不再检查更新，没抓包验证。

### 验证程度小结

- 实测：read、run 两档的两个方向；改文件；续接能记住上一轮；未知模型；6 个 `-c` 键被真机 `exec` 接受；用量解析；不报花费、不报模型；关 shell 工具的办法不可用；随包模型目录的结构；`codex debug models` 按账号给的列表和随包目录不同，且登录失效/离线时静默退回随包目录（2026-12-20 实测：`codex login status` 退出 0 但 `codex debug models` 返回 15 项随包目录，签名比对准确触发退回提示，重登并刷新后恢复 2 个实时模型）；run 档命令执行时项目里出现空的 `.codex`、`.agents`、`.aws`，命令跑完 Codex 自己删、被停下时留下，CrewDesk 在 Ctrl-C 和页面停止后把它们删掉，恢复任务时 Codex 能再启动。
- 只依据文档：JSONL 事件的完整种类；各 `-c` 键的含义；`sandbox_mode` 这个键名；run 档命令默认不能联网。
- 推断：要批准的操作不结束回合；已登录时 `codex login status` 退出 0；盒子里 codex 和它自己的沙箱都能起来；Codex 自己的断网说法；那三个空文件夹是 Codex 沙箱的挂载点。
- 只在假 CLI 上测过：认证失效、额度用尽、断网的映射；模型列表的三种结果（账号的列表、退回随包目录、两者都失败）；留下的空文件夹在超时被停后、遇到非空或符号链接时、另一轮持锁时、不支持文件锁时的处理。
- 未验证：
  - 续接时 `-c sandbox_mode` 是否真的按档位执行（只测了能续接、记得住）。
  - 带了关上报、关更新检查的设置后是否真的不上报、不检查（没抓包）。
  - `--ignore-user-config` 是否也挡住项目里的 `.codex/config.toml`（适配器遇到项目里有 `.codex` 就拒绝启动，所以不依赖它）。
  - 原生 Windows 上的任何档位（不声明）；Windows 0.174.0 上 `debug models`（带不带 `--bundled`）的输出和 6 个 `-c` 键。
  - `debug models` 在 0.177.4 以外版本上的输出结构；用 API key 登录（不是 ChatGPT）时账号的列表是什么样。
  - 别的模型和强度：真机只跑过 `gpt-6-luna`、`medium`。

## openai-compatible

只聊天的 OpenAI 兼容 API 适配器。DeepSeek、通义、Kimi、智谱、豆包、Grok 等都走它，只是地址、模型名和 key 的环境变量名不同。

- 用标准库 `urllib` 流式请求 `/chat/completions`（`stream: true`、`stream_options.include_usage`），有强度时加 `reasoning_effort`；可选的强度由设置里的 `efforts` 决定，不在其中的开跑前就报错。
- 模型列表来自 `<base_url>/models`（缓存一小时），来源 `live`；取不到时用设置里的 `model`，来源 `configured`。`detect` 也靠它：key 被接受算已登录，401 / 403 算没登录。
- key 每次运行时从设置里 `key_env` 指定的环境变量读取，只放进 Authorization 头，不存进对象、日志、事件或错误信息（错误信息里出现 key 会被替换成 `[redacted]`）。
- 没有工具，所以所有平台都声明 chat；run 档的两项限制和"要批准的操作"都不适用。花费由 CrewDesk 按设置里的价格估算。
- 会话历史只存在内存里，进程退出后不能续接。
- 断网时先按异常类型判断（`URLError` 里的 DNS 错误、`ConnectionError`、超时），文字只作兜底；有 HTTP 状态码的错误说明服务器答话了，从不算断网。

对照 DeepSeek（`https://api.deepseek.com/v1`，`deepseek-flash`）实测（2026-12-06）：流式回复、用量事件、续接、模型加强度 `low`、不存在的模型返回 HTTP 400。DeepSeek 的流里先有 `reasoning_content` 再有 `content`，适配器只把 `content` 当回复。实际用的模型：流里每一块都带 `model`，适配器取第一个记成 `model` 事件，整条流都没有时记"没报"；实测请求 `deepseek-flash`，流里报的也是 `deepseek-flash`。

### 验证程度小结

- 实测：对照 DeepSeek 的流式回复、用量、续接、模型和强度、不存在的模型、模型回报。
- 只依据文档：其他服务商的兼容程度（只对照 DeepSeek 测过）。
- 只在本机假服务器或单元测试里测过：401 / 402 / 429 的映射；断网识别。
- 未验证：DeepSeek 以外的服务商；原生 Windows、macOS 上的真实请求（代码在所有平台声明 chat）。

## 登录命令

成员没登录时，`crewdesk check` 和网页显示这个工具自己的登录命令（适配器的 `login_hint`），CrewDesk 只显示、不运行，也不显示登出命令。其中 **`codex login --device-auth` 已在 WSL2 上实测通过（2026-12-20）**；其余命令（`codex login`、`claude auth login`、`agy login --no-browser`）**尚未实测**，下面只是工具帮助（2026-12-15 在 WSL 里看的 `--help`）和厂商文档的说法。

| 工具 | 显示的命令 | 来源 | 实测 |
|---|---|---|---|
| claude-cli | `claude auth login` | `claude auth --help`（2.1.337）列出 `login`；厂商文档（Claude Code 的认证和安装排错页）：浏览器没自动打开时复制网址自己打开，浏览器显示登录码而不是跳回时，把码粘贴回终端 | 没有 |
| agy-cli | `agy login --no-browser` | `agy help login`（1.5.31）：`--no-browser` 是 "Print the sign-in URL and paste the authorization code instead of opening a browser"。WSL 里通常没有浏览器，所以显示这个形式 | 没有 |
| codex-cli | `codex login --device-auth`，另附"需先在 ChatGPT 的安全设置里开启设备码登录；否则用 `codex login`" | `codex login --help`（0.177.4）列出 `--device-auth`（说明为空）；厂商文档（Codex 认证页）：设备码登录显示网址和一次性码、在浏览器里输入，标为 beta，要先在 ChatGPT 的安全设置里开启（工作区由管理员开）；`codex login` 默认走浏览器，回调本机端口 | `codex login --device-auth`：**有**（WSL2，2026-12-20：未在 ChatGPT 安全设置里开启设备码登录时报 `403 Forbidden`，开启后登录成功）；`codex login`：没有 |

- 命令只用程序名，不用设置里的自定义命令路径（`command`，可能带本机用户名）。
- 按 key 的成员（dsh-cli、openai-compatible）没有登录命令，显示 key 所在的环境变量名（设置里实际的 `key_env`）和设置步骤，见 [TROUBLESHOOTING-zh.md](TROUBLESHOOTING-zh.md)。其中"有 `~/.bash_profile` 或 `~/.bash_login` 时要写进那个文件""自己在终端里跑 `crewdesk serve` 的要开一个新终端"两句是按 bash 的规则推断的，没有在本机验证。
- 对尚未实测的命令（`claude auth login`、`agy login --no-browser`、`codex login`），仍未验证在 WSL 里能不能走完、要不要往终端里粘贴授权码、浏览器回调本机端口能不能回到 WSL，以及登录完 `detect` 是否随即变成已登录。

## 沙箱盒子

`crewdesk/adapters/box.py` 把 CLI 关进平台沙箱盒子：Linux 上用 bubblewrap（`bwrap`，dsh 和 codex 使用），macOS 上用单层 Seatbelt（`sandbox-exec`，dsh 使用；codex 在 macOS 上用自己的 Seatbelt `[permissions]` 配置）。

- Linux（`bwrap`）：`--ro-bind / /` 让整个文件系统只读，再 `--bind` 列出的可写文件夹，最后 `--ro-bind` 列出的只读文件夹（后者在前者里面时以只读为准，用来保护 `.git`）；`--tmpfs /tmp` 私有临时文件夹；新的 PID、IPC、UTS 命名空间，`--die-with-parent`。
- macOS（`sandbox-exec` Seatbelt）：默认禁写（放行 `/dev/null`、`/dev/zero`、`/dev/tty`），禁读 `/Users` 和 `/Volumes`（仅在通往可见目录的精确祖先路径放行元数据，并放行所列可写/只读目录以及独立前缀的 `node_modules`），放行可写目录写（dsh 另配平级私有 `TMPDIR`），最后禁写只读目录（确保可写项目里的 `.git` 仍只读）。
- 网络放开，因为工具要连模型。命令能不能联网由工具自己的沙箱决定（dsh 的 run 档能，codex 的 run 档不能）。
- 找不到 `bwrap`（Linux）或 `sandbox-exec`（macOS），或在原生 Windows 上，直接拒绝运行，不退回成不加沙箱。
- 可以隐藏文件夹（`BoxSpec.hidden`）：Linux 上先换成空的 tmpfs，再绑回列出的路径，最后 `--remount-ro` 设为只读（bwrap 0.9.0 实测）；macOS 上用 `(deny file-read* (subpath ...))` 配合放行所列路径实现。
- 单元测试在 Linux 上真的启动 `bwrap`、在 macOS 上真的启动 `sandbox-exec`，验证可写文件夹、`.git` 只读覆盖、家目录和项目外读取拦截、私有临时目录、以及从被隐藏目录（含 macOS 上独立前缀 `node_modules`）启动程序。

## WSL 与 VPN

实测于 2026-12-06。排查步骤另见 [TROUBLESHOOTING-zh.md](TROUBLESHOOTING-zh.md)。

- Windows 上连着全隧道企业/校园 VPN（全部流量走 VPN）时，WSL2 连自己的虚拟网关都 ping 不通，按 IP 也连不上，各家 CLI 都连不上模型。Windows 上的程序不受影响。`wsl --shutdown` 重启 WSL 不能解决。
- 用 [wsl-vpnkit](https://github.com/sakai135/wsl-vpnkit)（MIT 许可，实测 v0.4.6）解决：把它作为单独的 WSL 发行版导入，运行 `wsl.exe -d wsl-vpnkit --cd /app wsl-vpnkit` 后，VPN 开着时 WSL 也能联网，流量照样走 VPN。它的启动自检里 `nslookup ... using 192.168.127.1` 一项失败，但不影响使用：DNS 经原来的 WSL 网关地址转发，解析正常。
- 从 Git Bash 运行上面的命令会失败（`--cd /app` 被改写成 Windows 路径），要从 PowerShell 或 cmd 运行。
- 也可以按它的说明装成 Ubuntu 里的 systemd 服务（`/etc/systemd/system/wsl-vpnkit.service`，enable）。实测重启 Ubuntu 后它自动起来，默认路由走 `wsltap`，能连上模型。停用：`sudo systemctl disable --now wsl-vpnkit`。
- 在 Ubuntu 里用 `bash -s` 读 heredoc 脚本时，脚本中途调用的 `wsl.exe` 会吃掉剩下的标准输入，后面的命令就不执行了；给它加 `</dev/null`。
- 镜像网络模式是 WSL 官方的解法，但只在 Windows 11 上可用。（文档）
- 这次断网时 dsh 只报了 `DeepSeek Messages transport failed (TRANSPORT)`。CrewDesk 现在把它识别为 `network` 错误；所有适配器的 `network` 错误后面都加一句提示：检查本机网络，WSL 被 VPN 隔断时启动 wsl-vpnkit 后重试。其他工具断网时的说法没在真机上见过，是按文档和常见报错推断的。

## 没有适配器的工具

下面这些工具 CrewDesk 没有适配器。这里只记查到的事实，不代表会接入。版本是查的时候对照的版本。

### Muse Code（Meta，`muse`，对照 1.4.25）

- 无头：`muse exec`，`--json` 输出，`--approval-mode`。自带系统级沙箱且默认开启，`--sandbox-network` 可以限制联网。（文档）
- 订阅默认开启贡献者模式（内容可用于训练），要每次带 `--contributor-mode off`。（文档；订阅登录下是否生效未验证）
- 没有关掉"读文件"的开关，所以做不出真正的"只聊天"。（文档）
- 有 `--yolo`、`--disable-sandbox` 这类放开限制的开关。（文档）
- 离线模式 `--provider echo` 可以不登录就看事件格式、会话 ID 和参数组合。（实测）
- 认证：`muse login` 或 `META_API_KEY`。Meta 文档写明订阅凭证"仅用于 Muse Code"，脚本和 CI 应使用 API key。
- 没有免费档：官方文档只列了月订阅和按量付费（要先绑定付款方式）。（文档，2026-12-08 查）
- 未验证：各档位是否真的拦得住、会话续接、token 统计、改了哪些文件。

### Qwen Code（`@qwen-code/qwen-code`，对照 0.29.4）

- 有 `--approval-mode` 和 `--exclude-tools`。文档没说无头模式下要批准的工具会被拒绝还是卡住。（文档）
- 使用统计和遥测默认是否开启、怎么关，没查清。
- 未验证：模型回复、工具事件格式。

### Kimi Code（`@moonshot-ai/kimi-code`，对照 2.9.0）

- `-p` 会**自动批准所有命令，而且没有沙箱**。（文档）
- `KIMI_DISABLE_TELEMETRY=1` 关掉遥测。（文档）
- 没有"只改文件"的模式，只有只聊天、只读、改文件 + 跑命令三种。它的"只聊天"只是告诉模型别动手，模型仍能读文件、跑不写东西的命令。（文档）
- 认证：`kimi login`。
- 未验证：模型回复、工具事件格式。

### 其他

- **Grok Build**（xAI，命令 `grok`）：有 `-p` 无头模式和 JSON 输出，测试版，面向 SuperGrok / X Premium+ 订阅用户。（文档）
- **GLM**（智谱）：没有自己的编码 CLI，只能走 OpenAI 兼容 API，也就是用 `openai-compatible` 适配器（只聊天）。

## Orca

[Orca](https://github.com/stablyai/orca) 是一个运行多个编码 CLI 的桌面应用。下面是在 WSL 里无界面运行服务端 1.4.291 时确认的行为：

- 成员权限默认 `full-access`：启动 qwen 时自动加 `--approval-mode yolo`，启动 kimi 时加 `--auto`。
- 遥测默认开启（设置里 `telemetry.optedIn: true`），可以用 `ORCA_TELEMETRY_DISABLED=1` 关掉。
- 首次启动会往各家 CLI 的配置里写它的状态钩子（`~/.claude/settings.json`、`~/.qwen/settings.json`、`~/.config/muse/settings.json` 等）。
- 服务端退出后，它的终端守护进程和已启动的成员还会留着。
- 成员启动命令可以覆盖（内部键 `agentCmdOverrides`），用它把成员包进一层 bubblewrap 已实测可行；桌面版界面里能否填带参数的命令行没确认。
- 能自动发现本机的 claude、antigravity、kimi、qwen-code、muse、dsh。
