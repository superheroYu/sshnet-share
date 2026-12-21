use super::*;

// Auto-release only probes this exact loopback endpoint. Recognition of the
// proxy protocol is sufficient: the remote application supplies its credentials.
pub(super) fn validate_auto_proxy(profile: &Profile) -> Result<(), String> {
    let address = SocketAddr::from(([127, 0, 0, 1], profile.local_proxy_port));
    let mut socket =
        TcpStream::connect_timeout(&address, Duration::from_secs(3)).map_err(|_| {
            "自动释放模式无法连接指定的本地代理端口，请检查代理是否已启动。".to_string()
        })?;
    match auto_proxy_handshake(&mut socket, &profile.local_proxy_protocol) {
        Ok(true) => Ok(()),
        Ok(false) => Err("本地代理握手与所选协议不符，请核对代理端口和协议。".into()),
        Err(error) if matches!(error.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => {
            Err("本地代理握手超时，3 秒内未收到完整响应。".into())
        }
        Err(_) => Err("本地代理握手中断，请检查代理服务。".into()),
    }
}

const HTTP_PROBE: &[u8] = b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n";

fn auto_proxy_handshake(socket: &mut TcpStream, protocol: &ProxyProtocol) -> std::io::Result<bool> {
    let timeout = Duration::from_secs(3);
    socket.set_write_timeout(Some(timeout))?;
    socket.set_read_timeout(Some(timeout))?;
    match protocol {
        ProxyProtocol::Socks5 => {
            socket.write_all(&[5, 1, 0])?;
            let mut reply = [0; 2];
            socket.read_exact(&mut reply)?;
            // 0xff rejects the unauthenticated probe, not necessarily the actual client.
            Ok(matches!(reply, [5, 0 | 2 | 0xff]))
        }
        ProxyProtocol::Http => {
            socket.write_all(HTTP_PROBE)?;
            let deadline = Instant::now() + timeout;
            let mut bytes = [0; 512];
            let mut used = 0;
            while used < bytes.len() {
                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    return Err(ErrorKind::TimedOut.into());
                }
                socket.set_read_timeout(Some(remaining))?;
                let n = socket.read(&mut bytes[used..])?;
                if n == 0 {
                    break;
                }
                used += n;
                if bytes[..used].contains(&b'\n') {
                    break;
                }
            }
            Ok(matches!(
                http_connect_status(&bytes[..used]),
                Some(200..=299 | 407)
            ))
        }
    }
}

pub(super) fn resolve_local_proxy_for_tunnel(profile: &Profile) -> Result<Profile, String> {
    let direct_probe = probe_local_proxy_protocol(
        profile.local_proxy_port,
        &profile.local_proxy_host,
        &profile.local_proxy_protocol,
    );
    if direct_probe.reachable {
        if let Some(protocol) = direct_probe.protocol {
            let mut effective_profile = profile.clone();
            effective_profile.local_proxy_protocol = protocol;
            return Ok(effective_profile);
        }
    }

    let direct_probe = probe_local_proxy_port(profile.local_proxy_port, &profile.local_proxy_host);
    if direct_probe.reachable {
        if let Some(protocol) = direct_probe.protocol {
            let mut effective_profile = profile.clone();
            effective_profile.local_proxy_protocol = protocol;
            return Ok(effective_profile);
        }
    }

    let discovery = discover_local_proxies_inner(profile);
    let Some(candidate) = discovery.candidates.first() else {
        return Err(format!("本地代理不可用：{}", discovery.detail));
    };

    let mut effective_profile = profile.clone();
    effective_profile.local_proxy_port = candidate.port;
    effective_profile.local_proxy_protocol = candidate.protocol.clone();
    Ok(effective_profile)
}

pub(super) fn discover_local_proxies_inner(profile: &Profile) -> LocalProxyDiscoveryResult {
    let candidates = local_proxy_detection_ports(profile);
    let mut scanned_ports = Vec::new();
    let mut detected = Vec::new();

    for candidate in candidates {
        push_unique_port(&mut scanned_ports, candidate.port);
        let preferred_probe =
            probe_local_proxy_protocol(candidate.port, "127.0.0.1", &profile.local_proxy_protocol);
        let probe = if preferred_probe.protocol.is_some() || !preferred_probe.reachable {
            preferred_probe
        } else {
            probe_local_proxy_port(candidate.port, "127.0.0.1")
        };
        if let Some(protocol) = probe.protocol {
            if probe.reachable {
                detected.push(LocalProxyCandidate {
                    host: "127.0.0.1".to_string(),
                    port: candidate.port,
                    protocol,
                    source: candidate.source,
                    detail: probe.detail,
                });
            }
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

pub(super) fn probe_local_proxy_protocol(
    port: u16,
    host: &str,
    protocol: &ProxyProtocol,
) -> ProxyProbeResult {
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    if TcpStream::connect_timeout(&address, Duration::from_millis(700)).is_err() {
        return ProxyProbeResult {
            reachable: false,
            protocol: None,
            detail: format!("无法连接 {host}:{port}"),
        };
    }

    let matched = match protocol {
        ProxyProtocol::Http => probe_http_proxy(address),
        ProxyProtocol::Socks5 => probe_socks5(address),
    };

    if matched {
        return ProxyProbeResult {
            reachable: true,
            protocol: Some(protocol.clone()),
            detail: format!("{host}:{port} 可达，当前配置的 {:?} 协议可用。", protocol),
        };
    }

    ProxyProbeResult {
        reachable: true,
        protocol: None,
        detail: format!(
            "{host}:{port} 可达，但当前配置的 {:?} 协议未响应。",
            protocol
        ),
    }
}

pub(super) fn probe_local_proxy_port(port: u16, host: &str) -> ProxyProbeResult {
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    if TcpStream::connect_timeout(&address, Duration::from_millis(700)).is_err() {
        return ProxyProbeResult {
            reachable: false,
            protocol: None,
            detail: format!("无法连接 {host}:{port}"),
        };
    }

    if probe_socks5(address) {
        return ProxyProbeResult {
            reachable: true,
            protocol: Some(ProxyProtocol::Socks5),
            detail: format!("{host}:{port} 可达，检测到 SOCKS5 握手响应。"),
        };
    }

    if probe_http_proxy(address) {
        return ProxyProbeResult {
            reachable: true,
            protocol: Some(ProxyProtocol::Http),
            detail: format!("{host}:{port} 可达，检测到 HTTP CONNECT 代理响应。"),
        };
    }

    ProxyProbeResult {
        reachable: true,
        protocol: None,
        detail: format!("{host}:{port} 可达，但未识别出 HTTP 或 SOCKS5 代理协议。"),
    }
}

pub(super) fn connect_probe_stream(address: SocketAddr) -> std::io::Result<TcpStream> {
    let stream = TcpStream::connect_timeout(&address, Duration::from_millis(700))?;
    stream.set_read_timeout(Some(Duration::from_millis(700)))?;
    stream.set_write_timeout(Some(Duration::from_millis(700)))?;
    Ok(stream)
}

pub(super) fn probe_socks5(address: SocketAddr) -> bool {
    let Ok(mut stream) = connect_probe_stream(address) else {
        return false;
    };
    if stream.write_all(&[0x05, 0x01, 0x00]).is_err() {
        return false;
    }

    let mut response = [0_u8; 2];
    stream.read_exact(&mut response).is_ok() && response[0] == 0x05 && response[1] != 0xff
}

pub(super) fn probe_http_proxy(address: SocketAddr) -> bool {
    let Ok(mut stream) = connect_probe_stream(address) else {
        return false;
    };

    if stream.write_all(HTTP_PROBE).is_err() {
        return false;
    }

    let mut response = [0_u8; 96];
    match stream.read(&mut response) {
        Ok(size) if size > 0 => is_successful_http_connect_response(&response[..size]),
        _ => false,
    }
}

pub(super) fn is_successful_http_connect_response(response: &[u8]) -> bool {
    matches!(http_connect_status(response), Some(200..=299))
}

fn http_connect_status(response: &[u8]) -> Option<u16> {
    let raw = String::from_utf8_lossy(response);
    let mut parts = raw.lines().next()?.split_whitespace();
    if !parts.next()?.starts_with("HTTP/") {
        return None;
    }
    parts.next()?.parse().ok()
}

#[cfg(test)]
mod auto_probe_tests {
    use super::*;

    fn probe(protocol: ProxyProtocol, fragments: &[&[u8]]) -> Result<(), String> {
        let server = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let profile = Profile {
            local_proxy_port: server.local_addr().unwrap().port(),
            local_proxy_protocol: protocol,
            ..default_profile()
        };
        thread::scope(|scope| {
            scope.spawn(|| {
                let (mut stream, _) = server.accept().unwrap();
                let request: &[u8] = match profile.local_proxy_protocol {
                    ProxyProtocol::Http => HTTP_PROBE,
                    ProxyProtocol::Socks5 => &[5, 1, 0],
                };
                let mut received = vec![0; request.len()];
                stream.read_exact(&mut received).unwrap();
                assert_eq!(received, request);
                for part in fragments {
                    stream.write_all(part).unwrap();
                    thread::sleep(Duration::from_millis(5));
                }
            });
            validate_auto_proxy(&profile)
        })
    }

    #[test]
    fn challenge_is_a_valid_proxy_response_but_not_successful_authentication() {
        assert!(probe(
            ProxyProtocol::Http,
            &[b"HTTP/1.1 4", b"07 Proxy Authentication Required\r\n"]
        )
        .is_ok());
        assert!(!is_successful_http_connect_response(
            b"HTTP/1.1 407 Proxy Authentication Required\r\n"
        ));
        assert!(probe(ProxyProtocol::Socks5, &[&[5], &[0xff]]).is_ok());
    }

    #[test]
    fn unrelated_services_are_not_exposed() {
        assert!(probe(ProxyProtocol::Http, &[b"SSH-2.0-Other\r\n"]).is_err());
        assert!(probe(ProxyProtocol::Socks5, &[&[4, 0]]).is_err());
        assert!(probe(ProxyProtocol::Http, &[b"HTTP/1.1 404 Not Found\r\n"]).is_err());
    }
}
