<div align="center">

<img src="assets/logo.png" alt="SSHNet Share" width="120" height="120" />

# SSHNet Share

**用受管理的 SSH 反向隧道，把本机代理端点带到远端 SSH 服务器的 Windows 桌面客户端。**

[![License: PolyForm NC 1.0.0](https://img.shields.io/badge/license-PolyForm%20NC%201.0.0-blue.svg)](LICENSE)
[![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D6.svg?logo=windows&logoColor=white)](#平台支持)
[![Version: v0.1.6](https://img.shields.io/badge/version-v0.1.6-blue.svg)](docs/stability-0.1.6.md)

[![Tauri 2](https://img.shields.io/badge/Tauri-2-FFC131.svg?logo=tauri&logoColor=white)](https://tauri.app)
[![React 19](https://img.shields.io/badge/React-19-61DAFB.svg?logo=react&logoColor=white)](https://react.dev)
[![Rust 2021](https://img.shields.io/badge/Rust-2021-DEA584.svg?logo=rust&logoColor=white)](https://www.rust-lang.org)

[English](README.md) · **简体中文**

<sub><a href="https://github.com/superheroYu/sshnet-share/releases/latest"><b>下载已发布版本</b></a> · <a href="#界面截图">界面截图</a> · <a href="#功能">功能</a> · <a href="#架构概览">架构</a> · <a href="#开发">开发</a> · <a href="#文档">文档</a></sub>

</div>

---

SSHNet Share 是一个 Windows 桌面客户端，用受管理的 SSH 反向隧道把一个或多个本机代理端点带到远端服务器环境，让服务器上的命令行、开发工具和服务进程可以按需使用不同的本机网络出口，而不需要在服务器上部署代理服务。

<table>
  <tr>
    <td width="170"><b>当前源码版本</b></td>
    <td><code>v0.1.6</code> &mdash; 稳定版 · <a href="docs/stability-0.1.6.md">发布检查</a></td>
  </tr>
  <tr>
    <td><b>仓库地址</b></td>
    <td><a href="https://github.com/superheroYu/sshnet-share">github.com/superheroYu/sshnet-share</a></td>
  </tr>
  <tr>
    <td><b>许可证</b></td>
    <td>采用 <a href="LICENSE">PolyForm Noncommercial License 1.0.0</a> 以 source-available 方式公开源码，允许非商业使用；商业使用需要获得 superheroYu 的单独授权 &mdash; 请通过 <a href="https://github.com/superheroYu/sshnet-share/issues">issue</a> 联系。</td>
  </tr>
</table>

## 亮点

- **多配置反向隧道** &mdash; 让不同本机代理同时经由一台或多台 SSH 服务器路由。
- **Windows 原生信任链** &mdash; 使用 Windows OpenSSH、Credential Manager 和应用专属 `known_hosts` 管理 Host Key。
- **完整可观测性** &mdash; 支持筛选的日志、运行状态、通知历史和脱敏诊断导出。
- **托盘优先的桌面体验** &mdash; 浅色 / 深色主题、可选静默自启，以及签名的 Tauri updater 流程。

---

## 界面截图

### 配置列表

![配置列表页面，展示多个 SSH 反向隧道配置](assets/screenshots/profiles_zh.png)

### 运行视图

| 活动连接 | 日志 |
|:---:|:---:|
| ![活动连接页面，展示运行中的隧道](assets/screenshots/connections_zh.png) | ![日志页面，展示筛选和导出控件](assets/screenshots/logs_zh.png) |

## 平台支持

SSHNet Share `v0.1.6` 桌面客户端**仅支持 Windows**。当前的安装包、更新器流程、凭据存储和 OpenSSH 行为检查都面向 Windows 桌面环境。

## 技术栈

| 层 | 组件 |
|:---|:---|
| **桌面外壳** | Tauri 2 &mdash; Rust 后端 + WebView 前端 |
| **前端** | React 19 · TypeScript · Vite · lucide-react |
| **后端** | Rust 2021 · serde / serde_json · zeroize · windows-sys · zip |
| **Windows 集成** | OpenSSH Client · Credential Manager · 系统托盘 · 开机自启动 · 通知 · 文件对话框 · 单实例 · 更新器 |
| **打包发布** | Tauri NSIS 安装包 · 签名 updater 产物 · GitHub Releases |
| **验证方式** | Rust 单元测试 · Playwright E2E · TypeScript build · clippy |

## 架构概览

- **React UI** 负责桌面体验：配置管理、活动连接、日志、设置、通知、诊断和面向发布的文案。
- **Rust 后端** 负责系统相关能力：配置校验与存储、凭据引用、OpenSSH 参数构造、Host Key 信任、隧道生命周期、进程清理、日志、诊断和更新检查。
- **每个配置** 负责一个本机代理端点和一个远端 loopback 端口。运行多个配置即可实现多端口、多代理端点的路由，覆盖不同本地代理、远端端口或 SSH 服务器。
- **每条隧道** 使用独立的 Windows OpenSSH 子进程和应用专属 `known_hosts`。标准模式用 `ssh.exe -N -T -R` 转发。自动释放模式通过 `ssh.exe -T` 运行临时 Python 助手，用 SSH 会话的标准输入和输出传送 TCP 数据及心跳。
- **前后端** 通过 Tauri commands 和 events 通信。状态变化和日志会推送到 UI，让长期运行的隧道无需打开 shell 也能被观察。
- **用户数据** 默认保留在本地。配置、日志、known hosts、启动偏好和诊断 ZIP 存放在应用数据 / 日志目录下；诊断数据需要用户手动导出，并在分享前进行脱敏。

## 技术架构图

### 整体组件关系

```mermaid
flowchart LR
  classDef user fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#78350f
  classDef ui fill:#dbeafe,stroke:#2563eb,stroke-width:2px,color:#1e3a8a
  classDef backend fill:#fed7aa,stroke:#ea580c,stroke-width:2px,color:#7c2d12
  classDef storage fill:#f3f4f6,stroke:#6b7280,stroke-width:1px,color:#374151
  classDef tunnel fill:#ede9fe,stroke:#7c3aed,stroke-width:2px,color:#4c1d95
  classDef remote fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#14532d

  User(["用户"]):::user

  subgraph LocalHost["本地 Windows 主机"]
    UI["React UI"]:::ui
    Backend["Rust 后端"]:::backend
    SSH["ssh.exe<br/>(Windows OpenSSH)"]:::tunnel
    LocalProxies(["本地代理端点<br/>127.0.0.1:本地端口"]):::tunnel
    Profiles[("配置 JSON")]:::storage
    Secrets[("Credential Manager")]:::storage
    KnownHosts[("known_hosts")]:::storage
    LogFiles[("日志文件")]:::storage
    Updater(["Tauri updater"]):::storage
  end

  subgraph RemoteHost["远端 SSH 主机"]
    Server["SSH 服务器"]:::remote
    RemoteApps(["远端 shell / 工具 / 服务"]):::remote
  end

  User --> UI
  UI -->|"Tauri commands"| Backend
  Backend -->|"events / logs"| UI
  Backend --> Profiles
  Backend --> Secrets
  Backend --> KnownHosts
  Backend --> LogFiles
  Backend --> Updater
  Backend ==>|"启动并监控"| SSH
  SSH ==>|"SSH 会话"| Server
  RemoteApps -->|"127.0.0.1:远端端口"| Server
  Server -.->|"反向通道"| SSH
  SSH -->|"127.0.0.1:本地端口"| LocalProxies

  style LocalHost fill:#f8fafc,stroke:#94a3b8,stroke-dasharray:5 5,color:#475569
  style RemoteHost fill:#f8fafc,stroke:#94a3b8,stroke-dasharray:5 5,color:#475569
```

### 标准模式的启动和运行流程

```mermaid
sequenceDiagram
  autonumber
  participant UI as React UI
  participant Backend as Rust 后端
  participant SSH as ssh.exe
  participant Server as SSH 服务器
  participant Remote as 远端应用
  participant Proxy as 本地代理

  Note over UI,SSH: 启动
  UI->>Backend: 启动指定配置的隧道
  Backend->>Backend: 校验配置、路径、Host Key 和端口
  Backend->>SSH: 使用显式 argv 启动隐藏 ssh.exe
  SSH->>Server: 建立 SSH 会话和反向转发
  Backend-->>UI: 推送 connecting / running 状态事件

  Note over Remote,Proxy: 反向流量
  Remote->>Server: 连接服务器 loopback 远端端口
  Server->>SSH: 通过 SSH channel 转发流量
  SSH->>Backend: 连接本地回环中继
  Backend->>Proxy: 校验监听归属并连接代理

  Note over SSH,UI: 监控与生命周期
  SSH-->>Backend: stdout、stderr 和退出状态
  Backend-->>UI: 推送日志、失败、重连和停止状态
```

## 功能

**隧道管理**
- 多配置、多端口 SSH 反向隧道管理。
- 可为不同本地代理、远端端口、SSH 用户或 SSH 服务器建立独立配置。
- 可从 `~/.ssh/config` 填入服务器信息，应用运行时会跟随文件变化更新主机列表。
- 自动重连，并支持手动停止后取消重连。
- 活动连接页面，展示每条隧道的运行详情。

**认证与主机信任**
- 支持密钥、Windows OpenSSH `ssh-agent` 和密码认证。
- 可选将 SSH 密码保存到 Windows Credential Manager。
- 使用应用专属 `known_hosts` 进行 Host Key 扫描、信任和变更确认。

**可观测性**
- 完整日志页面，支持配置筛选、等级筛选、日期范围、预览、脱敏导出和日志存储大小查看。
- 配置页和连接页内置轻量运行日志条。
- 通知中心保留事件历史。
- 本地诊断 ZIP 导出，便于手动提交问题。

**桌面体验**
- 支持浅色 / 深色主题，并可跟随系统颜色模式。
- 支持可选开机自启动，并提供适合托盘常驻的开机静默启动模式。

**分发**
- Windows NSIS 安装包和 Tauri updater 流程。

## 按配置选择隧道模式

打开配置编辑器，在「常规」下选择「隧道模式」并保存。正在运行的配置需停止后再启动，新模式才会生效。不同配置可以同时使用不同模式。

| | 标准（默认） | 自动释放 |
|---|---|---|
| 远端要求 | 允许 OpenSSH 反向端口转发 | 允许非交互 SSH 命令，兼容 POSIX 引号的 shell，可运行 Python 3.8 或更高版本的 `python3` |
| 谁监听固定端口 | 服务器的 SSH 服务 | 以登录用户身份运行的临时助手，仅监听 `127.0.0.1` |
| Windows 突然掉线 | 由服务器检测并清理旧连接 | 最后一次有效心跳回复后约 60 秒，助手关闭自己持有的连接并退出 |
| 本机代理 | 只连接本配置指定的本机端口，启动时验证所选协议 | 只连接本配置指定的本机端口，启动时验证所选协议 |

旧配置默认保留标准模式。**自动释放无需 root 权限，无需修改服务器配置或安装常驻服务**。助手通过 SSH 命令在内存中运行，不创建脚本文件。服务器需要允许此用途且不能向命令标准输出插入额外文本。缺少运行条件时会提示错误，不会自动切回标准模式。

自动释放模式支持 HTTP 代理和 SOCKS5 的 TCP 连接，不提供 UDP 转发。每个配置最多同时承载 64 条活跃连接，另有 64 个有界等待位。持续满载时约等待 500 毫秒，检测到连接正在收尾时最多约 2 秒。超时或等待位用尽时关闭新连接。回环端口可能被同一服务器上的其他本机用户访问，请只在可信服务器上共享代理。

两种模式都只使用指定的代理端口。HTTP CONNECT 默认需要通过双向回环验证。遇到 502、503 或验证超时，应用会阻止共享，开启自动重连时保留恢复记录并退避重试。若提示代理未连到本机校验地址，请在代理软件中将 `127.0.0.1` 设为直连。若代理要求认证或禁止回环连接，请先自行核实端口，再为该配置开启「允许未验证的 HTTP 代理」。此例外与配置和目标绑定，选错端口可能将普通网页服务共享给服务器上的其他用户。使用代理的程序仍需自行提供代理凭据。

新连接会检查代理监听进程和监听创建时间。端口更换监听者时，即使之前允许未验证代理，运行中的隧道也会要求新监听者通过验证。若复验失败，应用将暂停这个例外配置的自动恢复，需自行核实后手动启动。托盘中的「启动全部」不算这种确认。标准模式通过本机回环中继完成检查，手工执行独立 SSH 命令没有这层保护。同一监听内部的行为变化无法据此识别。编辑后的设置在隧道重新启动时生效，若需立即撤销共享，请先停止隧道。

请确认服务器管理员允许通过 SSH 执行命令并共享代理。自动释放模式使用普通用户进程监听端口，不使用由 `AllowTcpForwarding` 管理的 SSH 原生转发。服务器的进程列表和审计记录中可能出现带 Base64 脚本的 `python3 -c` 命令。登录脚本应保持标准输出干净。

助手每约 10 秒发起一次心跳，仅接受当前连接上本次心跳的有效回复。若 SSH 通道正常关闭，助手会提前退出。若端口已被其他程序或旧版标准隧道占用，客户端不会抢占或结束远端进程。自动释放仅负责回收自己持有的端口，不保证服务器立即清理底层 SSH 连接。失联期间中断的请求需由使用代理的应用重试。

**自动释放和自动重连可分别使用。** 若希望网络恢复后重新监听原端口，请开启该配置的「自动重连」。自动释放模式可以在高级选项的「流量控制」中按配置选择稳定优先（每方向 256 KiB）、弱网保护（128 KiB）或高吞吐（1 MiB）。新配置和旧版升级都默认选用稳定优先。高吞吐适用于稳定的高延迟线路，突然降速时，心跳可能被已进入 SSH 的数据阻塞。1 MiB 数据在 8 KiB/s 下需要 128 秒才能排空，超过 60 秒租约。上述上限仅指传输中尚未确认的数据帧。详见[流量控制复核说明](docs/stability-0.1.5.md#flow-control)和[代理监听者复核说明](docs/stability-0.1.5.md#proxy-safety)。

## 断网或重启后恢复原端口

标准模式下，Windows 突然掉电、切换网络或长时间断网时，服务器可能收不到断开通知。旧 SSH 会话仍在监听原端口，新隧道就会收到 `remote port forwarding failed`。其他程序占用端口或服务器限制转发也可能出现同样的错误。

1. 在对应配置中开启 **自动重连**，使用密钥、可用的 SSH Agent 或已保存的密码。第一次使用新版时，手动启动要恢复的隧道。软件不会保留一次性密码用于重试。
2. 若希望登录 Windows 后自动恢复，另在设置中开启 **开机自启动**。应用每次启动都会恢复上次运行或等待重连的合格隧道。`resume.json` 只记录配置 ID，`resume-targets.json` 记录目标摘要。旧记录首次在新版启动时按当时的配置绑定；升级前请核对自动恢复的目标。手动停止、取消、删除、关闭自动重连或更改连接目标会清除相应的恢复记录。
3. 短暂断网后，原连接仍可用时会继续使用。若 SSH 断开、网络或本地代理尚未就绪，软件会重试。若目标端口无法监听，配置行会显示 **等待远端端口**。前 3 次按配置间隔重试，之后每次翻倍，最长 60 秒。已设置更长间隔的配置保持原值。默认间隔依次为 10、10、10、20、40、60 秒，此后每分钟重试一次，直到成功或取消。
4. 连接和认证时可以取消，其他配置可独立启动和停止。只有收到指定端口的监听确认后才显示已连接。认证前保留 180 秒无活动超时，自动释放模式检测到远端命令已发出后默认等待 30 秒（可在高级选项中设为 5–180 秒），若仍无有效启动回复，会结束该次尝试。连续三次助手失败时，通知中心会提示检查 Python、权限及日志。明确的认证失败、主机密钥校验失败或标准转发策略拒绝会停止重试。软件不会自动结束无关的远端进程或切换远端端口。
5. 自动释放模式首次遇到端口占用后的 60 秒内，端口重试保持配置间隔。恢复或重连中助手偶发启动失败时，保留恢复记录并退避重试。首次手动启动发现助手不可用时会显示具体错误。自动释放模式不会依据远端命令的错误输出删除 SSH 密码。若密码已变更，请手动清除旧密码再输入新密码。

Windows OpenSSH 建连时有时只返回 `ssh: connect to host … port 22: Unknown error`。软件会按网络故障处理。恢复上次隧道时，无法归类的 SSH 退出错误也会进入退避重试。开发者可运行[本机回环和桌面程序测试](docs/ssh-loopback.md)，复现端口冲突、断线及重新打开应用后的恢复。

**标准模式下可选的服务器端清理设置**

客户端的 `ServerAliveInterval` 只能帮助 Windows 发现连接失效。若服务器使用 OpenSSH，管理员可以在 `/etc/ssh/sshd_config` 末尾为隧道专用账号设置心跳。将 `sshnet_user` 替换为实际账号，注意该账号的其他 SSH 会话也会受到影响。

```sshconfig
Match User sshnet_user
    ClientAliveInterval 15
    ClientAliveCountMax 3
```

保留当前管理连接，用 `sudo sshd -t` 校验配置。可执行 `sudo sshd -T -C user=sshnet_user | grep '^clientalive'` 核对该账号的有效值。确认无误后按服务器的服务管理方式重新加载 SSH 服务，再建立新连接验证。按 [OpenSSH 手册](https://man.openbsd.org/sshd_config#ClientAliveCountMax)，新会话失联后通常约 45 秒会被断开，实际时间可能更长。

重新加载配置不会立即清理已存在的旧会话。若端口持续不可用，可在 Linux 服务器上用 `sudo ss -ltnp 'sport = :27890'` 查看监听者，将 27890 换为实际远端端口。先确认会话归属，并检查服务器是否允许反向转发。仅凭端口号无法判断会话是否失效。

## 安装

Windows 稳定版安装包可从 [GitHub Releases](https://github.com/superheroYu/sshnet-share/releases/latest) 下载。当前源码构建的是 `0.1.6`，稳定版更新通道指向最近一次正式发布。替换 `0.1.5` 前请先阅读[升级说明](docs/stability-0.1.6.md#upgrade-notes-for-015)。从 `0.1.4` 升级时，请先看[上一版的说明](docs/stability-0.1.5.md#upgrade-notes-for-014)。版本对应关系见[发布指南](docs/release.md#versioning)。

> [!WARNING]
> 早期版本不会进行 Windows 代码签名。Windows 可能显示 **Unknown Publisher** 或 **SmartScreen** 提示。请只安装从项目 Release 页面或维护者确认渠道下载的版本。

自动更新已接入 Tauri updater，更新检查地址为：

```text
https://github.com/superheroYu/sshnet-share/releases/latest/download/latest.json
```

## 反馈和诊断

> [!NOTE]
> SSHNet Share 不会自动上传遥测、分析数据、崩溃报告、日志或诊断数据。

提交问题时，可以在帮助面板中导出诊断 ZIP。ZIP 会保存在本地应用日志目录下，需要用户手动提交。它包含环境信息、配置摘要、日志存储信息和隐私安全的诊断日志；**不**包含真实主机名、用户名、配置名、私钥路径、密码、令牌或原始日志正文。

Bug 和反馈请提交到 <https://github.com/superheroYu/sshnet-share/issues>。

> [!IMPORTANT]
> 请不要在公开 issue 中粘贴私钥、密码、原始诊断包，或未脱敏的主机 / 用户信息。

## 开发

**前置要求**

- Node.js 和 npm
- Rust stable MSVC toolchain
- Microsoft C++ Build Tools
- Microsoft Edge WebView2 Runtime
- Windows OpenSSH Client

**安装依赖并启动桌面应用**

```powershell
npm install
npm run tauri dev
```

**运行验证**

```powershell
npm run build
npm run test:e2e
& $env:USERPROFILE\.cargo\bin\cargo.exe test --locked
& $env:USERPROFILE\.cargo\bin\cargo.exe clippy --all-targets --locked -- -D warnings
git diff --check
```

**本地构建 Windows 安装包**

请参考 [`docs/package-build.md`](docs/package-build.md)。文档中区分了两种构建方式：带签名 key 的 release-like updater 产物构建，以及通过临时配置关闭 updater artifacts 的本地安装 smoke build。

## 文档

| 文档 | 用途 |
|:---|:---|
| [`README.md`](README.md) | 英文 README |
| [`LICENSE`](LICENSE) | PolyForm Noncommercial License 1.0.0 和必要声明 |
| [`CHANGELOG.md`](CHANGELOG.md) | 发布记录 |
| [`SECURITY.md`](SECURITY.md) | 漏洞报告和诊断隐私政策 |
| [`docs/file-navigation.md`](docs/file-navigation.md) | 按功能定位代码入口 |
| [`docs/release.md`](docs/release.md) | 发布和更新器检查清单 |
| [`docs/dev-start.md`](docs/dev-start.md) | 不安装应用，直接从源码启动 |
| [`docs/package-build.md`](docs/package-build.md) | 本地 Windows 安装包构建教程 |
| [`docs/smoke-test.md`](docs/smoke-test.md) | 发布前有限 smoke test |
| [`docs/ssh-loopback.md`](docs/ssh-loopback.md) | 本机 SSH 恢复与桌面集成测试 |
| [`docs/auto-release.md`](docs/auto-release.md) | 自动释放与代理传输验证 |
| [`docs/stability-0.1.4.md`](docs/stability-0.1.4.md) | 0.1.4 稳定性复核 |
| [`docs/stability-0.1.5.md`](docs/stability-0.1.5.md) | 0.1.5 升级说明、流量控制、代理安全、已知限制与验证（英文） |
| [`docs/stability-0.1.6.md`](docs/stability-0.1.6.md) | 0.1.6 升级说明、SSH config、已知限制与验证（英文） |

---

<div align="center">
<sub>以 <a href="LICENSE">PolyForm Noncommercial License 1.0.0</a> 公开源码</sub>
</div>
