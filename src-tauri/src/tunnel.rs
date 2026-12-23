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
    password_discarded: bool,
}

impl PendingStart {
    // A successful start saves the password again even if it was read from the
    // credential, because 0.1.4 saved it without the port.
    fn password_to_save<'a>(&self, password: Option<&'a str>) -> Option<&'a str> {
        password.filter(|_| !self.password_discarded)
    }

    fn status(&self) -> TunnelStatus {
        let password = matches!(self.profile.auth_method, AuthMethod::Password);
        TunnelStatus {
            tunnel_mode: Some(self.profile.tunnel_mode),
            flow_control: Some(self.profile.flow_control),
            active_endpoint: Some(ActiveEndpoint::from(&self.profile)),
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
        password_discarded: false,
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

// Called under the lifecycle lock. The user has cleared the saved password while
// this start is running. The start goes on, but must not save it again.
pub(super) fn discard_start_password(manager: &TunnelManager, id: &str) -> Result<(), String> {
    if let Some(pending) = manager
        .starting
        .lock()
        .map_err(|_| "启动状态锁已损坏".to_string())?
        .get_mut(id)
    {
        pending.password_discarded = true;
    }
    Ok(())
}

pub(super) enum StartRequest {
    Manual,
    // Starts every saved profile at once. It shows no sign that the user has
    // checked a replaced proxy, so it cannot approve one. Carries the reconnect
    // generation of the profile at the click.
    Bulk(u64),
    Restore,
    Reconnect(u64),
}

// `clicked` holds the reconnect generations at the click. A stop, deletion or
// changed target takes the lifecycle lock and bumps the generation, also if it
// gets the lock first. An ID without a generation has the first one. Asking for
// it registers the ID, so that "stop all" bumps a profile that never ran.
pub(super) fn snapshot_saved_profiles(
    manager: &TunnelManager,
    clicked: &HashMap<String, u64>,
    load: impl FnOnce() -> Result<Vec<Profile>, String>,
) -> Result<Vec<(Profile, u64)>, String> {
    let _lifecycle_guard = manager
        .lifecycle
        .lock()
        .map_err(|_| "隧道生命周期锁已损坏".to_string())?;
    load()?
        .into_iter()
        .map(|profile| {
            reconnect_generation(manager, &profile.id)?;
            let generation = clicked.get(&profile.id).copied().unwrap_or(0);
            Ok((profile, generation))
        })
        .collect()
}

const PROFILE_DELETED: &str = "该配置已被删除，未启动隧道。";
const START_OUTDATED: &str = "启动前已停止或更改，未启动。";

enum StartPlan {
    // Nothing to start. The status is what the caller gets.
    Report(TunnelStatus),
    // Continues the counters of an earlier attempt, if there is one.
    Launch(Option<ReconnectAttempt>),
}

// Called under the lifecycle lock for every start that is not a scheduled
// retry. `load` reads the saved profiles.
fn plan_new_start(
    manager: &TunnelManager,
    profile: &mut Profile,
    request: &StartRequest,
    load: impl FnOnce() -> Result<Vec<Profile>, String>,
) -> Result<StartPlan, String> {
    if let StartRequest::Bulk(expected) = request {
        if reconnect_generation(manager, &profile.id)? != *expected {
            return outdated_start_status(manager, profile).map(StartPlan::Report);
        }
    }
    let saved = match request {
        StartRequest::Manual => load().ok(),
        StartRequest::Bulk(_) => match load() {
            Ok(saved) => Some(saved),
            // The copy from the click may name a target that was replaced since.
            Err(error) => {
                let status = outdated_start_status(manager, profile)?;
                if status.status == "stopped" {
                    return Err(error);
                }
                return Ok(StartPlan::Report(status));
            }
        },
        // The caller has read the list just now.
        StartRequest::Restore | StartRequest::Reconnect(_) => None,
    };
    if let Some(saved) = saved {
        let current = saved.into_iter().find(|p| p.id == profile.id);
        match (request, current) {
            (StartRequest::Manual, None) => return Err(PROFILE_DELETED.into()),
            (StartRequest::Bulk(_), Some(current)) if same_resume_target(&current, profile) => {
                *profile = current;
            }
            // The edit of a running tunnel does not bump the generation.
            (StartRequest::Bulk(_), _) => {
                return outdated_start_status(manager, profile).map(StartPlan::Report);
            }
            _ => {}
        }
    }
    validate_profile(profile)?;
    check_proxy_scope(profile)?;
    let previous = match request {
        StartRequest::Restore => Some(ReconnectAttempt::RESTORE_START),
        // Preparing the start cancels this retry. Without its history, a failure
        // that is only retried after an earlier connection would end it for good.
        StartRequest::Bulk(_) => scheduled_attempt(manager, profile)?,
        StartRequest::Manual | StartRequest::Reconnect(_) => None,
    };
    Ok(match prepare_new_start(manager, profile, request)? {
        Some(status) => StartPlan::Report(status),
        None => StartPlan::Launch(previous),
    })
}

// "Start all" read its list before the user stopped, deleted or changed this
// profile. Reports what is active now and changes nothing. An exited child still
// belongs to the monitor.
fn outdated_start_status(
    manager: &TunnelManager,
    profile: &Profile,
) -> Result<TunnelStatus, String> {
    let running = match manager
        .children
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?
        .get_mut(&profile.id)
    {
        Some(child) => running_status(child)?,
        None => None,
    };
    if let Some(status) = running {
        return Ok(status);
    }
    if let Some(status) = reconnect_status(manager, &profile.id)? {
        return Ok(status);
    }
    Ok(TunnelStatus {
        status: "stopped",
        tunnel_mode: None,
        flow_control: None,
        active_endpoint: None,
        detail: START_OUTDATED.to_string(),
        pid: None,
        last_connected_at: profile.last_connected_at,
    })
}

// Called by plan_new_start(). Returns the live status if the tunnel is already
// running.
pub(super) fn prepare_new_start(
    manager: &TunnelManager,
    profile: &Profile,
    request: &StartRequest,
) -> Result<Option<TunnelStatus>, String> {
    let id = &profile.id;
    // Clicking Start on an already live tunnel is not a new grant.
    let retry = matches!(request, StartRequest::Bulk(_)).then_some(profile);
    if let Some(status) = current_running_tunnel_status(manager, id, retry)? {
        // The monitor continues this retry once the replaced proxy is verified.
        if status.status != "running" && proxy_reconfirmation_required(manager, id) {
            return Err(PROXY_RECONFIRM.into());
        }
        return Ok(Some(status));
    }
    let approves_proxy = matches!(request, StartRequest::Manual);
    if !approves_proxy && proxy_reconfirmation_required(manager, id) {
        return Err(PROXY_RECONFIRM.into());
    }
    cancel_reconnect_for_profile(manager, id)?;
    if approves_proxy {
        clear_listener_pin(manager, id)?;
        manager
            .proxy_reconfirm
            .lock()
            .map_err(|_| "代理授权状态锁已损坏".to_string())?
            .remove(id);
    }
    Ok(None)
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
    if let Some(status) = pending_status(manager, &profile.id)? {
        return Ok(status);
    }
    let previous = match request {
        StartRequest::Reconnect(expected) => {
            if proxy_reconfirmation_required(manager, &profile.id) {
                return Err(PROXY_RECONFIRM.into());
            }
            // Reads the saved profile again and validates that copy.
            Some(prepare_reconnect_start(
                app,
                manager,
                &mut profile,
                expected,
            )?)
        }
        StartRequest::Manual | StartRequest::Bulk(_) | StartRequest::Restore => {
            // profiles.json is only written under lifecycle, so this needs no store_lock.
            let load = || load_profiles_inner(app);
            match plan_new_start(manager, &mut profile, &request, load)? {
                StartPlan::Report(status) => return Ok(status),
                StartPlan::Launch(previous) => previous,
            }
        }
    };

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

impl From<(StartFailureKind, String)> for StartFailure {
    fn from((kind, detail): (StartFailureKind, String)) -> Self {
        Self { kind, detail }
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
    require_trusted_host(&known_hosts, known_hosts_status(app, profile))?;

    let auto = profile.tunnel_mode == TunnelMode::AutoRelease;
    let owner = ProxyOwner::verify(app, profile, generation)?;
    let relay = (!auto)
        .then(|| StandardRelay::start(owner.clone()))
        .transpose()
        .map_err(|e| StartFailure {
            kind: StartFailureKind::ProxyRetry,
            detail: format!("无法启动本地代理转发保护：{e}"),
        })?;
    // Only ssh.exe sees the private relay port. The checked profile, resume
    // digest and displayed endpoint always refer to the original local proxy.
    let mut target = profile.clone();
    if let Some(relay) = &relay {
        target.local_proxy_port = relay.port();
    }
    let mut command = hidden_command("ssh");
    command.args(build_ssh_args(&target, &known_hosts));
    let (sender, receiver) = mpsc::channel();
    let stderr = spawn_pending_ssh(manager, &profile.id, generation, command, password)?;
    {
        let mut starting = manager
            .starting
            .lock()
            .map_err(|_| "启动状态锁已损坏".to_string())?;
        let child = starting
            .get_mut(&profile.id)
            .filter(|p| p.generation == generation)
            .and_then(|p| p.child.as_mut())
            .ok_or_else(|| "启动已取消。".to_string())?;
        child.proxy_owner = Some(owner);
        child.relay = relay;
    }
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
            start_lease(managed).map_err(|detail| StartFailure {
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

// Only a file that was read, or that does not exist, proves that the user has to
// confirm the host key.
fn require_trusted_host(
    path: &Path,
    status: Result<KnownHostsStatus, String>,
) -> Result<(), StartFailure> {
    let status = status.map_err(|error| (StartFailureKind::StorageUnreadable, error))?;
    if status.status == "trusted" {
        return Ok(());
    }
    // Path::exists() also reports an inaccessible file as missing.
    match fs::metadata(path) {
        Err(error) if !matches!(error.raw_os_error(), Some(2 | 3)) => Err((
            StartFailureKind::StorageUnreadable,
            format!("读取 known_hosts 失败 {}：{error}", path.display()),
        )
            .into()),
        _ => Err("尚未信任 SSH Host Key，请先扫描并确认服务器指纹。"
            .to_string()
            .into()),
    }
}

const LEASE_UNAVAILABLE: &str =
    "自动释放模式需要服务器允许执行命令，并提供 Python 3.8 或更高版本的 python3。";
const LEASE_START_FAILED: &str = "自动释放助手启动失败，请检查远端 Python 环境和账号权限。";
const LEASE_INVALID_OUTPUT: &str =
    "自动释放助手返回的启动数据无效。请检查远端 shell 启动脚本是否向标准输出写入了额外内容。";
const LEASE_LOST: &str = "自动释放模式未收到有效的心跳，正在关闭本次连接。";
// Start this deadline only after OpenSSH dispatches the remote command. The
// longer pre-authentication idle timeout still covers a slow key or MFA prompt.
fn lease_start_finished(output: &SshStartupOutput, timeout: u16) -> bool {
    output.session_ended
        || output
            .command_sent
            .is_some_and(|sent| sent.elapsed() >= Duration::from_secs(timeout.into()))
        || output.signal == Some(SshStartupSignal::Authenticated)
            && helper_unavailable(&output.recent_logs.join("\n").to_ascii_lowercase())
}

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
        let mut stderr_closed = false;
        // A noisy command must not starve the readiness or cancellation checks.
        for _ in 0..64 {
            match stderr.try_recv() {
                Ok(line) => {
                    activity = Instant::now();
                    output.observe(line, port);
                }
                Err(mpsc::TryRecvError::Empty) => break,
                Err(mpsc::TryRecvError::Disconnected) => {
                    stderr_closed = true;
                    break;
                }
            }
        }
        exit = poll()?;
        // On Windows, ssh.exe can outlive the remote command while waiting on
        // its stdin pipe. Allow queued stdout frames to win the exit race.
        if exit.is_some()
            || stderr_closed
            || lease_start_finished(output, profile.helper_startup_timeout_seconds)
        {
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
            if exit.is_none()
                && !output.session_ended
                && output.command_sent.is_some_and(|sent| {
                    sent.elapsed()
                        >= Duration::from_secs(profile.helper_startup_timeout_seconds.into())
                })
            {
                return Err(StartFailure {
                    kind: StartFailureKind::HelperUnavailable,
                    detail:
                        "自动释放助手启动超时，请检查远端启动脚本或在高级选项中延长助手启动超时。"
                            .into(),
                });
            }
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
    let login_failed = output.signal.is_none()
        && output.exit_code == Some(255)
        && ssh_logs_indicate_auth_failure(&logs);
    let (kind, detail) = if output.host_key_rejected || login_failed {
        (
            StartFailureKind::Permanent,
            classify_ssh_failure(&output.recent_logs),
        )
    } else if helper_unavailable(&logs) {
        (StartFailureKind::HelperUnavailable, Some(LEASE_UNAVAILABLE))
    } else if remote_exit
        || output.session_ended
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
    } else if output.signal == Some(SshStartupSignal::Authenticated)
        || logs.contains("permission denied")
        || logs.contains("access denied")
    {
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
fn lease_command_timeout_does_not_shorten_login_or_require_process_exit() {
    let mut output = SshStartupOutput::default();
    output.observe(
        "debug1: Next authentication method: publickey".into(),
        27890,
    );
    assert!(!lease_start_finished(&output, 30));
    output.observe("Authenticated to server using publickey.".into(), 27890);
    assert!(!lease_start_finished(&output, 30));
    output.observe("debug1: Sending command: helper".into(), 27890);
    assert!(output.command_sent.is_some());
    assert!(!lease_start_finished(&output, 30));
    assert!(!output
        .recent_logs
        .iter()
        .any(|line| line.contains("helper")));
    output.command_sent = Some(Instant::now() - Duration::from_secs(20));
    assert!(lease_start_finished(&output, 15));
    assert!(!lease_start_finished(&output, 30));
    output.command_sent = Some(Instant::now() - Duration::from_secs(30));
    assert!(!lease_start_finished(&output, 180));
    assert!(lease_start_finished(&output, 30));
    for terminal in [
        "debug1: client_input_channel_req: channel 0 rtype exit-status reply 0",
        "debug1: Exit status 127",
        "sh: python3: not found",
        "exec request failed on channel 0",
    ] {
        let mut output = SshStartupOutput::default();
        output.observe("debug1: Sending command: helper".into(), 27890);
        output.observe(terminal.into(), 27890);
        assert!(lease_start_finished(&output, 30), "{terminal}");
    }
}

#[cfg(test)]
#[test]
fn post_login_stderr_cannot_reclassify_a_remote_failure_as_login_rejection() {
    for line in [
        "user@host: Permission denied (password).",
        "Host key verification failed.",
        "Received disconnect: Too many authentication failures",
    ] {
        let mut output = SshStartupOutput::default();
        output.observe("Authenticated to host using password.".into(), 27890);
        for _ in 0..10 {
            output.observe("remote startup output".into(), 27890);
        }
        output.observe(line.into(), 27890);
        output.exit_code = Some(255);
        assert_eq!(
            lease_exit_failure(&output, 27890).kind,
            StartFailureKind::HelperUnavailable
        );
    }
    let mut denied = SshStartupOutput::default();
    denied.observe("Host key verification failed.".into(), 27890);
    for _ in 0..10 {
        denied.observe("additional output".into(), 27890);
    }
    assert_eq!(
        lease_exit_failure(&denied, 27890).kind,
        StartFailureKind::Permanent
    );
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

#[cfg(test)]
#[test]
fn only_an_unreadable_known_hosts_file_is_retried() {
    let missing = env::temp_dir().join("sshnet-no-such-folder/known_hosts");
    let status = |status| {
        Ok(KnownHostsStatus {
            status,
            detail: String::new(),
            marker: String::new(),
            path: String::new(),
            trusted_keys: Vec::new(),
            trusted_key_set_id: String::new(),
        })
    };
    assert!(require_trusted_host(&missing, status("trusted")).is_ok());
    let unreadable = "读取 known_hosts 失败 C:/x：os error 32".to_string();
    let failure = require_trusted_host(&missing, Err(unreadable.clone())).unwrap_err();
    assert_eq!(failure.kind, StartFailureKind::StorageUnreadable);
    assert_eq!(failure.detail, unreadable);
    // No file, and a file without this server.
    for path in [&missing, &env::temp_dir()] {
        let failure = require_trusted_host(path, status("missing")).unwrap_err();
        assert_eq!(failure.kind, StartFailureKind::Permanent);
    }
    // known_hosts_status() calls a file missing if it cannot inspect the path.
    let failure = require_trusted_host(Path::new("bad\0path"), status("missing")).unwrap_err();
    assert_eq!(failure.kind, StartFailureKind::StorageUnreadable);

    // A first start shows the error itself, or retries if the user enabled it.
    // An unreadable profile store behaves the same way.
    let mut profile = default_profile();
    for kind in [
        StartFailureKind::StorageUnreadable,
        StartFailureKind::ProfileUnreadable,
    ] {
        profile.reconnect_enabled = false;
        assert!(next_reconnect_attempt(&profile, false, None, kind).is_none());
        profile.reconnect_enabled = true;
        let retry = next_reconnect_attempt(&profile, false, None, kind).unwrap();
        assert_eq!(retry.number, 1);
        assert!(!retry.waiting_for_port);
    }
}

#[cfg(all(test, windows))]
fn idle_child(profile: &Profile) -> ManagedChild {
    let mut command = hidden_command("cmd");
    command
        .args(["/D", "/K"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null());
    ManagedChild::new(command.spawn().unwrap(), profile.clone()).unwrap()
}

#[cfg(all(test, windows))]
#[test]
fn a_tunnel_with_a_failed_lease_is_gone_after_one_check() {
    let mut child = idle_child(&default_profile());
    assert!(poll_child(&mut child, false).unwrap().is_none());
    assert!(poll_child(&mut child, true).unwrap().is_some());
}

#[cfg(all(test, windows))]
#[test]
fn saved_reconnect_settings_reach_a_running_tunnel_with_the_same_target() {
    let manager = TunnelManager::default();
    let live = default_profile();
    let id = &live.id;
    manager
        .children
        .lock()
        .unwrap()
        .insert(id.clone(), idle_child(&live));
    register_start(&manager, &live, 0).unwrap();
    // The store cannot be read when SSH drops.
    let after_drop = || {
        let running = manager.children.lock().unwrap()[id].profile.clone();
        let starting = manager.starting.lock().unwrap()[id].profile.clone();
        [running, starting]
            .map(|p| retry_profile(Err(String::new()), &p).map(|p| p.reconnect_interval_seconds))
    };
    let mut saved = Profile {
        reconnect_enabled: true,
        reconnect_interval_seconds: 45,
        ..live.clone()
    };
    copy_reconnect_settings(&manager, &saved).unwrap();
    assert_eq!(after_drop(), [Some(45); 2]);
    saved.reconnect_enabled = false;
    copy_reconnect_settings(&manager, &saved).unwrap();
    assert_eq!(after_drop(), [None; 2]);
    // The settings of another target do not apply to this connection.
    saved.reconnect_enabled = true;
    saved.ssh_host = "other.example".into();
    copy_reconnect_settings(&manager, &saved).unwrap();
    assert_eq!(after_drop(), [None; 2]);
    let mut child = manager.children.lock().unwrap().remove(id).unwrap();
    child.kill_and_wait().unwrap();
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

// Returns None if a stop or a replacement owns this start now.
fn take_finished_start(
    manager: &TunnelManager,
    id: &str,
    generation: u64,
) -> Result<Option<PendingStart>, String> {
    let mut starting = manager
        .starting
        .lock()
        .map_err(|_| "启动状态锁已损坏".to_string())?;
    if starting.get(id).is_none_or(|p| p.generation != generation) {
        return Ok(None);
    }
    Ok(starting.remove(id))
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
    if reconnect_generation(manager, id)? != generation {
        return Ok(());
    }
    let Some(mut pending) = take_finished_start(manager, id, generation)? else {
        // Ignore all late output, including authentication errors that would
        // otherwise delete a credential.
        return Ok(());
    };
    let mut child = pending.child.take();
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
            let password = pending.password_to_save(secret.as_ref().map(|s| s.as_str()));
            publish_running(app, manager, managed, password)?
        }
        Err(failure) => {
            if let Some(mut child) = child {
                let _ = child.kill_and_wait();
            }
            if failure.kind == StartFailureKind::Permanent {
                forget_saved_password_after_auth_failure(app, profile, &completion.output, manager);
            }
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
                    flow_control: None,
                    active_endpoint: None,
                    detail: failure.detail,
                    pid: None,
                    last_connected_at: profile.last_connected_at,
                }
            };
            if status.status == "failed" {
                push_tunnel_log(app, &manager.logs, "ERROR", Some(id), &status.detail);
                remember_failure(app, manager, profile, &status)?;
            } else {
                set_resume_profile(app, manager, profile, true);
            }
            status
        }
    };
    emit_status_changed(app, id, &status);
    Ok(())
}

pub(super) fn remember_failure(
    app: &AppHandle,
    manager: &TunnelManager,
    profile: &Profile,
    status: &TunnelStatus,
) -> Result<(), String> {
    let id = &profile.id;
    set_resume_profile(app, manager, profile, false);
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
    let stored = current_reconnect_profile(app, &profile);
    if let Err(error) = &stored {
        push_tunnel_log(
            app,
            &manager.logs,
            "WARN",
            Some(id),
            &format!("记录自动恢复时暂时无法读取配置：{error}"),
        );
    }
    let resume = retry_profile(stored, &profile).is_some();
    set_resume_profile(app, manager, &profile, resume);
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
        flow_control: Some(profile.flow_control),
        active_endpoint: Some(ActiveEndpoint::from(&profile)),
        detail: format!("{} SSH 反向隧道已启动。", profile.name),
        pid: Some(pid),
        last_connected_at: Some(now),
    })
}

// Returns why the tunnel has ended, or None while it is running.
fn poll_child(child: &mut ManagedChild, lease_failed: bool) -> Result<Option<String>, String> {
    if lease_failed {
        let _ = child.kill_and_wait();
        return Ok(Some(LEASE_LOST.into()));
    }
    let exit = child
        .try_wait()
        .map_err(|error| format!("读取隧道状态失败：{error}"))?;
    Ok(exit.map(|status| format!("ssh.exe 已退出：{status}")))
}

// Returns None once the tunnel has ended.
fn running_status(child: &mut ManagedChild) -> Result<Option<TunnelStatus>, String> {
    let lease_failed = child.lease.as_ref().is_some_and(LeaseHealth::failed);
    if poll_child(child, lease_failed)?.is_some() {
        return Ok(None);
    }
    Ok(Some(TunnelStatus {
        status: "running",
        tunnel_mode: Some(child.profile.tunnel_mode),
        flow_control: Some(child.profile.flow_control),
        active_endpoint: Some(ActiveEndpoint::from(&child.profile)),
        detail: "隧道已经在运行。".to_string(),
        pid: Some(child.id()),
        last_connected_at: child.last_connected_at,
    }))
}

// `retry` is the saved profile if a tunnel that has just ended may be left to the
// monitor. A new start would drop its retry history, or a retry that has to wait
// until a replaced proxy is verified. The monitor does not start a changed target.
pub(super) fn current_running_tunnel_status(
    manager: &TunnelManager,
    profile_id: &str,
    retry: Option<&Profile>,
) -> Result<Option<TunnelStatus>, String> {
    let mut guard = manager
        .children
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?;

    if let Some(child) = guard.get_mut(profile_id) {
        if let Some(status) = running_status(child)? {
            return Ok(Some(status));
        }
        if retry.is_some_and(|saved| {
            can_resume(saved)
                && can_resume(&child.profile)
                && same_resume_target(saved, &child.profile)
        }) {
            return Ok(Some(TunnelStatus {
                status: "reconnecting",
                tunnel_mode: Some(child.profile.tunnel_mode),
                flow_control: Some(child.profile.flow_control),
                active_endpoint: Some(ActiveEndpoint::from(&child.profile)),
                detail: "连接意外断开，已进入自动重连。".to_string(),
                pid: None,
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
    // First, so that a crash or a failed stop cannot share again after a restart.
    stop_resume_profile(app, manager, profile_id);
    let result = stop_tunnel_without_lifecycle(app, manager, profile_id);
    warn_unsaved_stop(app, manager, Some(profile_id));
    let status = result?;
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
        let _ = child.kill_and_wait();
    }
    Ok(())
}

// If the store cannot be read when SSH drops, the live copy decides whether to
// reconnect. Its target must stay the one that was started.
fn copy_reconnect_settings(manager: &TunnelManager, saved: &Profile) -> Result<(), String> {
    let copy = |live: &mut Profile| {
        if same_resume_target(live, saved) {
            live.reconnect_enabled = saved.reconnect_enabled;
            live.reconnect_interval_seconds = saved.reconnect_interval_seconds;
        }
    };
    if let Some(child) = manager
        .children
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?
        .get_mut(&saved.id)
    {
        copy(&mut child.profile);
    }
    if let Some(pending) = manager
        .starting
        .lock()
        .map_err(|_| "启动状态锁已损坏".to_string())?
        .get_mut(&saved.id)
    {
        copy(&mut pending.profile);
        if let Some(child) = &mut pending.child {
            copy(&mut child.profile);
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
    // One failure must not leave the other tunnels with their old settings.
    let mut result = Ok(());
    for old in previous {
        let updated = current.iter().find(|p| p.id == old.id);
        result = result.and(reconcile_tunnel(app, manager, old, updated));
    }
    result
}

fn reconcile_tunnel(
    app: &AppHandle,
    manager: &TunnelManager,
    old: &Profile,
    updated: Option<&Profile>,
) -> Result<(), String> {
    let id = &old.id;
    if let Some(new) = updated {
        copy_reconnect_settings(manager, new)?;
    }
    let running = manager
        .children
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?
        .get(id)
        .map(|child| child.profile.clone());
    if let Some(new) = updated {
        if same_resume_target(old, new) && old.reconnect_enabled == new.reconnect_enabled {
            return Ok(());
        }
        if let Some(running) = running {
            set_resume_profile(
                app,
                manager,
                &running,
                can_resume(new) && same_resume_target(&running, new),
            );
            return Ok(());
        }
        if same_resume_target(old, new) && can_resume(new) {
            return Ok(());
        }
    }
    let status = stop_tunnel_without_lifecycle(app, manager, id)?;
    emit_status_changed(app, id, &status);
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
            flow_control: None,
            active_endpoint: None,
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
        if let Err(error) = child.kill_and_wait() {
            // Dropping the child closes its job, which ends the process as well.
            // Listed again, it would reconnect as soon as the monitor saw its exit.
            return Err(format!("停止 ssh.exe 失败：{error} (pid={pid})"));
        }
    }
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
        flow_control: None,
        active_endpoint: None,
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
    if preserve_resume {
        // The last chance to save an earlier stop.
        retry_unsaved_resume(app, manager);
    } else {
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

    // One failure must not leave the other tunnels sharing.
    let mut statuses = Vec::new();
    let mut failure = None;
    for profile_id in profile_ids {
        match stop_tunnel_without_lifecycle(app, manager, &profile_id) {
            Ok(status) => {
                emit_status_changed(app, &profile_id, &status);
                statuses.push(status);
            }
            Err(error) => {
                push_tunnel_log(app, &manager.logs, "ERROR", Some(&profile_id), &error);
                failure.get_or_insert(error);
            }
        }
    }
    if !preserve_resume {
        warn_unsaved_stop(app, manager, None);
    }
    failure.map_or(Ok(statuses), Err)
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
        if let Some(detail) = poll_child(child, lease_failed)? {
            let profile = child.profile.clone();
            guard.remove(profile_id);
            exited = Some((profile, detail));
        } else {
            return Ok(TunnelStatus {
                status: "running",
                tunnel_mode: Some(child.profile.tunnel_mode),
                flow_control: Some(child.profile.flow_control),
                active_endpoint: Some(ActiveEndpoint::from(&child.profile)),
                detail: "SSH 反向隧道正在运行。".to_string(),
                pid: Some(child.id()),
                last_connected_at: child.last_connected_at,
            });
        }
    }
    drop(guard);

    if let Some((profile, detail)) = exited {
        push_tunnel_log(app, &manager.logs, "ERROR", Some(profile_id), &detail);
        let status = handle_exited_tunnel(app, manager, profile.clone(), &detail)?;
        emit_status_changed(app, profile_id, &status);
        let is_reconnecting = status.status == "reconnecting";
        set_resume_profile(app, manager, &profile, is_reconnecting);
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
        flow_control: None,
        active_endpoint: None,
        detail: "隧道未启动。".to_string(),
        pid: None,
        last_connected_at: profile_last_connected_at(app, profile_id),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn saved(id: &str) -> Profile {
        Profile {
            id: id.into(),
            reconnect_enabled: true,
            ..default_profile()
        }
    }

    // What the tray holds after it has read the list.
    fn listed(manager: &TunnelManager, profile: &Profile) -> (Profile, StartRequest) {
        let clicked = reconnect_generations(manager).unwrap();
        listed_after(manager, profile, &clicked)
    }

    fn listed_after(
        manager: &TunnelManager,
        profile: &Profile,
        clicked: &HashMap<String, u64>,
    ) -> (Profile, StartRequest) {
        let load = || Ok(vec![profile.clone()]);
        let (profile, generation) = snapshot_saved_profiles(manager, clicked, load)
            .unwrap()
            .remove(0);
        (profile, StartRequest::Bulk(generation))
    }

    const UNREADABLE: &str = "unreadable";

    // `store` is None if the list cannot be read.
    fn plan(
        manager: &TunnelManager,
        profile: &mut Profile,
        request: &StartRequest,
        store: Option<Vec<Profile>>,
    ) -> Result<StartPlan, String> {
        plan_new_start(manager, profile, request, || {
            store.ok_or_else(|| UNREADABLE.to_string())
        })
    }

    fn launched(plan: Result<StartPlan, String>) -> Option<ReconnectAttempt> {
        match plan.unwrap() {
            StartPlan::Launch(previous) => previous,
            StartPlan::Report(status) => panic!("{}: {}", status.status, status.detail),
        }
    }

    fn reported(plan: Result<StartPlan, String>) -> TunnelStatus {
        match plan.unwrap() {
            StartPlan::Report(status) => status,
            StartPlan::Launch(_) => panic!("The tunnel would start"),
        }
    }

    fn schedule(manager: &TunnelManager, profile: &Profile, attempt: ReconnectAttempt) {
        let generation = reconnect_generation(manager, &profile.id).unwrap();
        manager.reconnects.lock().unwrap().insert(
            profile.id.clone(),
            ReconnectTask {
                profile: profile.clone(),
                attempt,
                generation,
                next_attempt_at: Instant::now(),
            },
        );
    }

    #[test]
    fn start_all_skips_what_was_stopped_deleted_or_changed_meanwhile() {
        // stop_tunnel_without_lifecycle() begins with this. It also ends a deleted
        // profile and one whose target has changed.
        fn stop(manager: &TunnelManager) {
            cancel_reconnect_for_profile(manager, "office").unwrap();
        }
        fn stop_all(manager: &TunnelManager) {
            cancel_all_reconnect_tasks(manager).unwrap();
        }
        fn nothing(_: &TunnelManager) {}

        let p = saved("office");
        let same = || Some(vec![p.clone()]);
        let moved = || {
            let mut moved = p.clone();
            moved.ssh_port += 1;
            Some(vec![moved])
        };
        type Case = (&'static str, fn(&TunnelManager), Option<Vec<Profile>>);
        let cases: [Case; 7] = [
            ("stopped", stop, same()),
            ("stopped, unreadable store", stop, None),
            ("all stopped", stop_all, same()),
            ("deleted", stop, Some(Vec::new())),
            ("removed by hand", nothing, Some(vec![saved("other")])),
            ("changed", stop, moved()),
            // An edit of a running tunnel keeps the generation. SSH ended later.
            ("changed while running", nothing, moved()),
        ];
        for (name, change, store) in cases {
            let manager = TunnelManager::default();
            let (mut profile, request) = listed(&manager, &p);
            change(&manager);
            let generation = reconnect_generation(&manager, &p.id).unwrap();
            let status = reported(plan(&manager, &mut profile, &request, store));
            assert_eq!(status.status, "stopped", "{name}");
            assert_eq!(status.detail, START_OUTDATED, "{name}");
            assert_eq!(
                reconnect_generation(&manager, &p.id).unwrap(),
                generation,
                "{name}"
            );
        }

        // This stop was still running at the click and ended before the list was read.
        let manager = TunnelManager::default();
        let clicked = reconnect_generations(&manager).unwrap();
        stop(&manager);
        let (mut profile, request) = listed_after(&manager, &p, &clicked);
        let status = reported(plan(&manager, &mut profile, &request, same()));
        assert_eq!(status.detail, START_OUTDATED);
    }

    #[test]
    fn start_all_uses_the_saved_copy_if_nothing_was_stopped() {
        let p = saved("office");
        let edited = Profile {
            name: "Renamed".into(),
            connect_timeout_seconds: 20,
            ..p.clone()
        };
        let manager = TunnelManager::default();
        let (mut profile, request) = listed(&manager, &p);
        let store = Some(vec![saved("other"), edited.clone()]);
        assert_eq!(
            launched(plan(&manager, &mut profile, &request, store)),
            None
        );
        assert_eq!(profile.name, edited.name);
        assert_eq!(
            profile.connect_timeout_seconds,
            edited.connect_timeout_seconds
        );
    }

    #[test]
    fn start_all_needs_a_readable_list() {
        let manager = TunnelManager::default();
        let p = saved("office");
        let (mut profile, request) = listed(&manager, &p);
        let refused = plan(&manager, &mut profile, &request, None);
        assert_eq!(refused.err().as_deref(), Some(UNREADABLE));
        // A waiting retry stays. It reads the list itself.
        schedule(&manager, &p, ReconnectAttempt::FIRST_DISCONNECT);
        let status = reported(plan(&manager, &mut profile, &request, None));
        assert_eq!(status.status, "reconnecting");
        assert!(manager.reconnects.lock().unwrap().contains_key(&p.id));
    }

    #[test]
    fn a_manual_start_needs_a_profile_that_still_exists() {
        let manager = TunnelManager::default();
        let p = saved("office");
        let start = |store| {
            let mut profile = p.clone();
            plan(&manager, &mut profile, &StartRequest::Manual, store)
                .map(|plan| (launched(Ok(plan)), profile.ssh_port))
        };
        for store in [Vec::new(), vec![saved("other")]] {
            assert_eq!(start(Some(store)).unwrap_err(), PROFILE_DELETED);
        }
        // Only the ID counts. The window can hold the same target in another form.
        let mut moved = p.clone();
        moved.ssh_port += 1;
        for store in [Some(vec![moved]), Some(vec![p.clone()]), None] {
            assert_eq!(start(store), Ok((None, p.ssh_port)));
        }
    }

    #[test]
    fn start_all_continues_the_counters_of_a_waiting_retry() {
        let manager = TunnelManager::default();
        let p = Profile {
            tunnel_mode: TunnelMode::AutoRelease,
            ..saved("office")
        };
        let mut waiting = ReconnectAttempt::FIRST_DISCONNECT;
        for _ in 0..3 {
            waiting =
                next_reconnect_attempt(&p, false, Some(waiting), StartFailureKind::RemotePort)
                    .unwrap();
        }
        schedule(&manager, &p, waiting);
        let (mut profile, request) = listed(&manager, &p);
        let store = || Some(vec![p.clone()]);
        let previous = launched(plan(&manager, &mut profile, &request, store()));
        assert_eq!(previous, Some(waiting));
        // This start replaces the retry. Its worker must find nothing.
        assert!(manager.reconnects.lock().unwrap().is_empty());
        for failure in [StartFailureKind::HelperUnavailable, StartFailureKind::Other] {
            assert!(next_reconnect_attempt(&p, false, None, failure).is_none());
            let retry = next_reconnect_attempt(&p, false, previous, failure).unwrap();
            assert_eq!(retry.number, waiting.number + 1);
            assert_eq!(retry.port_retries, waiting.port_retries);
        }

        // The retry of another target says nothing about this one.
        let mut other = p.clone();
        other.remote_proxy_port += 1;
        schedule(&manager, &other, waiting);
        let (mut profile, request) = listed(&manager, &p);
        assert_eq!(
            launched(plan(&manager, &mut profile, &request, store())),
            None
        );

        // A manual start is a fresh start.
        schedule(&manager, &p, waiting);
        assert_eq!(
            launched(plan(&manager, &mut profile, &StartRequest::Manual, store())),
            None
        );
        assert_eq!(
            launched(plan(&manager, &mut profile, &StartRequest::Restore, None)),
            Some(ReconnectAttempt::RESTORE_START)
        );
    }

    #[test]
    fn an_outdated_start_all_leaves_a_newer_retry_alone() {
        let manager = TunnelManager::default();
        let p = saved("office");
        let (mut profile, request) = listed(&manager, &p);
        cancel_reconnect_for_profile(&manager, &p.id).unwrap();
        schedule(&manager, &p, ReconnectAttempt::FIRST_DISCONNECT);
        let store = Some(vec![p.clone()]);
        let status = reported(plan(&manager, &mut profile, &request, store));
        assert_eq!(status.status, "reconnecting");
        assert!(manager.reconnects.lock().unwrap().contains_key(&p.id));
    }

    #[cfg(windows)]
    #[test]
    fn an_outdated_start_all_reports_a_newer_tunnel_and_leaves_its_exit_to_the_monitor() {
        let manager = TunnelManager::default();
        let p = default_profile();
        let (mut profile, request) = listed(&manager, &p);
        cancel_reconnect_for_profile(&manager, &p.id).unwrap();
        manager
            .children
            .lock()
            .unwrap()
            .insert(p.id.clone(), idle_child(&p));
        let mut plan = || {
            let store = Some(vec![p.clone()]);
            reported(plan(&manager, &mut profile, &request, store))
        };
        assert_eq!(plan().status, "running");
        manager
            .children
            .lock()
            .unwrap()
            .get_mut(&p.id)
            .unwrap()
            .kill_and_wait()
            .unwrap();
        assert_eq!(plan().status, "stopped");
        assert!(manager.children.lock().unwrap().contains_key(&p.id));
    }

    #[test]
    fn a_password_cleared_during_a_start_is_not_saved_by_it() {
        let manager = TunnelManager::default();
        let start = |id: &str, generation| {
            register_start(&manager, &saved(id), generation).unwrap();
        };
        let password_after = |id: &str, generation| {
            take_finished_start(&manager, id, generation)
                .unwrap()
                .and_then(|pending| pending.password_to_save(Some("test value")))
        };
        start("cleared", 1);
        start("kept", 1);
        discard_start_password(&manager, "cleared").unwrap();
        discard_start_password(&manager, "not starting").unwrap();
        // The start itself goes on, and the profile keeps its restart target.
        assert!(pending_status(&manager, "cleared").unwrap().is_some());
        assert!(same_resume_target(
            &manager.starting.lock().unwrap()["cleared"].profile,
            &saved("cleared")
        ));
        assert_eq!(password_after("cleared", 1), None);
        assert_eq!(password_after("kept", 1), Some("test value"));

        // The next start may save the password that the user enters for it.
        start("cleared", 2);
        assert!(take_finished_start(&manager, "cleared", 1)
            .unwrap()
            .is_none());
        assert_eq!(password_after("cleared", 2), Some("test value"));
    }
}
