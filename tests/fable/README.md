# Fable 自动释放回归测试

这四个脚本改编自 Fable 提供的同名独立验证脚本。保留原来的复现场景，将观察性输出改为自动判定。任何检查失败都会返回非零退出码。请在项目根目录以普通用户运行。

所有监听和连接都使用 `127.0.0.1`。代理只响应固定的本地测试请求，不解析或连接请求中的目标主机。SSH 用例只使用临时目录内生成的密钥和主机记录。助手和应用都使用独立的临时工作目录。

**资源提示** 涉及高频连接重置的 `churn` 测试可能耗尽临时端口。请仅在专用隔离环境运行。启动 WSL 可能同时启动系统服务。

## 独立检查

助手脚本只需 Python 3.9 以上版本的标准库。Windows OpenSSH 检查需要 Windows 自带的 `ssh.exe`、Python 3.11 以上版本及 `asyncssh`、`pywin32`、`psutil`。以下命令使用 PowerShell。

```powershell
foreach ($mode in 'listener','churn','starve') {
    python.exe -I -B tests/fable/verify_helper.py $mode
    if ($LASTEXITCODE -ne 0) { throw "Windows $mode failed" }
    wsl.exe -d Ubuntu-22.04 --exec /usr/bin/python3 -I -B tests/fable/verify_helper.py $mode
    if ($LASTEXITCODE -ne 0) { throw "Linux $mode failed" }
}
wsl.exe -d Ubuntu-22.04 --exec /usr/bin/python3 -I -B tests/fable/verify_shell.py
if ($LASTEXITCODE -ne 0) { throw "Shell checks failed" }
python.exe -I -B tests/fable/verify_exit.py
if ($LASTEXITCODE -ne 0) { throw "OpenSSH exit checks failed" }
```

在 Linux 上可直接运行上述 `/usr/bin/python3` 命令。`verify_shell.py` 默认使用项目助手与 `/bin/dash`、`/bin/bash`，也接受位置参数 `助手路径 shell路径 ...`。`verify_helper.py` 可用 `--helper` 指定可信的本地助手副本。

| 检查 | 通过条件 | Windows 实测 | WSL Ubuntu 22.04 实测 |
|---|---|---|---|
| `listener` | 300 次 TCP 重置后，双向数据和 32 组连接级 G、流级 W 确认均正确 | 4.50 秒 | 1.47 秒 |
| `churn` | 阻塞标准输出，4 个并发任务共发起 6000 次重置，助手在租期内仍存活 | 14.97 秒 | 4.91 秒 |
| `starve` | 默认 `--streams 8 --rate 32768 --duration 120`，逐字节校验每路有效载荷，所有流首末有效数据的共同时间段至少 120 秒 | 120.02 秒，31.98 KiB/s，4,163,648 字节 | 120.29 秒，31.98 KiB/s，4,212,296 字节 |
| `verify_shell.py` | dash 和 bash 分别运行 17,640 字符的完整命令，收到就绪和心跳帧，传输数据，关闭输入后退出并释放端口 | — | 0.39 秒 |
| `verify_exit.py` | 六组远程退出码和标准错误均与预设值一致，标准输出为空 | 0.85 秒 | — |

本轮使用 Windows Python 3.13.9 和 WSL Python 3.10.12，助手为 13,179 字节，SHA-256 为 `1e4f0cc19534cf3190bb468e3403e8cfae793803f9dbe13370c294317e57c0a4`。表中限速测试的时间为共同传输时长，完整命令分别用时 135.88 秒和 128.93 秒。每个方向初始有 16 个连接级数据帧额度，每流另有 16 个额度。测试端每读完一个 D 帧便返回一帧空载荷、标识为 0 的 G，另发对应流的 W。

`verify_exit.py` 在保持标准输入打开时等待最多 20 秒。若仍未退出，关闭输入，再等最多 5 秒。本轮六组均在 0.04–0.07 秒内自行退出。此前两轮各有一例等到关闭输入才退出，分别是 `Killed`、退出码 1 和静默退出码 137，均约 20.02 秒。三轮的退出码与标准错误均符合预期，`closed stdin first=True` 表示使用了这一收尾步骤。

## 隔离应用检查

仅限 Windows。先按[桌面测试说明](../../docs/auto-release.md)准备构建环境。`--build-only` 生成独立测试副本并返回匹配的 EXE 路径和随机标识。脚本沿用 `fresh_config` 校验随机标识与隔离参数，并在独立的 Windows 作业对象内启动该副本。请按顺序运行同一副本上的各个场景。每轮结束时只清理该轮创建的进程。不要传入安装版程序。

```powershell
$smoke = python.exe -I -B tests/run_ssh_app_smoke.py --build-only | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or !$smoke.exe -or !$smoke.identifier) { throw "Smoke build failed" }
foreach ($case in 'probe','hiccup','latency','starve','soak','up','freeze','appkill') {
    python.exe -I -B tests/fable/verify_app.py $case --exe $smoke.exe --identifier $smoke.identifier
    if ($LASTEXITCODE -ne 0) { throw "Failed $case" }
}
```

| 场景 | 关键判定 | 预计用时 |
|---|---|---|
| `probe` | 普通 HTTP、延迟 1.5 秒的 HTTP、需要认证的 HTTP 和 SOCKS5 均能工作。先核对 407 和 05ff，再用测试凭据完成认证及回显 | 约 4 秒 |
| `hiccup` | 断线后下一次启动模拟缺少 python3，仅失败一次。恢复名单需始终保留，随后原端口再次通过回显。可用 `--flavour` 选择 `nopython`、`killed`、`silent137`、`killed1`、`other3` | 默认最多等待恢复 120 秒 |
| `latency` | 8 路共享 32 KiB/s，全部已有 15 秒有效传输后，再并发两次 CONNECT。每次握手不超过 25 秒，1 KiB 回显匹配，原流继续传输 | 约 30–60 秒 |
| `starve` | 默认 `--streams 8 --rate 32768 --watch 120`，限速应用到助手方向，所有流持续收到正确数据，隧道未重启 | 约 130 秒 |
| `soak` | 8 路 HTTP 与 SOCKS5 混合传输 85 秒，校验 SHA-256 和半关闭响应，再测 64 路上限、名额回收、本地代理停启 | 约 100 秒 |
| `up`、`freeze` | 单向丢弃数据或暂停测试助手 100 秒，验证原端口恢复且另一条隧道的长连接持续可用 | 每项约 80–150 秒 |
| `appkill` | 仅终止本轮测试应用，验证其 SSH 子进程与助手退出，恢复名单保留，原端口可重绑 | 最多等待 90 秒 |
