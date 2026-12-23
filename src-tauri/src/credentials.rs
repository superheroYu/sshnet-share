use super::*;

pub(super) fn ssh_password_credential_target(profile_id: &str) -> String {
    format!(
        "SSHNet Share/ssh-password/{}",
        sanitize_host_key_alias(profile_id)
    )
}

// The brackets keep an IPv6 address and the port apart. Without them, `::1` on
// port 22 would read like the address `::1:22`.
fn credential_server(profile: &Profile) -> String {
    let host = profile.ssh_host.trim();
    if host.contains(':') {
        format!("[{host}]:{}", profile.ssh_port)
    } else {
        format!("{host}:{}", profile.ssh_port)
    }
}

fn credential_user_name(profile: &Profile) -> String {
    format!("{}@{}", profile.ssh_user.trim(), credential_server(profile))
}

// The credential is found by profile ID, so its user name decides whether the
// password still belongs to this server. 0.1.4 wrote `user@host`: the port is
// unknown there and any port matches. A save that changes the server adds the
// port first, see bind_saved_passwords_before_profile_save().
fn credential_matches_profile(user_name: &str, profile: &Profile) -> bool {
    credential_names_no_port(user_name, profile)
        || named_server(user_name, profile)
            .is_some_and(|server| server.eq_ignore_ascii_case(&credential_server(profile)))
}

fn credential_names_no_port(user_name: &str, profile: &Profile) -> bool {
    named_server(user_name, profile)
        .is_some_and(|server| server.eq_ignore_ascii_case(profile.ssh_host.trim()))
}

fn named_server<'a>(user_name: &'a str, profile: &Profile) -> Option<&'a str> {
    user_name
        .trim()
        .strip_prefix(profile.ssh_user.trim())?
        .strip_prefix('@')
}

#[cfg(windows)]
pub(super) fn utf16_null(value: &str) -> Vec<u16> {
    value.encode_utf16().chain(std::iter::once(0)).collect()
}

#[cfg(windows)]
pub(super) fn password_to_blob(password: &str) -> Vec<u8> {
    password
        .encode_utf16()
        .flat_map(u16::to_le_bytes)
        .collect::<Vec<_>>()
}

#[cfg(windows)]
pub(super) fn password_from_blob(blob: &[u8]) -> Result<String, String> {
    if !blob.len().is_multiple_of(2) {
        return Err("保存的 SSH 密码数据已损坏。".to_string());
    }
    let mut words = blob
        .chunks_exact(2)
        .map(|chunk| u16::from_le_bytes([chunk[0], chunk[1]]))
        .collect::<Vec<_>>();
    let result =
        String::from_utf16(&words).map_err(|_| "保存的 SSH 密码不是有效文本。".to_string());
    words.zeroize();
    result
}

// Returns an empty text for a null pointer or invalid UTF-16. Neither names an
// account, so neither can match a profile.
//
// SAFETY: `text` must be null or point to a NUL-terminated string.
#[cfg(windows)]
unsafe fn wide_text(text: *const u16) -> String {
    if text.is_null() {
        return String::new();
    }
    let mut length = 0;
    while unsafe { *text.add(length) } != 0 {
        length += 1;
    }
    String::from_utf16(unsafe { std::slice::from_raw_parts(text, length) }).unwrap_or_default()
}

#[cfg(windows)]
pub(super) fn save_saved_ssh_password(profile: &Profile, password: &str) -> Result<(), String> {
    let target = utf16_null(&ssh_password_credential_target(&profile.id));
    let username = utf16_null(&credential_user_name(profile));
    let mut blob = password_to_blob(password);
    let blob_size = match blob.len().try_into() {
        Ok(size) => size,
        Err(_) => {
            blob.zeroize();
            return Err("SSH 密码过长，无法保存到 Windows 凭据管理器。".to_string());
        }
    };
    let credential = CREDENTIALW {
        Type: CRED_TYPE_GENERIC,
        TargetName: target.as_ptr() as *mut u16,
        CredentialBlobSize: blob_size,
        CredentialBlob: blob.as_mut_ptr(),
        Persist: CRED_PERSIST_LOCAL_MACHINE,
        UserName: username.as_ptr() as *mut u16,
        ..Default::default()
    };

    let ok = unsafe { CredWriteW(&credential, 0) };
    blob.zeroize();
    if ok == 0 {
        return Err(format!(
            "保存 SSH 密码到 Windows 凭据管理器失败：{}",
            unsafe { GetLastError() }
        ));
    }
    Ok(())
}

#[cfg(not(windows))]
pub(super) fn save_saved_ssh_password(_profile: &Profile, _password: &str) -> Result<(), String> {
    Err("保存 SSH 密码仅支持 Windows 凭据管理器。".to_string())
}

#[cfg(windows)]
struct CredentialHandle(*mut CREDENTIALW);

#[cfg(windows)]
impl Drop for CredentialHandle {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe { CredFree(self.0.cast()) };
        }
    }
}

#[cfg(windows)]
impl CredentialHandle {
    fn user_name(&self) -> String {
        unsafe { wide_text((*self.0).UserName) }
    }

    fn password(&self) -> Result<String, String> {
        unsafe {
            let credential_ref = &*self.0;
            if credential_ref.CredentialBlobSize == 0 {
                return Ok(String::new());
            }
            if credential_ref.CredentialBlob.is_null() {
                return Err("保存的 SSH 密码数据已损坏。".to_string());
            }
            password_from_blob(std::slice::from_raw_parts(
                credential_ref.CredentialBlob,
                credential_ref.CredentialBlobSize as usize,
            ))
        }
    }
}

#[cfg(windows)]
fn read_credential(profile_id: &str) -> Result<Option<CredentialHandle>, String> {
    let target = utf16_null(&ssh_password_credential_target(profile_id));
    let mut credential: *mut CREDENTIALW = std::ptr::null_mut();
    let ok = unsafe { CredReadW(target.as_ptr(), CRED_TYPE_GENERIC, 0, &mut credential) };
    if ok == 0 {
        let error = unsafe { GetLastError() };
        if error == ERROR_NOT_FOUND {
            return Ok(None);
        }
        return Err(format!("读取已保存 SSH 密码失败：{error}"));
    }

    if credential.is_null() {
        return Ok(None);
    }
    Ok(Some(CredentialHandle(credential)))
}

// A credential for another server or user counts as "not saved". Reading never
// deletes it.
#[cfg(windows)]
fn find_saved_ssh_password(profile: &Profile) -> Result<Option<CredentialHandle>, String> {
    Ok(read_credential(&profile.id)?
        .filter(|credential| credential_matches_profile(&credential.user_name(), profile)))
}

#[cfg(windows)]
pub(super) fn read_saved_ssh_password(
    profile: &Profile,
) -> Result<Option<String>, (StartFailureKind, String)> {
    let found = find_saved_ssh_password(profile)
        .map_err(|error| (StartFailureKind::StorageUnreadable, error))?;
    let Some(credential) = found else {
        return Ok(None);
    };
    // Damaged data does not repair itself, so a retry would never succeed.
    credential
        .password()
        .map(Some)
        .map_err(|error| (StartFailureKind::Permanent, error))
}

#[cfg(not(windows))]
pub(super) fn read_saved_ssh_password(
    _profile: &Profile,
) -> Result<Option<String>, (StartFailureKind, String)> {
    Ok(None)
}

#[cfg(windows)]
pub(super) fn saved_ssh_password_exists(profile: &Profile) -> Result<bool, String> {
    Ok(find_saved_ssh_password(profile)?.is_some())
}

#[cfg(not(windows))]
pub(super) fn saved_ssh_password_exists(_profile: &Profile) -> Result<bool, String> {
    Ok(false)
}

#[cfg(windows)]
pub(super) fn delete_saved_ssh_password(profile_id: &str) -> Result<(), String> {
    let target = utf16_null(&ssh_password_credential_target(profile_id));
    let ok = unsafe { CredDeleteW(target.as_ptr(), CRED_TYPE_GENERIC, 0) };
    if ok == 0 {
        let error = unsafe { GetLastError() };
        if error == ERROR_NOT_FOUND {
            return Ok(());
        }
        return Err(format!("删除已保存 SSH 密码失败：{error}"));
    }
    Ok(())
}

#[cfg(not(windows))]
pub(super) fn delete_saved_ssh_password(_profile_id: &str) -> Result<(), String> {
    Ok(())
}

#[tauri::command]
pub(super) fn has_saved_ssh_password(profile: Profile) -> Result<bool, String> {
    saved_ssh_password_exists(&profile)
}

#[tauri::command(async)]
pub(super) fn forget_saved_ssh_password(
    state: State<TunnelManager>,
    profile_id: String,
) -> Result<(), String> {
    forget_password(state.inner(), &profile_id, delete_saved_ssh_password)
}

// A successful start saves its password under the same lock. So the password is
// either already saved and deleted here, or it will not be saved any more.
fn forget_password(
    manager: &TunnelManager,
    profile_id: &str,
    delete: impl FnOnce(&str) -> Result<(), String>,
) -> Result<(), String> {
    let _lifecycle = manager
        .lifecycle
        .lock()
        .map_err(|_| "隧道生命周期锁已损坏".to_string())?;
    discard_start_password(manager, profile_id)?;
    delete(profile_id)
}

fn same_ssh_account(a: &Profile, b: &Profile) -> bool {
    a.ssh_user.trim() == b.ssh_user.trim()
        && a.ssh_host.trim().eq_ignore_ascii_case(b.ssh_host.trim())
        && a.ssh_port == b.ssh_port
}

struct SavedCredential {
    user_name: String,
    // An error if the data is damaged.
    password: Result<Zeroizing<String>, String>,
}

#[cfg(windows)]
fn read_saved_credential(profile_id: &str) -> Result<Option<SavedCredential>, String> {
    Ok(
        read_credential(profile_id)?.map(|credential| SavedCredential {
            user_name: credential.user_name(),
            password: credential.password().map(Zeroizing::new),
        }),
    )
}

#[cfg(not(windows))]
fn read_saved_credential(_profile_id: &str) -> Result<Option<SavedCredential>, String> {
    Ok(None)
}

// The old password is deleted after the save. Until then, or if that fails, its
// credential must not match the new server. An error means that it still could.
pub(super) fn bind_saved_passwords_before_profile_save(
    previous: &[Profile],
    current: &[Profile],
) -> Result<(), String> {
    add_ports_to_credentials(
        previous,
        current,
        read_saved_credential,
        save_saved_ssh_password,
        delete_saved_ssh_password,
    )
}

fn add_ports_to_credentials(
    previous: &[Profile],
    current: &[Profile],
    mut read: impl FnMut(&str) -> Result<Option<SavedCredential>, String>,
    mut write: impl FnMut(&Profile, &str) -> Result<(), String>,
    mut delete: impl FnMut(&str) -> Result<(), String>,
) -> Result<(), String> {
    let remembers =
        |p: &Profile| matches!(p.auth_method, AuthMethod::Password) && p.remember_ssh_password;
    for new in current.iter().filter(|p| remembers(p)) {
        let Some(old) = previous.iter().find(|old| old.id == new.id) else {
            continue;
        };
        if remembers(old) && same_ssh_account(old, new) {
            continue;
        }
        let Some(saved) = read(&new.id)? else {
            continue;
        };
        match saved.password {
            // The old profile keeps its password if the save fails after this.
            Ok(password)
                if remembers(old)
                    && !password.is_empty()
                    && credential_names_no_port(&saved.user_name, old) =>
            {
                write(old, &password)?;
            }
            // Left behind by a deletion that failed, or damaged. The old profile
            // cannot use it, but the new one could.
            _ if credential_names_no_port(&saved.user_name, new) => delete(&new.id)?,
            _ => {}
        }
    }
    Ok(())
}

fn password_ids_to_forget(previous: &[Profile], current: &[Profile]) -> HashSet<String> {
    let current_saved_ids = current
        .iter()
        .filter(|profile| {
            matches!(profile.auth_method, AuthMethod::Password) && profile.remember_ssh_password
        })
        .map(|profile| profile.id.as_str())
        .collect::<HashSet<_>>();

    let mut ids_to_forget = previous
        .iter()
        .filter(|profile| !current_saved_ids.contains(profile.id.as_str()))
        .map(|profile| profile.id.clone())
        .collect::<HashSet<_>>();

    for profile in current {
        if !matches!(profile.auth_method, AuthMethod::Password) || !profile.remember_ssh_password {
            ids_to_forget.insert(profile.id.clone());
        }
        // The credential names the old server and port by now, so it no longer
        // matches. Do not leave it behind.
        if previous
            .iter()
            .any(|old| old.id == profile.id && !same_ssh_account(old, profile))
        {
            ids_to_forget.insert(profile.id.clone());
        }
    }
    ids_to_forget
}

pub(super) fn cleanup_saved_passwords_after_profile_save(
    previous: &[Profile],
    current: &[Profile],
) -> Result<(), String> {
    forget_each(
        password_ids_to_forget(previous, current),
        delete_saved_ssh_password,
    )
}

// One failure must not leave the other passwords behind.
fn forget_each(
    profile_ids: HashSet<String>,
    mut delete: impl FnMut(&str) -> Result<(), String>,
) -> Result<(), String> {
    let mut result = Ok(());
    for profile_id in profile_ids {
        result = result.and(delete(&profile_id));
    }
    result
}

// These tests never call the functions that reach the Credential Manager.
#[cfg(test)]
mod tests {
    use super::*;

    fn account(user: &str, host: &str, port: u16) -> Profile {
        Profile {
            ssh_user: user.into(),
            ssh_host: host.into(),
            ssh_port: port,
            auth_method: AuthMethod::Password,
            remember_ssh_password: true,
            ..default_profile()
        }
    }

    #[test]
    fn a_saved_password_belongs_to_one_user_host_and_port() {
        let profile = account("me", "Host.example", 2222);
        assert_eq!(credential_user_name(&profile), "me@Host.example:2222");
        for stored in [
            "me@Host.example:2222",
            "me@HOST.EXAMPLE:2222",
            // Written by 0.1.4.
            "me@Host.example",
            "me@host.example",
            " me@host.example ",
        ] {
            assert!(credential_matches_profile(stored, &profile), "{stored:?}");
        }
        for stored in [
            "",
            " ",
            "me",
            "@",
            "me@",
            "@host.example:2222",
            "host.example:2222",
            "me@host.example:22",
            "me@host.example:22222",
            "me@host.example:",
            "me@host.example.evil",
            "me@host.example.evil:2222",
            "me@evil.host.example:2222",
            "me@host",
            "Me@host.example:2222",
            "you@host.example:2222",
            "me2@host.example:2222",
            "someone.me@host.example:2222",
            "me@you@host.example:2222",
        ] {
            assert!(!credential_matches_profile(stored, &profile), "{stored:?}");
        }
        let domain_user = account("me@corp", "host.example", 22);
        assert!(credential_matches_profile(
            &credential_user_name(&domain_user),
            &domain_user
        ));
        assert!(!credential_matches_profile(
            "me@host.example:22",
            &domain_user
        ));
    }

    #[test]
    fn spaces_around_the_profile_fields_do_not_hide_a_saved_password() {
        let padded = account(" me ", " host.example ", 22);
        assert_eq!(credential_user_name(&padded), "me@host.example:22");
        for stored in ["me@host.example:22", "me@host.example"] {
            assert!(credential_matches_profile(stored, &padded), "{stored:?}");
        }
    }

    #[test]
    fn an_ipv6_address_is_not_confused_with_a_port() {
        let profile = account("me", "::1", 22);
        let stored = credential_user_name(&profile);
        assert_eq!(stored, "me@[::1]:22");
        assert!(credential_matches_profile(&stored, &profile));
        assert!(credential_matches_profile("me@::1", &profile));
        for (host, port) in [("::1", 23), ("::1:22", 22), ("::2", 22), ("::", 1)] {
            let other = account("me", host, port);
            assert!(!credential_matches_profile(&stored, &other), "{host}");
        }
        assert!(!credential_matches_profile("me@::1:22", &profile));
        assert!(!credential_matches_profile("me@::", &profile));
    }

    type Stored = Result<Option<(&'static str, Result<&'static str, &'static str>)>, &'static str>;

    // Runs the step before a save and returns the writes and deletions.
    fn bind_stored(
        previous: &[Profile],
        current: &[Profile],
        stored: Stored,
        blocked: bool,
    ) -> (Result<(), String>, Vec<String>) {
        let changes = std::cell::RefCell::new(Vec::new());
        let change = |text: String| {
            changes.borrow_mut().push(text);
            if blocked {
                return Err("denied".to_string());
            }
            Ok(())
        };
        let result = add_ports_to_credentials(
            previous,
            current,
            |_| {
                let credential = stored.map_err(String::from)?;
                Ok(credential.map(|(user_name, password)| SavedCredential {
                    user_name: user_name.into(),
                    password: password
                        .map(|password| Zeroizing::new(password.to_string()))
                        .map_err(String::from),
                }))
            },
            |profile, password| change(format!("{} = {password}", credential_user_name(profile))),
            |id| change(format!("delete {id}")),
        );
        (result, changes.into_inner())
    }

    #[test]
    fn a_password_of_0_1_4_gets_its_old_port_before_the_server_changes() {
        let old = account("me", "host.example", 22);
        let new = account("me", "host.example", 2222);
        assert!(credential_matches_profile("me@host.example", &new));
        let bind = |stored, blocked| {
            bind_stored(
                std::slice::from_ref(&old),
                std::slice::from_ref(&new),
                stored,
                blocked,
            )
        };
        let (result, changes) = bind(Ok(Some(("me@Host.example", Ok("secret")))), false);
        assert_eq!(result, Ok(()));
        assert_eq!(changes, ["me@host.example:22 = secret"]);
        // The old profile keeps its password if the save fails after this.
        assert!(credential_matches_profile("me@host.example:22", &old));
        assert!(!credential_matches_profile("me@host.example:22", &new));

        // Nothing to do. The deletion after the save removes what is left.
        for stored in [
            None,
            Some(("me@host.example:22", Ok("secret"))),
            Some(("me@host.example:2222", Ok("secret"))),
            Some(("me@other.example", Ok("secret"))),
            Some(("you@host.example", Ok("secret"))),
            Some(("", Err("damaged"))),
        ] {
            assert_eq!(bind(Ok(stored), true), (Ok(()), Vec::new()), "{stored:?}");
        }

        // The save must not go on if the password could reach the new port.
        assert_eq!(bind(Err("1312"), false), (Err("1312".into()), Vec::new()));
        let (result, changes) = bind(Ok(Some(("me@host.example", Ok("secret")))), true);
        assert_eq!((result, changes.len()), (Err("denied".into()), 1));

        // Damaged data is of no use to any server.
        for password in [Err("damaged"), Ok("")] {
            for (blocked, expected) in [(false, Ok(())), (true, Err("denied".to_string()))] {
                let (result, changes) = bind(Ok(Some(("me@host.example", password))), blocked);
                assert_eq!(result, expected);
                assert_eq!(changes, [format!("delete {}", old.id)]);
            }
        }
    }

    #[test]
    fn only_a_changed_server_needs_the_saved_password_before_a_save() {
        let old = account("me", "host.example", 22);
        let with = |change: fn(&mut Profile)| {
            let mut profile = old.clone();
            change(&mut profile);
            profile
        };
        let checked = |previous: &Profile, current: &[Profile]| {
            let previous = std::slice::from_ref(previous);
            bind_stored(previous, current, Err("asked"), false)
                .0
                .is_err()
        };
        assert!(checked(&old, &[with(|p| p.ssh_port = 2222)]));
        assert!(checked(
            &old,
            &[with(|p| p.ssh_host = "other.example".into())]
        ));
        assert!(checked(&old, &[with(|p| p.ssh_user = "you".into())]));

        assert!(!checked(&old, &[]));
        assert!(!checked(&old, &[with(|p| p.name = "Renamed".into())]));
        assert!(!checked(
            &old,
            &[with(|p| p.ssh_host = "HOST.example".into())]
        ));
        assert!(!checked(&old, &[with(|p| p.remember_ssh_password = false)]));
        let other_id = with(|p| {
            p.id = "new".into();
            p.ssh_port = 2222;
        });
        assert!(!checked(&old, &[old.clone(), other_id]));
        // The password should be gone, but its deletion may have failed.
        for unsaved in [
            with(|p| p.remember_ssh_password = false),
            with(|p| p.auth_method = AuthMethod::Key),
        ] {
            assert!(checked(&unsaved, std::slice::from_ref(&old)));
            let mut moved = unsaved.clone();
            moved.ssh_port = 2222;
            assert!(!checked(&unsaved, &[moved]));
        }
    }

    #[test]
    fn a_leftover_password_without_a_port_is_deleted_before_a_profile_could_use_it() {
        // The host was changed in 0.1.4, which does not delete the password.
        let elsewhere = account("me", "other.example", 22);
        let returned = account("me", "host.example", 2222);
        // "Save SSH password" was switched off, but the password could not be deleted.
        let mut forgotten = account("me", "host.example", 22);
        forgotten.remember_ssh_password = false;
        let remembered = account("me", "host.example", 22);
        for (old, new) in [(elsewhere, returned), (forgotten, remembered)] {
            let bind = |user_name, blocked| {
                let stored = Ok(Some((user_name, Ok("secret"))));
                bind_stored(
                    std::slice::from_ref(&old),
                    std::slice::from_ref(&new),
                    stored,
                    blocked,
                )
            };
            let deleted = vec![format!("delete {}", new.id)];
            assert_eq!(bind("me@host.example", false), (Ok(()), deleted.clone()));
            let refused = Err("denied".to_string());
            assert_eq!(bind("me@host.example", true), (refused, deleted));
            // These cannot reach the new server or were saved for it.
            for user_name in ["you@host.example", "me@third.example", "me@host.example:22"] {
                assert_eq!(bind(user_name, true), (Ok(()), Vec::new()), "{user_name}");
            }
        }
    }

    #[test]
    fn clearing_the_password_excludes_a_start_that_would_save_it_again() {
        let manager = TunnelManager::default();
        let profile = account("me", "host.example", 22);
        register_start(&manager, &profile, 0).unwrap();
        let mut deleted = Vec::new();
        forget_password(&manager, &profile.id, |id| {
            // finish_start() has to wait until the credential is gone.
            assert!(manager.lifecycle.try_lock().is_err());
            deleted.push(id.to_string());
            Ok(())
        })
        .unwrap();
        assert_eq!(deleted, std::slice::from_ref(&profile.id));
        // The connection attempt itself goes on.
        assert!(pending_status(&manager, &profile.id).unwrap().is_some());
        assert!(manager.lifecycle.try_lock().is_ok());

        let result = forget_password(&manager, "idle", |_| Err("denied".to_string()));
        assert_eq!(result, Err("denied".to_string()));
    }

    #[cfg(windows)]
    #[test]
    fn a_wide_text_ends_at_its_terminator() {
        assert_eq!(unsafe { wide_text(std::ptr::null()) }, "");
        assert_eq!(unsafe { wide_text([0_u16].as_ptr()) }, "");
        let mut words = utf16_null("me@host.example:22");
        words.extend("evil".encode_utf16());
        assert_eq!(unsafe { wide_text(words.as_ptr()) }, "me@host.example:22");
        let invalid = [u16::from(b'm'), 0xd800, 0];
        assert_eq!(unsafe { wide_text(invalid.as_ptr()) }, "");
    }

    #[test]
    fn one_failed_deletion_does_not_keep_the_other_passwords() {
        let ids = ["a", "b", "c"].map(String::from);
        let mut deleted = HashSet::new();
        let result = forget_each(ids.clone().into(), |id| {
            deleted.insert(id.to_string());
            Err("denied".to_string())
        });
        assert_eq!(result, Err("denied".to_string()));
        assert_eq!(deleted, ids.into());
    }

    #[test]
    fn a_changed_server_or_user_forgets_the_password() {
        let named = |id: &str, profile: Profile| Profile {
            id: id.into(),
            ..profile
        };
        let previous = [
            named("same", account("me", "host.example", 22)),
            named("case", account("me", "host.example", 22)),
            named("host", account("me", "host.example", 22)),
            named("port", account("me", "host.example", 22)),
            named("user", account("me", "host.example", 22)),
            named("disabled", account("me", "host.example", 22)),
            named("deleted", account("me", "host.example", 22)),
        ];
        let mut current = [
            named("same", account("me", "host.example", 22)),
            named("case", account("me", " HOST.example", 22)),
            named("host", account("me", "host.example.evil", 22)),
            named("port", account("me", "host.example", 2222)),
            named("user", account("Me", "host.example", 22)),
            named("disabled", account("me", "host.example", 22)),
            named("new", account("me", "host.example", 22)),
        ];
        current[0].name = "renamed".into();
        current[0].local_proxy_port += 1;
        current[5].remember_ssh_password = false;
        assert_eq!(
            password_ids_to_forget(&previous, &current),
            ["host", "port", "user", "disabled", "deleted"]
                .map(String::from)
                .into()
        );
    }
}
