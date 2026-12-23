use super::*;

const CONFIGURED_TIMEOUT: Duration = Duration::from_secs(3);
const CHALLENGE_TIMEOUT: Duration = Duration::from_secs(5);
const DISCOVERY_TIMEOUT: Duration = Duration::from_millis(700);
const RETRY_PROXY: &str = "代理暂时不可用，已阻止共享，重试时将重新验证。";
// The retry countdown recognizes this reason. See ReconnectAttempt::with_reason.
pub(super) const PROXY_MISSED_LOOPBACK: &str = "代理已接受连接，但未连到本机校验地址，已阻止共享，重试时将重新验证。请优先在代理软件中将 127.0.0.1 设为直连。若已确认该端口可信，也可启用‘允许未验证的 HTTP 代理’。";
const INVALID_SCOPE: &str = "未验证代理的授权与连接目标不符，请核对配置后重新授权。";

// A persisted checkbox alone cannot transfer consent to a new proxy, SSH
// account, destination port or copied profile. Check this again on every IPC
// entry point, including a manual start with an unsaved draft.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub(super) struct ProxyScope {
    id: String,
    local_proxy_host: String,
    local_proxy_port: u16,
    local_proxy_protocol: ProxyProtocol,
    ssh_host: String,
    ssh_port: u16,
    ssh_user: String,
    remote_bind_host: String,
    remote_proxy_port: u16,
}

impl From<&Profile> for ProxyScope {
    fn from(p: &Profile) -> Self {
        Self {
            id: p.id.clone(),
            local_proxy_host: p.local_proxy_host.clone(),
            local_proxy_port: p.local_proxy_port,
            local_proxy_protocol: p.local_proxy_protocol.clone(),
            ssh_host: p.ssh_host.clone(),
            ssh_port: p.ssh_port,
            ssh_user: p.ssh_user.clone(),
            remote_bind_host: p.remote_bind_host.clone(),
            remote_proxy_port: p.remote_proxy_port,
        }
    }
}

pub(super) fn check_proxy_scope(profile: &Profile) -> Result<(), String> {
    if profile.allow_unverified_proxy
        && (profile.local_proxy_protocol != ProxyProtocol::Http
            || profile.unverified_proxy_scope.as_ref() != Some(&ProxyScope::from(profile)))
    {
        return Err(INVALID_SCOPE.to_string());
    }
    Ok(())
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Probe {
    Http,
    UnverifiedHttp,
    TemporaryHttp,
    // CONNECT succeeded but our own listener was not reached in time. A rule
    // that sends loopback destinations to a remote node has this effect.
    MissedLoopback,
    Socks5,
    Socks5Auth,
    Mismatch,
    Unreachable,
    Timeout,
    Interrupted,
}

impl Probe {
    // Only an explicit profile can authorize an inconclusive response.
    // Such responses are never candidates for automatic discovery.
    fn configured(
        self,
        allow_unverified: bool,
    ) -> Result<&'static str, (StartFailureKind, &'static str)> {
        use StartFailureKind::{Network, Permanent, ProxyRetry};
        match self {
            Self::Http => Ok("已验证 HTTP CONNECT 双向转发。"),
            Self::Socks5 | Self::Socks5Auth => Ok("已收到 SOCKS5 握手响应。"),
            Self::UnverifiedHttp | Self::TemporaryHttp | Self::MissedLoopback
                if allow_unverified =>
            {
                Ok("已允许共享未验证的 HTTP 代理，请确认该端口由可信代理使用。")
            }
            Self::TemporaryHttp => Err((ProxyRetry, RETRY_PROXY)),
            Self::MissedLoopback => Err((ProxyRetry, PROXY_MISSED_LOOPBACK)),
            Self::UnverifiedHttp => Err((
                Permanent,
                "无法验证 HTTP CONNECT 转发，已阻止共享。若代理需要认证或禁止回环连接，确认端口可信后可启用‘允许未验证的 HTTP 代理’。",
            )),
            Self::Mismatch => Err((
                Permanent,
                "本地代理握手与所选协议不符，请核对代理端口和协议。也可在编辑配置中点击‘自动检测代理’。",
            )),
            Self::Unreachable => Err((Network, "无法连接指定的本地代理端口，请检查代理是否已启动，并核对端口。")),
            Self::Timeout => Err((Network, "本地代理握手超时，3 秒内未收到完整响应。")),
            Self::Interrupted => Err((Network, "本地代理握手中断，请检查代理服务。")),
        }
    }
}

fn probe_configured(profile: &Profile) -> Probe {
    probe_port(
        profile.local_proxy_port,
        &profile.local_proxy_protocol,
        CONFIGURED_TIMEOUT,
    )
}

// Both tunnel modes must share exactly the configured port and protocol.
// Discovery belongs to the editor only, never to start, reconnect or restore.
// This trusts allow_unverified_proxy as given. The caller must first pass this
// profile through check_proxy_scope or clear the exception.
pub(super) fn validate_configured_proxy(
    profile: &Profile,
) -> Result<(), (StartFailureKind, String)> {
    probe_configured(profile)
        .configured(profile.allow_unverified_proxy)
        .map(|_| ())
        .map_err(|(kind, detail)| (kind, detail.to_string()))
}

pub(super) fn probe_configured_proxy(profile: &Profile) -> ProxyProbeResult {
    if let Err(detail) = check_proxy_scope(profile) {
        return ProxyProbeResult {
            reachable: false,
            protocol: None,
            detail,
        };
    }
    let probe = probe_configured(profile);
    let result = probe.configured(profile.allow_unverified_proxy);
    ProxyProbeResult {
        reachable: probe != Probe::Unreachable,
        protocol: result.is_ok().then(|| profile.local_proxy_protocol.clone()),
        detail: result.unwrap_or_else(|(_, detail)| detail).to_string(),
    }
}

fn discover_port(port: u16, preferred: &ProxyProtocol) -> Option<ProxyProtocol> {
    let other = match preferred {
        ProxyProtocol::Http => ProxyProtocol::Socks5,
        ProxyProtocol::Socks5 => ProxyProtocol::Http,
    };
    for protocol in [preferred, &other] {
        match probe_port(port, protocol, DISCOVERY_TIMEOUT) {
            Probe::Http | Probe::Socks5 => return Some(protocol.clone()),
            Probe::Unreachable => break,
            _ => {}
        }
    }
    None
}

pub(super) fn discover_local_proxies_inner(profile: &Profile) -> LocalProxyDiscoveryResult {
    let candidates = local_proxy_detection_ports(profile);
    let mut scanned_ports = Vec::new();
    let mut detected = Vec::new();

    for candidate in candidates {
        push_unique_port(&mut scanned_ports, candidate.port);
        if let Some(protocol) = discover_port(candidate.port, &profile.local_proxy_protocol) {
            detected.push(LocalProxyCandidate {
                host: "127.0.0.1".to_string(),
                port: candidate.port,
                detail: format!(
                    "127.0.0.1:{} 可达，检测到 {protocol:?} 代理。",
                    candidate.port
                ),
                protocol,
                source: candidate.source,
            });
        }
    }

    let detail = if detected.is_empty() {
        format!(
            "未在 {} 个候选端口中识别到 HTTP 或 SOCKS5 本地代理。",
            scanned_ports.len()
        )
    } else {
        format!(
            "检测到 {} 个本地代理候选，已优先选择 127.0.0.1:{}。",
            detected.len(),
            detected[0].port
        )
    };

    LocalProxyDiscoveryResult {
        candidates: detected,
        scanned_ports,
        detail,
    }
}

pub(super) fn local_proxy_detection_ports(profile: &Profile) -> Vec<ProxyPortCandidate> {
    let mut candidates = Vec::new();
    push_proxy_port_candidate(&mut candidates, profile.local_proxy_port, "current profile");

    for port in windows_system_proxy_ports() {
        push_proxy_port_candidate(&mut candidates, port, "Windows system proxy");
    }

    for port in environment_proxy_ports() {
        push_proxy_port_candidate(&mut candidates, port, "environment proxy");
    }

    for port in COMMON_LOCAL_PROXY_PORTS {
        push_proxy_port_candidate(&mut candidates, *port, "common proxy port");
    }

    candidates
}

pub(super) fn push_proxy_port_candidate(
    candidates: &mut Vec<ProxyPortCandidate>,
    port: u16,
    source: &str,
) {
    if port == 0 {
        return;
    }

    if let Some(existing) = candidates
        .iter_mut()
        .find(|candidate| candidate.port == port)
    {
        if !existing.source.split(", ").any(|item| item == source) {
            existing.source.push_str(", ");
            existing.source.push_str(source);
        }
        return;
    }

    candidates.push(ProxyPortCandidate {
        port,
        source: source.to_string(),
    });
}

pub(super) fn push_unique_port(ports: &mut Vec<u16>, port: u16) {
    if port != 0 && !ports.contains(&port) {
        ports.push(port);
    }
}

#[cfg(windows)]
pub(super) fn windows_system_proxy_ports() -> Vec<u16> {
    let Ok(output) = hidden_command("reg")
        .args([
            "query",
            r"HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            "/v",
            "ProxyServer",
        ])
        .output()
    else {
        return Vec::new();
    };

    if !output.status.success() {
        return Vec::new();
    }

    let raw = String::from_utf8_lossy(&output.stdout);
    proxy_ports_from_text(&raw)
}

#[cfg(not(windows))]
pub(super) fn windows_system_proxy_ports() -> Vec<u16> {
    Vec::new()
}

pub(super) fn environment_proxy_ports() -> Vec<u16> {
    let mut ports = Vec::new();
    for key in [
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ] {
        if let Ok(value) = env::var(key) {
            for port in proxy_ports_from_text(&value) {
                push_unique_port(&mut ports, port);
            }
        }
    }
    ports
}

pub(super) fn proxy_ports_from_text(raw: &str) -> Vec<u16> {
    let mut ports = Vec::new();
    for item in raw.split(|ch: char| ch == ';' || ch == ',' || ch.is_whitespace()) {
        let endpoint = item
            .split_once('=')
            .map(|(_, value)| value)
            .unwrap_or(item)
            .trim();
        if let Some(port) = parse_local_proxy_port(endpoint) {
            push_unique_port(&mut ports, port);
        }
    }
    ports
}

pub(super) fn parse_local_proxy_port(endpoint: &str) -> Option<u16> {
    let mut text = endpoint.trim().trim_matches('"').trim_matches('\'');
    if text.is_empty() {
        return None;
    }

    if let Some((_, rest)) = text.split_once("://") {
        text = rest;
    }
    if let Some((_, rest)) = text.rsplit_once('@') {
        text = rest;
    }
    text = text.split(['/', '?', '#']).next().unwrap_or(text);

    if let Some(port_raw) = text.strip_prefix("[::1]:") {
        return parse_proxy_port(port_raw);
    }

    let (host, port_raw) = text.rsplit_once(':')?;
    let host = host.trim_matches(['[', ']']).to_ascii_lowercase();
    if !matches!(host.as_str(), "127.0.0.1" | "localhost" | "::1") {
        return None;
    }

    parse_proxy_port(port_raw)
}

pub(super) fn parse_proxy_port(port_raw: &str) -> Option<u16> {
    let port = port_raw.trim().parse::<u16>().ok()?;
    (port != 0).then_some(port)
}

fn probe_port(port: u16, protocol: &ProxyProtocol, timeout: Duration) -> Probe {
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut stream) = TcpStream::connect_timeout(&address, timeout) else {
        return Probe::Unreachable;
    };
    match handshake(&mut stream, protocol, timeout) {
        Ok(probe) => probe,
        Err(error) if matches!(error.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => {
            Probe::Timeout
        }
        Err(_) => Probe::Interrupted,
    }
}

fn handshake(
    stream: &mut TcpStream,
    protocol: &ProxyProtocol,
    timeout: Duration,
) -> std::io::Result<Probe> {
    let deadline = Instant::now() + timeout;
    stream.set_write_timeout(Some(timeout))?;
    match protocol {
        ProxyProtocol::Socks5 => {
            stream.write_all(&[5, 1, 0])?;
            let mut response = [0; 2];
            read_exact_until(stream, &mut response, deadline)?;
            // A credentials challenge or refusal of no-auth is meaningful on a
            // configured SOCKS5 port. Never send credentials during a probe.
            Ok(match response {
                [5, 0] => Probe::Socks5,
                [5, 2 | 0xff] => Probe::Socks5Auth,
                _ => Probe::Mismatch,
            })
        }
        ProxyProtocol::Http => {
            // Keep ownership of the target until verification completes. No
            // external site, resolver or pre-existing local service is needed.
            let listener = TcpListener::bind(("127.0.0.1", 0))?;
            let target = listener.local_addr()?;
            write!(
                stream,
                "CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n"
            )?;
            let (status, unexpected_body) = http_connect_response(stream, deadline)?;
            Ok(match status {
                // The loopback target sends nothing until it has received
                // the nonce. Bytes already following 2xx are unsolicited.
                Some(200..=299) if unexpected_body => Probe::UnverifiedHttp,
                Some(200..=299) => {
                    // Some proxies answer CONNECT before dialing. A slow
                    // dial can be retried without ever forwarding user data.
                    let deadline = if timeout == CONFIGURED_TIMEOUT {
                        Instant::now() + CHALLENGE_TIMEOUT
                    } else {
                        deadline
                    };
                    match verify_http_tunnel(stream, listener, deadline) {
                        Ok(true) => Probe::Http,
                        Ok(false) => Probe::UnverifiedHttp,
                        Err(_) => Probe::MissedLoopback,
                    }
                }
                Some(403 | 407) => Probe::UnverifiedHttp,
                Some(502 | 503) => Probe::TemporaryHttp,
                Some(408 | 429 | 500 | 504) => Probe::Interrupted,
                _ => Probe::Mismatch,
            })
        }
    }
}

fn remaining(deadline: Instant) -> std::io::Result<Duration> {
    let time = deadline.saturating_duration_since(Instant::now());
    if time.is_zero() {
        return Err(ErrorKind::TimedOut.into());
    }
    Ok(time)
}

fn read_exact_until(
    stream: &mut TcpStream,
    mut buf: &mut [u8],
    deadline: Instant,
) -> std::io::Result<()> {
    while !buf.is_empty() {
        stream.set_read_timeout(Some(remaining(deadline)?))?;
        let size = stream.read(buf)?;
        if size == 0 {
            return Err(ErrorKind::UnexpectedEof.into());
        }
        buf = &mut buf[size..];
    }
    Ok(())
}

fn http_connect_response(
    stream: &mut TcpStream,
    deadline: Instant,
) -> std::io::Result<(Option<u16>, bool)> {
    let mut response = [0; 16 * 1024];
    let mut used = 0;
    while used < response.len() {
        stream.set_read_timeout(Some(remaining(deadline)?))?;
        let size = stream.read(&mut response[used..])?;
        if size == 0 {
            return Err(ErrorKind::UnexpectedEof.into());
        }
        let start = used.saturating_sub(3);
        used += size;
        if let Some(end) = response[start..used]
            .windows(4)
            .position(|w| w == b"\r\n\r\n")
        {
            return Ok((
                http_connect_status(&response[..used]),
                start + end + 4 < used,
            ));
        }
        if response[start..used].contains(&b'\n')
            && !is_successful_http_connect_response(&response[..used])
        {
            return Ok((http_connect_status(&response[..used]), false));
        }
    }
    Ok((None, false))
}

pub(super) fn is_successful_http_connect_response(response: &[u8]) -> bool {
    matches!(http_connect_status(response), Some(200..=299))
}

fn http_connect_status(response: &[u8]) -> Option<u16> {
    let end = response.iter().position(|b| *b == b'\n')?;
    let line = std::str::from_utf8(&response[..end]).ok()?;
    let mut parts = line.split_ascii_whitespace();
    if !matches!(parts.next()?, "HTTP/1.0" | "HTTP/1.1") {
        return None;
    }
    let status = parts.next()?;
    if status.len() != 3 || !status.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    status.parse().ok()
}

// A status line or even a new connection to our listener is insufficient:
// require different, unpredictable bytes to cross the tunnel in both directions.
fn verify_http_tunnel(
    stream: &mut TcpStream,
    listener: TcpListener,
    deadline: Instant,
) -> std::io::Result<bool> {
    let mut nonces = [0; 32];
    getrandom::getrandom(&mut nonces).map_err(|_| std::io::Error::other("probe nonce"))?;
    let (request, response) = nonces.split_at(16);
    stream.set_write_timeout(Some(remaining(deadline)?))?;
    stream.write_all(request)?;

    listener.set_nonblocking(true)?;
    let mut peer = loop {
        match listener.accept() {
            Ok((peer, _)) => break peer,
            Err(error) if error.kind() == ErrorKind::WouldBlock => {
                // The proxy may acknowledge CONNECT before dialing. A closed
                // connection or an unsolicited body is not a working tunnel.
                stream
                    .set_read_timeout(Some(remaining(deadline)?.min(Duration::from_millis(10))))?;
                match stream.peek(&mut [0]) {
                    Ok(0) => return Err(ErrorKind::UnexpectedEof.into()),
                    Ok(_) => return Ok(false),
                    Err(error)
                        if matches!(error.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => {}
                    Err(error) => return Err(error),
                }
            }
            Err(error) => return Err(error),
        }
    };
    peer.set_nonblocking(false)?;
    let mut received = [0; 16];
    read_exact_until(&mut peer, &mut received, deadline)?;
    if received != request {
        return Ok(false);
    }
    peer.set_write_timeout(Some(remaining(deadline)?))?;
    peer.write_all(response)?;
    read_exact_until(stream, &mut received, deadline)?;
    Ok(received == response)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn with_proxy<R>(
        protocol: ProxyProtocol,
        serve: impl FnOnce(TcpStream) + Send,
        check: impl FnOnce(Profile) -> R,
    ) -> R {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let profile = Profile {
            local_proxy_port: listener.local_addr().unwrap().port(),
            local_proxy_protocol: protocol,
            ..default_profile()
        };
        thread::scope(|scope| {
            scope.spawn(|| {
                let (stream, _) = listener.accept().unwrap();
                stream.set_read_timeout(Some(CONFIGURED_TIMEOUT)).unwrap();
                serve(stream);
            });
            check(profile)
        })
    }

    fn read_target(stream: &TcpStream) -> SocketAddr {
        let mut reader = BufReader::new(stream);
        let mut request = String::new();
        for _ in 0..3 {
            reader.read_line(&mut request).unwrap();
        }
        let target: SocketAddr = request.split_whitespace().nth(1).unwrap().parse().unwrap();
        assert_eq!(target.ip(), std::net::Ipv4Addr::LOCALHOST);
        assert!(target.port() >= 1024);
        assert_eq!(
            request,
            format!("CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n")
        );
        target
    }

    fn http_status_only(mut stream: TcpStream, status: u16) {
        read_target(&stream);
        write!(
            &mut stream,
            "HTTP/1.1 {status} Test\r\nContent-Length: 0\r\n\r\n"
        )
        .unwrap();
        stream.shutdown(std::net::Shutdown::Write).unwrap();
        let _ = std::io::copy(&mut stream, &mut std::io::sink());
    }

    #[test]
    fn unsolicited_html_after_200_is_not_a_transient_proxy_failure() {
        let verdict = with_proxy(
            ProxyProtocol::Http,
            |mut stream| {
                read_target(&stream);
                stream
                    .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nbody")
                    .unwrap();
                stream.shutdown(std::net::Shutdown::Write).unwrap();
                let _ = std::io::copy(&mut stream, &mut std::io::sink());
            },
            |profile| validate_configured_proxy(&profile),
        );
        assert_eq!(verdict.unwrap_err().0, StartFailureKind::Permanent);
    }

    #[test]
    fn both_modes_require_consent_for_status_only_http() {
        for mode in [TunnelMode::Standard, TunnelMode::AutoRelease] {
            for status in [200, 204, 403, 407, 502, 503, 400, 404, 405, 501] {
                for allow in [false, true] {
                    let result = with_proxy(
                        ProxyProtocol::Http,
                        |stream| http_status_only(stream, status),
                        |mut profile| {
                            profile.tunnel_mode = mode;
                            profile.allow_unverified_proxy = allow;
                            profile.unverified_proxy_scope =
                                allow.then(|| ProxyScope::from(&profile));
                            validate_configured_proxy(&profile)
                        },
                    );
                    let may_override = matches!(status, 200 | 204 | 403 | 407 | 502 | 503);
                    assert_eq!(
                        result.is_ok(),
                        allow && may_override,
                        "{mode:?} {status} {allow}"
                    );
                    if let Err((kind, detail)) = result {
                        if matches!(status, 200 | 204 | 502 | 503) {
                            assert_eq!(kind, StartFailureKind::ProxyRetry);
                            let reason = if status < 300 {
                                PROXY_MISSED_LOOPBACK
                            } else {
                                RETRY_PROXY
                            };
                            assert_eq!(detail, reason, "{mode:?} {status}");
                        } else {
                            assert_eq!(kind, StartFailureKind::Permanent);
                            assert_eq!(detail.contains("无法验证 HTTP CONNECT 转发"), may_override);
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn an_accepted_connect_that_never_reaches_the_listener_stays_blocked() {
        // The proxy keeps the tunnel open, as if it were dialing 127.0.0.1 on
        // a remote node. A short limit replaces the five-second wait.
        let probe = with_proxy(
            ProxyProtocol::Http,
            |mut stream| {
                read_target(&stream);
                stream.write_all(b"HTTP/1.1 200 OK\r\n\r\n").unwrap();
                let _ = std::io::copy(&mut stream, &mut std::io::sink());
            },
            |profile| {
                probe_port(
                    profile.local_proxy_port,
                    &ProxyProtocol::Http,
                    DISCOVERY_TIMEOUT,
                )
            },
        );
        assert_eq!(probe, Probe::MissedLoopback);
        assert_eq!(
            probe.configured(false),
            Err((StartFailureKind::ProxyRetry, PROXY_MISSED_LOOPBACK))
        );
        assert!(probe.configured(true).is_ok());
        assert_eq!(
            Probe::TemporaryHttp.configured(false),
            Err((StartFailureKind::ProxyRetry, RETRY_PROXY))
        );
    }

    #[test]
    fn editor_requires_consent_and_discloses_unverified_http() {
        for allow in [false, true] {
            let result = with_proxy(
                ProxyProtocol::Http,
                |stream| http_status_only(stream, 407),
                |mut profile| {
                    profile.allow_unverified_proxy = allow;
                    profile.unverified_proxy_scope = allow.then(|| ProxyScope::from(&profile));
                    probe_configured_proxy(&profile)
                },
            );
            assert!(result.reachable);
            assert_eq!(result.protocol, allow.then_some(ProxyProtocol::Http));
            assert!(result.detail.contains("未验证的 HTTP 代理"));
        }
    }

    #[test]
    fn only_bidirectional_forwarding_passes_the_challenge() {
        for relay_reply in [false, true] {
            let result = with_proxy(
                ProxyProtocol::Http,
                |mut stream| {
                    let target = read_target(&stream);
                    stream.write_all(b"HTTP/1.1 2").unwrap();
                    thread::sleep(Duration::from_millis(5));
                    stream
                        .write_all(b"00 Connection established\r\nTest: ok\r\n\r\n")
                        .unwrap();
                    // Some proxies do not connect until they receive application data.
                    let mut request = [0; 16];
                    stream.read_exact(&mut request).unwrap();
                    let mut upstream = TcpStream::connect(target).unwrap();
                    upstream.set_read_timeout(Some(CONFIGURED_TIMEOUT)).unwrap();
                    upstream.write_all(&request).unwrap();
                    let mut response = [0; 16];
                    upstream.read_exact(&mut response).unwrap();
                    stream
                        .write_all(if relay_reply { &response } else { &request })
                        .unwrap();
                },
                |profile| validate_configured_proxy(&profile),
            );
            assert_eq!(result.is_ok(), relay_reply);
        }
    }

    #[test]
    fn discovery_rejects_an_unverified_http_service() {
        let detected = with_proxy(
            ProxyProtocol::Http,
            |stream| http_status_only(stream, 200),
            |profile| discover_port(profile.local_proxy_port, &ProxyProtocol::Http),
        );
        assert_eq!(detected, None);
    }

    #[test]
    fn socks5_authentication_still_works_on_the_configured_port() {
        for method in [0, 2, 0xff, 0x10] {
            let result = with_proxy(
                ProxyProtocol::Socks5,
                |mut stream| {
                    let mut received = [0; 3];
                    stream.read_exact(&mut received).unwrap();
                    assert_eq!(received, [5, 1, 0]);
                    stream.write_all(&[5]).unwrap();
                    thread::sleep(Duration::from_millis(5));
                    stream.write_all(&[method]).unwrap();
                },
                |profile| validate_configured_proxy(&profile),
            );
            assert_eq!(result.is_ok(), method != 0x10);
        }
    }

    #[test]
    fn web_service_or_unrelated_banner_is_not_a_proxy_even_with_consent() {
        for response in [
            &b"SSH-2.0-Other\r\n"[..],
            b"HTTP/9.9 200 OK\r\n\r\n",
            b"HTTP/1.1 0200 Test\r\n\r\n",
        ] {
            let result = with_proxy(
                ProxyProtocol::Http,
                |mut stream| {
                    read_target(&stream);
                    stream.write_all(response).unwrap();
                },
                |mut profile| {
                    profile.allow_unverified_proxy = true;
                    profile.unverified_proxy_scope = Some(ProxyScope::from(&profile));
                    validate_configured_proxy(&profile)
                },
            );
            let (kind, detail) = result.unwrap_err();
            assert_eq!(kind, StartFailureKind::Permanent);
            assert!(detail.contains("自动检测代理"), "{detail}");
        }
    }
}
