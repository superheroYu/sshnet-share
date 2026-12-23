use super::*;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct ReconnectAttempt {
    pub(super) number: u32,
    pub(super) port_retries: u32,
    pub(super) waiting_for_port: bool,
    waiting_for_proxy: bool,
    missed_loopback: bool,
    store_unreadable: bool,
    // A stored password or known_hosts could not be read. The detail differs
    // because the saved profile itself was read.
    storage_unreadable: bool,
    // Preserve this across other errors. Only a new recovery cycle gets a
    // fresh opportunity to wait for a stale helper's 60-second lease.
    first_busy: Option<Instant>,
    helper_notice: HelperNotice,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum HelperNotice {
    Counting(u8),
    Notify,
    Sent,
}

impl HelperNotice {
    fn next(self, failure: StartFailureKind) -> Self {
        match self {
            // A fresh connection starts a new cycle. Alternating failures
            // during one outage must not repeatedly fill the event center.
            Self::Notify | Self::Sent => Self::Sent,
            _ if failure != StartFailureKind::HelperUnavailable => Self::Counting(0),
            Self::Counting(2) => Self::Notify,
            Self::Counting(n) => Self::Counting(n + 1),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum StartFailureKind {
    RemotePort,
    Network,
    ProxyRetry,
    HelperUnavailable,
    ProfileUnreadable,
    StorageUnreadable,
    Permanent,
    Other,
}

pub(super) fn next_reconnect_attempt(
    profile: &Profile,
    supplied_password: bool,
    previous: Option<ReconnectAttempt>,
    failure: StartFailureKind,
) -> Option<ReconnectAttempt> {
    // A password entered for this attempt is only saved after a successful start.
    if !can_resume(profile)
        || (matches!(profile.auth_method, AuthMethod::Password) && supplied_password)
    {
        return None;
    }
    let port_retries = previous.map_or(0, |attempt| attempt.port_retries);
    let waiting_for_port = match failure {
        StartFailureKind::RemotePort => true,
        StartFailureKind::Network
        | StartFailureKind::ProxyRetry
        | StartFailureKind::ProfileUnreadable
        | StartFailureKind::StorageUnreadable => false,
        StartFailureKind::Other | StartFailureKind::HelperUnavailable if previous.is_some() => {
            false
        }
        _ => return None,
    };
    let first_busy = previous.and_then(|attempt| attempt.first_busy).or_else(|| {
        (waiting_for_port && profile.tunnel_mode == TunnelMode::AutoRelease).then(Instant::now)
    });
    let helper_notice = previous
        .map_or(HelperNotice::Counting(0), |a| a.helper_notice)
        .next(failure);
    Some(ReconnectAttempt {
        number: previous.map_or(1, |attempt| attempt.number.saturating_add(1)),
        port_retries: port_retries.saturating_add(u32::from(waiting_for_port)),
        waiting_for_port,
        waiting_for_proxy: failure == StartFailureKind::ProxyRetry,
        missed_loopback: false,
        store_unreadable: failure == StartFailureKind::ProfileUnreadable,
        storage_unreadable: failure == StartFailureKind::StorageUnreadable,
        first_busy,
        helper_notice,
    })
}

impl ReconnectAttempt {
    // Restoring is a continuation of an earlier connection. Unknown SSH exit
    // messages should be retried, starting with the first configured delay.
    pub(super) const RESTORE_START: Self = Self {
        number: 0,
        port_retries: 0,
        waiting_for_port: false,
        waiting_for_proxy: false,
        missed_loopback: false,
        store_unreadable: false,
        storage_unreadable: false,
        first_busy: None,
        helper_notice: HelperNotice::Counting(0),
    };

    pub(super) const FIRST_DISCONNECT: Self = Self {
        number: 1,
        port_retries: 0,
        waiting_for_port: false,
        waiting_for_proxy: false,
        missed_loopback: false,
        store_unreadable: false,
        storage_unreadable: false,
        first_busy: None,
        helper_notice: HelperNotice::Counting(0),
    };

    // The countdown replaces the failure text in the UI. Keep the one proxy
    // failure that a rule in the user's proxy software can fix.
    fn with_reason(mut self, reason: &str) -> Self {
        self.missed_loopback = self.waiting_for_proxy && reason == PROXY_MISSED_LOOPBACK;
        self
    }

    fn delay(self, interval_seconds: u16) -> Duration {
        // A hand-edited interval is only rejected when the retry runs.
        let base = u64::from(interval_seconds.clamp(3, 3600));
        if self.waiting_for_port
            && self
                .first_busy
                .is_some_and(|start| start.elapsed() < Duration::from_secs(60))
        {
            return Duration::from_secs(base);
        }
        // Six doublings reach the cap even with a one-second base. Clamp the
        // shift for long outages and never shorten a user-selected interval.
        let shift = self.number.saturating_sub(3).min(6);
        Duration::from_secs((base << shift).min(60).max(base))
    }

    fn status(self, profile: &Profile, remaining: u64) -> TunnelStatus {
        let detail = if self.store_unreadable {
            format!(
                "暂时无法读取已保存的配置，隧道尚未启动。将在 {remaining} 秒后第 {} 次重试。",
                self.number
            )
        } else if self.storage_unreadable {
            format!(
                "暂时无法读取已保存的密码或 known_hosts，隧道尚未启动。将在 {remaining} 秒后第 {} 次重试。",
                self.number
            )
        } else if self.missed_loopback {
            format!(
                "代理未连到本机校验地址，已阻止共享。请在代理软件中将 127.0.0.1 设为直连。将在 {remaining} 秒后第 {} 次重试。",
                self.number
            )
        } else if self.waiting_for_proxy {
            format!(
                "本地代理验证未通过，已阻止共享。将在 {remaining} 秒后第 {} 次重试。",
                self.number
            )
        } else if self.waiting_for_port {
            format!(
                "远端端口 {} 暂不可用，将在 {remaining} 秒后第 {} 次重试。",
                profile.remote_proxy_port, self.port_retries
            )
        } else {
            let phase = if profile.last_connected_at.is_some() {
                "已断开"
            } else {
                "尚未连接"
            };
            format!(
                "{} {phase}，将在 {remaining} 秒后第 {} 次重连。",
                profile.name, self.number
            )
        };
        TunnelStatus {
            status: "reconnecting",
            tunnel_mode: Some(profile.tunnel_mode),
            flow_control: Some(profile.flow_control),
            active_endpoint: Some(ActiveEndpoint::from(profile)),
            detail,
            pid: None,
            last_connected_at: profile.last_connected_at,
        }
    }
}

// A retry that must wait until a replaced proxy has been verified.
pub(super) struct HeldRecovery {
    profile: Profile,
    attempt: ReconnectAttempt,
    reason: String,
    generation: u64,
}

fn hold_recovery(manager: &TunnelManager, held: HeldRecovery) -> Result<(), String> {
    manager
        .held_recoveries
        .lock()
        .map_err(|_| "重连任务状态锁已损坏".to_string())?
        .insert(held.profile.id.clone(), held);
    Ok(())
}

// Every stop, manual start, deletion and changed target bumps the generation,
// so a retry held for an earlier one is never returned.
pub(super) fn take_held_recovery(
    manager: &TunnelManager,
    id: &str,
    generation: u64,
) -> Result<Option<HeldRecovery>, String> {
    let current = reconnect_generation(manager, id)?;
    let mut held = manager
        .held_recoveries
        .lock()
        .map_err(|_| "重连任务状态锁已损坏".to_string())?;
    if current != generation || held.get(id).is_none_or(|h| h.generation != generation) {
        return Ok(None);
    }
    Ok(held.remove(id))
}

// Returns the profile if it may be retried now. While its replaced proxy is
// unverified, the retry is only kept for continue_held_recovery().
pub(super) fn admit_retry(
    manager: &TunnelManager,
    retry: Option<Profile>,
    attempt: ReconnectAttempt,
    reason: &str,
    generation: u64,
) -> Result<Option<Profile>, String> {
    let Some(profile) = retry else {
        return Ok(None);
    };
    if !proxy_reconfirmation_required(manager, &profile.id) {
        return Ok(Some(profile));
    }
    hold_recovery(
        manager,
        HeldRecovery {
            profile,
            attempt,
            reason: reason.to_string(),
            generation,
        },
    )?;
    Ok(None)
}

// Called under the lifecycle lock when the check of a replaced proxy begins.
pub(super) fn hold_scheduled_retry(
    manager: &TunnelManager,
    id: &str,
) -> Result<Option<TunnelStatus>, String> {
    let Some(task) = manager
        .reconnects
        .lock()
        .map_err(|_| "重连任务状态锁已损坏".to_string())?
        .remove(id)
    else {
        return Ok(None);
    };
    let status = TunnelStatus {
        status: "failed",
        tunnel_mode: None,
        flow_control: None,
        active_endpoint: None,
        detail: PROXY_RECONFIRM.to_string(),
        pid: None,
        last_connected_at: task.profile.last_connected_at,
    };
    hold_recovery(
        manager,
        HeldRecovery {
            profile: task.profile,
            attempt: task.attempt,
            reason: "代理重新验证期间已暂停自动重连。".to_string(),
            generation: task.generation,
        },
    )?;
    manager
        .failures
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?
        .insert(id.to_string(), status.clone());
    Ok(Some(status))
}

// Called under the lifecycle lock after the replaced proxy has been verified.
pub(super) fn continue_held_recovery(
    app: &AppHandle,
    manager: &TunnelManager,
    id: &str,
    generation: u64,
) -> Result<(), String> {
    let Some(held) = take_held_recovery(manager, id, generation)? else {
        return Ok(());
    };
    // Reads the store again, so a target or setting that has changed since
    // then still cancels the retry.
    let status = schedule_reconnect_checked(
        app,
        manager,
        held.profile.clone(),
        held.attempt,
        &held.reason,
        Some(generation),
    )?;
    let retrying = status.status == "reconnecting";
    {
        let mut failures = manager
            .failures
            .lock()
            .map_err(|_| "隧道状态锁已损坏".to_string())?;
        if retrying {
            failures.remove(id);
        } else {
            failures.insert(id.to_string(), status.clone());
        }
    }
    set_resume_profile(app, manager, &held.profile, retrying);
    emit_status_changed(app, id, &status);
    Ok(())
}

// Called under the lifecycle lock. The retry stays scheduled.
pub(super) fn scheduled_attempt(
    manager: &TunnelManager,
    profile: &Profile,
) -> Result<Option<ReconnectAttempt>, String> {
    Ok(manager
        .reconnects
        .lock()
        .map_err(|_| "重连任务状态锁已损坏".to_string())?
        .get(&profile.id)
        .filter(|task| same_resume_target(&task.profile, profile))
        .map(|task| task.attempt))
}

pub(super) fn cancel_reconnect_task(
    manager: &TunnelManager,
    profile_id: &str,
) -> Result<(), String> {
    let mut guard = manager
        .reconnects
        .lock()
        .map_err(|_| "重连任务状态锁已损坏".to_string())?;
    guard.remove(profile_id);
    Ok(())
}

pub(super) fn cancel_reconnect_for_profile(
    manager: &TunnelManager,
    profile_id: &str,
) -> Result<(), String> {
    bump_reconnect_generation(manager, profile_id)?;
    cancel_reconnect_task(manager, profile_id)
}

pub(super) fn reconnect_generation(
    manager: &TunnelManager,
    profile_id: &str,
) -> Result<u64, String> {
    let mut guard = manager
        .reconnect_generations
        .lock()
        .map_err(|_| "重连取消状态锁已损坏".to_string())?;
    Ok(*guard.entry(profile_id.to_string()).or_insert(0))
}

pub(super) fn reconnect_generations(
    manager: &TunnelManager,
) -> Result<HashMap<String, u64>, String> {
    Ok(manager
        .reconnect_generations
        .lock()
        .map_err(|_| "重连取消状态锁已损坏".to_string())?
        .clone())
}

pub(super) fn bump_reconnect_generation(
    manager: &TunnelManager,
    profile_id: &str,
) -> Result<u64, String> {
    let mut guard = manager
        .reconnect_generations
        .lock()
        .map_err(|_| "重连取消状态锁已损坏".to_string())?;
    let entry = guard.entry(profile_id.to_string()).or_insert(0);
    *entry = entry.saturating_add(1);
    Ok(*entry)
}

pub(super) fn cancel_all_reconnect_tasks(manager: &TunnelManager) -> Result<Vec<Profile>, String> {
    let (profile_ids, reconnect_profiles) = {
        let generation_guard = manager
            .reconnect_generations
            .lock()
            .map_err(|_| "重连取消状态锁已损坏".to_string())?;
        let reconnect_guard = manager
            .reconnects
            .lock()
            .map_err(|_| "重连任务状态锁已损坏".to_string())?;
        let children_guard = manager
            .children
            .lock()
            .map_err(|_| "隧道状态锁已损坏".to_string())?;
        let profile_ids = generation_guard
            .keys()
            .chain(reconnect_guard.keys())
            .chain(children_guard.keys())
            .cloned()
            .collect::<HashSet<_>>();
        let reconnect_profiles = reconnect_guard
            .values()
            .map(|task| task.profile.clone())
            .collect::<Vec<_>>();
        (profile_ids, reconnect_profiles)
    };

    for profile_id in profile_ids {
        bump_reconnect_generation(manager, &profile_id)?;
    }
    manager
        .reconnects
        .lock()
        .map_err(|_| "重连任务状态锁已损坏".to_string())?
        .clear();
    Ok(reconnect_profiles)
}

fn take_reconnect_task(
    manager: &TunnelManager,
    id: &str,
    expected_generation: u64,
) -> Result<ReconnectTask, String> {
    let current_generation = reconnect_generation(manager, id)?;
    let mut tasks = manager
        .reconnects
        .lock()
        .map_err(|_| "重连任务状态锁已损坏")?;
    if current_generation != expected_generation
        || tasks
            .get(id)
            .is_none_or(|task| task.generation != expected_generation)
    {
        return Err("自动重连已取消。".to_string());
    }
    tasks
        .remove(id)
        .ok_or_else(|| "自动重连已取消。".to_string())
}

pub(super) fn prepare_reconnect_start(
    app: &AppHandle,
    manager: &TunnelManager,
    profile: &mut Profile,
    expected_generation: u64,
) -> Result<ReconnectAttempt, String> {
    // Called under the lifecycle lock. A stale worker cannot consume a newer
    // task or delete its intent. No task lock is held during file I/O.
    let task = take_reconnect_task(manager, &profile.id, expected_generation)?;
    let stored = match current_reconnect_profile(app, &task.profile) {
        Ok(stored) => stored,
        Err(error) => {
            // Never start from settings that cannot be confirmed. Count this as
            // a failed attempt so that the usual backoff applies.
            let attempt = next_reconnect_attempt(
                &task.profile,
                false,
                Some(task.attempt),
                StartFailureKind::ProfileUnreadable,
            )
            .unwrap_or(task.attempt);
            let status = schedule_reconnect_checked(
                app,
                manager,
                task.profile,
                attempt,
                &error,
                Some(expected_generation),
            )?;
            emit_status_changed(app, &profile.id, &status);
            return Err(error);
        }
    };
    match checked_reconnect_profile(stored) {
        Ok(current_profile) => {
            *profile = current_profile;
            Ok(task.attempt)
        }
        Err(error) => {
            let status = TunnelStatus {
                status: "failed",
                tunnel_mode: None,
                flow_control: None,
                active_endpoint: None,
                detail: error.clone(),
                pid: None,
                last_connected_at: task.profile.last_connected_at,
            };
            remember_failure(app, manager, &task.profile, &status)?;
            emit_status_changed(app, &profile.id, &status);
            Err(error)
        }
    }
}

// The file may have been edited by hand since the tunnel was started.
fn checked_reconnect_profile(stored: Option<Profile>) -> Result<Profile, String> {
    let profile = stored.ok_or_else(|| {
        "自动重连已取消：配置已删除、连接目标已变更或已关闭自动重连。".to_string()
    })?;
    validate_profile(&profile)?;
    check_proxy_scope(&profile)?;
    Ok(profile)
}

pub(super) fn current_reconnect_profile(
    app: &AppHandle,
    previous: &Profile,
) -> Result<Option<Profile>, String> {
    Ok(load_profiles_inner(app)?
        .into_iter()
        .find(|profile| can_resume(profile) && same_resume_target(previous, profile)))
}

// A read error says nothing about the saved settings, so it must not cancel a
// retry or a restart record. Both read the store again before they start SSH.
pub(super) fn retry_profile(
    stored: Result<Option<Profile>, String>,
    live: &Profile,
) -> Option<Profile> {
    stored.unwrap_or_else(|_| can_resume(live).then(|| live.clone()))
}

pub(super) fn reconnect_status(
    manager: &TunnelManager,
    profile_id: &str,
) -> Result<Option<TunnelStatus>, String> {
    let guard = manager
        .reconnects
        .lock()
        .map_err(|_| "重连任务状态锁已损坏".to_string())?;
    let Some(task) = guard.get(profile_id) else {
        return Ok(None);
    };
    let remaining = task
        .next_attempt_at
        .saturating_duration_since(Instant::now())
        .as_secs()
        .max(1);
    Ok(Some(task.attempt.status(&task.profile, remaining)))
}

pub(super) fn handle_exited_tunnel(
    app: &AppHandle,
    manager: &TunnelManager,
    profile: Profile,
    detail: &str,
) -> Result<TunnelStatus, String> {
    if !matches!(profile.auth_method, AuthMethod::Password) || profile.remember_ssh_password {
        schedule_reconnect_checked(
            app,
            manager,
            profile,
            ReconnectAttempt::FIRST_DISCONNECT,
            detail,
            None,
        )
    } else {
        Ok(TunnelStatus {
            status: "failed",
            tunnel_mode: None,
            flow_control: None,
            active_endpoint: None,
            detail: detail.to_string(),
            pid: None,
            last_connected_at: profile.last_connected_at,
        })
    }
}

pub(super) fn schedule_reconnect_checked(
    app: &AppHandle,
    manager: &TunnelManager,
    profile: Profile,
    attempt: ReconnectAttempt,
    reason: &str,
    expected_generation: Option<u64>,
) -> Result<TunnelStatus, String> {
    let blocked = proxy_reconfirmation_required(manager, &profile.id);
    let stored = current_reconnect_profile(app, &profile);
    if let Err(error) = &stored {
        push_tunnel_log(
            app,
            &manager.logs,
            "WARN",
            Some(&profile.id),
            &format!("重连前暂时无法读取配置：{error}"),
        );
    }
    let held_generation = match expected_generation {
        Some(generation) => generation,
        None => reconnect_generation(manager, &profile.id)?,
    };
    let retry = retry_profile(stored, &profile);
    let Some(profile) = admit_retry(manager, retry, attempt, reason, held_generation)? else {
        return Ok(TunnelStatus {
            status: "failed",
            tunnel_mode: None,
            flow_control: None,
            active_endpoint: None,
            detail: if blocked {
                PROXY_RECONFIRM.to_string()
            } else {
                reason.to_string()
            },
            pid: None,
            last_connected_at: profile.last_connected_at,
        });
    };
    let attempt = attempt.with_reason(reason);
    let delay = attempt.delay(profile.reconnect_interval_seconds);
    let next_attempt_at = Instant::now() + delay;
    let generation = {
        let mut generation_guard = manager
            .reconnect_generations
            .lock()
            .map_err(|_| "重连取消状态锁已损坏".to_string())?;
        let generation = generation_guard.entry(profile.id.clone()).or_insert(0);
        if expected_generation
            .map(|expected| *generation != expected)
            .unwrap_or(false)
        {
            return Ok(TunnelStatus {
                status: "failed",
                tunnel_mode: None,
                flow_control: None,
                active_endpoint: None,
                detail: "自动重连已取消。".to_string(),
                pid: None,
                last_connected_at: profile.last_connected_at,
            });
        }

        let mut reconnect_guard = manager
            .reconnects
            .lock()
            .map_err(|_| "重连任务状态锁已损坏".to_string())?;
        reconnect_guard.insert(
            profile.id.clone(),
            ReconnectTask {
                profile: profile.clone(),
                attempt,
                generation: *generation,
                next_attempt_at,
            },
        );
        *generation
    };

    let status = attempt.status(&profile, delay.as_secs());
    if attempt.helper_notice == HelperNotice::Notify {
        push_app_event(
            app,
            manager,
            "WARN",
            "tunnel",
            "自动释放助手持续不可用",
            "连续三次无法启动远端助手，仍将自动重试。请检查服务器的 Python 3 环境、命令执行权限和运行日志。",
            Some(&profile.id),
        );
    }
    push_tunnel_log(
        app,
        &manager.logs,
        "WARN",
        Some(&profile.id),
        &format!("{} 原因：{reason}", status.detail),
    );
    spawn_reconnect_worker(app.clone(), profile.id.clone(), attempt, generation, delay);

    Ok(status)
}

pub(super) fn spawn_reconnect_worker(
    app: AppHandle,
    profile_id: String,
    attempt: ReconnectAttempt,
    generation: u64,
    delay: Duration,
) {
    thread::spawn(move || {
        thread::sleep(delay);
        let state = app.state::<TunnelManager>();
        let profile = {
            let guard = match state.reconnects.lock() {
                Ok(guard) => guard,
                Err(_) => return,
            };
            let Some(task) = guard.get(&profile_id) else {
                return;
            };
            if task.attempt != attempt || task.generation != generation {
                return;
            }
            task.profile.clone()
        };
        match start_tunnel_inner(
            &app,
            state.inner(),
            profile,
            None,
            StartRequest::Reconnect(generation),
        ) {
            Ok(status) if status.status == "running" => {
                push_tunnel_log(
                    &app,
                    &state.logs,
                    "INFO",
                    Some(&profile_id),
                    &format!("自动重连完成：{}", status.detail),
                );
            }
            Ok(_) => {}
            Err(error) => {
                push_tunnel_log(
                    &app,
                    &state.logs,
                    "ERROR",
                    Some(&profile_id),
                    &format!("自动重连失败：{error}"),
                );
            }
        }
    });
}

pub(super) fn start_tunnel_monitor(app: &AppHandle) {
    let app = app.clone();
    thread::spawn(move || loop {
        thread::sleep(Duration::from_secs(3));
        let state = app.state::<TunnelManager>();
        retry_unsaved_resume(&app, state.inner());
        let profile_ids = {
            let Ok(guard) = state.children.lock() else {
                continue;
            };
            guard.keys().cloned().collect::<Vec<_>>()
        };
        for profile_id in profile_ids {
            let _ = refresh_single_tunnel_status(&app, state.inner(), &profile_id);
        }
    });
}

pub(super) fn resolve_profile_id_arg(
    manager: &TunnelManager,
    profile_id: Option<String>,
) -> Result<String, String> {
    if let Some(profile_id) = profile_id {
        if !profile_id.trim().is_empty() {
            return Ok(profile_id);
        }
    }

    let guard = manager
        .children
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?;
    if guard.len() == 1 {
        if let Some(profile_id) = guard.keys().next() {
            return Ok(profile_id.clone());
        }
    }

    Ok(default_profile_id())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn temporary_proxy_refusals_preserve_backoff_without_authorizing_sharing() {
        let mut profile = Profile {
            reconnect_enabled: true,
            ..default_profile()
        };
        let mut previous = Some(ReconnectAttempt::RESTORE_START);
        for n in 1..=15 {
            let retry =
                next_reconnect_attempt(&profile, false, previous, StartFailureKind::ProxyRetry)
                    .unwrap();
            let status = retry.status(&profile, 5);
            assert_eq!(status.status, "reconnecting");
            assert!(status.detail.contains("代理验证未通过"));
            assert_eq!(retry.number, n);
            assert!(!retry.waiting_for_port && !profile.allow_unverified_proxy);
            previous = Some(retry);
        }
        let resumed =
            next_reconnect_attempt(&profile, false, previous, StartFailureKind::Network).unwrap();
        assert!(!resumed.waiting_for_proxy);
        assert_eq!(resumed.delay(10), Duration::from_secs(60));
        profile.reconnect_enabled = false;
        assert!(
            next_reconnect_attempt(&profile, false, previous, StartFailureKind::ProxyRetry)
                .is_none()
        );
    }

    #[test]
    fn countdown_names_a_proxy_that_missed_the_local_check() {
        let profile = Profile {
            reconnect_enabled: true,
            ..default_profile()
        };
        let next = |previous, failure, reason| {
            next_reconnect_attempt(&profile, false, previous, failure)
                .unwrap()
                .with_reason(reason)
        };
        let missed = next(None, StartFailureKind::ProxyRetry, PROXY_MISSED_LOOPBACK);
        let status = missed.status(&profile, 5);
        assert_eq!(status.status, "reconnecting");
        assert_eq!(
            status.detail,
            "代理未连到本机校验地址，已阻止共享。请在代理软件中将 127.0.0.1 设为直连。将在 5 秒后第 1 次重试。"
        );
        // A later refusal must not inherit the earlier advice.
        let other = next(Some(missed), StartFailureKind::ProxyRetry, "503");
        assert_eq!(
            other.status(&profile, 5).detail,
            "本地代理验证未通过，已阻止共享。将在 5 秒后第 2 次重试。"
        );
        let offline = next(
            Some(missed),
            StartFailureKind::Network,
            PROXY_MISSED_LOOPBACK,
        );
        assert!(!offline.missed_loopback);
    }

    #[test]
    fn an_unreadable_store_keeps_the_retry_but_a_changed_one_cancels_it() {
        let live = Profile {
            reconnect_enabled: true,
            ..default_profile()
        };
        let unreadable = || Err("读取配置失败".to_string());
        assert_eq!(
            retry_profile(unreadable(), &live).map(|p| p.id),
            Some(live.id.clone())
        );
        // Deleted, retargeted or disabled in a store that was read.
        assert!(retry_profile(Ok(None), &live).is_none());
        let single_run = Profile {
            reconnect_enabled: false,
            ..live
        };
        assert!(retry_profile(unreadable(), &single_run).is_none());
    }

    #[test]
    fn an_unreadable_store_backs_off_and_replaces_the_earlier_reason() {
        let profile = Profile {
            reconnect_enabled: true,
            tunnel_mode: TunnelMode::AutoRelease,
            ..default_profile()
        };
        let next = |previous, failure| {
            next_reconnect_attempt(&profile, false, Some(previous), failure).unwrap()
        };
        let mut attempt = next(
            next(
                ReconnectAttempt::FIRST_DISCONNECT,
                StartFailureKind::ProxyRetry,
            ),
            StartFailureKind::RemotePort,
        );
        attempt.helper_notice = HelperNotice::Notify;
        for number in 4..=12 {
            attempt = next(attempt, StartFailureKind::ProfileUnreadable);
            assert_eq!(attempt.number, number);
            assert_eq!(attempt.helper_notice, HelperNotice::Sent);
            assert_eq!(
                attempt.status(&profile, 5).detail,
                format!("暂时无法读取已保存的配置，隧道尚未启动。将在 5 秒后第 {number} 次重试。")
            );
        }
        assert_eq!(attempt.delay(3), Duration::from_secs(60));
        assert_eq!(attempt.delay(u16::MAX), Duration::from_secs(3600));
        let first = ReconnectAttempt::FIRST_DISCONNECT;
        assert_eq!(first.delay(0), Duration::from_secs(3));
        let recovered = next(attempt, StartFailureKind::Network);
        assert!(!recovered.store_unreadable);
    }

    #[test]
    fn a_hand_edited_profile_is_checked_before_a_retry_uses_it() {
        assert!(checked_reconnect_profile(None).is_err());
        let valid = default_profile();
        assert!(checked_reconnect_profile(Some(valid.clone())).is_ok());
        let invalid = Profile {
            connect_timeout_seconds: 0,
            ..valid
        };
        assert!(checked_reconnect_profile(Some(invalid)).is_err());
    }

    #[test]
    fn cancelled_worker_cannot_take_a_new_task_for_the_same_id() {
        let manager = TunnelManager::default();
        let profile = default_profile();
        let id = profile.id.clone();
        let old = reconnect_generation(&manager, &id).unwrap();
        let current = bump_reconnect_generation(&manager, &id).unwrap();
        manager.reconnects.lock().unwrap().insert(
            id.clone(),
            ReconnectTask {
                profile,
                attempt: ReconnectAttempt::FIRST_DISCONNECT,
                generation: current,
                next_attempt_at: Instant::now(),
            },
        );
        assert!(take_reconnect_task(&manager, &id, old).is_err());
        assert_eq!(
            take_reconnect_task(&manager, &id, current)
                .unwrap()
                .generation,
            current
        );
        assert!(take_reconnect_task(&manager, &id, current).is_err());
    }

    #[test]
    fn sustained_helper_failure_warns_once_per_recovery_cycle() {
        let mut previous = ReconnectAttempt::RESTORE_START;
        let profile = Profile {
            reconnect_enabled: true,
            tunnel_mode: TunnelMode::AutoRelease,
            ..default_profile()
        };
        for n in 1..=30 {
            let failure = if n == 2 || n == 10 {
                StartFailureKind::Network
            } else {
                StartFailureKind::HelperUnavailable
            };
            let attempt = next_reconnect_attempt(&profile, false, Some(previous), failure).unwrap();
            assert_eq!(attempt.helper_notice == HelperNotice::Notify, n == 5);
            previous = attempt;
        }
        assert_eq!(previous.helper_notice, HelperNotice::Sent);
        assert_eq!(
            ReconnectAttempt::FIRST_DISCONNECT.helper_notice,
            HelperNotice::Counting(0)
        );
    }

    #[test]
    fn reconnect_interval_doubles_after_three_attempts_and_respects_longer_intervals() {
        for (number, seconds) in [
            (1, 10),
            (2, 10),
            (3, 10),
            (4, 20),
            (5, 40),
            (6, 60),
            (u32::MAX, 60),
        ] {
            let attempt = ReconnectAttempt {
                number,
                ..ReconnectAttempt::FIRST_DISCONNECT
            };
            assert_eq!(attempt.delay(10), Duration::from_secs(seconds));
            assert_eq!(attempt.delay(120), Duration::from_secs(120));
        }
    }

    #[test]
    fn auto_release_retries_a_busy_port_quickly_for_one_lease_only() {
        let profile = Profile {
            reconnect_enabled: true,
            tunnel_mode: TunnelMode::AutoRelease,
            ..default_profile()
        };
        let next =
            |previous, failure| next_reconnect_attempt(&profile, false, previous, failure).unwrap();
        let mut busy = next(None, StartFailureKind::RemotePort);
        let started = busy.first_busy.unwrap();
        for _ in 0..12 {
            busy = next(Some(busy), StartFailureKind::RemotePort);
            assert_eq!(busy.delay(3), Duration::from_secs(3));
            assert_eq!(busy.first_busy, Some(started));
        }
        let missing = next(Some(busy), StartFailureKind::HelperUnavailable);
        assert_eq!(missing.delay(3), Duration::from_secs(60));
        assert_eq!(missing.first_busy, Some(started));
        let mut offline = next(Some(missing), StartFailureKind::Network);
        assert_eq!(offline.delay(3), Duration::from_secs(60));
        offline.first_busy = Some(started - Duration::from_secs(61));
        let expired = next(Some(offline), StartFailureKind::RemotePort);
        assert_eq!(expired.first_busy, offline.first_busy);
        assert_eq!(expired.delay(3), Duration::from_secs(60));
        assert_eq!(expired.delay(120), Duration::from_secs(120));
    }

    #[test]
    fn helper_recovery_honors_user_and_login_stops() {
        let mut profile = Profile {
            tunnel_mode: TunnelMode::AutoRelease,
            ..default_profile()
        };
        let previous = Some(ReconnectAttempt::RESTORE_START);
        let missing = StartFailureKind::HelperUnavailable;
        assert!(next_reconnect_attempt(&profile, false, previous, missing).is_none());
        profile.reconnect_enabled = true;
        assert!(next_reconnect_attempt(&profile, false, previous, missing).is_some());
        assert!(
            next_reconnect_attempt(&profile, false, previous, StartFailureKind::Permanent)
                .is_none()
        );
        profile.auth_method = AuthMethod::Password;
        profile.remember_ssh_password = true;
        assert!(next_reconnect_attempt(&profile, true, previous, missing).is_none());
    }

    #[test]
    fn offline_start_and_busy_port_share_backoff_without_an_attempt_limit() {
        let mut profile = default_profile();
        let retry = |profile: &Profile, previous, failure| {
            next_reconnect_attempt(profile, false, previous, failure)
        };
        assert!(retry(&profile, None, StartFailureKind::Network).is_none());
        profile.reconnect_enabled = true;
        let mut previous = retry(&profile, None, StartFailureKind::Network);
        assert_eq!(previous, Some(ReconnectAttempt::FIRST_DISCONNECT));
        for n in 1..=25 {
            let port = retry(&profile, previous, StartFailureKind::RemotePort).unwrap();
            assert_eq!(port.port_retries, n);
            assert_eq!(port.number, n * 2);
            let network = retry(&profile, Some(port), StartFailureKind::Network).unwrap();
            assert!(!network.waiting_for_port);
            assert_eq!(network.port_retries, n);
            previous = Some(network);
        }
        assert_eq!(previous.unwrap().delay(3), Duration::from_secs(60));
        assert!(retry(&profile, previous, StartFailureKind::Permanent).is_none());
    }
}
