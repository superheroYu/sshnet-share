use super::*;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct ReconnectAttempt {
    pub(super) number: u32,
    pub(super) port_retries: u32,
    pub(super) waiting_for_port: bool,
    // Preserve this across other errors. Only a new recovery cycle gets a
    // fresh opportunity to wait for a stale helper's 60-second lease.
    first_busy: Option<Instant>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum StartFailureKind {
    RemotePort,
    Network,
    HelperUnavailable,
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
        StartFailureKind::Network => false,
        StartFailureKind::Other | StartFailureKind::HelperUnavailable if previous.is_some() => {
            false
        }
        _ => return None,
    };
    let first_busy = previous.and_then(|attempt| attempt.first_busy).or_else(|| {
        (waiting_for_port && profile.tunnel_mode == TunnelMode::AutoRelease).then(Instant::now)
    });
    Some(ReconnectAttempt {
        number: previous.map_or(1, |attempt| attempt.number.saturating_add(1)),
        port_retries: port_retries.saturating_add(u32::from(waiting_for_port)),
        waiting_for_port,
        first_busy,
    })
}

impl ReconnectAttempt {
    // Restoring is a continuation of an earlier connection. Unknown SSH exit
    // messages should be retried, starting with the first configured delay.
    pub(super) const RESTORE_START: Self = Self {
        number: 0,
        port_retries: 0,
        waiting_for_port: false,
        first_busy: None,
    };

    pub(super) const FIRST_DISCONNECT: Self = Self {
        number: 1,
        port_retries: 0,
        waiting_for_port: false,
        first_busy: None,
    };

    fn delay(self, interval_seconds: u16) -> Duration {
        let base = u64::from(interval_seconds);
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
        let detail = if self.waiting_for_port {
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
            detail,
            pid: None,
            last_connected_at: profile.last_connected_at,
        }
    }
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

pub(super) fn prepare_reconnect_start(
    app: &AppHandle,
    manager: &TunnelManager,
    profile: &mut Profile,
    expected_generation: u64,
) -> Result<ReconnectAttempt, String> {
    let current_generation = reconnect_generation(manager, &profile.id)?;
    let task = {
        let mut guard = manager
            .reconnects
            .lock()
            .map_err(|_| "重连任务状态锁已损坏".to_string())?;
        let Some(task) = guard.get(&profile.id) else {
            return Err("自动重连已取消。".to_string());
        };
        if task.generation != expected_generation || current_generation != expected_generation {
            return Err("自动重连已取消。".to_string());
        }
        guard.remove(&profile.id)
    };

    let Some(task) = task else {
        return Err("自动重连已取消。".to_string());
    };
    let Some(current_profile) = current_reconnect_profile(app, &task.profile)? else {
        return Err("自动重连已取消：配置已删除、连接目标已变更或已关闭自动重连。".to_string());
    };
    validate_profile(&current_profile)?;
    *profile = current_profile;
    Ok(task.attempt)
}

pub(super) fn current_reconnect_profile(
    app: &AppHandle,
    previous: &Profile,
) -> Result<Option<Profile>, String> {
    Ok(load_profiles_inner(app)?
        .into_iter()
        .find(|profile| can_resume(profile) && same_resume_target(previous, profile)))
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
    let Some(profile) = current_reconnect_profile(app, &profile)? else {
        return Ok(TunnelStatus {
            status: "failed",
            tunnel_mode: None,
            detail: reason.to_string(),
            pid: None,
            last_connected_at: profile.last_connected_at,
        });
    };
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
