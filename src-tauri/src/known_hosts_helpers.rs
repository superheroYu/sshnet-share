use super::*;

pub(super) fn known_host_marker(profile: &Profile) -> String {
    host_key_alias(profile)
}

// OpenSSH reads UserKnownHostsFile as a list and expands % tokens in it, so quote
// anything beyond plain path characters and double every %. Quoted text has no
// escapes in 8.1, but newer versions drop a backslash before another backslash or
// an apostrophe. Only those become '/', which keeps the usual path in ssh messages
// (and so log redaction) unchanged. "${NAME}" cannot be escaped here.
pub(super) fn user_known_hosts_option(path: &Path) -> String {
    let value = path
        .display()
        .to_string()
        .replace('%', "%%")
        .replace(r"\\", "//")
        .replace(r"\'", "/'");
    if value
        .chars()
        .all(|ch| ch.is_alphanumeric() || r"\/:._-".contains(ch))
    {
        format!("UserKnownHostsFile={value}")
    } else {
        format!("UserKnownHostsFile=\"{value}\"")
    }
}

pub(super) fn normalize_host_key_line(profile: &Profile, line: &str) -> Option<String> {
    let trimmed = line.trim();
    if trimmed.is_empty() || trimmed.starts_with('#') {
        return None;
    }

    let mut parts = trimmed.split_whitespace();
    let host = parts.next()?;
    if !ssh_keyscan_host_matches_profile(host, profile) {
        return None;
    }
    let algorithm = parts.next()?;
    let key = parts.next()?;
    if !algorithm.starts_with("ssh-") && !algorithm.starts_with("ecdsa-") {
        return None;
    }

    Some(format!(
        "{} {} {}",
        known_host_marker(profile),
        algorithm,
        key
    ))
}

pub(super) fn ssh_keyscan_host_matches_profile(hosts: &str, profile: &Profile) -> bool {
    hosts
        .split(',')
        .any(|host| ssh_keyscan_single_host_matches_profile(host, profile))
}

pub(super) fn ssh_keyscan_single_host_matches_profile(host: &str, profile: &Profile) -> bool {
    host.eq_ignore_ascii_case(&ssh_keyscan_profile_host_token(profile))
}

pub(super) fn ssh_keyscan_profile_host_token(profile: &Profile) -> String {
    let expected_host = profile.ssh_host.trim();
    if profile.ssh_port == 22 {
        expected_host.to_string()
    } else {
        format!("[{expected_host}]:{}", profile.ssh_port)
    }
}

pub(super) fn ssh_fallback_known_host_line_to_scan_line(
    profile: &Profile,
    line: &str,
) -> Option<String> {
    let trimmed = line.trim();
    if trimmed.is_empty() || trimmed.starts_with('#') {
        return None;
    }

    let mut parts = trimmed.split_whitespace();
    let host = parts.next()?;
    if host != known_host_marker(profile) {
        return None;
    }
    let algorithm = parts.next()?;
    let key = parts.next()?;
    if !algorithm.starts_with("ssh-") && !algorithm.starts_with("ecdsa-") {
        return None;
    }

    Some(format!(
        "{} {} {}",
        ssh_keyscan_profile_host_token(profile),
        algorithm,
        key
    ))
}

pub(super) fn known_host_line_matches_marker(line: &str, marker: &str) -> bool {
    line.split_whitespace()
        .next()
        .map(|hosts| hosts.split(',').any(|host| host == marker))
        .unwrap_or(false)
}

pub(super) fn existing_known_host_keys(
    app: &AppHandle,
    marker: &str,
) -> Result<Vec<KnownHostKeyInfo>, String> {
    let path = known_hosts_path(app)?;
    if !path.exists() {
        return Ok(Vec::new());
    }

    read_known_host_keys(&path, marker)
}

// Only the lines with our marker matter, and those are ASCII. Text in another
// encoding must not look like a file that cannot be read right now.
pub(super) fn read_known_host_keys(
    path: &Path,
    marker: &str,
) -> Result<Vec<KnownHostKeyInfo>, String> {
    let raw = fs::read(path)
        .map_err(|error| format!("读取 known_hosts 失败 {}：{error}", path.display()))?;
    Ok(known_host_keys_for_marker(
        &String::from_utf8_lossy(&raw),
        marker,
    ))
}

// Keeps every other line byte for byte, whatever its encoding is.
pub(super) fn replace_known_host_keys(raw: &[u8], marker: &str, keys: &[String]) -> Vec<u8> {
    let mut replaced = Vec::new();
    let retained = raw
        .split_inclusive(|byte| *byte == b'\n')
        .map(|line| line.strip_suffix(b"\n").unwrap_or(line))
        .map(|line| line.strip_suffix(b"\r").unwrap_or(line))
        .filter(|line| !known_host_line_matches_marker(&String::from_utf8_lossy(line), marker));
    for line in retained.chain(keys.iter().map(|key| key.as_bytes())) {
        replaced.extend_from_slice(line);
        replaced.push(b'\n');
    }
    replaced
}

pub(super) fn known_host_keys_for_marker(raw: &str, marker: &str) -> Vec<KnownHostKeyInfo> {
    raw.lines()
        .filter(|line| known_host_line_matches_marker(line, marker))
        .filter_map(parse_known_host_key)
        .collect()
}

pub(super) fn known_host_key_set_id(keys: &[KnownHostKeyInfo]) -> String {
    if keys.is_empty() {
        return "empty".to_string();
    }

    let mut key_ids = keys
        .iter()
        .map(|key| key.key_id.as_str())
        .collect::<Vec<_>>();
    key_ids.sort_unstable();
    key_ids.dedup();

    let digest = Sha256::digest(key_ids.join("\n").as_bytes());
    format!("SHA256:{}", general_purpose::STANDARD_NO_PAD.encode(digest))
}

pub(super) fn known_host_trust_action(
    existing_keys: &[KnownHostKeyInfo],
    existing_key_set_id: &str,
    scanned_key_set_id: &str,
) -> &'static str {
    if existing_keys.is_empty() {
        "new"
    } else if existing_key_set_id == scanned_key_set_id {
        "unchanged"
    } else {
        "replace"
    }
}

pub(super) fn parse_known_host_key(line: &str) -> Option<KnownHostKeyInfo> {
    let mut parts = line.split_whitespace();
    let host = parts.next()?.to_string();
    let algorithm = parts.next()?.to_string();
    let key = parts.next()?;
    let decoded = general_purpose::STANDARD
        .decode(key)
        .or_else(|_| general_purpose::STANDARD_NO_PAD.decode(key))
        .ok()?;
    let digest = Sha256::digest(decoded);
    let fingerprint = format!("SHA256:{}", general_purpose::STANDARD_NO_PAD.encode(digest));
    let key_id = format!("{algorithm}:{fingerprint}");

    Some(KnownHostKeyInfo {
        host,
        algorithm,
        fingerprint,
        key_id,
    })
}

pub(super) fn write_file_replace(path: &Path, raw: impl AsRef<[u8]>) -> Result<(), String> {
    replace_file_contents(path, raw.as_ref())
        .map_err(|error| format!("保存文件失败 {}：{error}", path.display()))
}

// The last successful write must remain visible throughout a profile update.
// Moving the old file away first can leave no profiles to restore after a crash.
pub(super) fn replace_file_contents(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    let file_name = path
        .file_name()
        .and_then(|value| value.to_str())
        .unwrap_or("sshnet-store");
    let tmp_path = path.with_file_name(format!("{file_name}.tmp"));
    let mut replacement = fs::File::create(&tmp_path)?;
    replacement.write_all(bytes)?;
    replacement.sync_all()?;
    drop(replacement);
    fs::rename(tmp_path, path)
}
