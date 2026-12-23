use super::*;

#[tauri::command]
pub(super) fn get_environment_status(app: AppHandle) -> Vec<EnvironmentCheck> {
    vec![
        check_ssh(),
        check_ssh_keyscan(),
        // Tauri can only invoke this command after WebView2 has loaded successfully.
        EnvironmentCheck {
            key: "webview2",
            label: "WebView2 Runtime",
            status: "ready",
            detail: "由 Windows WebView2 Runtime 提供桌面 Web 渲染。".to_string(),
        },
        check_profile_store(&app),
    ]
}

#[tauri::command]
pub(super) fn load_profiles(app: AppHandle) -> Result<Vec<Profile>, String> {
    load_profiles_inner(&app)
}

pub(super) fn load_profiles_inner(app: &AppHandle) -> Result<Vec<Profile>, String> {
    let mut profiles = load_persisted_profiles(app)?;
    // IPC callers may save or start the returned profiles immediately.
    // Never convert a stale exception into approval for a different endpoint.
    repair_proxy_permissions(&mut profiles, &profiles_path(app)?);
    Ok(profiles)
}

pub(super) fn load_persisted_profiles(app: &AppHandle) -> Result<Vec<Profile>, String> {
    read_profile_store(&profiles_path(app)?, &legacy_profile_path(app)?)
}

fn read_profile_store(path: &Path, legacy_path: &Path) -> Result<Vec<Profile>, String> {
    if let Some(mut profiles) = read_profile_file::<Vec<Profile>>(path, "配置")? {
        normalize_profiles(&mut profiles);
        return Ok(profiles);
    }

    let Some(mut profile) = read_profile_file::<Profile>(legacy_path, "旧配置")? else {
        return Ok(Vec::new());
    };
    if profile.id.trim().is_empty() {
        profile.id = default_profile_id();
    }
    Ok(vec![profile])
}

// Only a missing file means there are no profiles yet. Any other failure must
// reach the caller, because saving over an unread store would destroy it.
fn read_profile_file<T: serde::de::DeserializeOwned>(
    path: &Path,
    label: &str,
) -> Result<Option<T>, String> {
    let bytes = match fs::read(path) {
        Ok(bytes) => bytes,
        // Rust also reports an unreachable network folder as NotFound. Accept
        // only "file not found" and "path not found".
        Err(error) if matches!(error.raw_os_error(), Some(2 | 3)) => return Ok(None),
        Err(error) => return Err(format!("读取{label}失败 {}：{error}", path.display())),
    };
    serde_json::from_slice(&bytes).map(Some).map_err(|error| {
        keep_malformed_copy(path, &bytes);
        format!("解析{label}失败 {}：{error}", path.display())
    })
}

// Best effort: the caller reports the parse error either way. The name depends
// only on the content, so repeated loads share one copy. An existing copy is
// left alone because the user may be repairing it.
fn keep_malformed_copy(path: &Path, bytes: &[u8]) {
    let stem = path
        .file_stem()
        .and_then(|value| value.to_str())
        .unwrap_or("profiles");
    let digest = format!("{:x}", Sha256::digest(bytes));
    let copy = path.with_file_name(format!("{stem}.corrupt-{}.json", &digest[..16]));
    if !copy.exists() {
        let _ = replace_file_contents(&copy, bytes);
    }
}

#[tauri::command]
pub(super) fn save_profiles(
    app: AppHandle,
    state: State<TunnelManager>,
    profiles: Vec<Profile>,
) -> Result<Vec<Profile>, String> {
    let _lifecycle = state
        .lifecycle
        .lock()
        .map_err(|_| "隧道生命周期锁已损坏".to_string())?;
    let _store_guard = state
        .store_lock
        .lock()
        .map_err(|_| "配置存储锁已损坏".to_string())?;
    save_profiles_inner(&app, state.inner(), profiles)
}

const TUNNELS_NOT_UPDATED: &str =
    "部分隧道未能按新配置更新，可能仍在共享。请查看运行日志，并在任务管理器中确认对应的 ssh.exe 已结束。";
const PASSWORD_NOT_DELETED: &str =
    "旧的 SSH 密码未能从 Windows 凭据管理器中删除，请查看运行日志获取详情。";
const PASSWORD_NOT_BOUND: &str =
    "已保存的 SSH 密码暂时无法处理，配置未保存。请稍后重试，或先关闭“保存 SSH 密码”。";

pub(super) fn save_profiles_inner(
    app: &AppHandle,
    manager: &TunnelManager,
    profiles: Vec<Profile>,
) -> Result<Vec<Profile>, String> {
    let (previous, saved) = replace_profile_store(
        &profiles_path(app)?,
        &legacy_profile_path(app)?,
        profiles,
        |previous, next| {
            // Passwords first. They stay usable if the save is refused, while the
            // second step may have to revoke a record.
            bind_saved_passwords_before_profile_save(previous, next).map_err(|error| {
                push_tunnel_log(app, &manager.logs, "ERROR", None, &error);
                PASSWORD_NOT_BOUND.to_string()
            })?;
            protect_legacy_records(app, manager, previous, next)
        },
        |previous, next| prune_resume_profiles(app, manager, previous, next),
    )?;
    // The new list is on disk. An error returned now would make the window keep
    // the old list, so report what is left to the user as an event.
    for (result, message) in [
        (
            reconcile_tunnels_after_save(app, manager, &previous, &saved),
            TUNNELS_NOT_UPDATED,
        ),
        (
            cleanup_saved_passwords_after_profile_save(&previous, &saved),
            PASSWORD_NOT_DELETED,
        ),
    ] {
        if let Err(error) = result {
            push_tunnel_log(
                app,
                &manager.logs,
                "ERROR",
                None,
                &format!("配置已保存，但后续处理失败：{error}"),
            );
            push_app_event(
                app,
                manager,
                "WARN",
                "tunnel",
                "配置已保存，但未全部生效",
                message,
                None,
            );
        }
    }

    Ok(saved)
}

// Returns the previous and the saved profiles. `before_write` gets a valid list
// and can still refuse it. `after_write` does not run if the new list is invalid,
// refused or could not be saved.
fn replace_profile_store(
    path: &Path,
    legacy_path: &Path,
    mut profiles: Vec<Profile>,
    before_write: impl FnOnce(&[Profile], &[Profile]) -> Result<(), String>,
    after_write: impl FnOnce(&[Profile], &[Profile]),
) -> Result<(Vec<Profile>, Vec<Profile>), String> {
    // Stop before any write if the current store cannot be read. An empty
    // previous list would replace the file and mislead the cleanup after it.
    let mut previous_profiles = read_profile_store(path, legacy_path)?;
    repair_proxy_permissions(&mut previous_profiles, path);
    normalize_profiles(&mut profiles);
    for profile in &mut profiles {
        check_proxy_scope(profile)?;
        if !profile.allow_unverified_proxy {
            profile.unverified_proxy_scope = None;
        }
    }
    merge_profile_server_fields(&mut profiles, &previous_profiles);
    validate_profiles(&profiles)?;

    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|error| format!("创建配置目录失败 {}：{error}", parent.display()))?;
    }

    let raw = serde_json::to_string_pretty(&profiles)
        .map_err(|error| format!("序列化配置失败：{error}"))?;
    before_write(&previous_profiles, &profiles)?;
    write_file_replace(path, &raw)?;
    after_write(&previous_profiles, &profiles);
    Ok((previous_profiles, profiles))
}

pub(super) fn merge_profile_server_fields(profiles: &mut [Profile], previous_profiles: &[Profile]) {
    for profile in profiles {
        let Some(previous) = previous_profiles
            .iter()
            .find(|previous| previous.id == profile.id)
        else {
            continue;
        };
        profile.last_connected_at = match (profile.last_connected_at, previous.last_connected_at) {
            (Some(current), Some(previous)) => Some(current.max(previous)),
            (Some(current), None) => Some(current),
            (None, Some(previous)) => Some(previous),
            (None, None) => None,
        };
    }
}

#[tauri::command(async)]
pub(super) fn list_ssh_config_hosts(app: AppHandle) -> Result<Vec<SshConfigHost>, String> {
    let path = user_ssh_config_path(&app)?;
    if !path.exists() {
        return Ok(Vec::new());
    }

    let home = path
        .parent()
        .and_then(Path::parent)
        .ok_or_else(|| "无法定位用户主目录".to_string())?;
    parse_ssh_config_hosts_from_file(&path, home)
}

#[tauri::command(async)]
pub(super) fn probe_local_proxy(profile: Profile) -> Result<ProxyProbeResult, String> {
    validate_profile(&profile)?;
    Ok(probe_configured_proxy(&profile))
}

#[tauri::command(async)]
pub(super) fn discover_local_proxies(
    profile: Profile,
) -> Result<LocalProxyDiscoveryResult, String> {
    validate_profile(&profile)?;
    Ok(discover_local_proxies_inner(&profile))
}

#[cfg(test)]
mod tests {
    use super::*;

    struct TempStore(PathBuf);

    impl TempStore {
        fn new(name: &str) -> Self {
            let root = env::temp_dir().join(format!(
                "sshnet-profiles-{name}-{}-{}",
                std::process::id(),
                current_time_millis()
            ));
            fs::create_dir_all(&root).unwrap();
            Self(root)
        }

        fn path(&self) -> PathBuf {
            self.0.join(PROFILES_FILE_NAME)
        }

        fn legacy_path(&self) -> PathBuf {
            self.0.join(LEGACY_PROFILE_FILE_NAME)
        }

        fn load(&self) -> Result<Vec<Profile>, String> {
            read_profile_store(&self.path(), &self.legacy_path())
        }

        fn copies(&self) -> Vec<PathBuf> {
            fs::read_dir(&self.0)
                .unwrap()
                .map(|entry| entry.unwrap().path())
                .filter(|path| *path != self.path() && *path != self.legacy_path())
                .collect()
        }
    }

    impl Drop for TempStore {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn missing_files_are_an_empty_store() {
        let store = TempStore::new("missing");
        assert!(store.load().unwrap().is_empty());
        let absent = store.0.join("absent");
        assert!(read_profile_store(
            &absent.join(PROFILES_FILE_NAME),
            &absent.join(LEGACY_PROFILE_FILE_NAME)
        )
        .unwrap()
        .is_empty());
        assert!(store.copies().is_empty());
        assert!(!store.path().exists());
    }

    #[test]
    fn an_unreadable_store_is_an_error_without_a_copy_or_legacy_fallback() {
        let store = TempStore::new("unreadable");
        fs::create_dir(store.path()).unwrap();
        fs::write(store.legacy_path(), r#"{"id":"legacy"}"#).unwrap();
        assert!(store.load().unwrap_err().starts_with("读取配置失败"));
        assert!(store.path().is_dir());
        assert!(store.copies().is_empty());

        fs::remove_dir(store.path()).unwrap();
        fs::remove_file(store.legacy_path()).unwrap();
        fs::create_dir(store.legacy_path()).unwrap();
        assert!(store.load().unwrap_err().starts_with("读取旧配置失败"));
        assert!(store.copies().is_empty());
    }

    #[test]
    fn a_save_never_replaces_a_store_that_cannot_be_read() {
        let store = TempStore::new("save");
        let save = |profiles| {
            let mut writes = 0;
            let result = replace_profile_store(
                &store.path(),
                &store.legacy_path(),
                profiles,
                |_, _| Ok(()),
                |_, _| writes += 1,
            );
            (result, writes)
        };
        let damaged = br#"[{"id":"office","#;
        fs::write(store.path(), damaged).unwrap();
        for profiles in [vec![], vec![default_profile()]] {
            let (result, writes) = save(profiles);
            assert!(result.unwrap_err().starts_with("解析配置失败"));
            assert_eq!(writes, 0);
            assert_eq!(fs::read(store.path()).unwrap(), damaged);
        }

        fs::remove_file(store.path()).unwrap();
        let (result, writes) = save(vec![default_profile()]);
        let (previous, saved) = result.unwrap();
        assert_eq!((previous.len(), saved.len(), writes), (0, 1, 1));
        assert_eq!(store.load().unwrap()[0].id, saved[0].id);

        // The restart records must survive a save that fails while writing.
        let before = fs::read(store.path()).unwrap();
        let tmp = store.path().with_extension("json.tmp");
        fs::create_dir(&tmp).unwrap();
        let (result, writes) = save(vec![]);
        assert!(result.unwrap_err().starts_with("保存文件失败"));
        assert_eq!(writes, 0);
        assert_eq!(fs::read(store.path()).unwrap(), before);
        fs::remove_dir(tmp).unwrap();

        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            // Another program allows deletion but no reads, so a rename over
            // the file would still succeed.
            let before = fs::read(store.path()).unwrap();
            let lock = fs::OpenOptions::new()
                .read(true)
                .share_mode(4)
                .open(store.path())
                .unwrap();
            let (result, writes) = save(vec![]);
            assert!(result.unwrap_err().starts_with("读取配置失败"));
            assert_eq!(writes, 0);
            drop(lock);
            assert_eq!(fs::read(store.path()).unwrap(), before);
        }
    }

    #[test]
    fn a_refused_save_leaves_the_store_and_the_records_alone() {
        let store = TempStore::new("refused");
        let save = |profiles, refuse: bool| {
            let (mut checks, mut writes) = (Vec::new(), 0);
            let result = replace_profile_store(
                &store.path(),
                &store.legacy_path(),
                profiles,
                |previous, next| {
                    let port = |list: &[Profile]| list.first().map(|p| p.ssh_port);
                    checks.push((port(previous), port(next)));
                    if refuse {
                        return Err("refused".to_string());
                    }
                    Ok(())
                },
                |_, _| writes += 1,
            );
            (result.map(|_| ()), checks, writes)
        };
        let old = default_profile();
        let new = Profile {
            ssh_port: 2222,
            ..old.clone()
        };
        assert_eq!(save(vec![old], false), (Ok(()), vec![(None, Some(22))], 1));
        let before = fs::read(store.path()).unwrap();
        assert_eq!(
            save(vec![new.clone()], true),
            (Err("refused".to_string()), vec![(Some(22), Some(2222))], 0)
        );
        assert_eq!(fs::read(store.path()).unwrap(), before);
        // An invalid list must not touch the records or passwords either.
        let invalid = Profile {
            ssh_host: String::new(),
            ..new.clone()
        };
        let (result, checks, writes) = save(vec![invalid], false);
        assert!(result.is_err());
        assert_eq!((checks.len(), writes), (0, 0));
        assert_eq!(fs::read(store.path()).unwrap(), before);
        assert_eq!(
            save(vec![new], false),
            (Ok(()), vec![(Some(22), Some(2222))], 1)
        );
    }

    #[test]
    fn a_malformed_store_stays_intact_and_gets_one_copy() {
        for (name, raw) in [
            ("truncated", br#"[{"id":"office","#.as_slice()),
            ("encoding", b"[{\"id\":\"\xff\xfe\"}]".as_slice()),
        ] {
            let store = TempStore::new(name);
            fs::write(store.path(), raw).unwrap();
            for _ in 0..2 {
                assert!(store.load().unwrap_err().starts_with("解析配置失败"));
            }
            assert_eq!(fs::read(store.path()).unwrap(), raw);
            let copies = store.copies();
            assert_eq!(copies.len(), 1);
            assert_eq!(fs::read(&copies[0]).unwrap(), raw);

            // A copy the user has started to repair is not overwritten.
            fs::write(&copies[0], "[]").unwrap();
            assert!(store.load().is_err());
            assert_eq!(fs::read(&copies[0]).unwrap(), b"[]");
        }
    }

    #[test]
    fn a_failed_copy_does_not_hide_the_parse_error() {
        let store = TempStore::new("copy-failure");
        fs::write(store.path(), "{").unwrap();
        assert!(store.load().is_err());
        let copy = store.copies().remove(0);
        fs::remove_file(&copy).unwrap();
        // The replacement file cannot be created over a directory.
        fs::create_dir(copy.with_extension("json.tmp")).unwrap();
        assert!(store.load().unwrap_err().starts_with("解析配置失败"));
        assert!(!copy.exists());
        assert_eq!(fs::read(store.path()).unwrap(), b"{");
    }

    #[test]
    fn a_valid_store_is_normalized_and_takes_priority_over_the_legacy_file() {
        let store = TempStore::new("valid");
        fs::write(
            store.path(),
            r#"[{"id":"office","name":"Office"},{"id":"office","name":"Copy"}]"#,
        )
        .unwrap();
        fs::write(store.legacy_path(), "{").unwrap();
        let profiles = store.load().unwrap();
        assert_eq!(
            profiles
                .iter()
                .map(|profile| (profile.id.as_str(), profile.name.as_str()))
                .collect::<Vec<_>>(),
            [("office", "Office"), ("office-2", "Copy")]
        );
        assert!(store.copies().is_empty());

        // An existing empty list is not a reason to import the legacy profile.
        fs::write(store.path(), "[]").unwrap();
        assert!(store.load().unwrap().is_empty());
    }

    #[test]
    fn a_legacy_profile_still_migrates_and_a_malformed_one_is_reported() {
        let store = TempStore::new("legacy");
        fs::write(
            store.legacy_path(),
            r#"{"id":" ","name":"Legacy","sshHost":"legacy.example"}"#,
        )
        .unwrap();
        let profiles = store.load().unwrap();
        assert_eq!(profiles.len(), 1);
        assert_eq!(profiles[0].id, default_profile_id());
        assert_eq!(profiles[0].ssh_host, "legacy.example");
        assert!(store.copies().is_empty());
        assert!(!store.path().exists());

        fs::write(store.legacy_path(), "{").unwrap();
        for _ in 0..2 {
            assert!(store.load().unwrap_err().starts_with("解析旧配置失败"));
        }
        assert_eq!(fs::read(store.legacy_path()).unwrap(), b"{");
        assert_eq!(store.copies().len(), 1);
    }
}
