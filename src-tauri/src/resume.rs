use super::*;
use std::collections::BTreeSet;

type ResumeIds = BTreeSet<String>;

pub(super) fn can_resume(profile: &Profile) -> bool {
    profile.reconnect_enabled
        && match profile.auth_method {
            AuthMethod::Key | AuthMethod::Agent => true,
            AuthMethod::Password => profile.remember_ssh_password,
            AuthMethod::Pageant => false,
        }
}

// Reordering or renaming a profile should not change what it connects to.
// Reusing its ID for another destination must not grant automatic startup.
pub(super) fn same_resume_target(a: &Profile, b: &Profile) -> bool {
    a.id == b.id
        && a.tunnel_mode == b.tunnel_mode
        && a.ssh_host == b.ssh_host
        && a.ssh_port == b.ssh_port
        && a.ssh_user == b.ssh_user
        && a.auth_method == b.auth_method
        && a.private_key_path == b.private_key_path
        && a.remember_ssh_password == b.remember_ssh_password
        && a.remote_bind_host == b.remote_bind_host
        && a.remote_proxy_port == b.remote_proxy_port
        && a.local_proxy_host == b.local_proxy_host
        && a.local_proxy_port == b.local_proxy_port
        && a.local_proxy_protocol == b.local_proxy_protocol
}

fn read_ids(path: &Path) -> std::io::Result<ResumeIds> {
    match fs::read(path) {
        Ok(bytes) => serde_json::from_slice(&bytes).map_err(Into::into),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(ResumeIds::new()),
        Err(error) => Err(error),
    }
}

fn write_ids(path: &Path, ids: &ResumeIds) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    replace_file_contents(path, &serde_json::to_vec(ids)?)
}

fn update_ids(app: &AppHandle, manager: &TunnelManager, edit: impl FnOnce(&mut ResumeIds)) {
    let update = || -> Result<(), String> {
        let _guard = manager.resume_lock.lock().map_err(|_| "恢复记录锁已损坏")?;
        let path = profiles_path(app)?.with_file_name("resume.json");
        let mut ids = match read_ids(&path) {
            Ok(ids) => ids,
            Err(error)
                if error.kind() == ErrorKind::InvalidData
                    || error.kind() == ErrorKind::UnexpectedEof =>
            {
                push_tunnel_log(
                    app,
                    &manager.logs,
                    "WARN",
                    None,
                    "隧道恢复记录格式无效，已忽略。",
                );
                ResumeIds::new()
            }
            Err(error) => return Err(format!("读取隧道恢复记录失败：{error}")),
        };
        let previous = ids.clone();
        edit(&mut ids);
        if previous != ids {
            write_ids(&path, &ids).map_err(|error| format!("保存隧道恢复记录失败：{error}"))?;
        }
        Ok(())
    };
    if let Err(error) = update() {
        push_tunnel_log(app, &manager.logs, "WARN", None, &error);
    }
}

pub(super) fn set_resume_profile(
    app: &AppHandle,
    manager: &TunnelManager,
    profile_id: &str,
    active: bool,
) {
    update_ids(app, manager, |ids| {
        if active {
            ids.insert(profile_id.to_string());
        } else {
            ids.remove(profile_id);
        }
    });
}

pub(super) fn clear_resume_profiles(app: &AppHandle, manager: &TunnelManager) {
    update_ids(app, manager, ResumeIds::clear);
}

fn retain_unchanged(ids: &mut ResumeIds, previous: &[Profile], current: &[Profile]) {
    ids.retain(|id| {
        let before = previous.iter().find(|p| p.id == *id);
        let after = current.iter().find(|p| p.id == *id);
        before
            .zip(after)
            .is_some_and(|(a, b)| can_resume(a) && can_resume(b) && same_resume_target(a, b))
    });
}

pub(super) fn prune_resume_profiles(
    app: &AppHandle,
    manager: &TunnelManager,
    previous: &[Profile],
    current: &[Profile],
) {
    update_ids(app, manager, |ids| retain_unchanged(ids, previous, current));
}

fn resume_candidates(
    ids: &ResumeIds,
    profiles: Vec<Profile>,
    mut has_password: impl FnMut(&str) -> bool,
) -> Vec<Profile> {
    profiles
        .into_iter()
        .filter(|p| {
            ids.contains(&p.id)
                && can_resume(p)
                && validate_profile(p).is_ok()
                && (!matches!(p.auth_method, AuthMethod::Password) || has_password(&p.id))
        })
        .collect()
}

pub(super) fn restore_tunnels(app: &AppHandle) {
    let manager = app.state::<TunnelManager>();
    let mut profiles = Vec::new();
    update_ids(app, &manager, |ids| {
        if ids.is_empty() {
            return;
        }
        let Ok(saved) = load_profiles_inner(app) else {
            push_tunnel_log(
                app,
                &manager.logs,
                "WARN",
                None,
                "无法读取隧道配置，已跳过恢复。",
            );
            return;
        };
        profiles = resume_candidates(ids, saved, |id| {
            saved_ssh_password_exists(id).unwrap_or_else(|_| {
                push_tunnel_log(
                    app,
                    &manager.logs,
                    "WARN",
                    Some(id),
                    "无法读取已保存的密码，已跳过恢复。",
                );
                false
            })
        });
        ids.retain(|id| profiles.iter().any(|p| p.id == *id));
    });

    // The setup callback registers all launches synchronously before the UI
    // accepts stop commands. Never hold the resume file lock during a start.
    for profile in profiles {
        let id = profile.id.clone();
        if let Err(error) = start_tunnel_inner(app, &manager, profile, None, StartRequest::Restore)
        {
            // A failure to register the worker doesn't invalidate a saved tunnel.
            push_tunnel_log(
                app,
                &manager.logs,
                "WARN",
                Some(&id),
                &format!("恢复隧道失败：{error}"),
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn profile(id: &str) -> Profile {
        Profile {
            id: id.into(),
            reconnect_enabled: true,
            ..default_profile()
        }
    }

    #[test]
    fn restoration_requires_an_active_id_auto_reconnect_and_unattended_auth() {
        let mut disabled = profile("disabled");
        disabled.reconnect_enabled = false;
        let mut invalid = profile("invalid");
        invalid.ssh_host.clear();
        let password = |id, remember| Profile {
            auth_method: AuthMethod::Password,
            remember_ssh_password: remember,
            ..profile(id)
        };
        let saved = vec![
            profile("running"),
            profile("stopped"),
            disabled,
            invalid,
            password("one-time", false),
            password("missing", true),
            password("remembered", true),
        ];
        let ids = saved
            .iter()
            .filter(|p| p.id != "stopped")
            .map(|p| p.id.clone())
            .collect();
        let selected = resume_candidates(&ids, saved, |id| id == "remembered");
        assert_eq!(
            selected.iter().map(|p| p.id.as_str()).collect::<Vec<_>>(),
            ["running", "remembered"]
        );
    }

    #[test]
    fn reusing_an_id_or_changing_a_target_revokes_resume_but_renaming_does_not() {
        let old = [
            profile("renamed"),
            profile("changed"),
            profile("off"),
            profile("deleted"),
        ];
        let mut current = old[..3].to_vec();
        current[0].name = "Updated".into();
        current[1].ssh_user = "different-user".into();
        current[2].reconnect_enabled = false;
        current.push(profile("new"));
        let mut ids = old.iter().map(|p| p.id.clone()).collect::<ResumeIds>();
        ids.insert("new".into());
        retain_unchanged(&mut ids, &old, &current);
        assert_eq!(ids, ResumeIds::from(["renamed".into()]));
    }

    #[test]
    fn resume_file_replaces_only_ids_and_ignores_an_interrupted_temp_write() {
        let root = env::temp_dir().join(format!(
            "sshnet-resume-{}-{}",
            std::process::id(),
            current_time_millis()
        ));
        let path = root.join("resume.json");
        assert!(read_ids(&path).unwrap().is_empty());
        let ids = ResumeIds::from(["profile-a".into()]);
        write_ids(&path, &ids).unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), r#"["profile-a"]"#);
        fs::write(path.with_extension("json.tmp"), "[").unwrap();
        assert_eq!(read_ids(&path).unwrap(), ids);
        write_ids(&path, &ResumeIds::new()).unwrap();
        assert!(read_ids(&path).unwrap().is_empty());
        fs::remove_file(path).unwrap();
        fs::remove_dir(root).unwrap();
    }
}
