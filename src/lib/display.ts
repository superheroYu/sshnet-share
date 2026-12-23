import type { KnownHostKeyInfo, KnownHostsStatus, Profile, TunnelStatus } from "../types/domain";
import type { LocaleText } from "../i18n/localeText";
import type { LanguageSetting } from "../types/domain";
import { localeText } from "../i18n/localeText";

export const unverifiedProxyDetail = "已允许共享未验证的 HTTP 代理，请确认该端口由可信代理使用。";

const englishValidation = localeText["en-US"].messages.validation;

// Complete backend messages without variable parts.
const backendTexts = new Map<string, string>([
  // App events
  ["SSH config 已变化", "SSH Config Changed"],
  ["所选主机已不在 SSH config 中，当前配置未更改。", "The selected host is no longer in the SSH config. The profile was not changed."],
  ["SSH config 无法读取", "SSH Config Not Readable"],
  ["已填入上次读取到的主机信息，可能不是最新内容。", "The host details from the last successful read were filled in. They may be out of date."],
  ["诊断包已导出", "Diagnostic bundle exported"],
  ["诊断包已保存到本地，不会自动上传。", "The diagnostic bundle was saved on this computer. It is not uploaded automatically."],
  ["诊断包导出失败", "Diagnostic bundle export failed"],
  ["日志已导出", "Logs exported"],
  ["日志导出失败", "Log export failed"],
  ["导出失败，请查看运行日志获取详情。", "The export failed. See the runtime logs for details."],
  ["Host Key 已替换", "Host key replaced"],
  ["Host Key 已信任", "Host key trusted"],
  ["已替换该配置的受信任 Host Key。", "The trusted host key for this profile was replaced."],
  ["已信任该配置的 Host Key。", "The host key for this profile is now trusted."],
  ["隧道启动失败", "Tunnel failed to start"],
  ["启动失败，请查看运行日志获取详情。", "The start failed. See the runtime logs for details."],
  ["隧道停止失败", "Tunnel failed to stop"],
  ["停止失败，请查看运行日志获取详情。", "The stop failed. See the runtime logs for details."],
  ["隧道已断开，正在重连", "Tunnel disconnected, reconnecting"],
  ["隧道已断开", "Tunnel disconnected"],
  ["连接意外断开，已进入自动重连。", "The connection dropped unexpectedly. Automatic reconnect has started."],
  ["连接意外断开，请查看运行日志获取详情。", "The connection dropped unexpectedly. See the runtime logs for details."],
  ["恢复记录未保存", "Restore record not saved"],
  [
    "隧道已停止，但自动恢复记录暂时无法更新。应用会继续重试；如果在成功前退出，下次启动时可能重新共享。",
    "The tunnel has stopped, but the automatic restore record cannot be updated right now. The app keeps retrying. If you exit before it succeeds, sharing may resume at the next launch.",
  ],
  ["配置已保存，但未全部生效", "Profiles saved, but not fully applied"],
  ["部分隧道未能按新配置更新，可能仍在共享。请查看运行日志，并在任务管理器中确认对应的 ssh.exe 已结束。", "Some tunnels could not be updated to the new settings and may still be sharing. See the runtime logs, then check in Task Manager that the ssh.exe process has ended."],
  ["旧的 SSH 密码未能从 Windows 凭据管理器中删除，请查看运行日志获取详情。", "An old SSH password could not be deleted from Windows Credential Manager. See the runtime logs for details."],
  // Status details and start errors
  ["正在进行 SSH 密码认证。", localeText["en-US"].table.tunnelAuthenticatingDetail],
  ["正在建立 SSH 反向隧道。", localeText["en-US"].table.tunnelConnectingDetail],
  ["启动已取消。", "The start was cancelled."],
  ["该配置已被删除，未启动隧道。", "This profile was deleted, so the tunnel was not started."],
  ["启动前已停止或更改，未启动。", "Stopped or changed before the start, so the tunnel was not started."],
  ["SSH 启动进程已不存在。", "The starting SSH process no longer exists."],
  ["无法读取 ssh.exe 输出", "Could not read the ssh.exe output."],
  ["无法打开自动释放模式的输入通道。", "Could not open the input channel for auto-release."],
  ["无法打开自动释放模式的输出通道。", "Could not open the output channel for auto-release."],
  ["密码认证需要输入 SSH 密码。", "Password authentication requires an SSH password."],
  ["未找到已保存的 SSH 密码，请输入密码后再启动。", "No saved SSH password was found. Enter the password, then start again."],
  ["已清除认证失败的已保存 SSH 密码。", "The saved SSH password was cleared because authentication failed."],
  ["隧道恢复记录格式无效，已忽略。", "The tunnel restore record is invalid and was ignored."],
  ["隧道恢复记录现已保存。", "The automatic restore records have now been saved."],
  ["代理重新验证期间已暂停自动重连。", "Automatic reconnect was paused while the proxy was checked again."],
  // Profiles and saved passwords
  ["隧道恢复记录 resume.json 暂时无法更新，配置未保存。请稍后重试，或先关闭该配置的自动重连。", "The restore record resume.json cannot be updated right now, so the profiles were not saved. Try again later, or turn off Auto reconnect for this profile first."],
  ["已保存的 SSH 密码暂时无法处理，配置未保存。请稍后重试，或先关闭“保存 SSH 密码”。", "The saved SSH password cannot be processed right now, so the profiles were not saved. Try again later, or turn off Save SSH password first."],
  ["Profile ID 不能为空", "Profile ID is required."],
  ["仅允许本地代理地址为 127.0.0.1", "The local proxy address must be 127.0.0.1."],
  ["仅允许远端绑定地址为 127.0.0.1", "The remote bind address must be 127.0.0.1."],
  ["SSH Host 不能为空", englishValidation.hostRequired],
  ["SSH 用户不能为空", englishValidation.userRequired],
  ["端口必须在 1-65535 范围内", "Ports must be in the 1-65535 range."],
  ["远端代理端口必须在 1024-65535 范围内", englishValidation.remotePortRange],
  ["连接超时必须在 3-60 秒范围内", englishValidation.timeoutRange],
  ["重连间隔必须在 3-3600 秒范围内", englishValidation.reconnectIntervalRange],
  ["保存的 SSH 密码数据已损坏。", "The saved SSH password data is damaged."],
  ["保存的 SSH 密码不是有效文本。", "The saved SSH password is not valid text."],
  ["SSH 密码过长，无法保存到 Windows 凭据管理器。", "The SSH password is too long for Windows Credential Manager."],
  ["保存 SSH 密码仅支持 Windows 凭据管理器。", "SSH passwords can only be saved in Windows Credential Manager."],
  ["无法定位用户主目录", "Could not find the user home folder."],
  // Host keys
  ["ssh-keyscan 未返回 host key", "ssh-keyscan returned no host key."],
  ["没有可写入的 host key", "There is no host key to write."],
  ["host key 格式不正确", "The host key format is invalid."],
  // Internal locks
  ["隧道生命周期锁已损坏", "The tunnel lifecycle lock is damaged."],
  ["隧道状态锁已损坏", "The tunnel status lock is damaged."],
  ["隧道日志锁已损坏", "The tunnel log lock is damaged."],
  ["启动状态锁已损坏", "The start status lock is damaged."],
  ["配置存储锁已损坏", "The profile store lock is damaged."],
  ["恢复记录锁已损坏", "The restore record lock is damaged."],
  ["代理授权状态锁已损坏", "The proxy permission lock is damaged."],
  ["重连任务状态锁已损坏", "The reconnect task lock is damaged."],
  ["重连取消状态锁已损坏", "The reconnect cancellation lock is damaged."],
  ["日志写入器锁已损坏", "The log writer lock is damaged."],
  ["known_hosts 存储锁已损坏", "The known_hosts store lock is damaged."],
  ["托盘语言状态锁已损坏", "The tray language lock is damaged."],
  ["托盘任务状态锁已损坏", "The tray task lock is damaged."],
]);

// Messages in the form "<text>：<detail>" or "<text> <path>：<detail>".
const backendPrefixes = new Map<string, string>([
  ["诊断包已导出", "Diagnostic bundle exported"],
  ["创建 Windows Job Object 失败", "Could not create the Windows job object"],
  ["配置 Windows Job Object 失败", "Could not configure the Windows job object"],
  ["加入 Windows Job Object 失败", "Could not add ssh.exe to the Windows job object"],
  ["创建 SSH 启动任务失败", "Could not create the SSH start task"],
  ["启动 ssh.exe 失败", "Could not start ssh.exe"],
  ["读取 ssh.exe 状态失败", "Could not read the ssh.exe status"],
  ["停止 ssh.exe 失败", "Could not stop ssh.exe"],
  ["读取隧道状态失败", "Could not read the tunnel status"],
  ["定位 SSH_ASKPASS helper 失败", "Could not find the SSH_ASKPASS helper"],
  ["创建 SSH_ASKPASS 密码通道失败", "Could not create the SSH_ASKPASS password channel"],
  ["配置 SSH_ASKPASS 密码通道失败", "Could not configure the SSH_ASKPASS password channel"],
  ["读取 SSH_ASKPASS 密码通道端口失败", "Could not read the SSH_ASKPASS password channel port"],
  ["生成 SSH_ASKPASS token 失败", "Could not create the SSH_ASKPASS token"],
  ["保存 SSH 密码到 Windows 凭据管理器失败", "Could not save the SSH password to Windows Credential Manager"],
  ["读取已保存 SSH 密码失败", "Could not read the saved SSH password"],
  ["删除已保存 SSH 密码失败", "Could not delete the saved SSH password"],
  ["清除认证失败的已保存 SSH 密码失败", "Could not clear the saved SSH password after authentication failed"],
  ["SSH 密码保存失败", "Could not save the SSH password"],
  ["记录最后一次连接时间失败", "Could not record the last connection time"],
  ["自动重连完成", "Automatic reconnect completed"],
  ["恢复隧道失败", "Could not restore the tunnel"],
  ["配置已保存，但后续处理失败", "The profiles were saved, but a later step failed"],
  ["读取隧道恢复记录失败", "Could not read the tunnel restore record"],
  ["保存隧道恢复记录失败", "Could not save the tunnel restore record"],
  ["创建配置目录失败", "Could not create the profile folder"],
  ["序列化配置失败", "Could not serialize the profiles"],
  ["保存文件失败", "Could not save the file"],
  ["定位配置目录失败", "Could not find the profile folder"],
  ["定位 known_hosts 目录失败", "Could not find the known_hosts folder"],
  ["定位用户主目录失败", "Could not find the user home folder"],
  ["定位 SSH config 失败", "Could not find the SSH config"],
  ["读取 SSH config 失败", "Could not read the SSH config"],
  ["启动 ssh-keyscan 失败", "Could not start ssh-keyscan"],
  ["ssh-keyscan 未返回 host key", "ssh-keyscan returned no host key"],
  ["创建临时 known_hosts 目录失败", "Could not create the temporary known_hosts folder"],
  ["删除旧临时 known_hosts 失败", "Could not delete the old temporary known_hosts file"],
  ["启动 ssh.exe fallback 失败", "Could not start the ssh.exe fallback"],
  ["读取 ssh.exe fallback 临时 known_hosts 失败", "Could not read the temporary known_hosts file of the ssh.exe fallback"],
  ["ssh.exe fallback 未写入 host key，退出状态", "The ssh.exe fallback wrote no host key. Exit status"],
  ["创建 known_hosts 目录失败", "Could not create the known_hosts folder"],
  ["读取 known_hosts 失败", "Could not read known_hosts"],
  ["创建日志目录失败", "Could not create the log folder"],
  ["序列化日志失败", "Could not serialize the log entry"],
  ["打开日志文件失败", "Could not open the log file"],
  ["写入日志文件失败", "Could not write the log file"],
  ["轮转日志文件失败", "Could not rotate the log file"],
  ["定位日志目录失败", "Could not find the log folder"],
  ["读取日志目录失败", "Could not read the log folder"],
  ["读取日志目录项失败", "Could not read a log folder entry"],
  ["读取日志文件失败", "Could not read the log file"],
  ["读取日志文件信息失败", "Could not read the log file information"],
  ["删除旧日志文件失败", "Could not delete the old log file"],
  ["创建日志导出目录失败", "Could not create the log export folder"],
  ["写入日志导出文件失败", "Could not write the log export file"],
  // Tray log lines
  ["托盘启动已忽略", "Tray start ignored"],
  ["托盘启动完成", "Tray start completed"],
  ["托盘启动失败", "Tray start failed"],
  ["托盘停止已忽略", "Tray stop ignored"],
  ["托盘停止失败", "Tray stop failed"],
]);

export function tunnelStatusLabel(status: TunnelStatus["status"] | undefined, text: LocaleText) {
  switch (status) {
    case "connecting":
      return text.status.connecting;
    case "authenticating":
      return text.status.authenticating;
    case "running":
      return text.status.running;
    case "stopping":
      return text.status.stopping;
    case "reconnecting":
      return text.status.reconnecting;
    case "failed":
      return text.status.failed;
    default:
      return text.status.stopped;
  }
}

export function knownHostsStatusLabel(status: KnownHostsStatus["status"] | undefined, text: LocaleText) {
  switch (status) {
    case "trusted":
      return text.status.trusted;
    case "error":
      return text.status.knownHostError;
    default:
      return text.status.untrusted;
  }
}

export function displayProfileName(name: string, text: LocaleText) {
  if (
    name === localeText["zh-CN"].profile.defaultName ||
    name === localeText["en-US"].profile.defaultName
  ) {
    return text.profile.defaultName;
  }

  if (
    name === localeText["zh-CN"].profile.newBase ||
    name === localeText["en-US"].profile.newBase
  ) {
    return text.profile.newBase;
  }

  const zhNewName = /^新建配置\s+(\d+)$/.exec(name);
  if (zhNewName) {
    return text.profile.newName(Number(zhNewName[1]));
  }

  const enNewName = /^New Profile\s+(\d+)$/.exec(name);
  if (enNewName) {
    return text.profile.newName(Number(enNewName[1]));
  }

  return name;
}

export function displayTunnelDetail(status: TunnelStatus | undefined, text: LocaleText) {
  if (!status) {
    return text.table.waiting;
  }
  if (status.status === "connecting") {
    return text.table.tunnelConnectingDetail;
  }
  if (status.status === "authenticating") {
    return text.table.tunnelAuthenticatingDetail;
  }
  if (status.status === "stopping") {
    return text.table.tunnelStoppingDetail;
  }
  if (status.status === "reconnecting") {
    return text.table.tunnelReconnectingDetail;
  }
  if (status.pid) {
    return `pid ${status.pid}`;
  }

  switch (status.detail) {
    case "隧道未启动。":
      return text.table.tunnelStoppedDetail;
    case "SSH 反向隧道正在运行。":
      return text.table.tunnelRunningDetail;
    case "SSH 反向隧道已停止。":
      return text.table.tunnelStoppedResult;
    default:
      return displayBackendDetail(status.detail, text);
  }
}

export function formatLastConnection(
  timestampMs: number | null | undefined,
  language: LanguageSetting,
) {
  if (!timestampMs) {
    return "-";
  }

  return new Date(timestampMs).toLocaleString(language, {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatConnectionDuration(
  startedAtMs: number | null | undefined,
  nowMs: number,
) {
  if (!startedAtMs) {
    return "-";
  }

  const totalSeconds = Math.max(0, Math.floor((nowMs - startedAtMs) / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  return [hours, minutes, seconds].map((part) => String(part).padStart(2, "0")).join(":");
}

export function displayKnownHostsDetail(status: KnownHostsStatus | null, text: LocaleText) {
  if (!status) {
    return text.editor.hostKeyUnread;
  }

  switch (status.detail) {
    case "尚未信任该服务器 Host Key。":
      return text.editor.hostKeyUntrustedDetail;
    case "known_hosts 存在，但未找到当前服务器记录。":
      return text.editor.hostKeyMissingDetail;
    default: {
      const trustedCount = /^已信任 (\d+) 条当前服务器 Host Key。$/.exec(status.detail);
      if (trustedCount) {
        return text.editor.trustedHostKeyCount(Number(trustedCount[1]));
      }
      return status.detail;
    }
  }
}

export function formatHostKeyFingerprint(item: KnownHostKeyInfo) {
  return `${item.algorithm} ${item.fingerprint}`;
}

export function displayReconnectDetail(detail: string, text: LocaleText) {
  const english = text === localeText["en-US"];
  const proxyRetry = /^本地代理验证未通过，已阻止共享。将在 (\d+) 秒后第 (\d+) 次重试。$/.exec(detail);
  if (proxyRetry) {
    const [, seconds, attempt] = proxyRetry;
    return {
      label: english ? `Recheck proxy in ${seconds} s` : `${seconds} 秒后重验代理`,
      title: english
        ? `Sharing was blocked because the local proxy could not be verified. Retry ${attempt} in ${seconds} s.`
        : detail,
    };
  }
  const missedLoopback = /^代理未连到本机校验地址，已阻止共享。请在代理软件中将 127\.0\.0\.1 设为直连。将在 (\d+) 秒后第 (\d+) 次重试。$/.exec(detail);
  if (missedLoopback) {
    const [, seconds, attempt] = missedLoopback;
    return {
      label: english ? "127.0.0.1 not reached" : "代理未连到本机",
      title: english
        ? `Sharing was blocked because the proxy did not reach the local check address. Make 127.0.0.1 direct in the proxy software. Retry ${attempt} in ${seconds} s.`
        : detail,
    };
  }
  const unreadable = /^暂时无法读取已保存的配置，隧道尚未启动。将在 (\d+) 秒后第 (\d+) 次重试。$/.exec(detail);
  if (unreadable) {
    const [, seconds, attempt] = unreadable;
    return {
      label: english ? "Profiles unreadable" : "无法读取配置",
      title: english
        ? `The saved profile cannot be read, so the tunnel has not started. Retry ${attempt} in ${seconds} s.`
        : detail,
    };
  }
  const storageUnreadable = /^暂时无法读取已保存的密码或 known_hosts，隧道尚未启动。将在 (\d+) 秒后第 (\d+) 次重试。$/.exec(detail);
  if (storageUnreadable) {
    const [, seconds, attempt] = storageUnreadable;
    return {
      label: english ? "Stored data unreadable" : "无法读取本地数据",
      title: english
        ? `The saved password or known_hosts cannot be read, so the tunnel has not started. Retry ${attempt} in ${seconds} s.`
        : detail,
    };
  }
  const portRetry = /^远端端口 (\d+) 暂不可用，将在 (\d+) 秒后第 (\d+) 次重试。$/.exec(detail);
  if (portRetry) {
    const [, port, seconds, attempt] = portRetry;
    return {
      label: text.table.waitingForRemotePort,
      title: english ? `Remote port ${port} is unavailable. Retry ${attempt} in ${seconds} s.` : detail,
    };
  }
  const reconnect = /^(.+) (已断开|尚未连接)，将在 (\d+) 秒后第 (\d+) 次重连。$/.exec(detail);
  if (reconnect) {
    const [, name, phase, seconds, attempt] = reconnect;
    return {
      label: english ? `Retry in ${seconds} s` : `${seconds} 秒后重连`,
      title: english
        ? `${displayProfileName(name, text)} ${phase === "已断开" ? "disconnected" : "has not connected yet"}. Retry ${attempt} in ${seconds} s.`
        : detail,
    };
  }
}

// Brackets keep an IPv6 address apart from the port that follows it.
export function displayHost(host: string) {
  return host.includes(":") && !host.startsWith("[") ? `[${host}]` : host;
}

export function displayBackendDetail(detail: string, text: LocaleText): string {
  if (text !== localeText["en-US"]) {
    return detail;
  }

  const backendText = backendTexts.get(detail);
  if (backendText) {
    return backendText;
  }

  const originalAt = detail.indexOf(" 原始错误：");
  if (originalAt >= 0) {
    const original = detail.slice(originalAt + " 原始错误：".length);
    return `${displayBackendDetail(detail.slice(0, originalAt), text)} Original error: ${displayBackendDetail(original, text)}`;
  }

  const idle = /^SSH 启动期间连续 (\d+) 秒无响应，尚未确认远端端口 (\d+)。$/.exec(detail);
  if (idle) {
    return `SSH stopped responding for ${idle[1]} seconds during startup. Remote port ${idle[2]} was not confirmed.`;
  }

  const reasonAt = detail.indexOf(" 原因：");
  const reconnect = displayReconnectDetail(reasonAt < 0 ? detail : detail.slice(0, reasonAt), text);
  if (reconnect) {
    return reasonAt < 0
      ? reconnect.title
      : `${reconnect.title} ${displayBackendDetail(detail.slice(reasonAt + " 原因：".length), text)}`;
  }

  let match = /^(.+) 正在启动$/.exec(detail);
  if (match) {
    return text.messages.startingProfile(displayProfileName(match[1], text));
  }

  match = /^(.+) 配置已保存$/.exec(detail);
  if (match) {
    return text.messages.profileSaved(displayProfileName(match[1], text));
  }

  match = /^已删除 (\d+) 个配置$/.exec(detail);
  if (match) {
    return text.messages.deletedProfiles(Number(match[1]));
  }

  match = /^(.+) Host Key 已写入应用 known_hosts$/.exec(detail);
  if (match) {
    return text.messages.trustedHostKey(displayProfileName(match[1], text));
  }

  match = /^(.+) 已取消密码认证启动$/.exec(detail);
  if (match) {
    return text.messages.passwordCancelled(displayProfileName(match[1], text));
  }

  match = /^(.+) 未找到已保存密码，需要输入一次 SSH 密码$/.exec(detail);
  if (match) {
    return text.messages.savedPasswordMissing(displayProfileName(match[1], text));
  }

  match = /^(.+) 已清除已保存 SSH 密码$/.exec(detail);
  if (match) {
    return text.messages.forgotSavedPassword(displayProfileName(match[1], text));
  }

  match = /^(.+) 服务器端代理命令已复制$/.exec(detail);
  if (match) {
    return text.messages.copiedServerCommand(displayProfileName(match[1], text));
  }

  match = /^(.+) SSH 隧道命令已复制$/.exec(detail);
  if (match) {
    return text.messages.copiedSshCommand(displayProfileName(match[1], text));
  }

  match = /^(自动重连失败|重连前暂时无法读取配置|记录自动恢复时暂时无法读取配置)：([\s\S]+)$/.exec(detail);
  if (match) {
    const prefix = {
      自动重连失败: "Automatic reconnect failed",
      重连前暂时无法读取配置: "Could not read the saved profile before reconnecting",
      记录自动恢复时暂时无法读取配置: "Could not read the saved profile while updating automatic restore",
    }[match[1]];
    return `${prefix}: ${displayBackendDetail(match[2], text)}`;
  }

  for (const [source, replacement] of backendPrefixes) {
    const rest = detail.startsWith(source)
      ? /^( [^：]+)?：([\s\S]+)$/.exec(detail.slice(source.length))
      : null;
    if (rest) {
      return `${replacement}${rest[1] ?? ""}: ${displayBackendDetail(rest[2], text)}`;
    }
  }

  const sshFailureTranslations = [
    [
      "自动重连已取消：配置已删除、连接目标已变更或已关闭自动重连。",
      "Automatic reconnect was cancelled because the profile was deleted, its target changed or auto reconnect was turned off.",
    ],
    ["自动重连已取消。", "Automatic reconnect was cancelled."],
    ["无法读取隧道配置，已跳过恢复。", "The tunnel profiles could not be read, so automatic restore was skipped."],
    ["无法读取已保存的密码，已跳过恢复。", "The saved password could not be read, so automatic restore was skipped."],
    [
      "自动释放助手持续不可用",
      "Auto-release helper still unavailable",
    ],
    [
      "连续三次无法启动远端助手，仍将自动重试。请检查服务器的 Python 3 环境、命令执行权限和运行日志。",
      "Three attempts to launch the helper failed. Retries will continue. Check Python 3, command permissions and the runtime logs.",
    ],
    [
      "连接目标发生变化，已取消自动恢复，请核对配置后手动连接。",
      "Automatic recovery was cancelled because the target changed. Verify the profile and reconnect manually.",
    ],
    [
      "自动释放助手返回的启动数据无效。请检查远端 shell 启动脚本是否向标准输出写入了额外内容。",
      "Invalid startup data from the auto-release helper. Check whether the remote shell prints extra text to standard output.",
    ],
    [
      "自动释放助手启动失败，请检查远端 Python 环境和账号权限。",
      "The auto-release helper failed to start. Check the remote Python environment and account permissions.",
    ],
    [
      "自动释放助手启动超时，请检查远端启动脚本或在高级选项中延长助手启动超时。",
      "The auto-release helper timed out during startup. Check the remote startup scripts or increase the helper startup timeout in Advanced.",
    ],
    [
      "助手启动超时必须在 5-180 秒范围内",
      text.messages.validation.helperStartupTimeoutRange,
    ],
    [
      "自动释放模式无法连接指定的本地代理端口，请检查代理是否已启动。",
      "Auto-release could not connect to the configured local proxy port. Check whether the proxy is running.",
    ],
    [
      "无法连接指定的本地代理端口，请检查代理是否已启动，并核对端口。",
      "Could not connect to the configured local proxy port. Check that the proxy is running and that the port is correct.",
    ],
    // Saved logs from earlier versions can still contain the shorter text.
    [
      "无法连接指定的本地代理端口，请检查代理是否已启动。",
      "Could not connect to the configured local proxy port. Check whether the proxy is running.",
    ],
    [
      "无法验证 HTTP CONNECT 转发，已阻止共享。若代理需要认证或禁止回环连接，确认端口可信后可启用‘允许未验证的 HTTP 代理’。",
      "Sharing was blocked because HTTP CONNECT forwarding could not be verified. If the proxy requires authentication or blocks loopback connections, confirm the port is trusted before enabling “Allow unverified HTTP proxy” in Advanced.",
    ],
    [
      "已验证 HTTP CONNECT 双向转发。",
      "Verified HTTP CONNECT forwarding in both directions.",
    ],
    [
      unverifiedProxyDetail,
      "Sharing an unverified HTTP proxy is allowed. Confirm that this port belongs to a trusted proxy.",
    ],
    [
      "代理暂时不可用，已阻止共享，重试时将重新验证。",
      "The proxy is temporarily unavailable. Sharing is blocked until the proxy passes verification on retry.",
    ],
    [
      "代理已接受连接，但未连到本机校验地址，已阻止共享，重试时将重新验证。请优先在代理软件中将 127.0.0.1 设为直连。若已确认该端口可信，也可启用‘允许未验证的 HTTP 代理’。",
      "The proxy accepted the connection but did not reach the local check address. Sharing is blocked until the proxy passes verification on retry. The preferred fix is a rule in the proxy software that makes 127.0.0.1 direct. If you have confirmed that the port is trusted, you can instead enable “Allow unverified HTTP proxy” in Advanced.",
    ],
    [
      "未验证代理的授权与连接目标不符，请核对配置后重新授权。",
      "The unverified proxy permission does not match this connection. Check the profile before granting permission again.",
    ],
    [
      "本地代理监听发生变化，已阻止共享，请等待重新验证。",
      "The local proxy listener changed. Sharing is blocked while the proxy is checked again.",
    ],
    [
      "本地代理验证未通过，已阻止共享。",
      "Sharing was blocked because the local proxy could not be verified.",
    ],
    [
      "无法确认本地代理监听进程，已阻止共享。",
      "Sharing was blocked because the process listening on the local proxy port could not be identified.",
    ],
    [
      "本地代理已更换，已阻止新连接。请核实代理后重新启动隧道。",
      "The local proxy changed. New connections are blocked. Verify the proxy before restarting this tunnel.",
    ],
    [
      "本地代理已更换，已暂停自动恢复。请核实代理后手动启动隧道。",
      "The local proxy changed. Automatic recovery is paused. Verify the proxy and start the tunnel manually.",
    ],
    [
      "标准隧道已达 256 条并发连接上限，已拒绝新连接。",
      "This Standard tunnel has 256 concurrent connections. A new connection was refused.",
    ],
    [
      "同一端口存在多个本地监听，无法安全确认代理，请检查端口绑定。",
      "Several listeners share the same port. Check the local bindings before sharing the proxy.",
    ],
    [
      "本地代理已更换",
      "Local proxy changed",
    ],
    [
      "无法启动本地代理转发保护：",
      "Failed to start local proxy verification. ",
    ],
    [
      "本地代理尚未验证。",
      "The local proxy has not been verified.",
    ],
    [
      "已收到 SOCKS5 握手响应。",
      "Received a SOCKS5 handshake response.",
    ],
    [
      "本地代理握手与所选协议不符，请核对代理端口和协议。也可在编辑配置中点击‘自动检测代理’。",
      "The local proxy did not respond with the selected protocol. Check the port and protocol, or click “Auto-detect proxy” in Edit Profile.",
    ],
    // Saved logs from earlier versions can still contain the shorter text.
    [
      "本地代理握手与所选协议不符，请核对代理端口和协议。",
      "The local proxy did not respond with the selected protocol. Check the port and protocol.",
    ],
    [
      "本地代理握手超时，3 秒内未收到完整响应。",
      "The local proxy did not complete its handshake within 3 seconds.",
    ],
    [
      "本地代理握手中断，请检查代理服务。",
      "The local proxy handshake was interrupted. Check the proxy service.",
    ],
    [
      "自动释放模式需要服务器允许执行命令，并提供 Python 3.8 或更高版本的 python3。",
      "Auto-release requires permission to run commands on the server and a python3 command with Python 3.8 or later.",
    ],
    [
      "自动释放模式无法绑定远端端口，请检查端口和账号权限。",
      "Auto-release could not bind the remote port. Check the port and your account permissions.",
    ],
    [
      "自动释放模式的远端端口已被占用，未中断现有连接。",
      "The remote port for auto-release is already in use. Existing connections were left intact.",
    ],
    [
      "自动释放模式未收到有效的心跳，正在关闭本次连接。",
      "Auto-release is closing this connection because it did not receive a valid heartbeat.",
    ],
    [
      "自动释放模式启动时 SSH 连接已中断。",
      "The SSH connection dropped while auto-release was starting.",
    ],
    [
      "自动释放模式要求配置的本地代理端口和协议可用。",
      "Auto-release requires the local proxy to be available on the configured port with the configured protocol.",
    ],
    [
      "SSH Host Key 校验失败：请重新扫描并确认服务器指纹。",
      "SSH host key verification failed. Rescan and confirm the server fingerprint.",
    ],
    [
      "SSH 认证失败：请检查用户名、密码/密钥，或服务器是否允许当前认证方式。",
      "SSH authentication failed. Check the username, password/key, or whether the server allows this auth method.",
    ],
    [
      "SSH 连接超时：请检查服务器地址、端口、防火墙或网络连通性。",
      "SSH connection timed out. Check the server address, port, firewall, or network reachability.",
    ],
    [
      "SSH 连接被拒绝：请确认服务器 SSH 端口正在监听且防火墙允许连接。",
      "SSH connection was refused. Confirm the SSH port is listening and allowed by the firewall.",
    ],
    [
      "SSH 主机名解析失败：请检查服务器 Host 是否正确。",
      "SSH hostname lookup failed. Check the server host value.",
    ],
    [
      "SSH 网络不可达：请检查本机网络或服务器路由。",
      "SSH network is unreachable. Check local networking or server routing.",
    ],
    [
      "SSH 连接失败：请检查网络、服务器地址和端口。",
      "SSH connection failed. Check the network, server address and port.",
    ],
    [
      "SSH 反向隧道被服务器拒绝：服务器的 sshd 配置可能禁用了 TCP 转发（AllowTcpForwarding/GatewayPorts），请联系服务器管理员。",
      "SSH reverse tunnel was refused by the server: sshd may have TCP forwarding disabled (AllowTcpForwarding/GatewayPorts). Contact the server administrator.",
    ],
    [
      "SSH 反向隧道建立失败：远端端口可能仍被旧 SSH 会话占用，或服务器限制了转发。请稍后重试，持续失败时请检查端口和 sshd 配置。",
      "SSH reverse tunnel failed. A previous SSH session may still hold the remote port, or the server may restrict forwarding. Try again later. If the problem persists, check the port and sshd configuration.",
    ],
    [
      "SSH 反向隧道建立失败：远端端口可能已被占用，请换一个端口或先在服务器上释放该端口。",
      "SSH reverse tunnel failed: the remote port may already be in use. Try another port or free the port on the server first.",
    ],
    [
      "SSH 密码输入失败：askpass helper 未能向 ssh.exe 提供本次连接密码。",
      "SSH password input failed. The askpass helper could not provide this connection password to ssh.exe.",
    ],
  ] as const;

  for (const [source, replacement] of sshFailureTranslations) {
    if (detail.startsWith(source)) {
      return detail.replace(source, replacement);
    }
  }

  match = /^(.+) 正在启动 ssh\.exe 反向隧道$/.exec(detail);
  if (match) {
    return `Starting ${displayProfileName(match[1], text)} ssh.exe reverse tunnel`;
  }

  match = /^(.+) 已在运行。$/.exec(detail);
  if (match) {
    return `${displayProfileName(match[1], text)} is already running.`;
  }

  match = /^(.+) SSH 反向隧道已启动。$/.exec(detail);
  if (match) {
    return `${displayProfileName(match[1], text)} SSH reverse tunnel started.`;
  }

  match = /^(.+) SSH 反向隧道已启动，pid=(\d+)$/.exec(detail);
  if (match) {
    return `${displayProfileName(match[1], text)} SSH reverse tunnel started, pid=${match[2]}`;
  }

  match = /^(.+) 已自动采用本地代理 127\.0\.0\.1:(\d+) \((Http|Socks5)\)$/.exec(detail);
  if (match) {
    return `${displayProfileName(match[1], text)} automatically adopted local proxy 127.0.0.1:${match[2]} (${match[3].toUpperCase()})`;
  }

  match = /^扫描到 (\d+) 条 host key。$/.exec(detail);
  if (match) {
    const count = Number(match[1]);
    return `Scanned ${count} host key${count === 1 ? "" : "s"}.`;
  }

  match = /^ssh-keyscan 未返回 host key，ssh\.exe fallback 也未能读取临时 known_hosts。原始错误：([\s\S]+)$/.exec(detail);
  if (match) {
    return `ssh-keyscan returned no host key, and the ssh.exe fallback could not read the temporary known_hosts file. Original error: ${match[1]}`;
  }

  match = /^未在 (\d+) 个候选端口中识别到 HTTP 或 SOCKS5 本地代理。$/.exec(detail);
  if (match) {
    return `No local HTTP or SOCKS5 proxy was found on ${match[1]} candidate ports.`;
  }

  match = /^检测到 (\d+) 个本地代理候选，已优先选择 127\.0\.0\.1:(\d+)。$/.exec(detail);
  if (match) {
    const count = Number(match[1]);
    return `Found ${count} local proxy candidate${count === 1 ? "" : "s"}. Selected 127.0.0.1:${match[2]}.`;
  }

  match = /^该服务器的远端端口已被 (.+) 使用。$/.exec(detail);
  if (match) {
    return englishValidation.remotePortConflict(displayProfileName(match[1], text));
  }

  match = /^已导出 (\d+) 行日志，脱敏 (\d+) 处。$/.exec(detail);
  if (match) {
    const [lines, redactions] = [Number(match[1]), Number(match[2])];
    return `Exported ${lines} log line${lines === 1 ? "" : "s"} with ${redactions} redaction${redactions === 1 ? "" : "s"}.`;
  }

  match = /^托盘停止完成：已处理 (\d+) 个隧道$/.exec(detail);
  if (match) {
    const count = Number(match[1]);
    return `Tray stop completed: ${count} tunnel${count === 1 ? "" : "s"} processed`;
  }

  match = /^已有托盘任务正在执行：(启动全部配置|停止全部隧道)$/.exec(detail);
  if (match) {
    return `Another tray task is running: ${match[1] === "启动全部配置" ? "start all profiles" : "stop all tunnels"}`;
  }

  match = /^SSH 反向隧道已停止，pid=(\d+)$/.exec(detail);
  if (match) {
    return `SSH reverse tunnel stopped, pid=${match[1]}`;
  }

  for (const [source, replacement] of [
    ["ssh.exe 已退出：", "ssh.exe exited: "],
    ["ssh.exe 在确认端口前关闭了错误输出通道。", "ssh.exe closed its error output before the port was confirmed."],
  ]) {
    if (detail.startsWith(source)) {
      return detail.replace(source, replacement).split("；").join("; ");
    }
  }

  match = /^(读取|解析)(旧)?配置失败 (.+?)：([\s\S]+)$/.exec(detail);
  if (match) {
    const action = match[1] === "读取" ? "read" : "parse";
    return `Could not ${action} the ${match[2] ? "legacy " : ""}profile file ${match[3]}: ${match[4]}`;
  }

  switch (detail) {
    case "隧道未启动。":
      return text.table.tunnelStoppedDetail;
    case "SSH 反向隧道正在运行。":
      return text.table.tunnelRunningDetail;
    case "SSH 反向隧道已停止。":
      return text.table.tunnelStoppedResult;
    case "没有正在运行的隧道。":
      return "No tunnel is running.";
    case "隧道已经在运行。":
      return "Tunnel is already running.";
    case "尚未信任 SSH Host Key，请先扫描并确认服务器指纹。":
      return "SSH host key is not trusted yet. Scan and confirm the server fingerprint first.";
    default:
      return detail;
  }
}

export function displayError(error: unknown, text: LocaleText) {
  return displayBackendDetail(String(error), text);
}

export function logMessageMentionsProfile(
  originalMessage: string,
  renderedMessage: string,
  profile: Profile,
  text: LocaleText,
) {
  const displayName = displayProfileName(profile.name, text);
  return (
    originalMessage.includes(profile.name) ||
    originalMessage.includes(displayName) ||
    renderedMessage.includes(profile.name) ||
    renderedMessage.includes(displayName)
  );
}

