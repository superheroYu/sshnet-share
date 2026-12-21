use super::*;

#[tauri::command(async)]
pub(super) fn start_tunnel(
    app: AppHandle,
    state: State<TunnelManager>,
    profile: Profile,
    auth_secret: Option<String>,
) -> Result<TunnelStatus, String> {
    let profile_id = profile.id.clone();
    let result = start_tunnel_inner(
        &app,
        state.inner(),
        profile,
        auth_secret,
        StartRequest::Manual,
    );
    if result.is_err() {
        push_app_event(
            &app,
            state.inner(),
            "ERROR",
            "tunnel",
            "隧道启动失败",
            "启动失败，请查看运行日志获取详情。",
            Some(&profile_id),
        );
    }
    result
}

pub(super) fn emit_status_changed(app: &AppHandle, profile_id: &str, status: &TunnelStatus) {
    let _ = app.emit(
        STATUS_CHANGED_EVENT,
        TunnelStatusChangedEvent {
            profile_id: profile_id.to_string(),
            status: status.clone(),
        },
    );
}

// Only registration, cancellation and publication of the result use lifecycle.
// Proxy discovery, authentication and waiting for OpenSSH run on a worker.
pub(super) struct PendingStart {
    profile: Profile,
    generation: u64,
    child: Option<ManagedChild>,
}

impl PendingStart {
    fn status(&self) -> TunnelStatus {
        let password = matches!(self.profile.auth_method, AuthMethod::Password);
        TunnelStatus {
            tunnel_mode: Some(self.profile.tunnel_mode),
            status: if password {
                "authenticating"
            } else {
                "connecting"
            },
            detail: if password {
                "正在进行 SSH 密码认证。"
            } else {
                "正在建立 SSH 反向隧道。"
            }
            .to_string(),
            pid: None,
            last_connected_at: self.profile.last_connected_at,
        }
    }
}

pub(super) fn pending_status(
    manager: &TunnelManager,
    id: &str,
) -> Result<Option<TunnelStatus>, String> {
    Ok(manager
        .starting
        .lock()
        .map_err(|_| "启动状态锁已损坏".to_string())?
        .get(id)
        .map(PendingStart::status))
}

pub(super) fn register_start(
    manager: &TunnelManager,
    profile: &Profile,
    generation: u64,
) -> Result<TunnelStatus, String> {
    let pending = PendingStart {
        profile: profile.clone(),
        generation,
        child: None,
    };
    let status = pending.status();
    manager
        .failures
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?
        .remove(&profile.id);
    manager
        .starting
        .lock()
        .map_err(|_| "启动状态锁已损坏".to_string())?
        .insert(profile.id.clone(), pending);
    Ok(status)
}

pub(super) enum StartRequest {
    Manual,
    Restore,
    Reconnect(u64),
}

pub(super) fn start_tunnel_inner(
    app: &AppHandle,
    manager: &TunnelManager,
    mut profile: Profile,
    auth_secret: Option<String>,
    request: StartRequest,
) -> Result<TunnelStatus, String> {
    let _lifecycle_guard = manager
        .lifecycle
        .lock()
        .map_err(|_| "隧道生命周期锁已损坏".to_string())?;
    validate_profile(&profile)?;
    if let Some(status) = pending_status(manager, &profile.id)? {
        return Ok(status);
    }
    let previous = match request {
        StartRequest::Reconnect(expected) => Some(prepare_reconnect_start(
            app,
            manager,
            &mut profile,
            expected,
        )?),
        StartRequest::Manual | StartRequest::Restore => {
            cancel_reconnect_for_profile(manager, &profile.id)?;
            matches!(request, StartRequest::Restore).then_some(ReconnectAttempt::RESTORE_START)
        }
    };
    if let Some(status) = current_running_tunnel_status(manager, &profile.id)? {
        return Ok(status);
    }

    let generation = reconnect_generation(manager, &profile.id)?;
    let status = register_start(manager, &profile, generation)?;
    let id = profile.id.clone();
    let handle = app.clone();
    let secret = auth_secret.map(Zeroizing::new);
    let worker = thread::Builder::new()
        .name("ssh-start".into())
        .spawn(move || {
            let state = handle.state::<TunnelManager>();
            let supplied = secret.as_ref().is_some_and(|s| !s.is_empty());
            let mut output = SshStartupOutput::default();
            let result = launch_tunnel(
                &handle,
                state.inner(),
                &profile,
                generation,
                secret,
                &mut output,
            );
            if let Err(error) = finish_start(
                &handle,
                state.inner(),
                &profile,
                generation,
                StartResult {
                    previous,
                    supplied,
                    output,
                    result,
                },
            ) {
                push_tunnel_log(&handle, &state.logs, "ERROR", Some(&profile.id), &error);
            }
        });
    if let Err(error) = worker {
        manager
            .starting
            .lock()
            .map_err(|_| "启动状态锁已损坏".to_string())?
            .remove(&id);
        return Err(format!("创建 SSH 启动任务失败：{error}"));
    }
    emit_status_changed(app, &id, &status);
    Ok(status)
}

struct StartFailure {
    kind: StartFailureKind,
    detail: String,
}

impl From<String> for StartFailure {
    fn from(detail: String) -> Self {
        Self {
            kind: StartFailureKind::Permanent,
            detail,
        }
    }
}

struct StartResult {
    previous: Option<ReconnectAttempt>,
    supplied: bool,
    output: SshStartupOutput,
    result: Result<Option<Zeroizing<String>>, StartFailure>,
}

fn launch_tunnel(
    app: &AppHandle,
    manager: &TunnelManager,
    profile: &Profile,
    generation: u64,
    secret: Option<Zeroizing<String>>,
    output: &mut SshStartupOutput,
) -> Result<Option<Zeroizing<String>>, StartFailure> {
    let resolved = resolve_auth_secret(profile, secret.as_ref().map(|s| s.as_str()))?;
    drop(secret);
    let password = resolved.as_ref().map(|s| s.as_str());
    validate_auth_secret(profile, password)?;
    let known_hosts = known_hosts_path(app)?;
    if known_hosts_status(app, profile)?.status != "trusted" {
        return Err("尚未信任 SSH Host Key，请先扫描并确认服务器指纹。"
            .to_string()
            .into());
    }

    let auto = profile.tunnel_mode == TunnelMode::AutoRelease;
    let effective = if auto {
        validate_auto_proxy(profile).map_err(|detail| StartFailure {
            kind: StartFailureKind::Network,
            detail,
        })?;
        profile.clone()
    } else {
        resolve_local_proxy_for_tunnel(profile).map_err(|detail| StartFailure {
            kind: StartFailureKind::Network,
            detail,
        })?
    };
    if effective.local_proxy_port != profile.local_proxy_port
        || effective.local_proxy_protocol != profile.local_proxy_protocol
    {
        push_tunnel_log(
            app,
            &manager.logs,
            "INFO",
            Some(&profile.id),
            &format!(
                "{} 已自动采用本地代理 127.0.0.1:{} ({:?})",
                profile.name, effective.local_proxy_port, effective.local_proxy_protocol
            ),
        );
    }
    let mut command = hidden_command("ssh");
    command.args(build_ssh_args(&effective, &known_hosts));
    let (sender, receiver) = mpsc::channel();
    let stderr = spawn_pending_ssh(manager, &profile.id, generation, command, password)?;
    push_tunnel_log(
        app,
        &manager.logs,
        "INFO",
        Some(&profile.id),
        &format!("{} 正在启动 ssh.exe 反向隧道", profile.name),
    );
    spawn_output_reader(
        app.clone(),
        manager.logs.clone(),
        Some(profile.id.clone()),
        "ERROR",
        stderr,
        Some(sender),
    );
    if auto {
        let startup = {
            let mut starting = manager
                .starting
                .lock()
                .map_err(|_| "启动状态锁已损坏".to_string())?;
            let managed = starting
                .get_mut(&profile.id)
                .filter(|p| p.generation == generation)
                .and_then(|p| p.child.as_mut())
                .ok_or_else(|| "启动已取消。".to_string())?;
            start_lease(managed, profile.local_proxy_port).map_err(|detail| StartFailure {
                kind: StartFailureKind::HelperUnavailable,
                detail,
            })?
        };
        wait_for_lease(profile, startup, receiver, output, || {
            poll_start(manager, &profile.id, generation)
        })?;
        return Ok(resolved);
    }
    wait_for_ssh_forward(
        profile.remote_proxy_port,
        receiver,
        output,
        SSH_STARTUP_IDLE_TIMEOUT,
        || poll_start(manager, &profile.id, generation),
    )
    .map_err(|detail| StartFailure {
        kind: output.failure_kind(profile.remote_proxy_port),
        detail,
    })?;
    Ok(resolved)
}

const LEASE_UNAVAILABLE: &str =
    "自动释放模式需要服务器允许执行命令，并提供 Python 3.8 或更高版本的 python3。";
const LEASE_START_FAILED: &str = "自动释放助手启动失败，请检查远端 Python 环境和账号权限。";
const LEASE_INVALID_OUTPUT: &str =
    "自动释放助手返回的启动数据无效。请检查远端 shell 启动脚本是否向标准输出写入了额外内容。";
const LEASE_LOST: &str = "自动释放模式未收到有效的心跳，正在关闭本次连接。";

fn wait_for_lease(
    profile: &Profile,
    startup: mpsc::Receiver<LeaseStart>,
    stderr: mpsc::Receiver<String>,
    output: &mut SshStartupOutput,
    mut poll: impl FnMut() -> Result<Option<std::process::ExitStatus>, String>,
) -> Result<(), StartFailure> {
    let port = profile.remote_proxy_port;
    let mut activity = Instant::now();
    let mut exit = None;
    let event = loop {
        match startup.recv_timeout(SSH_STARTUP_CHECK_INTERVAL) {
            Ok(event) => break Some(event),
            Err(mpsc::RecvTimeoutError::Disconnected) => break None,
            Err(mpsc::RecvTimeoutError::Timeout) => {}
        }
        for line in stderr.try_iter() {
            activity = Instant::now();
            output.observe(line, port);
        }
        exit = poll()?;
        if exit.is_some() {
            break startup.recv_timeout(SSH_OUTPUT_FLUSH_DELAY).ok();
        }
        if activity.elapsed() >= SSH_STARTUP_IDLE_TIMEOUT {
            return Err(StartFailure {
                kind: StartFailureKind::Network,
                detail: LEASE_LOST.into(),
            });
        }
    };
    match event {
        Some(LeaseStart::Ready) => Ok(()),
        Some(LeaseStart::Busy) => Err(StartFailure {
            kind: StartFailureKind::RemotePort,
            detail: "自动释放模式的远端端口已被占用，未中断现有连接。".into(),
        }),
        Some(LeaseStart::BindDenied) => Err(StartFailure {
            kind: StartFailureKind::HelperUnavailable,
            detail: "自动释放模式无法绑定远端端口，请检查端口和账号权限。".into(),
        }),
        Some(LeaseStart::Invalid) => Err(StartFailure {
            kind: StartFailureKind::HelperUnavailable,
            detail: LEASE_INVALID_OUTPUT.into(),
        }),
        None => {
            output.collect_exit(port, stderr, exit, poll)?;
            Err(lease_exit_failure(output, port))
        }
    }
}

fn lease_exit_failure(output: &SshStartupOutput, port: u16) -> StartFailure {
    let logs = output.recent_logs.join("\n").to_ascii_lowercase();
    // ssh returns the remote command's status, or 255 on an SSH failure.
    // In particular, a Python PermissionError is not a rejected SSH login.
    let remote_exit = matches!(output.exit_code, Some(0..=254));
    let login_failed = output.exit_code == Some(255) && ssh_logs_indicate_auth_failure(&logs);
    let (kind, detail) = if !remote_exit && (ssh_host_key_failure(&logs) || login_failed) {
        (
            StartFailureKind::Permanent,
            classify_ssh_failure(&output.recent_logs),
        )
    } else if helper_unavailable(&logs) {
        (StartFailureKind::HelperUnavailable, Some(LEASE_UNAVAILABLE))
    } else if remote_exit
        || logs.contains("traceback (most recent call last)")
        || logs.contains("syntaxerror:")
    {
        (
            StartFailureKind::HelperUnavailable,
            Some(LEASE_START_FAILED),
        )
    } else if output.failure_kind(port) == StartFailureKind::Network {
        (
            StartFailureKind::Network,
            classify_ssh_failure(&output.recent_logs),
        )
    } else if logs.contains("permission denied") || logs.contains("access denied") {
        (
            StartFailureKind::HelperUnavailable,
            Some(LEASE_START_FAILED),
        )
    } else {
        (StartFailureKind::Other, None)
    };
    StartFailure {
        kind,
        detail: detail
            .unwrap_or("自动释放模式启动时 SSH 连接已中断。")
            .into(),
    }
}

fn helper_unavailable(logs: &str) -> bool {
    logs.lines().any(|line| {
        line.contains("python3")
            && (line.contains("not found")
                || line.contains("permission denied")
                || line.contains("access denied")
                || line.contains("not recognized"))
    }) || logs.contains("sshnet share requires python")
        || logs.contains("exec request failed")
        || logs.contains("this service allows sftp connections only")
        || logs.contains("this account is currently not available")
}

#[cfg(test)]
#[test]
fn auto_release_distinguishes_shell_and_login_errors_from_interrupted_handshakes() {
    for (message, code, kind) in [
        (
            "sh: 1: python3: not found",
            127,
            StartFailureKind::HelperUnavailable,
        ),
        (
            "bash: python3: Permission denied",
            126,
            StartFailureKind::HelperUnavailable,
        ),
        (
            "exec request failed on channel 0",
            255,
            StartFailureKind::HelperUnavailable,
        ),
        (
            "user@host: Permission denied (publickey).",
            255,
            StartFailureKind::Permanent,
        ),
        (
            "Host key verification failed.",
            255,
            StartFailureKind::Permanent,
        ),
        (
            "profile: Permission denied",
            255,
            StartFailureKind::HelperUnavailable,
        ),
        (
            "Permission denied (password).",
            1,
            StartFailureKind::HelperUnavailable,
        ),
        ("", 1, StartFailureKind::HelperUnavailable),
        (
            "ssh: connect to host 192.0.2.1 port 22: Unknown error",
            255,
            StartFailureKind::Network,
        ),
        (
            "Protocol major versions differ: 2 vs. 1",
            255,
            StartFailureKind::Other,
        ),
    ] {
        let (tx, rx) = mpsc::channel();
        tx.send(message.into()).unwrap();
        drop(tx);
        let (start, events) = mpsc::channel();
        drop(start);
        let mut output = SshStartupOutput::default();
        let mut polls = 0;
        let result = wait_for_lease(&default_profile(), events, rx, &mut output, || {
            polls += 1;
            // Both pipes have closed but Windows still reports a live process.
            #[cfg(windows)]
            let exit = std::os::windows::process::ExitStatusExt::from_raw(code as u32);
            #[cfg(unix)]
            let exit = std::os::unix::process::ExitStatusExt::from_raw(code << 8);
            Ok((polls >= 3).then_some(exit))
        });
        let failure = result.unwrap_err();
        assert_eq!(failure.kind, kind, "{message}");
        assert_eq!(output.exit_code, Some(code));
        if code == 127 {
            assert_eq!(failure.detail, LEASE_UNAVAILABLE);
        }
    }
}

#[cfg(test)]
#[test]
fn auto_release_invalid_output_and_bind_denial_survive_recovery() {
    let profile = Profile {
        tunnel_mode: TunnelMode::AutoRelease,
        reconnect_enabled: true,
        ..default_profile()
    };
    for event in [LeaseStart::Invalid, LeaseStart::BindDenied] {
        let invalid = event == LeaseStart::Invalid;
        let (start, events) = mpsc::channel();
        start.send(event).unwrap();
        let mut output = SshStartupOutput::default();
        let failure = wait_for_lease(&profile, events, mpsc::channel().1, &mut output, || {
            Ok(None)
        })
        .unwrap_err();
        assert_eq!(failure.kind, StartFailureKind::HelperUnavailable);
        if invalid {
            assert_eq!(failure.detail, LEASE_INVALID_OUTPUT);
        }
        assert!(next_reconnect_attempt(&profile, false, None, failure.kind).is_none());
        for previous in [
            ReconnectAttempt::RESTORE_START,
            ReconnectAttempt::FIRST_DISCONNECT,
        ] {
            let retry =
                next_reconnect_attempt(&profile, false, Some(previous), failure.kind).unwrap();
            assert_eq!(retry.number, previous.number + 1);
            assert!(!retry.waiting_for_port);
        }
    }
}

pub(super) fn spawn_pending_ssh(
    manager: &TunnelManager,
    id: &str,
    generation: u64,
    mut command: Command,
    password: Option<&str>,
) -> Result<std::process::ChildStderr, String> {
    let mut starting = manager
        .starting
        .lock()
        .map_err(|_| "启动状态锁已损坏".to_string())?;
    let pending = starting
        .get_mut(id)
        .filter(|p| p.generation == generation)
        .ok_or_else(|| "启动已取消。".to_string())?;
    configure_ssh_auth(&mut command, &pending.profile, password)?;
    let auto = pending.profile.tunnel_mode == TunnelMode::AutoRelease;
    let child = command
        .stdin(if auto { Stdio::piped() } else { Stdio::null() })
        .stdout(if auto { Stdio::piped() } else { Stdio::null() })
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| format!("启动 ssh.exe 失败：{error}"))?;
    // Keep the requested target even if discovery chose a different local proxy.
    let mut managed = ManagedChild::new(child, pending.profile.clone())?;
    let stderr = managed
        .child
        .stderr
        .take()
        .ok_or_else(|| "无法读取 ssh.exe 输出".to_string())?;
    pending.child = Some(managed);
    Ok(stderr)
}

pub(super) fn poll_start(
    manager: &TunnelManager,
    id: &str,
    generation: u64,
) -> Result<Option<std::process::ExitStatus>, String> {
    manager
        .starting
        .lock()
        .map_err(|_| "启动状态锁已损坏".to_string())?
        .get_mut(id)
        .filter(|p| p.generation == generation)
        .and_then(|p| p.child.as_mut())
        .ok_or_else(|| "启动已取消。".to_string())?
        .try_wait()
        .map_err(|error| format!("读取 ssh.exe 状态失败：{error}"))
}

fn finish_start(
    app: &AppHandle,
    manager: &TunnelManager,
    profile: &Profile,
    generation: u64,
    completion: StartResult,
) -> Result<(), String> {
    let _guard = manager
        .lifecycle
        .lock()
        .map_err(|_| "隧道生命周期锁已损坏".to_string())?;
    let id = &profile.id;
    let mut child = {
        let mut starting = manager
            .starting
            .lock()
            .map_err(|_| "启动状态锁已损坏".to_string())?;
        if starting.get(id).is_none_or(|p| p.generation != generation) {
            // A stop or replacement owns this process now. Ignore all late output,
            // including authentication errors that would otherwise delete a credential.
            return Ok(());
        }
        starting.remove(id).and_then(|p| p.child)
    };
    let result = completion.result.and_then(|secret| {
        let mut managed = child
            .take()
            .ok_or_else(|| "SSH 启动进程已不存在。".to_string())?;
        if managed.lease.as_ref().is_some_and(LeaseHealth::failed) {
            // Keep ownership in the failure path so the stale ssh.exe is reaped.
            child = Some(managed);
            return Err(StartFailure {
                kind: StartFailureKind::Network,
                detail: LEASE_LOST.into(),
            });
        }
        if let Some(exit) = managed.try_wait().map_err(|error| error.to_string())? {
            return Err(StartFailure {
                kind: StartFailureKind::Network,
                detail: format!("ssh.exe 已退出：{exit}"),
            });
        }
        Ok((managed, secret))
    });
    let status = match result {
        Ok((managed, secret)) => {
            publish_running(app, manager, managed, secret.as_ref().map(|s| s.as_str()))?
        }
        Err(failure) => {
            if let Some(mut child) = child {
                if child.kill().is_ok() {
                    let _ = child.wait();
                }
            }
            if failure.kind == StartFailureKind::Permanent {
                forget_saved_password_after_auth_failure(app, profile, &completion.output, manager);
            }
            push_tunnel_log(app, &manager.logs, "ERROR", Some(id), &failure.detail);
            let attempt = next_reconnect_attempt(
                profile,
                completion.supplied,
                completion.previous,
                failure.kind,
            );
            let status = if let Some(attempt) = attempt {
                schedule_reconnect_checked(
                    app,
                    manager,
                    profile.clone(),
                    attempt,
                    &failure.detail,
                    Some(generation),
                )?
            } else {
                TunnelStatus {
                    status: "failed",
                    tunnel_mode: None,
                    detail: failure.detail,
                    pid: None,
                    last_connected_at: profile.last_connected_at,
                }
            };
            if status.status == "failed" {
                remember_failure(app, manager, id, &status)?;
            } else {
                set_resume_profile(app, manager, id, true);
            }
            status
        }
    };
    emit_status_changed(app, id, &status);
    Ok(())
}

fn remember_failure(
    app: &AppHandle,
    manager: &TunnelManager,
    id: &str,
    status: &TunnelStatus,
) -> Result<(), String> {
    set_resume_profile(app, manager, id, false);
    manager
        .failures
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?
        .insert(id.to_string(), status.clone());
    push_app_event(
        app,
        manager,
        "ERROR",
        "tunnel",
        "隧道启动失败",
        "启动失败，请查看运行日志获取详情。",
        Some(id),
    );
    Ok(())
}

fn publish_running(
    app: &AppHandle,
    manager: &TunnelManager,
    mut child: ManagedChild,
    password: Option<&str>,
) -> Result<TunnelStatus, String> {
    let pid = child.id();
    let now = current_time_millis();
    child.last_connected_at = Some(now);
    child.profile.last_connected_at = Some(now);
    let profile = child.profile.clone();
    let id = &profile.id;
    manager
        .children
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?
        .insert(id.clone(), child);
    if let Err(error) = record_profile_last_connected_at(app, manager, id, now) {
        push_tunnel_log(
            app,
            &manager.logs,
            "WARN",
            Some(id),
            &format!("记录最后一次连接时间失败：{error}"),
        );
    }
    if profile.remember_ssh_password {
        if let Some(password) = password {
            if let Err(error) = save_saved_ssh_password(&profile, password) {
                push_tunnel_log(
                    app,
                    &manager.logs,
                    "WARN",
                    Some(id),
                    &format!("SSH 密码保存失败：{error}"),
                );
            }
        }
    }
    set_resume_profile(
        app,
        manager,
        id,
        current_reconnect_profile(app, &profile)?.is_some(),
    );
    push_tunnel_log(
        app,
        &manager.logs,
        "INFO",
        Some(id),
        &format!("{} SSH 反向隧道已启动，pid={pid}", profile.name),
    );
    Ok(TunnelStatus {
        status: "running",
        tunnel_mode: Some(profile.tunnel_mode),
        detail: format!("{} SSH 反向隧道已启动。", profile.name),
        pid: Some(pid),
        last_connected_at: Some(now),
    })
}

pub(super) fn current_running_tunnel_status(
    manager: &TunnelManager,
    profile_id: &str,
) -> Result<Option<TunnelStatus>, String> {
    let mut guard = manager
        .children
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?;

    if let Some(child) = guard.get_mut(profile_id) {
        if child.lease.as_ref().is_some_and(LeaseHealth::failed) {
            let _ = child.kill();
        }
        if child
            .try_wait()
            .map_err(|error| format!("读取隧道状态失败：{error}"))?
            .is_none()
        {
            return Ok(Some(TunnelStatus {
                status: "running",
                tunnel_mode: Some(child.profile.tunnel_mode),
                detail: "隧道已经在运行。".to_string(),
                pid: Some(child.id()),
                last_connected_at: child.last_connected_at,
            }));
        }
        guard.remove(profile_id);
    }

    Ok(None)
}

#[tauri::command(async)]
pub(super) fn stop_tunnel(
    app: AppHandle,
    state: State<TunnelManager>,
    profile_id: Option<String>,
) -> Result<TunnelStatus, String> {
    let profile_id = resolve_profile_id_arg(state.inner(), profile_id)?;
    let result = stop_tunnel_inner(&app, state.inner(), &profile_id);
    if result.is_err() {
        push_app_event(
            &app,
            state.inner(),
            "ERROR",
            "tunnel",
            "隧道停止失败",
            "停止失败，请查看运行日志获取详情。",
            Some(&profile_id),
        );
    }
    result
}

pub(super) fn stop_tunnel_inner(
    app: &AppHandle,
    manager: &TunnelManager,
    profile_id: &str,
) -> Result<TunnelStatus, String> {
    let _lifecycle_guard = manager
        .lifecycle
        .lock()
        .map_err(|_| "隧道生命周期锁已损坏".to_string())?;
    let status = stop_tunnel_without_lifecycle(app, manager, profile_id)?;
    set_resume_profile(app, manager, profile_id, false);
    emit_status_changed(app, profile_id, &status);
    Ok(status)
}

pub(super) fn cancel_pending_start(
    manager: &TunnelManager,
    profile_id: &str,
) -> Result<(), String> {
    let pending = manager
        .starting
        .lock()
        .map_err(|_| "启动状态锁已损坏".to_string())?
        .remove(profile_id);
    if let Some(mut child) = pending.and_then(|task| task.child) {
        // Never put a cancelled, unconfirmed child into the running map.
        if child.kill().is_ok() {
            let _ = child.wait();
        }
    }
    Ok(())
}

// Called with lifecycle and store_lock held. A saved edit must not allow an old
// worker to reconnect to a different target or publish an obsolete credential.
pub(super) fn reconcile_tunnels_after_save(
    app: &AppHandle,
    manager: &TunnelManager,
    previous: &[Profile],
    current: &[Profile],
) -> Result<(), String> {
    for old in previous {
        let id = &old.id;
        let updated = current.iter().find(|p| p.id == *id);
        let running = manager
            .children
            .lock()
            .map_err(|_| "隧道状态锁已损坏".to_string())?
            .get(id)
            .map(|child| child.profile.clone());
        if let Some(new) = updated {
            if same_resume_target(old, new) && old.reconnect_enabled == new.reconnect_enabled {
                continue;
            }
            if let Some(running) = running {
                set_resume_profile(
                    app,
                    manager,
                    id,
                    can_resume(new) && same_resume_target(&running, new),
                );
                continue;
            }
            if same_resume_target(old, new) && can_resume(new) {
                continue;
            }
        }
        let status = stop_tunnel_without_lifecycle(app, manager, id)?;
        emit_status_changed(app, id, &status);
    }
    Ok(())
}

pub(super) fn stop_tunnel_without_lifecycle(
    app: &AppHandle,
    manager: &TunnelManager,
    profile_id: &str,
) -> Result<TunnelStatus, String> {
    cancel_reconnect_for_profile(manager, profile_id)?;
    cancel_pending_start(manager, profile_id)?;
    manager
        .failures
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?
        .remove(profile_id);
    let mut guard = manager
        .children
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?;

    let Some(mut child) = guard.remove(profile_id) else {
        drop(guard);
        return Ok(TunnelStatus {
            status: "stopped",
            tunnel_mode: None,
            detail: "没有正在运行的隧道。".to_string(),
            pid: None,
            last_connected_at: profile_last_connected_at(app, profile_id),
        });
    };
    drop(guard);

    let pid = child.id();
    if child
        .try_wait()
        .map_err(|error| format!("读取隧道状态失败：{error}"))?
        .is_none()
    {
        if let Err(error) = child.kill() {
            manager
                .children
                .lock()
                .map_err(|_| "隧道状态锁已损坏".to_string())?
                .insert(profile_id.to_string(), child);
            return Err(format!("停止 ssh.exe 失败：{error}"));
        }
    }
    let _ = child.wait();
    push_tunnel_log(
        app,
        &manager.logs,
        "INFO",
        Some(profile_id),
        &format!("SSH 反向隧道已停止，pid={pid}"),
    );

    Ok(TunnelStatus {
        status: "stopped",
        tunnel_mode: None,
        detail: "SSH 反向隧道已停止。".to_string(),
        pid: Some(pid),
        last_connected_at: child
            .last_connected_at
            .or_else(|| profile_last_connected_at(app, profile_id)),
    })
}

#[tauri::command(async)]
pub(super) fn stop_all_tunnels(
    app: AppHandle,
    state: State<TunnelManager>,
) -> Result<Vec<TunnelStatus>, String> {
    stop_all_tunnels_inner(&app, state.inner())
}

pub(super) fn stop_all_tunnels_inner(
    app: &AppHandle,
    manager: &TunnelManager,
) -> Result<Vec<TunnelStatus>, String> {
    shutdown_tunnels(app, manager, false)
}

pub(super) fn shutdown_tunnels(
    app: &AppHandle,
    manager: &TunnelManager,
    preserve_resume: bool,
) -> Result<Vec<TunnelStatus>, String> {
    let _lifecycle_guard = manager
        .lifecycle
        .lock()
        .map_err(|_| "隧道生命周期锁已损坏".to_string())?;
    if !preserve_resume {
        clear_resume_profiles(app, manager);
    }
    let cancelled_reconnect_profiles = cancel_all_reconnect_tasks(manager)?;
    let mut profile_ids = {
        let guard = manager
            .children
            .lock()
            .map_err(|_| "隧道状态锁已损坏".to_string())?;
        guard.keys().cloned().collect::<Vec<_>>()
    };
    profile_ids.extend(
        manager
            .starting
            .lock()
            .map_err(|_| "启动状态锁已损坏".to_string())?
            .keys()
            .cloned(),
    );
    let mut seen_profile_ids = profile_ids.iter().cloned().collect::<HashSet<_>>();
    for profile in cancelled_reconnect_profiles {
        if seen_profile_ids.insert(profile.id.clone()) {
            profile_ids.push(profile.id);
        }
    }

    let mut statuses = Vec::new();
    for profile_id in profile_ids {
        let status = stop_tunnel_without_lifecycle(app, manager, &profile_id)?;
        emit_status_changed(app, &profile_id, &status);
        statuses.push(status);
    }
    Ok(statuses)
}

#[tauri::command(async)]
pub(super) fn get_tunnel_status(
    app: AppHandle,
    state: State<TunnelManager>,
    profile_id: Option<String>,
) -> Result<TunnelStatus, String> {
    let profile_id = resolve_profile_id_arg(state.inner(), profile_id)?;
    refresh_single_tunnel_status(&app, state.inner(), &profile_id)
}

pub(super) fn refresh_single_tunnel_status(
    app: &AppHandle,
    manager: &TunnelManager,
    profile_id: &str,
) -> Result<TunnelStatus, String> {
    let _lifecycle_guard = manager
        .lifecycle
        .lock()
        .map_err(|_| "隧道生命周期锁已损坏".to_string())?;
    if let Some(status) = pending_status(manager, profile_id)? {
        return Ok(status);
    }
    let mut exited = None;
    let mut guard = manager
        .children
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?;

    if let Some(child) = guard.get_mut(profile_id) {
        let lease_failed = child.lease.as_ref().is_some_and(LeaseHealth::failed);
        if lease_failed && child.kill().is_ok() {
            let _ = child.wait();
        }
        if let Some(exit_status) = child
            .try_wait()
            .map_err(|error| format!("读取隧道状态失败：{error}"))?
        {
            let profile = child.profile.clone();
            let detail = if lease_failed {
                LEASE_LOST.to_string()
            } else {
                format!("ssh.exe 已退出：{exit_status}")
            };
            guard.remove(profile_id);
            exited = Some((profile, detail));
        } else {
            return Ok(TunnelStatus {
                status: "running",
                tunnel_mode: Some(child.profile.tunnel_mode),
                detail: "SSH 反向隧道正在运行。".to_string(),
                pid: Some(child.id()),
                last_connected_at: child.last_connected_at,
            });
        }
    }
    drop(guard);

    if let Some((profile, detail)) = exited {
        push_tunnel_log(app, &manager.logs, "ERROR", Some(profile_id), &detail);
        let status = handle_exited_tunnel(app, manager, profile, &detail)?;
        emit_status_changed(app, profile_id, &status);
        let is_reconnecting = status.status == "reconnecting";
        set_resume_profile(app, manager, profile_id, is_reconnecting);
        if !is_reconnecting {
            manager
                .failures
                .lock()
                .map_err(|_| "隧道状态锁已损坏".to_string())?
                .insert(profile_id.to_string(), status.clone());
        }
        push_app_event(
            app,
            manager,
            if is_reconnecting { "WARN" } else { "ERROR" },
            "tunnel",
            if is_reconnecting {
                "隧道已断开，正在重连"
            } else {
                "隧道已断开"
            },
            if is_reconnecting {
                "连接意外断开，已进入自动重连。"
            } else {
                "连接意外断开，请查看运行日志获取详情。"
            },
            Some(profile_id),
        );
        return Ok(status);
    }

    if let Some(status) = reconnect_status(manager, profile_id)? {
        return Ok(status);
    }
    if let Some(status) = manager
        .failures
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?
        .get(profile_id)
        .cloned()
    {
        return Ok(status);
    }
    Ok(TunnelStatus {
        status: "stopped",
        tunnel_mode: None,
        detail: "隧道未启动。".to_string(),
        pid: None,
        last_connected_at: profile_last_connected_at(app, profile_id),
    })
}
