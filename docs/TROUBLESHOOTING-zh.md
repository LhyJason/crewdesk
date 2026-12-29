# 排错与进阶使用

[English](TROUBLESHOOTING.md) | [README](../README-zh.md) | [设计](DESIGN-zh.md) | [CLI 笔记](CLI-NOTES-zh.md)

这份指南写在 Windows 上经 WSL2 使用 CrewDesk 时最常碰到的问题：VPN 让 WSL 断网、项目放在
Windows 盘上、Windows 启动器和桌面快捷方式、在别的工具的终端里运行 CrewDesk。

每一步都写明核实到什么程度：

- **实测**：在真实机器上用 CrewDesk 做过。
- **只依据文档**：来自 WSL 或所提工具的官方文档，没有用 CrewDesk 试过。
- **未验证**：按 CrewDesk 的代码应当如此，但没有从头到尾试过。

命令都标明在哪里运行：**Windows PowerShell** 或 **WSL bash**。

## 目录

- [1. 全隧道 VPN 下 WSL 断网](#1-全隧道-vpn-下-wsl-断网)
- [2. 项目放在 WSL 自己的文件系统里](#2-项目放在-wsl-自己的文件系统里)
- [3. Windows 启动器和桌面快捷方式](#3-windows-启动器和桌面快捷方式)
- [4. 在 Orca 的终端里使用 CrewDesk](#4-在-orca-的终端里使用-crewdesk)
- [5. 其他常见问题](#5-其他常见问题)

## 1. 全隧道 VPN 下 WSL 断网

### 现象

- 成员的某一步失败，错误种类是 `network`。页面上显示："成员连不上模型：检查网络。在 WSL
  里开着 VPN 时，检查 wsl-vpnkit 是否在运行（systemctl is-active wsl-vpnkit）。"
- 终端和任务日志里，错误信息末尾带一句英文提示："Check this computer's network connection.
  In WSL behind a VPN that cuts WSL off (such as a full-tunnel corporate or campus VPN), start
  wsl-vpnkit, then retry."（检查本机网络；WSL 被 VPN 隔断时，比如全隧道的企业或校园 VPN，
  启动 wsl-vpnkit 后重试。）
- 在 WSL bash 里普通的请求也不通，同一个网址在 Windows 浏览器里能打开：

  ```bash
  # WSL bash
  curl -sS -o /dev/null -w '%{http_code}\n' https://example.com
  ```

`network` 这个种类是按工具的错误文字猜的。真正断网时只见过一家工具的说法（dsh：
`transport failed (TRANSPORT)`）；其他几家的规则来自它们所用运行时的常见报错写法。所以断网
也可能显示成 `other`。只要上面的 `curl` 不通，不管种类写的是什么，都按这一节处理。

### 原因

全隧道的企业或校园 VPN 接管了 Windows 上的全部路由。WSL2 默认用 NAT 网络模式，躲在一块虚拟
网卡后面，它的流量就出不去了。**实测**：连着这样的 VPN 时，WSL2 连自己的虚拟网关都 ping
不通，按 IP 也连不上，各家成员的工具都连不上模型；Windows 上的程序不受影响；`wsl --shutdown`
重启 WSL 没有用。

### 办法 A：wsl-vpnkit（实测）

[wsl-vpnkit](https://github.com/sakai135/wsl-vpnkit)（MIT）在 Windows 的 VPN 挡住 WSL2 时
给它提供网络，不用改 Windows 设置。它自己是一个很小的 WSL 发行版。流量照样走 VPN。

安装按项目 README 来，各版本的步骤会变。大致是（按写这份文档时的 README）：

1. 从项目最新的 release 下载 `wsl-vpnkit-amd64.wsl`（或 `-arm64`），打开它，就导入成名为
   `wsl-vpnkit` 的 WSL 发行版。（较老的 WSL 要用 `wsl --import`，见 README。）
2. 先在前台试一下：

   ```powershell
   # Windows PowerShell（或 cmd），不要用 Git Bash
   wsl.exe -d wsl-vpnkit --cd /app wsl-vpnkit
   ```

   **实测**：从 Git Bash 运行这条命令会失败，因为 Git Bash 会把 `/app` 改写成 Windows
   路径。要从 PowerShell 或 cmd 运行。

3. 想让它跟着主发行版一起启动，就在主发行版里装成 systemd 服务（确切命令以 README 为准）：

   ```bash
   # WSL bash，在你的主发行版里（要开着 systemd）
   wsl.exe -d wsl-vpnkit --cd /app cat /app/wsl-vpnkit.service | sudo tee /etc/systemd/system/wsl-vpnkit.service
   sudo systemctl enable wsl-vpnkit
   sudo systemctl start wsl-vpnkit
   ```

看它在不在跑、WSL 能不能上网：

```bash
# WSL bash
systemctl is-active wsl-vpnkit     # 打印 "active"
ip route                           # 默认路由走 wsltap
curl -sS -o /dev/null -w '%{http_code}\n' https://example.com
```

**实测**（wsl-vpnkit 0.4.6，Ubuntu 24.04，装成 systemd 服务）：开着 VPN 时 WSL 能上网，
成员能连上模型；重启发行版后服务自己起来，默认路由走 `wsltap`。wsl-vpnkit 自己的启动自检里
有一项（对 `192.168.127.1` 的 `nslookup`）失败，但域名解析正常。

停用：

```bash
# WSL bash
sudo systemctl disable --now wsl-vpnkit
```

然后恢复失败的任务：在 WSL bash 里 `crewdesk resume <任务 id>`，或者在页面上打开任务点"恢复任务"。

### 办法 B：Windows 11 的镜像网络模式（只依据文档，CrewDesk 上未实测）

Windows 11 22H2 及以后，WSL 有镜像网络模式（mirrored），微软写明它能改善和 VPN 的兼容性。
Windows 10 上没有。CrewDesk 没有在这个模式下试过，下面全部来自微软文档：
[使用 WSL 访问网络应用程序](https://learn.microsoft.com/zh-cn/windows/wsl/networking)、
[WSL 中的高级设置配置](https://learn.microsoft.com/zh-cn/windows/wsl/wsl-config)。

1. 在 Windows 上新建或编辑 `%UserProfile%\.wslconfig`（默认没有这个文件）：

   ```ini
   [wsl2]
   networkingMode=mirrored
   ```

2. 重启 WSL 让设置生效：

   ```powershell
   # Windows PowerShell
   wsl --shutdown
   ```

镜像模式下 Windows 和 WSL 用 `localhost`（`127.0.0.1`）互相访问，`localhostForwarding`
设置不再起作用。wsl-vpnkit 的 README 建议先试 `.wslconfig` 里的这些选项，不管用再用
wsl-vpnkit。建议一次只试一种办法，这样知道是哪一种起了作用。

### 开着 VPN 时从 Windows 打开页面

`crewdesk serve` 在 WSL 里运行，只监听 `127.0.0.1`。Windows 的浏览器经 WSL 的 localhost
转发访问它，地址是 `http://localhost:8787`（Windows 启动器打开的就是这个地址）。**实测**：WSL
里只监听 `127.0.0.1:8787` 的服务，从 Windows 用 `localhost` 和 `127.0.0.1` 都连得上；在
Windows 10 上实测桌面快捷方式时（见[第 3 节](#3-windows-启动器和桌面快捷方式)），开着 VPN、
同时运行 wsl-vpnkit 也连得上。**未验证**：别的环境里 VPN 会不会让这个转发断掉。启动器按"可能
会"处理，有两条提示写了这种可能（见 [3.5](#35-启动器的提示和处理办法)）。

想分清问题出在哪，从两边分别取一下页面（取页面不要令牌）：

```bash
# WSL bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/
```

```powershell
# Windows PowerShell
curl.exe -s -o NUL -w "%{http_code}`n" http://localhost:8787/
```

WSL 里是 `200`、Windows 上没有回应，说明服务没问题，是转发不通。先停掉服务（启动器的
`-Stop`，实在不行用 `wsl --shutdown`），再重新启动。开着 VPN 时反复出现的话，文档里的另一条
路是镜像网络模式（CrewDesk 上未实测）。

## 2. 项目放在 WSL 自己的文件系统里

CrewDesk 要操作的项目放在 WSL 自己的文件系统里，比如 `~/projects/<项目>`，不要放在
`/mnt/c/...` 下。

- **速度（实测）**：每个可能改文件的步骤前后，CrewDesk 都给项目文件夹记一个快照。约 3000 个
  文件时，WSL 文件系统上一个快照约 0.1 秒，`/mnt/c` 下约 36 秒，所以在那里每个这样的步骤
  要多等一分钟以上。微软的[跨文件系统工作](https://learn.microsoft.com/zh-cn/windows/wsl/filesystems)
  也建议为了速度把文件放在 WSL 文件系统里。
- **文件权限位（实测）**：在 `/mnt/c` 下 `git init` 会设 `core.fileMode=false`，因为那里的
  文件全都显示为可执行。CrewDesk 和 git 一样按 `core.fileMode` 处理，所以快照是对的；但别的
  依赖 Linux 权限位的东西在那里表现不同。
- **沙箱**：CrewDesk 自己的 bubblewrap 盒子（dsh 和 codex 用它）把整个 `/mnt` 和家目录一起
  藏起来，只把项目文件夹和工具自己的状态、程序文件绑回来，所以按代码，`/mnt/c` 下的项目处理
  方式一样。其他工具自己的
  沙箱怎么对待 Windows 盘上的项目，**未验证**。另外，`/mnt/c` 下的文件同时也是普通的
  Windows 文件：成员工作时，Windows 上的程序（编辑器、同步工具、杀毒软件）也能改它们，
  这不受 WSL 里任何东西的约束。

搬项目：在 WSL 里重新克隆一份，或者复制过去：

```bash
# WSL bash
mkdir -p ~/projects
cp -r /mnt/c/<项目路径> ~/projects/
```

从 Windows（资源管理器、编辑器）访问 WSL 里的文件，用
`\\wsl.localhost\<发行版名>\home\<用户名>\projects\<项目>`；较老的 WSL 用
`\\wsl$\<发行版名>\...`。发行版名可以在 PowerShell 里用 `wsl -l -v` 查。

## 3. Windows 启动器和桌面快捷方式

**在 Windows 10 + WSL2 上实测过**，浏览器用的是 Chrome 和 Edge。CrewDesk 0.1.0 的 wheel
用 `pipx` 装在 Ubuntu 24.04（Python 3.10）里，这台机器的 WSL 默认发行版是另一个。实测通过的：

- `crewdesk install-shortcut` 生成了两个快捷方式，图标正常。快捷方式的"目标 + 参数"分别是 205
  和 211 个字符，在 Windows 对快捷方式的长度限制之内。
- 双击桌面快捷方式能启动服务，不留终端窗口；页面在浏览器的独立应用窗口里打开，任务栏上单独一个
  图标。
- WSL 的默认发行版不是装了 CrewDesk 的那个时，快捷方式照常工作：快捷方式里写明了发行版。
- 网页侧栏的"停止服务"能停掉服务，之后页面显示服务已停止。`Stop` 快捷方式也能停掉服务，并弹出
  中英双语的已停止提示；仍开着的页面无需手动刷新，顶部会自动弹出"连不上本机服务"的黄色横幅
  （不会切到整页的"服务已停止"）。
- 停止后，令牌文件 `serve-<端口>.token` 和 pid 文件都被删掉，端口已释放；`serve.log` 里没有令牌。
- 开着 VPN（同时运行 wsl-vpnkit）时，从 Windows 能连上 WSL 里的服务。

实测中看到的行为：服务已经在运行时再双击桌面快捷方式，会再开一个同样的窗口，不会切回已经开着
的那个；两个窗口都能用。

目前**未验证**的：端口被"不是这个启动器起的另一个 CrewDesk"占用时的提示（"端口 … 上已经有一个
CrewDesk 在运行"那条）；没装 Chrome 和 Edge、退回默认浏览器的情况；Windows 11；用
`uv tool install` 装的 CrewDesk 配快捷方式（读代码判断可行）。本节写到这些地方时是按代码描述的。

### 3.1 前提

- WSL2 和一个 Linux 发行版（这里以 Ubuntu 24.04 为例）。
- CrewDesk 装在这个发行版里，登录 shell 能找到 `crewdesk` 命令（提示找不到时，见
  [在 WSL 里运行 `crewdesk` 提示 not found](#在-wsl-里运行-crewdesk-提示-not-found)）：

  ```bash
  # WSL bash
  pipx install crewdesk
  crewdesk --version
  ```

- 成员用的工具装在同一个发行版里并已登录（`crewdesk check` 会列出来）。
- 可选：Windows 上有 Chrome 或 Edge，用来开独立窗口。

### 3.2 `crewdesk install-shortcut`

在 WSL 里、装了 CrewDesk 的那个发行版里运行：

```bash
# WSL bash
crewdesk install-shortcut --dry-run   # 只打印要做什么，不写任何文件
crewdesk install-shortcut             # 真的做
crewdesk install-shortcut --port 8790 # 快捷方式用别的端口
```

它写的东西：

| 文件 | 位置 |
|---|---|
| `crewdesk-launcher.ps1`、`crewdesk-wsl.sh`（启动器） | `%LOCALAPPDATA%\crewdesk\` |
| `crewdesk.ico`（图标） | `%LOCALAPPDATA%\crewdesk\` |
| `CrewDesk.lnk`（启动） | Windows 桌面 |
| `Stop CrewDesk.lnk`（停止） | `%LOCALAPPDATA%\crewdesk\` |

两个快捷方式运行的都是 `powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle
Hidden -File "...\crewdesk-launcher.ps1" -Distro <发行版名>`，端口不是 8787 时加 `-Port`，
停止的那个另加 `-Stop`。发行版就是你运行这条命令的那个。CrewDesk 从源码文件夹运行、又没有装
`crewdesk` 命令时，快捷方式里会带上 `-Source <那个文件夹>`。

再运行一次 `install-shortcut` 会覆盖两个快捷方式，包括你手动加的参数。

### 3.3 启动器参数

全部参数，以 `crewdesk-launcher.ps1` 为准：

| 参数 | 含义 | 默认 |
|---|---|---|
| `-Distro <名字>` | 用哪个 WSL 发行版 | WSL 的默认发行版（快捷方式里总会写上） |
| `-Port <n>` | 端口，1 到 65535 | 8787 |
| `-CrewdeskHome <路径>` | CrewDesk 的数据文件夹，写 WSL 里的路径；`serve.log` 也放在这里。相对路径从 WSL 的家目录算起 | `$CREWDESK_HOME`，没有就是 `~/.crewdesk` |
| `-Browser auto\|chrome\|edge\|default` | `auto`：先找 Chrome，再找 Edge，都没有就用默认浏览器 | `auto` |
| `-NoBrowser` | 什么都不打开，在启动器的控制台里打印地址（带令牌） | 关 |
| `-Stop` | 停掉这个启动器在这个端口上起的服务，什么都不打开 | 关 |
| `-WaitSeconds <n>` | 等服务答话等多久，1 到 600 | 30 |
| `-Source <文件夹>` | CrewDesk 源码文件夹（Windows 或 WSL 路径），WSL 里没有 `crewdesk` 命令时用 `python3 -m crewdesk` 运行它 | 无 |
| `-UseSource` | WSL 里有 `crewdesk` 命令也用源码文件夹；要配合 `-Source` | 关 |

给桌面快捷方式加参数：右键 `CrewDesk.lnk`，选**属性**，在**目标**一栏的末尾、现有的
`-Distro <发行版名>` 后面加上。比如总用 Edge、多等一会：

```text
... -File "<...>\crewdesk-launcher.ps1" -Distro Ubuntu-24.04 -Browser edge -WaitSeconds 60
```

在这里改了 `-Port` 的话，`Stop CrewDesk.lnk` 也要一起改（或者重新运行
`crewdesk install-shortcut --port <n>`，两个都会写好）。

也可以在 PowerShell 窗口里直接运行启动器，想看它的输出时方便：

```powershell
# Windows PowerShell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\crewdesk\crewdesk-launcher.ps1" -Distro Ubuntu-24.04 -NoBrowser
```

源码目录里的 `scripts\windows\crewdesk-web.cmd` 运行的是同一个启动器，参数原样传过去。

### 3.4 日志

启动器起的服务没有窗口，输出写进 WSL 里 CrewDesk 数据文件夹的 `serve.log`：默认是
`~/.crewdesk/serve.log`，设了 `CREWDESK_HOME` 或 `-CrewdeskHome` 就在那个文件夹里。每次启动
把上一份改名为 `serve.log.1`，所以保留一份旧日志。日志只有你自己的用户能读。

日志里没有令牌：服务从不打印启动器交给它的令牌，启动器的两个脚本也从不写令牌或带令牌的地址。
但日志里有你的路径（项目文件夹、运行的命令）。

```bash
# WSL bash
tail -n 50 ~/.crewdesk/serve.log
```

从 Windows 看，同一个文件在 `\\wsl.localhost\<发行版名>\home\<用户名>\.crewdesk\serve.log`。
启动器的出错提示会给出日志位置，WSL 路径和 `\\wsl$\...` 路径各一个。

### 3.5 启动器的提示和处理办法

每种失败都弹一个消息框，中英文各一段。下面是中文原文的开头、意思和处理办法：

| 提示（开头） | 意思 | 怎么办 |
|---|---|---|
| "找不到 wsl.exe。" | 没装 WSL。 | 安装 WSL2。 |
| "启动器旁边缺少 crewdesk-wsl.sh" | 启动器的两个文件不在一起了。 | 在 WSL 里重新运行 `crewdesk install-shortcut`。 |
| "-UseSource 需要 -Source" | 给了 `-UseSource`，没给源码文件夹。 | 加上 `-Source <文件夹>`，或者去掉 `-UseSource`。 |
| "WSL 没能运行启动脚本（发行版：……）" | `-Distro` 写的发行版不存在，或者 WSL 没装好。 | 在 PowerShell 里 `wsl -l -v`；`-Distro` 写装了 CrewDesk 的那个（或者在那个发行版里重新运行 `install-shortcut`）。 |
| "在 WSL（……）里找不到 crewdesk 命令" | 那个发行版的登录 shell 找不到 `crewdesk`，也没有源码文件夹可用。 | 在那个发行版里 `pipx install crewdesk`（用 `bash -lc 'command -v crewdesk'` 检查），或者加 `-Source`。 |
| "端口 8787 被别的程序占用。" | 端口上答话的不是 CrewDesk。 | 关掉那个程序，或者用 `-Port` 换端口（两个快捷方式都要改）。 |
| "端口 8787 上已经有一个 CrewDesk 在运行，但不是这个启动器起的" | 比如在终端里用 `crewdesk serve` 起的，启动器没有它的令牌。 | 打开那个终端里打印的地址；或者停掉它（在它的终端里按 Ctrl-C，或者在它的页面上点"停止服务"）再启动。启动器的 `-Stop` 只停启动器自己起的服务。 |
| "WSL 里这个启动器起的 CrewDesk 还在运行（端口 8787），但从 Windows 连不上它" | 服务在 WSL 里活着，但 Windows 访问 `localhost` 没有回应。VPN 让 WSL 的端口转发断开是一种可能。 | 用 `-Stop`（或 `Stop CrewDesk.lnk`）停掉它，或者在 PowerShell 里 `wsl --shutdown`，再启动。见[开着 VPN 时从 Windows 打开页面](#开着-vpn-时从-windows-打开页面)。 |
| "CrewDesk 没能启动"，并说"端口 8787 被占用。" | 服务没能监听这个端口。 | 同上面的端口被占。 |
| "CrewDesk 没能启动"，并说"WSL 里找不到 CrewDesk。" | 同上面的找不到 crewdesk 命令。 | 同上。 |
| "CrewDesk 没能启动"，并说"crewdesk serve 启动后就退出了。" | 服务一起来就退出了。 | 看提示里附的日志末尾，或者看 `serve.log`。 |
| "CrewDesk 没能启动"，并说"crewdesk serve 在 30 秒内没有从 http://localhost:8787 或 http://127.0.0.1:8787 答话，已经停掉它。" | 要么服务起得慢，要么它起来了但 Windows 连不上（比如 VPN）。启动器已绕过 Windows 系统代理，并依次探测 `localhost` 与 `127.0.0.1`；弹窗末尾会附上最后一次探测错误（不含令牌）。 | 加 `-WaitSeconds 60` 再试。日志里显示服务已经在监听的话，结合弹窗里的探测错误按上面的转发问题处理。 |
| "停止 CrewDesk 没有成功" | `-Stop` 让服务停下，约 70 秒后它还在运行。 | 再试一次 `-Stop`；实在不行用 `wsl --shutdown`（见下）。 |
| "CrewDesk 启动器出错" | 启动器里出了意料之外的错。 | 提示里有错误原文和日志位置。 |

其中"不是这个启动器起的 CrewDesk"那条提示还没有在实测中出现过，表里按代码写。

### 3.6 停止服务的几种方式

- **页面**：侧栏底部的"停止服务"。正在工作的任务会被安全地打断（停在当前这一步，日志完整
  保留），下次启动后可以恢复任务。在 Windows 10 上**实测**过：之后页面显示服务已停止。
- **`Stop CrewDesk.lnk`**（在 `%LOCALAPPDATA%\crewdesk\` 里），或者带 `-Stop` 运行启动器。它给
  服务发和 Ctrl-C 一样的信号；服务最多等 60 秒让正在工作的任务放手。它只停这个启动器起的服务
  （靠数据文件夹里的 `serve-<端口>.pid` 找到它）。在 Windows 10 上**实测**过：服务停下后弹出
  中英双语的提示，之后令牌文件和 pid 文件都被删掉、端口已释放；仍开着的页面无需手动刷新，顶部
  自动弹出"连不上本机服务"黄色横幅。
- **Ctrl-C**：在终端里用 `crewdesk serve` 起的服务，在那个终端里按。
- **`wsl --shutdown`**（PowerShell 里），最后的办法。它停掉整个 WSL，里面所有发行版和程序都停
  （wsl-vpnkit 也停，直到它再起来）。正在工作的成员被直接杀掉，不是正常打断。CrewDesk 的状态
  都在任务日志里，按设计崩溃后也能接着跑，所以之后恢复那个任务即可；这种情况没有专门测过。

`crewdesk stop <任务 id>` 是另一回事：它结束一个在等待或被打断的任务，服务照常运行。

### 3.7 浏览器窗口

启动器找到 Chrome（或 Edge）时，用 `--app=<地址>` 打开页面，这是没有标签栏和地址栏的窗口，
并带 `--user-data-dir=%LOCALAPPDATA%\crewdesk\browser-profile\<chrome|edge>`。这个单独的配置
让窗口和你平时的浏览器窗口分开，在任务栏上有自己的按钮；也意味着这个窗口里没有你平时的扩展、
书签和登录状态。用 `-Browser default`，或者两种浏览器都找不到时，页面在默认浏览器里打开（没装
Chrome 和 Edge 的情况**未验证**）。

启动器起的服务已经在运行时再双击快捷方式，不会再起一个服务。Chrome 或 Edge 的独立应用窗口模式下，
启动器现在会按专属浏览器目录（默认端口 `8787` 沿用 `browser-profile\<浏览器>`，其他端口用
`browser-profile\<浏览器>-<端口>`）查找已打开的窗口，找到就还原并置前，找不到（例如窗口已关）
才新开窗口（已通过 PowerShell 函数级单测，真实桌面 Chrome/Edge 切窗效果**尚未实测**）。
`-Browser default` 仍按原行为打开。

### 3.8 安全说明

- 服务只监听 `127.0.0.1`。每个请求的 Host 必须是 `127.0.0.1:<端口>` 或 `localhost:<端口>`；
  每个 API 请求都要带本次启动的令牌，会改状态的请求还必须来自这个页面本身。
- 每次启动生成新的随机令牌。在终端里启动时令牌不落盘：只在服务进程的内存里，并在要打开的地址
  里打印一次。
- Windows 隐藏启动器是例外。为了让再次双击能复用正在运行的服务，它把本次令牌存在
  `%LOCALAPPDATA%\crewdesk\serve-<端口>.token`，在你自己的用户目录里。服务停下时删掉这个文件
  （页面的停止按钮、Ctrl-C、出错退出、`-Stop`）。服务被杀或断电时文件会留下；下次启动时发现
  令牌已经不能用，就把它删掉。只删就在这个文件夹里、名字正是这种格式的普通文件。
- `--app=<地址>` 会让本次令牌出现在浏览器进程的命令行参数里（地址的 `#token=` 后面）。本机同一
  Windows 用户下的其他进程能读到进程的命令行。这个令牌只在本次启动、只在本机有效。
- `serve.log` 里没有令牌（见 [3.4](#34-日志)）。

## 4. 在 Orca 的终端里使用 CrewDesk

[Orca](https://github.com/stablyai/orca) 是独立的第三方桌面应用（MIT 许可），可以同时运行多个
编码 CLI。CrewDesk 不依赖它，也不包含它的代码。

两者可以这样配合：

- **可以**：在 Orca 里的终端运行 CrewDesk 自己的命令，和在别的终端里一样：`crewdesk run
  "..."`、`crewdesk resume <任务 id>`、`crewdesk serve`、`crewdesk check`。成员由 CrewDesk 自己
  启动，按每次派工允许的档位，受它的守卫规则约束。
- **不要**：让 Orca 直接启动 CrewDesk 的成员 CLI 来做 CrewDesk 任务里的活。这样启动的成员绕过了
  CrewDesk 的调度、档位和守卫，它做的事也不在任务日志里，不能逐步撤销。

对 Orca 某一个版本观察到的情况（它启动的成员默认有什么权限、遥测开关、它写的钩子等）记在
[CLI-NOTES-zh.md](CLI-NOTES-zh.md)；以后的版本可能不同。

Orca 写的状态钩子对 CrewDesk 的影响：Orca 第一次启动时会往它支持的各家 CLI 的用户设置里写状态
钩子。CrewDesk 启动 Claude Code 时带 `--restricted` 并关掉钩子，启动 Codex 时带
`--ignore-user-config`，这两家不读用户设置；别的 CLI 被 CrewDesk 启动时仍可能读自己的用户设置。
这些钩子对 CrewDesk 的任务有没有影响，未验证。

## 5. 其他常见问题

### 在 WSL 里运行 `crewdesk` 提示 not found

先确认进的是哪个发行版。`wsl` 不带参数进入的是 WSL 的默认发行版，不一定是装了 CrewDesk 的那个：
可能是 `docker-desktop` 之类，提示符是 `#`、shell 是 `sh`。用 `wsl -l -v` 看发行版列表，再用
`wsl -d <发行版名>` 进入装了 CrewDesk 的那个：

```powershell
# Windows PowerShell
wsl -l -v
wsl -d <发行版名>    # 例如：wsl -d Ubuntu-24.04
```

在那个发行版里仍然找不到时，确认 `~/.local/bin`（pipx 把命令放在这里）在 `PATH` 里：运行
`pipx ensurepath`，然后重开终端。

```bash
# WSL bash
pipx ensurepath
```

桌面快捷方式不受默认发行版影响：它用 `-Distro` 写明了自己用哪个发行版。

### 升级或重装 CrewDesk

- **升级或重装前请先停止正在运行的 CrewDesk 服务**（网页侧栏点"停止服务"、双击 `Stop CrewDesk.lnk`，
  或在终端按 Ctrl-C）。**实测**：如果旧版服务进程（例如跑在较早 Python 版本上）没停就直接用
  `pipx` 重装，旧进程在读取被替换的静态文件时会失败。现在服务端会检测静态资源缺失或磁盘版本变化
  （静态路由返回中英双语 HTTP 503 提示页而非 `FileNotFoundError`，已打开的网页顶部会弹警告横幅，
  Windows 启动器复用旧服务时也会弹窗提示先停掉旧服务再重启，已由单元测试覆盖，尚未跨真实 `pipx`
  升级复测）。先停掉旧服务再重新打开即可恢复正常。
- **`pipx` 报 `this record has no preinstall history`**：**实测**在旧的 pipx 虚拟环境上运行
  `uvx pipx install --force` 时会遇到。先卸载再重新安装即可：

  ```bash
  # WSL bash
  pipx uninstall crewdesk
  pipx install crewdesk
  ```
- **重跑 `crewdesk install-shortcut` 后 Windows 桌面快捷方式仍显示旧图标**：
  Windows 资源管理器会按文件路径（`%LOCALAPPDATA%\crewdesk\crewdesk.ico`）缓存快捷方式图标。
  按 F5 刷新桌面；如果仍未更新，在任务管理器里右键"Windows 资源管理器"选择"重新启动"即可刷新缓存。
  （如果桌面上还留着指向源码目录的旧 `crewdesk (WSL).lnk`，请确认看的是 `CrewDesk.lnk`。）

### `crewdesk check` 显示 "signed in: NO"（网页上"已登录"为"否"）

在 CrewDesk 运行的同一个环境里，自己在终端里登录那个工具（WSL 和 Windows 的登录互不通用；
用 Windows 启动器的话，从开始菜单打开 Ubuntu 或你装的发行版，或在 PowerShell 里运行
`wsl -d 发行版名`，在它的终端里运行）。CrewDesk
从不经手登录、密码和密钥：它只启动你自己安装并登录的官方工具。`crewdesk check` 会在这个成员
下面多打印一行登录提示；网页的成员检查表在这个成员下面显示同样的命令（可以复制）和"重新检查"
按钮，首页顶部还有一条"有成员未登录"的提示，列出没登录的成员的名字（点"知道了"后，未登录的
工具名单不变就不再提示）。
网页只显示命令，不替你运行，也不显示登出命令。

各工具的登录命令。其中 **`codex login --device-auth` 已在 WSL2 上实测通过**（未在 ChatGPT 的安全
设置里开启设备码登录时会报 `403 Forbidden`，开启后登录成功）；其余命令（`codex login`、
`claude auth login`、`agy login --no-browser`）**尚未实测**，来自工具自己的帮助或厂商文档。
登录过程中工具要你做什么（打开网址、输入码、粘贴授权码），以它自己的提示为准。

| 工具 | 命令 | 来源 |
|---|---|---|
| Claude Code（`claude-cli`） | `claude auth login` | 工具帮助、厂商文档；未实测 |
| Antigravity CLI（`agy-cli`） | `agy login --no-browser`（打印登录网址，要你把授权码粘贴回终端；WSL 里通常没有浏览器） | 工具帮助；未实测 |
| Codex CLI（`codex-cli`） | `codex login --device-auth`（显示网址和一次性码，在浏览器里输入）。需先在 ChatGPT 的安全设置里开启设备码登录（否则报 `403 Forbidden`）；退路：`codex login` | `codex login --device-auth`：WSL2 **实测**；`codex login`：工具帮助、厂商文档；未实测 |

按 API key 的成员（`dsh-cli`、`openai-compatible`）没有登录命令，key 从设置里写明的环境变量
（`key_env`，没改过时 `dsh-cli` 是 `DEEPSEEK_API_KEY`）读取。网页显示的是你设置里实际的变量名。
步骤：

1. 把 `export 变量名=你的key` 这一行写进 `~/.profile`（有 `~/.bash_profile` 或 `~/.bash_login`
   时写进那个文件，见下面的注意）。
2. 对你写入的那个文件执行 `chmod 600`，只让自己能读：写进 `~/.profile` 时是
   `chmod 600 ~/.profile`；写进的是 `~/.bash_profile` 或 `~/.bash_login` 时，把文件名换成那个
   文件。不要把这个文件提交到 git，也不要同步到别处。
3. 在网页左边点"停止服务"，再重新打开 CrewDesk。服务只在启动时读环境变量，改了 `~/.profile`
   之后不重启是读不到的。

两点注意（**未验证**：按 bash 的规则推断，没有在本机试过）：如果有 `~/.bash_profile` 或
`~/.bash_login`，bash 登录时只读其中一个而不读 `~/.profile`，要写进那个文件；自己在终端里运行
`crewdesk serve` 的，要开一个新终端再启动。

"signed in: unknown"（网页上显示"看不出来是否已登录，可照常使用"）表示 CrewDesk 从工具那里
看不出来，这样的成员照常使用。

### "is not inside a git repository"

任务需要 git 仓库：每个可能改文件的步骤前，CrewDesk 把项目文件夹记进 `refs/crewdesk/` 下的隐藏
引用（不动你的分支、暂存区和提交），这样每一步都能查看、能撤销。`crewdesk run` 会问
`Run git init in <文件夹> now? [y/N]`，只有回答 `y` 才执行；页面上用对话框问同样的事。如果上层
文件夹里有一个 CrewDesk 认不出是仓库的 `.git`，它不会提议 `git init`，要你自己修好或删掉那个
`.git`。

### 错误种类

成员的某一步失败时，CrewDesk 按错误文字分类（尽力而为）：

| 种类 | 意思 | 怎么办 |
|---|---|---|
| `network` | 工具连不上模型的服务器。 | 检查网络；WSL 里开着 VPN 的话见[第 1 节](#1-全隧道-vpn-下-wsl-断网)。 |
| `auth` | 工具没登录，或者登录过期了。 | 在终端里重新登录这个工具。 |
| `quota` | 额度或速率限制用完了。 | 等一会儿再恢复任务，或者把活交给别的成员。 |
| `denied` | 工具拒绝了这个档位下需要批准的操作。 | 换个说法重新派（不要那个操作），或者交给允许这样做的成员或档位。 |
| `other` | 其他。 | 看错误信息和任务日志（`crewdesk show <任务 id>`）。 |

### "bubblewrap (bwrap) is not installed"

有些成员（dsh、codex）总是在 CrewDesk 的 bubblewrap 盒子里运行，没有 bubblewrap 时 CrewDesk
拒绝运行它们。装上这个包：

```bash
# WSL bash（Ubuntu）
sudo apt install bubblewrap
```

### "the project contains a .codex folder"

CrewDesk 不在含有 `.codex` 文件夹的项目里启动 Codex：Codex 可能从里面加载项目自己的设置或钩子，
CrewDesk 没检查过它们。先看看里面是什么：是你自己的 Codex 配置，就把这一步交给别的成员，或者把
`.codex` 挪到项目外再用 Codex；不需要就删掉。报错是 "the project contains a .codex file" 或
"... a .codex symbolic link"（哪怕链接指向的位置不存在）时同理：项目里只要有名叫 `.codex` 的东西，
CrewDesk 就不启动 Codex。

空的 `.codex` 不算。Codex 在 run 档执行命令时会在项目里临时建空的 `.codex`、`.agents`、`.aws`，
被打断时会留下，CrewDesk 会自己删掉（只删空的，见
[CLI 说明](CLI-NOTES-zh.md#被打断时留下的空文件夹)）。如果报错说的是 "the project contains an
empty .codex folder ... CrewDesk did not remove it"，"did not remove it" 后面的原因说明是三种情况
中的哪一种：另一个 CrewDesk 任务的 Codex 正在这个项目里跑；这个文件系统不支持文件锁（或者打不开项目
文件夹）；删不掉（权限不够，或者它是挂载点）。确认没有 Codex 在跑之后，用报错里给的 `rmdir` 命令删掉
（第三种情况要用 `sudo` 或先卸载）再试。

### "port 8787 on 127.0.0.1 is already in use"

端口被另一个 `crewdesk serve`（可能是启动器起的）或别的程序占着。停掉它，或者用
`crewdesk serve --port <n>` 换一个端口。CrewDesk 从不自己换端口。
