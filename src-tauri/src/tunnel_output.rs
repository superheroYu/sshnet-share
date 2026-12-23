use super::*;

// ConnectTimeout covers initial setup. Allow slower authentication to progress,
// but recover if the connection goes silent before the forwarding reply.
pub(super) fn wait_for_ssh_forward(
    port: u16,
    receiver: mpsc::Receiver<String>,
    output: &mut SshStartupOutput,
    idle_timeout: Duration,
    mut poll: impl FnMut() -> Result<Option<std::process::ExitStatus>, String>,
) -> Result<(), String> {
    let mut last_activity = Instant::now();
    let exit = loop {
        if let Some(exit) = poll()? {
            break Some(exit);
        }
        if output.signal == Some(SshStartupSignal::RemoteForwardReady(port)) {
            return Ok(());
        }
        match receiver.recv_timeout(SSH_STARTUP_CHECK_INTERVAL) {
            Ok(line) => {
                last_activity = Instant::now();
                output.observe(line, port);
            }
            Err(mpsc::RecvTimeoutError::Timeout) if last_activity.elapsed() >= idle_timeout => {
                output.stalled = true;
                return Err(format!(
                    "SSH 启动期间连续 {} 秒无响应，尚未确认远端端口 {port}。",
                    idle_timeout.as_secs()
                ));
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            Err(mpsc::RecvTimeoutError::Disconnected) => break None,
        }
    };
    let exit = output.collect_exit(port, receiver, exit, poll)?;
    let reason = match exit {
        Some(exit) => format!("ssh.exe 已退出：{exit}"),
        None => "ssh.exe 在确认端口前关闭了错误输出通道。".to_string(),
    };
    Err(ssh_failure_detail(reason, &output.recent_logs))
}

// One stderr stream per launch. A previous attempt's error must never trigger
// a retry (or cause a saved password to be forgotten) on the next launch.
#[derive(Default)]
pub(super) struct SshStartupOutput {
    pub(super) signal: Option<SshStartupSignal>,
    pub(super) recent_logs: Vec<String>,
    pub(super) exit_code: Option<i32>,
    pub(super) command_sent: Option<Instant>,
    pub(super) session_ended: bool,
    pub(super) host_key_rejected: bool,
    stalled: bool,
}

impl SshStartupOutput {
    // Windows can signal pipe EOF before publishing the child exit code, or
    // vice versa. Wait for both, with a single deadline and no lifecycle lock.
    pub(super) fn collect_exit(
        &mut self,
        port: u16,
        stderr: mpsc::Receiver<String>,
        mut exit: Option<std::process::ExitStatus>,
        mut poll: impl FnMut() -> Result<Option<std::process::ExitStatus>, String>,
    ) -> Result<Option<std::process::ExitStatus>, String> {
        let deadline = Instant::now() + SSH_OUTPUT_FLUSH_DELAY;
        loop {
            if exit.is_none() {
                exit = poll()?;
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break;
            }
            match stderr.recv_timeout(remaining.min(SSH_STARTUP_CHECK_INTERVAL)) {
                Ok(line) => self.observe(line, port),
                Err(mpsc::RecvTimeoutError::Timeout) => {}
                Err(mpsc::RecvTimeoutError::Disconnected) if exit.is_some() => break,
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    thread::sleep(remaining.min(Duration::from_millis(10)));
                }
            }
        }
        self.exit_code = exit.and_then(|status| status.code());
        Ok(exit)
    }

    pub(super) fn observe(&mut self, line: String, port: u16) {
        // A remote command shares stderr with ssh.exe. Keep phase information
        // independently of the short diagnostic tail, without storing the command.
        if line.starts_with("debug1: Sending command: ") {
            self.command_sent.get_or_insert_with(Instant::now);
            self.signal.get_or_insert(SshStartupSignal::Authenticated);
            return;
        }
        if self.signal.is_none() && ssh_host_key_failure(&line.to_ascii_lowercase()) {
            self.host_key_rejected = true;
        }
        if line.starts_with("debug1: Exit status ")
            || line.starts_with("debug1: client_input_channel_req: channel 0 rtype exit-")
            || line.starts_with("debug1: channel 0: free: client-session")
        {
            self.session_ended = true;
        }
        match ssh_startup_signal(&line) {
            Some(SshStartupSignal::RemoteForwardReady(p)) if p == port => {
                self.signal = Some(SshStartupSignal::RemoteForwardReady(p));
            }
            Some(SshStartupSignal::Authenticated) if self.signal.is_none() => {
                self.signal = Some(SshStartupSignal::Authenticated);
            }
            _ => {}
        }
        if !is_ssh_verbose_noise(&line) || forwarding_prohibited(&line.to_ascii_lowercase()) {
            if self.recent_logs.len() == 8 {
                self.recent_logs.remove(0);
            }
            self.recent_logs.push(line);
        }
    }

    pub(super) fn failure_kind(&self, port: u16) -> StartFailureKind {
        let joined = self.recent_logs.join("\n").to_ascii_lowercase();
        if self.host_key_rejected
            || ssh_logs_indicate_auth_failure(&joined)
            || ssh_host_key_failure(&joined)
            || forwarding_prohibited(&joined)
        {
            return StartFailureKind::Permanent;
        }
        let expected = format!("remote port forwarding failed for listen port {port}");
        if joined.lines().any(|line| {
            line.strip_prefix("error: ")
                .or_else(|| line.strip_prefix("warning: "))
                .unwrap_or(line)
                == expected
        }) {
            return StartFailureKind::RemotePort;
        }
        if joined.contains("port forwarding failed") || joined.contains("cannot listen to port") {
            // A different forward (e.g. from ssh_config) cannot be repaired by
            // waiting for the profile's port. Don't retry it as a network drop.
            return StartFailureKind::Permanent;
        }
        if self.stalled
            || joined.lines().any(is_ssh_connect_error)
            || [
                "connection timed out",
                "operation timed out",
                "connection refused",
                "connection reset",
                "connection closed by",
                "connection aborted",
                "broken pipe",
                "could not resolve hostname",
                "name or service not known",
                "nodename nor servname",
                "temporary failure in name resolution",
                "network is unreachable",
                "network is down",
                "no route to host",
                "host is down",
                "host is unreachable",
                "software caused connection abort",
                "timed out during banner exchange",
            ]
            .iter()
            .any(|message| joined.contains(message))
        {
            return StartFailureKind::Network;
        }
        StartFailureKind::Other
    }
}

// Win32 OpenSSH can map a missing route to "Unknown error", and Winsock
// messages may be localized. The prefix identifies the failed connection phase.
fn is_ssh_connect_error(lower: &str) -> bool {
    let line = lower.trim_start();
    line.starts_with("ssh: connect to host ") || line.starts_with("ssh.exe: connect to host ")
}

fn forwarding_prohibited(lower: &str) -> bool {
    lower.contains("administratively prohibited")
        || lower.contains("server has disabled port forwarding")
}

pub(super) fn ssh_startup_signal(line: &str) -> Option<SshStartupSignal> {
    let lower = line.to_ascii_lowercase();
    // Other RemoteForward entries can also be present in the user's ssh_config.
    if let Some(listener) =
        lower.strip_prefix("debug1: remote forward success for: listen 127.0.0.1:")
    {
        return listener
            .split(',')
            .next()?
            .parse()
            .ok()
            .map(SshStartupSignal::RemoteForwardReady);
    }

    if lower.starts_with("authenticated to ")
        || lower.starts_with("debug1: authentication succeeded")
        || lower.starts_with("authentication succeeded")
    {
        return Some(SshStartupSignal::Authenticated);
    }

    None
}

fn ssh_failure_detail(reason: String, recent_logs: &[String]) -> String {
    let raw_detail = if recent_logs.is_empty() {
        reason
    } else {
        format!("{reason}；{}", recent_logs.join("；"))
    };
    match classify_ssh_failure(recent_logs) {
        Some(summary) => format!("{summary} 原始错误：{raw_detail}"),
        None => raw_detail,
    }
}

pub(super) fn classify_ssh_failure(recent_logs: &[String]) -> Option<&'static str> {
    let joined = recent_logs.join("\n").to_ascii_lowercase();
    if joined.trim().is_empty() {
        return None;
    }

    if ssh_host_key_failure(&joined) {
        return Some("SSH Host Key 校验失败：请重新扫描并确认服务器指纹。");
    }

    if ssh_logs_indicate_auth_failure(&joined) {
        return Some("SSH 认证失败：请检查用户名、密码/密钥，或服务器是否允许当前认证方式。");
    }

    if joined.contains("connection timed out") || joined.contains("operation timed out") {
        return Some("SSH 连接超时：请检查服务器地址、端口、防火墙或网络连通性。");
    }

    if joined.contains("connection refused") {
        return Some("SSH 连接被拒绝：请确认服务器 SSH 端口正在监听且防火墙允许连接。");
    }

    if joined.contains("could not resolve hostname")
        || joined.contains("name or service not known")
        || joined.contains("nodename nor servname")
        || joined.contains("temporary failure in name resolution")
    {
        return Some("SSH 主机名解析失败：请检查服务器 Host 是否正确。");
    }

    if joined.contains("network is unreachable") || joined.contains("no route to host") {
        return Some("SSH 网络不可达：请检查本机网络或服务器路由。");
    }
    if joined.lines().any(is_ssh_connect_error) {
        return Some("SSH 连接失败：请检查网络、服务器地址和端口。");
    }

    if forwarding_prohibited(&joined) {
        return Some(
            "SSH 反向隧道被服务器拒绝：服务器的 sshd 配置可能禁用了 TCP 转发（AllowTcpForwarding/GatewayPorts），请联系服务器管理员。",
        );
    }

    if joined.contains("remote port forwarding failed")
        || joined.contains("port forwarding failed")
        || joined.contains("cannot listen to port")
    {
        return Some(
            "SSH 反向隧道建立失败：远端端口可能仍被旧 SSH 会话占用，或服务器限制了转发。请稍后重试，持续失败时请检查端口和 sshd 配置。",
        );
    }

    if joined.contains("askpass")
        || joined.contains("read_passphrase")
        || joined.contains("can't open /dev/tty")
    {
        return Some("SSH 密码输入失败：askpass helper 未能向 ssh.exe 提供本次连接密码。");
    }

    None
}

pub(super) fn ssh_host_key_failure(logs: &str) -> bool {
    logs.contains("host key verification failed")
        || logs.contains("remote host identification has changed")
}

pub(super) fn ssh_logs_indicate_auth_failure(joined_lowercase_logs: &str) -> bool {
    // Bare permission errors also occur when the transport, a file, or the
    // remote shell denies access. Require a recognizable SSH login diagnostic.
    joined_lowercase_logs.lines().any(|line| {
        let message = match line.rsplit_once(": ") {
            Some((peer, text)) if peer.contains('@') => text,
            _ => line,
        };
        !is_ssh_connect_error(line)
            && (line.ends_with("number of password prompts exceeded")
                || line.ends_with("too many authentication failures")
                || line == "permission denied, please try again."
                || message
                    .strip_prefix("permission denied (")
                    .and_then(|methods| methods.trim_end_matches('.').strip_suffix(')'))
                    .is_some_and(|methods| {
                        methods.split(',').any(|method| {
                            matches!(
                                method,
                                "publickey"
                                    | "password"
                                    | "keyboard-interactive"
                                    | "hostbased"
                                    | "gssapi-with-mic"
                                    | "gssapi-keyex"
                                    | "none"
                            )
                        })
                    }))
    })
}

pub(super) fn should_forget_saved_password(profile: &Profile, output: &SshStartupOutput) -> bool {
    // Auto-release shares stderr with the remote command. Even a 255 exit and
    // matching diagnostic cannot prove which side sent it. Keep the credential.
    profile.tunnel_mode == TunnelMode::Standard
        && matches!(profile.auth_method, AuthMethod::Password)
        && profile.remember_ssh_password
        && output.exit_code == Some(255)
        && output.signal.is_none()
        && !output.host_key_rejected
        && ssh_logs_indicate_auth_failure(&output.recent_logs.join("\n").to_ascii_lowercase())
}

pub(super) fn forget_saved_password_after_auth_failure(
    app: &AppHandle,
    profile: &Profile,
    output: &SshStartupOutput,
    manager: &TunnelManager,
) {
    if !should_forget_saved_password(profile, output) {
        return;
    }

    match delete_saved_ssh_password(&profile.id) {
        Ok(()) => push_tunnel_log(
            app,
            &manager.logs,
            "INFO",
            Some(&profile.id),
            "已清除认证失败的已保存 SSH 密码。",
        ),
        Err(error) => push_tunnel_log(
            app,
            &manager.logs,
            "WARN",
            Some(&profile.id),
            &format!("清除认证失败的已保存 SSH 密码失败：{error}"),
        ),
    }
}
