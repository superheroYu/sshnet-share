use super::*;
use std::collections::{BTreeMap, BTreeSet};

type ResumeIds = BTreeSet<String>;
type Targets = BTreeMap<String, String>;

#[derive(Clone, Default)]
struct ResumeState {
    ids: ResumeIds,
    // Only pre-upgrade records may lack the entire companion file. Once it
    // exists, even a single missing entry must fail closed.
    targets: Option<Targets>,
}

pub(super) fn can_resume(profile: &Profile) -> bool {
    profile.reconnect_enabled
        && match profile.auth_method {
            AuthMethod::Key | AuthMethod::Agent => true,
            AuthMethod::Password => profile.remember_ssh_password,
            AuthMethod::Pageant => false,
        }
}

// Use the same target identity for live retries and subsequent app launches.
// The digest detects edits to profiles.json without duplicating target details.
fn target_digest(p: &Profile) -> String {
    let mut bytes = serde_json::to_vec(&(
        &p.id,
        p.tunnel_mode,
        &p.ssh_host,
        p.ssh_port,
        &p.ssh_user,
        &p.auth_method,
        &p.private_key_path,
        p.remember_ssh_password,
        &p.remote_bind_host,
        p.remote_proxy_port,
        &p.local_proxy_host,
        p.local_proxy_port,
        &p.local_proxy_protocol,
    ))
    .expect("resume target contains only JSON primitives");
    // Preserve existing safe resume records. Granting or revoking an
    // exception for an unverified endpoint invalidates the previous record.
    if p.allow_unverified_proxy {
        bytes.extend_from_slice(b"\0allowUnverifiedProxy");
    }
    format!("{:x}", Sha256::digest(bytes))
}

pub(super) fn same_resume_target(a: &Profile, b: &Profile) -> bool {
    target_digest(a) == target_digest(b)
}

// Rust also maps an unreachable network path to NotFound. Only "file not found"
// and "path not found" mean that there is no record.
fn is_missing(error: &std::io::Error) -> bool {
    matches!(error.raw_os_error(), Some(2 | 3))
}

fn is_damaged(error: &std::io::Error) -> bool {
    matches!(
        error.kind(),
        ErrorKind::InvalidData | ErrorKind::UnexpectedEof
    )
}

fn targets_path(path: &Path) -> PathBuf {
    path.with_file_name("resume-targets.json")
}

fn read_record<T: serde::de::DeserializeOwned>(path: &Path) -> std::io::Result<Option<T>> {
    match fs::read(path) {
        Ok(bytes) => serde_json::from_slice(&bytes).map(Some).map_err(Into::into),
        Err(error) if is_missing(&error) => Ok(None),
        Err(error) => Err(error),
    }
}

// In 0.1.5-dev.2 an active, explicitly approved endpoint has a target digest
// covering both its exact identity and the exception bit. ID-only legacy
// records cannot prove which endpoint the user previously approved.
fn bind_legacy_permission(p: &mut Profile, targets: Option<&Targets>) {
    if p.allow_unverified_proxy
        && p.unverified_proxy_scope.is_none()
        && targets
            .and_then(|t| t.get(&p.id))
            .is_some_and(|digest| *digest == target_digest(p))
    {
        p.unverified_proxy_scope = Some(ProxyScope::from(&*p));
    }
}

pub(super) fn repair_proxy_permissions(profiles: &mut [Profile], path: &Path) {
    let targets = if profiles
        .iter()
        .any(|p| p.allow_unverified_proxy && p.unverified_proxy_scope.is_none())
    {
        read_record::<Targets>(&targets_path(path)).ok().flatten()
    } else {
        None
    };
    for p in profiles {
        bind_legacy_permission(p, targets.as_ref());
        if !p.allow_unverified_proxy || check_proxy_scope(p).is_err() {
            p.allow_unverified_proxy = false;
            p.unverified_proxy_scope = None;
        }
    }
}

impl ResumeState {
    fn load(path: &Path) -> std::io::Result<Self> {
        Ok(Self {
            ids: read_record(path)?.unwrap_or_default(),
            targets: read_record(&targets_path(path))?,
        })
    }

    fn matches(&self, profile: &Profile) -> bool {
        check_proxy_scope(profile).is_ok()
            && self.targets.as_ref().is_none_or(|targets| {
                targets
                    .get(&profile.id)
                    .is_some_and(|digest| *digest == target_digest(profile))
            })
    }

    fn apply(&mut self, edit: &ResumeEdit) {
        match edit {
            ResumeEdit::Activate(id, target) => {
                self.ids.insert(id.clone());
                self.targets
                    .get_or_insert_default()
                    .insert(id.clone(), target.clone());
            }
            ResumeEdit::Revoke(id, target) => {
                if self
                    .targets
                    .as_ref()
                    .is_none_or(|targets| targets.get(id) == Some(target))
                {
                    self.ids.remove(id);
                }
            }
            ResumeEdit::Stop(id) => {
                self.ids.remove(id);
            }
            ResumeEdit::Clear => self.ids.clear(),
            ResumeEdit::Bind(targets) => {
                if self.targets.is_none() && !self.ids.is_empty() {
                    self.targets = Some(targets.clone());
                }
            }
        }
    }

    // Without a previous state, both files are written in any case.
    fn persist(&mut self, path: &Path, previous: Option<&Self>) -> std::io::Result<()> {
        if previous.is_none() {
            self.targets.get_or_insert_default();
        }
        if let Some(targets) = &mut self.targets {
            targets.retain(|id, _| self.ids.contains(id));
            self.ids.retain(|id| targets.contains_key(id));
        }
        if previous.is_some_and(|p| self.ids == p.ids && self.targets == p.targets) {
            return Ok(());
        }
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let write_ids = |ids: &ResumeIds| -> std::io::Result<()> {
            replace_file_contents(path, &serde_json::to_vec(ids)?)
        };
        // Commit revocations first. They need no target file, and 0.1.4 reads
        // only the IDs. New IDs come last. A crash in between leaves a target
        // which has not yet been enabled.
        let kept: ResumeIds = previous
            .map(|p| p.ids.intersection(&self.ids).cloned().collect())
            .unwrap_or_default();
        let revoked = if previous.is_none_or(|p| p.ids != kept) {
            write_ids(&kept)
        } else {
            Ok(())
        };
        // Write the targets even if that failed. An ID without a target is
        // revoked as well.
        if let Some(targets) = &self.targets {
            if previous.is_none_or(|p| p.targets.as_ref() != Some(targets)) {
                replace_file_contents(&targets_path(path), &serde_json::to_vec(targets)?)?;
            }
        }
        if revoked.is_err() || self.ids != kept {
            write_ids(&self.ids)?;
        }
        Ok(())
    }
}

// Also returns whether the files were damaged. Never treat an invalid target
// file as an unbound legacy record. A later explicit activation can rebuild
// both files.
fn load_records(path: &Path) -> Result<(ResumeState, bool), String> {
    match ResumeState::load(path) {
        Ok(state) => Ok((state, false)),
        Err(error) if is_damaged(&error) => Ok((ResumeState::default(), true)),
        Err(error) => Err(format!("读取隧道恢复记录失败：{error}")),
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum ResumeEdit {
    Activate(String, String),
    // Leaves a record alone that a newer start has bound to another target.
    Revoke(String, String),
    // An explicit stop applies to the whole ID.
    Stop(String),
    Clear,
    // Gives ID-only legacy records the target that is currently saved.
    Bind(Targets),
}

impl ResumeEdit {
    // Pass profiles with repaired proxy permissions. A digest with an exception
    // that nobody has confirmed would later count as its confirmation.
    fn bind(profiles: &[Profile]) -> Self {
        Self::Bind(
            profiles
                .iter()
                // Reconnecting may have been switched off since the last start.
                .filter(|p| can_resume(p))
                .map(|p| (p.id.clone(), target_digest(p)))
                .collect(),
        )
    }
}

// Edits are replayed in order until they are saved. Otherwise a stop that
// could not be written would be undone by the next launch.
#[derive(Default)]
pub(super) struct ResumeJournal {
    edits: Vec<ResumeEdit>,
    failing: bool,
    user_warned: bool,
}

impl ResumeJournal {
    fn push(&mut self, edit: ResumeEdit) {
        // Dropping obsolete edits also bounds the list during a long failure.
        match &edit {
            ResumeEdit::Clear => self.edits.clear(),
            ResumeEdit::Activate(id, _) | ResumeEdit::Stop(id) => self.edits.retain(|old| {
                !matches!(old, ResumeEdit::Activate(other, _)
                    | ResumeEdit::Revoke(other, _)
                    | ResumeEdit::Stop(other) if other == id)
            }),
            ResumeEdit::Revoke(..) if self.edits.contains(&edit) => return,
            // Only the first binding can still find an unbound record.
            ResumeEdit::Bind(_) if self.edits.iter().any(|e| matches!(e, ResumeEdit::Bind(_))) => {
                return
            }
            _ => {}
        }
        self.edits.push(edit);
    }

    fn save(&self, path: &Path) -> Result<bool, String> {
        let (previous, damaged) = load_records(path)?;
        let mut state = previous.clone();
        for edit in &self.edits {
            state.apply(edit);
        }
        // Replace damaged files even if no record is left. 0.1.4 does not read
        // the targets and would otherwise still find a stopped ID.
        state
            .persist(path, (!damaged).then_some(&previous))
            .map_err(|error| format!("保存隧道恢复记录失败：{error}"))?;
        Ok(damaged)
    }

    // Returns the lines to log. A failure is logged once until a save succeeds.
    fn flush(&mut self, path: Result<PathBuf, String>) -> Vec<(&'static str, String)> {
        if self.edits.is_empty() {
            return Vec::new();
        }
        let result = path.and_then(|path| self.save(&path));
        let was_failing = std::mem::replace(&mut self.failing, result.is_err());
        match result {
            Ok(damaged) => {
                self.edits.clear();
                self.user_warned = false;
                let mut lines = Vec::new();
                if damaged {
                    lines.push(("WARN", RECORDS_DAMAGED.to_string()));
                }
                if was_failing {
                    lines.push(("INFO", "隧道恢复记录现已保存。".to_string()));
                }
                lines
            }
            Err(error) if !was_failing => vec![("WARN", error)],
            Err(_) => Vec::new(),
        }
    }

    // Call before profiles.json is replaced. The profiles are written before the
    // records are pruned. A crash in between is harmless for a bound record, but
    // an ID-only record would let the next launch share a target it never
    // connected. Refuse the save if such a record can be neither bound nor revoked.
    fn protect_save(
        &mut self,
        path: &Path,
        previous: &[Profile],
        current: &[Profile],
    ) -> (Result<(), String>, Vec<(&'static str, String)>) {
        if targets_path(path).exists() {
            return (Ok(()), Vec::new());
        }
        self.push(ResumeEdit::bind(previous));
        let lines = self.flush(Ok(path.to_path_buf()));
        let ids = retargeted_ids(previous, current);
        if unbound_record_covers(path, &ids) {
            // Revoking needs only resume.json. Use a copy of the journal. A
            // refused save must not revoke the records later.
            let mut fallback = Self {
                edits: self.edits.clone(),
                ..Self::default()
            };
            for id in &ids {
                fallback.push(ResumeEdit::Stop(id.clone()));
            }
            // This may fail after resume.json was written. Only the files count.
            let _ = fallback.save(path);
            if unbound_record_covers(path, &ids) {
                return (Err(RECORDS_BLOCKED.to_string()), lines);
            }
        }
        (Ok(()), lines)
    }

    fn needs_user_warning(&mut self) -> bool {
        !self.edits.is_empty() && !std::mem::replace(&mut self.user_warned, true)
    }
}

const RECORDS_DAMAGED: &str = "隧道恢复记录格式无效，已忽略。";
const RECORDS_BLOCKED: &str =
    "隧道恢复记录 resume.json 暂时无法更新，配置未保存。请稍后重试，或先关闭该配置的自动重连。";

// Whether the next launch could find one of these IDs without a target. A file
// that cannot be read may contain any ID. Every version ignores a damaged one.
fn unbound_record_covers(path: &Path, ids: &ResumeIds) -> bool {
    if ids.is_empty() || targets_path(path).exists() {
        return false;
    }
    match read_record::<ResumeIds>(path) {
        Ok(saved) => saved.is_some_and(|saved| !saved.is_disjoint(ids)),
        Err(error) => !is_damaged(&error),
    }
}

// Gives ID-only records the saved targets. Once a target file exists, there is
// nothing to bind and no need to read the profiles.
fn legacy_binding(
    path: Result<PathBuf, String>,
    saved: impl FnOnce() -> Result<Vec<Profile>, String>,
) -> Option<ResumeEdit> {
    if targets_path(&path.ok()?).exists() {
        return None;
    }
    saved().ok().map(|saved| ResumeEdit::bind(&saved))
}

// A start writes the first target file. Every other record without a target is
// invalid from then on, so bind them all before.
fn with_legacy_binding(
    edit: ResumeEdit,
    path: Result<PathBuf, String>,
    saved: impl FnOnce() -> Result<Vec<Profile>, String>,
) -> Vec<ResumeEdit> {
    let binding = if matches!(edit, ResumeEdit::Activate(..)) {
        legacy_binding(path, saved)
    } else {
        None
    };
    binding.into_iter().chain([edit]).collect()
}

fn resume_path(app: &AppHandle) -> Result<PathBuf, String> {
    Ok(profiles_path(app)?.with_file_name("resume.json"))
}

// Runs `change` under both locks, then logs the lines it returns.
fn with_journal<T>(
    app: &AppHandle,
    manager: &TunnelManager,
    change: impl FnOnce(&mut ResumeJournal) -> (T, Vec<(&'static str, String)>),
) -> T {
    let (result, lines) = {
        // A panic in another thread must not disable every later stop.
        let _guard = manager
            .resume_lock
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let mut journal = manager
            .resume_journal
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        change(&mut journal)
    };
    for (level, line) in lines {
        push_tunnel_log(app, &manager.logs, level, None, &line);
    }
    result
}

fn update_resume(
    app: &AppHandle,
    manager: &TunnelManager,
    edits: impl IntoIterator<Item = ResumeEdit>,
) {
    with_journal(app, manager, |journal| {
        for edit in edits {
            journal.push(edit);
        }
        ((), journal.flush(resume_path(app)))
    });
}

// Does nothing unless an earlier change could not be saved.
pub(super) fn retry_unsaved_resume(app: &AppHandle, manager: &TunnelManager) {
    update_resume(app, manager, []);
}

pub(super) fn warn_unsaved_stop(app: &AppHandle, manager: &TunnelManager, id: Option<&str>) {
    let warn = manager
        .resume_journal
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .needs_user_warning();
    if warn {
        push_app_event(
            app,
            manager,
            "WARN",
            "tunnel",
            "恢复记录未保存",
            "隧道已停止，但自动恢复记录暂时无法更新。应用会继续重试；如果在成功前退出，下次启动时可能重新共享。",
            id,
        );
    }
}

pub(super) fn set_resume_profile(
    app: &AppHandle,
    manager: &TunnelManager,
    profile: &Profile,
    active: bool,
) {
    let edit = resume_intent(manager, profile, active);
    let edits = with_legacy_binding(edit, resume_path(app), || load_profiles_inner(app));
    update_resume(app, manager, edits);
}

fn resume_intent(manager: &TunnelManager, profile: &Profile, active: bool) -> ResumeEdit {
    let (id, target) = (profile.id.clone(), target_digest(profile));
    if active && !proxy_reconfirmation_required(manager, &id) {
        ResumeEdit::Activate(id, target)
    } else {
        ResumeEdit::Revoke(id, target)
    }
}

pub(super) fn proxy_reconfirmation_required(manager: &TunnelManager, id: &str) -> bool {
    manager
        .proxy_reconfirm
        .lock()
        .map_or(true, |blocked| blocked.contains(id))
}

// Called under lifecycle. A cancelled launch may still be probing on a
// blocking worker. It must never revoke a newer manual authorization.
fn change_recovery_gate(manager: &TunnelManager, id: &str, generation: u64, block: bool) -> bool {
    if reconnect_generation(manager, id).ok() != Some(generation) {
        return false;
    }
    let Ok(mut blocked) = manager.proxy_reconfirm.lock() else {
        return false;
    };
    if block {
        blocked.insert(id.to_string())
    } else {
        blocked.remove(id)
    }
}

pub(super) fn gate_proxy_recovery(app: &AppHandle, p: &Profile, generation: u64, block: bool) {
    let manager = app.state::<TunnelManager>();
    let Ok(_lifecycle) = manager.lifecycle.lock() else {
        return;
    };
    if !change_recovery_gate(&manager, &p.id, generation, block) {
        return;
    }
    if block {
        // Revoke on disk before the challenge can block for several seconds.
        // Keep the SSH process and all previously accepted sockets alive.
        set_resume_profile(app, &manager, p, false);
        // SSH may have ended just before this check began.
        if let Ok(Some(status)) = hold_scheduled_retry(&manager, &p.id) {
            emit_status_changed(app, &p.id, &status);
        }
    } else {
        let live = manager.children.lock().ok().and_then(|children| {
            children
                .get(&p.id)
                .map(|child| child.profile.clone())
                .filter(|live| same_resume_target(live, p))
        });
        if let Some(live) = live {
            if retry_profile(current_reconnect_profile(app, &live), &live).is_some() {
                set_resume_profile(app, &manager, &live, true);
            }
        }
        if let Err(error) = continue_held_recovery(app, &manager, &p.id, generation) {
            push_tunnel_log(app, &manager.logs, "ERROR", Some(&p.id), &error);
        }
    }
}

pub(super) fn stop_resume_profile(app: &AppHandle, manager: &TunnelManager, id: &str) {
    update_resume(app, manager, [ResumeEdit::Stop(id.to_string())]);
}

pub(super) fn clear_resume_profiles(app: &AppHandle, manager: &TunnelManager) {
    update_resume(app, manager, [ResumeEdit::Clear]);
}

pub(super) fn protect_legacy_records(
    app: &AppHandle,
    manager: &TunnelManager,
    previous: &[Profile],
    current: &[Profile],
) -> Result<(), String> {
    let path = resume_path(app)?;
    with_journal(app, manager, |journal| {
        journal.protect_save(&path, previous, current)
    })
}

fn prune_edits(previous: &[Profile], current: &[Profile]) -> Vec<ResumeEdit> {
    previous
        .iter()
        .chain(current)
        .filter(|profile| {
            let before = previous.iter().find(|p| p.id == profile.id);
            let after = current.iter().find(|p| p.id == profile.id);
            !before
                .zip(after)
                .is_some_and(|(a, b)| can_resume(a) && can_resume(b) && same_resume_target(a, b))
        })
        .map(|profile| ResumeEdit::Stop(profile.id.clone()))
        .collect()
}

// The records which would restore something else, or something the user has not
// started since, if the save did not revoke them. A deleted profile or one without
// automatic reconnect is never restored, so its record cannot do any harm.
fn retargeted_ids(previous: &[Profile], current: &[Profile]) -> ResumeIds {
    let edits = prune_edits(previous, current);
    current
        .iter()
        .filter(|p| can_resume(p) && edits.contains(&ResumeEdit::Stop(p.id.clone())))
        .map(|p| p.id.clone())
        .collect()
}

pub(super) fn prune_resume_profiles(
    app: &AppHandle,
    manager: &TunnelManager,
    previous: &[Profile],
    current: &[Profile],
) {
    update_resume(app, manager, prune_edits(previous, current));
}

fn resume_candidates(
    state: &ResumeState,
    profiles: Vec<Profile>,
    mut has_password: impl FnMut(&Profile) -> Result<bool, String>,
) -> Vec<Profile> {
    profiles
        .into_iter()
        .filter(|p| {
            state.ids.contains(&p.id)
                && state.matches(p)
                && can_resume(p)
                && validate_profile(p).is_ok()
                // A read error is no proof that the password is gone. The start
                // reads it again and retries if it is still unreadable.
                && (!matches!(p.auth_method, AuthMethod::Password)
                    || has_password(p).unwrap_or(true))
        })
        .collect()
}

pub(super) fn restore_tunnels(app: &AppHandle) {
    let manager = app.state::<TunnelManager>();
    let warn = |id: Option<&str>, message: &str| {
        push_tunnel_log(app, &manager.logs, "WARN", id, message);
    };
    let state = match resume_path(app).and_then(|path| load_records(&path)) {
        Ok((state, damaged)) => {
            if damaged {
                warn(None, RECORDS_DAMAGED);
            }
            state
        }
        Err(error) => {
            warn(None, &error);
            // The retry binds the records as soon as they can be read again.
            let binding = legacy_binding(resume_path(app), || load_profiles_inner(app));
            return update_resume(app, &manager, binding);
        }
    };
    if state.ids.is_empty() {
        return;
    }
    // Validate before sanitizing for the editor. An invalid exception cancels
    // this recovery even when the new target is a working proxy.
    let Ok(mut saved) = load_persisted_profiles(app) else {
        return warn(None, "无法读取隧道配置，已跳过恢复。");
    };
    for profile in &mut saved {
        bind_legacy_permission(profile, state.targets.as_ref());
        if state.ids.contains(&profile.id) && !state.matches(profile) {
            warn(
                Some(&profile.id),
                "连接目标发生变化，已取消自动恢复，请核对配置后手动连接。",
            );
        }
    }
    let profiles = resume_candidates(&state, saved, saved_ssh_password_exists);
    let mut edits = state.ids;
    edits.retain(|id| !profiles.iter().any(|p| p.id == *id));
    // Bind validated legacy IDs once before starting any background work.
    update_resume(
        app,
        &manager,
        edits
            .into_iter()
            .map(ResumeEdit::Stop)
            .chain([ResumeEdit::bind(&profiles)]),
    );

    // The setup callback registers all launches synchronously before the UI
    // accepts stop commands. Never hold the resume file lock during a start.
    for profile in profiles {
        let id = profile.id.clone();
        if let Err(error) = start_tunnel_inner(app, &manager, profile, None, StartRequest::Restore)
        {
            // A failure to register the worker doesn't invalidate a saved tunnel.
            warn(Some(&id), &format!("恢复隧道失败：{error}"));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    impl ResumeState {
        fn set(&mut self, profile: &Profile, active: bool) {
            self.apply(&resume_intent(&TunnelManager::default(), profile, active));
        }
    }

    // Records that a test can make unreadable and available again.
    struct TempRecords(PathBuf);

    impl TempRecords {
        fn new(name: &str, active: &[&Profile]) -> Self {
            let root = env::temp_dir().join(format!(
                "sshnet-resume-{name}-{}-{}",
                std::process::id(),
                current_time_millis()
            ));
            fs::create_dir_all(&root).unwrap();
            let records = Self(root);
            let mut state = ResumeState::default();
            for profile in active {
                state.set(profile, true);
            }
            state
                .persist(&records.path(), Some(&ResumeState::default()))
                .unwrap();
            records
        }

        // As 0.1.4 leaves them: IDs without targets.
        fn legacy(name: &str, active: &[&Profile]) -> Self {
            let records = Self::new(name, &[]);
            let ids = active.iter().map(|p| p.id.as_str()).collect::<Vec<_>>();
            fs::write(records.path(), serde_json::to_vec(&ids).unwrap()).unwrap();
            records
        }

        fn path(&self) -> PathBuf {
            self.0.join("resume.json")
        }

        // What the next launch shares.
        fn restored(&self, saved: &[Profile]) -> Vec<String> {
            let (state, _) = load_records(&self.path()).unwrap();
            resume_candidates(&state, saved.to_vec(), |_| Ok(true))
                .into_iter()
                .map(|p| p.id)
                .collect()
        }

        // Another program holds the file. A held temporary file keeps the real
        // one readable but prevents its replacement.
        #[cfg(windows)]
        fn hold(&self, name: &str) -> fs::File {
            use std::os::windows::fs::OpenOptionsExt;
            // A virus scanner may still have the new file open.
            let deadline = Instant::now() + Duration::from_secs(5);
            loop {
                let file = fs::OpenOptions::new()
                    .write(true)
                    .create(true)
                    .truncate(false)
                    .share_mode(0)
                    .open(self.0.join(name));
                if file.is_ok() || Instant::now() >= deadline {
                    return file.unwrap();
                }
                thread::sleep(Duration::from_millis(20));
            }
        }

        fn load(&self) -> ResumeState {
            ResumeState::load(&self.path()).unwrap()
        }

        fn flush(&self, journal: &mut ResumeJournal) -> Vec<&'static str> {
            let lines = journal.flush(Ok(self.path()));
            lines.into_iter().map(|(level, _)| level).collect()
        }

        // A directory in place of the file fails like a locked file.
        fn block_reads(&self) {
            fs::rename(self.path(), self.0.join("held")).unwrap();
            fs::create_dir(self.path()).unwrap();
        }

        fn unblock_reads(&self) {
            fs::remove_dir(self.path()).unwrap();
            fs::rename(self.0.join("held"), self.path()).unwrap();
        }
    }

    impl Drop for TempRecords {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn active(p: &Profile) -> ResumeEdit {
        resume_intent(&TunnelManager::default(), p, true)
    }

    fn revoked(p: &Profile) -> ResumeEdit {
        resume_intent(&TunnelManager::default(), p, false)
    }

    fn profile(id: &str) -> Profile {
        Profile {
            id: id.into(),
            reconnect_enabled: true,
            ..default_profile()
        }
    }

    #[test]
    fn rejected_proxy_cannot_rearm_recovery_from_a_stale_save_or_worker() {
        let manager = TunnelManager::default();
        let mut target = profile("blocked");
        target.allow_unverified_proxy = true;
        target.unverified_proxy_scope = Some(ProxyScope::from(&target));
        let other = profile("unrelated");
        let mut state = ResumeState::default();
        state.apply(&resume_intent(&manager, &target, true));
        state.apply(&resume_intent(&manager, &other, true));
        let generation = reconnect_generation(&manager, &target.id).unwrap();
        assert!(change_recovery_gate(&manager, &target.id, generation, true));
        state.apply(&resume_intent(&manager, &target, false));
        // Re-enabling reconnect in the editor is not a manual launch.
        state.apply(&resume_intent(&manager, &target, true));
        assert_eq!(state.ids, ResumeIds::from([other.id.clone()]));
        assert!(resume_candidates(&state, vec![target.clone()], |_| Ok(false)).is_empty());
        let next = bump_reconnect_generation(&manager, &target.id).unwrap();
        assert!(!change_recovery_gate(
            &manager, &target.id, generation, false
        ));
        assert!(proxy_reconfirmation_required(&manager, &target.id));
        assert!(change_recovery_gate(&manager, &target.id, next, false));
        assert!(!change_recovery_gate(
            &manager, &target.id, generation, true
        ));
        state.apply(&resume_intent(&manager, &target, true));
        assert!(state.ids.contains(&target.id));
        assert!(state.ids.contains(&other.id));
    }

    #[test]
    fn an_id_alone_cannot_migrate_an_unverified_proxy_exception() {
        let mut p = profile("upgrading");
        p.allow_unverified_proxy = true;
        let legacy = ResumeState {
            ids: ResumeIds::from([p.id.clone()]),
            targets: None,
        };
        bind_legacy_permission(&mut p, None);
        assert!(p.unverified_proxy_scope.is_none());
        assert!(resume_candidates(&legacy, vec![p.clone()], |_| Ok(true)).is_empty());
        let targets = Targets::from([(p.id.clone(), target_digest(&p))]);
        let mut changed = p.clone();
        changed.local_proxy_port += 1;
        bind_legacy_permission(&mut changed, Some(&targets));
        assert!(changed.unverified_proxy_scope.is_none());
        bind_legacy_permission(&mut p, Some(&targets));
        assert_eq!(p.unverified_proxy_scope, Some(ProxyScope::from(&p)));
        assert!(legacy.matches(&p));
        assert_eq!(resume_candidates(&legacy, vec![p], |_| Ok(true)).len(), 1);
    }

    #[test]
    fn saved_consent_cannot_follow_a_copy_or_an_edited_endpoint() {
        let mut p = profile("trusted");
        p.allow_unverified_proxy = true;
        p.unverified_proxy_scope = Some(ProxyScope::from(&p));
        let mut saved = ResumeState::default();
        saved.set(&p, true);
        let mut edited = p.clone();
        edited.name = "Still trusted".to_string();
        assert!(saved.matches(&edited));
        for change in [
            |p: &mut Profile| p.id = "copy".to_string(),
            |p: &mut Profile| p.ssh_host = "other.example".to_string(),
            |p: &mut Profile| p.ssh_port += 1,
            |p: &mut Profile| p.ssh_user = "other".to_string(),
            |p: &mut Profile| p.remote_bind_host = "127.0.0.2".to_string(),
            |p: &mut Profile| p.remote_proxy_port += 1,
            |p: &mut Profile| p.local_proxy_host = "127.0.0.2".to_string(),
            |p: &mut Profile| p.local_proxy_port += 1,
            |p: &mut Profile| p.local_proxy_protocol = ProxyProtocol::Socks5,
        ] {
            let mut changed = p.clone();
            change(&mut changed);
            assert!(check_proxy_scope(&changed).is_err());
            assert!(!saved.matches(&changed));
            repair_proxy_permissions(
                std::slice::from_mut(&mut changed),
                Path::new("profiles.json"),
            );
            assert!(!changed.allow_unverified_proxy);
            assert_eq!(changed.unverified_proxy_scope, None);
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
        let selected = resume_candidates(&ResumeState { ids, targets: None }, saved, |p| {
            Ok(p.id == "remembered")
        });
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
        let mut state = ResumeState {
            ids: old.iter().map(|p| p.id.clone()).collect(),
            targets: None,
        };
        state.ids.insert("new".into());
        for edit in prune_edits(&old, &current) {
            state.apply(&edit);
        }
        assert_eq!(state.ids, ResumeIds::from(["renamed".into()]));
    }

    #[test]
    fn bound_records_reject_offline_edits_and_late_cancellation() {
        let original = profile("same-id");
        let mut records = ResumeState::default();
        records.set(&original, true);
        let mut renamed = original.clone();
        renamed.name = "Renamed".to_string();
        renamed.last_connected_at = Some(300);
        assert!(records.matches(&renamed));
        let mut edited = original.clone();
        edited.ssh_host = "other.example".into();
        edited.auth_method = AuthMethod::Password;
        edited.remember_ssh_password = true;
        assert!(
            resume_candidates(&records, vec![edited.clone()], |_| panic!(
                "unexpected credential lookup"
            ))
            .is_empty()
        );
        records.set(&edited, true);
        records.set(&original, false);
        assert!(records.ids.contains(&edited.id));
        assert!(records.matches(&edited));
        records.set(&edited, false);
        assert!(records.ids.is_empty());
    }

    #[test]
    fn resume_files_keep_the_legacy_array_and_reject_partially_revoked_records() {
        let root = env::temp_dir().join(format!(
            "sshnet-resume-{}-{}",
            std::process::id(),
            current_time_millis()
        ));
        let path = root.join("resume.json");
        let empty = ResumeState::load(&path).unwrap();
        assert!(empty.ids.is_empty());
        let ids = ResumeIds::from(["profile-a".into()]);
        let mut records = ResumeState {
            ids: ids.clone(),
            targets: None,
        };
        records.persist(&path, Some(&empty)).unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), r#"["profile-a"]"#);
        fs::write(path.with_extension("json.tmp"), "[").unwrap();
        let legacy = ResumeState::load(&path).unwrap();
        assert_eq!(legacy.ids, ids);
        let p = profile("profile-a");
        assert!(legacy.matches(&p));
        records.set(&p, true);
        records.persist(&path, Some(&legacy)).unwrap();
        let bound = ResumeState::load(&path).unwrap();
        assert!(bound.matches(&p));
        let sidecar = path.with_file_name("resume-targets.json");
        assert!(!fs::read_to_string(&sidecar).unwrap().contains(&p.ssh_host));
        records.set(&p, false);
        records.persist(&path, Some(&bound)).unwrap();
        assert!(ResumeState::load(&path).unwrap().ids.is_empty());
        // Simulate interruption between sidecar replacement and ID replacement.
        fs::write(&path, r#"["profile-a"]"#).unwrap();
        let interrupted = ResumeState::load(&path).unwrap();
        assert!(resume_candidates(&interrupted, vec![p], |_| Ok(true)).is_empty());
        fs::write(&sidecar, "{").unwrap();
        assert!(ResumeState::load(&path).is_err());
        fs::remove_file(sidecar).unwrap();
        fs::remove_file(path).unwrap();
        fs::remove_dir(root).unwrap();
    }

    #[test]
    fn a_stop_replaces_damaged_records_instead_of_leaving_the_old_id() {
        let stopped = profile("stopped");
        let records = TempRecords::new("damaged", &[&stopped]);
        let sidecar = records.path().with_file_name("resume-targets.json");
        fs::write(&sidecar, "{").unwrap();
        let mut journal = ResumeJournal::default();
        journal.push(ResumeEdit::Stop(stopped.id.clone()));
        assert_eq!(records.flush(&mut journal), ["WARN"]);
        assert_eq!(fs::read_to_string(records.path()).unwrap(), "[]");
        assert_eq!(fs::read_to_string(sidecar).unwrap(), "{}");
    }

    #[cfg(windows)]
    #[test]
    fn an_unreachable_record_is_not_a_missing_one() {
        let records = TempRecords::new("unreachable", &[]);
        let missing = records.path();
        let _ = fs::remove_file(&missing);
        assert!(read_record::<ResumeIds>(&missing).unwrap().is_none());
        assert!(read_record::<ResumeIds>(&missing.join("child"))
            .unwrap()
            .is_none());
        for network_error in [53, 67] {
            let error = std::io::Error::from_raw_os_error(network_error);
            assert_eq!(error.kind(), ErrorKind::NotFound);
            assert!(!is_missing(&error));
        }
    }

    #[test]
    fn a_stop_that_could_not_be_saved_is_retried_until_it_reaches_the_disk() {
        let (stopped, other) = (profile("stopped"), profile("other"));
        let records = TempRecords::new("stop", &[&stopped, &other]);
        let mut journal = ResumeJournal::default();
        records.block_reads();
        journal.push(ResumeEdit::Stop(stopped.id.clone()));
        assert!(!ResumeJournal::default().needs_user_warning());
        // One log line and one warning, however long the failure lasts.
        assert_eq!(records.flush(&mut journal), ["WARN"]);
        assert!(journal.needs_user_warning());
        for _ in 0..3 {
            assert!(records.flush(&mut journal).is_empty());
            assert!(!journal.needs_user_warning());
        }
        records.unblock_reads();
        assert!(records.load().ids.contains(&stopped.id));
        assert_eq!(records.flush(&mut journal), ["INFO"]);
        let saved = records.load();
        assert_eq!(saved.ids, ResumeIds::from([other.id.clone()]));
        let restored = resume_candidates(&saved, vec![stopped, other], |_| Ok(true));
        assert_eq!(restored.len(), 1);
        assert!(!journal.needs_user_warning());
        assert!(records.flush(&mut journal).is_empty());

        // A failed write is kept too, and a new failure is reported again.
        let blocked = [
            records.0.join("resume-targets.json.tmp"),
            records.0.join("resume.json.tmp"),
        ];
        for path in &blocked {
            fs::create_dir(path).unwrap();
        }
        journal.push(ResumeEdit::Clear);
        assert_eq!(records.flush(&mut journal), ["WARN"]);
        assert!(journal.needs_user_warning());
        assert!(!records.load().ids.is_empty());
        for path in &blocked {
            fs::remove_dir(path).unwrap();
        }
        assert_eq!(records.flush(&mut journal), ["INFO"]);
        assert!(records.load().ids.is_empty());
    }

    #[test]
    fn a_later_start_wins_over_a_stop_that_was_not_saved() {
        let (a, b, c) = (profile("a"), profile("b"), profile("c"));
        let records = TempRecords::new("restart", &[&a, &b, &c]);
        let mut journal = ResumeJournal::default();
        records.block_reads();
        for edit in [
            ResumeEdit::Stop(a.id.clone()),
            ResumeEdit::Clear,
            active(&a),
            active(&b),
            ResumeEdit::Stop(b.id.clone()),
        ] {
            journal.push(edit);
            records.flush(&mut journal);
        }
        records.unblock_reads();
        records.flush(&mut journal);
        assert_eq!(records.load().ids, ResumeIds::from([a.id.clone()]));
        assert!(records.load().matches(&a));
    }

    #[test]
    fn an_unsaved_revocation_is_bound_to_its_target_and_does_not_accumulate() {
        let old = profile("same-id");
        let mut new = old.clone();
        new.ssh_host = "other.example".into();
        let records = TempRecords::new("revoke", &[&new]);
        let mut journal = ResumeJournal::default();
        records.block_reads();
        for _ in 0..50 {
            journal.push(active(&old));
            journal.push(revoked(&old));
            journal.push(revoked(&old));
            records.flush(&mut journal);
        }
        assert_eq!(journal.edits, [active(&old), revoked(&old)]);
        journal = ResumeJournal::default();
        journal.push(revoked(&old));
        records.flush(&mut journal);
        records.unblock_reads();
        records.flush(&mut journal);
        assert!(records.load().matches(&new));
        assert_eq!(records.load().ids.len(), 1);
        journal.push(revoked(&new));
        records.flush(&mut journal);
        assert!(records.load().ids.is_empty());
    }

    #[test]
    fn an_unreadable_password_keeps_the_restart_record_but_a_missing_one_does_not() {
        let p = Profile {
            auth_method: AuthMethod::Password,
            remember_ssh_password: true,
            ..profile("password")
        };
        let mut state = ResumeState::default();
        state.set(&p, true);
        let restored = |result: Result<bool, String>| {
            resume_candidates(&state, vec![p.clone()], |_| result.clone()).len()
        };
        assert_eq!(restored(Err("读取已保存 SSH 密码失败：1312".into())), 1);
        assert_eq!(restored(Ok(true)), 1);
        assert_eq!(restored(Ok(false)), 0);
    }

    // Exiting after profiles.json was replaced and before the records were pruned.
    #[test]
    fn an_interrupted_save_cannot_share_the_new_target_of_a_legacy_record() {
        let old = profile("legacy");
        let mut edited = old.clone();
        edited.ssh_host = "other.example".into();
        let records = TempRecords::new("legacy", &[]);
        fs::write(records.path(), r#"["legacy"]"#).unwrap();
        let resumed =
            |p: &Profile| resume_candidates(&records.load(), vec![p.clone()], |_| Ok(true)).len();
        assert_eq!(resumed(&edited), 1);
        let mut journal = ResumeJournal::default();
        journal.push(ResumeEdit::bind(std::slice::from_ref(&old)));
        records.flush(&mut journal);
        assert_eq!((resumed(&old), resumed(&edited)), (1, 0));
        // Binding never replaces a target or activates a stopped ID.
        journal.push(ResumeEdit::bind(&[edited.clone(), profile("stopped")]));
        records.flush(&mut journal);
        assert_eq!((resumed(&old), resumed(&edited)), (1, 0));
        assert_eq!(records.load().ids.len(), 1);
    }

    // A file that cannot be replaced leaves the same state as a crash just before.
    #[cfg(windows)]
    #[test]
    fn a_stop_survives_a_failure_at_every_write() {
        let (a, b, c) = (profile("a"), profile("b"), profile("c"));
        let saved = [a.clone(), b.clone(), c.clone()];
        // The files that are held and the IDs that remain, which 0.1.4 would use.
        let cases: [(&[&str], &[&str]); 3] = [
            (&["resume-targets.json.tmp"], &["b"]),
            // Here the missing target revokes the ID.
            (&["resume.json.tmp"], &["a", "b"]),
            (&["resume.json.tmp", "resume-targets.json.tmp"], &["a", "b"]),
        ];
        for (held, ids) in cases {
            let records = TempRecords::new("order", &[&a, &b]);
            let mut files = Vec::new();
            for name in held {
                files.push(records.hold(name));
            }
            let mut journal = ResumeJournal::default();
            journal.push(ResumeEdit::Stop(a.id.clone()));
            journal.push(active(&c));
            assert_eq!(records.flush(&mut journal), ["WARN"], "{held:?}");
            let on_disk = records.load().ids.into_iter().collect::<Vec<_>>();
            assert_eq!(on_disk, ids, "{held:?}");
            let restored = records.restored(&saved);
            if held.len() == 1 {
                assert_eq!(restored, ["b"], "{held:?}");
            } else {
                // Nothing can be written. The journal tries again.
                assert_eq!(restored, ["a", "b"]);
            }
            drop(files);
            assert_eq!(records.flush(&mut journal), ["INFO"], "{held:?}");
            assert_eq!(records.restored(&saved), ["b", "c"], "{held:?}");
        }
    }

    #[cfg(windows)]
    #[test]
    fn only_a_changed_record_file_is_replaced() {
        let a = profile("a");
        let mut journal = ResumeJournal::default();
        let legacy = TempRecords::legacy("ids", &[&a]);
        let _targets = legacy.hold("resume-targets.json.tmp");
        journal.push(ResumeEdit::Stop(a.id.clone()));
        assert!(legacy.flush(&mut journal).is_empty());
        assert_eq!(fs::read_to_string(legacy.path()).unwrap(), "[]");

        let mut edited = a.clone();
        edited.ssh_port += 1;
        let bound = TempRecords::new("targets", &[&a]);
        let _ids = bound.hold("resume.json.tmp");
        journal.push(active(&edited));
        assert!(bound.flush(&mut journal).is_empty());
        assert_eq!(bound.restored(&[edited]), ["a"]);
    }

    #[cfg(windows)]
    #[test]
    fn a_save_revokes_an_id_only_record_that_cannot_be_bound() {
        let (a, b) = (profile("a"), profile("b"));
        let previous = [a.clone(), b.clone()];
        let mut edited = a.clone();
        edited.ssh_host = "other.example".into();
        let current = [edited, b.clone()];
        let records = TempRecords::legacy("bind", &[&a, &b]);
        let mut journal = ResumeJournal::default();
        let targets = records.hold("resume-targets.json.tmp");

        // Renaming and reordering keep the record.
        let mut renamed = a.clone();
        renamed.name = "Renamed".into();
        let (result, _) = journal.protect_save(&records.path(), &previous, &[b, renamed]);
        assert_eq!(result, Ok(()));
        assert_eq!(records.restored(&previous), ["a", "b"]);

        // The app may end as soon as the new target has been saved.
        let (result, _) = journal.protect_save(&records.path(), &previous, &current);
        assert_eq!(result, Ok(()));
        assert_eq!(records.restored(&current), ["b"]);
        assert!(!targets_path(&records.path()).exists());

        // The binding is still tried again.
        drop(targets);
        assert_eq!(records.flush(&mut journal), ["INFO"]);
        assert_eq!(records.load().targets.unwrap().len(), 1);
        assert_eq!(records.restored(&current), ["b"]);
    }

    #[cfg(windows)]
    #[test]
    fn a_save_is_refused_only_if_an_id_only_record_could_share_a_changed_target() {
        let (a, b) = (profile("a"), profile("b"));
        let mut off = profile("off");
        off.reconnect_enabled = false;
        let previous = [a.clone(), b.clone(), off];
        let edit = |index: usize, change: fn(&mut Profile)| {
            let mut profiles = previous.to_vec();
            change(&mut profiles[index]);
            profiles
        };
        let reversed = previous.iter().rev().cloned().collect::<Vec<_>>();
        let added = [previous.as_slice(), &[profile("new")]].concat();
        let retargeted = edit(0, |p| p.ssh_port += 1);
        // Whether the save goes on if the IDs can be read, and if they cannot.
        let cases = [
            ("rename", edit(0, |p| p.name = "Renamed".into()), true, true),
            ("reorder", reversed, true, true),
            ("delete", previous[1..].to_vec(), true, true),
            ("off", edit(0, |p| p.reconnect_enabled = false), true, true),
            ("not restored", edit(2, |p| p.ssh_port += 1), true, true),
            ("target", retargeted.clone(), false, false),
            // These have no record, which only a readable file can show.
            ("on", edit(2, |p| p.reconnect_enabled = true), true, false),
            ("new", added, true, false),
        ];
        for (ids, readable) in [("resume.json.tmp", true), ("resume.json", false)] {
            let records = TempRecords::legacy("refuse", &[&a, &b]);
            let files = ["resume-targets.json.tmp", ids].map(|name| records.hold(name));
            let mut journal = ResumeJournal::default();
            for (name, current, if_readable, if_unreadable) in &cases {
                let allowed = if readable { if_readable } else { if_unreadable };
                let expected = if *allowed {
                    Ok(())
                } else {
                    Err(RECORDS_BLOCKED.to_string())
                };
                let (result, _) = journal.protect_save(&records.path(), &previous, current);
                assert_eq!(result, expected, "{name}, {ids}");
            }
            // A refused save must not revoke the record afterwards.
            drop(files);
            assert_eq!(records.flush(&mut journal), ["INFO"]);
            assert_eq!(records.restored(&previous), ["a", "b"]);
            assert_eq!(records.restored(&retargeted), ["b"]);

            // Bound records never hold up a save, even if nothing can be read.
            let _files = ["resume-targets.json", "resume.json"].map(|name| records.hold(name));
            let (result, _) = journal.protect_save(&records.path(), &previous, &retargeted);
            assert_eq!(result, Ok(()));
        }

        // Without IDs or with a damaged list there is nothing to share.
        for ids in [None, Some("[]"), Some("[")] {
            let records = TempRecords::new("no-ids", &[]);
            if let Some(ids) = ids {
                fs::write(records.path(), ids).unwrap();
            }
            let _files =
                ["resume-targets.json.tmp", "resume.json.tmp"].map(|name| records.hold(name));
            let mut journal = ResumeJournal::default();
            let (result, _) = journal.protect_save(&records.path(), &previous, &retargeted);
            assert_eq!(result, Ok(()), "{ids:?}");
            assert!(records.restored(&retargeted).is_empty());
        }
    }

    #[cfg(windows)]
    #[test]
    fn a_start_keeps_id_only_records_that_could_not_be_read_at_launch() {
        let (a, b) = (profile("a"), profile("b"));
        let saved = [a.clone(), b.clone()];
        let mut edited = saved.clone();
        edited[1].ssh_host = "other.example".into();
        for bound_at_launch in [true, false] {
            let records = TempRecords::legacy("launch", &[&a, &b]);
            let mut journal = ResumeJournal::default();
            let ids = records.hold("resume.json");
            assert!(load_records(&records.path()).is_err());
            if bound_at_launch {
                let binding = legacy_binding(Ok(records.path()), || Ok(saved.to_vec()));
                journal.push(binding.unwrap());
                assert_eq!(records.flush(&mut journal), ["WARN"]);
            }
            let start = with_legacy_binding(active(&a), Ok(records.path()), || Ok(saved.to_vec()));
            for edit in start {
                journal.push(edit);
            }
            drop(ids);
            records.flush(&mut journal);
            assert_eq!(records.restored(&saved), ["a", "b"]);
            // The other record is bound to the target that was saved.
            assert_eq!(records.restored(&edited), ["a"]);

            // From now on, a start does not read the profiles for this.
            let unread = || panic!("unexpected read of the profiles");
            let start = with_legacy_binding(active(&a), Ok(records.path()), unread);
            assert_eq!(start, [active(&a)]);
        }
        let stop = ResumeEdit::Stop(a.id.clone());
        let unread = || panic!("unexpected read of the profiles");
        let path = Ok(PathBuf::from("resume.json"));
        assert_eq!(with_legacy_binding(stop.clone(), path, unread), [stop]);
    }

    #[test]
    fn binding_adds_no_permission_and_no_automatic_reconnect() {
        let mut unconfirmed = profile("unconfirmed");
        unconfirmed.allow_unverified_proxy = true;
        let mut off = profile("off");
        off.reconnect_enabled = false;
        let mut previous = [unconfirmed.clone(), off.clone()];
        let records = TempRecords::legacy("permission", &[&unconfirmed, &off]);
        repair_proxy_permissions(&mut previous, &records.path());
        let mut journal = ResumeJournal::default();
        let (result, _) = journal.protect_save(&records.path(), &previous, &previous);
        assert_eq!(result, Ok(()));
        // The save failed or has not been reached. The old profile is still there.
        repair_proxy_permissions(std::slice::from_mut(&mut unconfirmed), &records.path());
        assert!(!unconfirmed.allow_unverified_proxy);
        off.reconnect_enabled = true;
        assert!(records.restored(&[off]).is_empty());
    }

    #[test]
    fn a_verified_replacement_continues_only_the_recovery_it_interrupted() {
        let manager = TunnelManager::default();
        let p = profile("held");
        let id = p.id.as_str();
        let first = ReconnectAttempt::FIRST_DISCONNECT;
        let gate = |generation, block| change_recovery_gate(&manager, id, generation, block);
        let drop_ssh = |generation| {
            admit_retry(&manager, Some(p.clone()), first, "ssh.exe", generation).unwrap()
        };
        let resume = |generation| {
            take_held_recovery(&manager, id, generation)
                .unwrap()
                .is_some()
        };
        let old = reconnect_generation(&manager, id).unwrap();

        // Without a check, the retry is scheduled as usual.
        assert!(drop_ssh(old).is_some());
        assert!(!resume(old));
        // SSH drops during the check. The accepted proxy continues it once.
        assert!(gate(old, true));
        assert!(drop_ssh(old).is_none());
        assert!(gate(old, false));
        assert!(resume(old));
        assert!(!resume(old));
        // A deleted, changed or disabled profile leaves nothing to continue.
        assert!(gate(old, true));
        assert!(admit_retry(&manager, None, first, "ssh.exe", old)
            .unwrap()
            .is_none());
        assert!(gate(old, false));
        assert!(!resume(old));

        // A stop or a newer start wins over a check that is still running.
        assert!(gate(old, true));
        assert!(drop_ssh(old).is_none());
        cancel_reconnect_for_profile(&manager, id).unwrap();
        let new = reconnect_generation(&manager, id).unwrap();
        assert!(!gate(old, false));
        assert!(!resume(old));
        assert!(!resume(new));
        assert!(proxy_reconfirmation_required(&manager, id));
    }

    #[test]
    fn a_check_that_begins_after_ssh_ended_holds_the_scheduled_retry() {
        let manager = TunnelManager::default();
        let p = profile("scheduled");
        assert!(hold_scheduled_retry(&manager, &p.id).unwrap().is_none());
        let generation = reconnect_generation(&manager, &p.id).unwrap();
        manager.reconnects.lock().unwrap().insert(
            p.id.clone(),
            ReconnectTask {
                profile: p.clone(),
                attempt: ReconnectAttempt::FIRST_DISCONNECT,
                generation,
                next_attempt_at: Instant::now(),
            },
        );
        let status = hold_scheduled_retry(&manager, &p.id).unwrap().unwrap();
        assert_eq!(
            (status.status, status.detail.as_str()),
            ("failed", PROXY_RECONFIRM)
        );
        assert!(reconnect_status(&manager, &p.id).unwrap().is_none());
        assert!(manager.failures.lock().unwrap().contains_key(&p.id));
        assert!(take_held_recovery(&manager, &p.id, generation)
            .unwrap()
            .is_some());
    }
}
