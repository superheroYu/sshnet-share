use super::*;

pub(super) fn show_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
        // Windows can deny set_focus() when another app owns the foreground.
        // Briefly toggling always-on-top forces the window to come to front.
        #[cfg(target_os = "windows")]
        {
            let _ = window.set_always_on_top(true);
            let _ = window.set_always_on_top(false);
        }
    }
}

pub(super) fn show_logs_window(app: &AppHandle) {
    show_main_window(app);
    let _ = app.emit(TRAY_SHOW_LOGS_EVENT, ());
}

pub(super) fn notify_tray_result(app: &AppHandle, title: &str, body: &str) {
    notify_tray_result_with_level(app, "INFO", title, body);
}

pub(super) fn notify_tray_result_with_level(
    app: &AppHandle,
    level: &str,
    title: &str,
    body: &str,
) {
    let manager = app.state::<TunnelManager>();
    push_app_event(app, manager.inner(), level, "tray", title, body, None);
    let _ = app.notification().builder().title(title).body(body).show();
}

pub(super) fn concise_tray_error(error: &str) -> String {
    let first_line = error.lines().next().unwrap_or(error).trim();
    if first_line.chars().count() > 120 {
        format!("{}...", first_line.chars().take(117).collect::<String>())
    } else {
        first_line.to_string()
    }
}

// The notification quotes only the first failure. Put a blocked proxy there
// because it stays blocked until the user starts that profile individually.
fn push_tray_failure(
    failures: &mut Vec<String>,
    language: TrayLanguage,
    name: &str,
    error: &str,
) {
    let entry = format!("{}: {}", language.profile_name(name), language.error_text(error));
    if error == PROXY_RECONFIRM {
        failures.insert(0, entry);
    } else {
        failures.push(entry);
    }
}

// Keeps the reason visible after the event: the window asks for the status every
// few seconds. The profile may have been started since the refusal, so check
// under lifecycle. An exited child still belongs to the monitor.
fn remember_refused_start(
    manager: &TunnelManager,
    profile_id: &str,
    status: &TunnelStatus,
) -> Result<bool, String> {
    if pending_status(manager, profile_id)?.is_some()
        || reconnect_status(manager, profile_id)?.is_some()
        || manager
            .children
            .lock()
            .map_err(|_| "隧道状态锁已损坏".to_string())?
            .contains_key(profile_id)
    {
        return Ok(false);
    }
    manager
        .failures
        .lock()
        .map_err(|_| "隧道状态锁已损坏".to_string())?
        .insert(profile_id.to_string(), status.clone());
    Ok(true)
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(super) enum TrayLanguage {
    #[default]
    ZhCn,
    EnUs,
}

impl TrayLanguage {
    fn from_code(language: &str) -> Result<Self, String> {
        match language {
            "zh-CN" => Ok(Self::ZhCn),
            "en-US" => Ok(Self::EnUs),
            _ => Err(format!("Unsupported tray language: {language}")),
        }
    }

    fn open_label(self) -> &'static str {
        match self {
            Self::ZhCn => "\u{6253}\u{5f00}\u{4e3b}\u{7a97}\u{53e3}",
            Self::EnUs => "Open Main Window",
        }
    }

    fn start_label(self) -> &'static str {
        match self {
            Self::ZhCn => "\u{542f}\u{52a8}\u{5168}\u{90e8}\u{914d}\u{7f6e}",
            Self::EnUs => "Start All Profiles",
        }
    }

    fn stop_label(self) -> &'static str {
        match self {
            Self::ZhCn => "\u{505c}\u{6b62}\u{5168}\u{90e8}\u{96a7}\u{9053}",
            Self::EnUs => "Stop All Tunnels",
        }
    }

    fn logs_label(self) -> &'static str {
        match self {
            Self::ZhCn => "\u{67e5}\u{770b}\u{65e5}\u{5fd7}",
            Self::EnUs => "View Logs",
        }
    }

    fn floating_label(self) -> &'static str {
        match self {
            // 显示状态浮窗
            Self::ZhCn => "\u{663e}\u{793a}\u{72b6}\u{6001}\u{6d6e}\u{7a97}",
            Self::EnUs => "Toggle Status Overlay",
        }
    }

    fn quit_label(self) -> &'static str {
        match self {
            Self::ZhCn => "\u{9000}\u{51fa}",
            Self::EnUs => "Quit",
        }
    }

    // Like displayProfileName in src/lib/display.ts.
    fn profile_name(self, name: &str) -> String {
        let new_number = name
            .strip_prefix("新建配置")
            .filter(|rest| rest.trim_start().chars().all(|ch| ch.is_ascii_digit()));
        match (self, new_number) {
            (Self::EnUs, _) if name == "默认配置" => "Default Profile".to_string(),
            (Self::EnUs, Some(number)) => format!("New Profile{number}"),
            _ => name.to_string(),
        }
    }

    // Backend errors are Chinese. Keep the English wording in step with
    // src/lib/display.ts.
    fn error_text(self, error: &str) -> String {
        match (self, error) {
            (Self::ZhCn, _) => concise_tray_error(error),
            (Self::EnUs, PROXY_RECONFIRM) => "The local proxy changed. Automatic recovery is paused. Verify the proxy and start the tunnel manually.".to_string(),
            (Self::EnUs, PROXY_MISSED_LOOPBACK) => "Sharing was blocked because the proxy did not reach the local check address. Make 127.0.0.1 direct in the proxy software.".to_string(),
            (Self::EnUs, _) if error.is_ascii() => concise_tray_error(error),
            (Self::EnUs, _) => "The main window shows the reason.".to_string(),
        }
    }

    fn busy_text(self, error: &str) -> String {
        match self {
            Self::ZhCn => error.to_string(),
            Self::EnUs => "Another tray task is still running.".to_string(),
        }
    }

    fn starting_text(self) -> &'static str {
        match self {
            Self::ZhCn => "正在从托盘启动配置...",
            Self::EnUs => "Starting all profiles from the tray...",
        }
    }

    fn start_failed_text(self, error: &str) -> String {
        let summary = self.error_text(error);
        match self {
            Self::ZhCn => format!("启动失败：{summary}"),
            Self::EnUs => format!("Start failed. {summary}"),
        }
    }

    fn restart_text(self) -> &'static str {
        match self {
            Self::ZhCn => "更新安装程序未能启动，SSHNet Share 正在重新启动。",
            Self::EnUs => "The update installer could not be started. SSHNet Share is restarting.",
        }
    }

    fn stopping_text(self) -> &'static str {
        match self {
            Self::ZhCn => "正在从托盘停止隧道...",
            Self::EnUs => "Stopping all tunnels from the tray...",
        }
    }

    fn stopped_text(self, count: usize) -> String {
        match self {
            Self::ZhCn => format!("停止完成：已处理 {count} 个隧道。"),
            Self::EnUs => format!("Stop finished. Tunnels processed: {count}."),
        }
    }

    fn stop_failed_text(self, error: &str) -> String {
        let summary = self.error_text(error);
        match self {
            Self::ZhCn => format!("停止失败：{summary}"),
            Self::EnUs => format!("Stop failed. {summary}"),
        }
    }

    fn start_result(
        self,
        connected: usize,
        pending: usize,
        total: usize,
        failures: &[String],
    ) -> (&'static str, String) {
        let failed = failures.len();
        let first = failures.first().map_or("", String::as_str);
        if pending > 0 {
            (
                if failed == 0 { "INFO" } else { "WARN" },
                match self {
                    Self::ZhCn => format!(
                        "已连接 {connected}/{total}，正在连接 {pending}，失败 {failed}。{first}"
                    ),
                    Self::EnUs => format!(
                        "Connected: {connected}/{total}. Connecting: {pending}. Failed: {failed}. {first}"
                    )
                    .trim_end()
                    .to_string(),
                },
            )
        } else if failed == 0 {
            (
                "INFO",
                match self {
                    Self::ZhCn => format!("启动完成：已处理 {connected}/{total} 个配置。"),
                    Self::EnUs => {
                        format!("Start finished. Profiles processed: {connected}/{total}.")
                    }
                },
            )
        } else if connected == 0 {
            (
                "ERROR",
                match self {
                    Self::ZhCn => format!("启动失败：{failed} 个配置均未启动。{first}"),
                    Self::EnUs => {
                        format!("Start failed. Profiles not started: {failed}/{total}. {first}")
                    }
                },
            )
        } else {
            (
                "WARN",
                match self {
                    Self::ZhCn => format!(
                        "启动部分失败：成功 {connected}/{total}，失败 {failed}。{first}"
                    ),
                    Self::EnUs => format!(
                        "Some profiles did not start. Connected: {connected}/{total}. Failed: {failed}. {first}"
                    ),
                },
            )
        }
    }
}

fn tray_language(manager: &TunnelManager) -> TrayLanguage {
    manager
        .tray_language
        .lock()
        .map(|language| *language)
        .unwrap_or_default()
}

fn build_tray_menu<R: tauri::Runtime, M: Manager<R>>(
    app: &M,
    language: TrayLanguage,
) -> tauri::Result<Menu<R>> {
    let open_item = MenuItem::with_id(app, TRAY_OPEN, language.open_label(), true, None::<&str>)?;
    let start_item =
        MenuItem::with_id(app, TRAY_START, language.start_label(), true, None::<&str>)?;
    let stop_item = MenuItem::with_id(app, TRAY_STOP, language.stop_label(), true, None::<&str>)?;
    let logs_item = MenuItem::with_id(app, TRAY_LOGS, language.logs_label(), true, None::<&str>)?;
    let floating_item =
        MenuItem::with_id(app, TRAY_FLOATING, language.floating_label(), true, None::<&str>)?;
    let quit_item = MenuItem::with_id(app, TRAY_QUIT, language.quit_label(), true, None::<&str>)?;
    let separator = PredefinedMenuItem::separator(app)?;
    Menu::with_items(
        app,
        &[
            &open_item,
            &start_item,
            &stop_item,
            &logs_item,
            &floating_item,
            &separator,
            &quit_item,
        ],
    )
}

#[tauri::command]
pub(super) fn set_tray_language(
    app: AppHandle,
    state: State<TunnelManager>,
    language: String,
) -> Result<(), String> {
    let language = TrayLanguage::from_code(&language)?;
    // Before the menu, so that notifications follow even if the menu fails.
    *state
        .tray_language
        .lock()
        .map_err(|_| "托盘语言状态锁已损坏".to_string())? = language;
    let menu = build_tray_menu(&app, language).map_err(|error| error.to_string())?;
    let tray = app
        .tray_by_id(TRAY_ICON_ID)
        .ok_or_else(|| "Tray icon is not available.".to_string())?;
    tray.set_menu(Some(menu)).map_err(|error| error.to_string())
}

// The updater removes the tray icon and hides the windows before it starts the
// installer. If that fails, the app would keep sharing with no way to control it.
// Returns whether the app restarts.
#[tauri::command]
pub(super) fn restart_after_failed_install(app: AppHandle) -> bool {
    // A failed download or signature check has not touched the interface.
    if app.tray_by_id(TRAY_ICON_ID).is_some() {
        return false;
    }
    let state = app.state::<TunnelManager>();
    push_tunnel_log_with_source(
        &app,
        &state.logs,
        "ERROR",
        "app",
        None,
        "The update installer could not be started. Restarting to restore the window and tray icon",
    );
    let language = tray_language(state.inner());
    notify_tray_result_with_level(&app, "ERROR", "SSHNet Share", language.restart_text());
    let handle = app.clone();
    thread::spawn(move || {
        // The notification is sent in the background. An immediate exit loses it.
        thread::sleep(Duration::from_secs(1));
        // The exit handler ends the tunnels and keeps their restart records.
        handle.request_restart();
    });
    true
}

pub(super) struct TrayTaskGuard {
    app: AppHandle,
}

impl Drop for TrayTaskGuard {
    fn drop(&mut self) {
        let manager = self.app.state::<TunnelManager>();
        clear_tray_task(manager.inner());
    }
}

pub(super) fn reserve_tray_task(
    manager: &TunnelManager,
    task_name: &'static str,
) -> Result<(), String> {
    let mut guard = manager
        .tray_task
        .lock()
        .map_err(|_| "托盘任务状态锁已损坏".to_string())?;
    if let Some(active) = *guard {
        return Err(format!("已有托盘任务正在执行：{active}"));
    }
    *guard = Some(task_name);
    Ok(())
}

pub(super) fn clear_tray_task(manager: &TunnelManager) {
    if let Ok(mut guard) = manager.tray_task.lock() {
        *guard = None;
    }
}

pub(super) fn try_begin_tray_task(
    app: &AppHandle,
    task_name: &'static str,
) -> Result<TrayTaskGuard, String> {
    let manager = app.state::<TunnelManager>();
    reserve_tray_task(manager.inner(), task_name)?;
    Ok(TrayTaskGuard { app: app.clone() })
}

pub(super) fn start_saved_profiles_from_tray(app: &AppHandle) {
    let state = app.state::<TunnelManager>();
    let language = tray_language(state.inner());
    let tray_task_guard = match try_begin_tray_task(app, "启动全部配置") {
        Ok(guard) => guard,
        Err(error) => {
            notify_tray_result_with_level(
                app,
                "WARN",
                "SSHNet Share",
                &language.busy_text(&error),
            );
            push_tunnel_log(
                app,
                &state.logs,
                "WARN",
                None,
                &format!("托盘启动已忽略：{error}"),
            );
            return;
        }
    };
    let app = app.clone();
    thread::spawn(move || {
        let _tray_task_guard = tray_task_guard;
        let state = app.state::<TunnelManager>();
        // Before anything that takes time. A stop from now on comes after the click.
        let clicked = reconnect_generations(state.inner());
        notify_tray_result(&app, "SSHNet Share", language.starting_text());
        let snapshot = clicked.and_then(|clicked| {
            snapshot_saved_profiles(state.inner(), &clicked, || load_profiles_inner(&app))
        });
        match snapshot {
            Ok(profiles) => {
                let total = profiles.len();
                let mut success_count = 0_usize;
                let mut pending_count = 0_usize;
                let mut failures = Vec::<String>::new();
                for (profile, generation) in profiles {
                    let profile_id = profile.id.clone();
                    let profile_name = profile.name.clone();
                    let last_connected_at = profile.last_connected_at;
                    let request = StartRequest::Bulk(generation);
                    match start_tunnel_inner(&app, state.inner(), profile, None, request) {
                        // The user stopped, deleted or changed it since the click.
                        // That is neither a start nor a failure.
                        Ok(status) if status.status == "stopped" => {
                            push_tunnel_log(
                                &app,
                                &state.logs,
                                "INFO",
                                Some(&profile_id),
                                &status.detail,
                            );
                        }
                        Ok(status) if status.status != "running" => {
                            pending_count += 1;
                        }
                        Ok(status) => {
                            success_count += 1;
                            push_tunnel_log(
                                &app,
                                &state.logs,
                                "INFO",
                                Some(&profile_id),
                                &format!("托盘启动完成：{}", status.detail),
                            );
                        }
                        Err(error) => {
                            push_tray_failure(&mut failures, language, &profile_name, &error);
                            push_tunnel_log(
                                &app,
                                &state.logs,
                                "ERROR",
                                Some(&profile_id),
                                &format!("托盘启动失败：{error}"),
                            );
                            let status = TunnelStatus {
                                status: "failed",
                                tunnel_mode: None,
                                flow_control: None,
                                active_endpoint: None,
                                detail: error,
                                pid: None,
                                last_connected_at,
                            };
                            // The event stays inside the lock. A later start
                            // must not be followed by this older status.
                            if let Ok(_lifecycle) = state.lifecycle.lock() {
                                if remember_refused_start(state.inner(), &profile_id, &status)
                                    == Ok(true)
                                {
                                    emit_status_changed(&app, &profile_id, &status);
                                }
                            }
                        }
                    }
                }
                let (level, body) =
                    language.start_result(success_count, pending_count, total, &failures);
                notify_tray_result_with_level(&app, level, "SSHNet Share", &body);
            }
            Err(error) => {
                push_tunnel_log(
                    &app,
                    &state.logs,
                    "ERROR",
                    None,
                    &format!("托盘启动失败：{error}"),
                );
                notify_tray_result_with_level(
                    &app,
                    "ERROR",
                    "SSHNet Share",
                    &language.start_failed_text(&error),
                );
            }
        }
    });
}

pub(super) fn stop_tunnels_from_tray(app: &AppHandle) {
    let state = app.state::<TunnelManager>();
    let language = tray_language(state.inner());
    let tray_task_guard = match try_begin_tray_task(app, "停止全部隧道") {
        Ok(guard) => guard,
        Err(error) => {
            notify_tray_result_with_level(
                app,
                "WARN",
                "SSHNet Share",
                &language.busy_text(&error),
            );
            push_tunnel_log(
                app,
                &state.logs,
                "WARN",
                None,
                &format!("托盘停止已忽略：{error}"),
            );
            return;
        }
    };
    let app = app.clone();
    thread::spawn(move || {
        let _tray_task_guard = tray_task_guard;
        let state = app.state::<TunnelManager>();
        notify_tray_result(&app, "SSHNet Share", language.stopping_text());
        match stop_all_tunnels_inner(&app, state.inner()) {
            Ok(status) => {
                let count = status.len();
                push_tunnel_log(
                    &app,
                    &state.logs,
                    "INFO",
                    None,
                    &format!("托盘停止完成：已处理 {} 个隧道", status.len()),
                );
                notify_tray_result(&app, "SSHNet Share", &language.stopped_text(count));
            }
            Err(error) => {
                push_tunnel_log(
                    &app,
                    &state.logs,
                    "ERROR",
                    None,
                    &format!("托盘停止失败：{error}"),
                );
                notify_tray_result_with_level(
                    &app,
                    "ERROR",
                    "SSHNet Share",
                    &language.stop_failed_text(&error),
                );
            }
        }
    });
}

pub(super) fn setup_tray(app: &mut tauri::App) -> tauri::Result<()> {
    let menu = build_tray_menu(app, TrayLanguage::ZhCn)?;

    let mut tray = TrayIconBuilder::with_id(TRAY_ICON_ID)
        .tooltip("SSHNet Share")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id().as_ref() {
            TRAY_OPEN => show_main_window(app),
            TRAY_LOGS => show_logs_window(app),
            TRAY_FLOATING => toggle_floating_window_inner(app),
            TRAY_START => start_saved_profiles_from_tray(app),
            TRAY_STOP => stop_tunnels_from_tray(app),
            TRAY_QUIT => app.exit(0),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        });

    if let Some(icon) = app.default_window_icon() {
        tray = tray.icon(icon.clone());
    }

    tray.build(app)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tray_result_quotes_a_blocked_proxy_before_other_failures() {
        let mut failures = Vec::new();
        push_tray_failure(&mut failures, TrayLanguage::ZhCn, "a", "无效配置");
        push_tray_failure(&mut failures, TrayLanguage::ZhCn, "b", PROXY_RECONFIRM);
        assert_eq!(
            failures,
            [format!("b: {PROXY_RECONFIRM}"), "a: 无效配置".to_string()]
        );
    }

    fn refused(detail: &str) -> TunnelStatus {
        TunnelStatus {
            status: "failed",
            tunnel_mode: None,
            flow_control: None,
            active_endpoint: None,
            detail: detail.to_string(),
            pid: None,
            last_connected_at: None,
        }
    }

    fn remembered(manager: &TunnelManager, id: &str) -> Option<String> {
        let failures = manager.failures.lock().unwrap();
        failures.get(id).map(|status| status.detail.clone())
    }

    #[test]
    fn a_refused_start_keeps_its_reason_until_the_next_start() {
        let manager = TunnelManager::default();
        let profile = default_profile();
        for reason in ["无效配置", PROXY_RECONFIRM] {
            assert_eq!(
                remember_refused_start(&manager, &profile.id, &refused(reason)),
                Ok(true)
            );
            assert_eq!(remembered(&manager, &profile.id).as_deref(), Some(reason));
        }
        assert_eq!(remembered(&manager, "other"), None);
        register_start(&manager, &profile, 0).unwrap();
        assert_eq!(remembered(&manager, &profile.id), None);
    }

    #[test]
    fn a_refused_start_does_not_replace_a_live_tunnel() {
        let manager = TunnelManager::default();
        let refuse = |id: &str| remember_refused_start(&manager, id, &refused("无效配置"));

        let starting = Profile {
            id: "starting".into(),
            ..default_profile()
        };
        register_start(&manager, &starting, 0).unwrap();
        assert_eq!(refuse("starting"), Ok(false));

        manager.reconnects.lock().unwrap().insert(
            "retrying".into(),
            ReconnectTask {
                profile: default_profile(),
                attempt: ReconnectAttempt::FIRST_DISCONNECT,
                generation: 0,
                next_attempt_at: Instant::now(),
            },
        );
        assert_eq!(refuse("retrying"), Ok(false));

        let mut command = hidden_command("cmd");
        command
            .args(["/D", "/K"])
            .stdin(Stdio::piped())
            .stdout(Stdio::null());
        let child = ManagedChild::new(command.spawn().unwrap(), default_profile()).unwrap();
        manager
            .children
            .lock()
            .unwrap()
            .insert("running".into(), child);
        assert_eq!(refuse("running"), Ok(false));
        // The monitor has not seen this exit yet. It decides about a reconnect,
        // so the child must stay in the map.
        {
            let mut children = manager.children.lock().unwrap();
            let child = children.get_mut("running").unwrap();
            child.kill_and_wait().unwrap();
        }
        assert_eq!(refuse("running"), Ok(false));
        assert!(manager.children.lock().unwrap().contains_key("running"));

        assert!(manager.failures.lock().unwrap().is_empty());
    }

    #[test]
    fn chinese_tray_texts_are_unchanged() {
        let zh = TrayLanguage::default();
        assert_eq!(zh, TrayLanguage::ZhCn);
        let failures = ["a: 无效配置".to_string(), "b: 无效配置".to_string()];
        for (result, level, text) in [
            (
                zh.start_result(1, 2, 3, &[]),
                "INFO",
                "已连接 1/3，正在连接 2，失败 0。",
            ),
            (
                zh.start_result(0, 1, 3, &failures),
                "WARN",
                "已连接 0/3，正在连接 1，失败 2。a: 无效配置",
            ),
            (
                zh.start_result(3, 0, 3, &[]),
                "INFO",
                "启动完成：已处理 3/3 个配置。",
            ),
            (
                zh.start_result(0, 0, 2, &failures),
                "ERROR",
                "启动失败：2 个配置均未启动。a: 无效配置",
            ),
            (
                zh.start_result(1, 0, 3, &failures),
                "WARN",
                "启动部分失败：成功 1/3，失败 2。a: 无效配置",
            ),
        ] {
            assert_eq!(result, (level, text.to_string()));
        }
        assert_eq!(zh.starting_text(), "正在从托盘启动配置...");
        assert_eq!(zh.stopping_text(), "正在从托盘停止隧道...");
        assert_eq!(
            zh.restart_text(),
            "更新安装程序未能启动，SSHNet Share 正在重新启动。"
        );
        assert_eq!(zh.stopped_text(2), "停止完成：已处理 2 个隧道。");
        assert_eq!(zh.start_failed_text("原因\n详情"), "启动失败：原因");
        assert_eq!(zh.stop_failed_text("原因"), "停止失败：原因");
        assert_eq!(zh.busy_text("忙"), "忙");
        assert_eq!(zh.profile_name("默认配置"), "默认配置");
        assert_eq!(zh.error_text(PROXY_RECONFIRM), PROXY_RECONFIRM);
        assert_eq!(
            zh.error_text(PROXY_MISSED_LOOPBACK),
            concise_tray_error(PROXY_MISSED_LOOPBACK)
        );
    }

    #[test]
    fn english_tray_texts_contain_no_chinese() {
        let en = TrayLanguage::EnUs;
        let mut texts = vec![
            en.starting_text().to_string(),
            en.stopping_text().to_string(),
            en.restart_text().to_string(),
            en.stopped_text(2),
            en.busy_text("已有托盘任务正在执行：启动全部配置"),
            en.start_failed_text("读取配置失败"),
            en.stop_failed_text("停止 ssh.exe 失败：拒绝访问。"),
        ];
        let mut failures = Vec::new();
        for (name, error) in [
            ("默认配置", "SSH Host 不能为空"),
            ("新建配置", PROXY_MISSED_LOOPBACK),
            ("新建配置 2", PROXY_RECONFIRM),
        ] {
            push_tray_failure(&mut failures, en, name, error);
        }
        for (connected, pending, failures) in [
            (0, 0, &failures[..]),
            (1, 0, &failures[..]),
            (1, 1, &failures[..]),
            (4, 0, &[]),
            (3, 1, &[]),
        ] {
            texts.push(en.start_result(connected, pending, 4, failures).1);
        }
        texts.extend(failures.iter().cloned());
        for text in &texts {
            assert!(text.is_ascii(), "{text}");
            assert_eq!(text.trim(), text);
        }
        assert_eq!(
            failures,
            [
                "New Profile 2: The local proxy changed. Automatic recovery is paused. Verify the proxy and start the tunnel manually.",
                "Default Profile: The main window shows the reason.",
                "New Profile: Sharing was blocked because the proxy did not reach the local check address. Make 127.0.0.1 direct in the proxy software.",
            ]
        );
        let window = include_str!("../../src/lib/display.ts");
        for error in [PROXY_RECONFIRM, PROXY_MISSED_LOOPBACK] {
            assert!(window.contains(&en.error_text(error)));
        }
        // English errors and names chosen by the user are quoted as they are.
        assert_eq!(en.error_text("SSH user is invalid"), "SSH user is invalid");
        assert_eq!(en.profile_name("新建配置服务器"), "新建配置服务器");
        assert_eq!(en.profile_name("办公室"), "办公室");
    }

    #[test]
    fn notifications_follow_the_remembered_language() {
        let manager = TunnelManager::default();
        assert_eq!(tray_language(&manager), TrayLanguage::ZhCn);
        *manager.tray_language.lock().unwrap() = TrayLanguage::from_code("en-US").unwrap();
        assert_eq!(tray_language(&manager), TrayLanguage::EnUs);
    }
}
